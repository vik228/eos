"""Slice 2 acceptance with the synthetic fixture KB: a conflict with the latest sub-decision reaches the decisions lane."""

from __future__ import annotations

import pytest
from comms_case_support import case_text, kb, user_confirms  # noqa: F401
from comms_support import NOW, PROFILE, call, conn, env, seed_thread, tid_of  # noqa: F401

from eos_kb.comms.config import load_config
from eos_kb.comms.errors import CommsError
from eos_kb.comms.notify import batch_message
from eos_kb.comms.reindex import reindex
from eos_kb.comms.tools import dispatch

GUESS = "keep migrations paired with their backfill"


def test_conflict_with_the_latest_subdecision_lands_in_decisions(env, conn, kb):
    # the user confirms a new case at a terminal; the promoted fixture case is already confirmed
    out = call(env, conn, "comms_case_propose", kb_root=kb, case_markdown=case_text("hotfix-review", title="Hotfix review"),
               summary="Hotfix rule", evidence=["thread"], agent_would_confirm=True, confidence="high")
    user_confirms(kb, out["proposal_id"])
    reindex(conn, kb, now=NOW)
    states = dict(conn.execute("SELECT case_id, confirmation FROM case_index").fetchall())
    assert states == {"hotfix-review": "confirmed", "migration-ordering": "confirmed", "release-freeze": "confirmed"}

    seed_thread(env, conn, tid_of("T-MIG"), text="Can we split the migration and the backfill into two PRs?")
    stale = call(env, conn, "comms_case_search", query="migration one per PR")["results"][0]
    assert all(s["id"] != "migration-ordering#1" for s in stale["latest"])
    # naming the superseded sub-decision is refused and the thread stays out of the lane
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_triage_put", thread_id=tid_of("T-MIG"), lane="decisions", stakes_level="high",
             conflicts_with="migration-ordering#1")
    assert "migration-ordering#3" in str(exc.value)
    assert conn.execute("SELECT lane, conflicts_with FROM threads WHERE id = ?", (tid_of("T-MIG"),)).fetchone()[:] == (None, None)
    assert call(env, conn, "comms_pending", lane="decisions")["total"] == 0

    call(env, conn, "comms_triage_put", thread_id=tid_of("T-MIG"), lane="decisions", stakes_level="high",
         stakes_reason="reverses a scope call", conflicts_with="migration-ordering#3")
    gid = call(env, conn, "comms_guess_put", thread_id=tid_of("T-MIG"), predicted_call=GUESS,
               backing_cases=["migration-ordering"], confidence=0.6)["guess_id"]
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T-MIG"), run_id=1, body_md="[decisions] split migration and backfill")
    pending = call(env, conn, "comms_pending", lane="decisions")
    assert pending["total"] == 1 and pending["lanes"]["decisions"][0]["thread_id"] == tid_of("T-MIG")
    assert pending["lanes"]["decisions"][0]["conflicts_with"] == "migration-ordering#3"
    assert conn.execute("SELECT case_kind FROM guesses WHERE id = ?", (gid,)).fetchone()[0] == "scope_clarified"


def _decision_thread(env, conn, kb):
    reindex(conn, kb, now=NOW)
    seed_thread(env, conn, tid_of("T1"))
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions", conflicts_with="migration-ordering#3")
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="[decisions] T1")
    call(env, conn, "comms_guess_put", thread_id=tid_of("T1"), predicted_call=GUESS, backing_cases=["migration-ordering"],
         confidence=0.6)


def test_a_guess_never_enters_a_draft_or_a_post(env, conn, kb):
    _decision_thread(env, conn, kb)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_draft_record", thread_id=tid_of("T1"), draft=f"I think we should {GUESS.upper()}.",
             approved_text="ok")
    assert exc.value.key == "draft"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_notification_record", kind="batch", item_ids=["1"], channel=load_config(PROFILE, environ=env).self_channel,
             body=f"1 pending. {GUESS}")
    assert exc.value.key == "body"
    message, _ = batch_message(conn, load_config(PROFILE, environ=env), now=NOW)
    assert GUESS not in message.lower()


def test_a_title_equal_to_a_guess_is_withheld_from_batch_and_urgent(env, conn, kb):
    _decision_thread(env, conn, kb)
    conn.execute("UPDATE threads SET title = ?, urgent = 1 WHERE id = ?", (GUESS, tid_of("T1")))
    conn.execute("UPDATE cards SET title = ? WHERE thread_id = ?", (GUESS, tid_of("T1")))
    message, _ = batch_message(conn, load_config(PROFILE, environ=env), now=NOW)
    assert GUESS not in message.lower() and "[withheld]" in message
    urgent = call(env, conn, "comms_urgent_preview")
    assert GUESS not in urgent["text"].lower() and "[withheld]" in urgent["text"]
    assert GUESS not in call(env, conn, "comms_batch_preview")["text"].lower()


def test_batch_adds_a_sitting_ready_line(env, conn):
    config = load_config(PROFILE, environ=env)
    assert batch_message(conn, config, now=NOW) == (None, [])
    conn.execute("INSERT INTO sittings(id, opened_at, local_day) VALUES (1, '2026-12-10T10:00:00Z', '2026-12-10')")
    conn.execute("INSERT INTO sitting_queue(kind, subject_id, priority, created_at, sitting_id, klass) "
                 "VALUES ('guess_unclear', '1', 0, '2026-12-10T10:00:00Z', 1, 3)")
    message, ids = batch_message(conn, config, now=NOW)
    assert message == "sitting ready: 1 items" and ids == ["sitting"]
    seed_thread(env, conn, tid_of("T1"))
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="asks")
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="x")
    message, ids = batch_message(conn, config, now=NOW)
    assert message.splitlines()[-1] == "sitting ready: 1 items" and message.startswith("1 pending.")
    call(env, conn, "comms_notification_record", kind="batch", item_ids=ids, channel=config.self_channel, body=message)


def test_guess_put_then_read_id_from_threads_then_score(env, conn, kb):
    _decision_thread(env, conn, kb)
    listed = call(env, conn, "comms_threads", state=None)["threads"]
    unscored = [g for t in listed if t["id"] == tid_of("T1") for g in t["guesses"] if g["unscored"]]
    assert len(unscored) == 1
    out = call(env, conn, "comms_guess_score", guess_id=unscored[0]["id"], real_call="paired", verdict="match")
    assert out["scored"] is True and out["score"] == "match"
    again = [g for t in call(env, conn, "comms_threads")["threads"] if t["id"] == tid_of("T1") for g in t["guesses"]]
    assert [g["score"] for g in again] == ["match"]
    assert conn.execute("SELECT COUNT(*) FROM labels WHERE source = 'auto_score'").fetchone()[0] == 1
