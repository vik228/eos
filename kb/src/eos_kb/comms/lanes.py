from __future__ import annotations

import re
from typing import Any, Literal, Mapping, Sequence

STATES = ("open_ask", "answered", "waiting_on_other", "closed", "info")
LANES = ("asks", "decisions", "waiting")
_KEEP_OPEN = ("checking", "looking", "will check", "will look", "on it", "give me", "later today")
_CLOSE = ("done", "approved", "merged", "fixed", "resolved", "lgtm", "shipped", "closed", "works",
          "working now", "sorted")
REPLY_BY = ("user", "asker", "other")
_STAKES = {"high": 3, "medium": 2, "low": 1}


def _has(text: str, words: Sequence[str]) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.I) for w in words)


def reply_effect(text: str) -> Literal["close", "keep_open"] | None:
    if _has(text, _KEEP_OPEN):  # a keep-open word wins when both kinds appear
        return "keep_open"
    if _has(text, _CLOSE):
        return "close"
    return None


def apply_user_reply(state: str, text: str) -> str:
    if state == "open_ask" and reply_effect(text) == "close":
        return "closed"
    return state


def apply_reply(state: str, *, by: str, text: str = "", handover_to: str | None = None
                ) -> tuple[str, str | None, str | None]:
    """Pure reply rule. Returns (state, lane, owner); lane and owner are None when unchanged."""
    if state in ("closed", "info"):
        return state, None, None
    effect = reply_effect(text or "")
    if by == "asker":
        return ("closed" if effect == "close" else state), None, None
    if by == "user":
        if effect == "keep_open":
            return state, None, None
        if effect == "close":
            return "closed", None, None
        if handover_to:
            return "waiting_on_other", "waiting", handover_to
        return ("answered" if state == "open_ask" else state), None, None
    if by == "other":
        if handover_to:
            return "waiting_on_other", "waiting", handover_to
        if state == "waiting_on_other" and effect == "close":
            return "closed", None, None
        return state, None, None
    raise ValueError(f"unknown reply_by: {by}")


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
