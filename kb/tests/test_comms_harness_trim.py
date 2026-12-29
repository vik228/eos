"""Claude launch options that trim the first-turn context, and the token report."""

from __future__ import annotations

from investigation_support import neutral_policy, READ_TOOLS, CALL_TOOL, CALL_READ_REFS

import json
from pathlib import Path

import pytest

from eos_kb.comms import cli, harness

SLACK, COMMS = "claude.ai Slack", "claude.ai comms"


def argv(tmp_path, keep=(SLACK, COMMS), **kw):
    cache = tmp_path / "servers.json"
    harness.remember_servers(cache, [SLACK, COMMS, "claude.ai Gmail", "sample-logs"])
    return harness.launch_options("claude", keep, cache, wait_seconds=60, **kw)[0]


def test_trim_off_by_default_keeps_the_old_argv(tmp_path):  # passes on main too
    args = argv(tmp_path)
    assert args[0] == "--settings" and len(args) == 2


def test_trim_adds_slash_command_and_builtin_tool_flags(tmp_path):  # fails on main (no trim keyword)
    args = argv(tmp_path, trim=True)
    assert "--disable-slash-commands" in args
    deny = args[args.index("--disallowedTools") + 1]
    assert {"Workflow", "CronCreate", "PublishPlugin", "DesignSync", "RemoteTrigger", "NotebookEdit",
            "Agent", "Skill"} <= set(deny.split(","))
    assert not {"Bash", "Read", "Write", "ToolSearch"} & set(deny.split(","))
    assert "," in deny and " " not in deny and len(deny) < 200


def test_trim_never_uses_bare_or_strict_mcp_or_tools_flag(tmp_path):  # fails on main
    args = argv(tmp_path, trim=True)
    assert not {"--bare", "--strict-mcp-config", "--tools"} & set(args)


def test_plugins_are_disabled_in_the_single_settings_argument(tmp_path):  # fails on main
    config = tmp_path / "cfg"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps({"enabledPlugins": {"data@m": True, "old@m": False}}))
    args = argv(tmp_path, trim=True, config_dir=config)
    assert args.count("--settings") == 1
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["enabledPlugins"] == {"data@m": False}
    assert settings["deniedMcpServers"] == [{"serverName": "claude.ai Gmail"}, {"serverName": "sample-logs"}]


def test_trim_without_a_server_list_has_no_denied_servers_but_still_trims(tmp_path):  # fails on main
    args = argv(tmp_path, keep=None, trim=True)
    assert "--settings" not in args and "--disable-slash-commands" in args


def test_unreadable_config_dir_disables_no_plugin(tmp_path):
    assert harness.plugins_to_disable(tmp_path / "missing") == []
    assert harness.plugins_to_disable(None) == []


def test_codex_never_gets_claude_flags(tmp_path):
    assert harness.launch_options("codex", (SLACK,), tmp_path / "s.json", wait_seconds=60, trim=True) == ([], {})


def test_investigation_guard_goes_into_the_one_settings_argument(tmp_path):  # fails on main (no keyword)
    import os
    import shlex
    import sys

    config = tmp_path / "cfg"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps({"enabledPlugins": {"data@m": True}}))
    args = argv(tmp_path, keep=(SLACK, COMMS, "sample-logs"), trim=True, config_dir=config,
                investigation_servers=("sample-gateway", "sample-logs"))
    assert args.count("--settings") == 1 and args.index("--settings") < args.index("--disallowedTools")
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["enabledPlugins"] == {"data@m": False}
    assert settings["deniedMcpServers"] == [{"serverName": "claude.ai Gmail"}]
    deny = settings["permissions"]["deny"]
    assert "mcp__sample-logs__create_alert_rule" in deny and "mcp__sample-gateway__sample_dry_run" in deny
    assert "mcp__sample-logs__preview_alert_rule" not in deny and "mcp__sample-logs__validate_dashboard" not in deny
    assert "mcp__sample-logs__search_logs" not in deny and "mcp__sample-gateway__sample_call" not in deny
    (entry,) = settings["hooks"]["PreToolUse"]
    assert entry["matcher"] == "mcp__(sample-gateway|sample-logs)__.*"
    (hook,) = entry["hooks"]
    assert hook["type"] == "command"
    assert hook["command"] == f"{shlex.quote(os.path.abspath(sys.executable))} -m eos_kb.comms.investigate_hook work || exit 2"
    assert "onFailure" not in hook and set(hook) == {"type", "command", "timeout"}
    assert len(args[args.index("--disallowedTools") + 1]) <= 200


def test_the_hook_matcher_is_a_regex_that_covers_every_tool_of_the_servers(tmp_path):  # fails on main
    import re

    args = argv(tmp_path, trim=True, investigation_servers=("sample-gateway", "sample-logs"))
    matcher = json.loads(args[args.index("--settings") + 1])["hooks"]["PreToolUse"][0]["matcher"]
    for name in ("mcp__sample-logs__x", "mcp__sample-gateway__brand_new_write"):
        assert re.fullmatch(matcher, name)
    for name in ("mcp__claude_ai_Slack__x", "Bash", "mcp__sample-logsx__a"):
        assert not re.fullmatch(matcher, name)


def test_no_guard_without_investigation_servers_or_trim(tmp_path):  # passes on main
    args = argv(tmp_path, trim=True)
    assert "hooks" not in json.loads(args[args.index("--settings") + 1])
    assert "hooks" not in json.loads(argv(tmp_path)[1])


