"""card_research: a built-in chat read requirement (channel and thread read), and the unread-card flag."""

from __future__ import annotations

import json
import sys
import types
from dataclasses import replace

import pytest

import eos_kb.mcp_tools  # noqa: F401 - import before fake_notify replaces the notify module
from eos_kb.comms import runner
from eos_kb.comms.store import iso

from test_comms_runner import (CHAT_TOOLS, NOW, Clock, FakeLauncher, assume_online, claude_log,  # noqa: F401
                               conn, db, env, fake_notify, make_cfg, rows)

READ_CHANNEL = "mcp__claude_ai_Slack__slack_read_channel"
READ_THREAD = "mcp__claude_ai_Slack__slack_read_thread"


def init_log(tools, *uses) -> list[str]:
    lines = claude_log(*uses)
    lines[0] = json.dumps({"type": "system", "subtype": "init", "tools": list(tools)})
    return lines


def no_requires(cfg):
    job = replace(cfg.jobs["card_research"], requires=())
    return replace(cfg, jobs={**cfg.jobs, "card_research": job})


def research(conn, env, tmp_path, log, cfg=None, **kw):
    fake = FakeLauncher(tmp_path, {"log": log})
    result = runner.run_job("work", "card_research", cfg=cfg or make_cfg(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(), environ=env, **kw)
    return result, fake


def test_built_in_requirement_applies_when_the_config_gives_none():
    cfg = no_requires(make_cfg())
    assert runner.BUILT_IN_REQUIRE_JOBS == ("card_research",)
    assert runner.required_tools(cfg, cfg.jobs["card_research"]) == ["slack_read_channel", "slack_read_thread"]


def test_other_jobs_keep_their_own_requirements():
    cfg = make_cfg()
    assert runner.required_tools(cfg, cfg.jobs["sync"]) == ["slack_read_channel"]
    assert runner.required_tools(cfg, cfg.jobs["batch_notify"]) == ["slack_send_message"]


def test_a_missing_thread_read_tool_is_source_unavailable_not_ok(conn, env, tmp_path):
    only_channel = (READ_CHANNEL, "mcp__claude_ai_Slack__slack_send_message")
    result, _ = research(conn, env, tmp_path, init_log(only_channel), cfg=no_requires(make_cfg()))
    assert result.status == "source_unavailable"
    assert "slack_read_thread" in rows(conn)[0]["note"]


def test_a_missing_channel_read_tool_is_source_unavailable_without_config_requires(conn, env, tmp_path):
    result, _ = research(conn, env, tmp_path, init_log(()), cfg=no_requires(make_cfg()))
    assert result.status == "source_unavailable"


def test_both_read_tools_present_is_ok(conn, env, tmp_path):
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS), cfg=no_requires(make_cfg()))
    assert result.status == "ok"


@pytest.fixture()
def fake_card_reads(monkeypatch):
    state = types.SimpleNamespace(findings=[], seen=None, flagged=None, window=None)
    module = types.ModuleType("eos_kb.comms.card_reads")

    def unread_card_reads(conn, run_id, tool_calls, *, read_tools=("slack_read_thread",), window=None):
        state.seen = (run_id, [c.name for c in tool_calls], tuple(read_tools))
        state.window = window
        return list(state.findings)

    def flag_unread_cards(conn, findings, run_id):
        state.flagged = (list(findings), run_id)

    module.unread_card_reads, module.flag_unread_cards = unread_card_reads, flag_unread_cards
    monkeypatch.setitem(sys.modules, "eos_kb.comms.card_reads", module)
    state.module = module
    return state


def test_unread_cards_are_flagged_and_the_run_is_partial(conn, env, tmp_path, fake_card_reads):
    fake_card_reads.findings = [(7, ["C0TEST0001:1"])]
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS, (READ_CHANNEL, {"channel_id": "C0TEST0001"})))
    (row,) = rows(conn)
    assert row["note"] is None or "crashed" not in row["note"], row["note"]
    assert result.status == "partial" and result.exit_code == 0 and row["status"] == "partial"
    assert "card 7 flagged: thread not read (C0TEST0001:1)" in row["note"]
    assert fake_card_reads.flagged == ([(7, ["C0TEST0001:1"])], row["id"])
    assert fake_card_reads.seen == (row["id"], [READ_CHANNEL], ("slack_read_thread",))


