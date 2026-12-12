"""eos-comms backfill: plan by default, caps, locks, cursors never move (fake launcher only)."""

from __future__ import annotations

import fcntl
import json
from dataclasses import replace

import pytest

import eos_kb.mcp_tools  # noqa: F401 - import before fake_notify replaces the notify module
from eos_kb.comms import backfill, cli, ledger, runner
from eos_kb.comms.config import WatchEntry
from eos_kb.comms.errors import CommsError

from test_comms_runner import (NOW, Clock, FakeLauncher, assume_online, claude_log, conn, db, env,  # noqa: F401
                               fake_notify, make_cfg, rows)


@pytest.fixture(autouse=True)
def no_lock_wait(monkeypatch):
    monkeypatch.setattr(backfill, "LOCK_WAIT_SECONDS", 0)


def cfg_with(n: int, **caps):
    cfg = make_cfg(watch=True, **caps)
    chat = cfg.sources["chat"]
    watch = tuple(WatchEntry(f"C0TEST{i:04d}", f"chan-{i}") for i in range(n))
    return replace(cfg, sources={**cfg.sources, "chat": replace(chat, watch=watch)})


def seed(conn, ids, cursor="100.0"):
    with conn:
        for cid in ids:
            conn.execute("INSERT INTO conversations(id, source, name, kind, cursor, last_synced_at) "
                         "VALUES (?, 'chat', ?, 'channel', ?, '2026-12-01T00:00:00Z')", (cid, cid, cursor))


def go(conn, env, tmp_path, cfg, *steps, **plan_kw):
    plan = backfill.build_plan(cfg, conn, now=NOW, **{"days": 30, **plan_kw})
    fake = FakeLauncher(tmp_path, *(steps or ({},)))
    result = backfill.run_backfill("work", cfg=cfg, conn=conn, plan=plan, launcher=fake, clock=Clock(),
                                   environ=env, online=lambda: True, now=NOW)
    return result, fake


def context_of(request):
    return json.loads(request.prompt.split("```json\n")[1].split("\n```")[0])


def test_plan_lists_window_conversations_runs_and_caps(conn):
    plan = backfill.build_plan(cfg_with(7), conn, days=30, now=NOW)
    assert plan.estimated_runs == 2 and len(plan.conversations) == 7 and plan.max_messages == 200
    assert plan.since == "2026-11-10T12:00:00Z"
    text = backfill.render_plan(plan, dry=True)
    assert "estimated agent runs: 2" in text and "C0TEST0003 chan-3" in text and "pass --yes" in text


@pytest.mark.parametrize("kw", [{"days": 0}, {"days": 91}, {"max_messages": 0}, {"conversations": ["C0TEST9999"]}])
def test_bad_arguments_are_refused(conn, kw):
    with pytest.raises(CommsError):
        backfill.build_plan(cfg_with(2), conn, **{"days": 30, **kw}, now=NOW)


def test_conversation_flag_narrows_the_plan(conn):
    plan = backfill.build_plan(cfg_with(7), conn, days=10, conversations=["C0TEST0002", "C0TEST0002"], now=NOW)
    assert [c["id"] for c in plan.conversations] == ["C0TEST0002"] and plan.estimated_runs == 1


def test_a_run_records_backfill_rows_with_the_backfill_context_and_sync_skill(conn, env, tmp_path):
    seed(conn, ["C0TEST0000", "C0TEST0001"])
    result, fake = go(conn, env, tmp_path, cfg_with(2), days=45, max_messages=50)
    assert result.status == "ok" and result.job == "backfill"
    (row,) = rows(conn)
    assert row["job"] == "backfill" and row["status"] == "ok" and row["harness"] == "claude"
    ctx = context_of(fake.requests[0])
    assert ctx["job"] == "backfill" and ctx["backfill"]["days"] == 45 and ctx["backfill"]["max_messages"] == 50
    assert [c["id"] for c in ctx["backfill"]["conversations"]] == ["C0TEST0000", "C0TEST0001"]
    assert "# comms-sync" in fake.requests[0].prompt and "NEVER call `comms_cursor_put`" in fake.requests[0].prompt
    assert ctx["sources"]["chat"]["direct_messages"] == "none"


def test_batches_split_conversations_into_runs_and_respect_the_narrowed_watch_list(conn, env, tmp_path):
    result, fake = go(conn, env, tmp_path, cfg_with(7))
    assert len(fake.requests) == 2 and len(rows(conn)) == 2
    assert [len(context_of(r)["sources"]["chat"]["watch"]) for r in fake.requests] == [5, 2]


