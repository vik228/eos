from __future__ import annotations

import fcntl
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from eos_kb.paths import eos_root

from .errors import StoreError

_MIGRATION_1 = """
CREATE TABLE schema_version(version INTEGER PRIMARY KEY, applied_at TEXT);
CREATE TABLE conversations(id TEXT PRIMARY KEY, source TEXT, name TEXT, kind TEXT, cursor TEXT,
    last_synced_at TEXT, watch_state TEXT);
CREATE TABLE threads(id TEXT PRIMARY KEY, conversation_id TEXT, root_ts TEXT, permalink TEXT,
    state TEXT, lane TEXT, urgent INTEGER NOT NULL DEFAULT 0, stakes_level TEXT, stakes_reason TEXT,
    owner TEXT, last_activity_at TEXT, text TEXT, text_expires_at TEXT,
    filtered_parts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE cards(id INTEGER PRIMARY KEY, thread_id TEXT, run_id INTEGER, created_at TEXT,
    body_md TEXT, pointers_json TEXT, status TEXT);
CREATE TABLE guesses(id INTEGER PRIMARY KEY, thread_id TEXT, predicted_call TEXT,
    backing_cases_json TEXT, confidence REAL, real_call TEXT, score TEXT, scored_by TEXT,
    scored_at TEXT);
CREATE TABLE labels(id INTEGER PRIMARY KEY, subject_kind TEXT, subject_id TEXT, kind TEXT,
    value TEXT, source TEXT, created_at TEXT);
CREATE TABLE observations(id INTEGER PRIMARY KEY, text TEXT, category TEXT, case_ref TEXT,
    count INTEGER NOT NULL DEFAULT 1, first_seen_at TEXT, last_seen_at TEXT);
CREATE TABLE case_index(case_id TEXT PRIMARY KEY, path TEXT, topic TEXT, people_json TEXT,
    keywords_json TEXT, confirmation TEXT, latest_subdecision_id TEXT, updated_at TEXT);
CREATE TABLE subdecision_index(id TEXT PRIMARY KEY, case_id TEXT, question TEXT, call TEXT,
    valid_from TEXT, superseded_by TEXT);
CREATE TABLE sitting_queue(id INTEGER PRIMARY KEY, kind TEXT, subject_id TEXT, priority INTEGER,
    created_at TEXT, expires_at TEXT, done_at TEXT);
CREATE TABLE notifications(id INTEGER PRIMARY KEY, kind TEXT, sent_at TEXT, item_ids_json TEXT,
    channel TEXT);
CREATE TABLE runs(id INTEGER PRIMARY KEY, job TEXT, harness TEXT, model TEXT, started_at TEXT,
    ended_at TEXT, exit INTEGER, tokens_in INTEGER, tokens_out INTEGER, note TEXT);
CREATE TABLE shadow(id INTEGER PRIMARY KEY, case_kind TEXT, agent_would_confirm INTEGER,
    user_decision TEXT, decided_at TEXT);
"""

_MIGRATION_2 = """
ALTER TABLE threads ADD COLUMN author TEXT;
ALTER TABLE threads ADD COLUMN title TEXT;
ALTER TABLE threads ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0;
ALTER TABLE threads ADD COLUMN author_rank INTEGER NOT NULL DEFAULT 0;
ALTER TABLE threads ADD COLUMN created_at TEXT;
ALTER TABLE threads ADD COLUMN triaged_at TEXT;
ALTER TABLE threads ADD COLUMN resolved_at TEXT;
ALTER TABLE threads ADD COLUMN resolution TEXT;
ALTER TABLE runs ADD COLUMN status TEXT;
ALTER TABLE runs ADD COLUMN agent_run_id TEXT;
ALTER TABLE runs ADD COLUMN items_touched INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;
ALTER TABLE notifications ADD COLUMN body TEXT;
CREATE TABLE drafts(id INTEGER PRIMARY KEY, thread_id TEXT, card_id TEXT, draft TEXT,
    approved_text TEXT, created_at TEXT);
CREATE INDEX idx_threads_lane_state ON threads(lane, state);
CREATE INDEX idx_threads_text_expires_at ON threads(text_expires_at);
CREATE INDEX idx_runs_job_started_at ON runs(job, started_at);
CREATE INDEX idx_cards_thread_id ON cards(thread_id);
"""

