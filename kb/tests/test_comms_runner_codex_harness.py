"""Codex runs: servers the job does not keep are switched off per run with `-c`, and the args reach the command."""

from __future__ import annotations

from pathlib import Path

import pytest

import eos_kb.mcp_tools  # noqa: F401 - import before fake_notify replaces the notify module
from eos_kb import remote_agents
from eos_kb.comms import harness, ledger, runner

from test_comms_runner import (NOW, Clock, FakeLauncher, assume_online, conn, db, env,  # noqa: F401
                               fake_notify, make_cfg)

CONFIG = '''
model = "x"

[mcp_servers.slack]
command = "slack-mcp"

[mcp_servers."kb-access"]
command = "kb"

[mcp_servers.mongodb]
command = "mongo"

[mcp_servers.mongodb.env]
URI = "none"

[mcp_servers.old]
command = "old"
enabled = false

[mcp_servers."odd name"]
command = "odd"
'''


@pytest.fixture()
def codex_home(tmp_path: Path) -> Path:
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text(CONFIG)
    return home


def options(keep, home, agent="codex"):
    return harness.launch_options(agent, keep, Path("/nonexistent/servers.json"), wait_seconds=60, codex_home=home)


def test_servers_the_job_does_not_keep_are_disabled(codex_home):
    args, env = options(("claude.ai Slack", "claude.ai kb-access"), codex_home)
    assert env == {}
    assert args == ["-c", "mcp_servers.mongodb.enabled=false", "-c", "mcp_servers.old.enabled=false"]


def test_every_server_is_listed_once_in_config_order_of_names(codex_home):
    assert harness.codex_servers(codex_home) == ["kb-access", "mongodb", "odd name", "old", "slack"]


def test_a_job_that_keeps_nothing_in_the_config_disables_every_nameable_server(codex_home):
    args, _ = options((), codex_home)
    assert args[1::2] == [f"mcp_servers.{n}.enabled=false" for n in ("kb-access", "mongodb", "old", "slack")]


def test_a_job_with_no_server_list_keeps_all(codex_home):
    assert options(None, codex_home) == ([], {})


def test_a_server_name_that_cannot_be_a_c_key_is_left_alone(codex_home):
    args, _ = options(("claude.ai Slack",), codex_home)
    assert not any("odd" in a for a in args)


@pytest.mark.parametrize("name,expected", [
    ("claude.ai Slack", "slack"), ("Slack", "slack"), ("kb-access", "kb_access"),
    ("claude.ai work-Kb-access", "work_kb_access"), ("  claude.ai comms ", "comms"),
])
def test_server_key_normalization(name, expected):
    assert harness.server_key(name) == expected


def test_missing_or_broken_config_gives_no_arguments(tmp_path):
    assert options(("x",), tmp_path / "nowhere") == ([], {})
    (tmp_path / "config.toml").write_text("this is [not toml")
    assert options(("x",), tmp_path) == ([], {})


def test_no_codex_home_gives_no_arguments():
    assert harness.launch_options("codex", ("x",), Path("/x"), wait_seconds=60) == ([], {})


def test_other_agents_are_unchanged(codex_home):
    assert options(("x",), codex_home, agent="gemini") == ([], {})
    args, env = options(None, codex_home, agent="claude")
    assert args == [] and env["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"] == "60000"


def test_the_arguments_reach_the_codex_command_line(codex_home):
    args, _ = options(("claude.ai Slack",), codex_home)
    command, _, _ = remote_agents._build_agent_command(profile="work", agent="codex", name="comms-x",
                                                       session_id="s", prompt="p", model=None,
                                                       skip_git_repo_check=True, extra_args=args)
    assert command[command.index("exec"):].count("-c") == len(args) // 2
    assert command[-1] == "p" and "--json" in command
    assert command.index("-c") < command.index("--json")
    assert "mcp_servers.mongodb.enabled=false" in command


def test_a_codex_run_carries_the_disable_arguments(conn, env, tmp_path, codex_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote_agents, "_codex_home", lambda profile: codex_home)
    ledger.start_run(conn, "sync", "claude", None, now=NOW)
    fake = FakeLauncher(tmp_path)
    runner.run_job("work", "sync", cfg=make_cfg(claude=1, codex=20), conn=conn, now=NOW, launcher=fake,
                   clock=Clock(), environ=env)
    request = fake.requests[0]
    assert request.agent == "codex"
    assert "-c" in request.extra_args and "mcp_servers.mongodb.enabled=false" in request.extra_args


def test_unsettable_servers_are_listed(codex_home):
    assert harness.codex_unsettable(("claude.ai Slack",), codex_home) == ["odd name"]
    assert harness.codex_unsettable(("odd name",), codex_home) == []


def test_a_run_notes_a_codex_server_left_enabled(conn, env, tmp_path, codex_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote_agents, "_codex_home", lambda profile: codex_home)
    ledger.start_run(conn, "sync", "claude", None, now=NOW)
    fake = FakeLauncher(tmp_path)
    runner.run_job("work", "sync", cfg=make_cfg(claude=1, codex=20), conn=conn, now=NOW, launcher=fake,
                   clock=Clock(), environ=env)
    note = conn.execute("SELECT note FROM runs ORDER BY id DESC LIMIT 1").fetchone()["note"]
    assert "codex server left enabled (name not settable): odd name" in note
