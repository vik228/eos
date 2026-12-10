"""The human gate: some actions need the user at a terminal, not an agent session.

This guards against agents acting through EOS tools. It is not an OS boundary: a local process that
runs as the same user can still write the shared root directly.
"""

from __future__ import annotations

import os
import sys
from typing import Mapping

from .shared_entry import SharedError

# Variables that exist only inside an agent session or an agent sandbox. CLAUDECODE and
# CLAUDE_CODE_ENTRYPOINT are set by Claude Code for every tool call, CODEX_SANDBOX and CODEX_THREAD_ID by
# Codex, and EOS_AGENT_SESSION_ID / EOS_AGENT_PROFILE are exported only by the EOS agent wrappers
# (scripts/lib-agent-session.sh) around the agent process. Variables the wrappers also set but a user may
# set by hand (EOS_KB_ROOT, CLAUDE_CONFIG_DIR) are deliberately not listed.
AGENT_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX", "CODEX_THREAD_ID",
                 "EOS_AGENT_SESSION_ID", "EOS_AGENT_PROFILE")


def is_interactive() -> bool:
    """True only when both stdin and stdout are terminals. Tests monkeypatch this."""
    return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())


def agent_marker(environ: Mapping[str, str]) -> str | None:
    return next((name for name in AGENT_MARKERS if environ.get(name)), None)


def require_human(action: str, environ: Mapping[str, str] | None = None) -> None:
    """Refuse `action` inside an agent session or without a terminal on stdin and stdout."""
    env = os.environ if environ is None else environ
    marker = agent_marker(env)
    if marker:
        raise SharedError(f"refused: {action} needs you at a terminal, not an agent session ({marker} is set).",
                          "session")
    if not is_interactive():
        raise SharedError(f"refused: {action} needs a terminal on stdin and stdout. Run it yourself.", "tty")
