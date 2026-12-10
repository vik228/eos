from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from comms_slice2_support import NOW, add_case, add_guess, add_proposal, add_thread, make_cfg, pattern_cases  # noqa: F401
from comms_support import conn, env  # noqa: F401

from eos_kb.comms import shadow, sitting
from eos_kb.comms.errors import CommsError


def items(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM sitting_queue ORDER BY id")]


def fill(conn, n, at=NOW, kind="guess_unclear", klass=4, prefix="g"):
    for i in range(n):
        sitting.enqueue(conn, kind, f"{prefix}{i}", klass, at)


def test_enqueue_sets_expiry_and_dedups_open_items(conn):
    assert sitting.enqueue(conn, "guess_unclear", "1", 3, NOW, "note") is True
    assert sitting.enqueue(conn, "guess_unclear", "1", 3, NOW) is False
    row = items(conn)[0]
    assert row["expires_at"] == "2027-12-10T12:00:00Z" or row["expires_at"] == "2026-12-31T12:00:00Z"
    assert row["klass"] == 3 and row["note"] == "note"


def test_trigger_by_count(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=3)
    fill(conn, 2)
    assert sitting.prepare(conn, cfg, NOW).sitting_id is None
    assert sitting.ready_count(conn) == 0
    assert "No sitting is ready" in sitting.current(conn, cfg, NOW)["text"]
    fill(conn, 1, prefix="x")
    report = sitting.prepare(conn, cfg, NOW)
    assert report.sitting_id and report.assigned == 3 and sitting.ready_count(conn) == 3


def test_trigger_by_oldest_age(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=50, max_age_days=7)
    fill(conn, 1, at=NOW - timedelta(days=6))
    assert sitting.prepare(conn, cfg, NOW).sitting_id is None
    later = NOW + timedelta(days=1)
    assert sitting.prepare(conn, cfg, later).sitting_id is not None


def test_max_items_cap_and_order_classes(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1, max_items=4)
    t = [NOW - timedelta(hours=h) for h in (1, 2, 3, 4, 5, 6)]
    for pid in ("p-complete", "p-new4", "p-old4"):
        add_proposal(conn, pid, f"case-{pid}", shadow=True)
    sitting.enqueue(conn, "autonomy_sample", "p-old4", 4, t[5])
    sitting.enqueue(conn, "guess_unclear", "3", 3, t[3])
    sitting.enqueue(conn, "low_rank_sample", "T9", 2, t[2])
    sitting.enqueue(conn, "case_confirm", "p-complete", 1, t[0])
    sitting.enqueue(conn, "case_confirm", "p-new4", 4, t[1])
    sitting.enqueue(conn, "guess_unclear", "7", 3, t[4])
    sitting.prepare(conn, cfg, NOW)
    cur = sitting.current(conn, cfg, NOW)
    assert [i["subject_id"] for i in cur["items"]] == ["p-complete", "T9", "7", "3"]
    assert sum(1 for r in items(conn) if r["sitting_id"]) == 4
    assert "kb review p-complete --decision accepted|rejected" in cur["text"]
    assert "kb promote p-complete" in cur["text"]


def test_class_one_comes_from_would_complete_pattern(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1)
    add_case(conn, "case-a", "unconfirmed")
    add_case(conn, "case-b", "unconfirmed")
    add_proposal(conn, "p-a", "case-a", shadow=True)
    add_proposal(conn, "p-b", "case-b", shadow=True)
    pattern_cases.add("case-b")
    sitting.prepare(conn, cfg, NOW)
    got = {r["subject_id"]: r["klass"] for r in items(conn) if r["kind"] == "case_confirm"}
    assert got == {"p-a": 4, "p-b": 1}


def test_case_confirm_needs_shadow_row_and_skips_self_confirmed(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=100)
    add_proposal(conn, "p-noshadow", "case-a")
    add_proposal(conn, "p-self", "case-b", shadow=True)
    conn.execute("INSERT INTO self_confirmations VALUES ('p-self', 'case-b', 'explicit', 'x', 0)")
    shadow.grant(conn, "explicit", NOW)  # a self-confirmation only stands while its kind is granted
    add_proposal(conn, "p-closed", "case-c", state="promoted", shadow=True)
    add_proposal(conn, "p-ok", "case-d", shadow=False)
    sitting.prepare(conn, cfg, NOW)
    assert [r["subject_id"] for r in items(conn)] == ["p-ok"]


def test_max_per_day_counts_local_day(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1, max_per_day=1)  # delivery timezone Asia/Kolkata
    first = datetime(2026, 12, 10, 17, 0, tzinfo=timezone.utc)  # 22:30 IST Dec 10
    fill(conn, 1, at=first)
    sid = sitting.prepare(conn, cfg, first).sitting_id
    assert conn.execute("SELECT local_day FROM sittings WHERE id = ?", (sid,)).fetchone()[0] == "2026-12-10"
    conn.execute("UPDATE sittings SET closed_at = ?", ("2026-12-10T17:30:00Z",))
    fill(conn, 1, at=first, prefix="y")
    same_ist_day = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)  # 23:30 IST, still Dec 10 local
    assert sitting.prepare(conn, cfg, same_ist_day).sitting_id is None
    next_ist_day = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)  # 00:30 IST Dec 11, still Dec 10 UTC
    assert sitting.prepare(conn, cfg, next_ist_day).sitting_id is not None
    assert conn.execute("SELECT MAX(local_day) FROM sittings").fetchone()[0] == "2026-12-11"


