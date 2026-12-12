"""End to end through the runner with the real tools and notify code. Only the agent is faked."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from eos_kb.comms import runner
from eos_kb.comms.config import load_config
from eos_kb.comms.launch import LaunchOutcome, LaunchRequest

from comms_support import NOW, PROFILE, call, conn, env, seed_thread, tid_of  # noqa: F401


@pytest.fixture(autouse=True)
def assume_online(monkeypatch):
    monkeypatch.setattr(runner, "default_online", lambda environ: True)


class _Clock:
    def wall(self) -> float:
        return 0.0

    def mono(self) -> float:
        return 0.0


def _claude_log(*tool_uses: tuple[str, dict]) -> str:
    content = [{"type": "tool_use", "id": f"t{i}", "name": n, "input": a} for i, (n, a) in enumerate(tool_uses)]
    lines = [{"type": "assistant", "message": {"content": content}},
             {"type": "result", "usage": {"input_tokens": 10, "output_tokens": 5}}]
    return "\n".join(json.dumps(line) for line in lines) + "\n"


def _with_read_tool(cfg):
    """card_research needs a connector source with a read tool, or it refuses to run unchecked."""
    sources = {n: replace(s, kind="connector", read_tool="slack_read_thread") for n, s in cfg.sources.items()}
    return replace(cfg, sources=sources)


def _agent(tmp_path: Path, act):
    def launch(request: LaunchRequest) -> LaunchOutcome:
        tool_uses = act(request)
        log = tmp_path / f"{request.job}.log"
        log.write_text(_claude_log(*tool_uses))
        return LaunchOutcome(f"agent-{request.job}", 0, False, log)
    return launch


def test_tag_to_card_to_batch_to_draft_label(env, conn, tmp_path):  # noqa: F811
    env = {**env, "EOS_COMMS_NO_CAFFEINATE": "1"}
    cfg = _with_read_tool(load_config(PROFILE, environ=env))
    seed_thread(env, conn, "T42", text="Can you review PR 42? The migration order looks wrong.")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T42"), lane="asks", stakes_level="medium",
         stakes_reason="easy to revert, blocks one person", blocked=True)

    def research(request: LaunchRequest):
        call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T42"), run_id=request.comms_run_id,
             body_md="[asks] PR 42 review", pointers=["https://example.slack.com/archives/C0TEST0001/p42"])
        return [("mcp__claude_ai_Slack__slack_read_thread",
                 {"channel_id": "C0TEST0001", "message_ts": tid_of("T42").split(":", 1)[1]}),
                ("mcp__kb__comms_card_put", {"thread_id": tid_of("T42")})]

    card_run = runner.run_job(PROFILE, "card_research", cfg=cfg, conn=conn, now=NOW,
                              launcher=_agent(tmp_path, research), clock=_Clock(), environ=env)
    assert card_run.status == "ok"

    pending = call(env, conn, "comms_pending", lane="asks")
    assert "PR 42" in pending["text"] or "Thread T42" in pending["text"]
    card_id = pending["lanes"]["asks"][0]["card_id"]
    card = call(env, conn, "comms_card", id=card_id)
    assert card["agent_run_id"] == "agent-card_research"

    posted: list[str] = []

    def notify(request: LaunchRequest):
        context = request.prompt.split("Run context", 1)[1]
        assert "PR 42" in context or "Thread T42" in context
        posted.append(cfg.self_channel)
        return [("mcp__slack__slack_send_message", {"channel_id": cfg.self_channel, "message": "batch"})]

    batch = runner.run_job(PROFILE, "batch_notify", cfg=cfg, conn=conn, now=NOW,
                           launcher=_agent(tmp_path, notify), clock=_Clock(), environ=env)
    assert batch.status == "ok" and posted == [cfg.self_channel]
    rows = conn.execute("SELECT kind, channel FROM notifications").fetchall()
    assert [(r["kind"], r["channel"]) for r in rows] == [("batch", cfg.self_channel)]

    call(env, conn, "comms_draft_record", thread_id=tid_of("T42"), draft="Order is fine.",
         approved_text="Order is fine, but add a rollback step.")
    labels = call(env, conn, "comms_labels", last=1)
    assert "draft_edit" in labels["text"]


def test_batch_posting_elsewhere_is_violated_and_not_recorded(env, conn, tmp_path):  # noqa: F811
    env = {**env, "EOS_COMMS_NO_CAFFEINATE": "1"}
    cfg = load_config(PROFILE, environ=env)
    seed_thread(env, conn, "T7")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T7"), lane="asks")
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T7"), run_id="manual", body_md="[asks] T7")

    def notify(request: LaunchRequest):
        return [("mcp__slack__slack_send_message", {"channel_id": "C0TEST0099", "message": "batch"})]

    result = runner.run_job(PROFILE, "batch_notify", cfg=cfg, conn=conn, now=NOW,
                            launcher=_agent(tmp_path, notify), clock=_Clock(), environ=env)
    assert result.status == "violated"
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
