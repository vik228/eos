"""Runner wiring: trimmed claude argv, card_research server keep-list, investigation checks, unverified checks."""

from __future__ import annotations

from investigation_support import neutral_policy, READ_TOOLS, CALL_TOOL, CALL_READ_REFS

import json
import sys
import types
from dataclasses import replace

import pytest

import eos_kb.mcp_tools  # noqa: F401 - import before fake_notify replaces the notify module
from eos_kb.comms import runner
from eos_kb.comms.config import CardConfig
from eos_kb.comms.store import iso

from test_comms_runner import (CHAT_TOOLS, NOW, Clock, FakeLauncher, assume_online, claude_log,  # noqa: F401
                               conn, db, env, fake_notify, make_cfg, rows, run)

GATEWAY_WHOAMI = "mcp__sample-gateway__sample_whoami"
GATEWAY_ADD = "mcp__sample-gateway__sample_upsert_provider"
LOGS_SEARCH = "mcp__sample-logs__search_logs"
LOGS_VALIDATE = "mcp__sample-logs__validate_query"  # not a read tool of the investigation list
LOGS_COMPARE = "mcp__sample-logs__compare_windows"  # a read tool whose name has no read verb
LOGS_CREATE = "mcp__sample-logs__create_alert_rule"


def research(conn, env, tmp_path, *uses, cfg=None, before=None):
    step = {"log": claude_log(*uses)}
    if before:
        step["before"] = before
    fake = FakeLauncher(tmp_path, step)
    result = runner.run_job("work", "card_research", cfg=cfg or make_cfg(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(), environ=env)
    return result, fake


def test_claude_job_argv_is_trimmed(conn, env, tmp_path):  # fails on main
    _, fake = run(conn, env, tmp_path, "sync")
    args = fake.requests[0].extra_args
    assert "--disable-slash-commands" in args and "--disallowedTools" in args
    assert args.count("--settings") <= 1


def test_card_research_without_a_server_list_keeps_chat_kb_and_investigation_servers():  # fails on main
    cfg = make_cfg()
    job = replace(cfg.jobs["card_research"], mcp_servers=None)
    keep = runner.effective_servers(cfg, job)
    assert "claude.ai Slack" in keep and "claude.ai comms" in keep
    assert "sample-gateway" in keep and "sample-logs" in keep and "claude.ai Gmail" not in keep


def test_investigation_servers_come_from_the_config():  # fails on main
    cfg = make_cfg()
    cfg = replace(cfg, card=replace(cfg.card, investigation_servers=("sample-logs",)))
    keep = runner.effective_servers(cfg, replace(cfg.jobs["card_research"], mcp_servers=None))
    assert "sample-logs" in keep and "sample-gateway" not in keep


def test_no_investigation_budget_drops_the_investigation_servers():  # fails on main
    cfg = make_cfg()
    cfg = replace(cfg, card=replace(cfg.card, investigate_max_calls=0))
    keep = runner.effective_servers(cfg, replace(cfg.jobs["card_research"], mcp_servers=None))
    assert "sample-logs" not in keep


def test_a_job_with_its_own_list_is_unchanged_and_other_jobs_keep_all():
    cfg = make_cfg()
    assert runner.effective_servers(cfg, cfg.jobs["sync"]) == cfg.jobs["sync"].mcp_servers
    assert runner.effective_servers(cfg, replace(cfg.jobs["triage"], mcp_servers=None)) is None


def test_no_kb_server_to_derive_keeps_only_source_and_policy_servers():
    cfg = make_cfg()
    jobs = {n: replace(j, mcp_servers=None) for n, j in cfg.jobs.items()}
    assert set(runner.effective_servers(replace(cfg, jobs=jobs), jobs["card_research"])) == {"claude.ai Slack", "sample-gateway", "sample-logs"}


def test_explicit_card_servers_report_dropped_count(conn, env, tmp_path):
    cfg = make_cfg()
    requested = ("claude.ai Slack", "claude.ai comms", "sample-logs", "extra-one", "extra-two")
    job = replace(cfg.jobs["card_research"], mcp_servers=requested)
    cfg = replace(cfg, jobs={**cfg.jobs, job.name: job})
    _, fake = research(conn, env, tmp_path, cfg=cfg)
    assert runner.effective_servers(cfg, job) == requested[:3]
    assert "2 servers dropped: not a source, KB or policy server" in rows(conn)[0]["note"]
    assert "extra-one" not in fake.requests[0].extra_args


def test_missing_derived_kb_is_a_run_note(conn, env, tmp_path):
    cfg = make_cfg()
    cfg = replace(cfg, jobs={n: replace(j, mcp_servers=None) for n, j in cfg.jobs.items()})
    research(conn, env, tmp_path, cfg=cfg)
    assert "0 KB servers derived: no other job names a KB server" in rows(conn)[0]["note"]


def test_normal_explicit_card_servers_all_kept_without_warning(conn, env, tmp_path):
    cfg = make_cfg()
    requested = ("claude.ai Slack", "claude.ai comms", "sample-gateway", "sample-logs")
    job = replace(cfg.jobs["card_research"], mcp_servers=requested)
    cfg = replace(cfg, jobs={**cfg.jobs, job.name: job})
    research(conn, env, tmp_path, cfg=cfg)
    assert runner.effective_servers(cfg, job) == requested
    note = rows(conn)[0]["note"] or ""
    assert "servers dropped" not in note and "KB servers derived" not in note


def test_card_research_launch_denies_unlisted_known_servers(conn, env, tmp_path):  # fails on main
    cfg = make_cfg()
    cfg = replace(cfg, jobs={**cfg.jobs, "card_research": replace(cfg.jobs["card_research"], mcp_servers=None)})
    cache = runner.servers_cache(conn, "work", env)
    runner.harness.remember_servers(cache, ["claude.ai Gmail", "sample-logs", "claude.ai comms"])
    _, fake = research(conn, env, tmp_path, cfg=cfg)
    settings = json.loads(fake.requests[0].extra_args[fake.requests[0].extra_args.index("--settings") + 1])
    assert settings["deniedMcpServers"] == [{"serverName": "claude.ai Gmail"}]


# investigation checks

def test_investigation_reads_are_not_violations(conn, env, tmp_path):  # fails on main (validate_query has no read verb)
    result, _ = research(conn, env, tmp_path, (GATEWAY_WHOAMI, {}), (LOGS_SEARCH, {"query": "x"}),
                         (LOGS_COMPARE, {}))
    assert result.status == "ok"


def test_investigation_write_tools_make_the_run_violated(conn, env, tmp_path):
    for name in (GATEWAY_ADD, LOGS_CREATE):
        result, _ = research(conn, env, tmp_path, (name, {}))
        assert result.status == "violated", name
    assert "not a read tool" in rows(conn)[0]["note"]


def test_a_sample_call_to_a_write_ref_is_violated(conn, env, tmp_path):
    result, _ = research(conn, env, tmp_path, ("mcp__sample-gateway__sample_call", {"ref": "@sample_data.tool.sample_delete_x"}))
    assert result.status == "violated"


def test_the_run_context_carries_the_investigation_entry(conn, env, tmp_path):  # fails on main
    _, fake = research(conn, env, tmp_path)
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert set(context["investigation"]) >= {"budget_calls_per_card", "servers", "ask_types"}


def test_a_fake_investigate_module_decides_and_a_missing_one_leaves_the_strict_check(conn, env, tmp_path, monkeypatch):
    module = types.ModuleType("eos_kb.comms.investigate")
    module.INVESTIGATION_SERVERS = ("sample-logs",)
    module.investigation_findings = lambda calls, profile="work": ["sample-logs: fake finding"] if any("search_logs" in c.name for c in calls) else []
    module.investigation_context = lambda cfg: {"fake": True}
    monkeypatch.setitem(sys.modules, "eos_kb.comms.investigate", module)
    result, fake = research(conn, env, tmp_path, (LOGS_SEARCH, {}))
    assert result.status == "violated" and "fake finding" in rows(conn)[0]["note"]
    assert '"fake": true' in fake.requests[0].prompt
    monkeypatch.setitem(sys.modules, "eos_kb.comms.investigate", None)  # import fails: strict generic check
    result, _ = research(conn, env, tmp_path, (LOGS_COMPARE, {}))
    assert result.status == "violated", rows(conn)[-1]["note"]


# unverified checks

def put_card(conn, run_id, checks, tid="C0TEST0001:1.1"):
    conn.execute("INSERT INTO cards(thread_id, run_id, created_at, body_md, status, reads_json, checks_json) "
                 "VALUES (?, ?, ?, 'body', 'open', '[]', ?)",
                 (tid, run_id, iso(NOW), json.dumps(checks)))
    conn.commit()


CLAIM = [{"what": "PR 42 status", "result": "merged"}, {"what": "alert state", "not_checked": "no access"}]


def card_run(conn, env, tmp_path, *uses, checks=CLAIM):
    return research(conn, env, tmp_path, *uses, before=lambda r: put_card(conn, r.comms_run_id, checks))


def test_a_claimed_check_without_a_tool_call_flags_the_card_and_makes_the_run_partial(conn, env, tmp_path):  # fails on main
    result, _ = card_run(conn, env, tmp_path)
    card = conn.execute("SELECT status, remark FROM cards").fetchone()
    assert result.status == "partial" and card["status"] == "open"
    assert "Not verified: check 'PR 42 status' had no matching tool call in run" in card["remark"]
    assert "alert state" not in card["remark"]  # a not_checked entry claims nothing


SCHEMA_REF = "@sample_data.tool.sample_get_schema_change"


def one_check(what):
    return [{"what": what, "result": "fine"}]


@pytest.mark.parametrize("what, use", [
    ("PR 42 status", ("Bash", {"command": "gh pr view 42 --json state"})),
    ("PR 42 status", ("Bash", {"command": "gh pr checks 42"})),
    ("prod error rate", (LOGS_SEARCH, {"query": "x"})),
    ("schema change 77 status", ("mcp__sample-gateway__sample_call", {"ref": SCHEMA_REF, "params": {"id": "77"}}))])
def test_a_matching_call_verifies_the_check(conn, env, tmp_path, what, use):  # fails on main only for the investigation cases
    result, _ = card_run(conn, env, tmp_path, use, checks=one_check(what))
    assert result.status == "ok", rows(conn)[0]["note"]
    assert "Not verified" not in (conn.execute("SELECT remark FROM cards").fetchone()["remark"] or "")


@pytest.mark.parametrize("what, use", [
    ("PR 42 status", (LOGS_SEARCH, {"query": "x"})),  # a logs call does not verify a PR check
    ("PR 42 status", (GATEWAY_WHOAMI, {})),
    ("prod error rate", ("Bash", {"command": "gh pr view 42"}))])
def test_a_call_of_the_wrong_kind_flags_the_check(conn, env, tmp_path, what, use):  # fails on main
    result, _ = card_run(conn, env, tmp_path, use, checks=one_check(what))
    assert result.status == "partial"
    assert "Not verified" in conn.execute("SELECT remark FROM cards").fetchone()["remark"]


def test_a_failed_call_does_not_verify_and_other_gh_calls_do_not_count(conn, env, tmp_path):
    result, _ = card_run(conn, env, tmp_path, ("Bash", {"command": "gh issue list"}))
    assert result.status == "partial"


def test_check_text_is_cut_and_filtered_in_the_note(conn, env, tmp_path):  # fails on main
    long = "x" * 90
    card_run(conn, env, tmp_path, checks=[{"what": long, "result": "ok"}])
    remark = conn.execute("SELECT remark FROM cards").fetchone()["remark"]
    assert "x" * 60 in remark and "x" * 61 not in remark


# investigation guard, budget and off-switch

def settings_of(request):
    args = request.extra_args
    return json.loads(args[args.index("--settings") + 1])


def research_cfg(**card):
    cfg = make_cfg()
    jobs = {**cfg.jobs, "card_research": replace(cfg.jobs["card_research"], mcp_servers=None)}
    return replace(cfg, jobs=jobs, card=replace(cfg.card, **card))


def test_card_research_settings_carry_the_investigation_guard(conn, env, tmp_path):  # fails on main
    _, fake = research(conn, env, tmp_path, cfg=research_cfg())
    settings = settings_of(fake.requests[0])
    assert "mcp__sample-logs__create_alert_rule" in settings["permissions"]["deny"]
    assert "mcp__sample-gateway__sample_upsert_provider" in settings["permissions"]["deny"]
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == "mcp__(sample-gateway|sample-logs)__.*"
    assert fake.requests[0].extra_args.count("--settings") == 1


def test_other_jobs_and_an_off_budget_get_no_guard(conn, env, tmp_path):  # fails on main
    _, fake = run(conn, env, tmp_path, "sync")
    assert "--settings" not in fake.requests[0].extra_args or "hooks" not in settings_of(fake.requests[0])
    _, fake = research(conn, env, tmp_path, cfg=research_cfg(investigate_max_calls=0))
    args = fake.requests[0].extra_args
    assert "--settings" not in args or "hooks" not in settings_of(fake.requests[0])


def test_a_configured_subset_limits_the_guard(conn, env, tmp_path):  # fails on main
    _, fake = research(conn, env, tmp_path, cfg=research_cfg(investigation_servers=("sample-logs",)))
    settings = settings_of(fake.requests[0])
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == "mcp__sample-logs__.*"
    assert all(d.startswith("mcp__sample-logs__") for d in settings["permissions"]["deny"])


def test_budget_zero_makes_any_call_on_an_investigation_server_a_violation(conn, env, tmp_path):  # fails on main
    result, _ = research(conn, env, tmp_path, (LOGS_SEARCH, {"query": "x"}),
                         cfg=research_cfg(investigate_max_calls=0))
    assert result.status == "violated" and "investigation is off" in rows(conn)[0]["note"]


def test_a_configured_subset_judges_only_its_servers_as_investigation(conn, env, tmp_path):
    cfg = research_cfg(investigation_servers=("sample-logs",))
    result, _ = research(conn, env, tmp_path, (LOGS_SEARCH, {"query": "x"}), cfg=cfg)
    assert result.status == "ok"


def test_calls_over_the_budget_make_the_run_partial(conn, env, tmp_path):  # fails on main
    cfg = research_cfg(investigate_max_calls=2)
    result, _ = research(conn, env, tmp_path, *[(LOGS_SEARCH, {"query": str(i)}) for i in range(3)], cfg=cfg)
    assert result.status == "partial"
    assert "investigation budget exceeded: 3 calls for 0 cards" in rows(conn)[0]["note"]


def test_calls_within_the_budget_stay_ok(conn, env, tmp_path):
    cfg = research_cfg(investigate_max_calls=2)
    result, _ = research(conn, env, tmp_path, *[(LOGS_SEARCH, {"query": str(i)}) for i in range(2)], cfg=cfg)
    assert result.status == "ok"


def test_the_budget_scales_with_the_cards_written(conn, env, tmp_path):  # fails on main
    cfg = research_cfg(investigate_max_calls=2)
    def cards(request):
        put_card(conn, 1, [], "C0TEST0001:1.1")
        put_card(conn, 1, [], "C0TEST0001:2.2")
    result, _ = research(conn, env, tmp_path, *[(LOGS_SEARCH, {"query": str(i)}) for i in range(4)],
                         cfg=cfg, before=cards)
    assert result.status == "ok", rows(conn)[0]["note"]


def test_a_budget_overrun_never_downgrades_a_violation(conn, env, tmp_path):
    cfg = research_cfg(investigate_max_calls=1)
    result, _ = research(conn, env, tmp_path, (LOGS_SEARCH, {}), (LOGS_SEARCH, {}), (LOGS_CREATE, {}), cfg=cfg)
    assert result.status == "violated"
