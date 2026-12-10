from __future__ import annotations

import sqlite3
from datetime import datetime

from .store import iso, utc_now


def expire_text(conn: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Clear stored text once its window has passed. Id, state and permalink stay."""
    cutoff = iso(now or utc_now())
    with conn:
        cursor = conn.execute(
            "UPDATE threads SET text = NULL WHERE text IS NOT NULL "
            "AND text_expires_at IS NOT NULL AND text_expires_at <= ?",
            (cutoff,),
        )
    return cursor.rowcount
