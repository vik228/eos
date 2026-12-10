"""Cross-case observations and the pattern rule: a pattern is two confirmed cases, never two sub-decisions."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Iterable

from .casefile import SLUG
from .config import CommsConfig
from .errors import CommsError
from .filter import term_hit
from .store import iso

PATTERN_MIN_CASES = 2


def _normal(text: str) -> str:
    return " ".join(text.casefold().split())


def observation_put(conn: sqlite3.Connection, text: str, category: str, case_ref: str, now: datetime,
                    *, cfg: CommsConfig) -> dict[str, Any]:
    """Upsert one observation by normalised text and category, and link it to a case."""
    if not isinstance(text, str) or not text.strip():
        raise CommsError("text must be a non-empty string", "text")
    if not isinstance(category, str) or not category.strip():
        raise CommsError("category must be a non-empty string", "category")
    if not isinstance(case_ref, str) or not SLUG.fullmatch(case_ref):
        raise CommsError("case_ref must be a case id (a-z, 0-9 and -)", "case_ref")
    hit = term_hit(text, cfg.filters)
    if hit:
        raise CommsError(f"text contains a filtered term ({hit}); not stored", "text")
    stamp = iso(now)
    row = next((r for r in conn.execute("SELECT id, text FROM observations WHERE category = ?", (category,))
                if _normal(r["text"]) == _normal(text)), None)
    with conn:
        if row is None:
            cur = conn.execute("INSERT INTO observations(text, category, case_ref, count, first_seen_at,"
                               " last_seen_at) VALUES (?,?,?,?,?,?)", (text.strip(), category, case_ref, 1, stamp, stamp))
            oid = int(cur.lastrowid)
        else:
            oid = int(row["id"])
            conn.execute("UPDATE observations SET count = count + 1, last_seen_at = ?, case_ref = ? WHERE id = ?",
                         (stamp, case_ref, oid))
        conn.execute("INSERT OR IGNORE INTO observation_cases(observation_id, case_id) VALUES (?,?)", (oid, case_ref))
    cases = pattern_cases(conn, oid)
    return {"observation_id": oid, "count": conn.execute("SELECT count FROM observations WHERE id = ?",
                                                          (oid,)).fetchone()[0],
            "pattern": is_pattern(conn, oid), "confirmed_cases": sorted(cases)}


def confirmed_case_ids(conn: sqlite3.Connection, case_ids: Iterable[str]) -> set[str]:
    """The given case ids that the case index holds as confirmed. Unconfirmed and self-confirmed never count."""
    wanted = sorted({str(case_id) for case_id in case_ids if str(case_id).strip()})
    if not wanted:
        return set()
    marks = ",".join("?" for _ in wanted)
    rows = conn.execute(f"SELECT case_id FROM case_index WHERE confirmation = 'confirmed' AND case_id IN ({marks})",
                        wanted).fetchall()
    return {str(row[0]) for row in rows}


def backed_observations(conn: sqlite3.Connection, categories: Iterable[str]) -> list[sqlite3.Row]:
    """Observations in the given categories linked to at least one confirmed case, oldest first."""
    wanted = sorted(set(categories))
    if not wanted:
        return []
    marks = ",".join("?" for _ in wanted)
    return conn.execute(
        f"SELECT o.* FROM observations o WHERE o.category IN ({marks}) AND EXISTS ("
        " SELECT 1 FROM observation_cases oc JOIN case_index ci ON ci.case_id = oc.case_id"
        " WHERE oc.observation_id = o.id AND ci.confirmation = 'confirmed') ORDER BY o.id", wanted).fetchall()


def pattern_cases(conn: sqlite3.Connection, observation_id: int) -> set[str]:
    """Distinct confirmed case ids linked to the observation. Unconfirmed and self-confirmed never count."""
    rows = conn.execute(
        "SELECT DISTINCT oc.case_id FROM observation_cases oc JOIN case_index ci ON ci.case_id = oc.case_id"
        " WHERE oc.observation_id = ? AND ci.confirmation = 'confirmed'", (observation_id,)).fetchall()
    return {r[0] for r in rows}


def is_pattern(conn: sqlite3.Connection, observation_id: int) -> bool:
    return len(pattern_cases(conn, observation_id)) >= PATTERN_MIN_CASES


def would_complete_pattern(conn: sqlite3.Connection, case_id: str) -> bool:
    """True when confirming this case would be the second confirmed case of some observation."""
    state = conn.execute("SELECT confirmation FROM case_index WHERE case_id = ?", (case_id,)).fetchone()
    if state is not None and state[0] == "confirmed":
        return False
    linked = [r[0] for r in conn.execute("SELECT observation_id FROM observation_cases WHERE case_id = ?",
                                         (case_id,))]
    return any(len(pattern_cases(conn, oid)) == PATTERN_MIN_CASES - 1 for oid in linked)
