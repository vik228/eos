"""Thread identity, reply rules, the reopen guard and the one-card-per-thread rule (synthetic data only)."""

from __future__ import annotations

import pytest
from comms_support import CHANNEL, NOW, call, conn, env, seed_thread, tid_of, ts_of, work_part  # noqa: F401

from eos_kb.comms.errors import CommsError
from eos_kb.comms.lanes import apply_reply

TS = "1765000000.000200"
TID = f"{CHANNEL}:{TS}"
LATER = "2026-12-10T13:00:00Z"


def upsert(env, conn, **extra):
    args = dict(conversation_id=CHANNEL, root_ts=TS, permalink="https://example.slack.com/x", parts=work_part())
    args.update(extra)
    return call(env, conn, "comms_thread_upsert", **args)


def row(conn, tid=TID):
    return dict(conn.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone())


def seeded(env, conn, **extra):
    return seed_thread(env, conn, TID, last_activity_at="2026-12-10T10:00:00Z", **extra)


def card(env, conn, **extra):
    args = dict(thread_id=TID, run_id=1, body_md="[asks] review PR 42", live_state="state not checked")
    args.update(extra)
    return call(env, conn, "comms_card_put", **args)


@pytest.mark.parametrize("variant", [f"chat-{CHANNEL}-{TS}", f"{CHANNEL}-{TS}", TS, f"slack:{CHANNEL}:{TS}",
                                     f"chat:{CHANNEL}:{TS}", f"thread-{CHANNEL}-{TS.replace('.', '')}"])
def test_non_canonical_id_is_refused_and_names_the_canonical_one(env, conn, variant):
    seed_thread(env, conn, "T0")
    with pytest.raises(CommsError) as exc:
        upsert(env, conn, id=variant, state="open_ask")
    assert exc.value.key == "id" and TID in str(exc.value)
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (TID,)).fetchone()[0] == 0


def test_id_is_built_by_the_tool_and_a_canonical_id_is_accepted(env, conn):
    seed_thread(env, conn, "T0")
    assert upsert(env, conn, state="open_ask")["id"] == TID
    assert upsert(env, conn, id=TID)["id"] == TID
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (TID,)).fetchone()[0] == 1


def test_every_upsert_of_an_existing_thread_sets_last_read_at(env, conn):
    seeded(env, conn)
    assert row(conn)["last_read_at"] is None
    upsert(env, conn)
    assert row(conn)["last_read_at"] == "2026-12-10T12:00:00Z"


def test_asker_confirmation_closes_the_thread(env, conn):
    seeded(env, conn)
    upsert(env, conn, reply_by="asker", reply_text="fixed, thanks!")
    assert row(conn)["state"] == "closed"


def test_keep_open_words_keep_it_open(env, conn):
    seeded(env, conn)
    upsert(env, conn, reply_by="user", reply_text="checking now")
    assert row(conn)["state"] == "open_ask"
    upsert(env, conn, reply_by="asker", reply_text="still checking, not fixed yet")
    assert row(conn)["state"] == "open_ask"
    upsert(env, conn, user_reply="done, merged")  # the older user_reply arg still works
    assert row(conn)["state"] == "closed"


def test_user_reply_without_close_words_marks_the_ask_answered(env, conn):
    seeded(env, conn)
    out = upsert(env, conn, reply_by="user", reply_text="Use the second option")
    assert out["state"] == "answered" and row(conn)["state"] == "answered"
    assert "Use the second option" not in str(row(conn))  # reply_text is never stored


