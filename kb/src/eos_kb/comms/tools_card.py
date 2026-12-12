"""The card write tool: one open card per thread, a live-state line, and the never-store filter."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from .argcheck import config, int_arg, moment, store, text_arg, thread_row
from .errors import CommsError
from .filter import term_hit
from .store import iso

_CARD_STATES = ("open_ask", "waiting_on_other")
_LIVE_PREFIX = "live state:"


def _refresh_error(tid: str, open_id: int) -> CommsError:
    return CommsError(f"thread {tid} already has open card #{open_id}; pass replaces: {open_id} to refresh it",
                      "replaces")


def comms_card_put(profile: str, *, environ: Mapping[str, str] | None = None,
                   conn: sqlite3.Connection | None = None, now: datetime | None = None,
                   thread_id: str = "", run_id: Any = None, body_md: str = "", live_state: str = "",
                   replaces: Any = None, pointers: Any = None) -> dict[str, Any]:
    tid, body = text_arg(thread_id, "thread_id"), text_arg(body_md, "body_md")
    live = text_arg(live_state, "live_state")
    if "\n" in live:
        raise CommsError("live_state must be one line", "live_state")
    filters = config(profile, environ).filters
    for field, value in (("body_md", body), ("live_state", live)):
        hit = term_hit(value, filters)
        if hit is not None:
            raise CommsError(f"{field} contains a {hit} term; rewrite the card without sensitive content", field)
    if isinstance(run_id, str) and run_id.strip().isdigit():
        run_id = int(run_id)
    if isinstance(run_id, bool) or not isinstance(run_id, (int, str)) or run_id in ("", 0):
        raise CommsError("run_id is required (use the run id from the run context)", "run_id")
    if pointers is not None and not isinstance(pointers, (list, dict)):
        raise CommsError("pointers must be a list or an object", "pointers")
    replaces_id = None if replaces is None else int_arg(replaces, "replaces", minimum=1)
    if not any(line.strip().lower().startswith(_LIVE_PREFIX) for line in body.splitlines()):
        body = f"{body.rstrip()}\nLive state: {live}"
    with store(profile, environ, conn) as db, db:
        row = thread_row(db, tid)
        if row["state"] not in _CARD_STATES or row["resolved_at"] is not None:
            raise CommsError("thread is closed; no card", "thread_id")
        open_card = db.execute("SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (tid,)).fetchone()
        if open_card is not None and replaces_id != open_card["id"]:
            raise _refresh_error(tid, open_card["id"])
        if open_card is None and replaces_id is not None:
            raise CommsError(f"card #{replaces_id} is not an open card of thread {tid}", "replaces")
        if open_card is not None:
            db.execute("UPDATE cards SET status = 'superseded' WHERE id = ?", (open_card["id"],))
        try:
            cur = db.execute(
                "INSERT INTO cards(thread_id, run_id, created_at, body_md, pointers_json, status) "
                "VALUES (?,?,?,?,?, 'open')",
                (tid, run_id, iso(moment(now)), body, json.dumps(pointers if pointers is not None else [])))
        except sqlite3.IntegrityError as exc:  # the one-open-card index
            raise CommsError(f"thread {tid} already has an open card; pass replaces with its id", "replaces") from exc
    return {"text": f"Card #{cur.lastrowid} saved for thread {tid}.", "card_id": cur.lastrowid, "run_id": run_id}
