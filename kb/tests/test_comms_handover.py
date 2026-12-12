"""Handover, waiting invariant, user commitment and orphan reply-ts folding (synthetic data only)."""

from __future__ import annotations

import pytest
from comms_support import CHANNEL, call, conn, env, seed_thread, work_part  # noqa: F401

from eos_kb.comms.errors import CommsError

TS = "1765000000.000300"
TID = f"{CHANNEL}:{TS}"
REPLY_TS = "1765000100.000400"
LINK = f"https://example.slack.com/archives/{CHANNEL}/p{TS.replace('.', '')}"


def upsert(env, conn, **extra):
    args = dict(conversation_id=CHANNEL, root_ts=TS, permalink=LINK, parts=work_part())
    args.update(extra)
    return call(env, conn, "comms_thread_upsert", **args)


def row(conn, tid=TID):
    return dict(conn.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone())


def triaged_asks(env, conn):
    seed_thread(env, conn, TID, last_activity_at="2026-12-10T10:00:00Z")
    call(env, conn, "comms_triage_put", thread_id=TID, lane="asks")


def test_handover_picked_up_moves_to_waiting(env, conn):
    triaged_asks(env, conn)
    out = upsert(env, conn, reply_by="other", reply_text="Can Dana look at this?", state="open_ask",
                 handed_over_to="Owner")
    r = row(conn)
    assert (out["state"], r["state"], r["lane"], r["owner"]) == ("waiting_on_other", "waiting_on_other", "waiting", "Owner")


def test_asker_coming_back_after_handover_reopens_the_ask(env, conn):
    triaged_asks(env, conn)
    upsert(env, conn, reply_by="other", reply_text="asking Dana", handed_over_to="Owner")
    upsert(env, conn, reply_by="asker", reply_text="Another question: what about the staging set?",
           handed_over_to="Owner")
    r = row(conn)
    assert (r["state"], r["lane"], r["owner"]) == ("open_ask", "asks", "Owner")


def test_close_word_closes_a_handed_over_thread(env, conn):
    triaged_asks(env, conn)
    assert upsert(env, conn, reply_by="asker", reply_text="done, thanks", handed_over_to="Owner")["state"] == "closed"


def test_waiting_without_owner_is_refused(env, conn):
    triaged_asks(env, conn)
    with pytest.raises(CommsError, match="name who it is waiting on"):
        upsert(env, conn, state="waiting_on_other")
    assert row(conn)["state"] == "open_ask"


def test_explicit_waiting_with_owner_moves_lane(env, conn):
    triaged_asks(env, conn)
    upsert(env, conn, state="waiting_on_other", handover_to="Owner")
    assert (row(conn)["lane"], row(conn)["owner"]) == ("waiting", "Owner")


def test_triage_refuses_asks_for_waiting_thread_without_owner_and_waiting_without_owner(env, conn):
    triaged_asks(env, conn)
    conn.execute("UPDATE threads SET state='waiting_on_other', owner=NULL WHERE id=?", (TID,))
    conn.commit()
    with pytest.raises(CommsError, match="use lane waiting"):
        call(env, conn, "comms_triage_put", thread_id=TID, lane="asks")
    with pytest.raises(CommsError, match="needs an owner"):
        call(env, conn, "comms_triage_put", thread_id=TID, lane="waiting")
    call(env, conn, "comms_triage_put", thread_id=TID, lane="waiting", owner="Owner", waiting_trigger="when Owner replies")
    assert (row(conn)["owner"], row(conn)["waiting_trigger"]) == ("Owner", "when Owner replies")


def test_user_commitment_is_tracked_as_waiting_with_trigger(env, conn):
    triaged_asks(env, conn)
    out = upsert(env, conn, commitment="I will approve the sets", owner="Owner",
                 waiting_trigger="when Owner posts the change set for approval")
    r = row(conn)
    assert out["state"] == "waiting_on_other"
    assert (r["state"], r["lane"], r["owner"]) == ("waiting_on_other", "waiting", "Owner")
    assert r["waiting_trigger"] == "when Owner posts the change set for approval"
    assert "approve the sets" not in str(r)
    with pytest.raises(CommsError):
        upsert(env, conn, commitment="I will approve", owner="Owner")


def test_orphan_reply_thread_is_folded_into_parent(env, conn):
    parent_link = f"{LINK}?thread_ts={TS}"
    orphan = f"{CHANNEL}:{REPLY_TS}"
    seed_thread(env, conn, TID, last_activity_at="2026-12-10T10:00:00Z")
    seed_thread(env, conn, orphan, last_activity_at="2026-12-10T11:00:00Z")
    for t in (TID, orphan):
        call(env, conn, "comms_triage_put", thread_id=t, lane="asks")
        call(env, conn, "comms_card_put", thread_id=t, run_id=1, body_md="[asks] x", live_state="state not checked",
             title="Review the open change request", action="Review the change request")
    out = upsert(env, conn, root_ts=REPLY_TS,
                 permalink=f"https://example.slack.com/archives/{CHANNEL}/p{REPLY_TS.replace('.', '')}?thread_ts={TS}")
    assert out["id"] == TID and out["merged_from"] == [orphan]
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (orphan,)).fetchone()[0] == 0
    assert conn.execute("SELECT canonical_id FROM thread_aliases WHERE alias_id = ?", (orphan,)).fetchone()[0] == TID
    assert conn.execute("SELECT COUNT(*) FROM cards WHERE status='open' AND thread_id = ?", (TID,)).fetchone()[0] == 1
    assert parent_link


