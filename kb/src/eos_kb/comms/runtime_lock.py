"""Runtime lock: keeps a deploy (scripts/setup-kb) from swapping or deleting a release under a running job.

Every comms runner holds a SHARED flock on `<runtime root>/runtime.lock` for the whole job. setup-kb
takes the EXCLUSIVE flock before it swaps the `.venv` symlink and removes old releases, so it waits
for running jobs, and a job that starts during the swap waits briefly, then records `skipped_locked`.

This module is standard library only and runs on the system python 3.9, because setup-kb calls it
(`python3 runtime_lock.py acquire ...`) before any release exists. The lock lives on a file
descriptor that setup-kb opened and keeps, so it holds after this process exits.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping, Optional

LOCK_NAME = "runtime.lock"
DEPLOY_WAIT_ENV = "EOS_KB_DEPLOY_WAIT_SECONDS"
DEFAULT_DEPLOY_WAIT_SECONDS = 900.0
RUNNER_WAIT_ENV = "EOS_COMMS_DEPLOY_WAIT_SECONDS"
DEFAULT_RUNNER_WAIT_SECONDS = 30.0
POLL_SECONDS = 0.5


def runtime_root(environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """The EOS KB runtime root, or None when this process does not run from one.

    `EOS_KB_HOME` names it. Without it, a process running from `<root>/releases/release.X/.venv` is in
    that root. A source checkout (tests, development) has no runtime to protect and gets None.
    """
    env = os.environ if environ is None else environ
    configured = env.get("EOS_KB_HOME")
    if configured:
        return Path(configured).expanduser()
    prefix = Path(sys.prefix).resolve()
    if prefix.name == ".venv" and prefix.parent.parent.name == "releases":
        return prefix.parent.parent.parent
    return None


def lock_file(environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    root = runtime_root(environ)
    return root / LOCK_NAME if root is not None else None


def _seconds(raw: Optional[str], default: float) -> float:
    try:
        value = float(raw) if raw not in (None, "") else default
    except ValueError:
        return default
    return value if value >= 0 else default


@contextmanager
def shared(environ: Optional[Mapping[str, str]] = None, wait_seconds: Optional[float] = None) -> Iterator[bool]:
    """Hold the shared runtime lock. Yields False when a deploy kept the lock for `wait_seconds`.

    With no runtime root (a source checkout) there is nothing to protect and it yields True.
    """
    env = os.environ if environ is None else environ
    path = lock_file(env)
    if path is None:
        yield True
        return
    wait = _seconds(env.get(RUNNER_WAIT_ENV), DEFAULT_RUNNER_WAIT_SECONDS) if wait_seconds is None else wait_seconds
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a")
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(POLL_SECONDS)
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def _state_root(environ: Mapping[str, str]) -> Path:
    home = environ.get("HOME") or str(Path.home())
    configured = environ.get("EOS_COMMS_STATE_ROOT")
    if configured:
        if configured == "~" or configured.startswith("~/"):
            configured = home + configured[1:]
        return Path(configured.replace("$HOME", home)).expanduser()
    return Path(home) / ".local" / "share" / "eos" / "comms"


def _job_lock_held(directory: Path, job: str) -> bool:
    """True when a runner holds this job's lock. The lock file is never created here."""
    try:
        fd = os.open(str(directory / ("comms-%s.lock" % job)), os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def running_jobs(environ: Optional[Mapping[str, str]] = None) -> list:
    """`profile/job (run id)` for every `running` ledger row, in the live stores, whose job lock is held.

    Stores are opened read-only in place (no copy, no write). A store that cannot be read is skipped:
    the runtime lock is the guard, this check only covers runners older than the lock.
    """
    env = os.environ if environ is None else environ
    root = _state_root(env)
    found = []
    try:
        stores = sorted(root.glob("*/comms.sqlite3"))
    except OSError:
        return found
    for db in stores:
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            rows = conn.execute("SELECT id, job FROM runs WHERE status = 'running'").fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
        for run_id, job in rows:
            if job and _job_lock_held(db.parent, str(job)):
                found.append("%s/%s (run %s)" % (db.parent.name, job, run_id))
    return found


def acquire_exclusive(fd: int, root: Path, wait_seconds: float, environ: Optional[Mapping[str, str]] = None,
                      say=None) -> Optional[str]:
    """Take the exclusive lock on `fd`, then wait for running jobs of older runners. None on success,
    else the reason it was refused. The lock stays on `fd` either way; the caller exits on a refusal."""
    env = os.environ if environ is None else environ
    say = say or (lambda message: None)
    deadline = time.monotonic() + wait_seconds
    announced = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            blocker = "a comms job holds %s" % (root / LOCK_NAME)
        else:
            running = running_jobs(env)
            if not running:
                return None
            blocker = "comms job still running: " + ", ".join(running)
        if time.monotonic() >= deadline:
            return "%s after waiting %ds" % (blocker, int(wait_seconds))
        if not announced:
            say("EOS KB deploy waiting for running comms jobs (up to %ds): %s" % (int(wait_seconds), blocker))
            announced = True
        time.sleep(POLL_SECONDS)


def main(argv: list) -> int:
    """`acquire <fd> <runtime root>`: used by setup-kb, which opened the lock file on <fd>."""
    if len(argv) != 3 or argv[0] != "acquire":
        sys.stderr.write("usage: runtime_lock.py acquire <fd> <runtime root>\n")
        return 2
    env = os.environ
    wait = _seconds(env.get(DEPLOY_WAIT_ENV), DEFAULT_DEPLOY_WAIT_SECONDS)
    reason = acquire_exclusive(int(argv[1]), Path(argv[2]), wait, env, lambda m: sys.stderr.write(m + "\n"))
    if reason is not None:
        sys.stderr.write(
            "EOS KB deploy refused: %s. Nothing was changed. Retry when the job finishes, "
            "or raise %s.\n" % (reason, DEPLOY_WAIT_ENV))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
