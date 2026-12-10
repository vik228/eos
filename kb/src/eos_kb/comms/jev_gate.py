"""Strict per-profile Jev gate for comms.

Jev is an external API. Comms uses it only when the source allows it in config
and the profile has its own key. There is no generic-key fallback.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from eos_kb import jev

LANE_HINTS = ("asks", "waiting", "none")

_CRITERIA = {
    "asks": "Someone is waiting on the user for a reply, review or action.",
    "waiting": "The user asked someone else and is waiting for them.",
    "none": "Nothing is needed from the user; information only.",
}


def jev_allowed(cfg: Any, profile: str, source: str, environ: Mapping[str, str] | None = None) -> bool:
    """True only when the source allows Jev and the profile has its own key."""
    source_cfg = cfg.sources.get(source)
    if source_cfg is None or source_cfg.jev != "allowed":
        return False
    return bool(jev.profile_api_key(profile, environ))


def _question() -> dict[str, Any]:
    return {
        "lane": {
            "type": "choice",
            "instructions": (
                "Read this filtered message thread. Is the user being asked for something (asks), "
                "is the user waiting on someone else (waiting), or is nothing needed (none)?"
            ),
            "criteria": dict(_CRITERIA),
        }
    }


def triage_first_pass(
    cfg: Any,
    profile: str,
    threads: Sequence[Mapping[str, Any]],
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return {thread_id: lane_hint}. Hints only; the agent decides the lane.

    Uses filtered thread text only. Empty dict when no source allows Jev, when
    the profile has no own key, or on any Jev error.
    """
    sources = [name for name in cfg.sources if jev_allowed(cfg, profile, name, environ)]
    if not sources:
        return {}
    hints: dict[str, str] = {}
    try:
        for thread in threads:
            text = thread.get("text")
            source = thread.get("source")
            if not text:
                continue
            if source is not None and source not in sources:
                continue
            response = jev.evaluate(
                str(text), _question(), profile=profile, strict_key=True
            )
            answer = response.answers.get("lane")
            if answer is not None and answer.choice in LANE_HINTS:
                hints[str(thread["id"])] = answer.choice
    except jev.JevError:
        return {}
    return hints
