"""One canonical id per conversation thread: `<conversation_id>:<root ts>`.

The id is built from the source, never invented. Permalinks carry the real root of a Slack
thread (`thread_ts`), so they win over a reply ts passed as the root.
"""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import parse_qs, urlparse

from .errors import CommsError

_SLACK_TS_16 = re.compile(r"^\d{16}$")
_PERMALINK = re.compile(r"/archives/([A-Za-z0-9]+)/p(\d{16})(?:$|[/?#])")
_CONV_TOKEN = re.compile(r"[CDG][A-Z0-9]{6,}")
_TS_TOKEN = re.compile(r"(?<!\d)(\d{10})\.?(\d{6})(?!\d)")


def _token(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CommsError(f"{key} must be a non-empty string", key)
    value = value.strip()
    if ":" in value or any(c.isspace() for c in value):
        raise CommsError(f"{key} must not contain ':' or whitespace", key)
    return value


def normalize_ts(ts: str) -> str:
    """Slack ts without a dot (16 digits) gets the dot after digit 10; others pass through."""
    return f"{ts[:10]}.{ts[10:]}" if _SLACK_TS_16.match(ts) else ts


def canonical_thread_id(conversation_id: str, root_ts: str) -> str:
    conv = _token(conversation_id, "conversation_id")
    ts = normalize_ts(_token(root_ts, "root_ts"))
    return f"{conv}:{ts}"


def permalink_root(permalink: str | None) -> tuple[str, str] | None:
    if not isinstance(permalink, str) or not permalink:
        return None
    try:
        parsed = urlparse(permalink)
    except ValueError:
        return None
    match = _PERMALINK.search(parsed.path)
    if match is None:
        return None
    conv, p_ts = match.group(1), match.group(2)
    thread_ts = parse_qs(parsed.query).get("thread_ts", [""])[0].strip()
    if thread_ts and not any(c.isspace() for c in thread_ts) and ":" not in thread_ts:
        return conv, normalize_ts(thread_ts)
    return conv, normalize_ts(p_ts)


def _has_thread_ts(permalink: str | None) -> bool:
    try:
        return bool(parse_qs(urlparse(permalink or "").query).get("thread_ts", [""])[0].strip())
    except ValueError:
        return False


def resolve_thread_id(*, conversation_id: str, root_ts: str, permalink: str | None = None,
                      given_id: str | None = None) -> str:
    canonical = canonical_thread_id(conversation_id, root_ts)
    linked = permalink_root(permalink)
    if linked is not None:
        from_link = canonical_thread_id(*linked)
        if from_link != canonical:
            if _has_thread_ts(permalink):  # the permalink names the real parent
                raise CommsError(
                    f"root_ts {root_ts} is a reply, not the thread parent; the permalink's thread_ts says the "
                    f"parent is {linked[1]}, so the canonical thread id is {from_link}", "root_ts")
            raise CommsError(
                f"the permalink and root_ts disagree (the permalink points at message {linked[1]} in "
                f"{linked[0]}, root_ts is {root_ts} in {conversation_id}). root_ts must be the thread "
                f"parent's ts; for a reply, pass a permalink with thread_ts=<parent ts>", "root_ts")
    if given_id is not None and given_id != canonical:
        raise CommsError(
            f"thread id {given_id} is not canonical; use {canonical} "
            f"({conversation_id}:{root_ts}, built from the source)", "id")
    return canonical


def orphan_fold_target(conversation_id: str, root_ts: str, permalink: str | None) -> tuple[str, str] | None:
    """(orphan id, parent id) when root_ts is a reply ts and the permalink's thread_ts names the parent."""
    linked = permalink_root(permalink)
    if linked is None or not _has_thread_ts(permalink):
        return None
    try:
        orphan, parent = canonical_thread_id(conversation_id, root_ts), canonical_thread_id(*linked)
    except CommsError:
        return None
    return (orphan, parent) if orphan != parent and linked[0] == conversation_id else None


def guess_canonical(text: str) -> str | None:
    """Best-effort canonical id from a free-text id. Used only to word error messages."""
    if not isinstance(text, str):
        return None
    conv, ts = _CONV_TOKEN.search(text), _TS_TOKEN.search(text)
    if conv is None or ts is None:
        return None
    return f"{conv.group(0)}:{ts.group(1)}.{ts.group(2)}"


def unknown_thread_error(conn: sqlite3.Connection, thread_id: str) -> CommsError:
    """Name the canonical id when known. Never redirects silently."""
    row = conn.execute("SELECT canonical_id FROM thread_aliases WHERE alias_id = ?", (thread_id,)).fetchone()
    if row is not None:
        return CommsError(f"thread id {thread_id} was merged into {row[0]}; use {row[0]}", "thread_id")
    guess = guess_canonical(thread_id)
    if guess and guess != thread_id and conn.execute("SELECT 1 FROM threads WHERE id = ?", (guess,)).fetchone():
        return CommsError(f"unknown thread: {thread_id}; the canonical id is {guess}", "thread_id")
    return CommsError(f"unknown thread: {thread_id}", "thread_id")
