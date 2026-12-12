"""comms_link_put: record that two threads are one matter, maybe one matter, or not linked.

Local store only. Nothing is sent. A same_matter link closes the secondary's open card as merged into
the primary's open card, so one matter has one card.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Mapping

from .argcheck import choice_arg, config, moment, store, text_arg, thread_row
from .errors import CommsError
from .links import KINDS, check_key, drop_pair, is_live, secondaries_of
from .store import iso
from .tools_card import check_watched


def _same_matter(db: sqlite3.Connection, sec: dict[str, Any], pri: dict[str, Any], key: str,
                 run_id: str | None, at: str) -> dict[str, Any]:
    sid, pid = sec["id"], pri["id"]
    if pri["matter_id"]:
        raise CommsError(f"thread {pid} is itself part of the matter of {pri['matter_id']}; link {sid} to "
                         f"{pri['matter_id']} instead", "other_id")
    if sec["matter_id"] and sec["matter_id"] != pid:
        raise CommsError(f"thread {sid} is already part of the matter of {sec['matter_id']}; "
                         "remove that link first (kind none)", "thread_id")
    if secondaries_of(db, sid):
        raise CommsError(f"thread {sid} is the primary of {', '.join(secondaries_of(db, sid))}; "
                         "it cannot become a secondary", "thread_id")
    if not is_live(pri):
        raise CommsError(f"primary {pid} is closed; read the secondary {sid} on its own", "other_id")
    drop_pair(db, sid, pid)
    db.execute("INSERT INTO thread_links(thread_id, other_id, kind, key, created_at, run_id) "
               "VALUES (?,?,?,?,?,?)", (sid, pid, "same_matter", key, at, run_id))
    db.execute("UPDATE threads SET matter_id = ? WHERE id = ?", (pid, sid))
    closed = db.execute("SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (sid,)).fetchone()
    merged_into = None
    if closed is not None:
        target = db.execute("SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (pid,)).fetchone()
        merged_into = target["id"] if target is not None else None
        db.execute("UPDATE cards SET status = 'merged', merged_into = ? WHERE id = ?",
                   (merged_into, closed["id"]))
    return {"closed_card_id": closed["id"] if closed else None, "merged_into": merged_into}


def comms_link_put(profile: str, *, environ: Mapping[str, str] | None = None,
                   conn: sqlite3.Connection | None = None, now: datetime | None = None,
                   thread_id: str = "", other_id: str = "", kind: str = "", key: Any = None,
                   run_id: Any = None) -> dict[str, Any]:
    tid, oid = text_arg(thread_id, "thread_id").strip(), text_arg(other_id, "other_id").strip()
    kind = choice_arg(kind, "kind", KINDS)
    run = None if run_id is None else str(run_id)
    if tid == oid:
        raise CommsError("a thread cannot be linked to itself", "other_id")
    link_key = (check_key(key, required=kind == "same_matter", filters=config(profile, environ).filters)
                if kind != "none" else None)
    at = iso(moment(now))
    with store(profile, environ, conn) as db, db:
        a, b = thread_row(db, tid), thread_row(db, oid)
        if kind != "none":
            watch_cfg = config(profile, environ)
            for row in (a, b):
                check_watched(db, watch_cfg, row["id"], row["conversation_id"])
        if kind == "none":
            drop_pair(db, tid, oid)
            db.execute("UPDATE threads SET matter_id = NULL WHERE id = ? AND matter_id = ?", (tid, oid))
            db.execute("UPDATE threads SET matter_id = NULL WHERE id = ? AND matter_id = ?", (oid, tid))
            return {"text": f"Link between {tid} and {oid} removed. A card already merged stays closed.",
                    "kind": "none", "closed_card_id": None}
        pair = db.execute("SELECT kind, key FROM thread_links WHERE (thread_id = ? AND other_id = ?) "
                          "OR (thread_id = ? AND other_id = ?)", (tid, oid, oid, tid)).fetchone()
        if kind == "same_matter":
            if a["matter_id"] == oid and pair is not None and pair["kind"] == "same_matter":
                return {"text": f"Thread {tid} is already linked to {oid} (same matter).", "kind": kind,
                        "closed_card_id": None, "merged_into": None}
            res = _same_matter(db, a, b, link_key or "", run, at)
            tail = (f" Card #{res['closed_card_id']} closed as merged"
                    + (f" into card #{res['merged_into']}." if res["merged_into"] else "."))
            text = f"Thread {tid} is now part of the matter of {oid}.{tail if res['closed_card_id'] else ''}"
            return {"text": text, "kind": kind, **res}
        if pair is not None and pair["kind"] == "same_matter":
            raise CommsError(f"threads {tid} and {oid} are already linked as the same matter", "kind")
        first, second = sorted((tid, oid))
        drop_pair(db, tid, oid)
        db.execute("INSERT INTO thread_links(thread_id, other_id, kind, key, created_at, run_id) "
                   "VALUES (?,?,?,?,?,?)", (first, second, "maybe_same", link_key, at, run))
    return {"text": f"Threads {tid} and {oid} marked as maybe the same matter. Both keep their own card; "
                    "each card needs a remark naming the other.", "kind": kind, "closed_card_id": None}