def test_same_local_day_blocks_even_across_utc_days(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1, max_per_day=1)
    opened = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)  # Dec 11 IST
    fill(conn, 1, at=opened)
    assert sitting.prepare(conn, cfg, opened).sitting_id
    conn.execute("UPDATE sittings SET closed_at = 'x'")
    fill(conn, 1, at=opened, prefix="z")
    assert sitting.prepare(conn, cfg, datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc)).sitting_id is None


def test_no_second_sitting_while_one_is_open(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1, max_per_day=5, max_items=1)
    fill(conn, 3)
    assert sitting.prepare(conn, cfg, NOW).assigned == 1
    assert sitting.prepare(conn, cfg, NOW).sitting_id is None


def test_expiry_leaves_decisions_untouched(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=100, expire_unlabelled_days=21)
    add_thread(conn, "T1")
    add_case(conn, "case-a", rows=[(1, "explicit", "confirmed", None)])
    gid = add_guess(conn)
    add_proposal(conn, "p1", "case-a", shadow=True)
    conn.execute("INSERT INTO sitting_queue(kind, subject_id, priority, klass, created_at, expires_at) "
                 "VALUES ('guess_unclear', ?, 3, 3, ?, ?)", (str(gid), "2026-11-01T00:00:00Z", "2026-11-22T00:00:00Z"))
    sitting.enqueue(conn, "case_confirm", "p1", 4, NOW - timedelta(days=30))
    conn.execute("UPDATE sitting_queue SET expires_at = ? WHERE kind = 'case_confirm'", ("2026-11-20T00:00:00Z",))
    conn.commit()
    report = sitting.prepare(conn, cfg, NOW)
    assert report.expired == 2 and report.items_touched >= 2
    assert {r["kind"]: r["outcome"] for r in items(conn) if r["done_at"]} == {
        "guess_unclear": "unlabelled", "case_confirm": "unlabelled"}
    assert conn.execute("SELECT score, scored_by FROM guesses").fetchone()[:] == (None, None)
    assert conn.execute("SELECT user_decision FROM shadow").fetchone()[0] is None
    assert conn.execute("SELECT state FROM case_proposals").fetchone()[0] == "ready_for_review"
    assert conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 0
    # the open proposal is queued again on the same run (still open, still unconfirmed)
    assert [r["subject_id"] for r in items(conn) if r["done_at"] is None] == ["p1"]


def test_resolve_when_proposal_leaves_open_states(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=100)
    add_proposal(conn, "p1", "case-a", shadow=True)
    add_proposal(conn, "p2", "case-b", shadow=True)
    sitting.prepare(conn, cfg, NOW)
    conn.execute("UPDATE case_proposals SET state = 'promoted' WHERE proposal_id = 'p1'")
    conn.commit()
    report = sitting.prepare(conn, cfg, NOW)
    assert report.resolved == 1
    done = {r["subject_id"]: r["outcome"] for r in items(conn) if r["done_at"]}
    assert done == {"p1": "resolved"}


