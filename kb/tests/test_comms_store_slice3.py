"""Store migration 5 (slice 3, shared layer) on top of slice 2's version 4, with data in it."""

from __future__ import annotations

import sqlite3

from eos_kb.comms import store
from eos_kb.comms.observations import backed_observations, confirmed_case_ids

SLICE3_TABLES = {"seed_claims", "claim_evidence", "observation_matches", "shared_match_runs"}
# Slice 2 tables with a row each, so the upgrade has data to keep.
SLICE2_ROWS = {
    "threads": "INSERT INTO threads(id, lane, conflicts_with) VALUES ('T-asha', 'asks', 'T-other')",
    "case_index": "INSERT INTO case_index(case_id, path, confirmation, scope, error) VALUES "
                  "('release-freeze', 'projects/comms/cases/release-freeze.md', 'confirmed', 'releases', NULL)",
    "observations": "INSERT INTO observations(id, text, category, case_ref, count, first_seen_at, last_seen_at) "
                    "VALUES (7, 'checks the constraint first', 'reasoning_style', 'release-freeze', 1, "
                    "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
    "observation_cases": "INSERT INTO observation_cases(observation_id, case_id) VALUES (7, 'release-freeze')",
    "case_proposals": "INSERT INTO case_proposals(proposal_id, case_id, target, state) VALUES "
                      "('p1', 'release-freeze', 'projects/comms/cases/release-freeze.md', 'promoted')",
    "sittings": "INSERT INTO sittings(id, opened_at, local_day) VALUES (1, '2026-12-01T00:00:00Z', '2026-12-01')",
    "sitting_queue": "INSERT INTO sitting_queue(kind, subject_id, klass, sitting_id, created_at) VALUES "
                     "('guess_unclear', '1', 3, 1, '2026-12-01T00:00:00Z')",
    "guesses": "INSERT INTO guesses(thread_id, predicted_call, case_kind, created_at) VALUES "
               "('T-asha', 'ship after the freeze', 'explicit', '2026-12-01T00:00:00Z')",
    "autonomy_grants": "INSERT INTO autonomy_grants(case_kind, granted_at) VALUES ('explicit', '2026-12-01')",
}


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def counts(conn):
    return {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in SLICE2_ROWS}


def slice2_store(path):
    raw = sqlite3.connect(path, isolation_level=None)
    for version, script in store.MIGRATIONS[:4]:
        for statement in store._statements(script):
            raw.execute(statement)
        raw.execute("INSERT INTO schema_version(version, applied_at) VALUES (?, 'slice2')", (version,))
    for sql in SLICE2_ROWS.values():
        raw.execute(sql)
    assert not SLICE3_TABLES & tables(raw)
    return raw


def test_migration_5_is_the_shared_layer():
    assert [v for v, _ in store.MIGRATIONS] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert "seed_claims" in store.MIGRATIONS[4][1] and "seed_claims" not in store.MIGRATIONS[3][1]


def test_version_4_store_with_data_upgrades_to_latest(tmp_path):
    path = tmp_path / "comms.sqlite3"
    raw = slice2_store(path)
    before = counts(raw)
    raw.close()
    assert set(before.values()) == {1}

    conn = store.connect(path)
    assert store.schema_version(conn) == 9
    assert [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert counts(conn) == before
    assert SLICE3_TABLES <= tables(conn)
    assert all(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0 for t in SLICE3_TABLES)
    assert tuple(conn.execute("SELECT lane, conflicts_with FROM threads").fetchone()) == ("asks", "T-other")
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # Slice 3 reads slice 2's case index and observation links on the upgraded store.
    assert confirmed_case_ids(conn, ["release-freeze", "missing"]) == {"release-freeze"}
    assert [r["id"] for r in backed_observations(conn, ["reasoning_style"])] == [7]
    conn.execute("INSERT INTO observation_matches(match_id, observation_id, other_profile, matched_at) "
                 "VALUES ('m1', 7, 'personal', '2026-12-02T00:00:00Z')")
    conn.close()

    again = store.connect(path)  # a second open is a no-op
    assert store.schema_version(again) == 9 and counts(again) == before
