"""The card write tool: one open card per thread, a live-state line, and the never-store filter."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from .argcheck import config, int_arg, moment, store, text_arg, thread_row
from .config import on_watch_list
from .errors import CommsError
from .filter import term_hit
from .links import blocking_primary, linked_ids, links_for
from .store import iso
from .card_reads import canonical_id

CARD_FORMAT_VERSION = 2  # 1 = no title or action (NULL before versions); 2 = title, action, remark, reads
_CARD_STATES = ("open_ask", "waiting_on_other")
_LIVE_PREFIX = "live state:"
_ID_PATTERNS = (re.compile(r"[A-Z][A-Z0-9]{6,}:\d{9,}\.\d+"), re.compile(r"\d{9,}\.\d+"))
_ID_WORD = re.compile(r"^(?=.*\d)[CDGUW][A-Z0-9]{8,}$")
_URL_ONLY = re.compile(r"^<?https?://\S+>?$")
_WAITING = re.compile(r"^nothing now, waiting on \S", re.IGNORECASE)
_NO_REPLY = re.compile(r"no reply seen", re.IGNORECASE)
_CHECKED = re.compile(r"\b(checked|read)\b", re.IGNORECASE)


def check_watched(db: sqlite3.Connection, cfg: Any, thread_id: str, conversation_id: str) -> None:
    """Refuse a thread of a conversation that is not watched: its watch_state is not 'watched' or the channel is
    not on the source's watch list. A forward from such a channel is named by permalink in the card body only."""
    conv = db.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    if conv is None:
        return
    if conv["watch_state"] != "watched" or not on_watch_list(
            cfg.sources.get(conv["source"]), conversation_id, conv["name"], conv["kind"]):
        raise CommsError(f"thread {thread_id} is in conversation {conversation_id}, which is not on the watch "
                         "list; no thread, card or link is stored for it. Name the original by its permalink "
                         "in the card body of the thread that forwarded it", "thread_id")


def unwatched_conversation_ids(db: sqlite3.Connection, cfg: Any) -> list[str]:
    """Ids of stored conversations a card can never be written for (the same test as `check_watched`)."""
    return [c["id"] for c in db.execute("SELECT * FROM conversations") if c["watch_state"] != "watched"
            or not on_watch_list(cfg.sources.get(c["source"]), c["id"], c["name"], c["kind"])]


def _one_line(value: object, key: str) -> str:
    text = text_arg(value, key).strip()
    if "\n" in text:
        raise CommsError(f"{key} must be one line", key)
    return text


def _check_title(title: str) -> None:
    words = [w.strip(".,;:()[]<>\"'") for w in title.split()]
    if (any(p.search(title) for p in _ID_PATTERNS) or any(_ID_WORD.match(w) for w in words)
            or _URL_ONLY.match(title) or sum(c.isalpha() for c in title) < 3):
        raise CommsError("title must be a short human summary of the ask, not an id, a link or a few "
                         "characters; say what is asked, for example 'Approve the access change for the "
                         "billing team'", "title")


def _check_no_reply(field: str, value: str) -> None:
    for line in value.splitlines():
        if _NO_REPLY.search(line) and not _CHECKED.search(line):
            raise CommsError(f"{field} says 'no reply seen' without saying what was checked or read; "
                             "name what you read, for example 'no reply seen (read the thread, checked "
                             "the PR)'", field)


def _read_covers(reads: list[str], row: Any) -> bool:
    """`reads` holds canonical ids; the row is covered by its own id or the root of its own permalink."""
    return bool({row["id"], canonical_id(row["permalink"] or "")} & set(reads))


def _check_secondary_reads(db: sqlite3.Connection, tid: str, reads: list[str]) -> None:
    """A card on a primary must come from reading every secondary with activity its current card has not seen."""
    card = db.execute("SELECT created_at FROM cards WHERE thread_id = ? AND status = 'open'", (tid,)).fetchone()
    missing = []
    for sec in db.execute("SELECT id, permalink, last_activity_at FROM threads WHERE matter_id = ? ORDER BY id", (tid,)):
        unseen = (card is None or card["created_at"] is None
                  or (sec["last_activity_at"] is not None and sec["last_activity_at"] > card["created_at"]))
        if unseen and not _read_covers(reads, sec):
            missing.append(sec["id"])
    if missing:
        raise CommsError(f"read the linked thread(s) first: reads must also include {', '.join(missing)}", "reads")