def test_no_findings_leaves_the_run_ok_and_flags_nothing(conn, env, tmp_path, fake_card_reads):
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS))
    assert result.status == "ok" and fake_card_reads.flagged is None


def test_partial_card_research_does_not_stop_the_pre_batch_sequence(conn, env, tmp_path, fake_card_reads):
    fake_card_reads.findings = [(7, ["C0TEST0001:1"])]
    fake = FakeLauncher(tmp_path, {"log": init_log(CHAT_TOOLS)})
    class NoSleep(Clock):
        def sleep(self, seconds):
            pass

    results = runner.run_pre_batch("work", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=NoSleep(),
                                   environ=env, online=lambda: True)
    assert [r.job for r in results] == ["sync", "triage", "card_research", "batch_notify"]
    assert [r.status for r in results][2:] == ["partial", "ok"]


def test_a_violation_is_not_downgraded_to_partial(conn, env, tmp_path, fake_card_reads):
    fake_card_reads.findings = [(7, ["x"])]
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS, ("Bash", {"command": "gh pr merge 3"})))
    assert result.status == "violated"


def test_real_card_reads_flags_a_card_whose_thread_was_not_read(conn, env, tmp_path):
    def before(request):
        conn.execute("INSERT INTO cards(thread_id, run_id, created_at, body_md, status, reads_json) "
                     "VALUES ('C0TEST0001:1.1', ?, ?, 'body', 'open', ?)",
                     (request.comms_run_id, iso(NOW), json.dumps(["C0TEST0001:1.1"])))
        conn.commit()

    fake = FakeLauncher(tmp_path, {"before": before, "log": init_log(CHAT_TOOLS)})
    result = runner.run_job("work", "card_research", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(), environ=env)
    card = conn.execute("SELECT status, remark FROM cards").fetchone()
    assert result.status == "partial" and card["status"] == "open" and "Not verified" in card["remark"]


@pytest.mark.parametrize("job", ["sync", "light_check", "card_research"])
def test_sync_limits_are_in_the_run_context(conn, env, tmp_path, job):
    fake = FakeLauncher(tmp_path, {"log": init_log(CHAT_TOOLS)})
    runner.run_job("work", job, cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=Clock(), environ=env)
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert context["sync_limits"] == {"dm_context_messages": 20}


# Review round: verification for every launched run, config error, resolves.

def source_only(cfg, **changes):
    chat = replace(cfg.sources["chat"], **changes)
    return replace(no_requires(cfg), sources={**cfg.sources, "chat": chat})


def test_built_in_requirement_ignores_other_connector_sources_with_a_read_tool(conn, env, tmp_path):
    cfg = no_requires(make_cfg())
    extra = replace(cfg.sources["chat"], name="mail", read_tool="mail_read", server="mail")
    cfg = replace(cfg, sources={**cfg.sources, "mail": extra})
    assert runner.required_tools(cfg, cfg.jobs["card_research"]) == ["slack_read_channel", "slack_read_thread"]
    # the email tool is missing from the run, the Slack tools are there: card_research is still ok
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS), cfg=cfg)
    assert result.status == "ok"


def test_a_source_not_named_chat_is_still_required():
    cfg = no_requires(make_cfg())
    renamed = replace(cfg.sources["chat"], name="slack")
    cfg = replace(cfg, sources={"slack": renamed})
    assert runner.required_tools(cfg, cfg.jobs["card_research"]) == ["slack_read_channel", "slack_read_thread"]


def test_no_qualifying_source_is_a_config_error_at_run_start(conn, env, tmp_path):
    cfg = source_only(make_cfg(), read_tool=None)
    result, fake = research(conn, env, tmp_path, init_log(CHAT_TOOLS), cfg=cfg)
    (row,) = rows(conn)
    assert result.status == "failed" and row["status"] == "failed" and fake.requests == []
    assert "config error" in row["note"] and "read_tool" in row["note"]


