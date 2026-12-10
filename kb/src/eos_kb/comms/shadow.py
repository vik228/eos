"""Shadow and autonomy: record the agent's would-confirm call, compare it with the user's decision.

Autonomy is never granted here by any automatic path. grant() and revoke() are called only from
the `eos-comms autonomy grant|revoke` CLI. apply_autonomy() only acts on kinds already granted
and writes nothing to the knowledge base.
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime
from typing import Any

from .errors import CommsError
from .guesses import KINDS, MIN_COUNT_FOR_PERCENT, percent_text
from .sitting import OPEN_PROPOSAL_STATES, enqueue
from .store import iso as _iso

AUTONOMY_SAMPLE_RATE = 0.2
_OPEN_SQL = ",".join(f"'{s}'" for s in OPEN_PROPOSAL_STATES)


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise CommsError(f"unknown case kind {kind!r}; expected one of {', '.join(KINDS)}", "case_kind")


def record(conn: sqlite3.Connection, proposal_id: str, case_id: str, case_kind: str, agent_would_confirm: bool,
           now: datetime, source: str = "extract") -> None:
    _check_kind(case_kind)
    if source not in ("extract", "autonomy_sample"):
        raise CommsError("source must be extract or autonomy_sample", "source")
    if conn.execute("SELECT 1 FROM shadow WHERE proposal_id = ?", (proposal_id,)).fetchone():
        raise CommsError(f"a shadow row already exists for proposal {proposal_id}", "proposal_id")
    with conn:
        conn.execute("INSERT INTO shadow(case_kind, agent_would_confirm, case_id, proposal_id, created_at, source) "
                     "VALUES (?,?,?,?,?,?)",
                     (case_kind, 1 if agent_would_confirm else 0, case_id, proposal_id, _iso(now), source))


def sync_decisions(conn: sqlite3.Connection, now: datetime) -> int:
    """Copy promoted/rejected proposal states into shadow.user_decision. Superseded stays NULL."""
    with conn:
        cur = conn.execute(
            "UPDATE shadow SET user_decision = (SELECT CASE p.state WHEN 'promoted' THEN 'confirmed' "
            "WHEN 'rejected' THEN 'rejected' END FROM case_proposals p WHERE p.proposal_id = shadow.proposal_id), "
            "decided_at = ? WHERE user_decision IS NULL AND proposal_id IN ("
            "SELECT proposal_id FROM case_proposals WHERE state IN ('promoted', 'rejected'))", (_iso(now),))
    return cur.rowcount


def _agrees(row: sqlite3.Row) -> bool:
    return (row["agent_would_confirm"] == 1) == (row["user_decision"] == "confirmed")


def _tally(rows: list[sqlite3.Row]) -> dict[str, Any]:
    agree = sum(1 for r in rows if _agrees(r))
    decided = len(rows)
    return {"decided": decided, "agree": agree, "disagree": decided - agree,
            "percent": round(100 * agree / decided) if decided >= MIN_COUNT_FOR_PERCENT else None}


def report(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT s.case_kind, s.agent_would_confirm, s.user_decision, s.source, "
        "c.sampled AS sampled FROM shadow s LEFT JOIN self_confirmations c ON c.proposal_id = s.proposal_id "
        "WHERE s.user_decision IN ('confirmed', 'rejected')").fetchall()
    grants = {r["case_kind"]: r["granted_at"] for r in conn.execute(
        "SELECT case_kind, granted_at FROM autonomy_grants WHERE revoked_at IS NULL")}
    kinds: dict[str, dict[str, Any]] = {}
    for kind in sorted({r["case_kind"] for r in rows} | set(grants)):
        mine = [r for r in rows if r["case_kind"] == kind]
        pre = [r for r in mine if r["sampled"] is None and r["source"] != "autonomy_sample"]
        post = [r for r in mine if r["sampled"] == 1 or r["source"] == "autonomy_sample"]
        entry = _tally(pre)
        entry["sample"] = _tally(post)
        entry["granted"] = kind in grants
        pre_rate = entry["agree"] / entry["decided"] if entry["decided"] else None
        sample = entry["sample"]
        entry["dropped"] = bool(sample["disagree"] >= 1 and pre_rate is not None
                                and sample["agree"] / sample["decided"] < pre_rate)
        kinds[kind] = entry
    return {"kinds": kinds, "grants": grants, "text": _report_text(kinds, grants)}


def _report_text(kinds: dict[str, dict[str, Any]], grants: dict[str, str]) -> str:
    lines = []
    for kind, e in kinds.items():
        line = f"{kind}: agreement {percent_text(e['agree'], e['decided'])}"
        if e["granted"]:
            s = e["sample"]
            line += f"; autonomy granted, sample agreement {percent_text(s['agree'], s['decided'])}"
        if e["dropped"]:
            line += "; DROPPED: sample agreement fell below the earlier rate"
        lines.append(line)
    lines.append("Active grants: " + (", ".join(sorted(grants)) if grants else "none"))
    return "\n".join(lines)


def grant(conn: sqlite3.Connection, case_kind: str, now: datetime) -> None:
    """Called only from the eos-comms CLI after the user types the kind name at a terminal."""
    _check_kind(case_kind)
    at = _iso(now)
    row = conn.execute("SELECT revoked_at FROM autonomy_grants WHERE case_kind = ?", (case_kind,)).fetchone()
    if row is not None and row["revoked_at"] is None:
        raise CommsError(f"autonomy for {case_kind} is already granted", "case_kind")
    with conn:
        conn.execute("INSERT INTO autonomy_grants(case_kind, granted_at, revoked_at) VALUES (?, ?, NULL) "
                     "ON CONFLICT(case_kind) DO UPDATE SET granted_at = excluded.granted_at, revoked_at = NULL",
                     (case_kind, at))
        conn.execute("INSERT INTO autonomy_events(case_kind, action, at) VALUES (?, 'grant', ?)", (case_kind, at))


def revoke(conn: sqlite3.Connection, case_kind: str, now: datetime) -> int:
    """Called only from the eos-comms CLI. Open self-confirmations fall back to unconfirmed."""
    _check_kind(case_kind)
    at = _iso(now)
    row = conn.execute("SELECT revoked_at FROM autonomy_grants WHERE case_kind = ?", (case_kind,)).fetchone()
    if row is None or row["revoked_at"] is not None:
        raise CommsError(f"autonomy for {case_kind} is not granted", "case_kind")
    open_rows = conn.execute(
        "SELECT c.proposal_id, c.case_id FROM self_confirmations c JOIN case_proposals p "
        f"ON p.proposal_id = c.proposal_id WHERE p.state IN ({_OPEN_SQL}) AND (c.case_kind = ? OR EXISTS ("
        "SELECT 1 FROM json_each(CASE WHEN json_valid(p.new_kinds_json) THEN p.new_kinds_json ELSE '[]' END) j "
        "WHERE j.value = ?))", (case_kind, case_kind)).fetchall()
    with conn:
        conn.execute("UPDATE autonomy_grants SET revoked_at = ? WHERE case_kind = ?", (at, case_kind))
        conn.execute("INSERT INTO autonomy_events(case_kind, action, at) VALUES (?, 'revoke', ?)", (case_kind, at))
        _drop_self_confirmations(conn, open_rows, at)
    return len(open_rows)


def _drop_self_confirmations(conn: sqlite3.Connection, rows: list[sqlite3.Row], at: str) -> None:
    for r in rows:
        conn.execute("DELETE FROM self_confirmations WHERE proposal_id = ?", (r["proposal_id"],))
        conn.execute("UPDATE case_index SET confirmation = 'unconfirmed' "
                     "WHERE case_id = ? AND confirmation = 'self_confirmed'", (r["case_id"],))
        conn.execute("UPDATE sitting_queue SET done_at = ?, outcome = 'resolved' WHERE done_at IS NULL "
                     "AND kind = 'autonomy_sample' AND subject_id = ?", (at, r["proposal_id"]))


def _drop_ungranted(conn: sqlite3.Connection, granted: set[str], now: datetime) -> None:
    """Open self-confirmations whose proposal's new kinds are no longer all granted fall back to unconfirmed."""
    stale = [r for r in conn.execute(
        "SELECT c.proposal_id, c.case_id, p.new_kinds_json FROM self_confirmations c JOIN case_proposals p "
        f"ON p.proposal_id = c.proposal_id WHERE p.state IN ({_OPEN_SQL})").fetchall()
        if not (_new_kinds(r["new_kinds_json"]) and set(_new_kinds(r["new_kinds_json"])) <= granted)]
    if stale:
        with conn:
            _drop_self_confirmations(conn, stale, _iso(now))


