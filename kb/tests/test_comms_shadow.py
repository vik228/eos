from __future__ import annotations

import random
from datetime import timedelta

import pytest
from comms_slice2_support import NOW, add_case, add_proposal, make_cfg, pattern_cases  # noqa: F401
from comms_support import conn, env  # noqa: F401

from eos_kb.comms import shadow, sitting
from eos_kb.comms.errors import CommsError


def rows(conn, sql):
    return [tuple(r) for r in conn.execute(sql)]


def decide(conn, pid, state):
    conn.execute("UPDATE case_proposals SET state = ? WHERE proposal_id = ?", (state, pid))
    conn.commit()


def test_record_unique_per_proposal_and_kind_checked(conn):
    shadow.record(conn, "p1", "case-a", "explicit", True, NOW)
    row = dict(conn.execute("SELECT * FROM shadow").fetchone())
    assert (row["agent_would_confirm"], row["user_decision"], row["source"], row["created_at"]) == (
        1, None, "extract", "2026-12-10T12:00:00Z")
    with pytest.raises(CommsError) as exc:
        shadow.record(conn, "p1", "case-a", "explicit", False, NOW)
    assert exc.value.key == "proposal_id"
    with pytest.raises(CommsError) as exc:
        shadow.record(conn, "p2", "case-a", "bogus", False, NOW)
    assert exc.value.key == "case_kind"


def test_sync_decisions_maps_states(conn):
    for pid, state in (("p1", "promoted"), ("p2", "rejected"), ("p3", "superseded"), ("p4", "ready_for_review")):
        add_proposal(conn, pid, f"case-{pid}", state=state, shadow=True)
    assert shadow.sync_decisions(conn, NOW) == 2
    got = {r[0]: r[1:] for r in rows(conn, "SELECT proposal_id, user_decision, decided_at FROM shadow")}
    assert got["p1"] == ("confirmed", "2026-12-10T12:00:00Z")
    assert got["p2"] == ("rejected", "2026-12-10T12:00:00Z")
    assert got["p3"] == (None, None) and got["p4"] == (None, None)
    assert shadow.sync_decisions(conn, NOW + timedelta(days=1)) == 0  # decided rows are not rewritten
    assert shadow.sync_decisions(conn, NOW) == 0


def seed_decided(conn, kind, outcomes):
    """outcomes: list of (agent_would_confirm, final_state)."""
    for i, (would, state) in enumerate(outcomes):
        pid = f"{kind}-{i}-{len(rows(conn, 'SELECT 1 FROM shadow'))}"
        add_proposal(conn, pid, f"case-{pid}", state=state, kinds=(kind,), case_kind=kind, shadow=would)
    shadow.sync_decisions(conn, NOW)


def test_report_agreement_per_kind_with_count_first_text(conn):
    seed_decided(conn, "explicit", [(True, "promoted"), (True, "rejected"), (False, "rejected"), (False, "promoted")])
    seed_decided(conn, "reversed", [(True, "promoted")] * 10)
    add_proposal(conn, "open", "case-o", kinds=("delegated",), case_kind="delegated", shadow=True)  # not decided
    out = shadow.report(conn)
    e, r = out["kinds"]["explicit"], out["kinds"]["reversed"]
    assert (e["decided"], e["agree"], e["disagree"], e["percent"]) == (4, 2, 2, None)
    assert (r["decided"], r["agree"], r["percent"]) == (10, 10, 100)
    assert "delegated" not in out["kinds"]
    assert "explicit: agreement 2/4" in out["text"] and "reversed: agreement 10/10 (100%)" in out["text"]
    assert out["grants"] == {} and "Active grants: none" in out["text"]


def test_grant_revoke_validate_and_log_events(conn):
    with pytest.raises(CommsError) as exc:
        shadow.grant(conn, "nonsense", NOW)
    assert exc.value.key == "case_kind"
    shadow.grant(conn, "explicit", NOW)
    with pytest.raises(CommsError):
        shadow.grant(conn, "explicit", NOW)
    assert "explicit" in shadow.report(conn)["grants"]
    shadow.revoke(conn, "explicit", NOW)
    with pytest.raises(CommsError):
        shadow.revoke(conn, "explicit", NOW)
    assert [r[1] for r in rows(conn, "SELECT case_kind, action FROM autonomy_events ORDER BY id")] == ["grant", "revoke"]
    shadow.grant(conn, "explicit", NOW)  # regrant after revoke
    assert rows(conn, "SELECT revoked_at FROM autonomy_grants") == [(None,)]


