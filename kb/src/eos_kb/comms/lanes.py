from __future__ import annotations

import re
from typing import Any, Literal, Mapping, Sequence

STATES = ("open_ask", "answered", "waiting_on_other", "closed", "info")
LANES = ("asks", "decisions", "waiting")
_KEEP_OPEN = ("checking", "looking", "will check", "will look", "on it", "give me", "later today")
_CLOSE = ("done", "approved", "merged", "fixed", "resolved", "lgtm", "shipped", "closed")
_STAKES = {"high": 3, "medium": 2, "low": 1}


def _has(text: str, words: Sequence[str]) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.I) for w in words)


def reply_effect(text: str) -> Literal["close", "keep_open"] | None:
    if _has(text, _CLOSE):
        return "close"
    if _has(text, _KEEP_OPEN):
        return "keep_open"
    return None


def apply_user_reply(state: str, text: str) -> str:
    if state == "open_ask" and reply_effect(text) == "close":
        return "closed"
    return state


def _age_key(row: Mapping[str, Any]) -> str:
    return row.get("created_at") or row.get("last_activity_at") or "9999"


def _blocked(row: Mapping[str, Any]) -> int:
    return 1 if row.get("blocked") else 0


def rank(lane: str, rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    if lane == "asks":
        key = lambda r: (-_blocked(r), _age_key(r), -int(r.get("author_rank") or 0))  # noqa: E731
    elif lane == "waiting":
        key = lambda r: (-_blocked(r), _age_key(r))  # noqa: E731
    elif lane == "decisions":
        key = lambda r: (-_STAKES.get(r.get("stakes_level") or "", 0), _age_key(r))  # noqa: E731
    else:
        raise ValueError(f"unknown lane: {lane}")
    return sorted(rows, key=key)
