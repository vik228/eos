"""Where a profile's knowledge base lives. The comms case library reads and proposes there."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from eos_kb.paths import eos_root

from .errors import CommsError


def knowledge_root(profile: str, environ: Mapping[str, str] | None = None,
                   override: Path | str | None = None) -> Path:
    """Override, else EOS_<PROFILE>_KNOWLEDGE_ROOT, else $HOME/<profile>/knowledge. Never inside the EOS repo."""
    env = os.environ if environ is None else environ
    if override is not None:
        root = Path(override).expanduser()
    else:
        configured = env.get(f"EOS_{profile.upper()}_KNOWLEDGE_ROOT")
        home = Path(env.get("HOME", str(Path.home()))).expanduser()
        root = Path(configured).expanduser() if configured else home / profile / "knowledge"
    repo = Path(env["EOS_ROOT"]).expanduser() if env.get("EOS_ROOT") else eos_root()
    if root.resolve().is_relative_to(repo.resolve()):
        raise CommsError(f"kb_root: {root} is inside the EOS repo", "kb_root")
    return root
