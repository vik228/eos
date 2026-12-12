"""The decisions lane rule, its storage, and how a decisions card shows the conflict."""

from __future__ import annotations

import pytest
from comms_case_support import kb  # noqa: F401
from comms_support import NOW, PROFILE, call, conn, env, seed_thread, tid_of  # noqa: F401

from eos_kb.comms.decisions_lane import check_conflicts_with
from eos_kb.comms.errors import CommsError
from eos_kb.comms.reindex import reindex


@pytest.fixture
def indexed(conn, kb):
    reindex(conn, kb, now=NOW)
    return conn


def test_rule_unit(indexed):
    assert check_conflicts_with(indexed, "decisions", "none") == "none"
    assert check_conflicts_with(indexed, "decisions", " migration-ordering#3 ") == "migration-ordering#3"
    assert check_conflicts_with(indexed, "asks", None) is None
    for bad in (None, "", "  "):
        with pytest.raises(CommsError) as exc:
            check_conflicts_with(indexed, "decisions", bad)
        assert exc.value.key == "conflicts_with"
    with pytest.raises(CommsError, match="superseded"):
        check_conflicts_with(indexed, "decisions", "migration-ordering#1")
    with pytest.raises(CommsError, match="unknown sub-decision"):
        check_conflicts_with(indexed, "decisions", "migration-ordering#42")
    with pytest.raises(CommsError):
        check_conflicts_with(indexed, "waiting", "none")


def test_superseded_error_names_every_latest_id(indexed):
    with pytest.raises(CommsError) as exc:
        check_conflicts_with(indexed, "decisions", "migration-ordering#1")
    assert "migration-ordering#2, migration-ordering#3" in str(exc.value)


def test_decisions_card_shows_the_conflict_and_other_lanes_do_not(env, indexed):
    conn = indexed
    for tid, lane, extra in ((tid_of("D1"), "decisions", {"conflicts_with": "migration-ordering#3"}), (tid_of("A1"), "asks", {})):
        seed_thread(env, conn, tid)
        call(env, conn, "comms_triage_put", thread_id=tid, lane=lane, stakes_level="high", **extra)
        call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid, run_id=1, body_md=f"[{lane}] {tid}")
    pending = call(env, conn, "comms_pending")
    decision = pending["lanes"]["decisions"][0]
    assert decision["thread_id"] == tid_of("D1") and decision["conflicts_with"] == "migration-ordering#3"
    assert "conflicts with migration-ordering#3" in pending["text"]
    assert pending["lanes"]["asks"][0]["conflicts_with"] is None
    card = call(env, conn, "comms_card", id=decision["card_id"])
    assert card["card"]["conflicts_with"] == "migration-ordering#3"


def test_high_stakes_decision_ranks_first(env, indexed):
    conn = indexed
    for tid, stakes in ((tid_of("low"), "low"), (tid_of("high"), "high")):
        seed_thread(env, conn, tid)
        call(env, conn, "comms_triage_put", thread_id=tid, lane="decisions", stakes_level=stakes,
             conflicts_with="none")
        call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid, run_id=1, body_md=tid)
    order = [r["thread_id"] for r in call(env, conn, "comms_pending", lane="decisions")["lanes"]["decisions"]]
    assert order == [tid_of("high"), tid_of("low")]