# Why a sync run did not read a watched conversation. The runner reads these per run id.
_MIGRATION_3 = """
CREATE TABLE sync_skips(id INTEGER PRIMARY KEY, run_id INTEGER, conversation_id TEXT, reason TEXT,
    created_at TEXT);
CREATE INDEX idx_sync_skips_run_id ON sync_skips(run_id);
"""

# Slice 2: case library (cases, sub-decisions, risks, FTS), decisions lane, guesses, sitting,
# shadow and autonomy state.
_MIGRATION_4 = """
ALTER TABLE case_index ADD COLUMN scope TEXT;
ALTER TABLE case_index ADD COLUMN risk_links_json TEXT;
ALTER TABLE case_index ADD COLUMN pending_proposal_id TEXT;
ALTER TABLE case_index ADD COLUMN error TEXT;
ALTER TABLE subdecision_index ADD COLUMN case_seq INTEGER;
ALTER TABLE subdecision_index ADD COLUMN date TEXT;
ALTER TABLE subdecision_index ADD COLUMN options TEXT;
ALTER TABLE subdecision_index ADD COLUMN kind TEXT;
ALTER TABLE subdecision_index ADD COLUMN confirmation TEXT;
ALTER TABLE subdecision_index ADD COLUMN proposal_id TEXT;
CREATE INDEX idx_subdecision_case ON subdecision_index(case_id);
CREATE TABLE risk_index(id TEXT PRIMARY KEY, title TEXT, body TEXT, linked_cases_json TEXT);
CREATE VIRTUAL TABLE case_fts USING fts5(ref UNINDEXED, ref_kind UNINDEXED, body);
CREATE TABLE case_proposals(proposal_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, target TEXT NOT NULL,
    state TEXT NOT NULL, case_kind TEXT, new_kinds_json TEXT);
CREATE TABLE reindex_errors(path TEXT PRIMARY KEY, error TEXT NOT NULL);
CREATE TABLE observation_cases(observation_id INTEGER NOT NULL, case_id TEXT NOT NULL,
    PRIMARY KEY(observation_id, case_id));
ALTER TABLE shadow ADD COLUMN case_id TEXT;
ALTER TABLE shadow ADD COLUMN proposal_id TEXT;
ALTER TABLE shadow ADD COLUMN created_at TEXT;
ALTER TABLE shadow ADD COLUMN source TEXT;
CREATE UNIQUE INDEX idx_shadow_proposal ON shadow(proposal_id);
CREATE TABLE autonomy_grants(case_kind TEXT PRIMARY KEY, granted_at TEXT NOT NULL, revoked_at TEXT);
CREATE TABLE autonomy_events(id INTEGER PRIMARY KEY, case_kind TEXT NOT NULL, action TEXT NOT NULL,
    at TEXT NOT NULL);
CREATE TABLE self_confirmations(proposal_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, case_kind TEXT NOT NULL,
    confirmed_at TEXT NOT NULL, sampled INTEGER NOT NULL DEFAULT 0);
ALTER TABLE sitting_queue ADD COLUMN klass INTEGER NOT NULL DEFAULT 4;
ALTER TABLE sitting_queue ADD COLUMN outcome TEXT;
ALTER TABLE sitting_queue ADD COLUMN sitting_id INTEGER;
ALTER TABLE sitting_queue ADD COLUMN note TEXT;
CREATE UNIQUE INDEX idx_sitting_open_subject ON sitting_queue(kind, subject_id) WHERE done_at IS NULL;
CREATE TABLE sittings(id INTEGER PRIMARY KEY, opened_at TEXT NOT NULL, local_day TEXT NOT NULL,
    closed_at TEXT);
ALTER TABLE guesses ADD COLUMN created_at TEXT;
ALTER TABLE guesses ADD COLUMN case_kind TEXT;
ALTER TABLE threads ADD COLUMN conflicts_with TEXT;
"""

