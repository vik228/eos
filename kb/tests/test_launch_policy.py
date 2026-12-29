from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from eos_kb import remote_agents
from eos_kb.mcp_tools import McpToolError, dispatch_tool
from eos_kb.remote_agents import RemoteAgentError, followup_remote_agent, start_remote_agent

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "agent-launch-policy.local.example.json"
HOOK = REPO / "scripts" / "eos-launch-hook"
NOOP = [sys.executable, "-c", "print('ok')"]


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "work" / "backend").mkdir(parents=True)
    scripts = tmp_path / "eos" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("claude-work", "codex-work"):
        (scripts / name).write_text("#!/bin/sh\nexit 0\n")
        (scripts / name).chmod(0o755)
    policy = tmp_path / "policy.json"
    policy.write_text(EXAMPLE.read_text())
    for key, value in {
        "EOS_ROOT": tmp_path / "eos",
        "EOS_WORK_ROOT": tmp_path / "work",
        "EOS_REMOTE_AGENTS_DIR": tmp_path / "runs",
        "EOS_LAUNCH_POLICY": policy,
        "EOS_LAUNCH_LOG": tmp_path / "launch.jsonl",
        "CLAUDE_CONFIG_DIR": tmp_path / "claude",
        "EOS_CODEX_WORK_HOME": tmp_path / "codex",
        "EOS_REMOTE_AGENTS_SKIP_CAPTURE": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    return tmp_path


def edit_policy(env: Path, **changes: object) -> None:
    data = json.loads(EXAMPLE.read_text()) | changes
    (env / "policy.json").write_text(json.dumps(data))


def start(**kwargs: object) -> dict:
    args = {"name": "Probe", "prompt": "secret words", "cwd": "backend", "force_new": True} | kwargs
    meta = start_remote_agent("work", **args)  # type: ignore[arg-type]
    wait(meta)
    return meta


def wait(meta: dict) -> None:
    exit_file = remote_agents._runs_root("work") / meta["run_id"] / "exit_code"
    for _ in range(100):
        if exit_file.is_file():
            return
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def records(env: Path) -> list[dict]:
    return [json.loads(line) for line in (env / "launch.jsonl").read_text().splitlines()]


def flag(meta: dict, name: str) -> str | None:
    cmd = meta["cmd"]
    return cmd[cmd.index(name) + 1] if name in cmd else None


def test_agent_start_default_effort_and_allowed_model(env: Path) -> None:
    default = start(task_type="review")
    assert (default["model"], flag(default, "--effort"), default["task_type"]) == ("opus", "high", "review")
    assert flag(start(task_type="code", model="claude-opus-5-5"), "--model") == "claude-opus-5-5"
    codex = start(task_type="second-check", agent="codex")
    assert codex["model"] == "gpt-6.1-sol" and flag(codex, "-c") == 'model_reasoning_effort="high"'
    assert start(task_type="code", agent="codex", model="sol")["model"] == "gpt-6.1-sol"
    assert "secret" not in (env / "launch.jsonl").read_text()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "set task_type to one of these. scheduled: claude haiku"),
        ({"task_type": "nope"}, "set task_type"),
        ({"task_type": "read", "model": "opus"}, "model 'opus' is not allowed for task_type 'read'. Allowed"),
        ({"task_type": "code", "model": "gpt-6-astra", "agent": "codex"}, "is not allowed"),
        ({"task_type": "second-check"}, "a claude launch without a model"),
    ],
)
def test_agent_start_refusals(kwargs: dict, message: str) -> None:
    with pytest.raises(RemoteAgentError, match=message):
        start(**kwargs)


def test_mcp_passes_task_type_and_returns_the_refusal(env: Path) -> None:
    call = {"name": "Mcp", "prompt": "hi", "cwd": "backend", "wait_seconds": 5}
    with pytest.raises(McpToolError, match="set task_type"):
        dispatch_tool(env, "work", "agent_start", call)
    assert dispatch_tool(env, "work", "agent_start", call | {"task_type": "read"})["run"]["model"] == "sonnet"