def test_delegation_moves_the_ask_to_waiting_with_an_owner(env, conn):
    seeded(env, conn)
    call(env, conn, "comms_triage_put", thread_id=TID, lane="asks")
    upsert(env, conn, reply_by="user", reply_text="Ravi, can you take this?", handover_to="Ravi")
    first = row(conn)
    assert (first["state"], first["lane"], first["owner"]) == ("waiting_on_other", "waiting", "Ravi")
    assert first["triaged_at"] is not None
    upsert(env, conn, reply_by="other", reply_text="Looking at it", handover_to="Ravi")
    assert row(conn)["state"] == "waiting_on_other"
    assert [t["id"] for t in call(env, conn, "comms_threads", lane="asks")["threads"]] == []
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_triage_put", thread_id=TID, lane="asks")
    assert "waiting on Ravi" in str(exc.value) and "lane waiting" in str(exc.value)
    upsert(env, conn, reply_by="other", reply_text="merged, thanks")
    assert row(conn)["state"] == "closed"


def test_other_person_picking_up_the_ask_makes_it_waiting(env, conn):
    seeded(env, conn)
    upsert(env, conn, reply_by="other", reply_text="I will take this", handover_to="Asha")
    r = row(conn)
    assert (r["state"], r["lane"], r["owner"]) == ("waiting_on_other", "waiting", "Asha")


def test_apply_reply_is_pure():
    assert apply_reply("open_ask", by="asker", text="works now") == ("closed", None, None)
    assert apply_reply("open_ask", by="user", text="done, but still checking") == ("open_ask", None, None)
    assert apply_reply("closed", by="other", text="x", handover_to="Ravi") == ("closed", None, None)


def test_closed_thread_stays_closed_without_a_newer_message(env, conn):
    seeded(env, conn)
    upsert(env, conn, reply_by="asker", reply_text="fixed")
    out = upsert(env, conn, state="open_ask")
    assert out["state"] == "closed" and "kept closed: no message newer than the close" in out["text"].lower()
    out = upsert(env, conn, state="open_ask", last_activity_at="2026-12-10T10:00:00Z")  # not newer
    assert out["state"] == "closed"
    out = upsert(env, conn, state="open_ask", last_activity_at=LATER)  # newer, but no reply from asker or user
    assert out["state"] == "closed"
    out = upsert(env, conn, state="open_ask", last_activity_at=LATER, reply_by="other", reply_text="ok thanks")
    assert out["state"] == "closed"
    out = upsert(env, conn, last_activity_at=LATER, reply_by="asker", reply_text="still broken")  # no explicit state
    assert out["state"] == "closed"
    out = upsert(env, conn, state="open_ask", last_activity_at="2026-12-10T14:00:00Z", reply_by="asker",
                 reply_text="still broken")  # a kept-closed save still records its activity, so this must be newer
    assert out["state"] == "open_ask" and row(conn)["state"] == "open_ask"


def test_resolved_thread_is_not_reopened_by_a_stale_save(env, conn):
    seeded(env, conn)
    call(env, conn, "comms_triage_put", thread_id=TID, lane="asks")
    cid = card(env, conn)["card_id"]
    call(env, conn, "comms_resolve", card_id=cid, outcome="dismissed")
    assert upsert(env, conn, state="open_ask", last_activity_at="2026-12-10T11:00:00Z")["kept_closed"] is True
    assert upsert(env, conn, state="open_ask", last_activity_at="2026-12-11T11:00:00Z")["kept_closed"] is True
    out = upsert(env, conn, state="open_ask", last_activity_at="2026-12-11T12:00:00Z", reply_by="asker",
                 reply_text="can you look again?")
    assert out["state"] == "open_ask" and row(conn)["resolved_at"] is None
    note = conn.execute("SELECT * FROM labels WHERE kind = 'reopen_note'").fetchone()
    assert note["source"] == "reopen" and note["subject_id"] == TID
    assert note["value"] == "dismissed at 2026-12-10T12:00:00Z reopened by a newer message"


