"""Claude Code PreToolUse hook for the card job: `python -m eos_kb.comms.investigate_hook`.

Reads the hook JSON on stdin. An MCP tool routed to this hook is allowed only when it is on
the read allow-list of `investigate`; anything else is denied before it runs. Any other tool passes with no output.
The deny is JSON on stdout with exit 0 (the documented PreToolUse decision contract). The reason is fixed text and
never echoes a ref or an argument. Unreadable input is a deny. An internal error prints a fixed reason on stderr and exits 2, the
only non-zero exit that blocks a PreToolUse call (exit 1 would let the call continue); the hook never exits 1.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from .investigate import check_call, investigation_server

ERROR_REASON = "Investigation guard failed internally; the call is blocked."
DENY_REASON = "Not a read-only investigation call; the card job may only read."


def decide(tool_name: str, tool_input: dict, profile='work') -> tuple[bool, str]:
    """(allowed, reason). Tools outside the investigation servers are allowed with an empty reason."""
    hit = investigation_server(tool_name if isinstance(tool_name, str) else "", profile)
    if hit is None:
        return (False, DENY_REASON) if tool_name.startswith('mcp__') else (True, '')
    note = check_call(hit[0], hit[1], tool_input if isinstance(tool_input, dict) else None, profile)
    return (True, "") if note is None else (False, DENY_REASON)


def _deny(reason: str = DENY_REASON) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}})


def run(stdin_text: str, profile='work') -> str:
    """The stdout text for one hook call ('' to allow)."""
    try:
        data: Any = json.loads(stdin_text)
    except (ValueError, TypeError):
        return _deny()
    name = data.get("tool_name") if isinstance(data, dict) else None
    tool_input = data.get("tool_input") if isinstance(data, dict) else None
    if not isinstance(name, str):
        return _deny()
    allowed, reason = decide(name, tool_input if isinstance(tool_input, dict) else {}, profile)
    return "" if allowed else _deny(reason)


def main() -> int:
    try:
        out = run(sys.stdin.read(), sys.argv[1] if len(sys.argv) > 1 else 'work')
        if out:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    except BaseException:  # noqa: BLE001 - an internal error must block (exit 2), never exit 0 or 1
        try:
            sys.stderr.write(ERROR_REASON + "\n")
        except Exception:  # noqa: BLE001
            pass
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
