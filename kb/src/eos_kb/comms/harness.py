"""Harness adapter: what each agent harness needs to start a comms job, and what its log says about tools.

Claude Code (CLI v2.1.274 or later) waits for connecting MCP servers before the first turn of a
non-interactive run for `CLAUDE_CODE_MCP_STARTUP_WAIT_MS`; `MCP_TIMEOUT` is the per-server startup
timeout. A job that lists its MCP servers gets every other known server blocked through a per-run
`--settings` `deniedMcpServers` list, the documented way to block a claude.ai connector by name.
`--strict-mcp-config` is not used: it drops the claude.ai connectors too. Claude Code has no
per-run allow list for connectors, so the known server names come from earlier runs' `init` lines.
Codex starts every MCP server in its config home before its first turn and has no claude.ai
connectors, so there is nothing to wait for. A job that lists its MCP servers gets every other server in
the Codex `config.toml` switched off for the run with `-c mcp_servers.<name>.enabled=false` (checked
against codex-cli 0.174.0: `codex -c mcp_servers.x.enabled=false mcp list` reports `x` as disabled).
Job server names are written for Claude Code (`claude.ai Slack`), Codex names are the keys of its
`[mcp_servers.*]` tables, so the two are compared by `server_key`: lower case, a leading `claude.ai `
dropped, every other run of non-alphanumeric characters one `_`. `claude.ai Slack` keeps a Codex server
`slack`; `claude.ai comms` keeps `comms`. A job with `mcp_servers` None keeps every server.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Iterable, Sequence

from .agent_log import AgentLog
from .read_tools import normalize_server


def remember_servers(cache: Path, names: Iterable[str]) -> bool:
    """Add server names seen in a run's init line to the cache. Names are only added, never dropped.

    Best effort: the cache only narrows later runs, so a failed write returns False and never breaks
    a run. Each writer uses its own temp file, so two jobs finishing together cannot collide.
    """
    seen = set(known_servers(cache)) | {n for n in names if isinstance(n, str) and n.strip()}
    if not seen:
        return True
    tmp = None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".servers-", dir=cache.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(sorted(seen)))
        os.replace(tmp, cache)
        return True
    except OSError:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)
        return False


def known_servers(cache: Path) -> list[str]:
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [n for n in data if isinstance(n, str)] if isinstance(data, list) else []


_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def server_key(name: str) -> str:
    """A server name reduced for comparing a job's Claude Code name with a Codex table key."""
    text = name.strip().lower()
    if text.startswith("claude.ai "):
        text = text[len("claude.ai "):]
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def codex_servers(codex_home: Path) -> list[str]:
    """Names of the `[mcp_servers.*]` tables in `<codex_home>/config.toml`; [] when it cannot be read."""
    try:
        data = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    table = data.get("mcp_servers")
    return sorted(str(name) for name in table) if isinstance(table, dict) else []


def codex_disable_args(keep: Sequence[str], codex_home: Path) -> list[str]:
    """`-c mcp_servers.<name>.enabled=false` for every Codex server the job does not keep.

    Only a name made of letters, digits, `_` and `-` can be written as a `-c` key (a quoted key is not
    parsed by this Codex version), so a server named any other way cannot be switched off and is left on.
    """
    kept = {server_key(name) for name in keep}
    args: list[str] = []
    for name in codex_servers(codex_home):
        if server_key(name) not in kept and _BARE_KEY.match(name):
            args += ["-c", f"mcp_servers.{name}.enabled=false"]
    return args


def codex_unsettable(keep: Sequence[str], codex_home: Path) -> list[str]:
    """Codex servers the job does not keep but whose name cannot be a `-c` key, so they stay enabled."""
    kept = {server_key(name) for name in keep}
    return [name for name in codex_servers(codex_home)
            if server_key(name) not in kept and not _BARE_KEY.match(name)]