def test_dismissed_thread_is_not_reopened_by_a_chatty_reply(env, conn):
    seeded(env, conn)
    call(env, conn, "comms_triage_put", thread_id=TID, lane="asks")
    call(env, conn, "comms_resolve", card_id=card(env, conn)["card_id"], outcome="not_mine")
    out = upsert(env, conn, last_activity_at=LATER, reply_by="other", reply_text="ok thanks")
    assert "kept closed" in out["text"].lower()
    r = row(conn)
    assert r["resolved_at"] is not None and r["resolution"] == "not_mine"
    assert call(env, conn, "comms_threads", needs_card=True)["threads"] == []
    assert conn.execute("SELECT COUNT(*) FROM labels WHERE kind = 'reopen_note'").fetchone()[0] == 0


def test_resolve_refuses_a_card_that_is_not_open(env, conn):
    seeded(env, conn)
    first = card(env, conn)["card_id"]
    card(env, conn, replaces=first)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_resolve", card_id=first, outcome="done")
    assert f"card #{first} is superseded" in str(exc.value)
    conn.execute("UPDATE cards SET status = 'merged', merged_into = 99 WHERE id = ?", (first,))
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_resolve", card_id=first, outcome="done")
    assert "is merged; resolve #99" in str(exc.value)


def test_one_open_card_per_thread(env, conn):
    seeded(env, conn)
    first = card(env, conn)
    with pytest.raises(CommsError) as exc:
        card(env, conn, body_md="[asks] second")
    assert f"already has open card #{first['card_id']}" in str(exc.value) and "replaces" in str(exc.value)
    second = card(env, conn, body_md="[asks] second", replaces=first["card_id"])
    status = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM cards")}
    assert status == {first["card_id"]: "superseded", second["card_id"]: "open"}
    with pytest.raises(CommsError):
        card(env, conn, replaces=first["card_id"])  # the old card is no longer the open one


def test_card_refused_for_a_closed_or_answered_thread(env, conn):
    seeded(env, conn)
    upsert(env, conn, reply_by="asker", reply_text="fixed")
    with pytest.raises(CommsError) as exc:
        card(env, conn)
    assert "thread is closed; no card" in str(exc.value)
    seed_thread(env, conn, "T9", state="answered")
    with pytest.raises(CommsError):
        card(env, conn, thread_id=tid_of("T9"))
    assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0


def test_card_filter_hit_on_an_availability_line_names_leave(env, conn):
    seeded(env, conn)
    with pytest.raises(CommsError) as exc:
        card(env, conn, body_md="[asks] review PR 42\nAsha is out tomorrow.")
    assert "leave" in str(exc.value) and exc.value.key == "body_md"
    with pytest.raises(CommsError) as exc:  # the title line is checked too
        card(env, conn, body_md="Asha is out tomorrow\nreview PR 42")
    assert "leave" in str(exc.value)
    with pytest.raises(CommsError) as exc:
        card(env, conn, live_state="Asha is on leave tomorrow")
    assert exc.value.key == "live_state" and "leave" in str(exc.value)
    assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0


def test_live_state_is_required_and_added_to_the_body(env, conn):
    seeded(env, conn)
    for bad in ("", "  ", None):
        with pytest.raises(CommsError) as exc:
            card(env, conn, live_state=bad)
        assert exc.value.key == "live_state"
    with pytest.raises(CommsError):
        call(env, conn, "comms_card_put", thread_id=TID, run_id=1, body_md="b")  # live_state missing
    cid = card(env, conn, live_state="PR 42 open (checked via gh)")["card_id"]
    body = conn.execute("SELECT body_md FROM cards WHERE id = ?", (cid,)).fetchone()[0]
    assert body.splitlines()[-1] == "Live state: PR 42 open (checked via gh)"


def test_needs_card_skips_answered_and_info_threads(env, conn):
    for label, state in (("T1", "open_ask"), ("T2", "answered"), ("T3", "info")):
        seed_thread(env, conn, label, state=state)
        conn.execute("UPDATE threads SET lane = 'asks' WHERE id = ?", (tid_of(label),))
    assert [t["id"] for t in call(env, conn, "comms_threads", needs_card=True)["threads"]] == [tid_of("T1")]
