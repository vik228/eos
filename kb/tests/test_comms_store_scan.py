from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from eos_kb.comms import store
from eos_kb.comms.config import FILTER_KINDS, FilterConfig
from eos_kb.comms.errors import CommsError
from eos_kb.comms.store_scan import PLACEHOLDER, scan_store, scan_store_full, scan_with_backup

CFG = FilterConfig(never_store=tuple(FILTER_KINDS), terms={})
WORK = "Please review PR 42. Release is out."


@pytest.fixture
def conn(tmp_path):
    db = store.connect(tmp_path / "comms.sqlite3")
    db.execute("INSERT INTO threads(id, text, title, waiting_trigger, resolution, stakes_reason) VALUES "
               "('T1', 'I am on leave tomorrow. Please review PR 42.', 'Rahul resigned today', "
               "'He is serving notice', 'closed', 'My father is hospitalised')")
    db.execute("INSERT INTO threads(id, text, title) VALUES ('T2', ?, 'Fix the export job')", (WORK,))
    db.execute("INSERT INTO cards(thread_id, body_md, title, action, remark, status) VALUES "
               "('T1', 'Need salary details.\nAction: reply to the asker', 'Family emergency', 'Check loan module', "
               "'EMI is due', 'closed')")
    db.execute("INSERT INTO cards(thread_id, body_md, title, status) VALUES ('T2', ?, 'Release is out', 'open')", (WORK,))
    db.execute("INSERT INTO thread_links(thread_id, other_id, kind, key) VALUES ('T1', 'T2', 'maybe_same', 'my home loan')")
    db.execute("INSERT INTO thread_links(thread_id, other_id, kind, key) VALUES ('T2', 'T1', 'maybe_same', 'PR 42')")
    db.execute("INSERT INTO labels(subject_kind, subject_id, kind, value) VALUES ('thread', 'T1', 'note', 'he has fever')")
    db.execute("INSERT INTO observations(text, category) VALUES ('Her performance review is due', 'x')")
    db.execute("INSERT INTO drafts(thread_id, draft, approved_text) VALUES ('T1', 'Wishing a speedy recovery', NULL)")
    db.execute("INSERT INTO notifications(kind, body) VALUES ('batch', 'Priya got promoted to senior engineer')")
    db.commit()
    return db


def snapshot(db):
    return {t: db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()
            for t in ("threads", "cards", "thread_links", "labels", "observations", "drafts", "notifications")}


def test_dry_run_counts_and_changes_nothing(conn):
    before = [tuple(r) for rows in snapshot(conn).values() for r in rows]
    counts = scan_store(conn, CFG, apply=False)
    assert set(counts) == set(FILTER_KINDS)
    assert counts["leave"] >= 1 and counts["role_change_of_person"] >= 2 and counts["health"] >= 3
    assert counts["family"] >= 1 and counts["personal_finance"] >= 2 and counts["compensation"] >= 1
    assert counts["performance_of_person"] >= 1
    assert [tuple(r) for rows in snapshot(conn).values() for r in rows] == before


def test_apply_removes_private_text_keeps_rows_and_work_text(conn):
    rows_before = {t: len(r) for t, r in snapshot(conn).items()}
    counts = scan_store(conn, CFG, apply=True)
    assert sum(counts.values()) >= 12
    assert {t: len(r) for t, r in snapshot(conn).items()} == rows_before
    t1 = conn.execute("SELECT * FROM threads WHERE id='T1'").fetchone()
    assert t1["text"] == "Please review PR 42."
    assert t1["title"] == PLACEHOLDER and t1["waiting_trigger"] == PLACEHOLDER and t1["stakes_reason"] == PLACEHOLDER
    assert t1["resolution"] == "closed"
    card = conn.execute("SELECT * FROM cards WHERE thread_id='T1'").fetchone()
    assert card["body_md"] == "Action: reply to the asker" and card["title"] == PLACEHOLDER
    assert card["action"] == "Check loan module" and card["remark"] == PLACEHOLDER
    assert conn.execute("SELECT key FROM thread_links WHERE thread_id='T1'").fetchone()[0] == PLACEHOLDER
    assert conn.execute("SELECT value FROM labels").fetchone()[0] == PLACEHOLDER
    assert conn.execute("SELECT body FROM notifications").fetchone()[0] == PLACEHOLDER
    assert conn.execute("SELECT text FROM observations").fetchone()[0] == PLACEHOLDER
    assert conn.execute("SELECT draft FROM drafts").fetchone()[0] == PLACEHOLDER
    assert conn.execute("SELECT filtered_parts FROM threads WHERE id='T1'").fetchone()[0] >= 9