def test_the_incremental_cursor_is_not_changed_by_a_clean_run(conn, env, tmp_path):
    seed(conn, ["C0TEST0000"])
    go(conn, env, tmp_path, cfg_with(1))
    assert tuple(conn.execute("SELECT cursor, last_synced_at FROM conversations").fetchone()) == (
        "100.0", "2026-12-01T00:00:00Z")


def test_a_cursor_the_agent_moved_is_restored_and_the_run_is_violated(conn, env, tmp_path):
    seed(conn, ["C0TEST0000"])

    def move(request):
        conn.execute("UPDATE conversations SET cursor = '5.0', last_synced_at = '2026-12-09T00:00:00Z'")
        conn.commit()

    result, _ = go(conn, env, tmp_path, cfg_with(1), {"before": move})
    assert result.status == "violated" and result.exit_code == 1
    assert conn.execute("SELECT cursor FROM conversations").fetchone()[0] == "100.0"
    assert "cursor moved and restored: C0TEST0000" in rows(conn)[0]["note"]


def test_daily_cap_skips_without_launching(conn, env, tmp_path):
    for agent in ("claude", "codex"):
        ledger.start_run(conn, "sync", agent, None, now=NOW)
    result, fake = go(conn, env, tmp_path, cfg_with(2, claude=1, codex=1))
    assert result.status == "skipped_cap" and not fake.requests
    assert rows(conn)[-1]["job"] == "backfill" and rows(conn)[-1]["status"] == "skipped_cap"


def test_backfill_runs_count_toward_the_cap(conn, env, tmp_path):
    ledger.start_run(conn, "sync", "codex", None, now=NOW)
    go(conn, env, tmp_path, cfg_with(1, claude=1, codex=1))
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", NOW) == 1
    result, fake = go(conn, env, tmp_path, cfg_with(1, claude=1, codex=1))
    assert result.status == "skipped_cap" and not fake.requests


