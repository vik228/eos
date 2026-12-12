"""One-time scrub of stored text for availability lines such as "Owner X is out" (migration 6).

Only the `leave` default patterns run: the text cannot be recovered once removed."""

from __future__ import annotations

import sqlite3

from .filter import scrub_text

_CATEGORIES = ("leave",)


def scrub_store(conn: sqlite3.Connection) -> int:
    """Remove sentences that hit a default pattern from card bodies and thread text/title.

    Returns the number of sentences removed. threads.filtered_parts grows by the same count
    for the owning thread. No other table is touched.
    """
    total = 0
    bump: dict[str, int] = {}
    for cid, tid, body in conn.execute("SELECT id, thread_id, body_md FROM cards WHERE body_md IS NOT NULL").fetchall():
        new, removed = scrub_text(body, None, _CATEGORIES)
        if removed:
            conn.execute("UPDATE cards SET body_md = ? WHERE id = ?", (new, cid))
            bump[tid] = bump.get(tid, 0) + len(removed)
    for tid, text, title in conn.execute("SELECT id, text, title FROM threads").fetchall():
        new_text, r1 = scrub_text(text, None, _CATEGORIES)
        new_title, r2 = scrub_text(title, None, _CATEGORIES)
        if r1 or r2:
            conn.execute("UPDATE threads SET text = ?, title = ? WHERE id = ?", (new_text, new_title, tid))
            bump[tid] = bump.get(tid, 0) + len(r1) + len(r2)
    for tid, n in bump.items():
        conn.execute("UPDATE threads SET filtered_parts = filtered_parts + ? WHERE id = ?", (n, tid))
        total += n
    return total
