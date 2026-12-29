"""Tests for remote coding-agent launcher and monitor (eos_kb.remote_agents + MCP tools)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from eos_kb.mcp_tools import McpToolError, dispatch_tool
from eos_kb.remote_agents import (
    RemoteAgentError,
    _build_agent_command,
    _extract_native_session_id,
    _mark_codex_session_resumable_in_picker,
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


def test_work_profile_allows_claude_and_codex_only_and_blocks_escape(tmp_path: Path) -> None:
    for agent in ("gemini", "opencode", "antigravity"):
        with pytest.raises(RemoteAgentError, match="not permitted"):
            start_remote_agent("work", name=f"debug-{agent}", prompt="check logs", cwd="backend", agent=agent)

    for agent in ("claude", "codex"):
        with pytest.raises(RemoteAgentError, match="outside"):
            start_remote_agent("work", name="escape", prompt="read", cwd="../personal/eos", agent=agent)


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
    backend_dir = tmp_path / "work" / "example-agent"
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


# --- Codex on the work profile -------------------------------------------------------------

_FAKE_CODEX = r"""#!/usr/bin/env python3
import json, os, sys, pathlib
harness = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
rec = {
    "harness": harness,
    "args": args,
    "cwd": os.getcwd(),
    "codex_home": os.environ.get("CODEX_HOME"),
    "work_dir": os.environ.get("CODEX_WORK_DIR"),
    "personal_dir": os.environ.get("CODEX_PERSONAL_DIR"),
}
with open(os.environ["FAKE_CODEX_RECORD"], "a") as fh:
    fh.write(json.dumps(rec) + "\n")
if os.environ.get("FAKE_CODEX_SLEEP"):
    import time; time.sleep(float(os.environ["FAKE_CODEX_SLEEP"]))