def snapshot(conn):
    return {t: rows(conn, f"SELECT * FROM {t}") for t in ("autonomy_grants", "autonomy_events", "self_confirmations")}


def test_nothing_grants_without_grant(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1)
    seed_decided(conn, "explicit", [(True, "promoted")] * 30)
    add_proposal(conn, "open1", "case-o", shadow=True)
    for i in range(25):
        sitting.prepare(conn, cfg, NOW + timedelta(hours=i), rng=random.Random(i))
        shadow.apply_autonomy(conn, NOW, random.Random(i))
    assert snapshot(conn) == {"autonomy_grants": [], "autonomy_events": [], "self_confirmations": []}
    assert shadow.report(conn)["kinds"]["explicit"]["percent"] == 100


def test_apply_autonomy_self_confirms_only_fully_granted_proposals(env, conn, tmp_path, monkeypatch):
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    before = {str(p) for p in tmp_path.rglob("*")}
    add_case(conn, "case-1", "unconfirmed")
    add_case(conn, "case-2", "unconfirmed")
    add_case(conn, "case-3", "unconfirmed")
    add_case(conn, "case-4", "unconfirmed")
    add_proposal(conn, "ok", "case-1", kinds=("explicit",), shadow=True)
    add_proposal(conn, "mixed", "case-2", kinds=("explicit", "reversed"), case_kind="reversed", shadow=True)
    add_proposal(conn, "no-agent", "case-3", kinds=("explicit",), shadow=False)
    add_proposal(conn, "closed", "case-4", state="promoted", kinds=("explicit",), shadow=True)
    shadow.grant(conn, "explicit", NOW)
    out = shadow.apply_autonomy(conn, NOW, random.Random(3))
    assert out == {"self_confirmed": 1, "sampled": 1}
    assert rows(conn, "SELECT proposal_id, case_id, case_kind, sampled FROM self_confirmations") == [
        ("ok", "case-1", "explicit", 1)]
    assert dict(rows(conn, "SELECT case_id, confirmation FROM case_index")) == {
        "case-1": "self_confirmed", "case-2": "unconfirmed", "case-3": "unconfirmed", "case-4": "unconfirmed"}
    assert rows(conn, "SELECT kind, subject_id, klass FROM sitting_queue") == [("autonomy_sample", "ok", 4)]
    assert shadow.apply_autonomy(conn, NOW, random.Random(3)) == {"self_confirmed": 0, "sampled": 0}
    # proposals stay open: nothing decided, no file or directory written anywhere
    assert rows(conn, "SELECT state FROM case_proposals WHERE proposal_id = 'ok'") == [("ready_for_review",)]
    assert rows(conn, "SELECT user_decision FROM shadow WHERE proposal_id = 'ok'") == [(None,)]
    new = {p for p in {str(q) for q in tmp_path.rglob("*")} - before if not p.endswith(("-journal", "-wal", "-shm"))}
    assert new == set()
    assert list(work.iterdir()) == []


def test_sample_rate_picks_at_least_one_and_some(conn):
    for i in range(10):
        add_proposal(conn, f"p{i}", f"c{i}", shadow=True)
    shadow.grant(conn, "explicit", NOW)
    out = shadow.apply_autonomy(conn, NOW, random.Random(5))
    assert out == {"self_confirmed": 10, "sampled": 2}
    assert rows(conn, "SELECT COUNT(*) FROM sitting_queue WHERE kind = 'autonomy_sample'") == [(2,)]


def test_prepare_after_grant_self_confirms_and_still_queues_sample(env, conn, pattern_cases):
    cfg = make_cfg(env, trigger_items=1)
    add_proposal(conn, "ok", "case-1", shadow=True)
    shadow.grant(conn, "explicit", NOW)
    report = sitting.prepare(conn, cfg, NOW, rng=random.Random(0))
    assert report.self_confirmed == 1
    kinds = rows(conn, "SELECT kind FROM sitting_queue")
    assert ("autonomy_sample",) in kinds and ("case_confirm",) not in kinds