def test_work_text_untouched(conn):
    scan_store(conn, CFG, apply=True)
    t2 = conn.execute("SELECT text, title, filtered_parts FROM threads WHERE id='T2'").fetchone()
    assert tuple(t2) == (WORK, "Fix the export job", 0)
    c2 = conn.execute("SELECT body_md, title FROM cards WHERE thread_id='T2'").fetchone()
    assert tuple(c2) == (WORK, "Release is out")
    assert conn.execute("SELECT key FROM thread_links WHERE thread_id='T2'").fetchone()[0] == "PR 42"


def test_idempotent(conn):
    first = scan_store(conn, CFG, apply=True)
    assert sum(first.values()) > 0
    snap = [tuple(r) for rows in snapshot(conn).values() for r in rows]
    second = scan_store(conn, CFG, apply=True)
    assert sum(second.values()) == 0
    assert [tuple(r) for rows in snapshot(conn).values() for r in rows] == snap


def test_categories_argument_limits_scan(conn):
    counts = scan_store(conn, ("leave",), apply=False)
    assert counts["leave"] >= 1 and sum(v for k, v in counts.items() if k != "leave") == 0
    with pytest.raises(CommsError):
        scan_store(conn, ("nope",), apply=False)


def test_configured_terms_are_scanned(conn):
    cfg = FilterConfig(never_store=("leave",), terms={"leave": ("export job",)})
    counts, review = scan_store_full(conn, cfg, apply=False)
    assert counts["leave"] + review["leave"] >= 2


def test_backup_is_made_before_apply_and_is_scrubbed_too(conn, tmp_path):
    result = scan_with_backup(conn, tmp_path, CFG, apply=True)
    backup = Path(result["backup"])
    assert backup.parent == tmp_path / "pre-store-scan" and backup.name.startswith("comms-")
    old = sqlite3.connect(backup)
    assert "leave tomorrow" not in old.execute("SELECT text FROM threads WHERE id='T1'").fetchone()[0]
    assert old.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    old.close()
    assert conn.execute("SELECT title FROM threads WHERE id='T1'").fetchone()[0] == PLACEHOLDER
    json.dumps(result)  # JSON-safe, counts only
    assert set(result) == {"applied", "backup", "counts", "needs_review", "backup_scrubbed", "older_backup_files",
                           "wal_truncated"}


def test_dry_run_makes_no_backup(conn, tmp_path):
    result = scan_with_backup(conn, tmp_path, CFG, apply=False)
    assert "backup" not in result and not (tmp_path / "pre-store-scan").exists()


