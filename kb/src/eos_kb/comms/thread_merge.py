"""Merge duplicate thread rows into one canonical row per real thread (migration 6).

Thread ids used to be free text, so one Slack thread could sit under several ids. This module
groups rows by (conversation, root ts), builds one final row per group, re-points every
reference, closes duplicate open cards and records aliases. Nothing is deleted except the old
thread rows. Running it again on a merged store changes nothing.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any
from urllib.parse import parse_qs, urlparse

from .thread_identity import canonical_thread_id, guess_canonical, normalize_ts, permalink_root
from .thread_scrub import scrub_store

_SLACK_TS = re.compile(r"^(?:\d{10}\.\d{6}|\d{16})$")
_P_TS = re.compile(r"/p(\d{16})(?:$|[/?#])")


def _rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur.execute(sql, args).fetchall()


def _thread_ts_param(permalink: str | None) -> str | None:
    if not permalink:
        return None
    try:
        value = parse_qs(urlparse(permalink).query).get("thread_ts", [""])[0].strip()
    except ValueError:
        return None
    return normalize_ts(value) if value and ":" not in value and not any(c.isspace() for c in value) else None


def thread_key(row: sqlite3.Row | dict[str, Any]) -> str | None:
    """Canonical id for a stored thread row, or None when no key can be derived (or it is malformed)."""
    try:
        return _thread_key(row)
    except ValueError:
        return None


def _thread_key(row: sqlite3.Row | dict[str, Any]) -> str | None:
    linked = permalink_root(row["permalink"])
    guess = guess_canonical(row["id"] or "")
    conv = row["conversation_id"] or (linked[0] if linked else None) or (guess.split(":")[0] if guess else None)
    if not conv:
        return None
    root = _thread_ts_param(row["permalink"])
    if root is None and row["root_ts"] and _SLACK_TS.match(str(row["root_ts"]).strip()):
        root = normalize_ts(str(row["root_ts"]).strip())
    if root is None and row["permalink"]:
        m = _P_TS.search(urlparse(row["permalink"]).path)
        root = normalize_ts(m.group(1)) if m else None
    if root is None and guess:
        root = guess.split(":", 1)[1]
    if root is None:
        return None
    try:
        return canonical_thread_id(conv, root)
    except ValueError:
        return None


def _age(r: sqlite3.Row) -> tuple[str, str, str]:
    return (r["last_activity_at"] or "", r["triaged_at"] or "", r["created_at"] or "")


def _vals(rows: list[sqlite3.Row], col: str) -> list[Any]:
    return [r[col] for r in rows if r[col] is not None]


CLOSING = ("done", "replied")  # outcomes that close the thread; dismissed / not_mine do not


def _state_row(rows: list[sqlite3.Row], open_ids: set[str]) -> tuple[sqlite3.Row, bool, str]:
    """Pick the row whose state, lane and resolution the merged thread takes.

    Returns (row, resolution_applies, reason when a resolution is not carried).
    """
    by_age = sorted(rows, key=_age, reverse=True)  # newest first
    resolved = _vals(rows, "resolved_at")
    last_act = _vals(rows, "last_activity_at")
    latest_res = max(resolved) if resolved else None
    triaged = [r for r in by_age if r["lane"] is not None]  # an untriaged reply must not hide an ask
    newest = (triaged or by_age)[0]
    if not latest_res:
        return newest, False, ""
    if last_act and latest_res < max(last_act):
        return newest, False, "a later message came after the resolution"
    res_row = max((r for r in rows if r["resolved_at"]), key=lambda r: (r["resolved_at"], _age(r)))
    if res_row["resolution"] in CLOSING or not any(r["id"] in open_ids for r in rows if r is not res_row):
        return res_row, True, ""
    return newest, False, "another row of the thread has an open card"


def _final_row(key: str, rows: list[sqlite3.Row], cols: list[str], open_ids: set[str]
               ) -> tuple[dict[str, Any], list[str]]:
    by_age = sorted(rows, key=_age, reverse=True)  # newest first
    last_act = _vals(rows, "last_activity_at")
    state_row, applies, reason = _state_row(rows, open_ids)
    out: dict[str, Any] = {c: None for c in cols}
    for col in ("state", "lane", "urgent", "blocked", "author_rank"):
        out[col] = state_row[col]
    out["resolved_at"] = state_row["resolved_at"] if applies else None
    out["resolution"] = state_row["resolution"] if applies else None
    for col in ("owner", "conflicts_with"):
        out[col] = state_row[col] if state_row[col] is not None else next(iter(_vals(by_age, col)), None)
    stakes_src = state_row if state_row["stakes_level"] is not None else next(
        (r for r in by_age if r["stakes_level"] is not None), state_row)
    out["stakes_level"], out["stakes_reason"] = stakes_src["stakes_level"], stakes_src["stakes_reason"]
    for col in ("text", "title"):
        src = next((r for r in by_age if r[col]), None)
        out[col] = src[col] if src else None
        if col == "text":
            out["text_expires_at"] = src["text_expires_at"] if src else None
    for col in ("matter_id", "waiting_trigger"):  # columns added after migration 6: carry them when present
        if col in cols:
            out[col] = state_row[col] if state_row[col] is not None else next(iter(_vals(by_age, col)), None)
    out["author"] = next(iter(_vals(rows, "author")), None)
    out["created_at"] = min(_vals(rows, "created_at"), default=None)
    out["last_activity_at"] = max(last_act, default=None)
    out["triaged_at"] = max(_vals(rows, "triaged_at"), default=None)
    out["filtered_parts"] = max((r["filtered_parts"] or 0 for r in rows), default=0)
    links = [r["permalink"] for r in rows if r["permalink"]]
    on_key = [p for p in links if (lr := permalink_root(p)) and canonical_thread_id(*lr) == key]
    out["permalink"] = (on_key or [state_row["permalink"] or next(iter(links), None)])[0]
    conv, _, root = key.partition(":")
    out["id"], out["conversation_id"], out["root_ts"] = key, conv, root
    notes = []
    for r in rows:  # never drop a resolution silently
        if r["resolved_at"] and (r["resolved_at"], r["resolution"]) != (out["resolved_at"], out["resolution"]):
            why = reason or "superseded by a later resolution in the same thread"
            notes.append(f"{r['id']}: {r['resolution']} at {r['resolved_at']} not carried: {why}")
    return out, notes


def _repoint_simple(conn: sqlite3.Connection, table: str, col: str, mapping: dict[str, str],
                    extra: str = "") -> None:
    for row in conn.execute(f"SELECT rowid, {col} FROM {table} WHERE {col} IS NOT NULL {extra}").fetchall():
        new = mapping.get(row[1])
        if new is not None and new != row[1]:
            conn.execute(f"UPDATE {table} SET {col} = ? WHERE rowid = ?", (new, row[0]))


THREAD_SITTING_KINDS = ("low_rank_sample",)  # sitting kinds whose subject_id is a thread id


def _repoint_sitting(conn: sqlite3.Connection, mapping: dict[str, str], now: str) -> None:
    """Re-point from the precomputed old->new map. Clashes are judged on the new subjects, so the order
    of the rows never matters. A second open row for the same question is closed, not deleted."""
    marks = ",".join("?" * len(THREAD_SITTING_KINDS))
    rows = conn.execute(f"SELECT id, kind, subject_id, done_at FROM sitting_queue WHERE kind IN ({marks}) "
                        "ORDER BY id", THREAD_SITTING_KINDS).fetchall()
    new_subject = {r[0]: mapping.get(r[2], r[2]) for r in rows}
    moving = [r[0] for r in rows if new_subject[r[0]] != r[2]]
    for rid in moving:  # park on unique placeholders: the open-subject unique index applies row by row
        conn.execute("UPDATE sitting_queue SET subject_id = ? WHERE id = ?", (f"~merge-{rid}", rid))
    claimed: set[tuple[str, str]] = set()
    for rid, kind, old, done in rows:
        new = new_subject[rid]
        if done is None and (kind, new) in claimed:
            conn.execute("UPDATE sitting_queue SET subject_id = ?, done_at = ?, outcome = 'merged' WHERE id = ?",
                         (new, now, rid))
        else:
            if done is None:
                claimed.add((kind, new))
            if rid in moving:
                conn.execute("UPDATE sitting_queue SET subject_id = ? WHERE id = ?", (new, rid))


def _repoint_notifications(conn: sqlite3.Connection, mapping: dict[str, str]) -> None:
    # Only urgent notifications list thread ids; batch ones list other ids.
    for nid, raw in conn.execute(
            "SELECT id, item_ids_json FROM notifications WHERE kind = 'urgent' AND item_ids_json IS NOT NULL").fetchall():
        try:
            items = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(items, list):
            continue
        out: list[Any] = []
        for item in items:
            new = mapping.get(item, item) if isinstance(item, str) else item
            if new not in out:
                out.append(new)
        if out != items:
            conn.execute("UPDATE notifications SET item_ids_json = ? WHERE id = ?", (json.dumps(out), nid))


def _fix_cards(conn: sqlite3.Connection, thread_id: str) -> None:
    cards = _rows(conn, "SELECT id, status FROM cards WHERE thread_id = ? ORDER BY id", (thread_id,))
    opened = [c["id"] for c in cards if c["status"] == "open"]
    if not opened:
        return
    resolved_row = conn.execute("SELECT resolved_at FROM threads WHERE id = ?", (thread_id,)).fetchone()
    closed = bool(resolved_row and resolved_row[0])
    keep = None if closed else opened[-1]
    dupes = opened if closed else opened[:-1]
    if not dupes:
        return
    resolved = [c["id"] for c in cards if c["status"] == "resolved"]
    into = keep if keep is not None else (resolved[-1] if resolved else None)
    for cid in dupes:
        conn.execute("UPDATE cards SET status = 'merged', merged_into = ? WHERE id = ?", (into, cid))


def _merge_groups(conn: sqlite3.Connection, todo: dict[str, list[sqlite3.Row]], cols: list[str],
                  now: str) -> dict[str, dict[str, Any]]:
    open_ids = {r[0] for r in conn.execute("SELECT DISTINCT thread_id FROM cards WHERE status = 'open'")}
    built = {k: _final_row(k, rows, cols, open_ids) for k, rows in todo.items()}
    finals = {k: v[0] for k, v in built.items()}
    mapping = {r["id"]: k for k, rows in todo.items() for r in rows}
    for k, rows in todo.items():
        conn.executemany("DELETE FROM threads WHERE id = ?", [(r["id"],) for r in rows])
    for final in finals.values():
        conn.execute(f"INSERT INTO threads({', '.join(final)}) VALUES ({', '.join('?' * len(final))})",
                     tuple(final.values()))
    for k, (_, notes) in built.items():
        for note in notes:
            conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value, source, created_at) "
                         "VALUES ('thread', ?, 'merge_note', ?, 'merge', ?)", (k, note, now))
    if mapping:
        for table in ("cards", "guesses", "drafts"):
            _repoint_simple(conn, table, "thread_id", mapping)
        _repoint_simple(conn, "labels", "subject_id", mapping, "AND subject_kind = 'thread'")
        _repoint_sitting(conn, mapping, now)
        _repoint_notifications(conn, mapping)
    for old, new in mapping.items():
        if old != new and old not in finals:  # an id that is itself a canonical thread is not an alias
            conn.execute("INSERT OR IGNORE INTO thread_aliases(alias_id, canonical_id, merged_at) VALUES (?,?,?)",
                         (old, new, now))
    crowded = [r[0] for r in conn.execute(
        "SELECT thread_id FROM cards WHERE status = 'open' GROUP BY thread_id HAVING COUNT(*) > 1").fetchall()]
    for tid in list(finals) + [t for t in crowded if t not in finals]:
        _fix_cards(conn, tid)
    return finals


def merge_threads(conn: sqlite3.Connection, now: str) -> dict[str, int]:
    """Merge duplicate thread rows and fix open cards. Idempotent. Runs inside the caller's transaction."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(threads)")]
    groups: dict[str, list[sqlite3.Row]] = {}
    for row in _rows(conn, "SELECT * FROM threads ORDER BY id"):
        key = thread_key(row)
        if key is not None:
            groups.setdefault(key, []).append(row)
    todo = {k: rows for k, rows in groups.items() if len(rows) > 1 or rows[0]["id"] != k}
    _merge_groups(conn, todo, cols, now)
    return {"groups_merged": len(todo), "rows_removed": sum(len(r) for r in todo.values()) - len(todo)}