# Built-in Claude Code tools a comms job never uses (checked against configs/comms/skills: the jobs use
# Bash for `kb comms`, Read/Write for the handoff file, ToolSearch and MCP tools). Each one costs context
# on every run (measured 2026-12-12: about 45,000 tokens at the first turn). Denied by name with
# `--disallowedTools`, which leaves MCP tools alone; `--tools` is not used because it lists the built-in
# set only and its effect on MCP tools is not documented. A name this CLI does not know is ignored.
TRIM_DISALLOWED_TOOLS: tuple[str, ...] = (
    "Agent", "Task", "Skill", "Workflow", "CronCreate", "CronDelete", "CronList", "PublishPlugin", "DesignSync",
    "RemoteTrigger", "NotebookEdit", "WebSearch", "WebFetch", "EnterWorktree", "ExitWorktree", "Monitor",
    "PushNotification", "ScheduleWakeup")


def plugins_to_disable(config_dir: Path | None) -> list[str]:
    """Plugin keys (`name@marketplace`) switched on in `<config_dir>/settings.json`; [] when unreadable.

    Read only. A comms run needs no plugin, and each one adds skills, commands and agents to the first turn.
    """
    if config_dir is None:
        return []
    try:
        data = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    plugins = data.get("enabledPlugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return []
    return sorted(str(name) for name, on in plugins.items() if on)


# Known write tools of the investigation servers, denied by name in the run's settings. The check after the
# run only sees a write after it happened; this stops the known ones before. An unknown write tool is
# still stopped by the PreToolUse hook (`eos_kb.comms.investigate_hook`), which allows reads only.
INVESTIGATION_WRITE_TOOLS: dict[str, tuple[str, ...]] = {
    "sample-logs": ("create_alert_rule", "update_alert_rule", "delete_alert_rule", "set_alert_rule_state",
              "create_dashboard", "update_dashboard", "delete_dashboard", "suppress_insight",
              "create_saved_view", "post", "claim", "task", "handoff", "done", "release", "answer"),
    "sample-gateway": ("sample_upsert_provider", "sample_remove_provider", "sample_remove_provider_client",
                     "sample_bind_provider_agent", "sample_unbind_provider_agent", "sample_disconnect_provider",
                     "upsert_catalog", "sample_dry_run"),
}
INVESTIGATE_HOOK_MODULE = "eos_kb.comms.investigate_hook"


def investigation_guard(servers: Sequence[str]) -> dict[str, object]:
    """The `permissions` and `hooks` settings for a run that keeps these investigation servers."""
    names = [normalize_server(s) for s in servers]
    deny = [f"mcp__{n}__{tool}" for n in names for tool in INVESTIGATION_WRITE_TOOLS.get(n, ())]
    matcher = f"mcp__({'|'.join(names)})__.*" if len(names) > 1 else f"mcp__{names[0]}__.*"
    # abspath, not realpath: a venv python is a symlink and its site-packages are found through that path
    # Claude Code blocks a PreToolUse call only on exit 2; any other non-zero exit lets the call continue. The
    # shell turns a failed start (module missing, stale release, interpreter crash) into exit 2.
    command = f"{shlex.quote(os.path.abspath(sys.executable))} -m {INVESTIGATE_HOOK_MODULE} || exit 2"
    hook = {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 15}]}
    return {"permissions": {"deny": deny}, "hooks": {"PreToolUse": [hook]}}


def launch_options(agent: str, keep: Sequence[str] | None, cache: Path,
                   *, wait_seconds: int, codex_home: Path | None = None, trim: bool = False,
                   config_dir: Path | None = None, investigation_servers: Sequence[str] = ()) -> tuple[list[str], dict[str, str]]:
    """Extra command-line arguments and environment for one run of `agent`.

    `codex_home` is the CODEX_HOME the run uses (see `remote_agents._codex_home`); without it Codex
    gets no arguments. With `trim`, Claude also runs without skills and slash commands, without the
    built-in tools in `TRIM_DISALLOWED_TOOLS` and without the plugins enabled in `config_dir`.
    `investigation_servers` are the investigation servers the job keeps (Claude, with `trim`): their known
    write tools are denied and a PreToolUse hook gates every tool of theirs. There is only ever one
    `--settings` argument.
    """
    if agent == "codex":
        if keep is None or codex_home is None:
            return [], {}
        return codex_disable_args(keep, codex_home), {}
    if agent != "claude":
        return [], {}
    wait = str(wait_seconds * 1000)
    env = {"CLAUDE_CODE_MCP_STARTUP_WAIT_MS": wait, "MCP_TIMEOUT": wait}
    settings: dict[str, object] = {}
    if keep is not None:
        denied = [name for name in known_servers(cache) if name not in set(keep)]
        if denied:
            settings["deniedMcpServers"] = [{"serverName": name} for name in denied]
    args: list[str] = []
    if trim:
        plugins = plugins_to_disable(config_dir)
        if plugins:
            settings["enabledPlugins"] = {name: False for name in plugins}
        if investigation_servers:
            settings.update(investigation_guard(investigation_servers))
    if settings:
        args += ["--settings", json.dumps(settings, separators=(",", ":"))]
    if trim:
        args += ["--disable-slash-commands", "--disallowedTools", ",".join(TRIM_DISALLOWED_TOOLS)]
    return args, env


