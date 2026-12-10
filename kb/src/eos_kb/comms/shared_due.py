"""Is a cross-side match due? Reads only this profile's own store.

Counts this side's observations that are on its allow list and backed by a confirmed case, and that came
in after this side last took part in a match. The result only prompts the user to run `kb shared match`
at a terminal; nothing here talks to the other side.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import CommsConfig
from .observations import backed_observations


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def eligible_observations(conn: sqlite3.Connection, allow_list: tuple[str, ...]) -> list[sqlite3.Row]:
    """Observations of this store on the allow list linked to at least one confirmed case."""
    return backed_observations(conn, allow_list)


def match_due(conn: sqlite3.Connection, config: CommsConfig, now: datetime) -> dict[str, Any]:
    rows = eligible_observations(conn, config.shared.allow_list)
    last = conn.execute("SELECT MAX(ran_at) FROM shared_match_runs").fetchone()[0]
    ran = _parse(last) if last else None
    seen = [(r, _parse(r["first_seen_at"])) for r in rows if r["first_seen_at"]]
    fresh = [(r, at) for r, at in seen if ran is None or at > ran]
    new = len(fresh)
    if new == 0:
        return {"due": False, "reason": "no new observations since the last match", "new_observations": 0}
    trigger = config.sitting.cross_side_trigger_observations
    if new >= trigger:
        return {"due": True, "reason": f"{new} new observations (trigger {trigger})", "new_observations": new}
    since = ran or min(at for _, at in fresh)
    limit = config.sitting.cross_side_max_days
    if now - since > timedelta(days=limit):
        return {"due": True, "reason": f"{new} unmatched observations, older than {limit} days",
                "new_observations": new}
    return {"due": False, "reason": f"{new} new observations, below the trigger of {trigger}",
            "new_observations": new}

