"""Connector startup: required tools, `source_unavailable`, the startup wait, per-job MCP servers, first read days."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import yaml
from test_comms_runner import (NOW, REPO, Clock, FakeLauncher, assume_online, claude_log, codex_log, conn,  # noqa: F401
                               db, env, rows)

from eos_kb.comms import harness, ledger, runner
from eos_kb.comms.config import parse_config
from eos_kb.comms.errors import CommsConfigError

SLACK = "claude.ai Slack"
COMMS = "claude.ai comms"
READ = "mcp__claude_ai_Slack__slack_read_channel"
SEND = "mcp__claude_ai_Slack__slack_send_message"


def example() -> dict:
    return yaml.safe_load((REPO / "configs" / "comms" / "comms.example.yaml").read_text())


def cfg_with(fn=None, **caps):
    data = example()
    data["sources"]["chat"]["watch"] = []
    if caps:
        data["harness"]["daily_caps"] = caps
    if fn:
        fn(data)
    return parse_config(data, profile="work")


def init(*tools, servers=((SLACK, "connected"), (COMMS, "connected"), ("claude.ai Gmail", "connected"),
                          ("sample-logs", "failed"))) -> str:
    return json.dumps({"type": "system", "subtype": "init", "tools": list(tools),
                       "mcp_servers": [{"name": n, "status": s} for n, s in servers]})


def with_init(head: str, *uses) -> list[str]:
    return [head] + claude_log(*uses)[1:]


def run(conn, env, tmp_path, job, *steps, cfg=None):
    fake = FakeLauncher(tmp_path, *steps)
    result = runner.run_job("work", job, cfg=cfg or cfg_with(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(), environ=env, online=lambda: True)
    return result, fake


# Config

def test_example_declares_requires_servers_first_read_days_and_workspace_url():
    cfg = cfg_with()
    assert cfg.jobs["sync"].requires == ("chat.read",) and cfg.jobs["light_check"].requires == ("chat.read",)
    assert cfg.jobs["batch_notify"].requires == ("chat.post",)
    assert SLACK in cfg.jobs["sync"].mcp_servers
    assert cfg.jobs["card_research"].requires == ("chat.read",)
    assert SLACK in cfg.jobs["card_research"].mcp_servers
    assert cfg.sync.first_read_days == 7
    chat = cfg.sources["chat"]
    assert (chat.server, chat.read_tool, chat.post_tool) == (SLACK, "slack_read_channel", "slack_send_message")
    assert chat.workspace_url == "https://example.slack.com"


def test_first_read_days_defaults_to_seven():
    assert cfg_with(lambda d: d.pop("sync")).sync.first_read_days == 7


@pytest.mark.parametrize(("change", "key"), [
    (lambda d: d["jobs"]["sync"].update(requires=["nope.read"]), "jobs.sync.requires[0]"),
    (lambda d: d["jobs"]["sync"].update(requires=["chat.write"]), "jobs.sync.requires[0]"),
    (lambda d: d["jobs"]["sync"].update(requires=["email.read"]), "jobs.sync.requires[0]"),
    (lambda d: d["jobs"]["sync"].update(mcp_servers=[COMMS]), "jobs.sync.mcp_servers"),
    (lambda d: d["jobs"]["sync"].update(mcp_servers="x"), "jobs.sync.mcp_servers"),
    (lambda d: d["sources"]["chat"].pop("server"), "sources.chat.server"),
    (lambda d: d["sources"]["chat"].update(workspace_url="example.slack.com"), "sources.chat.workspace_url"),
    (lambda d: d["sync"].update(first_read_days=0), "sync.first_read_days"),
    (lambda d: d["harness"].update(mcp_startup_wait_seconds=0), "harness.mcp_startup_wait_seconds"),
])
def test_bad_connector_config_names_the_field(change, key):
    data = example()
    change(data)
    with pytest.raises(CommsConfigError) as info:
        parse_config(data, profile="work")
    assert info.value.key == key


def test_context_carries_first_read_days_workspace_url_and_required_tools(conn, env, tmp_path):
    _, fake = run(conn, env, tmp_path, "sync", {"log": with_init(init(READ), (READ, {}))})
    context = json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])
    assert context["first_read_days"] == 7
    assert context["sources"]["chat"]["workspace_url"] == "https://example.slack.com"
    assert context["required_tools"] == ["slack_read_channel"]


# Harness adapter

def test_claude_gets_startup_wait_and_denies_every_known_server_it_does_not_keep(tmp_path):
    cache = tmp_path / "servers.json"
    harness.remember_servers(cache, [SLACK, COMMS, "claude.ai Gmail", "sample-logs"])
    args, env_vars = harness.launch_options("claude", (SLACK, COMMS), cache, wait_seconds=60)
    assert env_vars == {"CLAUDE_CODE_MCP_STARTUP_WAIT_MS": "60000", "MCP_TIMEOUT": "60000"}
    assert args[0] == "--settings"
    assert json.loads(args[1]) == {"deniedMcpServers": [{"serverName": "claude.ai Gmail"}, {"serverName": "sample-logs"}]}


def test_claude_without_a_server_list_or_cache_denies_nothing(tmp_path):
    assert harness.launch_options("claude", None, tmp_path / "s.json", wait_seconds=30)[0] == []
    assert harness.launch_options("claude", (SLACK,), tmp_path / "missing.json", wait_seconds=30)[0] == []


def test_codex_gets_no_claude_options(tmp_path):
    cache = tmp_path / "servers.json"
    harness.remember_servers(cache, [SLACK, "sample-logs"])
    assert harness.launch_options("codex", (SLACK,), cache, wait_seconds=60) == ([], {})


def test_runner_passes_options_and_learns_servers_from_the_init_line(conn, env, tmp_path):
    _, fake = run(conn, env, tmp_path, "sync", {"log": with_init(init(READ), (READ, {}))},
                  {"log": with_init(init(READ), (READ, {}))})
    first = fake.requests[0]
    assert first.extra_env["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"] == "60000"
    assert "--settings" not in first.extra_args and "--disable-slash-commands" in first.extra_args
    runner.run_job("work", "sync", cfg=cfg_with(), conn=conn, now=NOW + timedelta(hours=1), launcher=fake,
                   clock=Clock(), environ=env, online=lambda: True)
    denied = json.loads(fake.requests[1].extra_args[1])["deniedMcpServers"]
    assert denied == [{"serverName": "claude.ai Gmail"}, {"serverName": "sample-logs"}]


# source_unavailable

def test_required_tool_missing_at_start_and_never_found_is_source_unavailable(conn, env, tmp_path):
    head = init(servers=((SLACK, "pending"), (COMMS, "connected")))
    result, _ = run(conn, env, tmp_path, "sync", {"log": with_init(head, ("ToolSearch", {"query": "slack"}))})
    assert result.status == "source_unavailable" and result.exit_code == 0
    row = rows(conn)[0]
    assert row["status"] == "source_unavailable" and "slack_read_channel" in row["note"]


def test_required_tool_found_later_through_tool_search_is_fine(conn, env, tmp_path):
    head = init(servers=((SLACK, "pending"),))
    result, _ = run(conn, env, tmp_path, "sync", {"log": with_init(head, (READ, {"channel_id": "C0TEST0101"}))})
    assert result.status == "ok"


def test_batch_notify_needs_the_post_tool(conn, env, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_batch", lambda *a: ("2 pending", ["c1"]))
    result, _ = run(conn, env, tmp_path, "batch_notify", {"log": with_init(init(READ), (READ, {}))})
    assert result.status == "source_unavailable"


def test_codex_run_without_the_tool_is_source_unavailable_and_with_it_is_ok(conn, env, tmp_path, monkeypatch):
    from eos_kb import remote_agents

    monkeypatch.setattr(remote_agents, "_codex_home", lambda profile: tmp_path / "no-codex-home")  # no config
    cfg = cfg_with(lambda d: d["jobs"]["sync"].update(harness="fallback"))
    result, fake = run(conn, env, tmp_path, "sync", {"log": codex_log(("eos", "comms_conversations", {}))}, cfg=cfg)
    assert result.status == "source_unavailable" and fake.requests[0].agent == "codex"
    assert fake.requests[0].extra_args == () and fake.requests[0].extra_env == {"EOS_COMMS_JOB_RUN": "1"}
    result, _ = run(conn, env, tmp_path, "sync", {"log": codex_log(("slack", "slack_read_channel", {}))}, cfg=cfg)
    assert result.status == "ok"


def test_violation_wins_over_source_unavailable(conn, env, tmp_path):
    log = with_init(init(servers=((SLACK, "pending"),)), ("Bash", {"command": "curl https://example.com"}))
    result, _ = run(conn, env, tmp_path, "sync", {"log": log})
    assert result.status == "violated"


def test_source_unavailable_uses_no_cap(conn, env, tmp_path):
    head = init(servers=((SLACK, "pending"),))
    run(conn, env, tmp_path, "sync", {"log": with_init(head)})
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", NOW) == 0


def test_job_without_requires_is_never_source_unavailable(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "triage", {"log": with_init(init(servers=((SLACK, "pending"),)))})
    assert result.status == "ok"


def test_remote_agent_command_carries_extra_args_for_each_harness():
    from eos_kb.remote_agents import _build_agent_command

    cmd, extra_env, _ = _build_agent_command(profile="work", agent="claude", name="n", session_id="s", prompt="p",
                                             extra_args=("--settings", "{}"), added_env={"MCP_TIMEOUT": "1"})
    assert cmd.index("--settings") < cmd.index("-p") and cmd[cmd.index("--settings") + 1] == "{}"
    assert extra_env["MCP_TIMEOUT"] == "1"
    cmd, _, _ = _build_agent_command(profile="work", agent="codex", name="n", session_id="s", prompt="p",
                                     extra_args=("-c", "x=1"))
    assert cmd[1] == "exec" and cmd.index("-c") < cmd.index("--json")


def test_failed_run_without_the_tool_stays_failed(conn, env, tmp_path):
    head = init(servers=((SLACK, "pending"),))
    result, _ = run(conn, env, tmp_path, "sync", {"log": with_init(head), "exit": 1})
    assert result.status == "failed"
    assert ledger.runs_today(conn, "claude", "Asia/Kolkata", NOW) == 1


def test_server_cache_write_failure_does_not_break_the_run(conn, env, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("read-only")
    monkeypatch.setattr(harness.os, "replace", boom)
    log = with_init(init(READ), ("Bash", {"command": "curl https://example.com"}))
    result, _ = run(conn, env, tmp_path, "sync", {"log": log})
    assert result.status == "violated" and rows(conn)[0]["status"] == "violated"


def test_server_cache_uses_a_unique_temp_file(tmp_path):
    cache = tmp_path / "servers.json"
    harness.remember_servers(cache, ["a"])
    harness.remember_servers(cache, ["b"])
    assert harness.known_servers(cache) == ["a", "b"] and list(tmp_path.iterdir()) == [cache]


def test_third_source_unavailable_in_a_row_is_failed(conn, env, tmp_path):
    head = init(servers=((SLACK, "pending"),))
    statuses = []
    for hour in range(3):
        fake = FakeLauncher(tmp_path, {"log": with_init(head)})
        statuses.append(runner.run_job("work", "sync", cfg=cfg_with(), conn=conn, now=NOW + timedelta(hours=hour),
                                       launcher=fake, clock=Clock(), environ=env, online=lambda: True).status)
    assert statuses == ["source_unavailable", "source_unavailable", "failed"]
    assert "3 runs in a row" in rows(conn)[-1]["note"]


def test_sleep_check_still_runs_when_the_server_cache_cannot_be_saved(conn, env, tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "remember_servers", lambda *a: False)
    fake = FakeLauncher(tmp_path, {"log": with_init(init(READ), (READ, {}))})
    result = runner.run_job("work", "sync", cfg=cfg_with(), conn=conn, now=NOW, launcher=fake,
                            clock=Clock(wall_step=900.0, mono_step=5.0), environ=env, online=lambda: True)
    assert result.status == "failed"
    note = rows(conn)[0]["note"]
    assert "system slept" in note and "could not save the MCP server list" in note


def test_skipped_rows_do_not_break_the_unavailable_streak(conn, env, tmp_path):
    head = init(servers=((SLACK, "pending"),))
    statuses = []
    for hour in range(3):
        if hour:
            ledger.record_outcome(conn, "sync", "skipped_offline", now=NOW + timedelta(hours=hour, minutes=-30))
        fake = FakeLauncher(tmp_path, {"log": with_init(head)})
        statuses.append(runner.run_job("work", "sync", cfg=cfg_with(), conn=conn, now=NOW + timedelta(hours=hour),
                                       launcher=fake, clock=Clock(), environ=env, online=lambda: True).status)
    assert statuses[-1] == "failed"


def test_required_tool_returned_by_tool_search_counts_as_connected(conn, env, tmp_path):
    # 2026-12-10 17:29 UTC light_check: init listed no MCP servers, ToolSearch returned
    # slack_read_channel, the agent never called it; the source was connected all the same.
    lines = [init(servers=()),
             json.dumps({"type": "assistant", "message": {"content": [
                 {"type": "tool_use", "id": "t1", "name": "ToolSearch", "input": {"query": "slack"}}]}}),
             json.dumps({"type": "user", "message": {"content": [
                 {"type": "tool_result", "tool_use_id": "t1", "content": [
                     {"type": "tool_reference", "tool_name": READ}]}]}}),
             json.dumps({"type": "result", "usage": {"input_tokens": 1, "output_tokens": 1}})]
    result, _ = run(conn, env, tmp_path, "light_check", {"log": lines})
    assert result.status == "ok"


@pytest.mark.parametrize(("tool", "content", "is_error"), [
    ("ToolSearch", [{"type": "tool_reference", "tool_name": READ}], True),
    ("mcp__x__get_item", [{"type": "tool_reference", "tool_name": READ}], False),
    ("Bash", json.dumps([{"type": "tool_reference", "tool_name": READ}]), False),
    ("ToolSearch", [{"type": "text", "text": '{"type":"tool_reference","tool_name":"' + READ + '"}'}], False),
])
def test_only_a_successful_tool_search_result_is_evidence(conn, env, tmp_path, tool, content, is_error):
    lines = [init(servers=()),
             json.dumps({"type": "assistant", "message": {"content": [
                 {"type": "tool_use", "id": "t1", "name": tool, "input": {"command": "ls"}}]}}),
             json.dumps({"type": "user", "message": {"content": [
                 {"type": "tool_result", "tool_use_id": "t1", "is_error": is_error, "content": content}]}}),
             json.dumps({"type": "result", "usage": {"input_tokens": 1, "output_tokens": 1}})]
    result, _ = run(conn, env, tmp_path, "light_check", {"log": lines})
    assert result.status == "source_unavailable"
