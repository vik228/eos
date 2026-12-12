"""Slice 1 acceptance with synthetic data: a tag becomes a thread, a card, a batch line, and a label."""

from __future__ import annotations

from datetime import timedelta

import pytest
from comms_support import CHANNEL, LINK, NOW, PROFILE, call, conn, env, seed_conversation, seed_thread, work_part, tid_of, ts_of  # noqa: F401

from eos_kb.comms.config import load_config
from eos_kb.comms.errors import CommsError
from eos_kb.comms.notify import batch_message
from eos_kb.comms.tools import dispatch

AUTHOR = "U0TEST0001"
ASK = "Can you review PR 42? I think the migration order is wrong."


def mcp(env, name, **args):
    return dispatch(PROFILE, name, args, environ=env)


def test_tag_to_card_to_batch_to_label(env, conn):
    seed_conversation(env, conn)
    stamp = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts="1765000000.000100",
         permalink=LINK + "pr42", parts=work_part(ASK), state="open_ask", author=AUTHOR, title="PR 42 review",
         last_activity_at=stamp)
    assert [t["id"] for t in call(env, conn, "comms_threads", untriaged=True)["threads"]] == ["%s:1765000000.000100" % CHANNEL]
    call(env, conn, "comms_triage_put", thread_id="%s:1765000000.000100" % CHANNEL, lane="asks", stakes_level="medium",
         stakes_reason="easy to revert before release, blocks one person", blocked=True)
    assert call(env, conn, "comms_threads", untriaged=True)["threads"] == []
    conn.execute("INSERT INTO runs(id, job, harness, started_at, status, agent_run_id) VALUES "
                 "(11, 'card_research', 'claude', '2026-12-10T11:50:00Z', 'ok', '20261210-1740-comms-card-ab12')")
    card_id = call(env, conn, "comms_card_put", live_state="state not checked", thread_id="%s:1765000000.000100" % CHANNEL, run_id=11, body_md="[asks] PR 42 review",
                   pointers=[LINK + "pr42"])["card_id"]
    card = call(env, conn, "comms_card", id=card_id)
    assert card["run_id"] == 11 and card["agent_run_id"] == "20261210-1740-comms-card-ab12"

    message, ids = batch_message(conn, load_config(PROFILE, environ=env), now=NOW)
    assert message.splitlines() == ["1 pending. Asks: 1. Decisions: 0. Waiting on others: 0.",
                                    "- [asks] PR 42 review - do: Review the change request (U0TEST0001, 3h)"]
    assert ids == [str(card_id)]

    # the chat path: everything below goes through the MCP dispatch with its own connection
    conn.commit()
    pending = mcp(env, "comms_pending")
    assert pending["total"] == 1 and pending["lanes"]["asks"][0]["thread_id"] == "%s:1765000000.000100" % CHANNEL
    assert f"#{card_id} [asks] PR 42 review" in pending["text"]

    mcp(env, "comms_draft_record", thread_id="%s:1765000000.000100" % CHANNEL, draft="Order is fine.",
        approved_text="Order is fine, but add a rollback step.")
    last = mcp(env, "comms_labels", last=1)["labels"]
    assert len(last) == 1 and last[0]["kind"] == "draft_edit" and last[0]["source"] == "draft_edit"
    assert "+Order is fine, but add a rollback step." in last[0]["value"]
    mcp(env, "comms_resolve", card_id=card_id, outcome="replied")
    assert mcp(env, "comms_pending")["total"] == 0


def test_guess_never_enters_a_draft(env, conn):
    seed_thread(env, conn, tid_of("T1"), ASK)
    conn.execute("INSERT OR IGNORE INTO case_index(case_id, confirmation) VALUES ('migration-ordering', 'confirmed')")
    call(env, conn, "comms_guess_put", thread_id=tid_of("T1"), predicted_call="reverse the migration order",
         backing_cases=["migration-ordering"], confidence=0.6)
    with pytest.raises(CommsError):
        call(env, conn, "comms_draft_record", thread_id=tid_of("T1"), draft="I would reverse the migration order.",
             approved_text="Looks fine.")
    call(env, conn, "comms_draft_record", thread_id=tid_of("T1"), draft="Order is fine.", approved_text="Order is fine.")


