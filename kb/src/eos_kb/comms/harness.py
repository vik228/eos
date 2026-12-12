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
import tempfile
import tomllib
from pathlib import Path
from typing import Iterable, Sequence

from .agent_log import AgentLog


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


def launch_options(agent: str, keep: Sequence[str] | None, cache: Path,
                   *, wait_seconds: int, codex_home: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """Extra command-line arguments and environment for one run of `agent`.

    `codex_home` is the CODEX_HOME the run uses (see `remote_agents._codex_home`); without it Codex
    gets no arguments.
    """
    if agent == "codex":
        if keep is None or codex_home is None:
            return [], {}
        return codex_disable_args(keep, codex_home), {}
    if agent != "claude":
        return [], {}
    wait = str(wait_seconds * 1000)
    env = {"CLAUDE_CODE_MCP_STARTUP_WAIT_MS": wait, "MCP_TIMEOUT": wait}
    if keep is None:
        return [], env
    denied = [name for name in known_servers(cache) if name not in set(keep)]
    if not denied:
        return [], env
    settings = {"deniedMcpServers": [{"serverName": name} for name in denied]}
    return ["--settings", json.dumps(settings, separators=(",", ":"))], env


def _short(name: str) -> str:
    return name.split("__")[-1]


def missing_tools(log: AgentLog, required: Sequence[str]) -> list[str]:
    """Required tools the run never had: not listed at start, not returned by a ToolSearch call, and
    never called without failing. A tool listed or returned counts as had even if the agent never
    called it or its calls failed; a run with failing calls is judged by its own status."""
    have = {_short(t) for t in (*log.init_tools, *log.found_tools)}
    have |= {_short(c.name) for c in log.tool_calls if not c.failed}
    return [tool for tool in required if tool not in have]
