"""Write tools for jobs and chat. They only change the local store and never send a message."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .argcheck import (bool_arg, choice_arg, config, int_arg, list_arg, moment, store, text_arg, thread_row)
from .decisions_lane import check_conflicts_with
from .errors import CommsError
from .guesses import prepare_guess
from .filter import apply_filter, parse_parts, term_hit
from .config import normalize_kind, on_watch_list
from .lanes import LANES, REPLY_BY, STATES, apply_handed_over, apply_reply, new_ask_in
from .thread_identity import normalize_ts, orphan_fold_target, permalink_root, resolve_thread_id
from .thread_merge import fold_orphan
from .tools_card import check_watched, comms_card_put  # noqa: F401  (re-exported for eos_kb.comms.tools)
from .store import iso

_UNSET: Any = object()  # lane not given, as opposed to lane=None
OUTCOMES = ("replied", "done", "dismissed", "not_mine")
STAKES = ("low", "medium", "high")


def _stamp(value: object, key: str) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise CommsError(f"{key} must be an ISO-8601 time", key) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return iso(parsed)


def _self_id(self_channel: str) -> str:
    return self_channel.strip().lstrip("#")


def comms_conversation_upsert(profile: str, *, environ: Mapping[str, str] | None = None,
                              conn: sqlite3.Connection | None = None, now: datetime | None = None,
                              id: str = "", source: str = "", name: str = "", kind: str = "",
                              watch_state: str = "watched") -> dict[str, Any]:
    cid, name = text_arg(id, "id"), text_arg(name, "name")
    kind, watch_state = text_arg(kind, "kind"), text_arg(watch_state, "watch_state")
    cfg = config(profile, environ)
    if text_arg(source, "source") not in cfg.sources:
        raise CommsError(f"source must be one of: {', '.join(cfg.sources)}", "source")
    is_self = cid == _self_id(cfg.self_channel)
    if is_self:
        watch_state = "excluded"
    with store(profile, environ, conn) as db, db:
        old = db.execute("SELECT kind FROM conversations WHERE id = ?", (cid,)).fetchone()
        exists = old is not None
        if not (exists and old["kind"] == kind):  # a stored row keeps the kind it already has
            try:
                kind = normalize_kind(kind)
            except ValueError as exc:
                raise CommsError(str(exc), "kind") from exc
        if kind == "dm" and not is_self and not exists and re.match(r"^C[A-Z0-9]{6,}$", cid):
            raise CommsError(f"{cid} is a channel id (C...), not a direct message (D...); use kind channel", "kind")
        if not is_self and not exists and not on_watch_list(cfg.sources[source], cid, name, kind):
            raise CommsError(f"conversation {cid} is not on the watch list of source {source}; it is not saved. "
                             "A forward from it is named by permalink in the card body only", "id")
        # A name never marks a row excluded, and an existing row keeps its watch_state
        # unless it is the configured self channel id.
        update_state = ", watch_state=excluded.watch_state" if is_self else ""
        db.execute(
            "INSERT INTO conversations(id, source, name, kind, watch_state) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET source=excluded.source, name=excluded.name, "
            "kind=excluded.kind" + update_state, (cid, source, name, kind, watch_state))
    if is_self:
        return {"text": f"Conversation {cid} saved as excluded: it is the self channel, never read.",
                "id": cid, "excluded": True}
    return {"text": f"Conversation {cid} saved.", "id": cid}


def comms_cursor_put(profile: str, *, environ: Mapping[str, str] | None = None,
                     conn: sqlite3.Connection | None = None, now: datetime | None = None,
                     conversation_id: str = "", cursor: str = "") -> dict[str, Any]:
    cid, cursor = text_arg(conversation_id, "conversation_id"), text_arg(cursor, "cursor")
    with store(profile, environ, conn) as db, db:
        done = db.execute("UPDATE conversations SET cursor = ?, last_synced_at = ? WHERE id = ?",
                          (cursor, iso(moment(now)), cid))
        if done.rowcount == 0:
            raise CommsError(f"unknown conversation: {cid}", "conversation_id")
    return {"text": f"Cursor saved for {cid}.", "conversation_id": cid}


SKIP_REASON_MAX = 200


def comms_sync_skip(profile: str, *, environ: Mapping[str, str] | None = None,
                    conn: sqlite3.Connection | None = None, now: datetime | None = None,
                    run_id: Any = None, conversation_id: str = "", reason: str = "") -> dict[str, Any]:
    """Record why a sync run did not read a watched conversation (for example channel_not_found)."""
    cid, why = text_arg(conversation_id, "conversation_id"), text_arg(reason, "reason")
    run = int_arg(int(run_id) if isinstance(run_id, str) and run_id.strip().isdigit() else run_id,
                  "run_id", minimum=1)
    if len(why) > SKIP_REASON_MAX:
        raise CommsError(f"reason must be at most {SKIP_REASON_MAX} characters", "reason")
    hit = term_hit(why, config(profile, environ).filters)
    if hit is not None:
        raise CommsError(f"reason contains a {hit} term; give a short technical reason", "reason")
    with store(profile, environ, conn) as db, db:
        db.execute("INSERT INTO sync_skips(run_id, conversation_id, reason, created_at) VALUES (?,?,?,?)",
                   (run, cid, why, iso(moment(now))))
    return {"text": f"Skip recorded for {cid}: {why}.", "conversation_id": cid, "run_id": run}


def _is_self_channel(db: sqlite3.Connection, cid: str, self_channel: str) -> bool:
    row = db.execute("SELECT watch_state FROM conversations WHERE id = ?", (cid,)).fetchone()
    return cid == _self_id(self_channel) or (row is not None and row["watch_state"] == "excluded")


_OPEN_STATES = ("open_ask", "waiting_on_other", "answered")


def _reopen_guard(old: Any, base: str, activity: str | None, *, explicit_state: str | None,
                  reply_by: str | None) -> tuple[str, bool, bool]:
    """Returns (state, reopened, kept_closed).

    A closed or resolved thread reopens only when a message newer than the close arrives, the call passes an
    explicit state open_ask or waiting_on_other, and the reply is from the asker or the user.
    """
    if old is None or base not in _OPEN_STATES:
        return base, False, False
    closed = old["state"] == "closed" or old["resolved_at"] is not None
    if not closed:
        return base, False, False
    marks = [m for m in (old["last_activity_at"], old["resolved_at"]) if m]
    if (activity is not None and all(activity > m for m in marks)
            and explicit_state in ("open_ask", "waiting_on_other") and reply_by in ("asker", "user")):
        return base, True, False
    return old["state"], False, True


_REF_PERMALINK = re.compile(r"/archives/([A-Za-z0-9]+)/p(\d{16})(?:$|[/?#])")
_REF_TS = re.compile(r"\d{9,}\.\d+")


def _ts_key(ts: str) -> tuple[int, int]:
    sec, _, frac = normalize_ts(ts).partition(".")
    return int(sec), int(frac.ljust(6, "0")[:6] or 0)


def _ref_message(ref: str) -> tuple[str | None, str]:
    """(conversation id or None, message ts) of a permalink, '<conv>:<ts>' or a bare ts; refuses anything else."""
    match = _REF_PERMALINK.search(ref) if ref.startswith(("http://", "https://", "<http")) else None
    if match is not None:
        return match.group(1), normalize_ts(match.group(2))
    conv, sep, ts = ref.rpartition(":")
    conv, ts = (conv, normalize_ts(ts)) if sep else (None, normalize_ts(ref))
    if not _REF_TS.fullmatch(ts) or (sep and not conv):
        raise CommsError("fulfils_user_request must be the ts, '<conversation>:<ts>' or permalink of the user's "
                         "own earlier message", "fulfils_user_request")
    return conv, ts


def _fulfils_ref(value: object, parts: Any, reply_text: str | None, *, reply_by: str | None,
                 others: tuple[str | None, ...]) -> tuple[str, str | None, str] | None:
    """(ref, conversation id, message ts) of the user's earlier message this message fulfils, or None.

    Agent-only and strict: refuses when unsure. The stored-state checks run later, in `_check_fulfils_state`.
    """
    ref = text_arg(value, "fulfils_user_request", required=False)
    if ref is None:
        return None
    ref = ref.strip()
    conv, ts = _ref_message(ref)
    if reply_by == "user" or any(others):
        raise CommsError("fulfils_user_request cannot be combined with a user reply, a handover or a commitment",
                         "fulfils_user_request")
    if any(new_ask_in(p.text) for p in parts) or new_ask_in(reply_text or ""):
        raise CommsError("the message may also ask the user something (a question mark, 'your', 'you', 'please', "
                         "'need', 'approve', 'review' and similar words, other than a closing 'please check'); "
                         "save it without fulfils_user_request so the ask is kept", "fulfils_user_request")
    return ref, conv, ts


def _check_fulfils_state(db: sqlite3.Connection, fulfils: tuple[str, str | None, str], *, tid: str, cid: str,
                         root_ts: str, activity: str | None, old: Any) -> None:
    """Only the user's own waiting request can be closed this way, never a thread with an open card."""
    ref, conv, ts = fulfils
    key = "fulfils_user_request"
    if old is not None and (old["state"] != "waiting_on_other" or old["waiting_trigger"]):
        raise CommsError(f"fulfils_user_request only closes a request the user is waiting on (state "
                         f"waiting_on_other, no waiting trigger); thread {tid} is {old['state']}", key)
    if conv is not None and conv != cid:
        raise CommsError(f"fulfils_user_request {ref} is in conversation {conv}, not {cid}", key)
    if activity is not None:
        limit = _ts_key(f"{int(datetime.fromisoformat(activity.replace('Z', '+00:00')).timestamp())}.999999")
    else:
        limit = _ts_key(root_ts)
    if _ts_key(ts) > limit:
        raise CommsError("fulfils_user_request must point to a message that is not newer than the one saved", key)
    card = db.execute("SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (tid,)).fetchone()
    if card is not None:
        raise CommsError(f"thread {tid} has open card #{card['id']}; close it with comms_resolve, not "
                         "fulfils_user_request", key)


def comms_thread_upsert(profile: str, *, environ: Mapping[str, str] | None = None,
                        conn: sqlite3.Connection | None = None, now: datetime | None = None,
                        id: str | None = None, conversation_id: str = "", root_ts: str = "", permalink: str = "",
                        parts: Any = None, state: str | None = None, author: str | None = None,
                        title: str | None = None, last_activity_at: str | None = None,
                        user_reply: str | None = None, reply_by: str | None = None,
                        reply_text: str | None = None, handover_to: str | None = None,
                        handed_over_to: str | None = None, commitment: str | None = None,
                        waiting_trigger: str | None = None, owner: str | None = None,
                        fulfils_user_request: str | None = None) -> dict[str, Any]:
    cid = text_arg(conversation_id, "conversation_id")
    root_ts, permalink = text_arg(root_ts, "root_ts"), text_arg(permalink, "permalink")
    given_id = text_arg(id, "id", required=False) if id else None
    merged_from: list[str] = []
    pending_fold: tuple[str, CommsError] | None = None
    try:
        tid = resolve_thread_id(conversation_id=cid, root_ts=root_ts, permalink=permalink or None, given_id=given_id)
    except CommsError as exc:
        target = orphan_fold_target(cid, root_ts, permalink) if exc.key == "root_ts" else None
        if target is None:
            raise
        orphan, tid = target
        pending_fold = (orphan, exc)
    state = choice_arg(state, "state", STATES, optional=True)
    author, title = text_arg(author, "author", required=False), text_arg(title, "title", required=False)
    user_reply = text_arg(user_reply, "user_reply", required=False)
    reply_by = choice_arg(reply_by, "reply_by", REPLY_BY, optional=True)
    reply_text = text_arg(reply_text, "reply_text", required=False)
    handover_to = text_arg(handover_to, "handover_to", required=False)
    handed_over_to = text_arg(handed_over_to, "handed_over_to", required=False)
    commitment = text_arg(commitment, "commitment", required=False)
    waiting_trigger = text_arg(waiting_trigger, "waiting_trigger", required=False)
    owner = text_arg(owner, "owner", required=False)
    if commitment and not waiting_trigger:
        raise CommsError("waiting_trigger is required with commitment: one line on what makes it your turn",
                         "waiting_trigger")
    if waiting_trigger and not commitment:
        raise CommsError("waiting_trigger is only for a commitment; pass commitment too", "waiting_trigger")
    if user_reply:
        reply_by, reply_text = reply_by or "user", reply_text or user_reply
    if reply_by == "asker" and not reply_text:
        raise CommsError("reply_text is required with reply_by asker", "reply_text")
    activity = _stamp(last_activity_at, "last_activity_at")
    cfg, at = config(profile, environ), moment(now)
    parsed = parse_parts(parts)
    fulfils = _fulfils_ref(fulfils_user_request, parsed, reply_text, reply_by=reply_by,
                           others=(commitment, handover_to, handed_over_to))
    result = apply_filter(parsed, cfg.filters)
    extra_cut = 0
    if title is not None and term_hit(title, cfg.filters) is not None:
        title, extra_cut = None, 1
    if waiting_trigger is not None and term_hit(waiting_trigger, cfg.filters) is not None:
        raise CommsError("waiting_trigger contains a filtered term; give a short neutral line", "waiting_trigger")
    with store(profile, environ, conn) as db, db:
        if _is_self_channel(db, cid, cfg.self_channel):
            return {"text": "Ignored: the self channel is never synced.", "ignored": "self_channel"}
        if db.execute("SELECT 1 FROM conversations WHERE id = ?", (cid,)).fetchone() is None:
            raise CommsError(f"unknown conversation: {cid}; call comms_conversation_upsert first",
                             "conversation_id")
        check_watched(db, cfg, tid, cid)
        if pending_fold is not None:  # every argument check above has passed: fold in its own transaction
            if not fold_orphan(db, pending_fold[0], tid, iso(at)):
                raise pending_fold[1]
            db.commit()
            merged_from.append(pending_fold[0])
        old = db.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone()
        if fulfils is not None:
            _check_fulfils_state(db, fulfils, tid=tid, cid=cid, root_ts=root_ts, activity=activity, old=old)
        base = state or (old["state"] if old else None)
        if base is None:
            raise CommsError("state is required for a new thread", "state")
        base, reopened, kept_closed = _reopen_guard(
            old, base, activity, explicit_state="waiting_on_other" if commitment and not state else state,
            reply_by=reply_by)
        if fulfils is not None and not kept_closed:
            base = "closed"  # the message closes the user's own request: not an ask, never a card
        new_lane = new_owner = None
        if reply_by == "asker" and (commitment or handed_over_to) and not kept_closed:
            base, new_lane, new_owner = apply_handed_over(base, by="asker", text=reply_text or "", handed_over_to="-")
        elif commitment and not kept_closed:
            base, new_lane = "waiting_on_other", "waiting"
            new_owner = owner or handover_to or handed_over_to or (old["owner"] if old else None)
            if not new_owner:
                raise CommsError("name who it is waiting on (owner) with a commitment", "owner")
        elif handed_over_to and not kept_closed:
            base, new_lane, new_owner = apply_handed_over(
                base, by=reply_by, text=reply_text or "", handed_over_to=handed_over_to)

        elif reply_by and not kept_closed:
            base, new_lane, new_owner = apply_reply(base, by=reply_by, text=reply_text or "", handover_to=handover_to)
        triaged = old is not None and old["lane"] is not None
        if base == "waiting_on_other" and not kept_closed:
            holder = new_owner or owner or handover_to or (old["owner"] if old else None)
            if not holder and (state == "waiting_on_other" or commitment):
                raise CommsError("name who it is waiting on (handover_to or handed_over_to)", "state")
            if not holder:  # an old row (waiting, no owner) the caller did not ask to keep waiting: back to asks
                base, new_lane = "open_ask", ("asks" if triaged else None)
            else:
                new_owner = new_owner or holder
                if new_lane is None and triaged and old["lane"] != "waiting":
                    new_lane = "waiting"  # the invariant: waiting_on_other always sits in lane waiting
        if base == "open_ask" and triaged and old["lane"] == "waiting" and not kept_closed:
            new_lane = "asks"  # the asker came back: the owner stays, the lane follows the state
        expires = iso(at + timedelta(days=cfg.text_window_days))
        if old is None:
            db.execute(
                "INSERT INTO threads(id, conversation_id, root_ts, permalink, state, last_activity_at, text, "
                "text_expires_at, filtered_parts, author, title, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, cid, root_ts, permalink, base, activity, result.text, expires, result.filtered_parts + extra_cut,
                 author, title, activity or iso(at)))
            kept = result.text
        else:
            expired = old["text"] is None and old["text_expires_at"] is not None and old["text_expires_at"] <= iso(at)
            kept = None if expired else result.text
            db.execute(
                "UPDATE threads SET conversation_id=?, root_ts=?, permalink=?, state=?, "
                "last_activity_at=COALESCE(?, last_activity_at), text=?, text_expires_at=?, filtered_parts=?, "
                "author=COALESCE(?, author), title=COALESCE(?, title), last_read_at=? WHERE id=?",
                (cid, root_ts, permalink, base, activity, kept, old["text_expires_at"] if expired else expires,
                 old["filtered_parts"] if expired else result.filtered_parts + extra_cut, author, title, iso(at), tid))
            if reopened:
                if old["resolved_at"] is not None:
                    db.execute(
                        "INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
                        "VALUES ('thread', ?, 'reopen_note', ?, 'reopen', ?)",
                        (tid, f"{old['resolution'] or 'closed'} at {old['resolved_at']} reopened by a newer message",
                         iso(at)))
                db.execute("UPDATE threads SET resolved_at=NULL, resolution=NULL WHERE id=?", (tid,))
        if (old is not None and old["lane"] is None and old["triaged_at"] is not None and base == "open_ask"
                and old["state"] != "open_ask" and not kept_closed):
            db.execute("UPDATE threads SET triaged_at=NULL WHERE id=?", (tid,))  # triage must see it again
        if new_lane:  # the thread was triaged already, so triaged_at stays
            db.execute("UPDATE threads SET lane=?, owner=COALESCE(?, owner) WHERE id=?", (new_lane, new_owner, tid))
        elif new_owner and base == "waiting_on_other":
            db.execute("UPDATE threads SET owner=? WHERE id=?", (new_owner, tid))
        if owner and not kept_closed and base == "waiting_on_other":
            db.execute("UPDATE threads SET owner=? WHERE id=?", (owner, tid))
        if not kept_closed and base != "waiting_on_other":
            db.execute("UPDATE threads SET waiting_trigger=NULL WHERE id=?", (tid,))
        elif not kept_closed and commitment:
            db.execute("UPDATE threads SET waiting_trigger=? WHERE id=?", (waiting_trigger, tid))
    if fulfils is not None and not kept_closed:
        with store(profile, environ, conn) as db, db:
            db.execute("INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
                       "VALUES ('thread', ?, 'fulfils_user_request', ?, 'sync', ?)",
                       (tid, f"closed: replies to the user's own earlier message {fulfils[0]}", iso(at)))
    note = "whole message dropped" if result.dropped_whole else f"{result.filtered_parts + extra_cut} part(s) cut"
    extra = " Kept closed: no message newer than the close." if kept_closed else ""
    return {"text": f"Thread {tid} saved as {base} ({note}).{extra}", "id": tid, "state": base,
            "kept_closed": kept_closed, "reopened": reopened, "lane": new_lane, "owner": new_owner,
            "text_stored": kept is not None, "filtered_parts": result.filtered_parts + extra_cut, "title_dropped": bool(extra_cut),
            "dropped_whole": result.dropped_whole,
            **({"merged_from": merged_from} if merged_from else {})}


