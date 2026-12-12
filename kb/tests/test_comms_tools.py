from __future__ import annotations

import json
from datetime import timedelta

import pytest
from comms_support import (CHANNEL, LINK, NOW, PROFILE, call, conn, env, seed_conversation, seed_thread, tid_of,
                           ts_of, work_part)  # noqa: F401

from eos_kb.comms.config import comms_config_path
from eos_kb.comms.errors import CommsError
from eos_kb.comms.expiry import expire_text
from eos_kb.comms.tools import dispatch


def thread(conn, tid=tid_of("T1")):
    return dict(conn.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone())


def test_conversation_and_cursor(env, conn):
    seed_conversation(env, conn)
    call(env, conn, "comms_cursor_put", conversation_id=CHANNEL, cursor="1.9")
    row = conn.execute("SELECT * FROM conversations").fetchone()
    assert row["cursor"] == "1.9" and row["last_synced_at"] == "2026-12-10T12:00:00Z"
    seed_conversation(env, conn)  # upsert keeps the cursor
    assert conn.execute("SELECT cursor FROM conversations").fetchone()[0] == "1.9"
    with pytest.raises(CommsError):
        call(env, conn, "comms_cursor_put", conversation_id="C0TEST9999", cursor="x")
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_conversation_upsert", id="C0TEST0002", source="nope", name="n", kind="channel")
    assert exc.value.key == "source"


def test_self_channel_is_ignored(env, conn):
    out = call(env, conn, "comms_conversation_upsert", id="self-dm", source="chat", name="own", kind="dm")
    assert out["excluded"] is True and "excluded" in out["text"]
    row = conn.execute("SELECT watch_state FROM conversations WHERE id = 'self-dm'").fetchone()
    assert row["watch_state"] == "excluded"
    out = call(env, conn, "comms_thread_upsert", conversation_id="self-dm", root_ts=ts_of("T9"), permalink=LINK,
               parts=work_part(), state="info")
    assert out["ignored"] == "self_channel"
    assert conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 0


def test_thread_upsert_filters_and_sets_expiry(env, conn):
    seed_conversation(env, conn)
    parts = [{"text": "I am on leave tomorrow.", "category": "leave"},
             {"text": "Please look at PR 42.", "category": None}]
    out = call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK,
               parts=parts, state="open_ask", author="U0TEST0001", title="PR 42",
               last_activity_at="2026-12-10T15:10:00+05:30")
    row = thread(conn)
    assert out["filtered_parts"] == 1 and row["text"] == "Please look at PR 42."
    assert row["text_expires_at"] == "2027-03-10T12:00:00Z"
    assert row["created_at"] == "2026-12-10T09:40:00Z"
    unsure = [{"text": "Maybe sensitive", "unsure": True}, {"text": "work"}]
    out = call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T2"), permalink=LINK,
               parts=unsure, state="info")
    assert out["dropped_whole"] and thread(conn, tid_of("T2"))["text"] is None


def test_bad_arguments_name_the_field(env, conn):
    seed_conversation(env, conn)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK,
             parts="raw text", state="open_ask")
    assert exc.value.key == "parts"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK,
             parts=work_part(), state="bogus")
    assert exc.value.key == "state"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK,
             parts=work_part())
    assert exc.value.key == "state"


def test_edit_after_expiry_keeps_text_null_but_updates_state(env, conn):
    seed_thread(env, conn)
    later = NOW + timedelta(days=91)
    assert expire_text(conn, now=later) == 1
    assert thread(conn)["text"] is None
    call(env, conn, "comms_thread_upsert", now=later, conversation_id=CHANNEL, root_ts=ts_of("T1"),
         permalink=LINK + tid_of("T1"), parts=work_part("Edited: please review again"), state="answered",
         last_activity_at="2027-03-12T00:00:00Z")
    row = thread(conn)
    assert row["text"] is None and row["state"] == "answered"
    assert row["last_activity_at"] == "2027-03-12T00:00:00Z" and row["permalink"] == LINK + tid_of("T1")


def test_user_reply_checking_keeps_open_done_closes(env, conn):
    seed_thread(env, conn)
    again = dict(conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK, parts=work_part())
    call(env, conn, "comms_thread_upsert", **again, user_reply="Checking now")
    assert thread(conn)["state"] == "open_ask"
    call(env, conn, "comms_thread_upsert", **again, user_reply="done, merged")
    assert thread(conn)["state"] == "closed"