def test_low_rank_sample_uses_rng_and_picks_at_least_one(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=100)
    for i in range(3):
        conn.execute("INSERT INTO threads(id, state, lane, stakes_level, triaged_at) VALUES (?, 'info', NULL, NULL, ?)",
                     (f"T{i}", "2026-12-10T10:00:00Z"))
    conn.execute("INSERT INTO threads(id, state, lane, stakes_level, triaged_at) "
                 "VALUES ('Thigh', 'info', 'decisions', 'high', '2026-12-10T10:00:00Z')")
    conn.commit()
    sitting.prepare(conn, cfg, NOW, rng=random.Random(1))
    picked = [r for r in items(conn) if r["kind"] == "low_rank_sample"]
    assert len(picked) == 1 and picked[0]["klass"] == 2 and picked[0]["subject_id"] in {"T0", "T1", "T2"}
    other = random.Random(1).sample(["T0", "T1", "T2"], 1)[0]
    assert picked[0]["subject_id"] == other


def test_low_rank_only_threads_since_previous_ok_run(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=100)
    conn.execute("INSERT INTO runs(job, started_at, status) VALUES ('sitting_prep', '2026-12-10T11:00:00Z', 'ok')")
    conn.execute("INSERT INTO threads(id, state, triaged_at) VALUES ('Told', 'info', '2026-12-10T10:00:00Z')")
    conn.commit()
    sitting.prepare(conn, cfg, NOW)
    assert items(conn) == []


def test_answer_guess_and_low_rank_and_refusals_and_close(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1)
    add_thread(conn, "T1")
    add_case(conn, "case-a", rows=[(1, "explicit", "confirmed", None)])
    gid = add_guess(conn)
    sitting.enqueue(conn, "guess_unclear", str(gid), 3, NOW)
    sitting.enqueue(conn, "low_rank_sample", "T1", 2, NOW)
    add_proposal(conn, "p9", "case-x")
    add_proposal(conn, "p8", "case-y", shadow=True)
    sitting.enqueue(conn, "autonomy_sample", "p9", 4, NOW)
    sitting.prepare(conn, cfg, NOW)
    by_kind = {r["kind"]: r["id"] for r in items(conn)}
    for kind in ("case_confirm", "autonomy_sample"):
        with pytest.raises(CommsError, match="kb review/kb promote"):
            sitting.answer(conn, by_kind[kind], "ok", NOW)
    with pytest.raises(CommsError):
        sitting.answer(conn, by_kind["guess_unclear"], "unclear", NOW)
    sitting.answer(conn, by_kind["guess_unclear"], "match", NOW)
    assert conn.execute("SELECT score, scored_by FROM guesses").fetchone()[:] == ("match", "user")
    sitting.answer(conn, by_kind["low_rank_sample"], "higher", NOW)
    lab = conn.execute("SELECT subject_kind, kind, value, source FROM labels WHERE kind = 'rank'").fetchone()
    assert tuple(lab) == ("thread", "rank", "higher", "explicit")
    with pytest.raises(CommsError):
        sitting.answer(conn, by_kind["low_rank_sample"], "fine", NOW)  # already done
    assert sitting.ready_count(conn) == 2
    assert conn.execute("SELECT closed_at FROM sittings").fetchone()[0] is None
    conn.execute("UPDATE sitting_queue SET done_at = 'x', outcome = 'resolved' WHERE kind IN ('case_confirm', 'autonomy_sample')")
    conn.commit()
    sitting.prepare(conn, cfg, NOW)
    assert conn.execute("SELECT closed_at FROM sittings").fetchone()[0] == "2026-12-10T12:00:00Z"
    assert sitting.ready_count(conn) == 0


def test_closes_when_last_answer_given(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1)
    sitting.enqueue(conn, "low_rank_sample", "T1", 2, NOW)
    sitting.prepare(conn, cfg, NOW)
    sitting.answer(conn, items(conn)[0]["id"], "fine", NOW)
    assert conn.execute("SELECT closed_at FROM sittings").fetchone()[0] is not None
    assert sitting.current(conn, cfg, NOW)["items"] == []


def test_never_grants_or_self_confirms(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1)
    add_proposal(conn, "p1", "case-a", shadow=True)
    for i in range(20):
        sitting.prepare(conn, cfg, NOW + timedelta(minutes=i), rng=random.Random(i))
    assert conn.execute("SELECT COUNT(*) FROM autonomy_grants").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM self_confirmations").fetchone()[0] == 0
    assert shadow.report(conn)["grants"] == {}
