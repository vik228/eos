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
import tempfile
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
    """Required tools the run never had: not listed at start, not returned by a ToolSearch call, and
    never called without failing. A tool listed or returned counts as had even if the agent never
    called it or its calls failed; a run with failing calls is judged by its own status."""
    have = {_short(t) for t in (*log.init_tools, *log.found_tools)}
    have |= {_short(c.name) for c in log.tool_calls if not c.failed}
    return [tool for tool in required if tool not in have]
