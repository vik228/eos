"""Card title, action, remark and reads (synthetic data only)."""

from __future__ import annotations

import pytest
from comms_support import CHANNEL, NOW, call, conn, env, seed_thread, tid_of  # noqa: F401

from eos_kb.comms.errors import CommsError
from eos_kb.comms.notify import batch_message, urgent_messages
from eos_kb.comms.config import load_config

T = tid_of("T1")


def put(env, conn, tid=T, **extra):
    args = dict(thread_id=tid, run_id=1, body_md="[asks] review PR 42", live_state="state not checked",
                title="Review PR 42 for the billing team", action="Review PR 42", reads=[tid])
    args.update(extra)
    return call(env, conn, "comms_card_put", **args)


def seeded(env, conn, **extra):
    seed_thread(env, conn, "T1", title=None, **extra)
    call(env, conn, "comms_triage_put", thread_id=T, lane="asks")


@pytest.mark.parametrize("bad", [
    T, f"Review {T}", f"{CHANNEL}:1765000000.000100", "Look at 1765000000.000100", "U0TEST0001", "Ask from U0TEST0001",
    "C0TEST0001", "https://example.slack.com/archives/C0TEST0001/p1", "<https://example.com/x>", "ab", "12 !!", "",
])
def test_id_shaped_title_is_refused(env, conn, bad):
    seeded(env, conn)
    with pytest.raises(CommsError) as exc:
        put(env, conn, title=bad)
    assert exc.value.key == "title"
    assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0


def test_good_title_is_stored_on_thread_and_shown_instead_of_the_id(env, conn):
    seeded(env, conn)
    assert conn.execute("SELECT title FROM threads WHERE id = ?", (T,)).fetchone()[0] is None
    cid = put(env, conn)["card_id"]
    assert conn.execute("SELECT title FROM threads WHERE id = ?", (T,)).fetchone()[0] == "Review PR 42 for the billing team"
    text = call(env, conn, "comms_pending")["text"]
    assert "Review PR 42 for the billing team - do: Review PR 42" in text and T not in text
    card = call(env, conn, "comms_card", id=cid)["card"]
    assert (card["title"], card["action"], card["remark"]) == ("Review PR 42 for the billing team", "Review PR 42", None)
    assert "Action: Review PR 42" in card["body_md"] and card["body_md"].splitlines()[-1].startswith("Live state:")


def test_untitled_thread_falls_back_to_the_conversation_not_the_id(env, conn):
    seeded(env, conn)
    cid = put(env, conn)["card_id"]
    conn.execute("UPDATE cards SET title = NULL WHERE id = ?", (cid,))
    conn.execute("UPDATE threads SET title = NULL WHERE id = ?", (T,))
    line = call(env, conn, "comms_pending")["text"].splitlines()[1]
    assert "untitled thread in team-a" in line and T not in line
    conn.execute("UPDATE threads SET urgent = 1 WHERE id = ?", (T,))
    msg = urgent_messages(conn, load_config("work", environ=env), now=NOW)[0][1]
    assert msg.startswith("Urgent: untitled thread in team-a") and T not in msg
    assert T not in batch_message(conn, load_config("work", environ=env), now=NOW)[0]


def test_reads_must_include_the_own_thread(env, conn):
    seeded(env, conn)
    for bad in (None, [], [tid_of("OTHER")], "x", [""]):
        with pytest.raises(CommsError) as exc:
            put(env, conn, reads=bad)
        assert exc.value.key == "reads"
    with pytest.raises(CommsError, match="read the whole thread first"):
        put(env, conn, reads=[tid_of("OTHER")])
    permalink = conn.execute("SELECT permalink FROM threads WHERE id = ?", (T,)).fetchone()[0]
    assert put(env, conn, reads=[tid_of("OTHER"), permalink])["card_id"]


def test_no_reply_seen_needs_what_was_checked(env, conn):
    seeded(env, conn)
    for field in ("body_md", "live_state"):
        with pytest.raises(CommsError) as exc:
            put(env, conn, **{field: "No Reply Seen yet"})
        assert exc.value.key == field
    put(env, conn, live_state="no reply seen (read the thread, checked the PR)")


