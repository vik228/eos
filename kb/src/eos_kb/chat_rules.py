"""Serve the rendered EOS chat rules and chat skills to chat surfaces over MCP.

The files come from `scripts/render-chat-targets` under
`configs/agents/chat/generated/`. They are read on every call, so a re-render
is live without restarting the server.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .paths import eos_root

# Sent as the MCP `instructions` field on initialize. The first 512 characters
# must stand alone, because some clients show only that much.
SERVER_INSTRUCTIONS = (
    "EOS rules bootstrap: at the start of every chat, before your first reply, call `eos_rules` once "
    "and follow what it returns for the whole chat. It holds the user's current global rules and the "
    "list of chat skills with their shas. When a request matches a listed skill and no installed copy "
    "exists, or the installed copy's eos-sha differs, call `eos_skill` and follow the returned text. "
    "When the user says \"pending\" or \"sitting\", call `comms_pending` or `comms_sitting`."
)

_PROFILE_NOTES = {
    "work": "Active profile: work. This connector is the work knowledge base; never mix in personal-KB content.",
    "personal": "Active profile: personal. This connector is the personal knowledge base; never mix in work-KB content.",
}


class ChatRulesError(ValueError):
    """Raised when the rendered chat targets are missing or a skill is unknown."""


def _generated_dir() -> Path:
    return eos_root() / "configs" / "agents" / "chat" / "generated"


def _load_manifest(generated: Path) -> dict[str, Any]:
    path = generated / "manifest.json"
    if not path.is_file():
        raise ChatRulesError(
            "EOS chat targets are not rendered on this host. Run scripts/render-agent-instructions."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def eos_rules(profile: str, *, generated: Path | None = None) -> dict[str, Any]:
    gen = generated or _generated_dir()
    manifest = _load_manifest(gen)
    rules = (gen / "RULES.md").read_text(encoding="utf-8").strip()
    note = _PROFILE_NOTES.get(profile, f"Active profile: {profile}.")
    skills = manifest.get("skills", {})
    sha_lines = "\n".join(f"- {name}: {meta['sha']}" for name, meta in sorted(skills.items()))
    text = (
        f"{note}\n\n"
        f"Current shas: core {manifest['core_sha']}, rules {manifest['rules_sha']}.\n"
        f"Chat skills:\n{sha_lines}\n\n"
        f"{rules}"
    )
    return {"text": text, "manifest": manifest, "profile": profile}


def eos_skill(name: str, *, generated: Path | None = None) -> dict[str, Any]:
    gen = generated or _generated_dir()
    manifest = _load_manifest(gen)
    skills = manifest.get("skills", {})
    if name not in skills:
        known = ", ".join(sorted(skills)) or "none"
        raise ChatRulesError(f"Unknown chat skill '{name}'. Known: {known}.")
    path = gen / "skills" / name / "SKILL.md"
    return {"text": path.read_text(encoding="utf-8"), "name": name, "sha": skills[name]["sha"]}
