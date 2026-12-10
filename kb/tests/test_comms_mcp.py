from __future__ import annotations

import inspect
import re

import pytest
from comms_support import NOW, conn, env, seed_thread  # noqa: F401

from eos_kb import mcp_tools
from eos_kb.chat_rules import SERVER_INSTRUCTIONS
from eos_kb.comms.mcp_defs import COMMS_TOOL_DEFINITIONS
from eos_kb.comms.tools import READ_TOOLS, TOOL_FUNCTIONS
from eos_kb.mcp_tools import McpToolError, TOOL_DEFINITIONS, dispatch_tool, tool_definitions_for_profile

BY_NAME = {t["name"]: t for t in COMMS_TOOL_DEFINITIONS}


def test_every_comms_tool_is_listed_once_with_the_right_annotation():
    listed = {t["name"]: t for t in tool_definitions_for_profile("work") if t["name"].startswith("comms_")}
    assert set(listed) == set(TOOL_FUNCTIONS) == set(BY_NAME)
    assert len([t for t in TOOL_DEFINITIONS if t["name"].startswith("comms_")]) == len(TOOL_FUNCTIONS)
    for name, tool in listed.items():
        expected = mcp_tools._READ_ONLY_IDEMPOTENT if name in READ_TOOLS else mcp_tools._WRITE_LOCAL
        assert tool["annotations"] == expected, name
        assert "Never sends a message" in tool["description"]


def test_no_comms_tool_can_send_or_post():
    for name in BY_NAME:
        assert not re.search(r"send|post", name), name


def test_schemas_match_function_signatures():
    for name, tool in BY_NAME.items():
        params = set(inspect.signature(TOOL_FUNCTIONS[name]).parameters) - {"profile", "environ", "conn", "now"}
        schema = tool["inputSchema"]
        assert set(schema["properties"]) <= params, name
        assert set(schema.get("required", [])) <= set(schema["properties"]), name


def test_server_instructions_stay_short_and_route_pending():
    assert len(SERVER_INSTRUCTIONS) <= 512
    assert "comms_pending" in SERVER_INSTRUCTIONS and "comms_sitting" in SERVER_INSTRUCTIONS


def test_dispatch_through_mcp(env, monkeypatch, tmp_path):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    kb_root = tmp_path / "kb"
    out = dispatch_tool(kb_root, "work", "comms_conversation_upsert",
                        {"id": "C0TEST0001", "source": "chat", "name": "team-a", "kind": "channel"})
    assert "saved" in out["text"]
    out = dispatch_tool(kb_root, "work", "comms_thread_upsert", {
        "id": "T1", "conversation_id": "C0TEST0001", "root_ts": "1", "permalink": "https://example.slack.com/a",
        "parts": [{"text": "Please review"}], "state": "open_ask"})
    assert "T1" in out["text"]
    assert "1 threads." in dispatch_tool(kb_root, "work", "comms_threads", {"untriaged": True})["text"]
    assert dispatch_tool(kb_root, "work", "comms_pending", None)["text"] == "Nothing pending."


def test_comms_errors_become_mcp_errors(env, monkeypatch, tmp_path):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(McpToolError, match="lane"):
        dispatch_tool(tmp_path, "work", "comms_pending", {"lane": "bogus"})
    with pytest.raises(McpToolError, match="not a tool argument"):
        dispatch_tool(tmp_path, "work", "comms_pending", {"now": "2026-01-01"})
    with pytest.raises(McpToolError):
        dispatch_tool(tmp_path, "work", "comms_send_message", {})
    with pytest.raises(McpToolError):
        dispatch_tool(tmp_path, "personal", "comms_status", {})  # no comms.yaml for this profile
