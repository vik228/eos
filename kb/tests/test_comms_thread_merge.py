from __future__ import annotations

import json
import sqlite3

import pytest

from eos_kb.comms import store
from eos_kb.comms.errors import StoreError
from eos_kb.comms.thread_merge import merge_report, merge_threads

C = "C0TEST0101"
K = f"{C}:1700000000.000100"           # real root of thread one
REPLY = f"{C}:1700000500.000200"       # a reply ts that also roots a different thread
OTHER = f"{C}:1700009999.000300"
LINK_ROOT = f"https://example.slack.com/archives/{C}/p1700000000000100"
LINK_REPLY = f"https://example.slack.com/archives/{C}/p1700000500000200?thread_ts=1700000000.000100&cid={C}"
LINK_G2 = f"https://example.slack.com/archives/{C}/p1700000500000200"


def v5_store(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    for version, script in store.MIGRATIONS[:5]:
        conn.executescript(script)
        conn.execute("INSERT INTO schema_version VALUES (?, 'x')", (version,))
    conn.commit()
    return conn


def thread(conn, tid, **kw):
    kw = {"conversation_id": C, "state": "open_ask", "lane": "digest", **kw, "id": tid}
    conn.execute(f"INSERT INTO threads({','.join(kw)}) VALUES ({','.join('?' * len(kw))})", tuple(kw.values()))


def card(conn, tid, status, body="Reconnect the mailbox."):
    return conn.execute("INSERT INTO cards(thread_id, created_at, body_md, status) VALUES (?,?,?,?)",
                        (tid, "2026-12-01T10:00:00Z", body, status)).lastrowid


def seeded(path):
    conn = v5_store(path)
    thread(conn, K, root_ts="1700000000.000100", permalink=LINK_ROOT, last_activity_at="2026-12-01T10:00:00Z",
           triaged_at="2026-12-01T10:05:00Z", text="Please reconnect the mailbox", title="Mailbox",
           resolved_at="2026-12-01T11:00:00Z", resolution="done", state="closed", created_at="2026-12-01T09:00:00Z")
    thread(conn, f"{C}-1700000000000100", root_ts="1700000000000100", last_activity_at="2026-12-01T10:00:00Z",
           triaged_at="2026-12-01T12:00:00Z", urgent=1, owner="Asha")
    thread(conn, f"chat-{C}-1700000000.000100", root_ts="x", permalink=LINK_REPLY,
           last_activity_at="2026-12-01T09:30:00Z")
    thread(conn, REPLY, root_ts="1700000500.000200", permalink=LINK_REPLY, last_activity_at="2026-12-01T09:40:00Z")
    thread(conn, "thr-other-slug", root_ts="1700000500.000200", permalink=LINK_G2, text="Second thread",
           last_activity_at="2026-12-01T09:50:00Z")
    thread(conn, OTHER, root_ts="1700009999.000300", permalink=f"https://example.slack.com/archives/{C}/p1700009999000300")
    c1 = card(conn, K, "resolved")
    c2 = card(conn, f"{C}-1700000000000100", "open")
    c3 = card(conn, f"chat-{C}-1700000000.000100", "open")
    card(conn, REPLY, "superseded")
    card(conn, "thr-other-slug", "open")
    conn.execute("INSERT INTO guesses(thread_id, predicted_call) VALUES (?, 'reply')", (f"{C}-1700000000000100",))
    conn.execute("INSERT INTO drafts(thread_id, card_id, draft) VALUES (?, '3', 'hi')", (f"chat-{C}-1700000000.000100",))
    conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value) VALUES ('thread', ?, 'rank', 'fine')", (K,))
    conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value) VALUES ('thread', 'thr-other-slug', 'rank', 'fine')")
    conn.execute("INSERT INTO labels(subject_kind, subject_id, kind, value) VALUES ('case', ?, 'x', 'y')", (K,))
    conn.execute("INSERT INTO sitting_queue(kind, subject_id, klass) VALUES ('low_rank_sample', ?, 2)", (f"{C}-1700000000000100",))
    conn.execute("INSERT INTO notifications(kind, item_ids_json) VALUES ('urgent', ?)",
                 (json.dumps([K, f"{C}-1700000000000100", "thr-other-slug"]),))
    conn.commit()
    return conn, (c1, c2, c3)