thread = args[2] if args[:2] == ["exec", "resume"] else "019a-thread-" + harness
print(json.dumps({"type": "thread.started", "thread_id": thread}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"{harness} turn ok"}}))
print(json.dumps({"type": "turn.completed"}))
"""


@pytest.fixture()
def fake_codex_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "eos-root"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for harness in ("codex-work", "codex-personal"):
        script = scripts / harness
        script.write_text(_FAKE_CODEX, encoding="utf-8")
        script.chmod(0o755)
    record = tmp_path / "codex-record.jsonl"
    monkeypatch.setenv("EOS_ROOT", str(root))
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    monkeypatch.setenv("EOS_CODEX_WORK_HOME", str(tmp_path / ".codex-work"))
    monkeypatch.setenv("EOS_CODEX_PERSONAL_HOME", str(tmp_path / ".codex-personal"))
    # A leaked parent CODEX_HOME must never decide which account a run uses.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex-personal"))
    monkeypatch.setenv("EOS_REMOTE_AGENTS_SKIP_CAPTURE", "1")
    return record


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_done(profile: str, run_id: str) -> dict:
    for _ in range(100):
        st = status_remote_agent(profile, run_id=run_id)
        if st["status"] != "running":
            return st
        time.sleep(0.05)
    return st


def test_work_codex_command_uses_codex_work_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EOS_CODEX_WORK_HOME", str(tmp_path / ".codex-work"))
    monkeypatch.setenv("EOS_CODEX_PERSONAL_HOME", str(tmp_path / ".codex-personal"))
    cwd = (tmp_path / "work" / "backend").resolve()
    cmd, env, resume = _build_agent_command(
        profile="work", agent="codex", name="w", session_id="s1", prompt="hi", resume=False, cwd=cwd
    )
    assert Path(cmd[0]).name == "codex-work"
    assert cmd[1:] == ["exec", "--json", "hi"]
    assert env == {"CODEX_HOME": str(tmp_path / ".codex-work"), "CODEX_WORK_DIR": str(cwd)}
    assert resume == "codex-work resume s1"

    res_cmd, res_env, _ = _build_agent_command(
        profile="work", agent="codex", name="w", session_id="019a-t", prompt="next", resume=True, cwd=cwd
    )
    assert Path(res_cmd[0]).name == "codex-work"
    assert res_cmd[1:] == ["exec", "resume", "019a-t", "--json", "next"]
    assert res_env["CODEX_HOME"] == str(tmp_path / ".codex-work")

    p_cmd, p_env, p_resume = _build_agent_command(
        profile="personal", agent="codex", name="p", session_id="s2", prompt="hi", resume=False
    )
    assert Path(p_cmd[0]).name == "codex-personal"
    assert p_env == {"CODEX_HOME": str(tmp_path / ".codex-personal")}
    assert p_resume == "codex-personal resume s2"

    for agent in ("gemini", "opencode"):
        with pytest.raises(RemoteAgentError, match="not permitted"):
            _build_agent_command(profile="work", agent=agent, name="x", session_id="s", prompt="p")


def test_work_codex_full_lifecycle_isolated_from_personal(tmp_path: Path, fake_codex_root: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    started = dispatch_tool(
        kb,
        "work",
        "agent_start",
        {"name": "Codex Work Probe", "prompt": "say ok", "cwd": "backend", "agent": "codex", "wait_seconds": 5},
    )
    run = started["run"]
    run_id = run["run_id"]
    assert run["profile"] == "work" and run["agent"] == "codex"
    assert run["status"] == "completed"
    assert run["session_id"] == "019a-thread-codex-work"
    assert run["resume_command"] == "codex-work resume 019a-thread-codex-work"
    assert "codex-work turn ok" in started["text"]
    assert (tmp_path / "remote-agents" / "work" / run_id / "meta.json").is_file()
    assert not (tmp_path / "remote-agents" / "personal" / run_id).exists()

    first = _records(fake_codex_root)[-1]
    backend = str((tmp_path / "work" / "backend").resolve())
    assert first["harness"] == "codex-work"
    assert first["args"][:2] == ["exec", "--json"]
    assert first["codex_home"] == str(tmp_path / ".codex-work")
    assert first["work_dir"] == backend and first["cwd"] == backend
    assert first["personal_dir"] is None

    # list / status / logs / wait stay on work and expose the work resume command
    assert [r["run_id"] for r in list_remote_agents("work")] == [run_id]
    assert list_remote_agents("personal") == []
    assert "codex-work resume 019a-thread-codex-work" in dispatch_tool(kb, "work", "agent_status", {})["text"]
    assert "codex-work turn ok" in dispatch_tool(kb, "work", "agent_logs", {"run_id": run_id})["text"]
    assert dispatch_tool(kb, "work", "agent_wait", {"wait_seconds": 0})["run"]["new_events"] == []

    # follow-up resumes the native Codex thread through codex-work, by thread-ID selector
    fu = dispatch_tool(kb, "work", "agent_followup", {"run_id": "019a-thread-codex-work", "prompt": "again", "wait_seconds": 5})
    assert fu["run"]["run_id"] == run_id and fu["run"]["turns"] == 2
    second = _records(fake_codex_root)[-1]
    assert second["harness"] == "codex-work"
    assert second["args"][:4] == ["exec", "resume", "019a-thread-codex-work", "--json"]
    assert second["codex_home"] == str(tmp_path / ".codex-work")

    # personal endpoint cannot address the work run by id, name, thread, or traversal
    for selector in (run_id, "Codex Work Probe", "019a-thread-codex-work", f"../work/{run_id}"):
        with pytest.raises(McpToolError):
            dispatch_tool(kb, "personal", "agent_status", {"run_id": selector})
        with pytest.raises(McpToolError):
            dispatch_tool(kb, "personal", "agent_stop", {"run_id": selector})
        with pytest.raises(McpToolError):
            dispatch_tool(kb, "personal", "agent_followup", {"run_id": selector, "prompt": "x"})

    # personal codex keeps its own harness and home
    p = start_remote_agent("personal", name="Codex Personal Probe", prompt="hi", cwd="eos", agent="codex")
    pst = _wait_done("personal", p["run_id"])
    assert pst["resume_command"] == "codex-personal resume 019a-thread-codex-personal"
    prec = _records(fake_codex_root)[-1]
    assert prec["harness"] == "codex-personal"
    assert prec["codex_home"] == str(tmp_path / ".codex-personal")
    assert prec["work_dir"] is None
    assert [r["run_id"] for r in list_remote_agents("work")] == [run_id]


def test_work_codex_stop_running(tmp_path: Path, fake_codex_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_SLEEP", "30")
    meta = start_remote_agent("work", name="Codex Long", prompt="sleep", cwd="backend", agent="codex")
    assert status_remote_agent("work", run_id=meta["run_id"])["status"] == "running"
    with pytest.raises(RemoteAgentError, match="still running"):
        followup_remote_agent("work", run_id=meta["run_id"], prompt="x")
    stopped = stop_remote_agent("work", run_id=meta["run_id"])
    assert stopped["status"] == "stopped"
    assert status_remote_agent("work", run_id=meta["run_id"])["status"] == "stopped"


def test_run_id_traversal_and_active_run_tampering_rejected(tmp_path: Path) -> None:
    meta = start_remote_agent(
        "personal",
        name="Personal Secret",
        prompt="private",
        cwd="eos",
        agent="claude",
        command_override=[sys.executable, "-c", "print('x')"],
    )
    _wait_done("personal", meta["run_id"])
    for selector in (f"../personal/{meta['run_id']}", str(tmp_path / "remote-agents" / "personal" / meta["run_id"])):
        with pytest.raises(RemoteAgentError, match="Unknown"):
            status_remote_agent("work", run_id=selector)
        with pytest.raises(RemoteAgentError, match="Unknown"):
            stop_remote_agent("work", run_id=selector)
    assert status_remote_agent("personal", run_id=meta["run_id"])["status"] == "completed"

    # A forged active_run pointer or a copied meta.json from another profile is not honored.
    work_runs = tmp_path / "remote-agents" / "work"
    work_runs.mkdir(parents=True, exist_ok=True)
    (work_runs / "active_run.txt").write_text(f"../personal/{meta['run_id']}\n", encoding="utf-8")
    with pytest.raises(RemoteAgentError, match="No active"):
        status_remote_agent("work")
    forged = work_runs / "forged-run"
    forged.mkdir()
    (forged / "meta.json").write_text(
        (tmp_path / "remote-agents" / "personal" / meta["run_id"] / "meta.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert list_remote_agents("work") == []
    with pytest.raises(RemoteAgentError, match="Unknown"):
        status_remote_agent("work", run_id="forged-run")


def test_cwd_symlinks_canonicalized_and_escapes_rejected(tmp_path: Path, fake_codex_root: Path) -> None:
    work = tmp_path / "work"
    (work / "link-to-personal").symlink_to(tmp_path / "personal" / "eos", target_is_directory=True)
    (work / "link-to-backend").symlink_to(work / "backend", target_is_directory=True)
    with pytest.raises(RemoteAgentError, match="outside"):
        start_remote_agent("work", name="sym escape", prompt="p", cwd="link-to-personal", agent="codex")
    with pytest.raises(RemoteAgentError, match="outside"):
        start_remote_agent("work", name="abs escape", prompt="p", cwd=str(work / "link-to-personal"), agent="codex")

    meta = start_remote_agent("work", name="sym ok", prompt="p", cwd="link-to-backend", agent="codex")
    assert meta["cwd"] == str((work / "backend").resolve())
    _wait_done("work", meta["run_id"])

    # The stored cwd later swapped for a symlink into personal: follow-up must refuse.
    run_dir = tmp_path / "remote-agents" / "work" / meta["run_id"]
    m = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    m["cwd"] = str(work / "link-to-personal")
    (run_dir / "meta.json").write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(RemoteAgentError, match="outside"):
        followup_remote_agent("work", run_id=meta["run_id"], prompt="again")


def test_tool_definitions_agent_enum_per_profile() -> None:
    from eos_kb.mcp_tools import TOOL_DEFINITIONS, tool_definitions_for_profile

    def agent_enum(tools: list[dict]) -> list[str]:
        start = next(t for t in tools if t["name"] == "agent_start")
        return start["inputSchema"]["properties"]["agent"]["enum"]

    assert agent_enum(tool_definitions_for_profile("work")) == ["claude", "codex"]
    assert agent_enum(tool_definitions_for_profile("personal")) == ["claude", "codex", "gemini", "opencode"]
    # The shared definition is not mutated by per-profile narrowing.
    assert agent_enum(TOOL_DEFINITIONS) == ["claude", "codex", "gemini", "opencode"]
    assert [t["name"] for t in tool_definitions_for_profile("work")] == [t["name"] for t in TOOL_DEFINITIONS]


# --- Optional model parameter -----------------------------------------------------------------


def test_build_agent_command_forwards_model_for_claude_and_codex(tmp_path: Path) -> None:
    for profile in ("work", "personal"):
        new_cmd, _, _ = _build_agent_command(
            profile=profile, agent="claude", name="n", session_id="s1", prompt="hi", model="claude-opus-5-5"
        )
        assert Path(new_cmd[0]).name == f"claude-{profile}"
        assert new_cmd[1:7] == ["-n", "n", "--session-id", "s1", "--model", "claude-opus-5-5"]
        assert new_cmd[7:9] == ["-p", "hi"]
        res_cmd, _, _ = _build_agent_command(
            profile=profile, agent="claude", name="n", session_id="s1", prompt="hi", resume=True, model="opus"
        )
        assert res_cmd[1:5] == ["--resume", "s1", "--model", "opus"]
        assert res_cmd[5:7] == ["-p", "hi"]

        cx_cmd, _, _ = _build_agent_command(
            profile=profile, agent="codex", name="n", session_id="t1", prompt="hi", model="gpt-5.1-codex"
        )
        assert cx_cmd[1:] == ["exec", "--model", "gpt-5.1-codex", "--json", "hi"]
        cx_res, _, _ = _build_agent_command(
            profile=profile, agent="codex", name="n", session_id="t1", prompt="hi", resume=True, model="gpt-5.1-codex"
        )
        assert cx_res[1:] == ["exec", "resume", "t1", "--model", "gpt-5.1-codex", "--json", "hi"]

    # No model (or blank) keeps the exact previous command lines.
    for model in (None, "", "   "):
        cmd, _, _ = _build_agent_command(profile="work", agent="claude", name="n", session_id="s", prompt="p", model=model)
        assert "--model" not in cmd

    # gemini/opencode ignore the model.
    for agent in ("gemini", "opencode"):
        cmd, _, _ = _build_agent_command(profile="personal", agent=agent, name="n", session_id="s", prompt="p", model="x")
        assert "--model" not in cmd and "-m" not in cmd

    # Values that could be parsed as another flag or split into extra args are rejected.
    for bad in ("--dangerously-skip-permissions", "-p", "opus extra", "opus;rm", "a" * 200):
        with pytest.raises(RemoteAgentError, match="Invalid model"):
            _build_agent_command(profile="work", agent="claude", name="n", session_id="s", prompt="p", model=bad)


_FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys, pathlib
harness = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["FAKE_CLAUDE_RECORD"], "a") as fh:
    fh.write(json.dumps({"harness": harness, "args": args, "cwd": os.getcwd()}) + "\n")
print(json.dumps({"type": "result", "subtype": "success", "result": f"{harness} ok"}))
"""


