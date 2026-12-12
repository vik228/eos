"""Read-only KB connector tools are reads for the post check; everything else keeps its rule."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eos_kb import mcp_tools
from eos_kb.comms.agent_log import ToolCall, find_post_violations, parse_log
from eos_kb.comms.read_tools import NOT_COMMS_READS, closed_read_tool_names
from eos_kb.comms.run_checks import find_file_writes, find_governance_violations

KB = "claude_ai_example-Kb"
SLACK = "claude_ai_Example_Slack"
SERVERS = ("claude.ai Example Slack", "claude.ai example-Kb")
SOURCES = ("claude.ai Example Slack",)
SELF = "C000TEST"


def check(name: str, args: dict | None = None, *, post: str = "none", servers=SERVERS, sources=SOURCES) -> list[str]:
    return find_post_violations([ToolCall(name, args or {})], post, {SELF}, job_servers=servers,
                                source_servers=sources)


def kb(tool: str) -> str:
    return f"mcp__{KB}__{tool}"


def test_read_set_is_derived_from_the_tool_definitions():
    expected = {d["name"] for d in mcp_tools.TOOL_DEFINITIONS
                if d.get("annotations", {}).get("readOnlyHint") is True
                and d.get("annotations", {}).get("openWorldHint") is False}
    assert closed_read_tool_names() == expected - NOT_COMMS_READS
    assert {"eos_rules", "eos_skill", "shared_profile", "comms_status"} <= expected
    assert not {"kb_context", "kb_log", "kb_propose", "agent_start", "agent_followup", "agent_stop", "comms_label"} & expected


def test_a_new_read_only_definition_is_accepted_with_no_other_edit(monkeypatch):
    assert check(kb("kb_frobnicate_tree")) != []
    extra = {"name": "kb_frobnicate_tree", "annotations": {"readOnlyHint": True, "openWorldHint": False}}
    monkeypatch.setattr(mcp_tools, "TOOL_DEFINITIONS", [*mcp_tools.TOOL_DEFINITIONS, extra])
    assert check(kb("kb_frobnicate_tree")) == []


@pytest.mark.parametrize("tool", ["eos_rules", "eos_skill"])
def test_eos_reads(tool):
    assert check(kb(tool)) == []


@pytest.mark.parametrize("tool", ["kb_brief", "kb_digest", "kb_due_reviews", "kb_search", "kb_read",
                                  "kb_list_projects"])
def test_kb_reads(tool):
    assert check(kb(tool)) == []


@pytest.mark.parametrize("args", [{}, {"use_jev": True, "query": "x"}])
def test_kb_context_reaches_the_network_so_it_is_a_violation(args):
    assert check(kb("kb_context"), args)


@pytest.mark.parametrize("hints", [
    {"readOnlyHint": True, "openWorldHint": True},
    {"readOnlyHint": True},
    {"readOnlyHint": False, "openWorldHint": False},
])
def test_definition_that_is_not_closed_read_only_is_not_exempt(monkeypatch, hints):
    extra = {"name": "kb_probe", "annotations": hints}
    monkeypatch.setattr(mcp_tools, "TOOL_DEFINITIONS", [*mcp_tools.TOOL_DEFINITIONS, extra])
    assert check(kb("kb_probe")) != []


def test_definition_without_annotations_is_tolerated(monkeypatch):
    monkeypatch.setattr(mcp_tools, "TOOL_DEFINITIONS", [{"name": "kb_bare"}, *mcp_tools.TOOL_DEFINITIONS])
    assert "kb_bare" not in closed_read_tool_names()


@pytest.mark.parametrize("server", ["claude.ai Example Slack", "claude ai Example Slack"])
def test_raw_source_server_name_is_not_exempt(server):
    assert check(f"mcp__{server}__eos_rules", servers=None)


@pytest.mark.parametrize("tool", ["agent_list", "agent_status", "agent_logs"])
def test_agent_reads(tool):
    assert check(kb(tool)) == []


@pytest.mark.parametrize("tool", ["agent_wait", "agent_start", "agent_followup", "agent_stop"])
def test_agent_tools_that_move_a_cursor_or_a_session_are_not_reads(tool):
    # agent_wait is annotated read-only, but it moves another session's read cursor.
    assert tool in NOT_COMMS_READS and tool not in closed_read_tool_names()
    assert check(kb(tool)) != []


def test_shared_profile_read():
    assert check(kb("shared_profile")) == []


@pytest.mark.parametrize("tool", ["comms_status", "comms_urgent_preview"])
def test_comms_reads(tool):
    assert check(kb(tool)) == []


@pytest.mark.parametrize("tool", sorted(closed_read_tool_names()))
def test_every_derived_read_tool_passes_on_the_kb_server(tool):
    assert check(kb(tool), post="none") == []
    assert check(kb(tool), post="self_channel_only") == []


@pytest.mark.parametrize("tool", ["kb_log", "kb_propose", "agent_start", "agent_followup", "agent_stop"])
def test_kb_and_agent_writes_stay_violations(tool):
    assert check(kb(tool), post="none")
    assert check(kb(tool), post="self_channel_only")


def test_post_outside_the_self_channel_and_under_rule_none():
    send = f"mcp__{SLACK}__slack_send_message"
    assert check(send, {"channel_id": "C000OTHR"}, post="self_channel_only")
    assert check(send, {"channel_id": SELF}, post="none")
    assert check(send, {"channel_id": SELF}, post="self_channel_only") == []


@pytest.mark.parametrize("tool", ["comms_label", "comms_sitting_answer"])
def test_user_signal_comms_tools_stay_governance_violations(tool):
    assert find_governance_violations([ToolCall(kb(tool), {})], "none")


@pytest.mark.parametrize("command", [
    "kb comms label --id 1 --value x",
    "eos-comms autonomy grant --lane a",
    "kb review 3",
    "kb promote 3",
])
def test_user_steps_in_the_shell_stay_governance_violations(command):
    assert find_governance_violations([ToolCall("Bash", {"command": command})], "none")


def test_read_tool_on_a_server_the_job_does_not_keep_is_a_violation():
    assert check(kb("eos_rules"), servers=("claude.ai Example Slack",))
    assert check(kb("eos_rules"), servers=()) != []


def test_read_tool_on_a_source_server_is_a_violation():
    assert check(f"mcp__{SLACK}__eos_rules")
    assert check(f"mcp__{SLACK}__eos_rules", servers=None)


def test_bare_name_gets_no_exemption():
    assert check("eos_rules")
    assert check("kb_context")


def test_default_arguments_grant_no_exemption():
    assert find_post_violations([ToolCall(kb("eos_rules"), {})], "none", {SELF})


def test_job_keeping_all_servers_accepts_any_non_source_server():
    assert check("mcp__some_other_server__eos_rules", servers=None) == []


def test_server_names_compare_after_normalization():
    assert check(kb("eos_rules"), servers=("claude.ai example-Kb",)) == []
    assert check(f"mcp__{SLACK}__eos_rules", servers=None, sources=("claude.ai Example Slack",))


def _line(kind: str, content: list[dict]) -> str:
    return json.dumps({"type": kind, "message": {"content": content}})


def test_replay_of_a_violated_run_is_clean(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    steps = [
        ("ToolSearch", {"query": "select:x"}),
        (kb("eos_rules"), {}),
        (kb("comms_conversations"), {}),
        (kb("comms_status"), {}),
        (f"mcp__{SLACK}__slack_search_public_and_private", {"query": "in:C000TEST"}),
        (f"mcp__{SLACK}__slack_read_channel", {"channel_id": "C000TEST"}),
        (kb("comms_conversation_upsert"), {"id": "C000TEST"}),
        (kb("comms_thread_upsert"), {"id": "T000TEST"}),
        (kb("comms_cursor_put"), {"id": "C000TEST"}),
        (kb("comms_triage_put"), {"id": "T000TEST"}),
        (kb("comms_urgent_preview"), {}),
        ("Write", {"file_path": str(run_dir / "notes.md"), "content": "x"}),
    ]
    lines = [json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": []})]
    for i, (name, args) in enumerate(steps):
        lines.append(_line("assistant", [{"type": "tool_use", "id": f"t{i}", "name": name, "input": args}]))
        lines.append(_line("user", [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]))
    lines.append(json.dumps({"type": "result", "usage": {"input_tokens": 5, "output_tokens": 2}}))
    log_path = run_dir / "output.log"
    log_path.write_text("\n".join(lines) + "\n")
    log = parse_log(log_path)
    assert len(log.tool_calls) == len(steps)
    assert find_post_violations(log.tool_calls, "none", {SELF}, job_servers=SERVERS, source_servers=SOURCES) == []
    assert find_file_writes(log.tool_calls, run_dir) == []
    assert find_governance_violations(log.tool_calls, "none") == []