def migrated(tmp_path):
    conn, cards = seeded(tmp_path / "c.sqlite3")
    conn.close()
    return store.connect(tmp_path / "c.sqlite3"), cards


def test_v5_store_with_data_migrates(tmp_path):
    conn, (c1, c2, c3) = migrated(tmp_path)
    assert store.schema_version(conn) == 9
    ids = {r["id"] for r in conn.execute("SELECT id FROM threads")}
    assert ids == {K, REPLY, OTHER}
    root = conn.execute("SELECT * FROM threads WHERE id = ?", (K,)).fetchone()
    assert root["state"] == "closed" and root["resolved_at"] and root["resolution"] == "done"  # resolution beats later triaged_at
    assert root["urgent"] == 0 and root["owner"] == "Asha" and root["root_ts"] == "1700000000.000100"
    assert root["created_at"] == "2026-12-01T09:00:00Z" and root["triaged_at"] == "2026-12-01T12:00:00Z"
    assert root["text"] == "Please reconnect the mailbox" and root["permalink"] == LINK_ROOT
    assert [r["thread_id"] for r in conn.execute("SELECT thread_id FROM guesses")] == [K]
    assert [r["thread_id"] for r in conn.execute("SELECT thread_id FROM drafts")] == [K]
    labels = {(r["subject_kind"], r["subject_id"]) for r in conn.execute("SELECT * FROM labels")}
    assert labels == {("thread", K), ("thread", REPLY), ("case", K)}
    assert conn.execute("SELECT subject_id FROM sitting_queue").fetchone()[0] == K
    assert json.loads(conn.execute("SELECT item_ids_json FROM notifications").fetchone()[0]) == [K, REPLY]
    status = {r["id"]: (r["status"], r["merged_into"]) for r in conn.execute("SELECT * FROM cards")}
    assert status[c1] == ("resolved", None)
    assert status[c2] == ("merged", c1) and status[c3] == ("merged", c1)
    assert conn.execute("SELECT COUNT(*) FROM cards WHERE thread_id = ? AND status = 'open'", (REPLY,)).fetchone()[0] == 1
    aliases = {r["alias_id"]: r["canonical_id"] for r in conn.execute("SELECT * FROM thread_aliases")}
    assert aliases == {f"{C}-1700000000000100": K, f"chat-{C}-1700000000.000100": K, "thr-other-slug": REPLY}
    assert "idx_cards_one_open" in {r[1] for r in conn.execute("PRAGMA index_list(cards)")}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO cards(thread_id, status) VALUES (?, 'open')", (REPLY,))
    report = merge_report(conn)
    assert len(report["aliases"]) == 3 and {c["id"] for c in report["merged_cards"]} == {c2, c3}


def test_reply_ts_row_is_merged_into_root_not_other_thread(tmp_path):
    conn, _ = migrated(tmp_path)
    # the reply-ts row text/permalink belonged to the root thread; the other thread keeps its own text
    assert conn.execute("SELECT text FROM threads WHERE id = ?", (REPLY,)).fetchone()[0] == "Second thread"