def test_action_for_a_waiting_thread_is_nothing_now(env, conn):
    seed_thread(env, conn, "W1", state="waiting_on_other", owner="Asha")
    w = tid_of("W1")
    call(env, conn, "comms_triage_put", thread_id=w, lane="waiting", owner="Asha")
    for bad in ("Chase Asha", "nothing now", "nothing now, waiting on"):
        with pytest.raises(CommsError) as exc:
            put(env, conn, tid=w, action=bad)
        assert exc.value.key == "action"
    assert put(env, conn, tid=w, action="nothing now, waiting on Asha")["card_id"]
    seeded(env, conn)
    with pytest.raises(CommsError, match="open ask"):
        put(env, conn, action="nothing now, waiting on Asha")
    with pytest.raises(CommsError):
        put(env, conn, action="line one\nline two")


@pytest.mark.parametrize("good", ["Approve the bump to postgres:16.4", "Review the python:3.12 base image change",
                                  "Check the CONFIGURATION change"])
def test_normal_titles_with_colons_and_versions_are_accepted(env, conn, good):
    seeded(env, conn)
    assert put(env, conn, title=good)["card_id"]


@pytest.mark.parametrize("bad", ["C0TEST0001:1765000000.000100", "see 1765000000.000100", "W0TEST0001 asked", "U0TEST0001"])
def test_id_titles_are_still_refused(env, conn, bad):
    seeded(env, conn)
    with pytest.raises(CommsError) as exc:
        put(env, conn, title=bad)
    assert exc.value.key == "title"


def test_waiting_lane_needs_nothing_now_even_when_state_is_open_ask(env, conn):
    seeded(env, conn)
    call(env, conn, "comms_triage_put", thread_id=T, lane="waiting", owner="Asha")
    with pytest.raises(CommsError) as exc:
        put(env, conn, action="Chase Asha")
    assert exc.value.key == "action"
    assert put(env, conn, action="nothing now, waiting on Asha")["card_id"]


def test_nothing_now_is_refused_only_for_an_ask_in_asks_or_decisions(env, conn):
    seeded(env, conn)
    with pytest.raises(CommsError, match="open ask"):
        put(env, conn, action="nothing now, waiting on Asha")
    call(env, conn, "comms_triage_put", thread_id=T, lane="decisions", conflicts_with="none")
    with pytest.raises(CommsError, match="open ask"):
        put(env, conn, action="nothing now, waiting on Asha")


def test_expiry_clears_card_fields_waiting_trigger_and_link_keys(env, conn):
    from datetime import timedelta
    from eos_kb.comms.expiry import expire_text
    seeded(env, conn)
    seed_thread(env, conn, "T2")
    other = tid_of("T2")
    cid = put(env, conn, remark=None)["card_id"]
    conn.execute("UPDATE cards SET remark = 'maybe same' WHERE id = ?", (cid,))
    conn.execute("UPDATE threads SET waiting_trigger = 'Asha answers' WHERE id = ?", (T,))
    call(env, conn, "comms_link_put", thread_id=T, other_id=other, kind="maybe_same", key="ticket:CS-7")
    conn.execute("UPDATE threads SET urgent = 1 WHERE id = ?", (T,))
    assert expire_text(conn, now=NOW + timedelta(days=400)) >= 1
    row = conn.execute("SELECT title, action, remark, body_md FROM cards WHERE id = ?", (cid,)).fetchone()
    assert tuple(row) == (None, None, None, None)
    assert conn.execute("SELECT waiting_trigger FROM threads WHERE id = ?", (T,)).fetchone()[0] is None
    assert conn.execute("SELECT key FROM thread_links").fetchone()[0] is None
    line = call(env, conn, "comms_pending", now=NOW + timedelta(days=400))["text"].splitlines()[1]
    assert "untitled thread in team-a" in line and T not in line