def test_triage_lanes(env, conn):
    seed_thread(env, conn, state="info")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="asks", stakes_level="medium",
         stakes_reason="easy to revert", urgent=True, blocked=True, author_rank=3)
    row = thread(conn)
    assert (row["lane"], row["state"], row["urgent"], row["blocked"], row["author_rank"]) == ("asks", "open_ask", 1, 1, 3)
    assert row["triaged_at"] == "2026-12-10T12:00:00Z"
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane=None)
    row = thread(conn)
    assert row["lane"] is None and row["state"] == "info" and row["urgent"] == 0
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="waiting", owner="Owner")
    assert thread(conn)["state"] == "waiting_on_other"
    for bad in ({"lane": "urgent"}, {"lane": "asks", "stakes_level": "huge"}, {"lane": "asks", "urgent": "yes"}):
        with pytest.raises(CommsError):
            call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), **bad)
    with pytest.raises(CommsError):
        call(env, conn, "comms_triage_put", thread_id="NOPE", lane="asks")


def test_untriaged_listing(env, conn):
    seed_thread(env, conn, tid_of("T1"))
    seed_thread(env, conn, tid_of("T2"))
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane=None)
    out = call(env, conn, "comms_threads", untriaged=True)
    assert [t["id"] for t in out["threads"]] == [tid_of("T2")] and "Can you review PR 42?" in out["text"]


def test_card_put_and_card_with_run_ids(env, conn):
    seed_thread(env, conn)
    conn.execute("INSERT INTO runs(id, job, harness, started_at, agent_run_id) VALUES (7, 'card_research', 'claude', "
                 "'2026-12-10T11:00:00Z', 'agent-run-abc')")
    first = call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=7, body_md="[asks] first", pointers=[LINK])
    second = call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id="7", body_md="[asks] second",
                  replaces=first["card_id"])
    old = call(env, conn, "comms_card", id=first["card_id"])
    new = call(env, conn, "comms_card", id=second["card_id"])
    assert old["card"]["status"] == "superseded" and new["card"]["status"] == "open"
    assert new["run_id"] == 7 and new["agent_run_id"] == "agent-run-abc" and "[asks] second" in new["text"]
    text_run = call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id="20261210-1740-comms-card-ab12", body_md="x",
                    replaces=second["card_id"])
    assert call(env, conn, "comms_card", id=text_run["card_id"])["agent_run_id"] is None
    for bad in (None, "", 0):
        with pytest.raises(CommsError) as exc:
            call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=bad, body_md="x")
        assert exc.value.key == "run_id"
    with pytest.raises(CommsError):
        call(env, conn, "comms_card", id=999)


def test_guess_text_in_draft_is_refused(env, conn):
    seed_thread(env, conn)
    conn.execute("INSERT OR IGNORE INTO case_index(case_id, confirmation) VALUES ('migration-ordering', 'confirmed')")
    call(env, conn, "comms_guess_put", thread_id=tid_of("T1"), predicted_call="Ask for the order to be reversed",
         backing_cases=["migration-ordering"], confidence=0.6)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_draft_record", thread_id=tid_of("T1"), draft="Hi. ask for the ORDER to be reversed, thanks",
             approved_text="Hi.")
    assert exc.value.key == "draft"
    assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
    with pytest.raises(CommsError):
        call(env, conn, "comms_guess_put", thread_id=tid_of("T1"), predicted_call="x", confidence=2)


def test_draft_edit_label_and_unedited_draft(env, conn):
    seed_thread(env, conn)
    call(env, conn, "comms_draft_record", thread_id=tid_of("T1"), draft="Order is fine.", approved_text="Order is fine.")
    assert conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 0
    call(env, conn, "comms_draft_record", thread_id=tid_of("T1"), draft="Order is fine.",
         approved_text="Order is fine, but add a rollback step.")
    label = dict(conn.execute("SELECT * FROM labels").fetchone())
    assert (label["source"], label["kind"], label["subject_id"]) == ("draft_edit", "draft_edit", tid_of("T1"))
    assert "-Order is fine." in label["value"] and "+Order is fine, but add a rollback step." in label["value"]


