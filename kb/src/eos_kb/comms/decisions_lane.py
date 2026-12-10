"""The decisions lane rule: a thread there names the latest sub-decision it conflicts with, or 'none'."""

from __future__ import annotations

import sqlite3

from .errors import CommsError

NONE = "none"


def check_conflicts_with(conn: sqlite3.Connection, lane: str | None, conflicts_with: str | None) -> str | None:
    """Return the value to store in threads.conflicts_with, or raise CommsError naming the field."""
    if lane != "decisions":
        if conflicts_with is not None:
            raise CommsError("conflicts_with is only allowed with lane decisions", "conflicts_with")
        return None
    if not isinstance(conflicts_with, str) or not conflicts_with.strip():
        raise CommsError("lane decisions needs conflicts_with: 'none' or the latest sub-decision id "
                         "such as case-id#3", "conflicts_with")
    value = conflicts_with.strip()
    if value == NONE:
        return NONE
    row = conn.execute("SELECT case_id, superseded_by FROM subdecision_index WHERE id = ?", (value,)).fetchone()
    if row is None:
        raise CommsError(f"unknown sub-decision {value!r}; use an id from comms_case_search or 'none'",
                         "conflicts_with")
    if row["superseded_by"] is not None:
        latest = [r["id"] for r in conn.execute(
            "SELECT id FROM subdecision_index WHERE case_id = ? AND superseded_by IS NULL ORDER BY case_seq, id",
            (row["case_id"],))]
        raise CommsError(f"sub-decision {value} is superseded; compare with the latest: "
                         f"{', '.join(latest) or 'none recorded'}", "conflicts_with")
    return value
