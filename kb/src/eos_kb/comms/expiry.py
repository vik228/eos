from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from .store import iso, utc_now

DEFAULT_WINDOW_DAYS = 90


def expire_text(conn: sqlite3.Connection, *, now: datetime | None = None,
                window_days: int = DEFAULT_WINDOW_DAYS) -> int:
    """Clear stored free text once its window has passed. Id, state and permalink stay.

    Clears thread text and title, the body of cards of expired threads, and notification
    bodies older than window_days (default 90; callers pass text_window_days).
    Returns the number of threads expired.
    """
    at = now or utc_now()
    with conn:
        expired = [r[0] for r in conn.execute(
            "SELECT id FROM threads WHERE (text IS NOT NULL OR title IS NOT NULL) "
            "AND text_expires_at IS NOT NULL AND text_expires_at <= ?", (iso(at),))]
        for tid in expired:
            conn.execute("UPDATE threads SET text = NULL, title = NULL WHERE id = ?", (tid,))
        due = "(SELECT id FROM threads WHERE text_expires_at IS NOT NULL AND text_expires_at <= ?)"
        conn.execute(
            "UPDATE cards SET body_md = NULL WHERE body_md IS NOT NULL AND thread_id IN " + due, (iso(at),))
        conn.execute("UPDATE cards SET title = NULL, action = NULL, remark = NULL WHERE thread_id IN " + due,
                     (iso(at),))
        conn.execute("UPDATE threads SET waiting_trigger = NULL WHERE text_expires_at IS NOT NULL "
                     "AND text_expires_at <= ?", (iso(at),))
        conn.execute("UPDATE thread_links SET key = NULL WHERE key IS NOT NULL AND (thread_id IN " + due
                     + " OR other_id IN " + due + ")", (iso(at), iso(at)))
        conn.execute("UPDATE notifications SET body = NULL WHERE body IS NOT NULL AND sent_at <= ?",
                     (iso(at - timedelta(days=window_days)),))
    return len(expired)