def test_different_threads_same_channel_never_merge(tmp_path):
    conn, _ = migrated(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE conversation_id = ?", (C,)).fetchone()[0] == 3


def _pair(tmp_path, **second):
    conn = v5_store(tmp_path / "p.sqlite3")
    conn.executescript(store.MIGRATIONS[5][1])  # schema only; the merge is called directly
    thread(conn, K, root_ts="1700000000.000100", **second.pop("first"))
    thread(conn, f"{C}-1700000000000100", root_ts="1700000000000100", **second)
    conn.commit()
    return conn


def test_triaged_at_alone_never_reopens_resolved(tmp_path):
    conn = _pair(tmp_path, first={"state": "closed", "resolved_at": "2026-12-01T11:00:00Z",
                                  "resolution": "done", "last_activity_at": "2026-12-01T10:00:00Z"},
                 triaged_at="2026-12-02T00:00:00Z", last_activity_at="2026-12-01T10:00:00Z")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    row = conn.execute("SELECT state, resolved_at FROM threads").fetchall()
    assert len(row) == 1 and row[0]["state"] == "closed" and row[0]["resolved_at"]


def test_later_real_message_beats_older_resolution(tmp_path):
    conn = _pair(tmp_path, first={"state": "closed", "resolved_at": "2026-12-01T11:00:00Z",
                                  "resolution": "done", "last_activity_at": "2026-12-01T10:00:00Z"},
                 state="open_ask", last_activity_at="2026-12-01T13:00:00Z")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    row = conn.execute("SELECT state, resolved_at, resolution FROM threads").fetchone()
    assert (row["state"], row["resolved_at"], row["resolution"]) == ("open_ask", None, None)


def test_open_threads_keep_newest_open_card(tmp_path):
    conn = _pair(tmp_path, first={"last_activity_at": "2026-12-01T10:00:00Z"})
    a = card(conn, K, "open")
    b = card(conn, f"{C}-1700000000000100", "open")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    st = {r["id"]: (r["status"], r["merged_into"]) for r in conn.execute("SELECT * FROM cards")}
    assert st == {a: ("merged", b), b: ("open", None)}


def test_idempotent(tmp_path):
    conn, _ = migrated(tmp_path)
    before = [tuple(r) for r in conn.execute("SELECT * FROM threads ORDER BY id")]
    cards = [tuple(r) for r in conn.execute("SELECT * FROM cards ORDER BY id")]
    aliases = [tuple(r) for r in conn.execute("SELECT * FROM thread_aliases ORDER BY alias_id")]
    merge_threads(conn, "2030-01-01T00:00:00Z")
    conn.commit()
    assert before == [tuple(r) for r in conn.execute("SELECT * FROM threads ORDER BY id")]
    assert cards == [tuple(r) for r in conn.execute("SELECT * FROM cards ORDER BY id")]
    assert aliases == [tuple(r) for r in conn.execute("SELECT * FROM thread_aliases ORDER BY alias_id")]


def test_failure_rolls_back_to_version_5(tmp_path, monkeypatch):
    conn, _ = seeded(tmp_path / "c.sqlite3")
    conn.close()

    def boom(c, now):
        c.execute("DELETE FROM threads")
        raise RuntimeError("boom")

    monkeypatch.setitem(store.PYTHON_STEPS, 6, boom)
    with pytest.raises(StoreError, match="migration 6 failed"):
        store.connect(tmp_path / "c.sqlite3")
    raw = sqlite3.connect(tmp_path / "c.sqlite3")
    assert store.schema_version(raw) == 5
    assert raw.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 6
    assert "thread_aliases" not in {r[0] for r in raw.execute("SELECT name FROM sqlite_master")}


def test_scrub_removes_availability_sentence(tmp_path):
    conn = v5_store(tmp_path / "s.sqlite3")
    thread(conn, K, root_ts="1700000000.000100", text="Reconnect the mailbox. Owner Asha is out. Reply after.",
           title="Mailbox | Ravi is away tomorrow", filtered_parts=1)
    card(conn, K, "open", "Ask: reconnect.\nOwner Asha is out.\nNext: reply.")
    conn.commit()
    conn.close()
    conn = store.connect(tmp_path / "s.sqlite3")
    t = conn.execute("SELECT * FROM threads").fetchone()
    assert t["text"] == "Reconnect the mailbox. Reply after." and t["title"] == "Mailbox"
    assert t["filtered_parts"] == 4
    assert conn.execute("SELECT body_md FROM cards").fetchone()[0] == "Ask: reconnect.\nNext: reply."


def test_replay_mailbox_reconnect_shape(tmp_path):
    ts = "1700000000.000100"
    conn = v5_store(tmp_path / "r.sqlite3")
    a, b, c = f"{C}:{ts}", f"{C}-{ts}", f"chat-{C}-{ts}"
    thread(conn, a, root_ts=ts, text="Please reconnect my mailbox", state="closed",
           resolved_at="2026-12-01T11:00:00Z", resolution="done", last_activity_at="2026-12-01T10:00:00Z")
    thread(conn, b, root_ts=ts, last_activity_at="2026-12-01T10:00:00Z", triaged_at="2026-12-02T10:00:00Z")
    thread(conn, c, root_ts=ts, last_activity_at="2026-12-01T10:00:00Z", triaged_at="2026-12-03T10:00:00Z")
    done = card(conn, a, "resolved")
    o1, o2 = card(conn, b, "open"), card(conn, c, "open")
    conn.commit()
    conn.close()
    conn = store.connect(tmp_path / "r.sqlite3")
    rows = conn.execute("SELECT id, state FROM threads").fetchall()
    assert [tuple(r) for r in rows] == [(a, "closed")]
    st = {r["id"]: (r["status"], r["merged_into"]) for r in conn.execute("SELECT * FROM cards")}
    assert st == {done: ("resolved", None), o1: ("merged", done), o2: ("merged", done)}


def test_untriaged_later_reply_does_not_hide_open_ask(tmp_path):
    conn = _pair(tmp_path, first={"state": "open_ask", "lane": "asks", "last_activity_at": "2026-12-01T10:00:00Z"},
                 state="info", lane=None, last_activity_at="2026-12-01T12:00:00Z")
    cid = card(conn, K, "open")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    row = conn.execute("SELECT state, lane, last_activity_at FROM threads").fetchone()
    assert (row["state"], row["lane"], row["last_activity_at"]) == ("open_ask", "asks", "2026-12-01T12:00:00Z")
    assert conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()[0] == "open"


def test_scrub_leaves_other_categories_untouched(tmp_path):
    conn = v5_store(tmp_path / "u.sqlite3")
    text = "Release is out. We diagnosed the timeout. Ownership transferred to the platform team."
    thread(conn, K, root_ts="1700000000.000100", text=text, title="Performance issue on tracking API")
    card(conn, K, "open", text)
    conn.commit()
    conn.close()
    conn = store.connect(tmp_path / "u.sqlite3")
    t = conn.execute("SELECT * FROM threads").fetchone()
    assert t["text"] == text and t["title"] == "Performance issue on tracking API" and t["filtered_parts"] == 0
    assert conn.execute("SELECT body_md FROM cards").fetchone()[0] == text


def test_dismissed_on_one_row_does_not_close_other_rows_open_card(tmp_path):
    conn = _pair(tmp_path, first={"state": "open_ask", "lane": "asks", "resolved_at": "2026-12-01T12:00:00Z",
                                  "resolution": "dismissed", "last_activity_at": "2026-12-01T10:00:00Z"},
                 state="open_ask", lane="asks", last_activity_at="2026-12-01T11:00:00Z")
    a = card(conn, K, "resolved")
    b = card(conn, f"{C}-1700000000000100", "open")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    row = conn.execute("SELECT state, resolved_at, resolution FROM threads").fetchone()
    assert (row["state"], row["resolved_at"], row["resolution"]) == ("open_ask", None, None)
    assert conn.execute("SELECT status FROM cards WHERE id = ?", (b,)).fetchone()[0] == "open"
    note = conn.execute("SELECT * FROM labels WHERE kind = 'merge_note'").fetchone()
    assert (note["subject_kind"], note["subject_id"], note["source"]) == ("thread", K, "merge")
    assert note["value"] == f"{K}: dismissed at 2026-12-01T12:00:00Z not carried: another row of the thread has an open card"


def test_dismissed_applies_when_no_other_row_has_an_open_card(tmp_path):
    conn = _pair(tmp_path, first={"state": "open_ask", "lane": "asks", "resolved_at": "2026-12-01T12:00:00Z",
                                  "resolution": "dismissed", "last_activity_at": "2026-12-01T10:00:00Z"},
                 last_activity_at="2026-12-01T11:00:00Z")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    row = conn.execute("SELECT resolved_at, resolution FROM threads").fetchone()
    assert (row["resolved_at"], row["resolution"]) == ("2026-12-01T12:00:00Z", "dismissed")
    assert conn.execute("SELECT COUNT(*) FROM labels WHERE kind = 'merge_note'").fetchone()[0] == 0


def test_older_resolution_not_carried_is_noted(tmp_path):
    conn = _pair(tmp_path, first={"state": "closed", "resolved_at": "2026-12-01T10:30:00Z", "resolution": "replied",
                                  "last_activity_at": "2026-12-01T10:00:00Z"},
                 state="closed", resolved_at="2026-12-01T11:00:00Z", resolution="done",
                 last_activity_at="2026-12-01T10:00:00Z")
    merge_threads(conn, "2026-12-12T00:00:00Z")
    assert conn.execute("SELECT resolution FROM threads").fetchone()[0] == "done"
    notes = [r["value"] for r in conn.execute("SELECT value FROM labels WHERE kind = 'merge_note'")]
    assert len(notes) == 1 and notes[0].startswith(f"{K}: replied at 2026-12-01T10:30:00Z not carried")


def test_malformed_permalink_yields_no_key(tmp_path):
    from eos_kb.comms.thread_merge import thread_key
    row = {"id": "weird", "conversation_id": C, "root_ts": None, "permalink": "http://[bad/archives/x/p1700000000000100"}
    assert thread_key(row) is None


def test_sitting_repoint_does_not_depend_on_row_order(tmp_path):
    conn = _pair_for_chain(tmp_path)
    merge_threads(conn, "2026-12-12T00:00:00Z")
    rows = [(r["subject_id"], r["done_at"]) for r in conn.execute("SELECT * FROM sitting_queue WHERE kind = 'low_rank_sample' ORDER BY id")]
    assert rows == [(REPLY, None), (K, None)]


def _pair_for_chain(tmp_path):
    conn = v5_store(tmp_path / "o.sqlite3")
    conn.executescript(store.MIGRATIONS[5][1])
    thread(conn, K, root_ts="1700000000.000100", permalink=LINK_ROOT)
    thread(conn, REPLY, root_ts="1700000500.000200", permalink=LINK_REPLY)  # reply row of K
    thread(conn, "thr-other-slug", root_ts="1700000500.000200", permalink=LINK_G2)  # real root REPLY
    # the first row moves onto an id that the second row (not yet moved) still uses
    conn.execute("INSERT INTO sitting_queue(kind, subject_id, klass) VALUES ('low_rank_sample', 'thr-other-slug', 2)")
    conn.execute("INSERT INTO sitting_queue(kind, subject_id, klass) VALUES ('low_rank_sample', ?, 2)", (REPLY,))
    conn.execute("INSERT INTO sitting_queue(kind, subject_id, klass) VALUES ('case_confirm', ?, 2)", (REPLY,))
    conn.commit()
    return conn


def test_only_urgent_notifications_and_thread_sitting_kinds_are_repointed(tmp_path):
    conn = _pair_for_chain(tmp_path)
    conn.execute("INSERT INTO notifications(kind, item_ids_json) VALUES ('batch', ?)", (json.dumps(["thr-other-slug"]),))
    merge_threads(conn, "2026-12-12T00:00:00Z")
    assert conn.execute("SELECT item_ids_json FROM notifications").fetchone()[0] == '["thr-other-slug"]'
    assert conn.execute("SELECT subject_id FROM sitting_queue WHERE kind = 'case_confirm'").fetchone()[0] == REPLY
