"""Read-only comms tools. None of them change the store or send anything."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from . import sitting
from .argcheck import bool_arg, choice_arg, config, int_arg, moment, store
from .errors import CommsError
from .lanes import LANES, STATES
from .links import HIDDEN_SECONDARY_SQL, links_for
from .pending import item_line, ranked_by_lane
from .shared_due import match_due
from .store import iso
from .tools_card import CARD_FORMAT_VERSION, unwatched_conversation_ids


def _guesses_for(db: sqlite3.Connection, thread_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Each thread's stored guesses, oldest first. A guess is a prediction, never a decision."""
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in thread_ids}
    for t in thread_ids:
        for g in db.execute("SELECT * FROM guesses WHERE thread_id = ? ORDER BY id", (t,)):
            out[t].append({"id": g["id"], "predicted_call": g["predicted_call"],
                           "backing_cases": json.loads(g["backing_cases_json"] or "[]"),
                           "confidence": g["confidence"], "score": g["score"], "scored_by": g["scored_by"],
                           "unscored": g["score"] is None})
    return out


def _guess_lines(guesses: list[dict[str, Any]]) -> list[str]:
    return [f"  guess #{g['id']} (guess, not a decision): {g['predicted_call']} - backing "
            f"{', '.join(g['backing_cases']) or 'none'}, confidence {g['confidence']}, "
            + ("UNSCORED" if g["unscored"] else f"scored {g['score']} by {g['scored_by']}") for g in guesses]


def comms_pending(profile: str, *, environ: Mapping[str, str] | None = None,
                  conn: sqlite3.Connection | None = None, now: datetime | None = None,
                  lane: str | None = None, limit: int = 20) -> dict[str, Any]:
    lane = choice_arg(lane, "lane", LANES, optional=True)
    limit = int_arg(limit, "limit", minimum=1, maximum=200)
    at = moment(now)
    with store(profile, environ, conn) as db:
        grouped = ranked_by_lane(db, lane)
    lines: list[str] = []
    items: dict[str, list[dict[str, Any]]] = {}
    for name, rows in grouped.items():
        items[name] = rows[:limit]
        lines += [item_line(r, at, ids=True) for r in rows[:limit]]
    total = sum(len(v) for v in grouped.values())
    head = f"{total} pending." if total else "Nothing pending."
    return {"text": "\n".join([head, *lines]), "lanes": items, "total": total}


def comms_card(profile: str, *, environ: Mapping[str, str] | None = None,
               conn: sqlite3.Connection | None = None, now: datetime | None = None,
               id: int = 0) -> dict[str, Any]:
    card_id = int_arg(id, "id", minimum=1)
    with store(profile, environ, conn) as db:
        row = db.execute(
            "SELECT c.*, t.permalink, t.lane, t.state, t.title, t.author, t.conflicts_with, r.agent_run_id "
            "FROM cards c LEFT JOIN threads t ON t.id = c.thread_id "
            "LEFT JOIN runs r ON r.id = c.run_id WHERE c.id = ?", (card_id,)).fetchone()
        if row is None:
            raise CommsError(f"unknown card: {card_id}", "id")
        card = dict(row)
        guess_list = _guesses_for(db, [card["thread_id"]])[card["thread_id"]]
        card["links"] = links_for(db, card["thread_id"])
    meta = (f"Card #{card_id} - thread {card['thread_id']} - status {card['status']} - "
            f"run {card['run_id']}" + (f" - agent run {card['agent_run_id']}" if card["agent_run_id"] else ""))
    text = "\n".join([meta, "", card["body_md"] or "(card text expired)", *_guess_lines(guess_list)])
    return {"text": text, "card": card, "guesses": guess_list, "links": card["links"],
            "run_id": card["run_id"], "agent_run_id": card["agent_run_id"]}