def test_a_non_connector_source_does_not_qualify(conn, env, tmp_path):
    cfg = source_only(make_cfg(), kind="manual")
    result, fake = research(conn, env, tmp_path, init_log(CHAT_TOOLS), cfg=cfg)
    assert result.status == "failed" and fake.requests == []


def test_dry_run_reports_the_config_error():
    cfg = source_only(make_cfg(), read_tool=None)
    result = runner.run_job("work", "card_research", cfg=cfg, conn=None, dry=True, now=NOW, environ={})
    assert result.status == "failed" and "config error" in result.note


def test_verification_runs_for_a_violated_run_and_keeps_the_status(conn, env, tmp_path, fake_card_reads):
    fake_card_reads.findings = [(7, ["C0TEST0001:1"])]
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS, ("Bash", {"command": "gh pr merge 3"})))
    assert result.status == "violated"
    assert fake_card_reads.flagged is not None and "card 7 flagged" in rows(conn)[0]["note"]


def test_verification_runs_for_a_failed_run_and_does_not_upgrade_it(conn, env, tmp_path, fake_card_reads):
    fake_card_reads.findings = [(7, ["C0TEST0001:1"])]
    fake = FakeLauncher(tmp_path, {"log": init_log(CHAT_TOOLS), "exit": 1})
    result = runner.run_job("work", "card_research", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(), environ=env)
    (row,) = rows(conn)
    assert result.status == "failed" and "card 7 flagged" in row["note"]
    assert fake_card_reads.window[0] == row["started_at"]


def test_cards_are_checked_inside_the_run_window_not_by_an_agent_passed_run_id(conn, env, tmp_path):
    def before(request):  # the agent files a card under another run id, still created during this run
        conn.execute("INSERT INTO cards(thread_id, run_id, created_at, body_md, status, reads_json) "
                     "VALUES ('C0TEST0001:2.2', 9999, ?, 'body', 'open', ?)",
                     (iso(NOW), json.dumps(["C0TEST0001:2.2"])))
        conn.commit()

    fake = FakeLauncher(tmp_path, {"before": before, "log": init_log(CHAT_TOOLS)})
    result = runner.run_job("work", "card_research", cfg=make_cfg(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(), environ=env)
    assert result.status == "partial"
    assert "Not verified" in conn.execute("SELECT remark FROM cards").fetchone()["remark"]


def test_resolving_without_reading_is_a_note_and_partial(conn, env, tmp_path, fake_card_reads):
    fake_card_reads.module.unread_resolves = lambda conn, calls, read_tools=(): ["C0TEST0001:3.3"]
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS))
    assert result.status == "partial"
    assert "resolved without reading: C0TEST0001:3.3" in rows(conn)[0]["note"]


def test_notes_never_carry_the_raw_reads_strings(conn, env, tmp_path, fake_card_reads):
    raw = "see https://example.slack.com/archives/C0TEST0001/p1796713678243489 and my secret words"
    fake_card_reads.findings = [(7, [raw, "C0TEST0001:4.4"])]
    research(conn, env, tmp_path, init_log(CHAT_TOOLS))
    note = rows(conn)[0]["note"]
    assert "secret words" not in note and "https://" not in note
    assert "C0TEST0001:4.4" in note and "card 7 flagged" in note


def test_a_card_reads_without_window_or_resolves_still_works(conn, env, tmp_path, monkeypatch):
    module = types.ModuleType("eos_kb.comms.card_reads")
    module.unread_card_reads = lambda conn, run_id, calls, *, read_tools=(): [(5, ["C0TEST0001:5.5"])]
    module.flag_unread_cards = lambda *a: None
    monkeypatch.setitem(sys.modules, "eos_kb.comms.card_reads", module)
    result, _ = research(conn, env, tmp_path, init_log(CHAT_TOOLS))
    assert result.status == "partial" and "card 5 flagged" in rows(conn)[0]["note"]
