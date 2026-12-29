from __future__ import annotations

import fcntl
import json
import sqlite3
import sys
import threading
import types
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from eos_kb.comms import jev_gate, launch, ledger, runner, store
from eos_kb.comms.config import JobConfig, parse_config
from eos_kb.comms.launch import LaunchOutcome, LaunchRequest

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
SELF = "C0TEST0001"
OTHER = "C0TEST0009"


def make_cfg(watch: bool = False, **caps: int):
    """The example config. Without watch, sync has no watch list, so coverage never makes it partial."""
    data = yaml.safe_load((REPO / "configs" / "comms" / "comms.example.yaml").read_text())
    if not watch:
        data["sources"]["chat"]["watch"] = []
    if caps:
        data["harness"]["daily_caps"] = caps
    return parse_config(data, profile="work")


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "state" / "comms.sqlite3"


@pytest.fixture()
def conn(db: Path):
    connection = store.connect(db)
    yield connection
    connection.close()


@pytest.fixture()
def env(tmp_path: Path) -> dict[str, str]:
    return {"EOS_ROOT": str(REPO), "HOME": str(tmp_path / "home")}


@pytest.fixture(autouse=True)
def assume_online(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never open a network connection; offline behaviour has its own tests."""
    monkeypatch.setattr(runner, "default_online", lambda environ: True)


@pytest.fixture(autouse=True)
def fake_notify(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    state = types.SimpleNamespace(text="2 pending. Asks: 2. Decisions: 0. Waiting on others: 0.", ids=["1", "2"])
    module = types.ModuleType("eos_kb.comms.notify")

    def batch_message(conn, cfg, *, now):
        return state.text, list(state.ids) if state.text else []

    def record_notification(conn, kind, item_ids, channel, body, *, now):
        with conn:
            cur = conn.execute(
                "INSERT INTO notifications(kind, sent_at, item_ids_json, channel, body) VALUES (?,?,?,?,?)",
                (kind, store.iso(now), json.dumps(item_ids), channel, body))
        return cur.lastrowid

    state.urgent = []
    module.urgent_messages = lambda conn, cfg, *, now: list(state.urgent)
    module.batch_message, module.record_notification = batch_message, record_notification
    monkeypatch.setitem(sys.modules, "eos_kb.comms.notify", module)
    return state


class Clock:
    def __init__(self, wall_step: float = 5.0, mono_step: float = 5.0) -> None:
        self.w, self.m, self.ws, self.ms = 1000.0, 50.0, wall_step, mono_step

    def wall(self) -> float:
        value, self.w = self.w, self.w + self.ws
        return value

    def mono(self) -> float:
        value, self.m = self.m, self.m + self.ms
        return value


CHAT_TOOLS = ("mcp__claude_ai_Slack__slack_read_channel", "mcp__claude_ai_Slack__slack_read_thread",
              "mcp__claude_ai_Slack__slack_send_message")


def claude_log(*uses, usage=(120, 30), error: str | None = None) -> list[str]:
    # a run where the chat connector is up: its tools are listed at start
    lines = [json.dumps({"type": "system", "subtype": "init", "tools": list(CHAT_TOOLS)})]
    for name, args in uses:
        lines.append(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": name, "input": args}]}}))
    if error:
        lines.append(json.dumps({"type": "result", "is_error": True, "result": error}))
    else:
        lines.append(json.dumps({"type": "result", "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}))
    return lines


def codex_log(*calls, usage=(80, 20)) -> list[str]:
    lines = ["not json noise", json.dumps({"type": "thread.started", "thread_id": "T"})]
    for i, (server, tool, args) in enumerate(calls):
        item = {"id": f"i{i}", "type": "mcp_tool_call", "server": server, "tool": tool, "arguments": args}
        lines += [json.dumps({"type": "item.started", "item": item}),
                  json.dumps({"type": "item.completed", "item": item})]
    lines.append(json.dumps({"type": "turn.completed", "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}))
    return lines


class FakeLauncher:
    def __init__(self, tmp_path: Path, *steps: dict) -> None:
        self.tmp, self.steps, self.requests = tmp_path, list(steps), []

    def __call__(self, request: LaunchRequest) -> LaunchOutcome:
        n = len(self.requests)
        self.requests.append(request)
        step = self.steps[min(n, len(self.steps) - 1)] if self.steps else {}
        if step.get("before"):
            step["before"](request)
        log = self.tmp / f"agent-{n}.log"
        log.write_text("\n".join(step.get("log", claude_log())) + "\n")
        return LaunchOutcome(f"agent-run-{n}", step.get("exit", 0), step.get("timed_out", False), log)


def run(conn, env, tmp_path, job, *steps, cfg=None, **kwargs):
    fake = FakeLauncher(tmp_path, *steps)
    result = runner.run_job("work", job, cfg=cfg or make_cfg(), conn=conn, now=NOW, launcher=fake,
                            clock=kwargs.pop("clock", Clock()), environ=env, **kwargs)
    return result, fake


def rows(conn):
    return conn.execute("SELECT * FROM runs ORDER BY id").fetchall()


def usage_cfg():
    cfg = make_cfg()
    return replace(cfg, jobs={**cfg.jobs,
        "usage_snapshot": JobConfig("usage_snapshot", "daily 23:55", "code"),
        "usage_report": JobConfig("usage_report", "weekly fri 09:00", "agent", size="small",
                                  skill="comms-usage-report", post="self_channel_only",
                                  requires=("chat.post",), fallback=False)})


def test_usage_snapshot_runs_script_without_an_agent(conn, env, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "_usage_output", lambda *args: calls.append(args) or "")
    result, fake = run(conn, env, tmp_path, "usage_snapshot", cfg=usage_cfg())
    assert result.status == "ok" and not fake.requests and len(calls) == 1
    assert rows(conn)[0]["harness"] is None


@pytest.mark.parametrize("name", ["usage_snapshot", "usage_report"])
@pytest.mark.parametrize("failure", [OSError(), runner.subprocess.CalledProcessError(1, ["report"]),
                                    runner.subprocess.TimeoutExpired(["report"], 1)])
def test_usage_script_failure_is_recorded_without_launch(conn, env, tmp_path, monkeypatch, name, failure):
    def fail(*args):
        raise failure
    monkeypatch.setattr(runner, "_usage_output", fail)
    result, fake = run(conn, env, tmp_path, name, cfg=usage_cfg())
    assert result.status == "failed" and not fake.requests
    assert len(rows(conn)) == 1 and rows(conn)[0]["status"] == "failed"


@pytest.mark.parametrize("channel,status", [(SELF, "ok"), (OTHER, "violated")])
def test_usage_report_passes_prepared_text_to_one_guarded_run(conn, env, tmp_path, monkeypatch, channel, status):
    text = "Agent use\n  model units: 123\n"
    monkeypatch.setattr(runner, "_usage_output", lambda *args: text)
    log = claude_log((CHAT_TOOLS[-1], {"channel_id": channel, "text": text}))
    result, fake = run(conn, env, tmp_path, "usage_report", {"log": log}, cfg=usage_cfg())
    assert result.status == status and len(fake.requests) == 1
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert context["report_text"] == text and context["post"] == "self_channel_only"
    assert fake.requests[0].model == "small-model"


def test_usage_report_rate_limit_never_retries(conn, env, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_usage_output", lambda *args: "prepared")
    result, fake = run(conn, env, tmp_path, "usage_report",
                       {"log": claude_log(error="rate limit"), "exit": 1}, cfg=usage_cfg())
    assert result.status == "failed" and len(fake.requests) == len(rows(conn)) == 1


@pytest.mark.parametrize("name,command", [("usage_snapshot", "snapshot"), ("usage_report", "week")])
def test_usage_script_arguments(env, tmp_path, monkeypatch, name, command):
    from eos_kb import remote_agents

    calls = []
    monkeypatch.setattr(remote_agents, "_codex_home", lambda profile: tmp_path / "codex")
    monkeypatch.setattr(remote_agents, "_runs_root", lambda profile: tmp_path / "runs")
    monkeypatch.setattr(runner.subprocess, "run", lambda args, **kw:
                        calls.append((args, kw)) or types.SimpleNamespace(stdout="prepared"))
    job = replace(usage_cfg().jobs[name], baseline=str(tmp_path / "baseline.md"))
    assert runner._usage_output(job, "work", env) == "prepared"
    args, options = calls[0]
    assert args[:3] == [sys.executable, str(REPO / "scripts/eos-launch-report"), command]
    assert args[args.index("--claude-dir") + 1] == str(Path(env["HOME"]) / ".claude-work")
    assert args[args.index("--codex-home") + 1] == str(tmp_path / "codex")
    assert args[args.index("--runs-dir") + 1] == str(tmp_path / "runs")
    assert ("--baseline" in args) == (name == "usage_report")
    assert options["check"] is True and options["timeout"] == 1200


def test_ok_run_writes_ledger_row_with_tokens_and_prompt(conn, env, tmp_path):
    result, fake = run(conn, env, tmp_path, "sync")
    assert result.status == "ok" and result.exit_code == 0
    (row,) = rows(conn)
    assert (row["job"], row["harness"], row["model"], row["status"], row["attempt"]) == ("sync", "claude", "small-model", "ok", 1)
    assert (row["tokens_in"], row["tokens_out"], row["agent_run_id"], row["exit"]) == (120, 30, "agent-run-0", 0)
    request = fake.requests[0]
    assert request.name == "comms-sync" and request.comms_run_id == row["id"]
    assert "# comms-sync" in request.prompt
    context = json.loads(request.prompt.split("```json\n")[1].split("\n```")[0])
    assert context["comms_run_id"] == row["id"] and context["self_channel"] == SELF
    assert context["post"] == "none" and context["sources"]["chat"]["watch"] == []
    assert context["delivery_timezone"] == "Asia/Kolkata" and context["now"] == "2026-12-10T12:00:00Z"


def test_mid_size_job_uses_mid_model(conn, env, tmp_path):
    run(conn, env, tmp_path, "card_research")
    assert rows(conn)[0]["model"] == "mid-model"


def test_daily_cap_uses_fallback(conn, env, tmp_path):
    cfg = make_cfg(claude=2, codex=20)
    for _ in range(2):
        ledger.start_run(conn, "sync", "claude", None, now=NOW)
    result, fake = run(conn, env, tmp_path, "sync", cfg=cfg)
    assert result.status == "ok" and fake.requests[0].agent == "codex" and fake.requests[0].model is None
    assert rows(conn)[-1]["harness"] == "codex"


def test_skipped_rows_do_not_count_toward_cap(conn):
    for status in ("skipped_cap", "skipped_empty", "skipped_locked", "not_built"):
        ledger.record_outcome(conn, "sync", status, harness="claude", now=NOW)
    ledger.start_run(conn, "sync", "claude", None, now=NOW - timedelta(days=1))
    ledger.start_run(conn, "sync", "claude", None, now=NOW)
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", NOW) == 1


def test_runs_today_uses_delivery_timezone(conn):
    late = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)  # 00:30 next day in Kolkata
    ledger.start_run(conn, "sync", "claude", None, now=late)
    assert ledger.runs_today(conn, "claude", "UTC", late) == 1
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", late) == 1
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", late - timedelta(hours=2)) == 0


def test_cap_without_fallback_is_skipped(conn, env, tmp_path):
    cfg = make_cfg(claude=1, codex=1)
    ledger.start_run(conn, "sync", "claude", None, now=NOW)
    ledger.start_run(conn, "sync", "codex", None, now=NOW)
    result, fake = run(conn, env, tmp_path, "sync", cfg=cfg)
    assert result.status == "skipped_cap" and result.exit_code == 0 and not fake.requests
    assert rows(conn)[-1]["status"] == "skipped_cap"
    # job with fallback disabled
    cfg2 = make_cfg(claude=1, codex=20)
    cfg2 = replace(cfg2, jobs={**cfg2.jobs, "sync": replace(cfg2.jobs["sync"], fallback=False)})
    result, fake = run(conn, env, tmp_path, "sync", cfg=cfg2)
    assert result.status == "skipped_cap" and not fake.requests


def test_rate_limit_retries_once_on_fallback(conn, env, tmp_path):
    first = {"log": claude_log(error="usage limit reached"), "exit": 1}
    result, fake = run(conn, env, tmp_path, "sync", first, {"log": codex_log(("slack", "slack_read_channel", {}))})
    assert result.status == "ok" and len(result.run_ids) == 2
    a, b = rows(conn)
    assert (a["attempt"], a["harness"], a["status"], b["attempt"], b["harness"], b["status"]) == (1, "claude", "failed", 2, "codex", "ok")
    assert "rate limited" in a["note"]
    assert (b["tokens_in"], b["tokens_out"]) == (80, 20)


def test_fallback_also_rate_limited_stops_after_two_rows(conn, env, tmp_path):
    step = {"log": ["Error: 429 Too Many Requests"], "exit": 1}
    result, fake = run(conn, env, tmp_path, "sync", step, step)
    assert result.status == "failed" and len(rows(conn)) == 2 and len(fake.requests) == 2


def test_rate_limit_with_no_fallback_does_not_retry(conn, env, tmp_path):
    cfg = make_cfg()
    cfg = replace(cfg, jobs={**cfg.jobs, "sync": replace(cfg.jobs["sync"], fallback=False)})
    step = {"log": claude_log(error="rate limit"), "exit": 1}
    result, fake = run(conn, env, tmp_path, "sync", step, cfg=cfg)
    assert result.status == "failed" and len(rows(conn)) == 1


def test_rate_limit_text_in_a_successful_run_is_not_a_retry(conn, env, tmp_path):
    result, fake = run(conn, env, tmp_path, "sync", {"log": ["we discussed rate limit design"] + claude_log()})
    assert result.status == "ok" and len(rows(conn)) == 1


@pytest.mark.parametrize("log", [
    claude_log(("mcp__slack__slack_send_message", {"channel_id": OTHER, "text": "hi"})),
    codex_log(("slack", "slack_send_message", {"channel_id": OTHER, "text": "hi"})),
    claude_log(("Bash", {"command": "curl https://slack.com/api/chat.postMessage -d x"})),
])
def test_post_outside_self_channel_is_violated(conn, env, tmp_path, log):
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log})
    assert result.status == "violated" and result.exit_code == 1
    row = rows(conn)[0]
    assert row["status"] == "violated" and ("write outside" in row["note"] or "shell command" in row["note"])


def test_codex_form_violation_on_cap_fallback(conn, env, tmp_path):
    cfg = make_cfg(claude=1, codex=20)
    ledger.start_run(conn, "x", "claude", None, now=NOW)
    log = codex_log(("slack", "slack_send_message", {"channel_id": OTHER}))
    result, fake = run(conn, env, tmp_path, "light_check", {"log": log}, cfg=cfg)
    assert fake.requests[0].agent == "codex" and result.status == "violated"


def test_sync_posting_to_self_channel_is_violated(conn, env, tmp_path):
    log = claude_log(("mcp__slack__slack_send_message", {"channel_id": SELF, "text": "x"}))
    result, _ = run(conn, env, tmp_path, "sync", {"log": log})
    assert result.status == "violated"


def test_comms_tools_are_never_violations(conn, env, tmp_path):
    log = claude_log(("mcp__eos__comms_notification_record", {"kind": "batch", "channel": SELF}),
                     ("mcp__eos__comms_thread_upsert", {"id": "T1"}))
    result, _ = run(conn, env, tmp_path, "sync", {"log": log})
    assert result.status == "ok"


def test_batch_notify_posting_to_self_channel_records_notification(conn, env, tmp_path, fake_notify):
    log = claude_log(("mcp__slack__slack_send_message", {"channel_id": SELF, "text": fake_notify.text}))
    result, fake = run(conn, env, tmp_path, "batch_notify", {"log": log})
    assert result.status == "ok"
    note = conn.execute("SELECT * FROM notifications").fetchall()
    assert len(note) == 1 and note[0]["kind"] == "batch" and note[0]["channel"] == SELF
    assert json.loads(note[0]["item_ids_json"]) == ["1", "2"] and note[0]["body"] == fake_notify.text
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert context["batch_text"] == fake_notify.text and context["card_ids"] == ["1", "2"]


def test_batch_notify_does_not_double_record_when_agent_recorded(conn, env, tmp_path, fake_notify):
    def agent_records(request):
        with conn:
            conn.execute("INSERT INTO notifications(kind, sent_at, item_ids_json, channel, body) VALUES "
                         "('batch', '2026-12-10T12:00:05Z', '[]', ?, 'x')", (SELF,))
    log = claude_log(("mcp__slack__slack_send_message", {"channel_id": SELF}))
    run(conn, env, tmp_path, "batch_notify", {"log": log, "before": agent_records})
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 1


def test_batch_notify_violation_records_nothing(conn, env, tmp_path):
    log = claude_log(("mcp__slack__slack_send_message", {"channel_id": OTHER}))
    result, _ = run(conn, env, tmp_path, "batch_notify", {"log": log})
    assert result.status == "violated"
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0


def test_empty_batch_launches_nothing(conn, env, tmp_path, fake_notify):
    fake_notify.text = None
    result, fake = run(conn, env, tmp_path, "batch_notify")
    assert result.status == "skipped_empty" and not fake.requests
    assert rows(conn)[0]["status"] == "skipped_empty"


def test_timeout(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "sync", {"timed_out": True, "exit": None})
    assert result.status == "timeout" and result.exit_code == 1
    assert rows(conn)[0]["status"] == "timeout"


def test_system_sleep_marks_failed(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "sync", clock=Clock(wall_step=900.0, mono_step=5.0))
    assert result.status == "failed" and "system slept during run" in rows(conn)[0]["note"]
    row = rows(conn)[0]
    assert row["ended_at"] == "2026-12-10T12:15:00Z"


def test_killed_mid_sync_keeps_first_cursor(conn, env, tmp_path, db):
    def agent(request):
        other = store.connect(db)
        with other:
            other.execute("INSERT INTO conversations(id, source, name, cursor) VALUES ('C0TEST0001','chat','platform','1')")
        other.close()
    result, _ = run(conn, env, tmp_path, "sync", {"before": agent, "exit": 137})
    assert result.status == "failed"
    assert conn.execute("SELECT cursor FROM conversations WHERE id='C0TEST0001'").fetchone()[0] == "1"


def test_lock_held_is_skipped_locked(conn, env, tmp_path, db):
    path = runner.lock_path(conn, "work", "sync", env)
    assert path.parent == db.parent
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result, fake = run(conn, env, tmp_path, "sync")
    assert result.status == "skipped_locked" and not fake.requests
    assert rows(conn)[0]["status"] == "skipped_locked"
    result, _ = run(conn, env, tmp_path, "sync")  # lock released
    assert result.status == "ok"


def test_two_different_jobs_write_the_store_at_once(db, env, tmp_path):
    store.connect(db).close()
    barrier = threading.Barrier(2, timeout=10)
    results: dict[str, str] = {}

    def agent(request):
        barrier.wait()
        other = store.connect(db)
        with other:
            for i in range(20):
                other.execute("INSERT INTO conversations(id, source, name) VALUES (?, 'chat', 'x')", (f"C0TEST{i:04d}",))
        other.close()

    def work(job: str) -> None:
        connection = store.connect(db)
        if job == "text_expiry":
            barrier.wait()
            with connection:
                for i in range(20):
                    connection.execute("INSERT INTO threads(id, conversation_id, text, text_expires_at) VALUES (?, 'c', 't', '2020-01-01T00:00:00Z')", (f"T{i}",))
        fake = FakeLauncher(tmp_path, {"before": agent})
        results[job] = runner.run_job("work", job, cfg=make_cfg(), conn=connection, now=NOW, launcher=fake,
                                      clock=Clock(), environ=env).status
        connection.close()

    threads = [threading.Thread(target=work, args=(j,)) for j in ("sync", "text_expiry")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == {"sync": "ok", "text_expiry": "ok"}


def test_dry_run_launches_nothing_and_writes_no_row(conn, env, tmp_path):
    result, fake = run(conn, env, tmp_path, "sync", dry=True, cfg=make_cfg(watch=True))
    assert not fake.requests and rows(conn) == []
    plan = result.plan
    assert plan["agent"] == "claude" and plan["model"] == "small-model" and plan["status"] == "would_run"
    assert plan["conversations"]["chat"]["watch"][0] == {"id": "C0TEST0101", "name": "platform"}
    assert "-p" in plan["command"] and not any(len(part) > 200 for part in plan["command"])


def test_dry_batch_notify_shows_batch_text_and_empty_skips(conn, env, tmp_path, fake_notify):
    result, _ = run(conn, env, tmp_path, "batch_notify", dry=True)
    assert result.plan["batch_text"] == fake_notify.text and rows(conn) == []
    fake_notify.text = None
    result, _ = run(conn, env, tmp_path, "batch_notify", dry=True)
    assert result.status == "skipped_empty"


def test_dry_codex_plan_has_skip_git_flag(conn, env, tmp_path):
    cfg = make_cfg(claude=1, codex=20)
    ledger.start_run(conn, "x", "claude", None, now=NOW)
    result, _ = run(conn, env, tmp_path, "sync", cfg=cfg, dry=True)
    assert result.plan["agent"] == "codex" and "--skip-git-repo-check" in result.plan["command"]


def test_text_expiry_runs_as_code(conn, env, tmp_path):
    with conn:
        conn.execute("INSERT INTO threads(id, conversation_id, text, text_expires_at, state) VALUES "
                     "('T1','c','hello','2026-12-01T00:00:00Z','open_ask'),('T2','c','keep','2027-01-01T00:00:00Z','open_ask')")
    result, fake = run(conn, env, tmp_path, "text_expiry")
    assert result.status == "ok" and not fake.requests
    assert conn.execute("SELECT text FROM threads WHERE id='T1'").fetchone()[0] is None
    assert conn.execute("SELECT text FROM threads WHERE id='T2'").fetchone()[0] == "keep"
    row = rows(conn)[0]
    assert (row["harness"], row["items_touched"], row["status"]) == (None, 1, "ok")


@pytest.mark.parametrize("job", ["watch_refresh", "store_check"])
def test_unbuilt_jobs_are_not_built(conn, env, tmp_path, job):
    result, fake = run(conn, env, tmp_path, job)
    assert result.status == "not_built" and result.exit_code == 0 and not fake.requests
    assert rows(conn)[0]["status"] == "not_built"
    dry, _ = run(conn, env, tmp_path, job, dry=True)
    assert dry.status == "not_built" and len(rows(conn)) == 1


def test_triage_passes_jev_hints(conn, env, tmp_path, monkeypatch):
    seen = {}

    def fake_first_pass(cfg, profile, threads, environ=None):
        seen["threads"] = threads
        return {"T1": "asks"}

    monkeypatch.setattr(jev_gate, "triage_first_pass", fake_first_pass)
    with conn:
        conn.execute("INSERT INTO conversations(id, source) VALUES ('c','chat')")
        conn.execute("INSERT INTO threads(id, conversation_id, text) VALUES ('T1','c','please review'),('T2','c',NULL)")
    _, fake = run(conn, env, tmp_path, "triage")
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert context["jev_hints"] == {"T1": "asks"}
    assert [t["id"] for t in seen["threads"]] == ["T1"] and seen["threads"][0]["source"] == "chat"


def test_unknown_job_is_an_error(conn, env, tmp_path):
    from eos_kb.comms.errors import CommsError
    with pytest.raises(CommsError):
        run(conn, env, tmp_path, "nope")


def test_default_launcher_passes_skip_git_flag_for_codex_and_stops_on_timeout(tmp_path, monkeypatch):
    from eos_kb import remote_agents as agents

    calls: dict = {}
    run_dir = tmp_path / "rd" / "r1"
    run_dir.mkdir(parents=True)

    def fake_start(profile, **kwargs):
        calls["start"] = kwargs
        (run_dir / "exit_code").write_text("0\n")
        return {"run_id": "r1", "pid": None}

    monkeypatch.setattr(agents, "start_remote_agent", fake_start)
    monkeypatch.setattr(agents, "_runs_root", lambda profile: run_dir.parent)
    monkeypatch.setattr(agents, "stop_remote_agent", lambda profile, run_id=None: calls.setdefault("stopped", run_id))
    launcher = launch.make_default_launcher({"EOS_COMMS_POLL_SECONDS": "0.01", "EOS_COMMS_NO_CAFFEINATE": "1"})
    request = LaunchRequest("work", "sync", "comms-sync", "p", "codex", None, 5.0, 1)
    outcome = launcher(request)
    assert calls["start"]["skip_git_repo_check"] is True and calls["start"]["force_new"] is True
    assert calls["start"]["name"] == "comms-sync"
    assert outcome == LaunchOutcome("r1", 0, False, run_dir / "output.log")
    launcher(LaunchRequest("work", "sync", "comms-sync", "p", "claude", "m", 5.0, 1))
    assert calls["start"]["skip_git_repo_check"] is False and calls["start"]["model"] == "m"
    (run_dir / "exit_code").unlink()
    monkeypatch.setattr(agents, "start_remote_agent", lambda profile, **kw: {"run_id": "r1", "pid": None})
    timed = launcher(LaunchRequest("work", "sync", "comms-sync", "p", "claude", None, 0.05, 1))
    assert timed.timed_out and calls["stopped"] == "r1"


def context_of(request):
    return json.loads(request.prompt.split("```json\n")[1].split("\n```")[0])


def test_allowed_targets_come_only_from_config(conn):
    cfg = make_cfg()
    with conn:
        conn.execute("INSERT INTO conversations(id, source, name, watch_state) VALUES (?,?,?,?)",
                     ("D0TEST0042", "slack", "self-dm", "excluded"))
    assert runner.allowed_targets(conn, cfg) == {SELF}
    cfg = replace(cfg, self_channel="#" + SELF)
    assert runner.allowed_targets(conn, cfg) == {SELF}
    cfg = replace(cfg, self_channel="self-dm")
    assert runner.allowed_targets(conn, cfg) == {"self-dm"}


def test_post_to_stored_row_with_self_name_is_violated(conn, env, tmp_path):
    with conn:
        conn.execute("INSERT INTO conversations(id, source, name, watch_state) VALUES (?,?,?,?)",
                     ("D0TEST0042", "slack", "self-dm", "excluded"))
    cfg = replace(make_cfg(), self_channel="self-dm")
    log = claude_log(("mcp__slack__slack_send_message", {"channel_id": "D0TEST0042", "text": "x"}))
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log}, cfg=cfg)
    assert result.status == "violated"


def test_light_check_context_has_urgent_to_announce(conn, env, tmp_path, fake_notify):
    fake_notify.urgent = [("T1", "urgent one")]
    _, fake = run(conn, env, tmp_path, "light_check")
    assert context_of(fake.requests[0])["urgent_to_announce"] == [{"thread_id": "T1", "text": "urgent one"}]


def test_violated_attempt_is_never_retried(conn, env, tmp_path):
    bad = claude_log(("mcp__slack__slack_send_message", {"channel_id": OTHER}), error="rate limit")
    result, fake = run(conn, env, tmp_path, "sync", {"log": bad, "exit": 1}, {"log": codex_log()})
    assert result.status == "violated" and result.exit_code == 1
    assert len(fake.requests) == 1 and len(rows(conn)) == 1


def test_violation_on_retry_makes_result_violated(conn, env, tmp_path):
    first = {"log": claude_log(error="rate limit"), "exit": 1}
    second = {"log": codex_log(("slack", "slack_send_message", {"channel_id": OTHER}))}
    result, _ = run(conn, env, tmp_path, "sync", first, second)
    assert result.status == "violated" and len(rows(conn)) == 2


def test_missing_agent_log_fails_the_run(conn, env, tmp_path):
    def launcher(request):
        return LaunchOutcome("agent-run-x", 0, False, tmp_path / "never-written.log")
    result = runner.run_job("work", "sync", cfg=make_cfg(), conn=conn, now=NOW, launcher=launcher,
                            clock=Clock(), environ=env)
    assert result.status == "failed" and result.exit_code == 1
    assert "no agent log, post check impossible" in rows(conn)[0]["note"]


def test_dead_running_rows_are_failed_at_the_start_of_any_job(conn, env, tmp_path):
    # Free job locks: nothing is running, so every `running` row is dead, whatever its age.
    old = ledger.start_run(conn, "sync", "claude", None, now=NOW - timedelta(hours=3))
    fresh = ledger.start_run(conn, "sync", "claude", None, now=NOW - timedelta(minutes=1))
    other = ledger.start_run(conn, "triage", "claude", None, now=NOW - timedelta(minutes=1))
    run(conn, env, tmp_path, "light_check")
    status = {r["id"]: (r["status"], r["note"]) for r in rows(conn)}
    for run_id in (old, fresh, other):
        assert status[run_id] == ("failed", "runner died before the run finished")


def test_a_running_row_whose_job_lock_is_held_is_alive(conn, env, tmp_path):
    live = ledger.start_run(conn, "triage", "claude", None, now=NOW - timedelta(minutes=1))
    with runner._job_lock(runner.lock_path(conn, "work", "triage", env)) as held:
        assert held
        run(conn, env, tmp_path, "light_check")
    assert {r["id"]: r["status"] for r in rows(conn)}[live] == "running"


def test_a_row_past_its_timeout_with_the_lock_held_still_falls_back_to_the_timeout(conn, env, tmp_path):
    old = ledger.start_run(conn, "triage", "claude", None, now=NOW - timedelta(hours=3))
    with runner._job_lock(runner.lock_path(conn, "work", "triage", env)):
        ledger.mark_stale_running(conn, "triage", 20, now=NOW)
    assert {r["id"]: (r["status"], r["note"]) for r in rows(conn)}[old] == ("failed", "stale running row")


def _recorded_log(tmp_path, monkeypatch, lines):
    """An agent run directory the ledger row can point at; remote_agents resolves it from here."""
    from eos_kb import remote_agents

    runs = tmp_path / "agent-runs"
    (runs / "dead-agent").mkdir(parents=True)
    (runs / "dead-agent" / "output.log").write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(remote_agents, "_runs_root", lambda profile: runs)


def test_dead_run_gets_its_post_check_from_the_recorded_log(conn, env, tmp_path, monkeypatch):
    _recorded_log(tmp_path, monkeypatch, claude_log(("Bash", {"command": "gh pr merge 5"})))
    dead = ledger.start_run(conn, "sync", "claude", None, now=NOW - timedelta(minutes=1))
    ledger.set_agent_run_id(conn, dead, "dead-agent")
    run(conn, env, tmp_path, "light_check")
    row = {r["id"]: r for r in rows(conn)}[dead]
    assert row["status"] == "violated" and "runner died" in row["note"] and "gh pr merge" in row["note"]


def test_dead_run_without_a_log_is_plain_failed(conn, env, tmp_path, monkeypatch):
    _recorded_log(tmp_path, monkeypatch, claude_log())
    dead = ledger.start_run(conn, "sync", "claude", None, now=NOW - timedelta(minutes=1))
    ledger.set_agent_run_id(conn, dead, "no-such-agent")
    run(conn, env, tmp_path, "light_check")
    assert {r["id"]: r["status"] for r in rows(conn)}[dead] == "failed"


def test_agent_run_id_is_on_the_row_while_the_agent_runs(conn, env, tmp_path):
    seen = {}

    def launcher(request):
        request.on_started("agent-live", tmp_path / "live.log")
        seen["row"] = dict(conn.execute("SELECT status, agent_run_id FROM runs WHERE id = ?",
                                        (request.comms_run_id,)).fetchone())
        (tmp_path / "live.log").write_text("\n".join(claude_log()) + "\n")
        return LaunchOutcome("agent-live", 0, False, tmp_path / "live.log")

    runner.run_job("work", "sync", cfg=make_cfg(), conn=conn, now=NOW, launcher=launcher, clock=Clock(), environ=env)
    assert seen["row"] == {"status": "running", "agent_run_id": "agent-live"}


def test_a_crash_in_the_post_check_fails_the_row_promptly(conn, env, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise ImportError("cannot import name 'apply_handed_over'")

    monkeypatch.setattr(runner, "find_post_violations", broken)
    result, _ = run(conn, env, tmp_path, "light_check")
    (row,) = rows(conn)
    assert result.status == "failed" and row["status"] == "failed" and row["ended_at"]
    assert "run check crashed: ImportError" in row["note"] and "apply_handed_over" not in row["note"]
    assert "post check could not run: ImportError" in row["note"]
    assert row["agent_run_id"] == "agent-run-0"


def test_a_crash_after_the_checks_still_records_the_violations(conn, env, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError(5, "disk went away", "/private/path")

    monkeypatch.setattr(runner.harness, "remember_servers", broken)
    result, _ = run(conn, env, tmp_path, "light_check",
                    {"log": [json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": [{"name": "x"}]}),
                             *claude_log(("Bash", {"command": "gh pr merge 5"}))]})
    (row,) = rows(conn)
    assert result.status == "violated" and row["status"] == "violated"
    assert "run check crashed: OSError: errno 5: disk went away" in row["note"] and "/private/path" not in row["note"] and "gh pr merge" in row["note"]


def test_a_launcher_crash_after_start_still_checks_the_log(conn, env, tmp_path):
    log = tmp_path / "half.log"
    log.write_text("\n".join(claude_log(("Bash", {"command": "gh pr merge 5"}))) + "\n")

    def launcher(request):
        request.on_started("agent-half", log)
        raise RuntimeError("poll failed")

    result = runner.run_job("work", "light_check", cfg=make_cfg(), conn=conn, now=NOW, launcher=launcher,
                            clock=Clock(), environ=env)
    (row,) = rows(conn)
    assert result.status == "violated" and "launch failed: RuntimeError" in row["note"] and "poll failed" not in row["note"]
    assert row["agent_run_id"] == "agent-half"


def test_the_crash_note_is_short_and_one_line(conn, env, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("line one\n" + "x" * 500)

    monkeypatch.setattr(runner, "find_post_violations", broken)
    run(conn, env, tmp_path, "light_check")
    assert "\n" not in rows(conn)[0]["note"] and len(rows(conn)[0]["note"]) < 500


def test_kb_read_tool_without_a_verb_is_not_a_violation(conn, env, tmp_path):
    log = claude_log(("mcp__claude_ai_comms__eos_rules", {}), ("mcp__claude_ai_comms__kb_brief", {}))
    result, _ = run(conn, env, tmp_path, "light_check", {"log": log})
    assert result.status == "ok"


def test_a_called_process_error_leaves_only_its_type_in_the_note(conn, env, tmp_path):
    import subprocess

    def launcher(request):
        raise subprocess.CalledProcessError(1, ["claude", "-p", "SECRET PROMPT " + "x" * 500])

    runner.run_job("work", "light_check", cfg=make_cfg(), conn=conn, now=NOW, launcher=launcher,
                   clock=Clock(), environ=env)
    note = rows(conn)[0]["note"]
    assert "launch failed: CalledProcessError" in note and "SECRET" not in note and "claude" not in note


def test_describe_keeps_code_made_details_short_and_filtered():
    import sqlite3

    cfg = make_cfg()
    assert runner._describe(ModuleNotFoundError("x", name="eos_kb.thing"), cfg) == "ModuleNotFoundError: eos_kb.thing"
    assert runner._describe(sqlite3.OperationalError("no such table: cards"), cfg) == \
        "OperationalError: no such table: cards"
    assert runner._describe(sqlite3.OperationalError("t" * 400), cfg) == "OperationalError: " + "t" * 120
    assert runner._describe(ValueError("anything else"), cfg) == "ValueError"


def test_describe_drops_a_detail_that_hits_a_filter_term():
    import sqlite3
    from dataclasses import replace

    cfg = make_cfg()
    cfg = replace(cfg, filters=replace(cfg.filters, terms={"x": ("zebra",)}, never_store=("x",)))
    assert runner._describe(sqlite3.OperationalError("no such table: zebra"), cfg) == "OperationalError"


def test_pre_batch_does_not_hold_the_shared_runtime_lock_while_it_sleeps(conn, env, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from datetime import timedelta

    held = {"n": 0}

    @contextmanager
    def shared(environ=None, wait_seconds=None):
        held["n"] += 1
        try:
            yield True
        finally:
            held["n"] -= 1

    monkeypatch.setattr(runner.runtime_lock, "shared", shared)
    seen = []

    class SleepClock(Clock):
        def sleep(self, seconds):
            seen.append(held["n"])
            self.w += seconds

    start = NOW.replace(hour=4, minute=10)  # 20 minutes before the 10:00 (Asia/Kolkata) batch
    fake = FakeLauncher(tmp_path)
    runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=start, launcher=fake, clock=SleepClock(),
                         environ=env, online=lambda: True)
    assert seen == [0], "the shared lock must be released while sleeping"


@pytest.mark.parametrize("cwd", [None, "project-folder"])
def test_job_cwd_reaches_launch_request(conn, env, tmp_path, cwd):
    cfg = make_cfg()
    jobs = dict(cfg.jobs)
    jobs["light_check"] = replace(jobs["light_check"], cwd=cwd)
    result, fake = run(conn, env, tmp_path, "light_check", cfg=replace(cfg, jobs=jobs))
    assert result.status == "ok" and fake.requests[0].cwd == cwd


def test_default_launcher_forwards_cwd_to_the_workspace_gate(tmp_path, monkeypatch):
    from eos_kb import remote_agents

    def checked(profile, **kwargs):
        assert kwargs["cwd"] == "../outside"
        raise remote_agents.RemoteAgentError("outside workspace")

    monkeypatch.setattr(remote_agents, "start_remote_agent", checked)
    request = LaunchRequest("work", "light_check", "n", "p", "claude", "small", 10, 1, cwd="../outside")
    with pytest.raises(remote_agents.RemoteAgentError, match="outside workspace"):
        launch.make_default_launcher({})(request)


def test_config_accepts_cwd_without_resolving_it():
    data = yaml.safe_load((REPO / "configs/comms/comms.example.yaml").read_text())
    data["jobs"]["light_check"]["cwd"] = "../checked-at-launch"
    assert parse_config(data).jobs["light_check"].cwd == "../checked-at-launch"