# Shared layer (slice 3). seed_claims: interview answers, always stored as stated.
# claim_evidence: later mining support or contradiction, never resolved by an agent.
# observation_matches: one row per side of a cross-side match the user marked at a terminal;
# it holds no text from the other side. shared_match_runs: when this side last took part in a match.
_MIGRATION_5 = """
CREATE TABLE seed_claims(id INTEGER PRIMARY KEY, category TEXT NOT NULL, question TEXT,
    statement TEXT NOT NULL, scope TEXT, support TEXT NOT NULL DEFAULT 'stated' CHECK(support = 'stated'),
    created_at TEXT NOT NULL);
CREATE TABLE claim_evidence(id INTEGER PRIMARY KEY, claim_id INTEGER NOT NULL REFERENCES seed_claims(id),
    relation TEXT NOT NULL CHECK(relation IN ('observed', 'contradicts')), case_ref TEXT NOT NULL,
    note TEXT, created_at TEXT NOT NULL);
CREATE INDEX idx_claim_evidence_claim_id ON claim_evidence(claim_id);
CREATE TABLE observation_matches(id INTEGER PRIMARY KEY, match_id TEXT NOT NULL UNIQUE,
    observation_id INTEGER NOT NULL REFERENCES observations(id), other_profile TEXT NOT NULL,
    matched_at TEXT NOT NULL);
CREATE TABLE shared_match_runs(id INTEGER PRIMARY KEY, ran_at TEXT NOT NULL, other_profile TEXT NOT NULL);
"""

# One canonical thread id per real thread. thread_aliases maps an old id to the canonical one (used
# only to word errors, never to redirect a write). cards.status 'merged' is a duplicate card closed by
# the merge. The one-open-card index is created by the Python step after the merge (see below).
_MIGRATION_6 = """
CREATE TABLE thread_aliases(alias_id TEXT PRIMARY KEY, canonical_id TEXT NOT NULL, merged_at TEXT NOT NULL);
CREATE INDEX idx_thread_aliases_canonical ON thread_aliases(canonical_id);
ALTER TABLE threads ADD COLUMN last_read_at TEXT;
ALTER TABLE cards ADD COLUMN merged_into INTEGER;
"""

# Matters and card fields. matter_id: on a secondary thread, the primary thread of its matter (NULL = not a
# secondary). waiting_trigger: what will make it the user's turn. thread_links: one row per linked pair
# (kind same_matter: thread_id is the secondary; maybe_same: thread_id is the lexically smaller id).
_MIGRATION_7 = """
ALTER TABLE threads ADD COLUMN matter_id TEXT;
ALTER TABLE threads ADD COLUMN waiting_trigger TEXT;
ALTER TABLE cards ADD COLUMN title TEXT;
ALTER TABLE cards ADD COLUMN action TEXT;
ALTER TABLE cards ADD COLUMN remark TEXT;
CREATE TABLE thread_links(id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, other_id TEXT NOT NULL,
    kind TEXT NOT NULL, key TEXT, created_at TEXT, run_id TEXT);
CREATE UNIQUE INDEX idx_thread_links_pair ON thread_links(thread_id, other_id);
CREATE INDEX idx_thread_links_other ON thread_links(other_id);
"""

# Card provenance. reads_json: the threads the card job said it read, as given (JSON list), so the runner can
# check them against the run's real tool calls. format_version: the card format that wrote the row (NULL = a
# card written before versions; such a card is rewritten by the card job, see tools_read.comms_threads).
_MIGRATION_8 = """
ALTER TABLE cards ADD COLUMN reads_json TEXT;
ALTER TABLE cards ADD COLUMN format_version INTEGER;
"""

# What the card job checked (or could not check): a JSON list of {what, result} or {what, not_checked}.
_MIGRATION_9 = """
ALTER TABLE cards ADD COLUMN checks_json TEXT;
"""

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, _MIGRATION_1), (2, _MIGRATION_2), (3, _MIGRATION_3), (4, _MIGRATION_4), (5, _MIGRATION_5),
    (6, _MIGRATION_6), (7, _MIGRATION_7), (8, _MIGRATION_8), (9, _MIGRATION_9))


def _migration_6_step(conn: sqlite3.Connection, now: str) -> None:
    from .thread_merge import run_migration_6

    run_migration_6(conn, now)


