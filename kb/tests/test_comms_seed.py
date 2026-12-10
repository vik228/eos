from __future__ import annotations

from datetime import timedelta

import pytest
from comms_support import NOW, PROFILE, call, conn, env  # noqa: F401

from eos_kb.comms import kbcli, sitting
from eos_kb.comms.config import load_config
from eos_kb.comms.errors import CommsError
from eos_kb.comms.mcp_defs import COMMS_TOOL_DEFINITIONS
from eos_kb.comms.tools import READ_TOOLS, TOOL_FUNCTIONS


def confirm(conn, case_id="CASE1", state="confirmed"):
    conn.execute("INSERT INTO case_index(case_id, confirmation) VALUES (?,?)", (case_id, state))
    conn.commit()


def claim(env, conn, category="reasoning_style", statement="I compare two options on cost first."):
    return call(env, conn, "comms_seed_record", category=category, question="How do you decide?",
                statement=statement, scope="small choices")["claim_id"]


def test_seed_record_stores_stated_claim(env, conn):
    cid = claim(env, conn)
    row = conn.execute("SELECT * FROM seed_claims WHERE id = ?", (cid,)).fetchone()
    assert row["support"] == "stated" and row["scope"] == "small choices" and row["created_at"]


def test_seed_record_refuses_unlisted_category_and_never_store(env, conn):
    path = env["EOS_PROFILE_ROOT"] + "/work/comms.yaml"
    text = open(path).read().replace("    - health\n", "    - health: [migraine]\n")
    open(path, "w").write(text)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_seed_record", category="technical_skills", statement="x")
    assert exc.value.key == "category"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_seed_record", category="reasoning_style", statement="I plan around a migraine")
    assert exc.value.key == "statement"
    assert conn.execute("SELECT COUNT(*) FROM seed_claims").fetchone()[0] == 0


def test_evidence_needs_claim_and_confirmed_case(env, conn):
    cid = claim(env, conn)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_claim_evidence", claim_id=cid, relation="observed", case_ref="CASE1")
    assert exc.value.key == "case_ref"
    confirm(conn, "CASE2", "unconfirmed")
    with pytest.raises(CommsError):
        call(env, conn, "comms_claim_evidence", claim_id=cid, relation="observed", case_ref="CASE2")
    confirm(conn)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_claim_evidence", claim_id=99, relation="observed", case_ref="CASE1")
    assert exc.value.key == "claim_id"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_claim_evidence", claim_id=cid, relation="proves", case_ref="CASE1")
    assert exc.value.key == "relation"
    call(env, conn, "comms_claim_evidence", claim_id=cid, relation="observed", case_ref="CASE1")
    assert conn.execute("SELECT COUNT(*) FROM sitting_queue").fetchone()[0] == 0


def test_contradiction_is_queued_and_shown(env, conn):
    cid = claim(env, conn)
    confirm(conn)
    call(env, conn, "comms_claim_evidence", claim_id=cid, relation="observed", case_ref="CASE1")
    out = call(env, conn, "comms_claim_evidence", claim_id=cid, relation="contradicts", case_ref="CASE1",
               note="chose speed first")
    row = conn.execute("SELECT * FROM sitting_queue").fetchone()
    assert row["kind"] == "claim_contradiction" and row["subject_id"] == str(out["evidence_id"])
    assert row["created_at"] and row["done_at"] is None and row["klass"] == 4
    assert row["expires_at"] == "2026-12-31T12:00:00Z"  # NOW + expire_unlabelled_days (21)
    assert call(env, conn, "comms_sitting")["items"][0]["kind"] == "claim_contradiction"
    report = sitting.prepare(conn, load_config(PROFILE, environ=env), NOW + timedelta(days=7))  # oldest item max_age_days old
    assert report.assigned == 1
    shown = call(env, conn, "comms_sitting", now=NOW + timedelta(days=7))
    assert "claim_contradiction" in shown["text"] and "never pick a side" in shown["text"]
    with pytest.raises(CommsError):
        call(env, conn, "comms_sitting_answer", item_id=row["id"], value="match")
    call(env, conn, "comms_sitting_answer", item_id=row["id"], value="seen", now=NOW + timedelta(days=7))
    read = call(env, conn, "comms_seed_claims")
    assert read["claims"][0]["observed"] == 1
    assert read["claims"][0]["contradictions"] == [
        {"evidence_id": out["evidence_id"], "case_ref": "CASE1", "note": "chose speed first"}]
    assert "show these to the user" in read["text"] and "Do not pick a side" in read["text"]
    assert "chose speed first" in read["text"]


def test_seed_claims_filters_by_allowed_category(env, conn):
    claim(env, conn)
    claim(env, conn, "communication_style", "Short messages.")
    assert len(call(env, conn, "comms_seed_claims")["claims"]) == 2
    assert len(call(env, conn, "comms_seed_claims", category="communication_style")["claims"]) == 1
    with pytest.raises(CommsError):
        call(env, conn, "comms_seed_claims", category="technical_skills")


def test_seed_tools_are_registered_with_right_annotations():
    defs = {d["name"]: d for d in COMMS_TOOL_DEFINITIONS}
    assert defs["comms_seed_claims"]["annotations"]["readOnlyHint"] is True
    for name in ("comms_seed_record", "comms_claim_evidence"):
        assert defs[name]["annotations"]["readOnlyHint"] is False and name in TOOL_FUNCTIONS
    assert "comms_seed_claims" in READ_TOOLS
    assert {"seed-record", "seed-claims", "claim-evidence"} <= set(kbcli.VERBS)


def test_no_tool_or_verb_changes_or_resolves_a_claim():
    banned = ("update", "delete", "remove", "edit", "resolve_claim", "resolve_contradiction", "supersede")
    names = set(TOOL_FUNCTIONS) | {d["name"] for d in COMMS_TOOL_DEFINITIONS} | set(kbcli.VERBS)
    for name in names:
        if name == "comms_resolve":  # resolves a card, not a claim
            continue
        assert not any(word in name for word in banned), name
    # comms_resolve only touches cards and the sitting queue never gets a claim-closing path.
    import inspect
    from eos_kb.comms import seed
    source = inspect.getsource(seed)
    assert "UPDATE" not in source and "DELETE" not in source


def test_cli_verbs_roundtrip(env, conn):
    from eos_kb.comms.kbcli import run
    import argparse
    args = argparse.Namespace(command_path="comms seed-record", profile=PROFILE, args_json=None,
                              category="reasoning_style", statement="Cost first.", question=None, scope=None)
    out = run(args, env)
    assert out["claim_id"] >= 1