def _canonical_reads(reads: object) -> list[str]:
    """The reads as canonical thread ids, each once. Every entry must be a thread id or a Slack permalink."""
    if not isinstance(reads, (list, tuple)) or not reads:
        raise CommsError("reads must be a non-empty list of thread ids or permalinks you read in full", "reads")
    out: list[str] = []
    for entry in reads:
        tid = canonical_id(entry) if isinstance(entry, str) else None
        if tid is None:
            shown = entry[:40] if isinstance(entry, str) else type(entry).__name__
            raise CommsError(f"reads entry {shown!r} is not a thread id ('<conversation>:<ts>') or a Slack "
                             "permalink; list only the threads you read, never message text", "reads")
        if tid not in out:
            out.append(tid)
    return out


def _check_reads(reads: list[str], row: dict[str, Any]) -> None:
    if _read_covers(reads, row):
        return
    raise CommsError(f"read the whole thread first: reads must include {row['id']} (or its permalink)", "reads")


def _check_action(action: str, state: str, lane: str | None) -> None:
    if (state == "waiting_on_other" or lane == "waiting") and not _WAITING.match(action):
        raise CommsError("this thread is waiting on someone else; action must start with 'nothing now, "
                         "waiting on ' followed by a name", "action")
    if state == "open_ask" and lane in ("asks", "decisions") and action.lower().startswith("nothing now"):
        raise CommsError("this thread is an open ask; action must say what the user does, not 'nothing now'",
                         "action")


def _check_remark(db: sqlite3.Connection, tid: str, remark: str | None) -> None:
    maybe = [link["other_id"] for link in links_for(db, tid) if link["kind"] == "maybe_same"]
    if maybe and not remark:
        raise CommsError(f"thread {tid} may be the same matter as {', '.join(maybe)}; remark is required "
                         "and must name each of them", "remark")
    for other in maybe:
        link = db.execute("SELECT permalink FROM threads WHERE id = ?", (other,)).fetchone()
        permalink = (link["permalink"] if link else None) or ""
        if other not in (remark or "") and not (permalink and permalink in (remark or "")):
            raise CommsError(f"remark must name the possibly linked thread {other} (its id or permalink)",
                             "remark")


def _refresh_error(tid: str, open_id: int) -> CommsError:
    return CommsError(f"thread {tid} already has open card #{open_id}; pass replaces: {open_id} to refresh it",
                      "replaces")


MAX_CHECKS = 6
_CHECK_LIMITS = {"what": 80, "result": 160, "not_checked": 160}
_SECRET_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@", r"password\s*[=:]", r"passwd\s*=", r"token\s*[=:]", r"secret\s*[=:]",
    r"bearer\s", r"AKIA[0-9A-Z]{16}", r"xox[abpr]-", r"-----BEGIN", r"[A-Za-z0-9+/=_-]{40,}",
    r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp)://"))


def _check_text(value: object, label: str, kind: str) -> str:
    text = _one_line(value, label)
    if len(text) > _CHECK_LIMITS[kind]:
        raise CommsError(f"{label} is over {_CHECK_LIMITS[kind]} characters; write a one-line status", "checks")
    if any(p.search(text) for p in _SECRET_PATTERNS):
        raise CommsError(f"{label} looks like a secret or connection string; checks hold a one-line status "
                         "only, no data rows, log lines or secrets", "checks")
    return text


def _clean_checks(checks: object) -> list[dict[str, str]]:
    """Validate the optional `checks` list: {what, result} or {what, not_checked}, one line each, at most 6."""
    if checks is None:
        return []
    if not isinstance(checks, list) or len(checks) > MAX_CHECKS:
        raise CommsError(f"checks must be a list of at most {MAX_CHECKS} objects", "checks")
    out: list[dict[str, str]] = []
    for i, item in enumerate(checks):
        if not isinstance(item, dict) or not set(item) <= {"what", "result", "not_checked"} or "what" not in item:
            raise CommsError(f"checks[{i}] must be {{what, result}} or {{what, not_checked}}", "checks")
        if ("result" in item) == ("not_checked" in item):
            raise CommsError(f"checks[{i}] needs exactly one of result or not_checked", "checks")
        key = "result" if "result" in item else "not_checked"
        out.append({"what": _check_text(item["what"], f"checks[{i}].what", "what"),
                    key: _check_text(item[key], f"checks[{i}].{key}", key)})
        if not out[-1]["what"] or not out[-1][key]:
            raise CommsError(f"checks[{i}] has an empty field", "checks")
    return out


