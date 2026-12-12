"""Runner follow-ups: partial sync, items touched, file writes, offline runs and the pre-batch sequence."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_comms_runner import (NOW, SELF, Clock, FakeLauncher, assume_online, claude_log, codex_log, conn,  # noqa: F401
                               db, env, fake_notify, rows)
from test_comms_runner import make_cfg as example_cfg

from eos_kb.comms import cli, ledger, runner, store

WATCH = ("C0TEST0101", "C0TEST0102", "C0TEST0103")
REAL_ONLINE = runner.default_online  # taken before the autouse fixture replaces it


def make_cfg(**caps: int):
    return example_cfg(watch=True, **caps)


def run(conn, env, tmp_path, job, *steps, cfg=None, online=True, now=NOW, **kwargs):
    fake = kwargs.pop("fake", None) or FakeLauncher(tmp_path, *steps)
    result = runner.run_job("work", job, cfg=cfg or make_cfg(), conn=conn, now=now, launcher=fake,
                            clock=kwargs.pop("clock", Clock()), environ=env, online=lambda: online, **kwargs)
    return result, fake


def synced(conn, *ids, at="2026-12-10T12:00:30Z"):
    with conn:
        for cid in ids:
            conn.execute("INSERT INTO conversations(id, source, name, cursor, last_synced_at) VALUES (?, 'chat', ?, '1', ?) "
                         "ON CONFLICT(id) DO UPDATE SET last_synced_at = excluded.last_synced_at", (cid, cid, at))


def tool_log(*calls, usage=(120, 30)) -> list[str]:
    """Claude stream with tool results: calls are (name, args, is_error)."""
    lines = []
    for i, (name, args, failed) in enumerate(calls):
        lines.append(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"tu{i}", "name": name, "input": args}]}}))
        lines.append(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"tu{i}", "is_error": failed, "content": "x"}]}}))
    lines.append(json.dumps({"type": "result", "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}))
    return lines


# Fix 2: a sync that could not read part of its watch list is partial, with what was skipped and why.

def test_example_context_passes_watch_ids_with_names(conn, env, tmp_path):
    _, fake = run(conn, env, tmp_path, "sync", {"before": lambda r: synced(conn, *WATCH)})
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert context["sources"]["chat"]["watch"] == [
        {"id": "C0TEST0101", "name": "platform"}, {"id": "C0TEST0102", "name": "data"},
        {"id": "C0TEST0103", "name": "infra"}]


def test_sync_that_reads_every_watch_entry_is_ok(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "sync", {"before": lambda r: synced(conn, *WATCH)})
    assert result.status == "ok" and rows(conn)[0]["status"] == "ok"


def test_sync_that_skips_watch_entries_is_partial_with_reasons(conn, env, tmp_path):
    synced(conn, "C0TEST0103", at="2026-12-09T12:00:00Z")  # read by an earlier run only

    def agent(request):
        synced(conn, "C0TEST0101")
        with conn:
            conn.execute("INSERT INTO sync_skips(run_id, conversation_id, reason, created_at) VALUES (?, ?, ?, ?)",
                         (request.comms_run_id, "C0TEST0102", "channel_not_found", "2026-12-10T12:00:10Z"))
    result, _ = run(conn, env, tmp_path, "sync", {"before": agent})
    assert result.status == "partial" and result.exit_code == 0
    note = rows(conn)[0]["note"]
    assert rows(conn)[0]["status"] == "partial"
    assert "read 1 of 3 watched" in note
    assert "C0TEST0102 (data): channel_not_found" in note and "C0TEST0103 (infra): not read, no reason given" in note


def test_status_shows_partial_sync_and_what_was_skipped(conn, env, tmp_path, capsys):
    run(conn, env, tmp_path, "sync", {"before": lambda r: synced(conn, "C0TEST0101", "C0TEST0102")})
    cli._status(make_cfg(), conn=conn)
    out = capsys.readouterr().out
    assert "sync: partial" in out and "C0TEST0103 (infra): not read, no reason given" in out


# Fix 3: items_touched counts the threads the agent saved.

def test_items_touched_counts_distinct_threads_saved(conn, env, tmp_path):
    log = tool_log(("mcp__eos__comms_thread_upsert", {"id": "T1"}, False),
                   ("mcp__eos__comms_thread_upsert", {"id": "T2"}, False),
                   ("mcp__eos__comms_thread_upsert", {"id": "T3"}, False),
                   ("mcp__eos__comms_triage_put", {"thread_id": "T1"}, False),
                   ("mcp__eos__comms_thread_upsert", {"id": "T4"}, True),
                   ("mcp__eos__comms_threads", {"untriaged": True}, False))
    run(conn, env, tmp_path, "sync", {"log": log, "before": lambda r: synced(conn, *WATCH)})
    assert rows(conn)[0]["items_touched"] == 3


def test_items_touched_counts_codex_calls_and_skips_failed_ones(conn, env, tmp_path):
    ok = {"id": "a", "type": "mcp_tool_call", "server": "eos", "tool": "comms_card_put",
          "arguments": {"thread_id": "T9"}, "status": "completed"}
    bad = {"id": "b", "type": "mcp_tool_call", "server": "eos", "tool": "comms_card_put",
           "arguments": {"thread_id": "T8"}, "status": "failed"}
    log = [json.dumps({"type": "item.started", "item": {**ok, "status": "in_progress"}}),
           json.dumps({"type": "item.completed", "item": ok}),
           json.dumps({"type": "item.started", "item": {**bad, "status": "in_progress"}}),
           json.dumps({"type": "item.completed", "item": bad}),
           json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})]
    run(conn, env, tmp_path, "card_research", {"log": log})
    assert rows(conn)[0]["items_touched"] == 1


def test_items_touched_counts_link_put_and_it_is_not_a_post(conn, env, tmp_path):
    log = tool_log(("mcp__eos__comms_link_put", {"thread_id": "T1", "other_id": "T2"}, False),
                   ("mcp__eos__comms_link_put", {"thread_id": "T3", "other_id": "T2"}, False))
    run(conn, env, tmp_path, "card_research", {"log": log})
    row = rows(conn)[0]
    assert row["items_touched"] == 2 and row["status"] != "violated"


# Fix 4: source text may leave the agent only through the comms tools.

@pytest.mark.parametrize("call", [
    ("Write", {"file_path": "/tmp/digest.txt", "content": "x"}),
    ("Edit", {"file_path": "notes.md", "old_string": "a", "new_string": "b"}),
    ("Bash", {"command": "python3 -I /tmp/d.py in.json > /tmp/tech_infra.txt"}),
    ("Bash", {"command": "cat > /tmp/comms_digest.py <<'EOF'\nprint(1)\nEOF"}),
    ("Bash", {"command": "echo x | tee -a notes.txt"}),
    ("Bash", {"command": "echo x >>~/out.txt"}),
])
def test_file_written_outside_the_run_dir_is_violated(conn, env, tmp_path, call):
    result, _ = run(conn, env, tmp_path, "light_check", {"log": claude_log(call)})
    assert result.status == "violated" and "outside its run directory" in rows(conn)[0]["note"]


def test_codex_file_change_outside_the_run_dir_is_violated(conn, env, tmp_path):
    item = {"id": "f", "type": "file_change", "changes": [{"path": "/tmp/x.txt", "kind": "add"}]}
    log = [json.dumps({"type": "item.completed", "item": item}),
           json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})]
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log})
    assert result.status == "violated"


def test_writes_inside_the_run_dir_and_to_dev_null_are_allowed(conn, env, tmp_path):
    log = claude_log(("Write", {"file_path": str(tmp_path / "handoff.json"), "content": "{}"}),
                     ("Bash", {"command": f"ls 2>/dev/null; echo ok > {tmp_path}/note.txt; ls 2>&1 >/dev/null"}),
                     ("Bash", {"command": "test 1 -gt 0 && echo '>' x"}))
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log})
    assert result.status == "ok", rows(conn)[0]["note"]


# Fix 6: offline runs are skipped, use no cap, are never retried, and a skipped batch catches up.

def test_offline_run_is_skipped_without_launch_cap_or_retry(conn, env, tmp_path):
    result, fake = run(conn, env, tmp_path, "sync", online=False)
    assert result.status == "skipped_offline" and result.exit_code == 0 and not fake.requests
    (row,) = rows(conn)
    assert row["status"] == "skipped_offline" and row["harness"] is None
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", NOW) == 0


def test_offline_batch_is_sent_on_the_next_online_check_within_the_window(conn, env, tmp_path, fake_notify):
    run(conn, env, tmp_path, "batch_notify", online=False)
    post = claude_log(("mcp__slack__slack_send_message", {"channel_id": SELF, "text": "x"}))
    result, fake = run(conn, env, tmp_path, "light_check", {"log": claude_log()}, {"log": post},
                       now=NOW + timedelta(hours=2, minutes=59))
    assert [r.job for r in fake.requests] == ["light_check", "batch_notify"]
    assert [(r["job"], r["status"]) for r in rows(conn)] == [
        ("batch_notify", "skipped_offline"), ("light_check", "ok"), ("batch_notify", "ok")]
    assert "late batch" in (result.note or "")
    # Sent once: the next online check does not send it again.
    _, again = run(conn, env, tmp_path, "light_check", now=NOW + timedelta(hours=3))
    assert [r.job for r in again.requests] == ["light_check"]


def test_offline_batch_older_than_the_window_folds_into_the_next_batch(conn, env, tmp_path):
    run(conn, env, tmp_path, "batch_notify", online=False)
    _, fake = run(conn, env, tmp_path, "light_check", now=NOW + timedelta(hours=3, minutes=1))
    assert [r.job for r in fake.requests] == ["light_check"]


def test_offline_catch_up_window_is_configurable(conn, env, tmp_path):
    cfg = make_cfg()
    cfg = replace(cfg, delivery=replace(cfg.delivery, offline_catch_up_hours=1))
    run(conn, env, tmp_path, "batch_notify", cfg=cfg, online=False)
    _, fake = run(conn, env, tmp_path, "light_check", cfg=cfg, now=NOW + timedelta(minutes=61))
    assert [r.job for r in fake.requests] == ["light_check"]


def test_offline_batch_with_nothing_to_send_launches_nothing_on_catch_up(conn, env, tmp_path, fake_notify):
    run(conn, env, tmp_path, "batch_notify", online=False)
    fake_notify.text = None
    _, fake = run(conn, env, tmp_path, "light_check", now=NOW + timedelta(hours=1))
    assert [r.job for r in fake.requests] == ["light_check"]
    assert rows(conn)[-1]["status"] == "skipped_empty"


def test_default_connectivity_check_reports_offline_when_nothing_connects(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("no route")
    monkeypatch.setattr(runner.socket, "create_connection", refuse)
    assert REAL_ONLINE({}) is False
    seen = []

    def accept(address, timeout):
        seen.append(address)
        return type("S", (), {"close": lambda s: None})()
    monkeypatch.setattr(runner.socket, "create_connection", accept)
    assert REAL_ONLINE({}) is True
    assert REAL_ONLINE({"EOS_COMMS_CONNECTIVITY_HOSTS": "example.invalid:443"}) is True
    assert seen[-1] == ("example.invalid", 443)


# Fix 7: the pre-batch jobs run as one ordered sequence that ends in batch_notify.

class SleepClock(Clock):
    def __init__(self) -> None:
        super().__init__()
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.w += seconds


def test_pre_batch_runs_in_order_and_ends_in_batch_notify(conn, env, tmp_path):
    post = claude_log(("mcp__slack__slack_send_message", {"channel_id": SELF}))
    fake = FakeLauncher(tmp_path, {"before": lambda r: synced(conn, *WATCH)}, {}, {}, {"log": post})
    start = NOW.replace(hour=4, minute=10)  # 09:40 in Asia/Kolkata, 20 minutes before the 10:00 batch
    clock = SleepClock()
    results = runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=start, launcher=fake, clock=clock,
                                   environ=env, online=lambda: True)
    assert [r.job for r in fake.requests] == ["sync", "triage", "card_research", "batch_notify"]
    assert [r.status for r in results] == ["ok", "ok", "ok", "ok"]
    # It waits for the batch time before batch_notify; the fake clock moved 4 x 5 s.
    assert len(clock.slept) == 1 and 1100 <= clock.slept[0] < 1200


def test_pre_batch_stops_after_a_violation(conn, env, tmp_path):
    bad = claude_log(("mcp__slack__slack_send_message", {"channel_id": "C0TEST0009"}))
    fake = FakeLauncher(tmp_path, {"log": bad})
    results = runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=SleepClock(),
                                   environ=env, online=lambda: True)
    assert [r.status for r in results] == ["violated"] and len(fake.requests) == 1


def test_pre_batch_offline_skips_every_step_and_the_batch_catches_up_later(conn, env, tmp_path):
    fake = FakeLauncher(tmp_path)
    results = runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=SleepClock(),
                                   environ=env, online=lambda: False)
    assert [r.status for r in results] == ["skipped_offline"] * 4 and not fake.requests
    assert runner.pending_offline_batch(conn, make_cfg(), NOW + timedelta(hours=1)) is True


def test_cli_runs_pre_batch(monkeypatch, capsys):
    calls = []

    def fake_seq(profile, **kwargs):
        calls.append(profile)
        return [runner.RunResult("sync", "partial", "read 1 of 3 watched"), runner.RunResult("triage", "ok")]
    monkeypatch.setattr(cli, "run_pre_batch", fake_seq)
    monkeypatch.setattr(store, "open_store", lambda profile: type("C", (), {"close": lambda s: None})())
    code = cli._run(type("A", (), {"job": "pre_batch", "dry": False})(), make_cfg())
    out = capsys.readouterr().out
    assert code == 0 and calls == ["work"] and "sync: partial" in out and "triage: ok" in out


# Review fixes.

@pytest.mark.parametrize("command", [
    "/bin/zsh -lc 'echo digest > /tmp/leak.txt'",
    '/bin/bash -c "cat notes | tee /tmp/leak.txt"',
    "zsh -lc 'printf x >> out.txt'",
])
def test_codex_wrapped_shell_write_outside_the_run_dir_is_violated(conn, env, tmp_path, command):
    item = {"id": "c", "type": "command_execution", "command": command}
    log = [json.dumps({"type": "item.completed", "item": item}),
           json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})]
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log})
    assert result.status == "violated"


def test_quoted_targets_inside_the_run_dir_and_comparisons_are_allowed(conn, env, tmp_path):
    log = claude_log(("Bash", {"command": f"cat > \"{tmp_path}/handoff.json\" <<'EOF'\n{{}}\nEOF"}),
                     ("Bash", {"command": f"echo x | tee -a '{tmp_path}/h.json'"}),
                     ("Bash", {"command": "[[ 3 > 2 ]] && echo $(( 4 > 1 ))"}),
                     ("command_execution", {"command": f"/bin/zsh -lc 'echo ok > {tmp_path}/n.txt'"}))
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log})
    assert result.status == "ok", rows(conn)[0]["note"]


def test_quoted_target_outside_is_named_in_the_note(conn, env, tmp_path):
    run(conn, env, tmp_path, "light_check", {"log": claude_log(("Bash", {"command": "echo x > '/tmp/a b.txt'"}))})
    assert "/tmp/a b.txt" in rows(conn)[0]["note"]


def test_multiedit_outside_the_run_dir_is_violated(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "light_check", {"log": claude_log(("MultiEdit", {"file_path": "/tmp/x", "edits": []}))})
    assert result.status == "violated"


def test_pre_batch_step_error_is_recorded_and_the_sequence_goes_on(conn, env, tmp_path, monkeypatch):
    real = runner._skill_text

    def broken(job, environ):
        if job.name == "triage":
            raise runner.CommsError("skill: cannot read x", "jobs.triage.skill")
        return real(job, environ)
    monkeypatch.setattr(runner, "_skill_text", broken)
    fake = FakeLauncher(tmp_path, {"before": lambda r: synced(conn, *WATCH)}, {},
                        {"log": claude_log(("mcp__slack__slack_send_message", {"channel_id": SELF}))})
    results = runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=SleepClock(),
                                   environ=env, online=lambda: True)
    assert [(r.job, r.status) for r in results] == [("sync", "ok"), ("triage", "failed"),
                                                     ("card_research", "ok"), ("batch_notify", "ok")]
    assert ("triage", "failed") in [(r["job"], r["status"]) for r in rows(conn)]


def test_catch_up_rechecks_pending_inside_the_lock(conn, env, tmp_path, monkeypatch):
    run(conn, env, tmp_path, "batch_notify", online=False)
    calls = []
    real = runner.pending_offline_batch

    def pending(c, cfg, now):
        calls.append(now)
        if len(calls) == 2:  # another job sent the batch while we waited for the lock
            ledger.record_outcome(c, "batch_notify", "ok", now=now)
        return real(c, cfg, now)
    monkeypatch.setattr(runner, "pending_offline_batch", pending)
    _, fake = run(conn, env, tmp_path, "light_check", now=NOW + timedelta(hours=1))
    assert [r.job for r in fake.requests] == ["light_check"] and len(calls) == 2
