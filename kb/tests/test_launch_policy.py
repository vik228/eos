from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from eos_kb import remote_agents, run_limits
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
    monkeypatch.delenv("EOS_AGENT_RUN_DIR", raising=False)  # the tests may run inside an agent run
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


TOOLS = "--tools=Read,Edit,Write,Grep,Glob,Bash"


def lean_flags(meta: dict) -> list[str]:
    names = ("--tools=", "--disallowedTools=", "--strict-mcp-config", "--settings", "mcp_servers.")
    return [a for a in meta["cmd"] if a.startswith(names)]


def test_lean_start_flags(env: Path) -> None:
    read = start(task_type="read")
    assert lean_flags(read) == [TOOLS, "--strict-mcp-config"]
    assert "starts with fewer tools" in read["cmd"][read["cmd"].index("-p") + 1]
    assert lean_flags(start(task_type="review")) == ["--disallowedTools=Edit,Write,NotebookEdit"]
    assert lean_flags(start(task_type="code")) == []
    again = followup_remote_agent("work", run_id=read["run_id"], prompt="more")
    wait(again)
    assert lean_flags(again) == [TOOLS, "--strict-mcp-config"]


def test_lean_start_keeps_named_mcp_servers(env: Path) -> None:
    (env / "codex").mkdir()
    (env / "codex/config.toml").write_text(
        '[mcp_servers.alpha]\ncommand = "a"\n[mcp_servers.beta]\ncommand = "b"\n'
    )
    types = json.loads(EXAMPLE.read_text())["types"]
    types["code"]["setup"] = {"mcp": ["alpha"]}
    edit_policy(env, types=types)
    cache = remote_agents._runs_root("work") / "launch-mcp-servers.json"
    cache.write_text(json.dumps(["alpha", "claude.ai Slack", "beta"]))
    claude = start(task_type="code")
    settings = json.loads(flag(claude, "--settings") or "")
    assert {entry["serverName"] for entry in settings["deniedMcpServers"]} == {"beta", "claude.ai Slack"}
    assert lean_flags(start(task_type="code", agent="codex")) == ["mcp_servers.beta.enabled=false"]


@pytest.mark.parametrize("change", [{"mode": "report"}, {}])
def test_no_lean_start_in_report_mode_or_for_jobs(env: Path, change: dict) -> None:
    types = json.loads(EXAMPLE.read_text())["types"]
    types["scheduled"]["setup"] = {"no_mcp": True}
    edit_policy(env, types=types, **change)
    meta = start(task_type="read") if change else start(job="triage")
    assert lean_flags(meta) == []


def test_a_wrong_setup_is_a_policy_fault(env: Path) -> None:
    types = json.loads(EXAMPLE.read_text())["types"]
    types["read"]["setup"] = {"no_hooks": True}
    edit_policy(env, types=types)
    assert start(task_type="read", model="astra")["model"] == "astra"
    assert records(env)[-1]["reason"].startswith("policy_fault")


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_context_is_read_from_the_end_of_the_log(tmp_path: Path, agent: str) -> None:
    log = tmp_path / "s.jsonl"
    filler = json.dumps({"type": "user", "text": "x" * 1000}) + "\n"
    log.write_text(usage_line(agent, 7) + "\n" + filler * 2000 + usage_line(agent, 123) + "\n")
    assert run_limits.context_tokens(log, agent) == 123
    log.write_text(usage_line(agent, 7) + "\n" + filler * 2000)
    assert run_limits.context_tokens(log, agent) == 0
    assert run_limits.context_tokens(tmp_path / "none", agent) == 0


def make_run(env: Path, name: str = "r1", **meta: object) -> Path:
    run = env / "runs/work" / name
    run.mkdir(parents=True)
    (run / "meta.json").write_text(json.dumps({"task_type": "code"} | meta))
    return run


def in_run(env: Path, run: Path, harness: str, tokens: int, tool: str, tool_input: dict, **extra: object):
    log = env / "session.jsonl"
    log.write_text(usage_line(harness, tokens) + "\n")
    return hook(harness, tool, tool_input, transcript_path=str(log), **extra)


