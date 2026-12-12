"""The runtime lock: a deploy waits for running comms jobs, and a job never runs against a half-swapped runtime."""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import eos_kb.mcp_tools  # noqa: F401 - import before fake_notify replaces the notify module
from eos_kb.comms import ledger, runner, runtime_lock, store

from test_comms_runner import (NOW, Clock, FakeLauncher, assume_online, conn, db, env,  # noqa: F401
                               fake_notify, make_cfg, rows)

MODULE = Path(runtime_lock.__file__)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    path = tmp_path / "kbhome"
    path.mkdir()
    return path


@pytest.fixture()
def locked_env(env, root):  # noqa: F811
    return {**env, "EOS_KB_HOME": str(root), runtime_lock.RUNNER_WAIT_ENV: "0"}


def lock_fd(root: Path) -> int:
    return os.open(str(root / runtime_lock.LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)


def try_lock(root: Path, mode: int) -> bool:
    fd = lock_fd(root)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def test_a_source_checkout_has_no_runtime_to_protect(monkeypatch):
    monkeypatch.delenv("EOS_KB_HOME", raising=False)
    assert runtime_lock.runtime_root({}) is None
    with runtime_lock.shared({}) as free:
        assert free


def test_the_runtime_root_comes_from_eos_kb_home(root):
    assert runtime_lock.lock_file({"EOS_KB_HOME": str(root)}) == root / "runtime.lock"


def test_shared_holders_do_not_block_each_other_but_block_a_deploy(root):
    environ = {"EOS_KB_HOME": str(root)}
    with runtime_lock.shared(environ, 0) as first, runtime_lock.shared(environ, 0) as second:
        assert first and second
        assert not try_lock(root, fcntl.LOCK_EX)
    assert try_lock(root, fcntl.LOCK_EX)


def test_shared_gives_up_while_a_deploy_holds_the_lock(root):
    fd = lock_fd(root)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with runtime_lock.shared({"EOS_KB_HOME": str(root)}, 0.1) as free:
            assert free is False
    finally:
        os.close(fd)


def test_a_job_holds_the_shared_lock_from_launch_to_the_finished_row(conn, locked_env, root, tmp_path):  # noqa: F811
    seen = {}

    def before(request):
        seen["during"] = try_lock(root, fcntl.LOCK_EX)

    fake = FakeLauncher(tmp_path, {"before": before})
    runner.run_job("work", "sync", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=Clock(),
                   environ=locked_env)
    assert seen["during"] is False
    assert try_lock(root, fcntl.LOCK_EX)  # released once the job ends


def test_a_job_that_starts_during_a_deploy_is_skipped_not_run(conn, locked_env, root, tmp_path):  # noqa: F811
    fd = lock_fd(root)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        fake = FakeLauncher(tmp_path)
        result = runner.run_job("work", "sync", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake,
                                clock=Clock(), environ=locked_env)
    finally:
        os.close(fd)
    assert result.status == "skipped_locked" and result.exit_code == 0 and not fake.requests
    (row,) = rows(conn)
    assert row["status"] == "skipped_locked" and row["note"] == "runtime is being deployed"


def test_the_pre_batch_sequence_holds_the_lock_across_its_steps(conn, locked_env, root, tmp_path):  # noqa: F811
    class NoSleep(Clock):
        def sleep(self, seconds):
            pass

    held = []
    fake = FakeLauncher(tmp_path, {"before": lambda request: held.append(not try_lock(root, fcntl.LOCK_EX))})
    runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=NoSleep(),
                         environ=locked_env, online=lambda: True)
    assert held and all(held)
    assert try_lock(root, fcntl.LOCK_EX)


def test_the_pre_batch_sequence_is_skipped_during_a_deploy(conn, locked_env, root, tmp_path):  # noqa: F811
    fd = lock_fd(root)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        results = runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=NOW, launcher=FakeLauncher(tmp_path),
                                       clock=Clock(), environ=locked_env, online=lambda: True)
    finally:
        os.close(fd)
    assert [(r.job, r.status) for r in results] == [("pre_batch", "skipped_locked")]


def test_deploy_takes_the_lock_when_nothing_runs(root, tmp_path):
    fd = lock_fd(root)
    try:
        assert runtime_lock.acquire_exclusive(fd, root, 0, {"HOME": str(tmp_path)}) is None
        assert not try_lock(root, fcntl.LOCK_SH)
    finally:
        os.close(fd)


