"""Batch and urgent message text, and the notification rows that record what was posted."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from . import sitting
from .argcheck import choice_arg, config, list_arg, moment, store, text_arg
from .config import CommsConfig
from .errors import CommsError
from .lanes import LANES
from .pending import item_line, ranked_by_lane
from .shared_due import match_due
from .store import iso

KINDS = ("batch", "urgent")
MATCH_DUE_LINE = "Cross-side match ready: run `kb shared match` at a terminal."


def _norm(text: str) -> str:
    return " ".join(text.split())


def _guess_calls(conn: sqlite3.Connection) -> list[str]:
    calls = {_norm(r["predicted_call"] or "") for r in conn.execute("SELECT predicted_call FROM guesses")}
    return sorted((c for c in calls if c), key=len, reverse=True)


def _call_pattern(call: str) -> re.Pattern[str]:
    """Case-insensitive, whitespace-flexible match of a call, bounded by word boundaries on word edges."""
    body = r"\s+".join(re.escape(part) for part in call.split())
    head = r"\b" if re.match(r"\w", call) else ""
    tail = r"\b" if re.search(r"\w$", call) else ""
    return re.compile(head + body + tail, re.IGNORECASE)


def guess_hit(conn: sqlite3.Connection, text: str) -> str | None:
    """The first stored predicted_call found in text (case-insensitive, whitespace-normalised, whole words)."""
    for call in _guess_calls(conn):
        if _call_pattern(call).search(text or ""):
            return call
    return None


def scrub_guesses(conn: sqlite3.Connection, text: str) -> str:
    """A guess never appears in a posted message: any stored guess text is replaced."""
    for call in _guess_calls(conn):
        text = _call_pattern(call).sub("[withheld]", text)
    return text


def batch_message(conn: sqlite3.Connection, cfg: CommsConfig, *, now: datetime) -> tuple[str | None, list[str]]:
    grouped = ranked_by_lane(conn)
    total = sum(len(rows) for rows in grouped.values())
    ready = sitting.ready_count(conn)
    if total == 0 and ready == 0:
        return None, []
    ready_line = [f"sitting ready: {ready} items"] if ready > 0 else []
    if total == 0:
        return scrub_guesses(conn, "\n".join(ready_line)), ["sitting"]
    n = {lane: len(grouped[lane]) for lane in LANES}
    head = f"{total} pending. Asks: {n['asks']}. Decisions: {n['decisions']}. Waiting on others: {n['waiting']}."
    lines = [item_line(row, now) for lane in LANES for row in grouped[lane]]
    ids = [str(row["card_id"]) for lane in LANES for row in grouped[lane]]
    # The due line rides on a batch with pending items only. A sitting-only or empty batch does not carry
    # it; the signal is still in comms_status.
    if match_due(conn, cfg, now)["due"]:
        lines.append(MATCH_DUE_LINE)
    return scrub_guesses(conn, "\n".join([head, *lines, *ready_line])), ids


def _announced(conn: sqlite3.Connection) -> set[str]:
    seen: set[str] = set()
    for row in conn.execute("SELECT item_ids_json FROM notifications WHERE kind = 'urgent'"):
        seen.update(str(i) for i in json.loads(row["item_ids_json"] or "[]"))
    return seen


def _label(r: sqlite3.Row) -> str:
    """Card title, else thread title, else a non-id fallback. Never a bare thread id."""
    return (r["card_title"] or r["title"]
            or f"untitled thread in {r['conversation_name'] or r['conversation_id'] or 'unknown'}")


def urgent_messages(conn: sqlite3.Connection, cfg: CommsConfig, *, now: datetime) -> list[tuple[str, str]]:
    seen = _announced(conn)
    rows = conn.execute(
        "SELECT t.id, t.title, t.author, t.permalink, t.conversation_id, "
        "(SELECT name FROM conversations WHERE id = t.conversation_id) AS conversation_name, "
        "(SELECT title FROM cards WHERE thread_id = t.id AND status = 'open' ORDER BY id DESC LIMIT 1) AS card_title "
        "FROM threads t WHERE t.urgent = 1 AND t.state != 'closed' "
        "AND t.resolved_at IS NULL ORDER BY COALESCE(t.created_at, t.last_activity_at), t.id")
    return [(r["id"], scrub_guesses(conn, f"Urgent: {_label(r)} ({r['author'] or 'unknown'}) {r['permalink']}"))
            for r in rows if r["id"] not in seen]


def record_notification(conn: sqlite3.Connection, kind: str, item_ids: list[str], channel: str,
                        body: str, *, now: datetime) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO notifications(kind, sent_at, item_ids_json, channel, body) VALUES (?,?,?,?,?)",
            (kind, iso(now), json.dumps([str(i) for i in item_ids]), channel, body))
    return int(cur.lastrowid)


def comms_batch_preview(profile: str, *, environ: Mapping[str, str] | None = None,
                        conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    cfg, at = config(profile, environ), moment(now)
    with store(profile, environ, conn) as db:
        message, ids = batch_message(db, cfg, now=at)
    if message is None:
        return {"text": "Nothing pending. Post nothing and record nothing.", "message": None, "card_ids": []}
    text = (f"Card ids: {', '.join(ids)}\nPost exactly the message in the block below, unchanged, "
            f"to the self channel only.\n```\n{message}\n```")
    return {"text": text, "message": message, "card_ids": ids, "channel": cfg.self_channel}


def comms_notification_record(profile: str, *, environ: Mapping[str, str] | None = None,
                              conn: sqlite3.Connection | None = None, now: datetime | None = None,
                              kind: str = "", item_ids: Any = None, channel: str = "",
                              body: str = "") -> dict[str, Any]:
    kind = choice_arg(kind, "kind", KINDS)
    ids = list_arg(item_ids if item_ids is not None else [], "item_ids")
    channel, body = text_arg(channel, "channel"), text_arg(body, "body")
    if not ids:
        raise CommsError("item_ids must not be empty; an empty batch is never posted", "item_ids")
    cfg = config(profile, environ)
    if channel != cfg.self_channel:
        raise CommsError("channel must be the self channel; nothing is ever posted anywhere else", "channel")
    with store(profile, environ, conn) as db:
        if guess_hit(db, body):
            raise CommsError("the body contains a stored guess; a guess never enters a posted message", "body")
        nid = record_notification(db, kind, ids, channel, body, now=moment(now))
    return {"text": f"Notification #{nid} recorded ({kind}, {len(ids)} item(s)).", "notification_id": nid}


def comms_urgent_preview(profile: str, *, environ: Mapping[str, str] | None = None,
                         conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    cfg, at = config(profile, environ), moment(now)
    with store(profile, environ, conn) as db:
        pairs = urgent_messages(db, cfg, now=at)
    if not pairs:
        return {"text": "No urgent thread to announce. Post nothing.", "messages": [], "thread_ids": []}
    lines = [f"{tid}: {message}" for tid, message in pairs]
    text = (f"{len(pairs)} urgent thread(s) to announce. Post each message (the text after the thread id) "
            f"to the self channel only, one short message each, then call comms_notification_record "
            f"with kind urgent.\n" + "\n".join(lines))
    return {"text": text, "messages": [{"thread_id": t, "message": m} for t, m in pairs],
            "thread_ids": [t for t, _ in pairs], "channel": cfg.self_channel}
