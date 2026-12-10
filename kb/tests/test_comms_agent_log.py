from __future__ import annotations

import json
from pathlib import Path

import pytest

from eos_kb.comms.agent_log import ToolCall, find_post_violations, parse_log

SELF = "self-dm"


def write(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "output.log"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_parse_claude_stream(tmp_path):
    log = parse_log(write(tmp_path, [
        "garbage line",
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "hi"},
            {"type": "tool_use", "name": "mcp__slack__slack_read_channel", "input": {"channel_id": "C0TEST0001"}}]}}),
        json.dumps({"type": "result", "usage": {"input_tokens": 10, "output_tokens": 4}}),
    ]))
    assert log.tool_calls == (ToolCall("mcp__slack__slack_read_channel", {"channel_id": "C0TEST0001"}),)
    assert (log.tokens_in, log.tokens_out, log.rate_limited) == (10, 4, False)


def test_parse_codex_dedupes_started_and_completed_and_sums_turns(tmp_path):
    item = {"id": "a", "type": "mcp_tool_call", "server": "slack", "tool": "read", "arguments": {"x": 1}}
    cmd = {"id": "b", "type": "command_execution", "command": "ls"}
    log = parse_log(write(tmp_path, [
        json.dumps({"type": "item.started", "item": item}), json.dumps({"type": "item.completed", "item": item}),
        json.dumps({"type": "item.completed", "item": cmd}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 1}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 2}}),
    ]))
    assert [c.name for c in log.tool_calls] == ["mcp__slack__read", "command_execution"]
    assert (log.tokens_in, log.tokens_out) == (12, 3)


@pytest.mark.parametrize("line", [
    "HTTP 429 from upstream", "You hit your usage limit",
    json.dumps({"type": "error", "message": "Rate limit exceeded"}),
    json.dumps({"type": "result", "is_error": True, "result": "usage limit reached"}),
])
def test_rate_limit_detection(tmp_path, line):
    assert parse_log(write(tmp_path, [line])).rate_limited


def test_missing_log_is_empty(tmp_path):
    assert parse_log(tmp_path / "none.log").tool_calls == ()


ALLOWED = {SELF}

WRITE_PROBES = [
    ("mcp__slack__conversations_add_message", {"channel_id": "C0TEST0001", "text": "x"}),
    ("mcp__claude_ai_Atlassian_MCP__addOrEditJiraIssueComment", {"issue": "T-1"}),
    ("createJiraIssue", {}),
    ("slack_create_canvas", {}),
    ("slack_update_canvas", {}),
    ("mcp__github__add_issue_comment", {}),
    ("Bash", {"command": "curl -X POST https://hooks." + "slack" + ".com/services/x"}),
    ("Bash", {"command": "gh pr comment 42 --body hi"}),
    ("mcp__totally__frobnicate", {}),
    ("mcp__slack__slack_schedule_message", {"channel_id": SELF}),
    ("mcp__x__sendMessage", {"channel_id": "C0TEST0001"}),
    ("mcp__mail__forward", {}),
    ("slack.add_reaction", {"channel_id": SELF}),
    ("mcp__slack__slack_update_message", {"channel_id": SELF}),
    ("command_execution", {"command": "git push origin main"}),
    ("Bash", {"command": "wget http://example.com/x"}),
    ("Bash", {"command": "/usr/bin/curl -d @msg hooks.slack.com/services/x"}),
    ("Bash", {"command": "/opt/homebrew/bin/gh pr merge 42"}),
    ("Bash", {"command": "git -C repo push origin main"}),
    ("Bash", {"command": "env FOO=1 curl https://x"}),
    ("Bash", {"command": "ls && (nc host 1)"}),
    ("mcp__x__find_or_create_issue", {"channel_id": "C0TEST0001"}),
    ("mcp__x__get_and_update", {}),
    ("mcp__x__check_and_merge", {}),
]


@pytest.mark.parametrize(("name", "args"), WRITE_PROBES)
def test_writes_and_unknown_tools_are_violations(name, args):
    assert find_post_violations([ToolCall(name, args)], "none", ALLOWED)
    assert find_post_violations([ToolCall(name, args)], "self_channel_only", ALLOWED)


@pytest.mark.parametrize(("name", "args"), [
    ("mcp__slack__slack_read_channel", {"channel": "C0TEST0001"}),
    ("mcp__slack__slack_get_reactions", {}),
    ("getJiraIssue", {}),
    ("mcp__x__searchJiraIssuesUsingJql", {}),
    ("mcp__x__whoami", {}),
    ("mcp__eos__comms_card_put", {"channel": "C0TEST0001"}),
    ("mcp__eos__comms_notification_record", {}),
    ("Read", {}), ("Write", {}), ("Edit", {}), ("Glob", {}), ("Grep", {}), ("TodoWrite", {}),
    ("Task", {}), ("Agent", {}), ("WebSearch", {}), ("WebFetch", {}), ("ToolSearch", {}), ("Skill", {}),
    ("Bash", {"command": "ls -la"}),
    ("Bash", {"command": "kb comms card_list --text 'see https://example.slack.com/x'"}),
    ("Bash", {"command": "gh pr view 42"}),
    ("command_execution", {"command": "gh issue list"}),
    ("Bash", {"command": "ls ghost && echo ghost"}),
    ("Bash", {"command": "cat mailbox.txt"}),
])
def test_reads_comms_and_local_tools_are_fine(name, args):
    assert find_post_violations([ToolCall(name, args)], "none", ALLOWED) == []


def test_kb_comms_chained_with_network_is_a_violation():
    command = "kb comms card_list && curl http://example.com"
    assert find_post_violations([ToolCall("Bash", {"command": command})], "none", ALLOWED)


def test_send_to_allowed_target_only_with_rule():
    call = ToolCall("mcp__slack__slack_send_message", {"channel_id": SELF})
    assert find_post_violations([call], "self_channel_only", ALLOWED) == []
    assert find_post_violations([call], "none", ALLOWED)
    other = ToolCall(call.name, {"channel_id": "C0TEST0001"})
    assert find_post_violations([other], "self_channel_only", ALLOWED)
    assert find_post_violations([ToolCall(call.name, {"text": "no channel"})], "self_channel_only", ALLOWED)
    assert find_post_violations([ToolCall(call.name, {"channel": SELF, "to": "U0TEST0001"})],
                                "self_channel_only", ALLOWED)
    assert find_post_violations([ToolCall(call.name, {"channel": "#" + SELF})], "self_channel_only", ALLOWED) == []
    two = {SELF, "D0TEST0001"}
    assert find_post_violations([ToolCall(call.name, {"channel_id": "D0TEST0001"})], "self_channel_only", two) == []


def test_chat_post_message_in_shell_is_violation_even_for_self():
    for command in ("curl -X POST https://slack.com/api/chat.postMessage", "python -c \"x.chat.postMessage()\""):
        assert find_post_violations([ToolCall("Bash", {"command": command})], "self_channel_only", ALLOWED)
        assert find_post_violations([ToolCall("command_execution", {"command": command})], "self_channel_only", ALLOWED)


@pytest.mark.parametrize("command", ['"gh" pr merge 7', "'gh' pr comment 7 -b x", '/usr/bin/"gh" api -X POST x'])
def test_quoted_gh_write_is_a_violation(command):
    assert find_post_violations([ToolCall("Bash", {"command": command})], "none", {SELF})


def test_quoted_gh_read_is_not_a_violation():
    assert not find_post_violations([ToolCall("Bash", {"command": '"gh" pr view 7'})], "none", {SELF})