def test_explicit_label(env, conn):
    out = call(env, conn, "comms_label", subject_kind="thread", subject_id=tid_of("T1"), kind="urgent_ok", value="yes")
    row = conn.execute("SELECT * FROM labels WHERE id = ?", (out["label_id"],)).fetchone()
    assert row["source"] == "explicit"
    assert call(env, conn, "comms_labels", last=1)["labels"][0]["id"] == out["label_id"]


@pytest.mark.parametrize(("outcome", "state", "closed"), [
    ("replied", "closed", True), ("done", "closed", True), ("dismissed", "open_ask", False),
    ("not_mine", "open_ask", False)])
def test_resolve(env, conn, outcome, state, closed):
    seed_thread(env, conn)
    card = call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="b")["card_id"]
    call(env, conn, "comms_resolve", card_id=card, outcome=outcome)
    row = thread(conn)
    assert row["state"] == state and row["resolution"] == outcome and row["resolved_at"] == "2026-12-10T12:00:00Z"
    assert conn.execute("SELECT status FROM cards").fetchone()[0] == "resolved"
    assert call(env, conn, "comms_pending")["total"] == 0


def test_resolve_rejects_bad_input(env, conn):
    with pytest.raises(CommsError):
        call(env, conn, "comms_resolve", card_id=1, outcome="replied")
    with pytest.raises(CommsError):
        call(env, conn, "comms_resolve", card_id=1, outcome="sent")


def test_status_reads_runs_and_counts_caps_in_delivery_timezone(env, conn):
    rows = [  # job, harness, started_at, status
        ("sync", "claude", "2026-12-09T17:00:00Z", "ok"),      # 22:30 IST on the 9th: not today
        ("sync", "claude", "2026-12-09T20:00:00Z", "ok"),      # 01:30 IST on the 10th: today
        ("light_check", "claude", "2026-12-10T08:00:00Z", "skipped_cap"),
        ("light_check", "claude", "2026-12-10T09:00:00Z", "ok"),
        ("triage", "codex", "2026-12-10T10:00:00Z", None),
    ]
    conn.executemany("INSERT INTO runs(job, harness, started_at, status) VALUES (?,?,?,?)", rows)
    out = call(env, conn, "comms_status")
    assert out["caps"]["claude"] == {"used": 2, "cap": 200} and out["caps"]["codex"] == {"used": 1, "cap": 20}
    last = {r["job"]: r for r in out["last_runs"]}
    assert last["sync"]["started_at"] == "2026-12-09T20:00:00Z" and last["light_check"]["status"] == "ok"


def test_sitting_lists_open_unexpired_items(env, conn):
    conn.executemany("INSERT INTO sitting_queue(kind, subject_id, priority, created_at, expires_at, done_at) "
                     "VALUES (?,?,?,?,?,?)", [
        ("label", "a", 1, "2026-12-01T00:00:00Z", None, None),
        ("label", "b", 5, "2026-12-02T00:00:00Z", "2027-01-01T00:00:00Z", None),
        ("label", "old", 9, "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z", None),
        ("label", "done", 9, "2026-11-01T00:00:00Z", None, "2026-12-05T00:00:00Z")])
    assert [i["subject_id"] for i in call(env, conn, "comms_sitting")["items"]] == ["b", "a"]


def test_dispatch_checks_names_and_arguments(env):
    for bad in ({"now": "x"}, {"environ": {}}, {"conn": 1}, {"nope": 1}):
        with pytest.raises(CommsError):
            dispatch(PROFILE, "comms_pending", bad, environ=env)
    with pytest.raises(CommsError):
        dispatch(PROFILE, "comms_send", {}, environ=env)
    out = dispatch(PROFILE, "comms_pending", {}, environ=env)
    assert out["total"] == 0 and json.dumps(out)


def test_missing_config_is_a_comms_error(tmp_path, env):
    with pytest.raises(CommsError):
        dispatch("personal", "comms_status", {}, environ=env)