def _check_lines(checks: list[dict[str, str]]) -> list[str]:
    return [f"Checked: {c['what']} - {c['result']}" if "result" in c else f"Not checked: {c['what']} ({c['not_checked']})"
            for c in checks]


def _with_lines(body: str, live: str, action: str, remark: str | None, linked: list[str],
                checks: list[dict[str, str]] | None = None) -> str:
    """Append Action, Remark, Linked and check lines, then the Live state line last, each only when absent."""
    present = {line.strip().lower() for line in body.splitlines()}
    have = lambda prefix: any(p.startswith(prefix) for p in present)  # noqa: E731
    extra = []
    for prefix, value in (("Action:", action), ("Remark:", remark), ("Linked:", ", ".join(linked))):
        if value and not have(prefix.lower()):
            extra.append(f"{prefix} {value}")
    extra.extend(line for line in _check_lines(checks or []) if line.strip().lower() not in present)
    if not have(_LIVE_PREFIX):
        extra.append(f"Live state: {live}")
    return "\n".join([body.rstrip(), *extra]) if extra else body


def comms_card_put(profile: str, *, environ: Mapping[str, str] | None = None,
                   conn: sqlite3.Connection | None = None, now: datetime | None = None,
                   thread_id: str = "", run_id: Any = None, body_md: str = "", live_state: str = "",
                   replaces: Any = None, pointers: Any = None, title: Any = None, action: Any = None,
                   remark: Any = None, reads: Any = None, checks: Any = None) -> dict[str, Any]:
    tid, body = text_arg(thread_id, "thread_id"), text_arg(body_md, "body_md")
    live = text_arg(live_state, "live_state")
    if "\n" in live:
        raise CommsError("live_state must be one line", "live_state")
    title_text, action_text = _one_line(title, "title"), _one_line(action, "action")
    remark_text = None if remark is None or remark == "" else _one_line(remark, "remark")
    check_list = _clean_checks(checks)
    _check_title(title_text)
    _check_no_reply("body_md", body)
    _check_no_reply("live_state", live)
    filters = config(profile, environ).filters
    for field, value in (("body_md", body), ("live_state", live), ("title", title_text),
                         ("action", action_text), ("remark", remark_text or ""),
                         *((f"checks[{i}]", " ".join(c.values())) for i, c in enumerate(check_list))):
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
    with store(profile, environ, conn) as db, db:
        row = thread_row(db, tid)
        check_watched(db, config(profile, environ), tid, row["conversation_id"])
        if row["state"] not in _CARD_STATES or row["resolved_at"] is not None:
            raise CommsError("thread is closed; no card", "thread_id")
        reads = _canonical_reads(reads)
        _check_reads(reads, row)
        primary = blocking_primary(db, row)
        if primary is not None:
            raise CommsError(f"thread {tid} is part of the matter of {primary}; put the card on {primary}",
                             "thread_id")
        _check_secondary_reads(db, tid, reads)
        _check_action(action_text, row["state"], row["lane"])
        _check_remark(db, tid, remark_text)
        body = _with_lines(body, live, action_text, remark_text, linked_ids(db, tid), check_list)
        open_card = db.execute("SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (tid,)).fetchone()
        if open_card is not None and replaces_id != open_card["id"]:
            raise _refresh_error(tid, open_card["id"])
        if open_card is None and replaces_id is not None:
            raise CommsError(f"card #{replaces_id} is not an open card of thread {tid}", "replaces")
        if open_card is not None:
            db.execute("UPDATE cards SET status = 'superseded' WHERE id = ?", (open_card["id"],))
        try:
            cur = db.execute(
                "INSERT INTO cards(thread_id, run_id, created_at, body_md, pointers_json, status, title, action, "
                "remark, reads_json, format_version, checks_json) VALUES (?,?,?,?,?, 'open', ?,?,?,?,?,?)",
                (tid, run_id, iso(moment(now)), body, json.dumps(pointers if pointers is not None else []),
                 title_text, action_text, remark_text, json.dumps(reads),
                 CARD_FORMAT_VERSION, json.dumps(check_list) if check_list else None))
            db.execute("UPDATE threads SET title = ? WHERE id = ?", (title_text, tid))
        except sqlite3.IntegrityError as exc:  # the one-open-card index
            raise CommsError(f"thread {tid} already has an open card; pass replaces with its id", "replaces") from exc
    return {"text": f"Card #{cur.lastrowid} saved for thread {tid}.", "card_id": cur.lastrowid, "run_id": run_id}