def _short(name: str) -> str:
    return name.split("__")[-1]


def missing_tools(log: AgentLog, required: Sequence[str]) -> list[str]:
    """Required tools the run never had: not listed at start, not returned by a ToolSearch call, and
    never called without failing. A tool listed or returned counts as had even if the agent never
    called it or its calls failed; a run with failing calls is judged by its own status."""
    have = {_short(t) for t in (*log.init_tools, *log.found_tools)}
    have |= {_short(c.name) for c in log.tool_calls if not c.failed}
    return [tool for tool in required if tool not in have]


def token_report(log_path: Path) -> dict[str, object]:
    """What one Claude run loaded and spent, from its stream-json output log (lines not starting with `{` are skipped).

    `first_turn_context_tokens` is input + cache creation + cache read of the first assistant message: the
    size of what the run started with. Totals come from the `result` line when it has usage, else are summed
    over the distinct assistant messages.
    """
    init: dict = {}
    first: dict | None = None
    seen: dict[str, dict] = {}
    result: dict = {}
    for raw in Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init" and not init:
            init = event
        elif kind == "assistant" and isinstance(event.get("message"), dict):
            message = event["message"]
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            if first is None:
                first = usage
            seen[str(message.get("id") or f"n{len(seen)}")] = usage
        elif kind == "result":
            result = event

    def num(usage: dict, key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def context(usage: dict) -> int:
        return sum(num(usage, k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))

    def names(items: object) -> list[str]:
        return [str(i.get("name") if isinstance(i, dict) else i) for i in items] if isinstance(items, list) else []

    total = result.get("usage") if isinstance(result.get("usage"), dict) else None
    if total is None:
        total = {k: sum(num(u, k) for u in seen.values()) for k in
                 ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}
    tools = names(init.get("tools"))
    return {
        "tools": len(tools), "mcp_tools": sum(1 for t in tools if t.startswith("mcp__")),
        "skills": len(names(init.get("skills"))), "slash_commands": len(names(init.get("slash_commands"))),
        "plugins": names(init.get("plugins")), "mcp_servers": names(init.get("mcp_servers")),
        "first_turn_context_tokens": context(first) if first is not None else None,
        "turns": result.get("num_turns") if isinstance(result.get("num_turns"), int) else len(seen),
        "total_input_tokens": num(total, "input_tokens"), "total_output_tokens": num(total, "output_tokens"),
        "total_cache_creation_tokens": num(total, "cache_creation_input_tokens"),
        "total_cache_read_tokens": num(total, "cache_read_input_tokens"),
    }


def render_token_report(report: dict[str, object]) -> str:
    return "\n".join([
        f"tools: {report['tools']} ({report['mcp_tools']} MCP)",
        f"skills: {report['skills']}", f"slash commands: {report['slash_commands']}",
        f"plugins: {len(report['plugins'])} {', '.join(report['plugins'])}".rstrip(),  # type: ignore[arg-type]
        f"mcp servers: {len(report['mcp_servers'])} {', '.join(report['mcp_servers'])}".rstrip(),  # type: ignore[arg-type]
        f"first-turn context tokens: {report['first_turn_context_tokens']}",
        f"turns: {report['turns']}",
        f"total tokens: input {report['total_input_tokens']}, output {report['total_output_tokens']}, "
        f"cache creation {report['total_cache_creation_tokens']}, cache read {report['total_cache_read_tokens']}",
    ])