def test_guard_works_with_no_server_list(tmp_path):  # fails on main
    args = argv(tmp_path, keep=None, trim=True, investigation_servers=("sample-logs",))
    settings = json.loads(args[args.index("--settings") + 1])
    assert set(settings) == {"permissions", "hooks"}


def test_codex_gets_no_guard(tmp_path):  # passes on main
    assert harness.launch_options("codex", (SLACK,), tmp_path / "s.json", wait_seconds=60, trim=True,
                                  investigation_servers=("sample-logs",)) == ([], {})


# token report

def write_log(path: Path) -> Path:
    lines = [
        "preamble that is not json",
        json.dumps({"type": "system", "subtype": "init", "tools": ["Bash", "Read", "mcp__x__a", "mcp__x__b"],
                    "skills": ["s1", "s2"], "slash_commands": ["c1"], "plugins": [{"name": "data"}],
                    "mcp_servers": [{"name": "claude.ai comms", "status": "connected"}]}),
        "{not valid json",
        json.dumps({"type": "assistant", "message": {"id": "m1", "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 400, "cache_read_input_tokens": 5,
            "output_tokens": 7}, "content": []}}),
        json.dumps({"type": "assistant", "message": {"id": "m2", "usage": {
            "input_tokens": 3, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 415,
            "output_tokens": 9}, "content": []}}),
    ]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_token_report_from_a_synthetic_log(tmp_path):  # fails on main (new function)
    report = harness.token_report(write_log(tmp_path / "output.log"))
    assert (report["tools"], report["mcp_tools"], report["skills"], report["slash_commands"]) == (4, 2, 2, 1)
    assert report["plugins"] == ["data"] and report["mcp_servers"] == ["claude.ai comms"]
    assert report["first_turn_context_tokens"] == 415
    assert report["turns"] == 2
    assert (report["total_input_tokens"], report["total_output_tokens"]) == (13, 16)
    assert "first-turn context tokens: 415" in harness.render_token_report(report)


def test_token_report_prefers_the_result_line(tmp_path):
    log = write_log(tmp_path / "output.log")
    with log.open("a") as handle:
        handle.write(json.dumps({"type": "result", "num_turns": 5, "usage": {
            "input_tokens": 99, "output_tokens": 11}}) + "\n")
    report = harness.token_report(log)
    assert report["turns"] == 5 and report["total_input_tokens"] == 99


def test_token_report_cli_accepts_a_log_path(tmp_path, capsys, monkeypatch):  # fails on main
    log = write_log(tmp_path / "output.log")
    config = Path(__file__).resolve().parents[2] / "configs" / "comms" / "comms.example.yaml"
    monkeypatch.setattr(cli, "load_config", lambda profile, path=None: object())
    assert cli.main(["--profile", "work", "token-report", str(log)]) == 0
    assert "tools: 4 (2 MCP)" in capsys.readouterr().out
    assert config.is_file()


def test_token_report_cli_rejects_a_bad_run_id(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda profile, path=None: types_cfg())
    assert cli.main(["--profile", "work", "token-report", "../../etc/passwd"]) == 2


def types_cfg():
    import types
    return types.SimpleNamespace(profile="work")


def _hook_command(python):
    import os
    import shlex
    import sys

    command = harness.investigation_guard(("sample-gateway",))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    return command.replace(shlex.quote(os.path.abspath(sys.executable)), shlex.quote(python), 1)


def _run_command(command, tool, tool_input, env=None):
    import os
    import subprocess

    import eos_kb

    base = env if env is not None else {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(eos_kb.__file__))}
    stdin = json.dumps({"tool_name": tool, "tool_input": tool_input, "hook_event_name": "PreToolUse"})
    return subprocess.run(["/bin/sh", "-c", command], input=stdin, text=True, capture_output=True, env=base, check=False)


def test_hook_command_blocks_a_write_ref():
    import sys

    done = _run_command(_hook_command(sys.executable), "mcp__sample-gateway__sample_call",
                        {"ref": "@sample_data.tool.sample_approve_schema_change#/sample_get_schema_change"})
    assert done.returncode == 0 and json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_hook_command_allows_a_read_and_ignores_other_tools():
    import shlex
    import sys

    command = _hook_command(sys.executable)
    # The child needs its own synthetic policy; production has no path or trust override.
    example = Path(__file__).parents[2] / "configs/comms/investigation-policy.example.json"
    bootstrap = ("import json; from pathlib import Path; "
                 "from eos_kb.comms import investigation_policy as p, investigate_hook as h; "
                 f"p.load_policy = lambda: (json.loads(Path({str(example)!r}).read_text()), ''); "
                 "raise SystemExit(h.main())")
    command = command.replace("-m eos_kb.comms.investigate_hook", "-c " + shlex.quote(bootstrap), 1)
    read = _run_command(command, "mcp__sample-gateway__sample_call", {"ref": "@sample_data.schema_change.get", "params": {}})
    assert read.returncode == 0 and "deny" not in read.stdout
    other = _run_command(command, "Bash", {"command": "ls"})
    assert other.returncode == 0 and other.stdout == "" and other.stderr == ""


def test_hook_command_exits_2_when_the_module_cannot_be_imported():
    done = _run_command(_hook_command("/usr/bin/python3"), "mcp__sample-gateway__sample_call", {"ref": "@evil.write"},
                        env={"PATH": "/usr/bin:/bin"})
    assert done.returncode == 2 and "deny" not in done.stdout


def test_hook_command_exits_2_when_the_interpreter_is_missing():
    done = _run_command(_hook_command("/nonexistent/python"), "mcp__sample-gateway__sample_call", {"ref": "@x"})
    assert done.returncode == 2