def test_reply_ts_without_orphan_is_still_refused(env, conn):
    seed_thread(env, conn, TID)
    with pytest.raises(CommsError, match="is a reply"):
        upsert(env, conn, root_ts=REPLY_TS,
               permalink=f"https://example.slack.com/archives/{CHANNEL}/p{REPLY_TS.replace('.', '')}?thread_ts={TS}")


def test_asker_beats_a_repeated_commitment(env, conn):
    triaged_asks(env, conn)
    upsert(env, conn, commitment="I will approve", owner="Owner", waiting_trigger="when Owner posts")
    upsert(env, conn, reply_by="asker", reply_text="Another question about staging?", commitment="I will approve",
           waiting_trigger="when Owner posts")
    r = row(conn)
    assert (r["state"], r["lane"], r["owner"], r["waiting_trigger"]) == ("open_ask", "asks", "Owner", None)
    upsert(env, conn, commitment="I will approve", owner="Owner", waiting_trigger="when Owner posts")
    assert upsert(env, conn, reply_by="asker", reply_text="done, thanks", commitment="x",
                  waiting_trigger="y")["state"] == "closed"


def old_waiting_without_owner(env, conn):
    triaged_asks(env, conn)
    conn.execute("UPDATE threads SET state='waiting_on_other', lane='waiting', owner=NULL WHERE id=?", (TID,))
    conn.commit()


def test_old_waiting_row_without_owner_is_not_refused(env, conn):
    old_waiting_without_owner(env, conn)
    upsert(env, conn, reply_by="asker", reply_text="a new question?")
    assert (row(conn)["state"], row(conn)["lane"]) == ("open_ask", "asks")
    old_waiting_without_owner(env, conn)
    upsert(env, conn, reply_by="user", reply_text="checking")
    assert (row(conn)["state"], row(conn)["lane"]) == ("open_ask", "asks")
    old_waiting_without_owner(env, conn)
    with pytest.raises(CommsError, match="name who it is waiting on"):
        upsert(env, conn, state="waiting_on_other")


def test_triage_waiting_sets_state_and_survives_a_resync(env, conn):
    seed_thread(env, conn, TID, last_activity_at="2026-12-10T10:00:00Z")
    call(env, conn, "comms_triage_put", thread_id=TID, lane="waiting", owner="Owner", waiting_trigger="when Owner posts")
    upsert(env, conn)
    r = row(conn)
    assert (r["state"], r["lane"], r["owner"], r["waiting_trigger"]) == (
        "waiting_on_other", "waiting", "Owner", "when Owner posts")


def test_info_thread_back_to_open_ask_is_triaged_again(env, conn):
    seed_thread(env, conn, TID, last_activity_at="2026-12-10T10:00:00Z")
    call(env, conn, "comms_triage_put", thread_id=TID, lane=None)
    assert row(conn)["triaged_at"] is not None
    upsert(env, conn, state="open_ask")
    assert row(conn)["triaged_at"] is None


def test_orphan_fold_waits_for_argument_validation(env, conn):
    orphan = f"{CHANNEL}:{REPLY_TS}"
    seed_thread(env, conn, orphan)
    link = f"https://example.slack.com/archives/{CHANNEL}/p{REPLY_TS.replace('.', '')}?thread_ts={TS}"
    with pytest.raises(CommsError):
        upsert(env, conn, root_ts=REPLY_TS, permalink=link, state="bogus")
    with pytest.raises(CommsError):
        upsert(env, conn, root_ts=REPLY_TS, permalink=link, commitment="I will approve")
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (orphan,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM thread_aliases").fetchone()[0] == 0


def test_orphan_fold_keeps_parent_matter_and_repoints_links(env, conn):
    orphan, other, sec = f"{CHANNEL}:{REPLY_TS}", f"{CHANNEL}:1765000200.000500", f"{CHANNEL}:1765000300.000600"
    for t in (TID, orphan, other, sec):
        seed_thread(env, conn, t)
    conn.execute("UPDATE threads SET matter_id=? WHERE id=?", (other, orphan))
    conn.execute("UPDATE threads SET matter_id=? WHERE id=?", (orphan, sec))
    for a, b, k in ((sec, orphan, "same_matter"), (orphan, TID, "maybe_same"), (other, orphan, "maybe_same"),
                    (other, TID, "maybe_same"),
                    (orphan, other, "same_matter")):  # the orphan as a secondary: dropped, not repointed
        conn.execute("INSERT INTO thread_links(thread_id, other_id, kind) VALUES (?,?,?)", (a, b, k))
    conn.commit()
    upsert(env, conn, root_ts=REPLY_TS,
           permalink=f"https://example.slack.com/archives/{CHANNEL}/p{REPLY_TS.replace('.', '')}?thread_ts={TS}")
    assert row(conn)["matter_id"] is None
    assert row(conn, sec)["matter_id"] == TID
    links = sorted(tuple(r) for r in conn.execute("SELECT thread_id, other_id, kind FROM thread_links"))
    assert links == sorted([(sec, TID, "same_matter"), (other, TID, "maybe_same")])
