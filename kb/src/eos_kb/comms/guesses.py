"""Guesses and scoring: backing-case validation, auto and user scoring, the agreement report."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Sequence

from .errors import CommsError
from .sitting import enqueue
from .store import iso

# Riskiness order, low to high. Used only to pick one kind for a guess or proposal.
KINDS = ("explicit", "delegated", "scope_clarified", "accepted_other_view", "reversed")
MIN_COUNT_FOR_PERCENT = 10
CONFIRMED_STATES = ("confirmed", "self_confirmed")


def riskiest(kinds: Sequence[str]) -> str | None:
    known = [k for k in kinds if k in KINDS]
    return max(known, key=KINDS.index) if known else None


def percent_text(count: int, total: int) -> str:
    """Counts always; a percentage only once there are enough scored items."""
    base = f"{count}/{total}"
    return f"{base} ({round(100 * count / total)}%)" if total >= MIN_COUNT_FOR_PERCENT else base


def prepare_guess(conn: sqlite3.Connection, backing_cases: Sequence[str]) -> str | None:
    """Validate backing case ids; return the riskiest kind of their latest confirmed sub-decisions."""
    if not isinstance(backing_cases, (list, tuple)) or not all(isinstance(c, str) and c for c in backing_cases):
        raise CommsError("backing_cases must be a list of case ids", "backing_cases")
    kinds: list[str] = []
    for case_id in backing_cases:
        case = conn.execute("SELECT confirmation FROM case_index WHERE case_id = ?", (case_id,)).fetchone()
        if case is None:
            raise CommsError(f"backing case {case_id!r} does not exist in the case index", "backing_cases")
        kinds.extend(_latest_confirmed_kinds(conn, case_id, case["confirmation"]))
    return riskiest(kinds)


def _latest_confirmed_kinds(conn: sqlite3.Connection, case_id: str, case_state: str | None) -> list[str]:
    if case_state not in CONFIRMED_STATES:
        return []
    sql = "SELECT kind FROM subdecision_index WHERE case_id = ? AND superseded_by IS NULL"
    if case_state == "confirmed":
        sql += " AND confirmation = 'confirmed'"
    return [r["kind"] for r in conn.execute(sql, (case_id,)) if r["kind"]]


def score_guess(conn: sqlite3.Connection, guess_id: int, real_call: str | None, verdict: str, by: str,
                now: datetime) -> dict[str, Any]:
    if by not in ("auto", "user"):
        raise CommsError("by must be auto or user", "by")
    allowed = ("match", "contradict", "unclear") if by == "auto" else ("match", "contradict")
    if verdict not in allowed:
        raise CommsError(f"verdict must be one of {', '.join(allowed)}", "verdict")
    guess = conn.execute("SELECT * FROM guesses WHERE id = ?", (guess_id,)).fetchone()
    if guess is None:
        raise CommsError(f"unknown guess {guess_id}", "guess_id")
    if guess["score"] is not None:
        raise CommsError(f"guess {guess_id} is already scored; a score is never changed", "guess_id")
    at = iso(now)
    if verdict == "unclear":
        with conn:
            conn.execute("UPDATE guesses SET real_call = ? WHERE id = ?", (real_call, guess_id))
        note = (f"thread {guess['thread_id']}: the real call was not clearly a match or a contradiction. "
                f"Predicted call: {guess['predicted_call']}. Real call: {real_call or 'not recorded'}")
        queued = enqueue(conn, "guess_unclear", str(guess_id), 3, now, note=note)
        return {"scored": False, "queued": queued,
                "text": f"Guess #{guess_id} is unclear; it goes to the sitting for you to score."}
    source = "auto_score" if by == "auto" else "explicit"
    with conn:
        conn.execute("UPDATE guesses SET real_call = COALESCE(?, real_call), score = ?, scored_by = ?, scored_at = ? WHERE id = ?",
                     (real_call, verdict, by, at, guess_id))
        conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
                     "VALUES ('guess', ?, 'score', ?, ?, ?)", (str(guess_id), verdict, source, at))
    return {"scored": True, "score": verdict, "scored_by": by, "text": f"Guess #{guess_id} scored {verdict}."}


def guess_report(conn: sqlite3.Connection) -> dict[str, Any]:
    kinds: dict[str, dict[str, Any]] = {}
    for g in conn.execute("SELECT case_kind, score, backing_cases_json FROM guesses WHERE score IS NOT NULL"):
        if not _has_confirmed_backing(conn, g["backing_cases_json"]):
            continue
        row = kinds.setdefault(g["case_kind"] or "unknown", {"scored": 0, "match": 0, "contradict": 0})
        row["scored"] += 1
        row[g["score"]] += 1
    for row in kinds.values():
        row["percent"] = round(100 * row["match"] / row["scored"]) if row["scored"] >= MIN_COUNT_FOR_PERCENT else None
    consistency = _consistency(conn)
    lines = [f"{k}: agreement {percent_text(r['match'], r['scored'])}" for k, r in sorted(kinds.items())]
    if not lines:
        lines = ["No scored guesses with confirmed backing yet."]
    lines.append(f"your own consistency {percent_text(consistency['consistent'], consistency['total'])}")
    return {"kinds": kinds, "consistency": consistency, "text": "\n".join(lines)}


def _has_confirmed_backing(conn: sqlite3.Connection, backing_json: str | None) -> bool:
    try:
        cases = json.loads(backing_json or "[]")
    except ValueError:
        return False
    return any(conn.execute("SELECT 1 FROM case_index WHERE case_id = ? AND confirmation IN ('confirmed', 'self_confirmed')",
                            (c,)).fetchone() for c in cases if isinstance(c, str))


def _consistency(conn: sqlite3.Connection) -> dict[str, int]:
    """Among confirmed superseded rows, how often the successor was not a reversal."""
    rows = conn.execute(
        "SELECT s.id, n.kind AS successor_kind FROM subdecision_index s "
        "LEFT JOIN subdecision_index n ON n.id = s.superseded_by "
        "WHERE s.confirmation = 'confirmed' AND s.superseded_by IS NOT NULL").fetchall()
    consistent = sum(1 for r in rows if r["successor_kind"] != "reversed")
    return {"consistent": consistent, "total": len(rows)}