def _migration_7_step(conn: sqlite3.Connection, now: str) -> None:
    """Repair the lane/state mismatch: a waiting_on_other thread in the asks lane goes to waiting when it
    has an owner, else it becomes an open_ask (an ask is never hidden). waiting + open_ask is left alone."""
    conn.execute("UPDATE threads SET lane = 'waiting' WHERE state = 'waiting_on_other' AND lane = 'asks' "
                 "AND owner IS NOT NULL")
    conn.execute("UPDATE threads SET state = 'open_ask', lane = CASE WHEN lane = 'decisions' THEN 'decisions' "
                 "ELSE 'asks' END WHERE state = 'waiting_on_other' AND owner IS NULL")


# A migration may also run a Python step after its SQL script, inside the same transaction.
PYTHON_STEPS = {6: _migration_6_step, 7: _migration_7_step}


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _repo_root(environ: Mapping[str, str]) -> Path:
    configured = environ.get("EOS_ROOT")
    return (Path(configured).expanduser() if configured else eos_root()).resolve()


def _refuse_inside_repo(path: Path, environ: Mapping[str, str], key: str) -> None:
    if path.expanduser().resolve().is_relative_to(_repo_root(environ)):
        raise StoreError(f"{key}: {path} is inside the EOS repo", key)


def store_path(profile: str, environ: Mapping[str, str] | None = None) -> Path:
    env = _env(environ)
    home = str(Path(env.get("HOME", str(Path.home()))).expanduser())
    configured = env.get("EOS_COMMS_STATE_ROOT")
    if configured:
        if configured == "~" or configured.startswith("~/"):
            configured = home + configured[1:]
        root = Path(configured.replace("$HOME", home)).expanduser()
    else:
        root = Path(home) / ".local" / "share" / "eos" / "comms"
    path = root / profile / "comms.sqlite3"
    _refuse_inside_repo(path, env, "store_path")
    return path


def schema_version(conn: sqlite3.Connection) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(row[0] or 0)


def _statements(script: str) -> list[str]:
    out: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def migrate(conn: sqlite3.Connection) -> int:
    latest = MIGRATIONS[-1][0]
    for version, script in MIGRATIONS:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE")  # write lock first, then re-read the version inside it
        try:
            current = schema_version(conn)
            if current > latest:
                raise StoreError(f"store is at schema version {current}, newer than known {latest}",
                                 "schema_version")
            if version <= current:
                conn.execute("ROLLBACK")
                continue
            for statement in _statements(script):
                conn.execute(statement)
            applied = iso(utc_now())
            step = PYTHON_STEPS.get(version)
            if step is not None:
                step(conn, applied)
            conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (?, ?)", (version, applied))
            conn.execute("COMMIT")
        except StoreError:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise StoreError(f"migration {version} failed: {exc}", "schema_version") from exc
        except Exception as exc:  # a Python step failed: nothing is recorded, version stays put
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise StoreError(f"migration {version} failed: {exc}", "schema_version") from exc
    return schema_version(conn)


@contextmanager
def _file_lock(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _file_lock(path):
        conn = sqlite3.connect(path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            migrate(conn)
        except Exception:
            conn.close()
            raise
        os.chmod(path, 0o600)
    return conn


def open_store(profile: str, environ: Mapping[str, str] | None = None) -> sqlite3.Connection:
    return connect(store_path(profile, environ))


def _table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [row[0] for row in rows]


def backup(conn: sqlite3.Connection, dest_dir: Path, *, now: datetime | None = None,
           environ: Mapping[str, str] | None = None) -> Path:
    dest_dir = Path(dest_dir)
    _refuse_inside_repo(dest_dir, _env(environ), "backup_dir")
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = (now or utc_now()).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = dest_dir / f"comms-{stamp}.sqlite3"
    target.unlink(missing_ok=True)
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    os.chmod(target, 0o600)
    return target


def verify_backup(path: Path) -> dict:
    try:
        conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise StoreError(f"cannot open backup: {exc}", "backup") from exc
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        counts = {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                  for name in _table_names(conn)}
        return {"integrity": integrity, "version": schema_version(conn), "tables": counts}
    except sqlite3.Error as exc:
        raise StoreError(f"backup is not a valid store: {exc}", "backup") from exc
    finally:
        conn.close()