def comms_triage_put(profile: str, *, environ: Mapping[str, str] | None = None,
                     conn: sqlite3.Connection | None = None, now: datetime | None = None,
                     thread_id: str = "", lane: Any = _UNSET, stakes_level: str | None = None,
                     stakes_reason: str | None = None, urgent: Any = _UNSET, blocked: Any = _UNSET,
                     owner: str | None = None, author_rank: Any = _UNSET,
                     conflicts_with: str | None = None, waiting_trigger: str | None = None) -> dict[str, Any]:
    tid = text_arg(thread_id, "thread_id")
    lane_given = lane is not _UNSET
    lane = choice_arg(None if not lane_given else lane, "lane", LANES, optional=True)
    stakes_level = choice_arg(stakes_level, "stakes_level", STAKES, optional=True)
    reason, owner = text_arg(stakes_reason, "stakes_reason", required=False), text_arg(owner, "owner", required=False)
    trigger = text_arg(waiting_trigger, "waiting_trigger", required=False)
    if trigger is not None and (not lane_given or lane != "waiting"):
        raise CommsError("waiting_trigger needs lane waiting in the same call", "waiting_trigger")
    if trigger is not None and term_hit(trigger, config(profile, environ).filters) is not None:
        raise CommsError("waiting_trigger contains a filtered term; give a short neutral line", "waiting_trigger")
    given = {k: v is not _UNSET for k, v in (("urgent", urgent), ("blocked", blocked), ("author_rank", author_rank))}
    urgent = bool_arg(False if urgent is _UNSET else urgent, "urgent")
    blocked = bool_arg(False if blocked is _UNSET else blocked, "blocked")
    rank = int_arg(0 if author_rank is _UNSET else author_rank, "author_rank", minimum=0, maximum=1000)
    with store(profile, environ, conn) as db, db:
        row = thread_row(db, tid)
        state = row["state"]
        if not lane_given:
            if conflicts_with is not None:
                raise CommsError("conflicts_with needs lane decisions in the same call", "conflicts_with")
            # Only the fields that were given change. Lane, state and triaged_at stay as they are.
            changes = {"stakes_level": stakes_level, "stakes_reason": reason, "owner": owner}
            changes = {k: v for k, v in changes.items() if v is not None}
            if given["urgent"]:
                changes["urgent"] = int(urgent)
            if given["blocked"]:
                changes["blocked"] = int(blocked)
            if given["author_rank"]:
                changes["author_rank"] = rank
            if changes:
                db.execute(f"UPDATE threads SET {', '.join(f'{k}=?' for k in changes)} WHERE id=?",
                           (*changes.values(), tid))
            now_urgent = bool(db.execute("SELECT urgent FROM threads WHERE id=?", (tid,)).fetchone()[0])
            return {"text": f"Thread {tid} flags updated{', urgent' if now_urgent else ''}; lane and state unchanged.",
                    "thread_id": tid, "lane": row["lane"], "state": state, "urgent": now_urgent}
        holder = owner if owner is not None else row["owner"]
        if lane == "asks" and state == "waiting_on_other":
            raise CommsError(f"thread is waiting on {holder or 'someone'}; use lane waiting", "lane")
        conflict = check_conflicts_with(db, lane, conflicts_with)
        if lane == "waiting" and not holder:
            raise CommsError("lane waiting needs an owner: name who it is waiting on (owner)", "owner")
        if lane is None:
            state = "info"
        elif state == "info":
            state = {"asks": "open_ask", "waiting": "waiting_on_other"}.get(lane, state)
        if lane == "waiting" and state in ("open_ask", "answered"):
            state = "waiting_on_other"  # the state follows the lane, so a later resync keeps it waiting
        db.execute(
            "UPDATE threads SET lane=?, state=?, stakes_level=?, stakes_reason=?, urgent=?, blocked=?, owner=?, "
            "author_rank=?, triaged_at=?, conflicts_with=? WHERE id=?",
            (lane, state, stakes_level, reason, int(urgent), int(blocked), holder, rank, iso(moment(now)), conflict, tid))
        if lane == "waiting" and trigger is not None:
            db.execute("UPDATE threads SET waiting_trigger=? WHERE id=?", (trigger, tid))
    return {"text": f"Thread {tid} triaged: {lane or 'no lane'}{', urgent' if urgent else ''}.",
            "thread_id": tid, "lane": lane, "state": state, "urgent": urgent}


