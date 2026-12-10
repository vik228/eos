"""Harness adapter: what each agent harness needs to start a comms job, and what its log says about tools.

Claude Code (CLI v2.1.274 or later) waits for connecting MCP servers before the first turn of a
non-interactive run for `CLAUDE_CODE_MCP_STARTUP_WAIT_MS`; `MCP_TIMEOUT` is the per-server startup
timeout. A job that lists its MCP servers gets every other known server blocked through a per-run
`--settings` `deniedMcpServers` list, the documented way to block a claude.ai connector by name.
`--strict-mcp-config` is not used: it drops the claude.ai connectors too. Claude Code has no
per-run allow list for connectors, so the known server names come from earlier runs' `init` lines.
Codex gets neither: its MCP servers start before its first turn and it has no claude.ai connectors.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Sequence

from .agent_log import AgentLog


def remember_servers(cache: Path, names: Iterable[str]) -> None:
    """Add server names seen in a run's init line to the cache. Names are only added, never dropped."""
    seen = set(known_servers(cache)) | {n for n in names if isinstance(n, str) and n.strip()}
    if not seen:
        return
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = cache.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(seen)), encoding="utf-8")
    os.replace(tmp, cache)


def known_servers(cache: Path) -> list[str]:
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [n for n in data if isinstance(n, str)] if isinstance(data, list) else []


def launch_options(agent: str, keep: Sequence[str] | None, cache: Path,
                   *, wait_seconds: int) -> tuple[list[str], dict[str, str]]:
    """Extra command-line arguments and environment for one run of `agent`."""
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
    """Required tools the run never had: not in the init tool list and never called without failing."""
    have = {_short(t) for t in log.init_tools}
    have |= {_short(c.name) for c in log.tool_calls if not c.failed}
    return [tool for tool in required if tool not in have]
