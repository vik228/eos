"""Sitting: the queue of items only the user can decide, expiry, selection and answers."""

from __future__ import annotations

import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .errors import CommsError
from .store import iso

LOW_RANK_SAMPLE_RATE = 0.1
OPEN_PROPOSAL_STATES = ("captured", "ready_for_review", "accepted")
_OPEN_SQL = ",".join(f"'{s}'" for s in OPEN_PROPOSAL_STATES)
RANK_ANSWERS = ("higher", "fine")
SEEN = "seen"


@dataclass(frozen=True)
class PrepReport:
    expired: int = 0
    resolved: int = 0
    enqueued: int = 0
    self_confirmed: int = 0
    sitting_id: int | None = None
    assigned: int = 0

    @property
    def items_touched(self) -> int:
        return self.enqueued + self.expired


def enqueue(conn: sqlite3.Connection, kind: str, subject_id: str, klass: int, now: datetime,
            note: str | None = None, *, expire_days: int = 21) -> bool:
    """Add an item unless an open one exists for (kind, subject_id). Returns True when added."""
    if conn.execute("SELECT 1 FROM sitting_queue WHERE kind = ? AND subject_id = ? AND done_at IS NULL",
                    (kind, subject_id)).fetchone():
        return False
    with conn:
        conn.execute("INSERT INTO sitting_queue(kind, subject_id, priority, klass, created_at, expires_at, note) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (kind, subject_id, klass, klass, iso(now), iso(now + timedelta(days=expire_days)), note))
    return True


def prepare(conn: sqlite3.Connection, cfg: Any, now: datetime, rng: random.Random | None = None) -> PrepReport:
    from . import shadow  # lazy: shadow imports this module

    rng = rng or random.Random()
    expired = _expire(conn, now)
    resolved = _resolve(conn, now)
    # Autonomy runs before the case_confirm fill so a self-confirmed proposal is not queued as a confirm item.
    auto = shadow.apply_autonomy(conn, now, rng, expire_days=cfg.sitting.expire_unlabelled_days)
    enqueued = _fill_case_confirm(conn, cfg, now) + _fill_low_rank(conn, cfg, now, rng)
    _close_finished(conn, now)
    sitting_id, assigned = _open_sitting(conn, cfg, now)
    return PrepReport(expired, resolved, enqueued + auto["sampled"], auto["self_confirmed"], sitting_id, assigned)


def _expire(conn: sqlite3.Connection, now: datetime) -> int:
    with conn:
        cur = conn.execute("UPDATE sitting_queue SET done_at = ?, outcome = 'unlabelled' "
                           "WHERE done_at IS NULL AND expires_at <= ?", (iso(now), iso(now)))
    return cur.rowcount


def _resolve(conn: sqlite3.Connection, now: datetime) -> int:
    with conn:
        cur = conn.execute(
            "UPDATE sitting_queue SET done_at = ?, outcome = 'resolved' WHERE done_at IS NULL "
            "AND kind IN ('case_confirm', 'autonomy_sample') AND NOT EXISTS ("
            f"SELECT 1 FROM case_proposals p WHERE p.proposal_id = sitting_queue.subject_id AND p.state IN ({_OPEN_SQL}))",
            (iso(now),))
    return cur.rowcount


def _fill_case_confirm(conn: sqlite3.Connection, cfg: Any, now: datetime) -> int:
    from .observations import would_complete_pattern

    rows = conn.execute(
        "SELECT p.proposal_id, p.case_id, p.case_kind FROM case_proposals p "
        "JOIN shadow s ON s.proposal_id = p.proposal_id "
        f"WHERE p.state IN ({_OPEN_SQL}) "
        "AND NOT EXISTS (SELECT 1 FROM self_confirmations c WHERE c.proposal_id = p.proposal_id) "
        "ORDER BY p.proposal_id").fetchall()
    added = 0
    for r in rows:
        klass = 1 if would_complete_pattern(conn, r["case_id"]) else 4
        note = f"case {r['case_id']} ({r['case_kind'] or 'unknown'}) is waiting for your confirmation"
        added += enqueue(conn, "case_confirm", r["proposal_id"], klass, now, note,
                         expire_days=cfg.sitting.expire_unlabelled_days)
    return added


def _fill_low_rank(conn: sqlite3.Connection, cfg: Any, now: datetime, rng: random.Random) -> int:
    prev = conn.execute("SELECT MAX(started_at) AS t FROM runs WHERE job = 'sitting_prep' AND status = 'ok'").fetchone()["t"]
    sql = ("SELECT id FROM threads WHERE triaged_at IS NOT NULL AND (lane IS NULL OR stakes_level = 'low')")
    args: tuple = ()
    if prev:
        sql, args = sql + " AND triaged_at > ?", (prev,)
    ids = [r["id"] for r in conn.execute(sql + " ORDER BY id", args)]
    if not ids:
        return 0
    picked = rng.sample(ids, min(len(ids), max(1, round(LOW_RANK_SAMPLE_RATE * len(ids)))))
    return sum(enqueue(conn, "low_rank_sample", tid, 2, now, "should this thread have ranked higher?",
                       expire_days=cfg.sitting.expire_unlabelled_days) for tid in sorted(picked))


def _close_finished(conn: sqlite3.Connection, now: datetime) -> None:
    with conn:
        conn.execute("UPDATE sittings SET closed_at = ? WHERE closed_at IS NULL AND NOT EXISTS ("
                     "SELECT 1 FROM sitting_queue q WHERE q.sitting_id = sittings.id AND q.done_at IS NULL)", (iso(now),))


def _local_day(cfg: Any, now: datetime) -> str:
    return now.astimezone(ZoneInfo(cfg.delivery.timezone)).date().isoformat()


def _open_sitting(conn: sqlite3.Connection, cfg: Any, now: datetime) -> tuple[int | None, int]:
    waiting = conn.execute("SELECT id, created_at FROM sitting_queue WHERE done_at IS NULL AND sitting_id IS NULL "
                           "ORDER BY klass, created_at, id").fetchall()
    if not waiting or conn.execute("SELECT 1 FROM sittings WHERE closed_at IS NULL").fetchone():
        return None, 0
    scfg = cfg.sitting
    oldest = min(r["created_at"] for r in waiting)
    old_enough = oldest <= iso(now - timedelta(days=scfg.max_age_days))
    if len(waiting) < scfg.trigger_items and not old_enough:
        return None, 0
    day = _local_day(cfg, now)
    if conn.execute("SELECT COUNT(*) FROM sittings WHERE local_day = ?", (day,)).fetchone()[0] >= scfg.max_per_day:
        return None, 0
    chosen = [r["id"] for r in waiting[:scfg.max_items]]
    with conn:
        sid = conn.execute("INSERT INTO sittings(opened_at, local_day) VALUES (?,?)", (iso(now), day)).lastrowid
        conn.executemany("UPDATE sitting_queue SET sitting_id = ? WHERE id = ?", [(sid, i) for i in chosen])
    return sid, len(chosen)


def _action(kind: str, subject: str) -> str:
    if kind == "case_confirm":
        return (f"kb review {subject} --decision accepted|rejected, then kb promote {subject} "
                "(at a terminal; this sitting resolves on the next reindex)")
    if kind == "guess_unclear":
        return "answer match or contradict"
    if kind == "low_rank_sample":
        return "label whether it should have ranked higher (answer higher or fine)"
    if kind == "claim_contradiction":
        return ("show the claim and the contradicting case to the user (comms_seed_claims); never pick a side. "
                "Answer seen once the user has read it")
    return "no action here; confirm with kb review/kb promote if you want to check it"


def current(conn: sqlite3.Connection, cfg: Any, now: datetime) -> dict[str, Any]:
    sitting = conn.execute("SELECT id FROM sittings WHERE closed_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    if sitting is None:
        waiting = conn.execute("SELECT COUNT(*) FROM sitting_queue WHERE done_at IS NULL").fetchone()[0]
        return {"sitting_id": None, "items": [], "waiting": waiting,
                "text": f"No sitting is ready. {waiting} items are waiting."}
    rows = conn.execute("SELECT * FROM sitting_queue WHERE sitting_id = ? AND done_at IS NULL "
                        "ORDER BY klass, created_at, id", (sitting["id"],)).fetchall()
    items = [{"id": r["id"], "kind": r["kind"], "subject_id": r["subject_id"], "klass": r["klass"],
              "note": r["note"], "action": _action(r["kind"], r["subject_id"])} for r in rows]
    lines = [f"Sitting {sitting['id']}: {len(items)} items."]
    lines += [f"#{i['id']} {i['kind']} {i['subject_id']} - {i['note'] or ''} -> {i['action']}" for i in items]
    return {"sitting_id": sitting["id"], "items": items, "waiting": len(items), "text": "\n".join(lines)}


def answer(conn: sqlite3.Connection, item_id: int, value: str, now: datetime) -> dict[str, Any]:
    from . import guesses

    item = conn.execute("SELECT * FROM sitting_queue WHERE id = ?", (item_id,)).fetchone()
    if item is None or item["done_at"] is not None:
        raise CommsError(f"sitting item {item_id} is not open", "item_id")
    kind = item["kind"]
    if kind in ("case_confirm", "autonomy_sample"):
        raise CommsError("confirm with kb review/kb promote; the sitting resolves on the next reindex", "item_id")
    if kind == "guess_unclear":
        if value not in ("match", "contradict"):
            raise CommsError("value must be match or contradict", "value")
        guesses.score_guess(conn, int(item["subject_id"]), None, value, "user", now)
    elif kind == "claim_contradiction":
        if value != SEEN:
            raise CommsError("value must be seen; the contradiction itself stays open for the user", "value")
    elif kind == "low_rank_sample":
        if value not in RANK_ANSWERS:
            raise CommsError("value must be higher or fine", "value")
        with conn:
            conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
                         "VALUES ('thread', ?, 'rank', ?, 'explicit', ?)", (item["subject_id"], value, iso(now)))
    with conn:
        conn.execute("UPDATE sitting_queue SET done_at = ?, outcome = ? WHERE id = ?", (iso(now), value, item_id))
    _close_finished(conn, now)
    return {"item_id": item_id, "outcome": value, "text": f"Item {item_id} answered: {value}."}


def ready_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM sitting_queue q JOIN sittings s ON s.id = q.sitting_id "
                       "WHERE s.closed_at IS NULL AND q.done_at IS NULL").fetchone()
    return row[0]