@pytest.fixture()
def fake_claude_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "eos-root"
    scripts = root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for harness in ("claude-work", "claude-personal"):
        script = scripts / harness
        script.write_text(_FAKE_CLAUDE, encoding="utf-8")
        script.chmod(0o755)
    record = tmp_path / "claude-record.jsonl"
    monkeypatch.setenv("EOS_ROOT", str(root))
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-test"))
    monkeypatch.setenv("EOS_REMOTE_AGENTS_SKIP_CAPTURE", "1")
    return record


def _model_of(args: list[str]) -> str | None:
    return args[args.index("--model") + 1] if "--model" in args else None


@pytest.mark.parametrize(("profile", "cwd"), [("work", "backend"), ("personal", "eos")])
def test_agent_start_model_new_resume_and_switch(
    tmp_path: Path, fake_claude_root: Path, profile: str, cwd: str
) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    started = dispatch_tool(
        kb,
        profile,
        "agent_start",
        {"name": "Model Probe", "prompt": "say ok", "cwd": cwd, "model": "claude-opus-5-5", "wait_seconds": 5},
    )
    run = started["run"]
    run_id = run["run_id"]
    assert run["status"] == "completed" and run["model"] == "claude-opus-5-5"
    assert "- Model: `claude-opus-5-5`" in started["text"]
    first = _records(fake_claude_root)[-1]
    assert first["harness"] == f"claude-{profile}"
    assert first["args"][:2] == ["-n", "Model Probe"]
    assert "--session-id" in first["args"] and _model_of(first["args"]) == "claude-opus-5-5"

    # Same logical name -> agent_start resumes with --resume and keeps the run's model.
    again = dispatch_tool(kb, profile, "agent_start", {"name": "Model Probe", "prompt": "next", "cwd": cwd, "wait_seconds": 5})
    assert again["run"]["run_id"] == run_id and again["run"]["turns"] == 2
    second = _records(fake_claude_root)[-1]
    assert second["args"][:2] == ["--resume", run["session_id"]]
    assert _model_of(second["args"]) == "claude-opus-5-5"

    # Explicit session + new model switches the resumed session's model and persists it.
    switched = dispatch_tool(
        kb, profile, "agent_start", {"name": "x", "prompt": "third", "session": run_id, "model": "sonnet", "wait_seconds": 5}
    )
    assert switched["run"]["model"] == "sonnet"
    third = _records(fake_claude_root)[-1]
    assert third["args"][:2] == ["--resume", run["session_id"]] and _model_of(third["args"]) == "sonnet"
    assert status_remote_agent(profile, run_id=run_id)["model"] == "sonnet"
    fu = dispatch_tool(kb, profile, "agent_followup", {"run_id": run_id, "prompt": "fourth", "wait_seconds": 5})
    assert fu["run"]["turns"] == 4 and _model_of(_records(fake_claude_root)[-1]["args"]) == "sonnet"

    # The other profile never sees this run.
    other = "personal" if profile == "work" else "work"
    assert list_remote_agents(other) == []


