"""Which MCP calls are known read-only KB connector tools, taken from the tool definitions themselves."""

from __future__ import annotations

import re
from typing import Iterable

_PREFIX = "mcp__"
_NOT_NAME_CHAR = re.compile(r"[^A-Za-z0-9_-]")


# Tools that carry a read-only annotation but are not a read for a comms job. `agent_wait` moves another
# session's read cursor; the others start, continue or stop sessions. Named here so a later change to a
# definition's annotation cannot make them reads.
NOT_COMMS_READS = frozenset({"agent_wait", "agent_start", "agent_followup", "agent_stop"})


def closed_read_tool_names() -> frozenset[str]:
    """Names of the KB connector tools whose definition says `readOnlyHint` true and `openWorldHint` false.

    `NOT_COMMS_READS` are removed even when annotated read-only.
    A tool that can reach outside the local KB (open world) or has no such annotation is never listed.

    Imported on each call: `mcp_tools` imports the comms package, and the runner imports this module.
    """
    from ..mcp_tools import TOOL_DEFINITIONS

    names = set()
    for d in TOOL_DEFINITIONS:
        hints = d.get("annotations")
        if isinstance(hints, dict) and hints.get("readOnlyHint") is True and hints.get("openWorldHint") is False:
            names.add(d["name"])
    return frozenset(names - NOT_COMMS_READS)


def normalize_server(name: str) -> str:
    """A server name as Claude Code writes it in a tool name: every other character becomes `_`."""
    return _NOT_NAME_CHAR.sub("_", name)


def split_mcp_name(name: str) -> tuple[str, str] | None:
    """`mcp__<server>__<tool>` as (server, tool); None for any other name."""
    if not name.startswith(_PREFIX):
        return None
    server, sep, tool = name[len(_PREFIX):].rpartition("__")
    return (server, tool) if sep and server and tool else None


def is_kb_read_call(name: str, job_servers: Iterable[str] | None, source_servers: Iterable[str]) -> bool:
    """True for a closed read-only KB tool called through an allowed non-source server.

    With `job_servers` set, the server must be one of them; with None, any server qualifies. A source
    server (for example the chat connector) never qualifies. Server names are compared normalized.
    """
    parts = split_mcp_name(name)
    if parts is None or parts[1] not in closed_read_tool_names():
        return False
    server = normalize_server(parts[0])  # Codex names are raw, Claude Code names are already normalized
    if server in {normalize_server(s) for s in source_servers}:
        return False
    return job_servers is None or server in {normalize_server(s) for s in job_servers}
