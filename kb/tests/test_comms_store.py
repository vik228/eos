from __future__ import annotations

import multiprocessing
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from eos_kb.comms import store
from eos_kb.comms.errors import StoreError
from eos_kb.comms.expiry import expire_text

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
LATEST = store.MIGRATIONS[-1][0]


@pytest.fixture
def env(tmp_path):
    return {"HOME": str(tmp_path / "home"), "EOS_ROOT": str(tmp_path / "repo"),
            "EOS_COMMS_STATE_ROOT": str(tmp_path / "state")}


def columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_fresh_db_reaches_latest(tmp_path):
    conn = store.connect(tmp_path / "s" / "comms.sqlite3")
    assert store.schema_version(conn) == LATEST >= 2
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert {"author", "title", "blocked", "author_rank", "created_at", "triaged_at",
            "resolved_at", "resolution"} <= columns(conn, "threads")
    assert {"status", "agent_run_id", "items_touched", "attempt"} <= columns(conn, "runs")
    assert "body" in columns(conn, "notifications") and "approved_text" in columns(conn, "drafts")
    assert "cursor" in columns(conn, "conversations") and "last_synced_at" in columns(conn, "conversations")
    assert store.migrate(conn) == LATEST  # idempotent


def test_forward_only(tmp_path):
    path = tmp_path / "comms.sqlite3"
    conn = store.connect(path)
    with conn:
        conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (?, 'x')", (LATEST + 5,))
    conn.close()
    with pytest.raises(StoreError):
        store.connect(path)


def test_legacy_db_upgrades_and_keeps_rows(tmp_path):
    path = tmp_path / "comms.sqlite3"
    raw = sqlite3.connect(path)
    raw.executescript(store.MIGRATIONS[0][1])
    raw.execute("INSERT INTO schema_version VALUES (1, 'old')")
    raw.execute("INSERT INTO threads(id, state, permalink) VALUES ('T1', 'open_ask', 'https://example.slack.com/p1')")
    raw.commit()
    raw.close()
    conn = store.connect(path)
    assert store.schema_version(conn) == LATEST
    row = conn.execute("SELECT state, permalink, blocked, author FROM threads WHERE id='T1'").fetchone()
    assert tuple(row) == ("open_ask", "https://example.slack.com/p1", 0, None)


def test_store_path_env_expansion(env, tmp_path):
    assert store.store_path("work", env) == tmp_path / "state" / "work" / "comms.sqlite3"
    env["EOS_COMMS_STATE_ROOT"] = "~/s1"
    assert store.store_path("work", env) == tmp_path / "home" / "s1" / "work" / "comms.sqlite3"
    env["EOS_COMMS_STATE_ROOT"] = "$HOME/s2"
    assert store.store_path("work", env) == tmp_path / "home" / "s2" / "work" / "comms.sqlite3"
    del env["EOS_COMMS_STATE_ROOT"]
    assert store.store_path("work", env) == tmp_path / "home" / ".local/share/eos/comms/work/comms.sqlite3"


def test_store_path_refuses_inside_repo(env, tmp_path):
    env["EOS_COMMS_STATE_ROOT"] = str(tmp_path / "repo" / "state")
    with pytest.raises(StoreError) as info:
        store.store_path("work", env)
    assert info.value.key == "store_path"


def test_backup_restore(env, tmp_path):
    conn = store.open_store("work", env)
    with conn:
        conn.execute("INSERT INTO threads(id, state) VALUES ('T1', 'open_ask'), ('T2', 'info')")
        conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value, source) "
                     "VALUES ('thread', 'T1', 'urgent', 'yes', 'explicit')")
    target = store.backup(conn, tmp_path / "backups", now=NOW, environ=env)
    assert target.name == "comms-20261210T120000Z.sqlite3"
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    report = store.verify_backup(target)
    assert report["integrity"] == "ok" and report["version"] == LATEST
    assert report["tables"]["threads"] == 2 and report["tables"]["labels"] == 1
    restored = sqlite3.connect(target)
    assert restored.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 2


def test_backup_refuses_inside_repo(env, tmp_path):
    conn = store.open_store("work", env)
    with pytest.raises(StoreError):
        store.backup(conn, tmp_path / "repo" / "b", environ=env)


def test_verify_backup_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(StoreError):
        store.verify_backup(bad)


def test_concurrent_writers(tmp_path):
    path = tmp_path / "comms.sqlite3"
    store.connect(path).close()
    errors: list[Exception] = []

    def writer(prefix: str):
        try:
            conn = store.connect(path)
            for i in range(50):
                with conn:
                    conn.execute("INSERT INTO threads(id, state) VALUES (?, 'info')", (f"{prefix}{i}",))
            conn.close()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(p,)) for p in "ab"]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert store.connect(path).execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 100


def test_iso_utc():
    assert store.iso(NOW) == "2026-12-10T12:00:00Z"
    ist = NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert store.iso(ist) == "2026-12-10T12:00:00Z"
    with pytest.raises(ValueError):
        store.iso(datetime(2026, 1, 1))


def test_expire_text_keeps_identity(tmp_path):
    conn = store.connect(tmp_path / "comms.sqlite3")
    with conn:
        conn.executemany(
            "INSERT INTO threads(id, state, permalink, text, text_expires_at) VALUES (?, ?, ?, ?, ?)",
            [("old", "open_ask", "https://example.slack.com/old", "secret", store.iso(NOW - timedelta(days=1))),
             ("edge", "info", "https://example.slack.com/edge", "x", store.iso(NOW)),
             ("new", "open_ask", "https://example.slack.com/new", "keep", store.iso(NOW + timedelta(days=1))),
             ("none", "info", None, None, store.iso(NOW - timedelta(days=9)))],
        )
    assert expire_text(conn, now=NOW) == 2
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM threads")}
    assert rows["old"]["text"] is None and rows["old"]["state"] == "open_ask"
    assert rows["old"]["permalink"] == "https://example.slack.com/old"
    assert rows["edge"]["text"] is None
    assert rows["new"]["text"] == "keep"
    assert expire_text(conn, now=NOW) == 0


def _open_worker(path: str, start, out) -> None:
    start.wait()
    try:
        conn = store.connect(Path(path))
        out.put(("ok", store.schema_version(conn)))
        conn.close()
    except Exception as exc:  # pragma: no cover
        out.put(("error", repr(exc)))


def test_parallel_first_open_is_safe(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    for trial in range(10):
        path = tmp_path / f"t{trial}" / "comms.sqlite3"
        start, out = ctx.Event(), ctx.Queue()
        procs = [ctx.Process(target=_open_worker, args=(str(path), start, out)) for _ in range(3)]
        [p.start() for p in procs]
        start.set()
        results = [out.get(timeout=60) for _ in procs]
        [p.join(timeout=60) for p in procs]
        assert results == [("ok", LATEST)] * 3, results
