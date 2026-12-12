"""Back-scan of every stored free-text column against the never-store detectors.

`scan_store` counts what the detectors hit. With apply=True it also removes it: long text is cut
sentence by sentence (scrub_text), short one-line fields (title, action, remark, link key, ...) are
replaced whole by a neutral placeholder. No row is deleted. Rows that belong to an open card or an open
thread are never rewritten (a scrub could cut an ask): they are counted as `needs_review` and left. threads.filtered_parts grows by the number of
removals for the owning thread. A second run finds nothing, so it is idempotent. Only counts leave this
module, never the text.

Not scanned on purpose: the case library tables (case_index, subdecision_index, risk_index, case_fts):
they are rebuilt from the KB files by reindex; seed_claims: interview answers stored as stated by the user;
operational columns (runs.note, sync_skips.reason, ids, timestamps, JSON pointers).
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import nullcontext
from pathlib import Path

from .config import FILTER_KINDS, FilterConfig
from .errors import CommsError
from .filter import default_hit, scrub_text, term_hit

PLACEHOLDER = "[removed: private]"
TEXT, SHORT = "text", "short"

# (table, column, mode, thread-id column or None). `labels` is handled separately (subject_kind).
TARGETS: tuple[tuple[str, str, str, str | None], ...] = (
    ("threads", "text", TEXT, "id"),
    ("threads", "title", SHORT, "id"),
    ("threads", "waiting_trigger", SHORT, "id"),
    ("threads", "stakes_reason", TEXT, "id"),
    ("threads", "resolution", SHORT, "id"),
    ("cards", "body_md", TEXT, "thread_id"),
    ("cards", "title", SHORT, "thread_id"),
    ("cards", "action", SHORT, "thread_id"),
    ("cards", "remark", SHORT, "thread_id"),
    ("thread_links", "key", SHORT, "thread_id"),
    ("labels", "value", SHORT, None),
    ("observations", "text", TEXT, None),
    ("guesses", "predicted_call", SHORT, "thread_id"),
    ("guesses", "real_call", SHORT, "thread_id"),
    ("drafts", "draft", TEXT, "thread_id"),
    ("drafts", "approved_text", TEXT, "thread_id"),
    ("notifications", "body", TEXT, None),
    ("claim_evidence", "note", SHORT, None),
    ("sitting_queue", "note", SHORT, None),
)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _judges(spec: FilterConfig | tuple[str, ...] | list[str] | None):
    if isinstance(spec, FilterConfig):
        return (lambda t: term_hit(t, spec)), (lambda t: scrub_text(t, spec))
    cats = tuple(spec) if spec is not None else FILTER_KINDS
    unknown = [c for c in cats if c not in FILTER_KINDS]
    if unknown:
        raise CommsError(f"categories: {unknown[0]!r} is not a filter category", "categories")
    return (lambda t: default_hit(t, cats)), (lambda t: scrub_text(t, None, cats))


OPEN_STATES = ("open_ask", "waiting_on_other")
BACKUP_DIR_GLOBS = ("pre-migration-*", "backups", "pre-store-scan")


def _open_ids(conn: sqlite3.Connection, tables: set[str]) -> tuple[set[str], set[int]]:
    """(thread ids that are open, card rowids that are open)."""
    threads: set[str] = set()
    cards: set[int] = set()
    if "threads" in tables:
        marks = ",".join("?" for _ in OPEN_STATES)
        threads = {r[0] for r in conn.execute(
            f"SELECT id FROM threads WHERE resolved_at IS NULL AND state IN ({marks})", OPEN_STATES)}
    if "cards" in tables:
        cards = {r[0] for r in conn.execute("SELECT rowid FROM cards WHERE status = 'open'")}
        threads |= {r[0] for r in conn.execute("SELECT thread_id FROM cards WHERE status = 'open'")}
    return threads, cards


def _db_file(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2])
    return None


def scan_store_full(conn: sqlite3.Connection, cfg_or_categories: FilterConfig | tuple[str, ...] | list[str] | None = None,
                    *, apply: bool = False, report: dict | None = None
                    ) -> tuple[dict[str, int], dict[str, int]]:
    """Count (and with apply=True remove) private text. Returns (removals, needs_review) per category.

    needs_review counts hits in rows of open cards / open threads: those rows are never rewritten.
    With apply the read and the update share one BEGIN IMMEDIATE transaction (under the store's file lock), so a
    concurrent write cannot be overwritten; secure_delete is on, then the WAL is truncated and the file vacuumed so
    removed text does not stay on disk. The checkpoint is retried while busy; `report["wal_truncated"]` says
    whether it finally ran clean (True also when no checkpoint was needed).
    """
    from . import store  # local: store imports thread_merge, which imports thread_scrub

    short_hit, long_scrub = _judges(cfg_or_categories)
    counts = {c: 0 for c in FILTER_KINDS}
    review = {c: 0 for c in FILTER_KINDS}
    path = _db_file(conn) if apply else None
    lock = store._file_lock(path) if path is not None else nullcontext()
    old_secure = None
    with lock:
        started = False
        try:
            if apply:
                old_secure = conn.execute("PRAGMA secure_delete").fetchone()[0]
                conn.execute("PRAGMA secure_delete = ON")
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                    started = True
            updates, bump = _collect(conn, short_hit, long_scrub, counts, review)
            if apply and updates:
                for table, column, rowid, new in updates:
                    conn.execute(f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?', (new, rowid))
                for tid, n in bump.items():
                    conn.execute("UPDATE threads SET filtered_parts = filtered_parts + ? WHERE id = ?", (n, tid))
            if apply and started:
                conn.commit()
        except Exception:
            if apply and conn.in_transaction:
                conn.rollback()
            raise
        try:
            if apply and updates:
                truncated = _truncate_wal(conn)
                if report is not None:
                    report["wal_truncated"] = truncated
                conn.execute("VACUUM")
        finally:
            if apply and old_secure is not None:
                conn.execute(f"PRAGMA secure_delete = {int(old_secure)}")
    if report is not None:
        report.setdefault("wal_truncated", True)
    return counts, review


WAL_CHECKPOINT_TRIES = 5
WAL_CHECKPOINT_SLEEP = 0.2


def _truncate_wal(conn: sqlite3.Connection) -> bool:
    """wal_checkpoint(TRUNCATE) until it reports not busy. Old WAL frames survive a busy checkpoint."""
    for attempt in range(WAL_CHECKPOINT_TRIES):
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not row or not row[0]:
            return True
        if attempt < WAL_CHECKPOINT_TRIES - 1:
            time.sleep(WAL_CHECKPOINT_SLEEP)
    return False


def _collect(conn, short_hit, long_scrub, counts, review):
    bump: dict[str, int] = {}
    updates: list[tuple[str, str, int, str | None]] = []  # (table, column, rowid, new value)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    open_threads, open_cards = _open_ids(conn, tables)
    for table, column, mode, thread_col in TARGETS:
        if table not in tables or column not in _columns(conn, table):
            continue
        select = f'SELECT rowid, "{column}"' + (f', "{thread_col}"' if thread_col else "") + f' FROM "{table}" ' \
                 f'WHERE "{column}" IS NOT NULL AND TRIM("{column}") != \'\''
        if table == "labels":
            select = 'SELECT rowid, "value", CASE WHEN subject_kind = \'thread\' THEN subject_id END FROM labels ' \
                     'WHERE "value" IS NOT NULL AND TRIM("value") != \'\''
            thread_col = "subject_id"
        for row in conn.execute(select).fetchall():
            value = row[1]
            if not isinstance(value, str) or value == PLACEHOLDER:
                continue
            tid = row[2] if thread_col else None
            if mode == SHORT:
                category = short_hit(value)
                removed, new = ([category] if category else []), PLACEHOLDER
            else:
                new, removed = long_scrub(value)
                new = new if new is not None else PLACEHOLDER
            if not removed:
                continue
            if tid in open_threads or (table == "cards" and row[0] in open_cards):
                for category in removed:
                    review[category] += 1
                continue
            for category in removed:
                counts[category] += 1
            updates.append((table, column, row[0], new))
            if tid:
                bump[tid] = bump.get(tid, 0) + len(removed)
    return updates, bump


def scan_store(conn: sqlite3.Connection, cfg_or_categories: FilterConfig | tuple[str, ...] | list[str] | None = None,
               *, apply: bool = False) -> dict[str, int]:
    """Count (and with apply=True remove) private text in every stored free-text column.

    Returns the number of removals per category, every category present. apply=False changes nothing.
    Rows of open cards and open threads are left alone (see scan_store_full for their counts).
    """
    return scan_store_full(conn, cfg_or_categories, apply=apply)[0]


def _older_backups(store_dir: Path, current: Path | None) -> int:
    n = 0
    for pattern in BACKUP_DIR_GLOBS:
        for entry in Path(store_dir).glob(pattern):
            files = [entry] if entry.is_file() else [f for f in entry.rglob("*") if f.is_file()]
            n += sum(1 for f in files
                     if not f.name.endswith(("-wal", "-shm", ".lock"))
                     and (current is None or not f.name.startswith(current.name)))
    return n


def scan_with_backup(conn: sqlite3.Connection, store_dir: Path, spec: FilterConfig | tuple[str, ...] | None,
                     *, apply: bool, keep_raw_backup: bool = False) -> dict:
    """Scan; with apply, first write a verified sqlite backup under `<store_dir>/pre-store-scan/`.

    After a verified apply the same scrub is applied to that backup, unless keep_raw_backup, so the backup holds no
    scrubbed text. Reports the count (never names) of other backup files under the store dir to review.
    """
    from . import store  # local: store imports thread_merge, which imports thread_scrub

    result: dict = {"applied": apply}
    target: Path | None = None
    if apply:
        target = store.backup(conn, Path(store_dir) / "pre-store-scan")
        info = store.verify_backup(target)
        if info["integrity"] != "ok":
            target.unlink(missing_ok=True)
            raise CommsError(f"store-scan: backup failed integrity_check ({info['integrity']}); nothing changed",
                             "backup")
        result["backup"] = str(target)
    wal: dict = {}
    counts, review = scan_store_full(conn, spec, apply=apply, report=wal)
    result["counts"], result["needs_review"] = counts, review
    result["wal_truncated"] = wal.get("wal_truncated", True)
    if apply and target is not None:
        result["backup_scrubbed"] = not keep_raw_backup
        if not keep_raw_backup:
            old = sqlite3.connect(target, timeout=15)
            old.row_factory = sqlite3.Row
            try:
                scan_store_full(old, spec, apply=True)
            finally:
                old.close()
            Path(str(target) + ".lock").unlink(missing_ok=True)
            if store.verify_backup(target)["integrity"] != "ok":
                raise CommsError("store-scan: scrubbed backup failed integrity_check", "backup")
    result["older_backup_files"] = _older_backups(Path(store_dir), target)
    return result


def render(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)
