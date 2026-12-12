"""Open cards grouped and ranked per lane. Shared by comms_pending and the batch message."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from .lanes import LANES, rank

_SQL = """
SELECT c.id AS card_id, t.id AS thread_id, t.lane, t.title, t.author, t.permalink, t.state,
       t.blocked, t.author_rank, t.conflicts_with, t.stakes_level, t.stakes_reason, t.urgent,
       t.created_at, t.last_activity_at, t.conversation_id, c.title AS card_title, c.action, c.remark,
       (SELECT name FROM conversations WHERE id = t.conversation_id) AS conversation_name,
       (SELECT COUNT(*) FROM threads s WHERE s.matter_id = t.id) AS linked_count
FROM threads t JOIN cards c ON c.id = (
    SELECT MAX(id) FROM cards WHERE thread_id = t.id AND status = 'open')
WHERE t.lane IS NOT NULL AND t.state != 'closed' AND t.resolved_at IS NULL
"""


def ranked_by_lane(conn: sqlite3.Connection, lane: str | None = None) -> dict[str, list[dict[str, Any]]]:
    rows = [dict(r) for r in conn.execute(_SQL)]
    lanes = (lane,) if lane else LANES
    return {name: list(rank(name, [r for r in rows if r["lane"] == name])) for name in lanes}


def age_text(since: str | None, now: datetime) -> str:
    if not since:
        return "?"
    then = datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    minutes = max(0, int((now - then).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // 1440}d"


def item_line(row: dict[str, Any], now: datetime, *, ids: bool = False) -> str:
    label = (row.get("card_title") or row["title"]
             or f"untitled thread in {row.get('conversation_name') or row.get('conversation_id') or 'unknown'}")
    action = f" - do: {row['action']}" if row.get("action") else ""
    linked = f" (+{row['linked_count']} linked)" if row.get("linked_count") else ""
    who = row["author"] or "unknown"
    age = age_text(row["created_at"] or row["last_activity_at"], now)
    prefix = f"#{row['card_id']} " if ids else ""
    conflict = row.get("conflicts_with")
    tail = f" - conflicts with {conflict}" if ids and row["lane"] == "decisions" and conflict else ""
    line = f"- {prefix}[{row['lane']}] {label}{action} ({who}, {age}){linked}{tail}"
    return f"{line}\n  Remark: {row['remark']}" if ids and row.get("remark") else line