def comms_sitting(profile: str, *, environ: Mapping[str, str] | None = None,
                  conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The open sitting: its undone items in order with what to do for each. Answers are written elsewhere."""
    cfg, at = config(profile, environ), moment(now)
    with store(profile, environ, conn) as db:
        current = sitting.current(db, cfg, at)
        queue = [dict(r) for r in db.execute(
            "SELECT * FROM sitting_queue WHERE done_at IS NULL AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY priority DESC, klass, created_at, id", (iso(at),))]
    return {"text": current["text"], "items": queue, "sitting": current}


def _today_start(zone: str, now: datetime) -> str:
    local = now.astimezone(ZoneInfo(zone))
    return iso(local.replace(hour=0, minute=0, second=0, microsecond=0))


def comms_status(profile: str, *, environ: Mapping[str, str] | None = None,
                 conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    cfg = config(profile, environ)
    since = _today_start(cfg.delivery.timezone, moment(now))
    with store(profile, environ, conn) as db:
        last = [dict(r) for r in db.execute(
            "SELECT r.* FROM runs r JOIN (SELECT job, MAX(id) AS mid FROM runs GROUP BY job) m "
            "ON r.id = m.mid ORDER BY r.job")]
        used = {r["harness"]: r["n"] for r in db.execute(
            "SELECT harness, COUNT(*) AS n FROM runs WHERE started_at >= ? "
            "AND COALESCE(status, '') NOT LIKE 'skipped%' "
            "AND COALESCE(status, '') NOT IN ('not_built', 'source_unavailable') GROUP BY harness", (since,))}
        cross = match_due(db, cfg, moment(now))
    caps = {h: {"used": used.get(h, 0), "cap": cap} for h, cap in cfg.harness.daily_caps.items()}
    for harness, n in used.items():
        caps.setdefault(harness, {"used": n, "cap": None})
    lines = [f"- {r['job']}: {r['status'] or r['exit']} at {r['started_at']} ({r['harness']})"
             + (f": {r['note']}" if r["status"] in ("partial", "failed", "violated", "timeout", "skipped_offline", "source_unavailable")
                and r["note"] else "") for r in last]
    lines += [f"- cap {h}: {v['used']}/{v['cap'] if v['cap'] is not None else 'none'}" for h, v in caps.items()]
    lines.append(f"- cross-side match: {'DUE - run `kb shared match` at a terminal' if cross['due'] else 'not due'} "
                 f"({cross['reason']})")
    return {"text": "\n".join(["Last run per job and caps used today.", *lines]), "last_runs": last, "caps": caps,
            "cross_side_match": cross}


def comms_threads(profile: str, *, environ: Mapping[str, str] | None = None,
                  conn: sqlite3.Connection | None = None, now: datetime | None = None,
                  state: str | None = None, lane: str | None = None,
                  untriaged: bool = False, needs_card: bool = False, limit: int = 50) -> dict[str, Any]:
    state = choice_arg(state, "state", STATES, optional=True)
    lane = choice_arg(lane, "lane", LANES, optional=True)
    untriaged = bool_arg(untriaged, "untriaged")
    needs_card = bool_arg(needs_card, "needs_card")
    limit = int_arg(limit, "limit", minimum=1, maximum=500)
    where, params = ["1=1"], []
    for column, value in (("state", state), ("lane", lane)):
        if value:
            where.append(f"{column} = ?")
            params.append(value)
    if untriaged:
        where.append("triaged_at IS NULL")
    refresh_limit = 0
    if needs_card:
        where.append("lane IS NOT NULL AND state NOT IN ('closed', 'answered', 'info') AND resolved_at IS NULL "
                     f"AND NOT {HIDDEN_SECONDARY_SQL}")
        cfg = config(profile, environ)
        refresh_limit = cfg.card.refresh_max_per_run
    order = "ORDER BY COALESCE(threads.created_at, threads.last_activity_at), threads.id LIMIT ?"
    unwatched: list[dict[str, Any]] = []
    with store(profile, environ, conn) as db:
        if needs_card:
            # A thread of an unwatched conversation can never get a card: keep it out of the queue and the
            # refresh budget, and list it apart so the card skill can report it (it is not closed here).
            skip = unwatched_conversation_ids(db, cfg)
            if skip:
                marks = ",".join("?" * len(skip))
                unwatched = [dict(r) for r in db.execute(
                    f"SELECT id, conversation_id, state, lane, title, permalink FROM threads WHERE "
                    f"{' AND '.join(where)} AND conversation_id IN ({marks}) {order}", (*params, *skip, limit))]
                where.append(f"threads.conversation_id NOT IN ({marks})")
                params.extend(skip)
        if not needs_card:
            rows = [dict(r) for r in db.execute(
                f"SELECT * FROM threads WHERE {' AND '.join(where)} {order}", (*params, limit))]
        else:
            # New cards first. Then open cards that are stale (an old format, or the thread moved on since the
            # card), oldest card first, at most card.refresh_max_per_run per run.
            rows = [dict(r) for r in db.execute(
                f"SELECT threads.*, NULL AS refresh_card_id FROM threads WHERE {' AND '.join(where)} AND NOT EXISTS "
                f"(SELECT 1 FROM cards c WHERE c.thread_id = threads.id AND c.status = 'open') {order}",
                (*params, limit))]
            room = min(refresh_limit, limit - len(rows))
            if room > 0:
                rows += [dict(r) for r in db.execute(
                    f"SELECT threads.*, c.id AS refresh_card_id FROM threads JOIN cards c ON c.thread_id = threads.id "
                    f"AND c.status = 'open' WHERE {' AND '.join(where)} AND (c.format_version IS NULL "
                    f"OR c.format_version < ? OR threads.last_activity_at > c.created_at) "
                    f"ORDER BY c.created_at, c.id LIMIT ?", (*params, CARD_FORMAT_VERSION, room))]
        by_thread = _guesses_for(db, [r["id"] for r in rows])
        for r in rows:
            r["links"] = links_for(db, r["id"])
    blocks = []
    for r in rows:
        r["guesses"] = by_thread[r["id"]]
        head = (f"- {r['id']} [{r['state']}/{r['lane'] or 'no lane'}] {r['title'] or ''} "
                f"({r['author'] or 'unknown'}) conversation {r['conversation_id']} {r['permalink']}")
        if r["matter_id"]:
            head += f" [part of the matter of {r['matter_id']}]"
        if r.get("refresh_card_id"):
            head += f" [refresh: rewrite open card #{r['refresh_card_id']} with replaces]"
        if r["waiting_trigger"]:
            head += f" [waiting trigger: {r['waiting_trigger']}]"
        head += "".join(f" [{k['kind']}: {k['other_id']}]" for k in r["links"])
        blocks.append(head + (f"\n  text: {r['text']}" if r["text"] else "\n  text: (none stored)"))
        blocks.extend(_guess_lines(r["guesses"]))
    if unwatched:
        blocks.append(f"{len(unwatched)} open thread(s) in unwatched conversations, not carded: "
                      + ", ".join(u["id"] for u in unwatched))
    out: dict[str, Any] = {"text": "\n".join([f"{len(rows)} threads.", *blocks]), "threads": rows}
    if needs_card:
        out["unwatched_open"] = unwatched
    return out


def comms_conversations(profile: str, *, environ: Mapping[str, str] | None = None,
                        conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    with store(profile, environ, conn) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM conversations ORDER BY source, name, id")]
    lines = [f"- {r['id']} {r['source']}/{r['name']} ({r['kind']}, {r['watch_state']}) cursor: {r['cursor'] or 'none'}"
             for r in rows]
    return {"text": "\n".join([f"{len(rows)} conversations.", *lines]), "conversations": rows}


def comms_labels(profile: str, *, environ: Mapping[str, str] | None = None,
                 conn: sqlite3.Connection | None = None, now: datetime | None = None,
                 last: int = 10) -> dict[str, Any]:
    last = int_arg(last, "last", minimum=1, maximum=500)
    with store(profile, environ, conn) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM labels ORDER BY id DESC LIMIT ?", (last,))]
    blocks = [f"- #{r['id']} {r['source']}/{r['kind']} on {r['subject_kind']} {r['subject_id']}\n{r['value']}"
              for r in rows]
    return {"text": "\n".join([f"{len(rows)} labels, newest first.", *blocks]), "labels": rows}