def comms_guess_put(profile: str, *, environ: Mapping[str, str] | None = None,
                    conn: sqlite3.Connection | None = None, now: datetime | None = None,
                    thread_id: str = "", predicted_call: str = "", backing_cases: Any = None,
                    confidence: float = 0.0) -> dict[str, Any]:
    tid, call = text_arg(thread_id, "thread_id"), text_arg(predicted_call, "predicted_call")
    cases = list_arg(backing_cases if backing_cases is not None else [], "backing_cases")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise CommsError("confidence must be a number from 0 to 1", "confidence")
    with store(profile, environ, conn) as db, db:
        thread_row(db, tid)
        case_kind = prepare_guess(db, cases)
        cur = db.execute(
            "INSERT INTO guesses(thread_id, predicted_call, backing_cases_json, confidence, created_at, case_kind) "
            "VALUES (?,?,?,?,?,?)", (tid, call, json.dumps(cases), float(confidence), iso(moment(now)), case_kind))
    return {"text": f"Guess #{cur.lastrowid} saved for thread {tid}. It is a guess, never a draft.",
            "guess_id": cur.lastrowid}


def comms_label(profile: str, *, environ: Mapping[str, str] | None = None,
                conn: sqlite3.Connection | None = None, now: datetime | None = None,
                subject_kind: str = "", subject_id: str = "", kind: str = "", value: str = "") -> dict[str, Any]:
    sk, sid = text_arg(subject_kind, "subject_kind"), text_arg(subject_id, "subject_id")
    kind, value = text_arg(kind, "kind"), text_arg(value, "value")
    with store(profile, environ, conn) as db, db:
        cur = db.execute(
            "INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
            "VALUES (?,?,?,?, 'explicit', ?)", (sk, sid, kind, value, iso(moment(now))))
    return {"text": f"Label #{cur.lastrowid} saved.", "label_id": cur.lastrowid}