def test_agent_start_without_model_omits_flag_and_rejects_bad_model(tmp_path: Path, fake_claude_root: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    started = dispatch_tool(kb, "work", "agent_start", {"name": "No Model", "prompt": "hi", "cwd": "backend", "wait_seconds": 5})
    assert started["run"]["model"] is None and "- Model:" not in started["text"]
    assert "--model" not in _records(fake_claude_root)[-1]["args"]
    with pytest.raises(McpToolError, match="Invalid model"):
        dispatch_tool(kb, "work", "agent_start", {"name": "Bad", "prompt": "hi", "cwd": "backend", "model": "--yolo"})
    with pytest.raises(McpToolError, match="Invalid model"):
        dispatch_tool(kb, "work", "agent_start", {"name": "No Model", "prompt": "hi", "cwd": "backend", "model": "a b"})


def test_agent_start_model_rollover_keeps_model(
    tmp_path: Path, fake_claude_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EOS_REMOTE_AGENT_MAX_TURNS", "1")
    kb = tmp_path / "kb"
    kb.mkdir()
    first = dispatch_tool(
        kb, "work", "agent_start", {"name": "Roll", "prompt": "a", "cwd": "backend", "model": "opus", "wait_seconds": 5}
    )
    rolled = dispatch_tool(kb, "work", "agent_start", {"name": "Roll", "prompt": "b", "cwd": "backend", "wait_seconds": 5})
    assert rolled["run"]["rolled_over_from"] == first["run"]["run_id"]
    assert rolled["run"]["model"] == "opus"
    last = _records(fake_claude_root)[-1]["args"]
    assert "--session-id" in last and _model_of(last) == "opus"


def test_work_codex_agent_start_forwards_model(tmp_path: Path, fake_codex_root: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    started = dispatch_tool(
        kb,
        "work",
        "agent_start",
        {"name": "Codex Model", "prompt": "hi", "cwd": "backend", "agent": "codex", "model": "gpt-5.1-codex", "wait_seconds": 5},
    )
    assert started["run"]["model"] == "gpt-5.1-codex"
    assert _records(fake_codex_root)[-1]["args"][:4] == ["exec", "--model", "gpt-5.1-codex", "--json"]
    dispatch_tool(kb, "work", "agent_start", {"name": "Codex Model", "prompt": "again", "cwd": "backend", "agent": "codex", "wait_seconds": 5})
    assert _records(fake_codex_root)[-1]["args"][:6] == [
        "exec", "resume", "019a-thread-codex-work", "--model", "gpt-5.1-codex", "--json"
    ]


def test_agent_start_schema_exposes_model_for_both_profiles() -> None:
    from eos_kb.mcp_tools import tool_definitions_for_profile

    for profile in ("work", "personal"):
        start = next(t for t in tool_definitions_for_profile(profile) if t["name"] == "agent_start")
        model = start["inputSchema"]["properties"]["model"]
        assert model["type"] == "string" and "--model" in model["description"]
        assert "model" not in start["inputSchema"]["required"]
        assert "claude-opus-5-5" in start["description"]


def test_claude_command_sets_print_bg_wait_ceiling_zero_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", raising=False)
    for profile, sub in (("work", "backend"), ("personal", "eos")):
        cwd = (tmp_path / profile / sub).resolve()
        for resume in (False, True):
            _, extra_env, _ = _build_agent_command(
                profile=profile,
                agent="claude",
                name="bg-check",
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="hi",
                resume=resume,
                cwd=cwd,
            )
            assert extra_env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "0"

    monkeypatch.setenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "3600000")
    _, override_env, _ = _build_agent_command(
        profile="work",
        agent="claude",
        name="bg-check",
        session_id="11111111-2222-3333-4444-555555555555",
        prompt="hi",
        resume=False,
    )
    assert override_env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "3600000"


def test_claude_wrappers_export_print_bg_wait_ceiling() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    for script_name in ("claude-work", "claude-personal"):
        env = os.environ.copy()
        env['EOS_ROOT'] = str(repo_root)
        env.pop("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", None)
        res = subprocess.run(
            ["bash", str(repo_root / "scripts" / script_name), "--dry-run"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0" in res.stdout

        env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = "900000"
        res_override = subprocess.run(
            ["bash", str(repo_root / "scripts" / script_name), "--dry-run"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=900000" in res_override.stdout


def _seed_codex_state(codex_home: Path, sid: str, *, extra_sid: str | None = None) -> Path:
    rollout_dir = codex_home / "sessions" / "2026" / "12" / "07"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    rollout_file = rollout_dir / f"rollout-2026-12-07T00-00-00-{sid}.jsonl"
    rollout_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-07T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": sid, "source": "exec", "originator": "codex_exec"},
            }
        )
        + "\n"
        + json.dumps({"timestamp": "2026-12-07T00:00:01Z", "type": "event_msg", "payload": {"type": "task_started"}})
        + "\n",
        encoding="utf-8",
    )
    db_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT NOT NULL,
                source TEXT NOT NULL,
                originator TEXT,
                name TEXT,
                cwd TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT INTO threads (id, rollout_path, source, originator, name, cwd, archived) VALUES (?, ?, 'exec', 'codex_exec', NULL, '/tmp/backend', 0)",
            (sid, str(rollout_file)),
        )
        if extra_sid:
            conn.execute(
                "INSERT INTO threads (id, rollout_path, source, originator, name, cwd, archived) VALUES (?, ?, 'exec', 'codex_exec', NULL, '/tmp/backend', 0)",
                (extra_sid, str(rollout_dir / f"rollout-2026-12-07T00-00-00-{extra_sid}.jsonl")),
            )
        conn.commit()
    return rollout_file


def test_mark_codex_session_resumable_in_picker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / ".codex-work"
    monkeypatch.setenv("EOS_CODEX_WORK_HOME", str(codex_home))
    sid = "01a24954-e90a-7bb0-8b03-986c4d4dbea7"
    other_sid = "01a24954-0000-0000-0000-000000000000"
    rollout_file = _seed_codex_state(codex_home, sid, extra_sid=other_sid)

    _mark_codex_session_resumable_in_picker("work", sid, name="Example Verify")
    # Calling twice must be idempotent (no duplicate session_index entry).
    _mark_codex_session_resumable_in_picker("work", sid, name="Example Verify")

    with sqlite3.connect(str(codex_home / "state_5.sqlite")) as conn:
        target = conn.execute("SELECT source, originator, name FROM threads WHERE id = ?", (sid,)).fetchone()
        unrelated = conn.execute("SELECT source, originator, name FROM threads WHERE id = ?", (other_sid,)).fetchone()
    assert target == ("cli", "codex-tui", "Example Verify")
    assert unrelated == ("exec", "codex_exec", None)

    rollout_lines = rollout_file.read_text(encoding="utf-8").splitlines()
    assert len(rollout_lines) == 2
    first_meta = json.loads(rollout_lines[0])
    assert first_meta["payload"]["source"] == "cli"
    assert first_meta["payload"]["originator"] == "codex-tui"
    assert json.loads(rollout_lines[1])["type"] == "event_msg"

    index_lines = [
        json.loads(line)
        for line in (codex_home / "session_index.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(index_lines) == 1
    assert index_lines[0]["id"] == sid and index_lines[0]["thread_name"] == "Example Verify"


def test_codex_exec_run_promotes_session_for_resume_picker(tmp_path: Path, fake_codex_root: Path) -> None:
    codex_home = tmp_path / ".codex-work"
    sid = "019a-thread-codex-work"
    rollout_file = _seed_codex_state(codex_home, sid)

    kb = tmp_path / "kb"
    kb.mkdir()
    started = dispatch_tool(
        kb,
        "work",
        "agent_start",
        {"name": "Codex Picker E2E", "prompt": "hi", "cwd": "backend", "agent": "codex", "wait_seconds": 5},
    )
    run_id = started["run"]["run_id"]
    st = _wait_done("work", run_id)
    assert st["status"] == "completed"

    with sqlite3.connect(str(codex_home / "state_5.sqlite")) as conn:
        row = conn.execute("SELECT source, originator, name FROM threads WHERE id = ?", (sid,)).fetchone()
    assert row == ("cli", "codex-tui", "Codex Picker E2E")

    first_meta = json.loads(rollout_file.read_text(encoding="utf-8").splitlines()[0])
    assert first_meta["payload"]["source"] == "cli"
    assert first_meta["payload"]["originator"] == "codex-tui"


# --- skip_git_repo_check -------------------------------------------------------------------------


def test_build_agent_command_skip_git_repo_check_codex_only() -> None:
    new_cmd, _, _ = _build_agent_command(
        profile="work", agent="codex", name="n", session_id="t1", prompt="hi", skip_git_repo_check=True
    )
    assert new_cmd[1:] == ["exec", "--skip-git-repo-check", "--json", "hi"]
    res_cmd, _, _ = _build_agent_command(
        profile="work", agent="codex", name="n", session_id="t1", prompt="hi", resume=True,
        model="gpt-5.1-codex", skip_git_repo_check=True,
    )
    assert res_cmd[1:] == ["exec", "--skip-git-repo-check", "resume", "t1", "--model", "gpt-5.1-codex", "--json", "hi"]
    default_cmd, _, _ = _build_agent_command(profile="work", agent="codex", name="n", session_id="t1", prompt="hi")
    assert "--skip-git-repo-check" not in default_cmd
    claude_cmd, _, _ = _build_agent_command(
        profile="work", agent="claude", name="n", session_id="s", prompt="hi", skip_git_repo_check=True
    )
    assert "--skip-git-repo-check" not in claude_cmd


def test_skip_git_repo_check_persists_and_follows_up(tmp_path: Path, fake_codex_root: Path) -> None:
    meta = start_remote_agent(
        "work", name="Comms Probe", prompt="go", cwd="backend", agent="codex", force_new=True,
        skip_git_repo_check=True,
    )
    assert meta["skip_git_repo_check"] is True
    _wait_done("work", meta["run_id"])
    assert _records(fake_codex_root)[-1]["args"][:2] == ["exec", "--skip-git-repo-check"]
    followup_remote_agent("work", run_id=meta["run_id"], prompt="again")
    _wait_done("work", meta["run_id"])
    assert _records(fake_codex_root)[-1]["args"][:4] == ["exec", "--skip-git-repo-check", "resume", "019a-thread-codex-work"]

    plain = start_remote_agent("work", name="Plain Probe", prompt="go", cwd="backend", agent="codex", force_new=True)
    assert plain["skip_git_repo_check"] is False
    _wait_done("work", plain["run_id"])
    assert "--skip-git-repo-check" not in _records(fake_codex_root)[-1]["args"]