def test_follow_up_and_rollover_keep_the_type(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = start(task_type="review")
    with pytest.raises(RemoteAgentError, match="not allowed for task_type 'review'"):
        followup_remote_agent("work", run_id=first["run_id"], prompt="more", model="haiku")
    again = followup_remote_agent("work", run_id=first["run_id"], prompt="more")
    wait(again)
    assert (again["run_id"], again["task_type"], flag(again, "--effort")) == (
        first["run_id"],
        "review",
        "high",
    )
    monkeypatch.setenv("EOS_REMOTE_AGENT_MAX_TURNS", "2")
    part = followup_remote_agent("work", run_id=first["run_id"], prompt="more")
    wait(part)
    assert (part["part"], part["task_type"], part["model"]) == (2, "review", "opus")


def test_scheduled_jobs_are_typed_by_name_and_never_fail(env: Path) -> None:
    job = start(job="triage")
    assert (job["task_type"], job["model"]) == ("scheduled", "haiku")
    assert start(job="triage", model="opus")["model"] == "opus"  # the owner's job config wins, logged
    assert records(env)[-1]["decision"] == "would_refuse"
    assert start(job="triage", model="claude-astra-1")["model"] == "haiku"
    assert records(env)[-1]["decision"] == "replaced"


@pytest.mark.parametrize("content", [None, "{broken", '{"mode": "enforce"}'])
def test_broken_policy_does_not_block(env: Path, content: str | None, capsys: pytest.CaptureFixture) -> None:
    path = env / "policy.json"
    path.unlink() if content is None else path.write_text(content)
    assert start()["status"] == "running"
    start()
    assert capsys.readouterr().err.count("Launch policy is not applied") == 1
    assert records(env)[-1]["reason"].startswith("policy_fault")


@pytest.mark.parametrize("mode", ["off", "report"])
def test_off_and_report_change_nothing(env: Path, mode: str) -> None:
    edit_policy(env, mode=mode)
    assert start(model="astra")["model"] == "astra"
    assert hook("claude", "Agent", {"prompt": "x"}) == {}


def usage_line(agent: str, tokens: int) -> str:
    if agent == "codex":
        info = {"last_token_usage": {"input_tokens": tokens}}
        return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": info}})
    usage = {"input_tokens": 10, "cache_read_input_tokens": tokens - 10}
    return json.dumps({"type": "assistant", "message": {"usage": usage}})


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize(("tokens", "rolls"), [(99_999, False), (100_000, True)])
def test_rollover_on_context_tokens(env: Path, agent: str, tokens: int, rolls: bool) -> None:
    first = start(task_type="code", agent=agent)
    sid = first["session_id"]
    log = env / "claude/projects/p" / f"{sid}.jsonl"
    if agent == "codex":
        log = env / "codex/sessions/2026" / f"rollout-x-{sid}.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(usage_line(agent, tokens) + "\n")
    after = followup_remote_agent("work", run_id=first["run_id"], prompt="more")
    wait(after)
    assert (after["run_id"] != first["run_id"]) is rolls


def hook(harness: str, tool: str, tool_input: dict, **extra: object) -> dict:
    data = {"tool_name": tool, "tool_input": tool_input, "session_id": "s1"} | extra
    done = subprocess.run(
        [sys.executable, str(HOOK), harness],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout) if done.stdout else {}


def refusal(out: dict) -> str:
    return out.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")


SPAWN = "collaborationspawn_agent"


@pytest.mark.parametrize(
    ("harness", "tool", "tool_input", "extra", "message"),
    [
        ("claude", "Agent", {}, {}, "name a model for the subagent: haiku, sonnet, opus"),
        ("claude", "Agent", {"model": "fable"}, {}, "blocked for subagents"),
        ("claude", "Agent", {"model": "haiku"}, {"agent_id": "a1"}, "may not start another agent"),
        ("claude", "Agent", {"subagent_type": "fork"}, {"model": "claude-fable-5"}, "a fork runs on"),
        ("codex", SPAWN, {"message": "gAAAA"}, {}, 'fork_turns="all"'),
        ("codex", SPAWN, {"model": "gpt-6-astra"}, {}, "blocked for subagents"),
        ("codex", SPAWN, {"fork_turns": "all"}, {"model": "gpt-6-astra"}, "a fork runs on"),
        ("codex", SPAWN, {"model": "gpt-6-luna"}, {"agent_id": "a1"}, "may not start another agent"),
        ("claude", "Bash", {"command": "claude -p 'do it'"}, {}, "name a model in the command"),
        ("claude", "Bash", {"command": "cd x && A=1 timeout 60 claude-work --print hi"}, {}, "name a model"),
        ("claude", "Bash", {"command": "bash -lc 'codex exec \"fix\"'"}, {}, "name a model"),
        ("codex", "Bash", {"command": "echo hi\nnohup codex exec --json fix &"}, {}, "name a model"),
        ("codex", "Bash", {"command": "codex exec -m gpt-6-astra fix"}, {}, "is blocked"),
        ("claude", "Bash", {"command": "claude -p x --model=fable"}, {}, "is blocked"),
        (
            "claude",
            "Bash",
            {"command": "scripts/agent-run start --agent codex --brief b"},
            {},
            "name a model",
        ),
        ("claude", "Bash", {"command": "claude -p x --model haiku"}, {"agent_id": "a"}, "may not start"),
    ],
)
def test_hook_refuses(harness: str, tool: str, tool_input: dict, extra: dict, message: str) -> None:
    assert message in refusal(hook(harness, tool, tool_input, **extra))


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Agent", {"model": "haiku"}),
        ("Agent", {"subagent_type": "fork"}),
        ("Agent", {"subagent_type": "statusline-setup"}),
        (SPAWN, {"fork_context": True}),
        (SPAWN, {"model": "gpt-6-luna"}),
        ("Bash", {"command": "claude -p hi --model sonnet && codex exec -c a=1 -c model=gpt-6-luna go"}),
        ("Bash", {"command": "claude --version; codex exec --help; claude mcp list; codex login"}),
        ("Bash", {"command": "claude --resume; codex resume; git commit -m 'run claude -p now'"}),
        ("Bash", {"command": "cat > doc <<'EOF'\nclaude -p x\nEOF\n# codex exec y\nls"}),
        ("Bash", {"command": "echo 'unclosed claude"}),
        ("Read", {"file_path": "claude"}),
    ],
)
def test_hook_allows(tool: str, tool_input: dict) -> None:
    assert refusal(hook("claude", tool, tool_input, model="claude-opus-5-5")) == ""


def test_hook_with_a_broken_policy_allows_and_warns_once(env: Path) -> None:
    (env / "policy.json").write_text("{broken")
    first = hook("claude", "Agent", {})
    assert "not applied" in first["systemMessage"] and not refusal(first)
    assert hook("claude", "Agent", {}) == {}


def test_hook_log_has_no_command_text(env: Path) -> None:
    hook("claude", "Bash", {"command": "claude -p 'secret words'"})
    assert records(env)[-1]["decision"] == "refuse"
    assert "secret" not in (env / "launch.jsonl").read_text()