def apply_autonomy(conn: sqlite3.Connection, now: datetime, rng: random.Random | None = None,
                   *, expire_days: int = 21) -> dict[str, int]:
    """Store-only self-confirmation for granted kinds. Writes nothing to the knowledge base."""
    rng = rng or random.Random()
    granted = {r["case_kind"] for r in conn.execute("SELECT case_kind FROM autonomy_grants WHERE revoked_at IS NULL")}
    _drop_ungranted(conn, granted, now)
    if not granted:
        return {"self_confirmed": 0, "sampled": 0}
    rows = conn.execute(
        "SELECT p.proposal_id, p.case_id, p.case_kind, p.new_kinds_json FROM case_proposals p "
        "JOIN shadow s ON s.proposal_id = p.proposal_id "
        f"WHERE p.state IN ({_OPEN_SQL}) AND s.agent_would_confirm = 1 "
        "AND NOT EXISTS (SELECT 1 FROM self_confirmations c WHERE c.proposal_id = p.proposal_id) "
        "ORDER BY p.proposal_id").fetchall()
    done: list[str] = []
    with conn:
        for r in rows:
            kinds = _new_kinds(r["new_kinds_json"])
            if not kinds or not set(kinds) <= granted:
                continue
            conn.execute("INSERT INTO self_confirmations(proposal_id, case_id, case_kind, confirmed_at, sampled) "
                         "VALUES (?,?,?,?,0)", (r["proposal_id"], r["case_id"], r["case_kind"], _iso(now)))
            conn.execute("UPDATE case_index SET confirmation = 'self_confirmed' "
                         "WHERE case_id = ? AND confirmation = 'unconfirmed'", (r["case_id"],))
            done.append(r["proposal_id"])
    if not done:
        return {"self_confirmed": 0, "sampled": 0}
    picked = rng.sample(done, min(len(done), max(1, round(AUTONOMY_SAMPLE_RATE * len(done)))))
    with conn:
        conn.executemany("UPDATE self_confirmations SET sampled = 1 WHERE proposal_id = ?", [(p,) for p in picked])
    for pid in sorted(picked):
        enqueue(conn, "autonomy_sample", pid, 4, now, "self-confirmed by the agent; check it yourself",
                expire_days=expire_days)
    return {"self_confirmed": len(done), "sampled": len(picked)}


def _new_kinds(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    return [k for k in value if isinstance(k, str)] if isinstance(value, list) else []