def test_name_match_never_excludes_or_flips_watch_state(env, conn):
    # self_channel is "self-dm"; an agent upsert with that NAME on another id is a normal row
    out = call(env, conn, "comms_conversation_upsert", id="C0TEST0077", source="chat", name="self-dm", kind="dm")
    assert "excluded" not in out
    assert conn.execute("SELECT watch_state FROM conversations WHERE id = 'C0TEST0077'").fetchone()[0] == "watched"
    from eos_kb.comms import runner
    from eos_kb.comms.argcheck import config as load_config
    assert runner.allowed_targets(conn, load_config(PROFILE, env)) == {"self-dm"}
    # a watched channel keeps its state when upserted under the self name, and an excluded one stays excluded
    call(env, conn, "comms_conversation_upsert", id="C0TEST0077", source="chat", name="self-dm", kind="dm",
         watch_state="muted")
    assert conn.execute("SELECT watch_state FROM conversations WHERE id = 'C0TEST0077'").fetchone()[0] == "watched"
    conn.execute("INSERT INTO conversations(id, source, name, kind, watch_state) "
                 "VALUES ('D0TEST0002','chat','x','dm','excluded')")
    call(env, conn, "comms_conversation_upsert", id="D0TEST0002", source="chat", name="x", kind="dm")
    assert conn.execute("SELECT watch_state FROM conversations WHERE id = 'D0TEST0002'").fetchone()[0] == "excluded"
    # threads of a name-matched, watched row are stored
    out = call(env, conn, "comms_thread_upsert", conversation_id="C0TEST0077", root_ts=ts_of("T5"),
               permalink=LINK, parts=work_part(), state="info")
    assert "ignored" not in out
    conn.execute("INSERT INTO conversations(id, source, name, kind, watch_state) "
                 "VALUES ('D0TEST0003','chat','other','dm','excluded')")
    out = call(env, conn, "comms_thread_upsert", conversation_id="D0TEST0003", root_ts=ts_of("T6"),
               permalink=LINK, parts=work_part(), state="info")
    assert out["ignored"] == "self_channel"
    assert conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 1


def test_card_written_after_thread_expired_is_cleared_by_next_expiry(env, conn):
    seed_thread(env, conn)
    later = NOW + timedelta(days=91)
    assert expire_text(conn, now=later) == 1
    conn.execute("INSERT INTO cards(thread_id, created_at, body_md) VALUES (?, ?, 'late body')", (tid_of("T1"), "2027-03-11T00:00:00Z"))
    assert expire_text(conn, now=later) == 0
    assert conn.execute("SELECT body_md FROM cards WHERE thread_id = ?", (tid_of("T1"),)).fetchone()[0] is None


def test_thread_needs_a_known_conversation(env, conn):
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_thread_upsert", conversation_id="C0TEST7777", root_ts=ts_of("T1"), permalink=LINK,
             parts=work_part(), state="info")
    assert exc.value.key == "conversation_id" and "comms_conversation_upsert" in str(exc.value)


def add_term(env, word="flu"):
    path = comms_config_path(PROFILE, env)
    path.write_text(path.read_text().replace("    - health\n", f"    - health: [{word}]\n"))
    return word


def test_title_with_configured_term_is_dropped(env, conn):
    word = add_term(env)
    seed_conversation(env, conn)
    out = call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK,
               parts=work_part(), state="open_ask", title=f"About {word} request")
    row = thread(conn)
    assert row["title"] is None and out["title_dropped"] and row["filtered_parts"] == 1
    call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T2"), permalink=LINK,
         parts=work_part(), state="open_ask", title="Review PR 42")
    assert thread(conn, tid_of("T2"))["title"] == "Review PR 42"


def test_card_body_with_configured_term_is_refused(env, conn):
    word = add_term(env)
    seed_thread(env, conn)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md=f"Ask: they mention {word}.")
    assert exc.value.key == "body_md" and word not in str(exc.value)
    assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="Ask: review PR 42.")


def test_expiry_clears_title_card_body_and_old_notifications(env, conn):
    seed_thread(env, conn)
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="Ask: review PR 42.")
    conn.execute("INSERT INTO notifications(kind, sent_at, item_ids_json, channel, body) VALUES "
                 "('batch', '2026-01-01T00:00:00Z', '[1]', 'self-dm', 'old body'), "
                 "('batch', '2027-03-05T00:00:00Z', '[1]', 'self-dm', 'new body')")
    assert expire_text(conn, now=NOW + timedelta(days=91), window_days=90) == 1
    assert thread(conn)["title"] is None and thread(conn)["text"] is None
    assert conn.execute("SELECT body_md FROM cards").fetchone()[0] is None
    bodies = [r[0] for r in conn.execute("SELECT body FROM notifications ORDER BY id")]
    assert bodies == [None, "new body"]
    assert "(card text expired)" in call(env, conn, "comms_card", id=1)["text"]