def test_deploy_refuses_while_a_job_holds_the_shared_lock(root, tmp_path):
    messages = []
    fd = lock_fd(root)
    try:
        with runtime_lock.shared({"EOS_KB_HOME": str(root)}, 0):
            reason = runtime_lock.acquire_exclusive(fd, root, 0.3, {"HOME": str(tmp_path)}, messages.append)
    finally:
        os.close(fd)
    assert reason and "a comms job holds" in reason and "after waiting 0s" in reason
    assert len(messages) == 1 and "waiting for running comms jobs" in messages[0]


def live_store(tmp_path: Path):
    state = tmp_path / "state"
    connection = store.connect(state / "work" / "comms.sqlite3")
    return state, connection


def test_deploy_waits_for_a_running_row_whose_job_lock_is_held(root, tmp_path):
    state, connection = live_store(tmp_path)
    ledger.start_run(connection, "triage", "claude", None, now=NOW)
    environ = {"HOME": str(tmp_path), "EOS_COMMS_STATE_ROOT": str(state)}
    fd = lock_fd(root)
    try:
        with runner._job_lock(state / "work" / "comms-triage.lock") as held:
            assert held
            assert runtime_lock.running_jobs(environ) == ["work/triage (run 1)"]
            reason = runtime_lock.acquire_exclusive(fd, root, 0, environ)
        assert reason and "comms job still running: work/triage (run 1)" in reason
    finally:
        os.close(fd)


def test_a_running_row_with_a_free_job_lock_does_not_block_a_deploy(root, tmp_path):
    state, connection = live_store(tmp_path)
    ledger.start_run(connection, "triage", "claude", None, now=NOW)  # a dead run: nobody holds the lock
    environ = {"HOME": str(tmp_path), "EOS_COMMS_STATE_ROOT": str(state)}
    assert runtime_lock.running_jobs(environ) == []
    fd = lock_fd(root)
    try:
        assert runtime_lock.acquire_exclusive(fd, root, 0, environ) is None
    finally:
        os.close(fd)


def test_the_live_store_is_only_read_never_written(tmp_path):
    state, connection = live_store(tmp_path)
    ledger.start_run(connection, "triage", "claude", None, now=NOW)
    connection.close()
    db = state / "work" / "comms.sqlite3"
    before = db.read_bytes()
    runtime_lock.running_jobs({"HOME": str(tmp_path), "EOS_COMMS_STATE_ROOT": str(state)})
    # SQLite may create its empty `-wal`/`-shm` side files for a read-only open; the database and the lock
    # files stay as they were.
    assert db.read_bytes() == before
    assert not (db.parent / "comms-triage.lock").exists()


def test_a_missing_state_root_means_no_running_jobs(tmp_path):
    assert runtime_lock.running_jobs({"HOME": str(tmp_path)}) == []


def run_cli(root: Path, tmp_path: Path, python: str, wait: str):
    fd = lock_fd(root)
    try:
        return subprocess.run(
            [python, str(MODULE), "acquire", str(fd), str(root)], pass_fds=(fd,), capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "EOS_COMMS_STATE_ROOT": str(tmp_path / "none"),
                 runtime_lock.DEPLOY_WAIT_ENV: wait}, timeout=30)
    finally:
        os.close(fd)


PYTHONS = [sys.executable] + ([p] if (p := shutil.which("python3", path="/usr/bin")) else [])


@pytest.mark.parametrize("python", PYTHONS)
def test_the_deploy_step_refuses_with_a_clear_message_and_a_non_zero_exit(root, tmp_path, python):
    with runtime_lock.shared({"EOS_KB_HOME": str(root)}, 0):
        result = run_cli(root, tmp_path, python, "1")
    assert result.returncode == 1
    assert "EOS KB deploy refused: a comms job holds" in result.stderr
    assert "Nothing was changed" in result.stderr and runtime_lock.DEPLOY_WAIT_ENV in result.stderr


@pytest.mark.parametrize("python", PYTHONS)
def test_the_deploy_step_succeeds_when_idle(root, tmp_path, python):
    assert run_cli(root, tmp_path, python, "1").returncode == 0


def test_the_deploy_step_default_wait_is_900_seconds():
    assert runtime_lock.DEFAULT_DEPLOY_WAIT_SECONDS == 900
    assert runtime_lock._seconds(None, 900) == 900 and runtime_lock._seconds("bad", 900) == 900
    assert runtime_lock._seconds("5", 900) == 5