def hold(conn, env, job):
    path = runner.lock_path(conn, "work", job, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


@pytest.mark.parametrize("job", ["backfill", "sync", "light_check"])
def test_a_held_backfill_sync_or_light_check_lock_skips_the_run(conn, env, tmp_path, job):
    handle = hold(conn, env, job)
    try:
        result, fake = go(conn, env, tmp_path, cfg_with(1))
    finally:
        handle.close()
    assert result.status == "skipped_locked" and not fake.requests and job in (rows(conn)[0]["note"] or "")
    assert rows(conn)[0]["job"] == "backfill"


def test_a_light_check_lock_released_during_the_wait_lets_the_run_go(conn, env, tmp_path, monkeypatch):
    handle = hold(conn, env, "light_check")
    monkeypatch.setattr(backfill, "LOCK_WAIT_SECONDS", 5)
    monkeypatch.setattr(backfill.time, "sleep", lambda s: handle.close())
    result, fake = go(conn, env, tmp_path, cfg_with(1))
    assert result.status == "ok" and len(fake.requests) == 1


def test_a_conversation_created_during_the_run_with_a_cursor_is_reset_and_violates(conn, env, tmp_path):
    def create(request):
        conn.execute("INSERT INTO conversations(id, source, name, kind, cursor, last_synced_at) "
                     "VALUES ('C0NEW', 'chat', 'new', 'channel', '9.0', '2026-12-09T00:00:00Z')")
        conn.commit()

    result, _ = go(conn, env, tmp_path, cfg_with(1), {"before": create})
    assert result.status == "violated"
    assert tuple(conn.execute("SELECT cursor, last_synced_at FROM conversations WHERE id = 'C0NEW'").fetchone()) == (
        None, None)


def test_a_new_conversation_without_a_cursor_is_fine(conn, env, tmp_path):
    def create(request):
        conn.execute("INSERT INTO conversations(id, source, name, kind) VALUES ('C0NEW', 'chat', 'new', 'channel')")
        conn.commit()

    result, _ = go(conn, env, tmp_path, cfg_with(1), {"before": create})
    assert result.status == "ok"


def snapshots(conn, env):
    return list(backfill._snapshot_dir(conn, "work", env).glob("backfill-snapshot-*.json"))


def test_the_snapshot_exists_during_the_run_with_mode_0600_and_is_deleted_after(conn, env, tmp_path):
    import stat
    seed(conn, ["C0TEST0000"])
    seen = {}

    def peek(request):
        (path,) = snapshots(conn, env)
        seen["mode"] = stat.S_IMODE(path.stat().st_mode)
        seen["data"] = json.loads(path.read_text())

    go(conn, env, tmp_path, cfg_with(1), {"before": peek})
    assert seen["mode"] == 0o600 and seen["data"] == {"C0TEST0000": ["100.0", "2026-12-01T00:00:00Z"]}
    assert snapshots(conn, env) == []


def test_a_snapshot_left_by_a_dead_run_is_restored_at_the_next_backfill(conn, env, tmp_path):
    seed(conn, ["C0TEST0000"])
    path = backfill._write_snapshot(backfill._snapshot_dir(conn, "work", env), backfill._cursors(conn))
    conn.execute("UPDATE conversations SET cursor = '5.0', last_synced_at = '2026-12-09T00:00:00Z'")
    conn.execute("INSERT INTO conversations(id, source, name, kind, cursor) VALUES ('C0NEW', 'chat', 'n', 'channel', '1')")
    conn.commit()
    go(conn, env, tmp_path, cfg_with(1))
    assert not path.exists()
    got = {r["id"]: (r["cursor"], r["last_synced_at"]) for r in conn.execute("SELECT * FROM conversations")}
    assert got == {"C0TEST0000": ("100.0", "2026-12-01T00:00:00Z"), "C0NEW": (None, None)}


def test_each_batch_uses_a_fresh_clock(conn, env, tmp_path):
    from datetime import timedelta
    times = iter(NOW + timedelta(minutes=i) for i in range(20))
    plan = backfill.build_plan(cfg_with(7), conn, days=30, now=NOW)
    backfill.run_backfill("work", cfg=cfg_with(7), conn=conn, plan=plan, launcher=FakeLauncher(tmp_path, {}),
                          clock=Clock(), environ=env, online=lambda: True, now=lambda: next(times))
    started = [r["started_at"] for r in rows(conn)]
    assert len(started) == 2 and started[0] != started[1]


def test_the_prompt_tells_the_agent_to_save_older_threads_as_info(conn, env, tmp_path):
    _, fake = go(conn, env, tmp_path, cfg_with(1))
    assert "state `info`" in fake.requests[0].prompt


def test_offline_skips(conn, env, tmp_path):
    plan = backfill.build_plan(cfg_with(1), conn, days=5, now=NOW)
    fake = FakeLauncher(tmp_path)
    result = backfill.run_backfill("work", cfg=cfg_with(1), conn=conn, plan=plan, launcher=fake, environ=env,
                                   online=lambda: False, now=NOW)
    assert result.status == "skipped_offline" and not fake.requests


# CLI

@pytest.fixture()
def cli_env(monkeypatch, conn, env):
    cfg = cfg_with(2)
    monkeypatch.setattr(cli, "load_config", lambda profile, path=None: cfg)

    class Keep:  # the CLI closes its connection; the test still reads it afterwards
        def __getattr__(self, name):
            return getattr(conn, name)

        def __enter__(self):
            return conn.__enter__()

        def __exit__(self, *exc):
            return conn.__exit__(*exc)

        def close(self):
            pass

    monkeypatch.setattr(cli.store, "open_store", lambda profile: Keep())
    return cfg


def test_cli_default_is_a_dry_plan_that_runs_nothing(cli_env, conn, capsys, monkeypatch):
    monkeypatch.setattr(backfill, "run_backfill", lambda *a, **k: pytest.fail("ran without --yes"))
    assert cli.main(["--profile", "work", "backfill", "--days", "20"]) == 0
    out = capsys.readouterr().out
    assert "dry run" in out and "estimated agent runs: 1" in out and rows(conn) == []


def test_cli_dry_run_flag_wins_over_yes(cli_env, capsys, monkeypatch):
    monkeypatch.setattr(backfill, "run_backfill", lambda *a, **k: pytest.fail("ran"))
    assert cli.main(["--profile", "work", "backfill", "--days", "20", "--yes", "--dry-run"]) == 0


def test_cli_yes_runs_it(cli_env, capsys, monkeypatch):
    seen = {}

    def fake_run(profile, **kw):
        seen["plan"] = kw["plan"]
        return runner.RunResult("backfill", "ok", None, [1])

    monkeypatch.setattr(backfill, "run_backfill", fake_run)
    assert cli.main(["--profile", "work", "backfill", "--days", "20", "--yes", "--conversation", "C0TEST0001",
                     "--max-messages", "30"]) == 0
    assert seen["plan"].max_messages == 30 and [c["id"] for c in seen["plan"].conversations] == ["C0TEST0001"]
    assert "backfill: ok" in capsys.readouterr().out


def test_cli_requires_days_and_a_watched_conversation(cli_env, capsys):
    with pytest.raises(SystemExit):
        cli.main(["--profile", "work", "backfill"])
    assert cli.main(["--profile", "work", "backfill", "--days", "5", "--conversation", "C0TEST9999"]) == 2