def test_triage_without_lane_keeps_the_thread_open(env, conn):
    seed_thread(env, conn)
    out = call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), urgent=True, stakes_level="high", stakes_reason="blocked")
    row = thread(conn)
    assert out["urgent"] and row["urgent"] == 1 and row["stakes_level"] == "high"
    assert row["state"] == "open_ask" and row["lane"] is None and row["triaged_at"] is None
    assert [t["id"] for t in call(env, conn, "comms_threads", untriaged=True)["threads"]] == [tid_of("T1")]
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="asks")  # lane given: normal triage
    assert thread(conn)["triaged_at"] is not None and thread(conn)["urgent"] == 0
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), blocked=True)  # only blocked changes
    assert thread(conn)["blocked"] == 1 and thread(conn)["lane"] == "asks"


def test_needs_card_listing(env, conn):
    for tid in (tid_of("T1"), tid_of("T2"), tid_of("T3"), tid_of("T4")):
        seed_thread(env, conn, tid)
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="asks")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T2"), lane="asks")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T3"), lane="asks")
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T2"), run_id=1, body_md="card")
    conn.execute("UPDATE threads SET state = 'closed' WHERE id = ?", (tid_of("T3"),))
    out = call(env, conn, "comms_threads", needs_card=True)
    assert [t["id"] for t in out["threads"]] == [tid_of("T1")]  # T4 untriaged, T2 has a card, T3 closed
    cid = conn.execute("SELECT id FROM cards").fetchone()[0]
    call(env, conn, "comms_resolve", card_id=cid, outcome="dismissed")
    assert [t["id"] for t in call(env, conn, "comms_threads", needs_card=True)["threads"]] == [tid_of("T1")]  # T2 resolved
    conn.execute("UPDATE cards SET status = 'superseded'")  # a card that is no longer open does not count
    assert [t["id"] for t in call(env, conn, "comms_threads", needs_card=True)["threads"]] == [tid_of("T1")]


def test_urgent_preview(env, conn):
    assert call(env, conn, "comms_urgent_preview")["thread_ids"] == []
    seed_thread(env, conn)
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), urgent=True)
    out = call(env, conn, "comms_urgent_preview")
    assert out["thread_ids"] == [tid_of("T1")] and f"{tid_of('T1')}: Urgent: Thread T1" in out["text"]
    call(env, conn, "comms_notification_record", kind="urgent", item_ids=[tid_of("T1")], channel="self-dm", body="x")
    assert call(env, conn, "comms_urgent_preview")["thread_ids"] == []


def test_sync_skip_records_why_a_watched_conversation_was_not_read(env, conn):
    out = call(env, conn, "comms_sync_skip", run_id=7, conversation_id="C0TEST0102", reason="channel_not_found")
    assert out["conversation_id"] == "C0TEST0102"
    row = conn.execute("SELECT run_id, conversation_id, reason FROM sync_skips").fetchone()
    assert tuple(row) == (7, "C0TEST0102", "channel_not_found")
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_sync_skip", run_id=7, conversation_id="C0TEST0102", reason="x" * 201)
    assert exc.value.key == "reason"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_sync_skip", run_id=0, conversation_id="C0TEST0102", reason="x")
    assert exc.value.key == "run_id"


def test_sync_skip_reason_with_configured_term_is_refused(env, conn):
    word = add_term(env)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_sync_skip", run_id=7, conversation_id="C0TEST0102", reason=f"{word} thread")
    assert exc.value.key == "reason" and word not in str(exc.value)


def test_every_dispatched_result_carries_text(env, conn):
    """The MCP reply is built from "text"; a data-only result (comms_observation_put) must still have it."""
    conn.execute("INSERT INTO case_index(case_id, confirmation) VALUES ('case-one', 'confirmed')")
    conn.commit()
    out = dispatch(PROFILE, "comms_observation_put",
                   {"text": "checks first", "category": "reasoning_style", "case_ref": "case-one"}, environ=env)
    assert json.loads(out["text"])["confirmed_cases"] == ["case-one"] and out["observation_id"] == 1
