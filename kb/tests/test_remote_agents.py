"""Tests for remote coding-agent launcher and monitor (eos_kb.remote_agents + MCP tools)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from eos_kb.mcp_tools import McpToolError, dispatch_tool
from eos_kb.remote_agents import (
    RemoteAgentError,
    _build_agent_command,
    _extract_native_session_id,
    _mark_session_resumable_in_picker,
    _parse_agent_stream_events,
    followup_remote_agent,
    list_remote_agents,
    logs_remote_agent,
    start_remote_agent,
    status_remote_agent,
    stop_remote_agent,
    wait_remote_agent,
)


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work_root = tmp_path / "work"
    personal_root = tmp_path / "personal"
    (work_root / "backend").mkdir(parents=True)
    (personal_root / "eos").mkdir(parents=True)
    monkeypatch.setenv("EOS_WORK_ROOT", str(work_root))
    monkeypatch.setenv("EOS_PERSONAL_ROOT", str(personal_root))
    monkeypatch.setenv("EOS_REMOTE_AGENTS_DIR", str(tmp_path / "remote-agents"))


def test_work_profile_allows_only_claude_and_blocks_escape(tmp_path: Path) -> None:
    with pytest.raises(RemoteAgentError, match="not permitted"):
        start_remote_agent("work", name="debug-codex", prompt="check logs", cwd="backend", agent="codex")

    with pytest.raises(RemoteAgentError, match="outside"):
        start_remote_agent("work", name="escape", prompt="read", cwd="../personal/eos", agent="claude")


def test_start_monitor_followup_and_stop_lifecycle(tmp_path: Path) -> None:
    fake_stream = json.dumps(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Root cause found in worker.py"}]},
        }
    )
    fake_result = json.dumps({"type": "result", "result": "Fixed root cause summary."})
    cmd = [sys.executable, "-c", f"print({fake_stream!r}); print({fake_result!r})"]

    meta = start_remote_agent(
        "work",
        name="Order Sync Debug",
        prompt="Investigate order sync lag",
        cwd="backend",
        agent="claude",
        command_override=cmd,
    )
    run_id = meta["run_id"]
    assert meta["name"] == "Order Sync Debug"
    assert meta["profile"] == "work"

    for _ in range(30):
        st = status_remote_agent("work", run_id=run_id)
        if st["status"] != "running":
            break
        time.sleep(0.1)

    assert st["status"] == "completed"
    assert st["final_result"] == "Fixed root cause summary."
    assert any("Root cause found" in e for e in st["recent_events"])

    # Profile isolation: personal cannot see work runs
    assert list_remote_agents("personal") == []
    assert len(list_remote_agents("work")) == 1

    # Logs formatted cleanly
    log_res = logs_remote_agent("work", run_id=run_id)
    assert "Root cause found" in log_res["text"]

    # Follow-up increments turn and appends output
    followup_cmd = [
        sys.executable,
        "-c",
        f"print({json.dumps({'type': 'result', 'result': 'Follow-up complete.'})!r})",
    ]
    meta2 = followup_remote_agent("work", run_id=run_id, prompt="Check tests too", command_override=followup_cmd)
    assert meta2["turns"] == 2
    for _ in range(30):
        st2 = status_remote_agent("work", run_id=run_id)
        if st2["status"] != "running":
            break
        time.sleep(0.1)
    assert st2["status"] == "completed"
    assert st2["final_result"] == "Follow-up complete."


def test_stop_running_agent(tmp_path: Path) -> None:
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    meta = start_remote_agent(
        "personal",
        name="Long Job",
        prompt="sleep",
        cwd="eos",
        agent="codex",
        command_override=cmd,
    )
    stopped = stop_remote_agent("personal", run_id=meta["run_id"])
    assert stopped["status"] == "stopped"


def test_mcp_dispatch_enforces_work_claude_only(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    with pytest.raises(McpToolError, match="not permitted"):
        dispatch_tool(
            kb,
            "work",
            "agent_start",
            {"name": "bad", "prompt": "hi", "cwd": "backend", "agent": "gemini"},
        )
    res = dispatch_tool(kb, "work", "agent_list", {})
    assert "No remote agent sessions" in res["text"]


def test_handoff_needs_input_and_followup_resume(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    runs_dir = tmp_path / "remote-agents" / "work"
    # Fake agent writes handoff.json with state=needs_input into its run_dir
    script_turn1 = (
        "import json, pathlib; "
        f"rd = sorted(p for p in pathlib.Path({str(runs_dir)!r}).iterdir() if p.is_dir())[-1]; "
        "payload = {'state': 'needs_input', 'summary': 'Found 2 retry queues', "
        "'questions': ['Should we drain dead-letter queue first?'], 'next_step': 'Run fix script'}; "
        "(rd / 'handoff.json').write_text(json.dumps(payload))"
    )
    meta = start_remote_agent(
        "work",
        name="DLQ Debug",
        prompt="Debug retry queue",
        cwd="backend",
        agent="claude",
        command_override=[sys.executable, "-c", script_turn1],
    )
    run_id = meta["run_id"]
    for _ in range(30):
        st = status_remote_agent("work", run_id=run_id)
        if st["status"] != "running":
            break
        time.sleep(0.1)

    assert st["status"] == "needs_input"
    assert st["handoff"]["questions"] == ["Should we drain dead-letter queue first?"]

    mcp_st = dispatch_tool(kb, "work", "agent_status", {})
    assert "Needs Your Input" in mcp_st["text"]
    assert "Should we drain dead-letter queue first?" in mcp_st["text"]

    # Follow-up without run_id uses the sticky active session, archives turn 1 handoff, and completes
    script_turn2 = (
        "import json, pathlib; "
        f"rd = pathlib.Path({str(runs_dir / run_id)!r}); "
        "(rd / 'handoff.json').write_text(json.dumps({'state': 'completed', 'summary': 'Drained DLQ and verified', 'questions': []}))"
    )
    followup_remote_agent(
        "work",
        prompt="Yes, drain DLQ first",
        command_override=[sys.executable, "-c", script_turn2],
    )
    for _ in range(30):
        st2 = status_remote_agent("work", run_id=run_id)
        if st2["status"] != "running":
            break
        time.sleep(0.1)

    assert st2["status"] == "completed"
    assert (runs_dir / run_id / "handoff-turn-1.json").is_file()
    assert st2["handoff"]["summary"] == "Drained DLQ and verified"


def test_wait_and_incremental_cursor(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    ev1 = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Step 1 done"}]}})
    ev2 = json.dumps({"type": "result", "result": "All done"})
    cmd = [sys.executable, "-c", f"print({ev1!r}); print({ev2!r})"]

    meta = start_remote_agent("work", name="Cursor Test", prompt="test", cwd="backend", agent="claude", command_override=cmd)
    first = wait_remote_agent("work", run_id=meta["run_id"], wait_seconds=5)
    assert first["status"] == "completed"
    assert len(first["new_events"]) == 2

    # Second wait returns 0 duplicate events
    second = wait_remote_agent("work", wait_seconds=0)
    assert second["new_events"] == []
    assert second["final_result"] == "All done"

    # MCP agent_wait works without run_id
    mcp_wait = dispatch_tool(kb, "work", "agent_wait", {"wait_seconds": 0})
    assert "All done" in mcp_wait["text"]


def test_default_cwd_name_resolution_and_auto_rollover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend_dir = tmp_path / "work" / "sample-agent"
    backend_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EOS_BACKEND_DIR", str(backend_dir))
    monkeypatch.setenv("EOS_REMOTE_AGENT_MAX_TURNS", "2")
    monkeypatch.setenv("EOS_REMOTE_AGENTS_SKIP_CAPTURE", "1")

    meta = start_remote_agent(
        "work",
        name="Prod Health Logical",
        prompt="Initial check",
        cwd=None,
        agent="claude",
        command_override=[sys.executable, "-c", "print('ok')"],
    )
    assert Path(meta["cwd"]) == backend_dir.resolve()
    assert meta.get("tmux_window") is None
    run1_id = meta["run_id"]
    for _ in range(30):
        st = status_remote_agent("work", run_id="Prod Health Logical")
        if st["status"] != "running":
            break
        time.sleep(0.1)
    assert st["run_id"] == run1_id

    # Follow-up by Claude session_id prefix works and hits turn 2
    sid_prefix = meta["session_id"][:8]
    meta_t2 = followup_remote_agent(
        "work",
        run_id=sid_prefix,
        prompt="Turn 2",
        command_override=[sys.executable, "-c", "print('t2')"],
    )
    assert meta_t2["run_id"] == run1_id
    assert meta_t2["turns"] == 2
    for _ in range(30):
        st2 = status_remote_agent("work", run_id=run1_id)
        if st2["status"] != "running":
            break
        time.sleep(0.1)

    # Turn 3 triggers auto-rollover (max_turns=2) into part 2 with parent_run_id
    meta_t3 = followup_remote_agent(
        "work",
        run_id="Prod Health Logical",
        prompt="Turn 3 needs fresh context",
        command_override=[sys.executable, "-c", "print('t3')"],
    )
    assert meta_t3["run_id"] != run1_id
    assert meta_t3["parent_run_id"] == run1_id
    assert meta_t3["part"] == 2
    assert meta_t3["name"] == "Prod Health Logical (part 2)"
    assert meta_t3["rolled_over_from"] == run1_id
    for _ in range(30):
        st3 = status_remote_agent("work", run_id=meta_t3["run_id"])
        if st3["status"] != "running":
            break
        time.sleep(0.1)


def test_mark_session_resumable_in_picker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / ".claude-work"
    proj = cfg / "projects" / "-tmp-work"
    proj.mkdir(parents=True)
    sid = "11111111-2222-3333-4444-555555555555"
    jsonl = proj / f"{sid}.jsonl"
    jsonl.write_text('{"type":"user","entrypoint":"sdk-cli","sessionId":"' + sid + '"}\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))

    _mark_session_resumable_in_picker("work", sid)
    text = jsonl.read_text(encoding="utf-8")
    assert '"entrypoint":"cli"' in text
    assert '"entrypoint":"sdk-cli"' not in text


def test_codex_opencode_gemini_command_and_event_parsing(tmp_path: Path) -> None:
    codex_cmd, _, codex_res = _build_agent_command(
        profile="personal", agent="codex", name="c1", session_id="s1", prompt="hi", resume=False
    )
    assert "exec" in codex_cmd and "--json" in codex_cmd
    codex_res_cmd, _, _ = _build_agent_command(
        profile="personal", agent="codex", name="c1", session_id="thr_123", prompt="next", resume=True
    )
    assert codex_res_cmd[-4:] == ["resume", "thr_123", "--json", "next"]

    oc_cmd, _, _ = _build_agent_command(
        profile="personal", agent="opencode", name="My OC", session_id="s1", prompt="hi", resume=False
    )
    assert "--title" in oc_cmd and "My OC" in oc_cmd and "--format" in oc_cmd
    oc_res_cmd, _, _ = _build_agent_command(
        profile="personal", agent="opencode", name="My OC", session_id="ses_abc", prompt="next", resume=True
    )
    assert "--session" in oc_res_cmd and "ses_abc" in oc_res_cmd

    gem_cmd, _, gem_res = _build_agent_command(
        profile="personal", agent="gemini", name="My Gem", session_id="g-uuid", prompt="hi", resume=False
    )
    assert "--session-id" in gem_cmd and "--output-format" in gem_cmd
    assert "gemini-eos --resume g-uuid" == gem_res

    # Native ID extraction & parsing for codex and opencode
    codex_log = tmp_path / "codex.log"
    codex_log.write_text(
        '{"type":"thread.started","thread_id":"01a2-thread"}\n'
        '{"type":"item.completed","item":{"type":"agent_message","text":"Codex answer"}}\n',
        encoding="utf-8",
    )
    assert _extract_native_session_id("codex", codex_log) == "01a2-thread"
    c_events, c_res = _parse_agent_stream_events("codex", codex_log)
    assert c_res == "Codex answer" and any("Codex answer" in e for e in c_events)

    oc_log = tmp_path / "oc.log"
    oc_log.write_text(
        '{"type":"step_start","sessionID":"ses_xyz999"}\n'
        '{"type":"text","sessionID":"ses_xyz999","part":{"type":"text","text":"OpenCode answer"}}\n',
        encoding="utf-8",
    )
    assert _extract_native_session_id("opencode", oc_log) == "ses_xyz999"
    o_events, o_res = _parse_agent_stream_events("opencode", oc_log)
    assert o_res == "OpenCode answer" and any("OpenCode answer" in e for e in o_events)