def comms_draft_record(profile: str, *, environ: Mapping[str, str] | None = None,
                       conn: sqlite3.Connection | None = None, now: datetime | None = None,
                       thread_id: str = "", draft: str = "", approved_text: str = "") -> dict[str, Any]:
    tid = text_arg(thread_id, "thread_id")
    draft, approved = text_arg(draft, "draft"), text_arg(approved_text, "approved_text")
    at = iso(moment(now))
    with store(profile, environ, conn) as db, db:
        thread_row(db, tid)
        for g in db.execute("SELECT predicted_call FROM guesses WHERE thread_id = ?", (tid,)):
            call = (g["predicted_call"] or "").strip()
            if call and call.lower() in draft.lower():
                raise CommsError("the draft contains a stored guess; a guess never enters a draft", "draft")
        card = db.execute("SELECT MAX(id) AS id FROM cards WHERE thread_id = ?", (tid,)).fetchone()["id"]
        cur = db.execute(
            "INSERT INTO drafts(thread_id, card_id, draft, approved_text, created_at) VALUES (?,?,?,?,?)",
            (tid, None if card is None else str(card), draft, approved, at))
        edited = draft != approved
        if edited:
            diff = "\n".join(difflib.unified_diff(draft.splitlines(), approved.splitlines(),
                                                  "draft", "approved", lineterm=""))
            db.execute("INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
                       "VALUES ('thread', ?, 'draft_edit', ?, 'draft_edit', ?)", (tid, diff, at))
    return {"text": f"Draft #{cur.lastrowid} stored" + (" with a draft_edit label." if edited else "."),
            "draft_id": cur.lastrowid, "edited": edited}


