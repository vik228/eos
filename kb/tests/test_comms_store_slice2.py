from __future__ import annotations

import sqlite3

import pytest

from eos_kb.comms import store

NEW_TABLES = {"risk_index", "case_fts", "case_proposals", "reindex_errors", "observation_cases",
              "autonomy_grants", "autonomy_events", "self_confirmations", "sittings"}
NEW_COLUMNS = {
    "case_index": {"scope", "risk_links_json", "pending_proposal_id", "error"},
    "subdecision_index": {"case_seq", "date", "options", "kind", "confirmation", "proposal_id"},
    "shadow": {"case_id", "proposal_id", "created_at", "source"},
    "sitting_queue": {"klass", "outcome", "sitting_id", "note"},
    "guesses": {"created_at", "case_kind"},
    "threads": {"conflicts_with"},
}


def columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")}


def test_fts5_available():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(body)")


def test_fresh_store_includes_version_4(tmp_path):
    conn = store.connect(tmp_path / "comms.sqlite3")
    assert store.schema_version(conn) == store.MIGRATIONS[-1][0] >= 4 == store.MIGRATIONS[3][0]
    assert NEW_TABLES <= tables(conn)
    for table, cols in NEW_COLUMNS.items():
        assert cols <= columns(conn, table), table
    conn.execute("INSERT INTO case_fts(ref, ref_kind, body) VALUES ('c1', 'case', 'vendor payment terms')")
    assert conn.execute("SELECT ref FROM case_fts WHERE case_fts MATCH 'payment'").fetchone()[0] == "c1"
    assert conn.execute("SELECT klass FROM sitting_queue").fetchall() == []


def test_version_3_store_migrates_keeping_rows(tmp_path):
    path = tmp_path / "comms.sqlite3"
    raw = sqlite3.connect(path, isolation_level=None)
    for version, script in store.MIGRATIONS[:3]:
        for statement in store._statements(script):
            raw.execute(statement)
        raw.execute("INSERT INTO schema_version(version, applied_at) VALUES (?, 'old')", (version,))
    raw.execute("INSERT INTO threads(id, lane) VALUES ('T-asha', 'asks')")
    raw.execute("INSERT INTO shadow(case_kind, agent_would_confirm) VALUES ('explicit', 1)")
    raw.execute("INSERT INTO sitting_queue(kind, subject_id) VALUES ('guess_unclear', '1')")
    raw.close()
    conn = store.connect(path)
    assert store.schema_version(conn) == store.MIGRATIONS[-1][0] >= 4
    assert tuple(conn.execute("SELECT lane, conflicts_with FROM threads WHERE id='T-asha'").fetchone()) == ("asks", None)
    assert tuple(conn.execute("SELECT case_kind, agent_would_confirm, proposal_id, source FROM shadow").fetchone()) \
        == ("explicit", 1, None, None)
    assert tuple(conn.execute("SELECT klass, outcome FROM sitting_queue").fetchone()) == (4, None)


def test_open_sitting_subject_is_unique(tmp_path):
    conn = store.connect(tmp_path / "comms.sqlite3")
    add = "INSERT INTO sitting_queue(kind, subject_id, created_at) VALUES ('case_confirm', 'p1', 'x')"
    conn.execute(add)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(add)
    conn.execute("INSERT INTO sitting_queue(kind, subject_id) VALUES ('guess_unclear', 'p1')")  # other kind
    conn.execute("UPDATE sitting_queue SET done_at='y' WHERE kind='case_confirm'")
    conn.execute(add)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(add)
    assert conn.execute("SELECT COUNT(*) FROM sitting_queue WHERE kind='case_confirm'").fetchone()[0] == 2
