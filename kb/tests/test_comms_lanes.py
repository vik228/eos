from __future__ import annotations

import pytest

from eos_kb.comms.lanes import apply_user_reply, rank, reply_effect


def ids(rows):
    return [r["id"] for r in rows]


def test_checking_keeps_open_done_closes():
    assert apply_user_reply("open_ask", "Checking this now") == "open_ask"
    assert apply_user_reply("open_ask", "done, merged") == "closed"
    assert apply_user_reply("open_ask", "on it, will be done by evening") == "open_ask"  # keep-open wins
    assert apply_user_reply("waiting_on_other", "done") == "waiting_on_other"
    assert apply_user_reply("open_ask", "thanks") == "open_ask"


def test_reply_effect_words():
    assert reply_effect("LGTM") == "close"
    assert reply_effect("will check later today") == "keep_open"
    assert reply_effect("hello") is None
    assert reply_effect("abandoned") is None  # whole words only


def test_asks_rank():
    rows = [
        {"id": "new", "created_at": "2026-12-09T10:00:00Z"},
        {"id": "old", "created_at": "2026-12-01T10:00:00Z"},
        {"id": "blocked", "blocked": 1, "created_at": "2026-12-09T11:00:00Z"},
        {"id": "fallback", "last_activity_at": "2026-12-05T10:00:00Z"},
        {"id": "tie_hi", "created_at": "2026-12-09T10:00:00Z", "author_rank": 5},
    ]
    assert ids(rank("asks", rows)) == ["blocked", "old", "fallback", "tie_hi", "new"]


def test_waiting_rank_blocked_then_age():
    rows = [
        {"id": "a", "created_at": "2026-12-05T00:00:00Z"},
        {"id": "b", "created_at": "2026-12-08T00:00:00Z", "blocked": 1},
        {"id": "c", "created_at": "2026-12-01T00:00:00Z"},
    ]
    assert ids(rank("waiting", rows)) == ["b", "c", "a"]


def test_decisions_rank_by_stakes_then_age():
    rows = [
        {"id": "none", "created_at": "2026-12-01T00:00:00Z"},
        {"id": "low", "stakes_level": "low", "created_at": "2026-12-01T00:00:00Z"},
        {"id": "hi_new", "stakes_level": "high", "created_at": "2026-12-08T00:00:00Z"},
        {"id": "hi_old", "stakes_level": "high", "created_at": "2026-12-02T00:00:00Z"},
        {"id": "med", "stakes_level": "medium", "created_at": "2026-12-01T00:00:00Z"},
    ]
    assert ids(rank("decisions", rows)) == ["hi_old", "hi_new", "med", "low", "none"]


def test_unknown_lane():
    with pytest.raises(ValueError):
        rank("nope", [])


@pytest.mark.parametrize("text", [
    "Enabled - check the logs and fix the job",
    "Done. Restart the worker and retry the job",
    "Deployed. When you are free, ping me",
    "Added it. Run the export again",
])
def test_new_ask_in_catches_imperatives_outside_the_verify_tail(text):
    from eos_kb.comms.lanes import new_ask_in
    assert new_ask_in(text) is True


@pytest.mark.parametrize("text", [
    "Switched it on, please check",
    "Switched it on. Can you check?".replace("?", ""),
    "Enabled it, pls check",
    "Fixed it, please verify",
    "Deployed, check now",
])
def test_new_ask_in_still_ignores_a_sentence_final_verify_phrase(text):
    from eos_kb.comms.lanes import new_ask_in
    assert new_ask_in(text) is False