def heredoc(path: Path, after: str = "") -> dict:
    return {"command": f'cat > {path} <<\'EOF\'\n{{"state": "continue"}}\nEOF{after}'}


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_notice_once_then_stop_with_the_handoff_exception(
    env: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    run = make_run(env)
    monkeypatch.setenv("EOS_AGENT_RUN_DIR", str(run))
    ls = {"command": "ls"}
    assert in_run(env, run, harness, 99_999, "Bash", ls) == {}
    note = in_run(env, run, harness, 100_000, "Bash", ls)["hookSpecificOutput"]
    assert "context is 100000 tokens" in note["additionalContext"] and "continue" in note["additionalContext"]
    assert in_run(env, run, harness, 120_000, "Bash", ls) == {}
    assert not (run / "limit-stop").exists()
    handoff = run / "handoff.json"
    assert "No more tool calls" in refusal(in_run(env, run, harness, 150_000, "Bash", ls))
    assert (run / "limit-stop").is_file()
    assert in_run(env, run, harness, 151_000, "Bash", heredoc(handoff)) == {}
    assert in_run(env, run, harness, 151_000, "Write", {"file_path": str(handoff)}) == {}
    for tool, tool_input in [
        ("Bash", heredoc(handoff, "\nrm -r x")),
        ("Bash", heredoc(run / "other.json")),
        ("Bash", {"command": f"cat > {handoff} <<EOF\n$(ls)\nEOF"}),
        ("Write", {"file_path": str(run / "meta.json")}),
    ]:
        assert refusal(in_run(env, run, harness, 151_000, tool, tool_input))
    assert [r["decision"] for r in records(env) if r["check"] != "calls"] == ["notice", "refuse"]


def test_a_handoff_as_first_call_over_the_limit_still_marks_the_stop(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(env)
    monkeypatch.setenv("EOS_AGENT_RUN_DIR", str(run))
    assert in_run(env, run, "claude", 160_000, "Bash", heredoc(run / "handoff.json")) == {}
    assert (run / "limit-stop").is_file()


@pytest.mark.parametrize("case", ["terminal", "report", "job", "subagent"])
def test_no_limit_outside_an_enforced_run(env: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    run = make_run(env, job="triage" if case == "job" else None)
    if case != "terminal":
        monkeypatch.setenv("EOS_AGENT_RUN_DIR", str(run))
    if case == "report":
        edit_policy(env, mode="report")
    extra = {"agent_id": "a1"} if case == "subagent" else {}
    assert in_run(env, run, "claude", 200_000, "Bash", {"command": "ls"}, **extra) == {}
    assert not (run / "limit-stop").exists()


def test_calls_are_counted_over_all_parts_and_only_logged(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = make_run(env, "r1")
    (first / "calls").write_text("." * 200)  # the limit of "code"
    second = make_run(env, "r2", parent_run_id="r1")
    monkeypatch.setenv("EOS_AGENT_RUN_DIR", str(second))
    for _ in range(2):
        assert in_run(env, second, "claude", 10, "Bash", {"command": "ls"}) == {}
    over = [r for r in records(env) if r["check"] == "calls"]
    assert [(r["decision"], r["reason"]) for r in over] == [("over_limit", "201 calls (limit 200)")]


def limited_stub(env: Path, monkeypatch: pytest.MonkeyPatch, marker: str, state: str) -> None:
    """A harness whose every run ends at a context limit with this handoff state."""
    script = env / "eos/scripts/claude-work"
    handoff = json.dumps({"state": state, "goal": "g", "decisions": "d", "files": ["f.py"]})
    script.write_text(
        f'#!/bin/sh\ntouch "$EOS_AGENT_RUN_DIR/{marker}"\n'
        f"printf '%s' '{handoff}' > \"$EOS_AGENT_RUN_DIR/handoff.json\"\n"
    )
    monkeypatch.setenv("EOS_REMOTE_AGENTS_NO_TMUX", "1")


def chain(meta: dict) -> list[dict]:
    parts = []
    while True:
        wait(meta)
        meta = remote_agents._read_meta(remote_agents._runs_root("work") / meta["run_id"])
        parts.append(meta)
        if not meta.get("next_run_id"):
            return parts
        meta = {"run_id": meta["next_run_id"]}


@pytest.mark.parametrize(("marker", "state"), [("limit-stop", "continue"), ("limit-notice", "continue")])
def test_next_part_starts_by_itself_up_to_the_cap(
    env: Path, monkeypatch: pytest.MonkeyPatch, marker: str, state: str
) -> None:
    edit_policy(env, max_parts=3)
    limited_stub(env, monkeypatch, marker, state)
    parts = chain(start(task_type="read", prompt="the goal"))
    assert [(p["part"], p["status"]) for p in parts] == [
        (1, "continued"),
        (2, "continued"),
        (3, "needs_input"),
    ]
    assert "after 3 parts" in parts[-1]["note"]
    last = parts[-1]
    assert (last["task_type"], last["model"], last["goal"]) == ("read", "sonnet", "the goal")
    assert lean_flags(last) == [TOOLS, "--strict-mcp-config"]
    assert "the goal" in last["prompt"] and '- Handoff files: ["f.py"]' in last["prompt"]


@pytest.mark.parametrize(
    ("marker", "state", "kwargs"),
    [
        ("limit-stop", "completed", {"task_type": "read"}),
        ("limit-stop", "needs_input", {"task_type": "read"}),
        ("limit-notice", "", {"task_type": "read"}),
        ("limit-stop", "continue", {"job": "triage"}),
        ("other", "continue", {"task_type": "read"}),
    ],
)
def test_no_next_part(
    env: Path, monkeypatch: pytest.MonkeyPatch, marker: str, state: str, kwargs: dict
) -> None:
    limited_stub(env, monkeypatch, marker, state)
    assert len(chain(start(**kwargs))) == 1


def test_follow_up_of_a_continued_run_goes_to_its_last_part(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edit_policy(env, max_parts=2)
    limited_stub(env, monkeypatch, "limit-stop", "continue")
    first, last = chain(start(task_type="read"))
    again = followup_remote_agent("work", run_id=first["run_id"], prompt="more")
    wait(again)
    assert again["run_id"] == last["run_id"]


@pytest.mark.parametrize("rollover", [False, True])
def test_owner_followup_resets_the_automatic_chain(env, monkeypatch, rollover):
    edit_policy(env, max_parts=2)
    limited_stub(env, monkeypatch, "limit-stop", "continue")
    first, last = chain(start(task_type="read"))
    if rollover:
        monkeypatch.setenv("EOS_REMOTE_AGENT_MAX_TURNS", "1")
    again = followup_remote_agent("work", run_id=first["run_id"], prompt="more")
    parts = chain(again)
    assert [p["auto_parts"] for p in parts] == [1, 2]
    assert parts[0]["part"] == last["part"] + int(rollover)
    assert parts[-1]["status"] == "needs_input"


def test_legacy_meta_does_not_use_the_lifetime_part(env, monkeypatch):
    run = make_run(env, profile="work", part=21, status="completed")
    (run / "limit-stop").touch()
    meta = remote_agents._read_meta(run)
    started = []
    monkeypatch.setattr(remote_agents, "_start_next_part",
                        lambda *a, **kw: started.append(kw) or {"run_id": "next"})
    remote_agents._continue_after_stop(run, meta)
    assert meta["status"] == "continued"
    assert started[0]["auto_parts"] == 2


@pytest.mark.parametrize("content", [None, "broken", "{}", "[]"])
def test_named_mcp_with_an_empty_or_bad_cache_passes_no_server_flag(env, content):
    cache = remote_agents._runs_root("work") / "launch-mcp-servers.json"
    if content is not None:
        cache.write_text(content)
    assert remote_agents._setup_args("work", "claude", {"mcp": ["claude.ai Slack"]}) == []


def test_launch_remembers_the_init_server_names(env):
    script = env / "eos/scripts/claude-work"
    event = {"type": "system", "subtype": "init", "mcp_servers": [
        {"name": "claude.ai Slack"}, {"name": "other"}]}
    script.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps(event) + "'\n")
    start(task_type="code")
    cache = remote_agents._runs_root("work") / "launch-mcp-servers.json"
    assert json.loads(cache.read_text()) == ["claude.ai Slack", "other"]
    args = remote_agents._setup_args("work", "claude", {"mcp": ["claude.ai Slack"]})
    assert json.loads(args[1]) == {"deniedMcpServers": [{"serverName": "other"}]}
