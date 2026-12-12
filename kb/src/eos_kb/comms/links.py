"""Thread links: which threads are one matter (same_matter) or maybe one matter (maybe_same).

Logic only; the write tool is in tools_links.py. A secondary thread carries `matter_id`, the id of the
primary thread where the work is discussed. A secondary is hidden from card work only while its primary
is live; when the primary closes the secondary comes back, so a live ask is never hidden.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .errors import CommsError
from .filter import term_hit

LIVE_STATES = ("open_ask", "waiting_on_other")
KINDS = ("same_matter", "maybe_same", "none")
KEY_TYPES = ("forward", "permalink", "pr", "change_set", "ticket", "link")
MAX_KEY = 300
_PR = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")

# SQL: a secondary whose primary is live. Used to leave such a thread out of needs_card.
# It holds only while the primary is live, in lane asks or decisions, has an open card, and the secondary has
# no activity newer than that card. Anything else shows the secondary, so a live ask is never hidden.
HIDDEN_SECONDARY_SQL = (
    "(threads.matter_id IS NOT NULL AND EXISTS (SELECT 1 FROM threads p JOIN cards pc ON pc.thread_id = p.id "
    "AND pc.status = 'open' WHERE p.id = threads.matter_id "
    "AND p.state IN ('open_ask', 'waiting_on_other') AND p.resolved_at IS NULL "
    "AND p.lane IN ('asks', 'decisions') "
    "AND (threads.last_activity_at IS NULL OR pc.created_at IS NULL OR threads.last_activity_at <= pc.created_at)))")


def is_live(row: sqlite3.Row | dict[str, Any]) -> bool:
    return row["state"] in LIVE_STATES and row["resolved_at"] is None


def check_key(key: object, *, required: bool, filters: Any = None) -> str | None:
    if key is None or (isinstance(key, str) and not key.strip()):
        if required:
            raise CommsError("key is required for same_matter, shaped <type>:<value> with type one of "
                             + ", ".join(KEY_TYPES), "key")
        return None
    if not isinstance(key, str) or ":" not in key:
        raise CommsError("key must be shaped <type>:<value> with type one of " + ", ".join(KEY_TYPES), "key")
    kind, value = (part.strip() for part in key.split(":", 1))
    if len(key) > MAX_KEY or "\n" in key:
        raise CommsError(f"key must be one line of at most {MAX_KEY} characters", "key")
    if filters is not None:
        hit = term_hit(key, filters)
        if hit is not None:
            raise CommsError(f"key contains a {hit} term; use an id or a link, not sensitive text", "key")
    if kind not in KEY_TYPES or not value or "\n" in key:
        raise CommsError(f"key type {kind!r} is not allowed; use one of " + ", ".join(KEY_TYPES), "key")
    if kind == "pr" and not _PR.match(value):
        raise CommsError("key pr:<value> needs owner/repo#n", "key")
    return f"{kind}:{value}"


def links_for(conn: sqlite3.Connection, thread_id: str) -> list[dict[str, Any]]:
    """Every link of a thread as {other_id, kind, key}, from either side of the stored pair."""
    out: list[dict[str, Any]] = []
    for r in conn.execute("SELECT * FROM thread_links WHERE thread_id = ? OR other_id = ? ORDER BY id",
                          (thread_id, thread_id)):
        other = r["other_id"] if r["thread_id"] == thread_id else r["thread_id"]
        out.append({"other_id": other, "kind": r["kind"], "key": r["key"]})
    return out


def secondaries_of(conn: sqlite3.Connection, thread_id: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM threads WHERE matter_id = ? ORDER BY id", (thread_id,))]


def blocking_primary(conn: sqlite3.Connection, row: dict[str, Any]) -> str | None:
    """The primary's id when this thread is a secondary whose primary is still live, else None."""
    primary_id = row.get("matter_id")
    if not primary_id:
        return None
    hidden = conn.execute(f"SELECT 1 FROM threads WHERE id = ? AND {HIDDEN_SECONDARY_SQL}", (row["id"],)).fetchone()
    return primary_id if hidden is not None else None


def linked_ids(conn: sqlite3.Connection, thread_id: str) -> list[str]:
    """Ids shown on a card's `Linked:` line: its secondaries, its primary and its maybe_same threads."""
    ids = [link["other_id"] for link in links_for(conn, thread_id)]
    return list(dict.fromkeys(ids))


def drop_pair(conn: sqlite3.Connection, a: str, b: str) -> None:
    conn.execute("DELETE FROM thread_links WHERE (thread_id = ? AND other_id = ?) "
                 "OR (thread_id = ? AND other_id = ?)", (a, b, b, a))