def test_sensitive_part_is_cut_before_storage(env, conn):
    seed_conversation(env, conn)
    parts = [{"text": "I am on leave tomorrow, family function.", "category": "leave"},
             {"text": ASK, "category": None}]
    call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK,
         parts=parts, state="open_ask")
    stored = conn.execute("SELECT text, filtered_parts FROM threads").fetchone()
    assert stored["text"] == ASK and stored["filtered_parts"] == 1
    dump = " ".join(str(v) for row in conn.execute("SELECT * FROM threads") for v in tuple(row))
    assert "leave" not in dump and "family" not in dump


def test_self_channel_threads_are_ignored(env, conn):
    out = call(env, conn, "comms_thread_upsert", conversation_id="self-dm", root_ts=ts_of("T1"), permalink=LINK,
               parts=work_part("3 pending. Asks: 1."), state="info")
    assert out["ignored"] == "self_channel"
    assert conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 0


def test_checking_keeps_ask_open_and_done_closes_it(env, conn):
    seed_thread(env, conn, tid_of("T1"), ASK)
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="asks")
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="b")
    again = dict(conversation_id=CHANNEL, root_ts=ts_of("T1"), permalink=LINK, parts=work_part(ASK))
    call(env, conn, "comms_thread_upsert", **again, user_reply="checking")
    assert call(env, conn, "comms_pending")["total"] == 1
    call(env, conn, "comms_thread_upsert", **again, user_reply="done")
    assert call(env, conn, "comms_pending")["total"] == 0


def test_edit_after_expiry_keeps_text_null(env, conn):
    from eos_kb.comms.expiry import expire_text
    seed_thread(env, conn, tid_of("T1"), ASK)
    later = NOW + timedelta(days=100)
    expire_text(conn, now=later)
    call(env, conn, "comms_thread_upsert", now=later, conversation_id=CHANNEL, root_ts=ts_of("T1"),
         permalink=LINK, parts=work_part("new text"), state="answered")
    row = conn.execute("SELECT text, state FROM threads").fetchone()
    assert row["text"] is None and row["state"] == "answered"


def test_notification_refuses_other_channels_and_empty_batch_is_silent(env, conn):
    assert call(env, conn, "comms_batch_preview")["message"] is None
    with pytest.raises(CommsError):
        call(env, conn, "comms_notification_record", kind="batch", item_ids=["1"], channel=CHANNEL, body="x")


def test_each_lane_ranks_by_its_own_rule(env, conn):
    def make(tid, lane, hours, **triage):
        stamp = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        seed_thread(env, conn, tid, last_activity_at=stamp)
        call(env, conn, "comms_triage_put", thread_id=tid, lane=lane, **({"conflicts_with": "none"} if lane == "decisions" else {}),
             **({"owner": "Owner"} if lane == "waiting" else {}), **triage)
        call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid, run_id=1, body_md="b")

    make(tid_of("ask-old"), "asks", 48)
    make(tid_of("ask-new-blocked"), "asks", 2, blocked=True)
    make(tid_of("ask-mid-rank"), "asks", 24, author_rank=9)
    make(tid_of("wait-old"), "waiting", 72)
    make(tid_of("wait-blocked"), "waiting", 1, blocked=True)
    make(tid_of("dec-low-old"), "decisions", 100, stakes_level="low")
    make(tid_of("dec-high-new"), "decisions", 1, stakes_level="high")
    make(tid_of("dec-med"), "decisions", 10, stakes_level="medium")
    lanes = call(env, conn, "comms_pending")["lanes"]
    order = {lane: [r["thread_id"] for r in rows] for lane, rows in lanes.items()}
    assert order["asks"] == [tid_of("ask-new-blocked"), tid_of("ask-old"), tid_of("ask-mid-rank")]
    assert order["waiting"] == [tid_of("wait-blocked"), tid_of("wait-old")]
    assert order["decisions"] == [tid_of("dec-high-new"), tid_of("dec-med"), tid_of("dec-low-old")]
    assert [r["thread_id"] for r in call(env, conn, "comms_pending", lane="waiting", limit=1)["lanes"]["waiting"]] == [tid_of("wait-blocked")]
