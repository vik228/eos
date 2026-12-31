"""Which EOS profile (work, personal, default) a guarded session belongs to.

The verdict agent runs under this profile's Claude account and guard_resume
reopens the session with this profile's wrapper, so a wrong answer would mix
accounts. Every source that names a profile must therefore agree:

- the profile the installer baked into the hook registration (`--profile`);
- `EOS_AGENT_PROFILE`, set by the EOS wrappers (scripts/lib-agent-session.sh);
- the harness's own config folder, from its environment variable;
- the folder that holds the session transcript.

Any disagreement or unknown value gives "" and the callers fail closed.
`EOS_AGENT_PROFILE_NAME` is the owner's display name, not a profile.
"""
from __future__ import annotations

import os
import pwd
from pathlib import Path
from typing import Mapping, Optional

PROFILES = frozenset({"default", "personal", "work"})
CONFIG_DIR_ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "opencode": "OPENCODE_CONFIG_DIR"}
UNKNOWN = "unknown"


def user_home() -> Path:
    """The account's home from the user database, not from $HOME."""
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def _folder_profile(harness: str, raw: object, home: Path) -> str:
    """`~/.claude-work/...` is work and `~/.claude/...` is default; anything else is unknown."""
    try:
        parts = Path(os.path.abspath(os.path.expanduser(str(raw)))).relative_to(home).parts
    except ValueError:
        return UNKNOWN
    top = parts[0] if parts else ""
    if top == f".{harness}":
        return "default"
    prefix = f".{harness}-"
    return top[len(prefix):] if top.startswith(prefix) else UNKNOWN


def resolve_profile(harness: str, env: Mapping[str, str], baked: str = "", transcript: object = None,
                    home: Optional[Path] = None) -> str:
    """The one profile every source agrees on, or "" when they conflict or none is known."""
    home = user_home() if home is None else home
    session = env.get("EOS_AGENT_PROFILE", "")
    if harness == "antigravity" and session == "default":
        session = ""  # its wrapper always says default; the installer bakes the account it holds
    found = {baked, session}
    if harness in CONFIG_DIR_ENV:
        folders = [env.get(CONFIG_DIR_ENV[harness])]
        if harness != "opencode":  # it sends no transcript path
            folders.append(transcript if isinstance(transcript, str) else None)
        found |= {_folder_profile(harness, folder, home) for folder in folders if folder}
    found.discard("")
    if len(found) != 1:
        return ""
    profile = found.pop()
    return profile if profile in PROFILES else ""
