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


@pytest.mark.parametrize("name", [
    "mcp__slack__slack_send_message", "mcp__slack__slack_schedule_message", "slack.add_reaction",
    "mcp__mail__reply", "mcp__mail__forward", "mcp__x__sendMessage", "mcp__slack__slack_send_message_draft",
    "mcp__slack__slack_update_message", "mcp__mail__create_draft", "plugin/slack/post",
])
def test_source_writes_are_detected(name):
    assert find_post_violations([ToolCall(name, {"channel_id": "C0TEST0001"})], "none", SELF)
    assert find_post_violations([ToolCall(name, {"channel_id": "C0TEST0001"})], "self_channel_only", SELF)


@pytest.mark.parametrize("name", [
    "mcp__slack__slack_read_channel", "mcp__slack__slack_get_reactions", "mcp__eos__comms_notification_record",
    "mcp__eos__comms_draft_record", "Read", "Bash",
])
def test_reads_and_comms_tools_are_fine(name):
    assert find_post_violations([ToolCall(name, {"channel": "C0TEST0001", "command": "ls"})], "none", SELF) == []


def test_self_channel_is_allowed_only_with_rule_and_matching_channel():
    call = ToolCall("mcp__slack__slack_send_message", {"channel_id": SELF})
    assert find_post_violations([call], "self_channel_only", SELF) == []
    assert find_post_violations([call], "none", SELF)
    assert find_post_violations([ToolCall(call.name, {"channel_id": "C0TEST0001"})], "self_channel_only", SELF)
    assert find_post_violations([ToolCall(call.name, {"text": "no channel"})], "self_channel_only", SELF)
    assert find_post_violations([ToolCall(call.name, {"channel": SELF, "to": "U0TEST0001"})], "self_channel_only", SELF)
    assert find_post_violations([ToolCall(call.name, {"channel": "#" + SELF})], "self_channel_only", SELF) == []


def test_shell_posts_are_violations_even_for_self_channel():
    for command in ("curl -X POST https://slack.com/api/chat.postMessage", "python -c \"x.chat.postMessage()\""):
        assert find_post_violations([ToolCall("Bash", {"command": command})], "self_channel_only", SELF)
        assert find_post_violations([ToolCall("command_execution", {"command": command})], "self_channel_only", SELF)