def comms_resolve(profile: str, *, environ: Mapping[str, str] | None = None,
                  conn: sqlite3.Connection | None = None, now: datetime | None = None,
                  card_id: int = 0, outcome: str = "") -> dict[str, Any]:
    cid = int_arg(card_id, "card_id", minimum=1)
    outcome = choice_arg(outcome, "outcome", OUTCOMES)
    with store(profile, environ, conn) as db, db:
        card = db.execute("SELECT * FROM cards WHERE id = ?", (cid,)).fetchone()
        if card is None:
            raise CommsError(f"unknown card: {cid}", "card_id")
        if card["status"] != "open":
            hint = (f"; resolve #{card['merged_into']}"
                    if card["status"] == "merged" and card["merged_into"] else "")
            raise CommsError(f"card #{cid} is {card['status']}{hint}", "card_id")
        db.execute("UPDATE cards SET status = 'resolved' WHERE id = ?", (cid,))
        db.execute("UPDATE threads SET resolved_at = ?, resolution = ?, "
                   "state = CASE WHEN ? IN ('replied','done') THEN 'closed' ELSE state END WHERE id = ?",
                   (iso(moment(now)), outcome, outcome, card["thread_id"]))
    return {"text": f"Card #{cid} resolved as {outcome}.", "card_id": cid, "outcome": outcome}