def run_migration_6(conn: sqlite3.Connection, now: str) -> None:
    merge_threads(conn, now)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_cards_one_open ON cards(thread_id) WHERE status = 'open'")
    scrub_store(conn)


def merge_report(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read-only summary of what migration 6 did, for the deploy report."""
    aliases = [dict(r) for r in _rows(conn, "SELECT alias_id, canonical_id, merged_at FROM thread_aliases ORDER BY alias_id")]
    cards = [dict(r) for r in _rows(
        conn, "SELECT id, thread_id, merged_into FROM cards WHERE status = 'merged' ORDER BY id")]
    return {"aliases": aliases, "merged_cards": cards}


def _repoint_links(conn: sqlite3.Connection, orphan_id: str, parent_id: str) -> None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'thread_links'").fetchone() is None:
        return
    rows = conn.execute("SELECT id, thread_id, other_id, kind FROM thread_links WHERE thread_id = ? OR other_id = ?",
                        (orphan_id, orphan_id)).fetchall()
    for lid, a, b, kind in rows:
        if kind == "same_matter" and a == orphan_id:  # the orphan was a secondary: the parent is not one, so drop
            conn.execute("DELETE FROM thread_links WHERE id = ?", (lid,))
            continue
        a, b = (parent_id if a == orphan_id else a), (parent_id if b == orphan_id else b)
        if kind == "maybe_same" and a > b:
            a, b = b, a
        dup = conn.execute(
            "SELECT 1 FROM thread_links WHERE id != ? AND ((thread_id = ? AND other_id = ?) "
            "OR (? = 'maybe_same' AND kind = 'maybe_same' AND thread_id = ? AND other_id = ?))",
            (lid, a, b, kind, b, a)).fetchone()
        if a == b or dup:
            conn.execute("DELETE FROM thread_links WHERE id = ?", (lid,))
        else:
            conn.execute("UPDATE thread_links SET thread_id = ?, other_id = ? WHERE id = ?", (a, b, lid))


def fold_orphan(conn: sqlite3.Connection, orphan_id: str, parent_id: str, now: str) -> bool:
    """Fold the thread stored under a reply ts into its real parent thread. Runs in the caller's transaction.

    Same machinery as migration 6 (alias row, open card closed as merged, text and state merged). A closed
    parent stays closed: the reopen guard of the next upsert is not bypassed by the merge. Returns False
    when no orphan row exists.
    """
    if orphan_id == parent_id or conn.execute("SELECT 1 FROM threads WHERE id = ?", (orphan_id,)).fetchone() is None:
        return False
    cols = [r[1] for r in conn.execute("PRAGMA table_info(threads)")]
    rows = _rows(conn, "SELECT * FROM threads WHERE id IN (?, ?)", (orphan_id, parent_id))
    parent = next((r for r in rows if r["id"] == parent_id), None)
    parent_closed = parent is not None and (parent["state"] == "closed" or parent["resolved_at"] is not None)
    parent_open = None if parent is None else conn.execute(
        "SELECT MAX(id) FROM cards WHERE thread_id = ? AND status = 'open'", (parent_id,)).fetchone()[0]
    into = parent_open or conn.execute("SELECT MAX(id) FROM cards WHERE thread_id = ? AND status = 'resolved'",
                                       (parent_id,)).fetchone()[0]
    if parent_open is not None or parent_closed:  # one open card per thread: close the orphan's, never delete it
        conn.execute("UPDATE cards SET status = 'merged', merged_into = ? WHERE thread_id = ? AND status = 'open'",
                     (into, orphan_id))
    _merge_groups(conn, {parent_id: rows}, cols, now)
    if "matter_id" in cols:  # the parent keeps its own matter; the orphan's is never copied
        own = parent["matter_id"] if parent is not None else None
        conn.execute("UPDATE threads SET matter_id=? WHERE id=?", (None if own in (orphan_id, parent_id) else own,
                                                                  parent_id))
        conn.execute("UPDATE threads SET matter_id=? WHERE matter_id=? AND id != ?", (parent_id, orphan_id, parent_id))
    _repoint_links(conn, orphan_id, parent_id)
    if parent_closed and parent is not None:
        conn.execute("UPDATE threads SET state=?, lane=?, resolved_at=?, resolution=?, last_activity_at=? "
                     "WHERE id = ?", (parent["state"], parent["lane"], parent["resolved_at"], parent["resolution"],
                                      parent["last_activity_at"], parent_id))
    return True