def test_cli_store_scan(tmp_path, monkeypatch, capsys):
    from eos_kb.comms import cli, store as st

    monkeypatch.setenv("EOS_COMMS_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EOS_ROOT", str(tmp_path / "repo"))
    db = st.open_store("work")
    db.execute("INSERT INTO threads(id, text) VALUES ('T1', 'I am on leave tomorrow.')")
    db.commit()
    db.close()
    cfg = type("Cfg", (), {"profile": "work", "filters": CFG})()
    monkeypatch.setattr(cli, "_load", lambda profile, config: cfg)
    assert cli.main(["--profile", "work", "store-scan"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] is False and out["counts"]["leave"] == 1
    assert cli.main(["--profile", "work", "store-scan", "--apply"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] is True and Path(out["backup"]).is_file()
    assert "leave tomorrow" not in json.dumps(out)


def _raw_bytes(db_path: Path) -> bytes:
    data = b""
    for suffix in ("", "-wal", "-journal"):
        f = Path(str(db_path) + suffix)
        if f.exists():
            data += f.read_bytes()
    return data


def test_keep_raw_backup_holds_old_text(conn, tmp_path):
    result = scan_with_backup(conn, tmp_path, CFG, apply=True, keep_raw_backup=True)
    old = sqlite3.connect(result["backup"])
    assert "leave tomorrow" in old.execute("SELECT text FROM threads WHERE id='T1'").fetchone()[0]
    old.close()
    assert result["backup_scrubbed"] is False


def _open_rows(db):
    db.execute("INSERT INTO threads(id, text, title, state) VALUES ('T3', 'Rahul resigned. Can you approve the plan?', "
               "'Family emergency approval', 'open_ask')")
    db.execute("INSERT INTO threads(id, text, title, state, resolved_at) VALUES ('T4', 'Salary slip please', 'x', "
               "'open_ask', '2026-12-01T00:00:00Z')")
    db.execute("INSERT INTO threads(id, text, title, state) VALUES ('T5', 'ok', 'fine', 'closed')")
    db.execute("INSERT INTO cards(thread_id, body_md, title, action, status) VALUES "
               "('T5', 'Need salary details.', 'Family emergency', 'Reply to Rahul', 'open')")
    db.commit()


def test_open_cards_and_open_threads_are_never_rewritten(conn):
    _open_rows(conn)
    t3 = tuple(conn.execute("SELECT * FROM threads WHERE id='T3'").fetchone())
    c5 = tuple(conn.execute("SELECT * FROM cards WHERE thread_id='T5'").fetchone())
    counts, review = scan_store_full(conn, CFG, apply=True)
    assert tuple(conn.execute("SELECT * FROM threads WHERE id='T3'").fetchone()) == t3
    assert tuple(conn.execute("SELECT * FROM cards WHERE thread_id='T5'").fetchone()) == c5
    assert sum(review.values()) >= 3 and set(review) == set(FILTER_KINDS)
    # a resolved thread that still says open_ask is not open: scrubbed
    assert conn.execute("SELECT text FROM threads WHERE id='T4'").fetchone()[0] == PLACEHOLDER
    assert sum(counts.values()) >= 12


def test_needs_review_is_reported_in_result_and_counts_only(conn, tmp_path):
    _open_rows(conn)
    result = scan_with_backup(conn, tmp_path, CFG, apply=True)
    assert sum(result["needs_review"].values()) >= 3
    assert "approve the plan" not in json.dumps(result)
    dry = scan_with_backup(conn, tmp_path, CFG, apply=False)
    assert sum(dry["needs_review"].values()) >= 3


def test_removed_text_is_not_left_on_disk(tmp_path):
    path = tmp_path / "secure" / "comms.sqlite3"
    db = store.connect(path)
    secret = "Zebra-Quokka Rahul resigned on the 5th"
    db.execute("INSERT INTO threads(id, text, state) VALUES ('T9', ?, 'closed')", (f"{secret}. Keep this line.",))
    db.commit()
    assert b"Zebra-Quokka" in _raw_bytes(path)
    scan_store(db, CFG, apply=True)
    assert db.execute("SELECT text FROM threads WHERE id='T9'").fetchone()[0] == "Keep this line."
    assert b"Zebra-Quokka" not in _raw_bytes(path)
    db.close()
    assert b"Zebra-Quokka" not in _raw_bytes(path)


def test_scrubbed_backup_holds_no_removed_text_on_disk(tmp_path):
    db = store.connect(tmp_path / "store" / "comms.sqlite3")
    db.execute("INSERT INTO threads(id, text, state) VALUES ('T9', 'Zebra-Quokka Rahul resigned. Keep this.', 'closed')")
    db.commit()
    result = scan_with_backup(db, tmp_path / "store", CFG, apply=True)
    assert b"Zebra-Quokka" not in _raw_bytes(Path(result["backup"]))
    raw = scan_with_backup(db, tmp_path / "store2", CFG, apply=False)
    assert "backup" not in raw


def test_older_backup_files_are_counted(tmp_path):
    db = store.connect(tmp_path / "store" / "comms.sqlite3")
    base = scan_with_backup(db, tmp_path / "store", CFG, apply=False)["older_backup_files"]
    for rel in ("pre-migration-x4/comms.sqlite3", "pre-migration-x5/comms.sqlite3", "backups/comms-1.sqlite3"):
        f = tmp_path / "store" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    result = scan_with_backup(db, tmp_path / "store", CFG, apply=True)
    assert result["older_backup_files"] == base + 3  # the new backup itself is not counted
    assert scan_with_backup(db, tmp_path / "store", CFG, apply=False)["older_backup_files"] == base + 4


def test_read_and_update_share_one_write_transaction(tmp_path, monkeypatch):
    """A concurrent writer is blocked while the scan reads, so it cannot be overwritten."""
    from eos_kb.comms import store_scan

    path = tmp_path / "txn" / "comms.sqlite3"
    db = store.connect(path)
    db.execute("INSERT INTO threads(id, text, state) VALUES ('T1', 'I am on leave tomorrow.', 'closed')")
    db.commit()
    other = sqlite3.connect(path, timeout=0)
    seen: list[str] = []
    real = store_scan._judges

    def judges(spec):
        hit, scrub = real(spec)

        def probing(text):
            try:
                other.execute("UPDATE threads SET title = 'concurrent' WHERE id = 'T1'")
                other.commit()
                seen.append("wrote")
            except sqlite3.OperationalError:
                seen.append("blocked")
            return scrub(text)

        return hit, probing

    monkeypatch.setattr(store_scan, "_judges", judges)
    scan_store(db, CFG, apply=True)
    other.close()
    assert seen and set(seen) == {"blocked"}
    assert db.execute("SELECT title FROM threads WHERE id='T1'").fetchone()[0] is None


def test_cli_keep_raw_backup(tmp_path, monkeypatch, capsys):
    from eos_kb.comms import cli, store as st

    monkeypatch.setenv("EOS_COMMS_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EOS_ROOT", str(tmp_path / "repo"))
    db = st.open_store("work")
    db.execute("INSERT INTO threads(id, text, state) VALUES ('T1', 'I am on leave tomorrow.', 'closed')")
    db.commit()
    db.close()
    cfg = type("Cfg", (), {"profile": "work", "filters": CFG})()
    monkeypatch.setattr(cli, "_load", lambda profile, config: cfg)
    assert cli.main(["--profile", "work", "store-scan", "--apply", "--keep-raw-backup"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["backup_scrubbed"] is False
    old = sqlite3.connect(out["backup"])
    assert "leave tomorrow" in old.execute("SELECT text FROM threads").fetchone()[0]
    old.close()


class _FakeCheckpointConn:
    def __init__(self, busy_for):
        self.busy_for, self.calls = busy_for, 0

    def execute(self, sql):
        assert "wal_checkpoint(TRUNCATE)" in sql
        self.calls += 1
        busy = 1 if self.calls <= self.busy_for else 0

        class _Cur:
            def fetchone(_):
                return (busy, 0, 0)
        return _Cur()


def test_wal_truncate_retries_while_busy(monkeypatch):
    from eos_kb.comms import store_scan
    monkeypatch.setattr(store_scan.time, "sleep", lambda s: None)
    fake = _FakeCheckpointConn(busy_for=2)
    assert store_scan._truncate_wal(fake) is True and fake.calls == 3


def test_wal_truncate_gives_up_after_five_tries(monkeypatch):
    from eos_kb.comms import store_scan
    sleeps = []
    monkeypatch.setattr(store_scan.time, "sleep", sleeps.append)
    fake = _FakeCheckpointConn(busy_for=99)
    assert store_scan._truncate_wal(fake) is False and fake.calls == 5 and len(sleeps) == 4


def test_scan_with_backup_reports_wal_truncated(conn, tmp_path, monkeypatch):
    from eos_kb.comms import store_scan
    assert scan_with_backup(conn, tmp_path, CFG, apply=True)["wal_truncated"] is True
    monkeypatch.setattr(store_scan, "_truncate_wal", lambda c: False)
    db = store.connect(tmp_path / "other.sqlite3")
    db.execute("INSERT INTO threads(id, text, title) VALUES ('T9', 'I am on leave tomorrow.', 'x')")
    db.commit()
    assert scan_with_backup(db, tmp_path / "b", CFG, apply=True)["wal_truncated"] is False