def test_revoke_removes_open_self_confirmations_only(conn):
    add_case(conn, "case-1", "unconfirmed")
    add_proposal(conn, "open", "case-1", shadow=True)
    add_proposal(conn, "done", "case-2", shadow=True)
    add_proposal(conn, "other", "case-3", kinds=("delegated",), case_kind="delegated", shadow=True)
    shadow.grant(conn, "explicit", NOW)
    shadow.apply_autonomy(conn, NOW, random.Random(1))
    sitting.enqueue(conn, "autonomy_sample", "open", 4, NOW)
    conn.execute("INSERT INTO self_confirmations VALUES ('other', 'case-3', 'delegated', 'x', 0)")
    decide(conn, "done", "promoted")
    assert shadow.revoke(conn, "explicit", NOW) == 1
    assert [r[0] for r in rows(conn, "SELECT proposal_id FROM self_confirmations ORDER BY 1")] == ["done", "other"]
    assert rows(conn, "SELECT confirmation FROM case_index WHERE case_id = 'case-1'") == [("unconfirmed",)]
    assert rows(conn, "SELECT outcome FROM sitting_queue WHERE subject_id = 'open'") == [("resolved",)]
    assert shadow.apply_autonomy(conn, NOW, random.Random(1)) == {"self_confirmed": 0, "sampled": 0}


def test_dropped_flag_when_sample_worse_than_pre_grant(conn):
    seed_decided(conn, "explicit", [(True, "promoted")] * 9 + [(True, "rejected")])  # pre 9/10
    shadow.grant(conn, "explicit", NOW)
    for i, state in enumerate(("promoted", "promoted", "rejected")):
        pid = f"s{i}"
        add_proposal(conn, pid, f"cs{i}", state="ready_for_review", shadow=True)
    shadow.apply_autonomy(conn, NOW, random.Random(0))
    conn.execute("UPDATE self_confirmations SET sampled = 1")
    for pid, state in (("s0", "promoted"), ("s1", "promoted"), ("s2", "rejected")):
        decide(conn, pid, state)
    shadow.sync_decisions(conn, NOW)
    e = shadow.report(conn)["kinds"]["explicit"]
    assert (e["decided"], e["agree"]) == (10, 9)
    assert (e["sample"]["decided"], e["sample"]["agree"], e["sample"]["disagree"]) == (3, 2, 1)
    assert e["dropped"] is True and "DROPPED" in shadow.report(conn)["text"]


def test_not_dropped_without_disagreement_or_when_rate_holds(conn):
    seed_decided(conn, "explicit", [(True, "promoted"), (True, "rejected")])  # pre 1/2
    shadow.grant(conn, "explicit", NOW)
    for i in range(2):
        add_proposal(conn, f"s{i}", f"cs{i}", shadow=True)
    shadow.apply_autonomy(conn, NOW, random.Random(0))
    conn.execute("UPDATE self_confirmations SET sampled = 1")
    decide(conn, "s0", "promoted")
    decide(conn, "s1", "rejected")
    shadow.sync_decisions(conn, NOW)
    e = shadow.report(conn)["kinds"]["explicit"]
    assert e["sample"]["disagree"] == 1 and e["dropped"] is False  # 1/2 is not below 1/2


def test_revoking_any_kind_in_the_proposal_drops_its_self_confirmation(conn):
    add_case(conn, "case-1", "unconfirmed")
    add_proposal(conn, "p1", "case-1", kinds=("explicit", "delegated"), case_kind="delegated", shadow=True)
    shadow.grant(conn, "explicit", NOW)
    shadow.grant(conn, "delegated", NOW)
    assert shadow.apply_autonomy(conn, NOW, random.Random(1))["self_confirmed"] == 1
    assert shadow.revoke(conn, "explicit", NOW) == 1  # explicit is not the riskiest kind
    assert rows(conn, "SELECT proposal_id FROM self_confirmations") == []
    assert rows(conn, "SELECT confirmation FROM case_index") == [("unconfirmed",)]
    assert rows(conn, "SELECT outcome FROM sitting_queue WHERE kind = 'autonomy_sample'") in ([], [("resolved",)])


def test_apply_autonomy_drops_self_confirmation_when_new_kinds_leave_the_grants(conn):
    add_case(conn, "case-1", "unconfirmed")
    add_proposal(conn, "p1", "case-1", kinds=("explicit",), case_kind="explicit", shadow=True)
    shadow.grant(conn, "explicit", NOW)
    shadow.apply_autonomy(conn, NOW, random.Random(1))
    conn.execute("UPDATE case_proposals SET new_kinds_json = '[\"explicit\", \"reversed\"]'")  # a reindex changed it
    conn.commit()
    shadow.apply_autonomy(conn, NOW, random.Random(1))
    assert rows(conn, "SELECT proposal_id FROM self_confirmations") == []
    assert rows(conn, "SELECT confirmation FROM case_index") == [("unconfirmed",)]
    shadow.revoke(conn, "explicit", NOW)
    shadow.apply_autonomy(conn, NOW, random.Random(1))  # no grants left: still nothing self-confirmed
    assert rows(conn, "SELECT proposal_id FROM self_confirmations") == []
