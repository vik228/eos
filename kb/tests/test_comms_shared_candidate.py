"""shared_candidate validation and the propose step. Synthetic data only."""

from __future__ import annotations

from pathlib import Path

import pytest

from comms_shared_support import (candidate, make_root, make_session, seed_cases, seed_claim, seed_match,
                                  set_env, shared_files, write_profile, write_proposal)
from eos_kb.comms.shared_candidate import validate_candidate
from eos_kb.comms.shared_entry import SharedError
from eos_kb.comms.store import open_store
from eos_kb.governance import GovernanceError, capture_proposal, load_proposal


@pytest.fixture
def env(tmp_path, monkeypatch):
    write_profile(tmp_path, "work", ["reasoning_style", "communication_style"])
    values = set_env(monkeypatch, tmp_path)
    seed_cases(values, "work", {"CASE-1": "confirmed", "CASE-2": "confirmed", "CASE-3": "unconfirmed",
                                "CASE-4": "self_confirmed"})
    return values


def check(env, block, profile="work"):
    return validate_candidate(block, origin_profile=profile, environ=env)


def refused(env, block, key):
    with pytest.raises(SharedError) as raised:
        check(env, block)
    assert key in str(raised.value)


def test_valid_block_is_normalised(env):
    out = check(env, candidate(removed=["Zephyr", "Acme Corp", "Zephyr"], case_refs=["CASE-2", "CASE-1"]))
    assert out["removed"] == ["Acme Corp", "Zephyr"] and out["case_refs"] == ["CASE-1", "CASE-2"]
    assert out["origin_profile"] == "work" and out["support_count"] == 2


def test_unknown_key_and_origin_profile_in_block_refused(env):
    refused(env, candidate(origin_profile="personal"), "shared_candidate.origin_profile")
    refused(env, candidate(extra=1), "shared_candidate.extra")


def test_category_outside_allow_list(env):
    refused(env, candidate(category="secrets"), "shared_candidate.category")


def test_closed_layer_without_config(env, tmp_path):
    with pytest.raises(SharedError):
        check(env, candidate(), profile="nobody")


@pytest.mark.parametrize("field", ["pattern", "applies_when", "not_applies_when", "example"])
def test_every_sanitised_field_required(env, field):
    block = candidate()
    block["sanitised"] = {**block["sanitised"], field: "  "}
    refused(env, block, f"shared_candidate.sanitised.{field}")
    del block["sanitised"][field]
    refused(env, block, f"shared_candidate.sanitised.{field}")


def test_title_and_original_required(env):
    refused(env, candidate(title=""), "shared_candidate.title")
    refused(env, candidate(original=None), "shared_candidate.original")


def test_removed_required_and_checked(env):
    block = candidate()
    del block["removed"]
    refused(env, block, "shared_candidate.removed")
    refused(env, candidate(removed=["ok", ""]), "shared_candidate.removed")


def test_removed_term_still_present_refused(env):
    block = candidate(removed=["judging"])
    refused(env, block, "shared_candidate.sanitised.pattern")
    refused(env, candidate(removed=["CHECK"]), "shared_candidate.title")


def test_cases_need_two_confirmed(env):
    refused(env, candidate(case_refs=["CASE-1"]), "shared_candidate.case_refs")
    refused(env, candidate(case_refs=["CASE-1", "CASE-3"]), "shared_candidate.case_refs")
    refused(env, candidate(case_refs=["CASE-1", "CASE-4"]), "shared_candidate.case_refs")
    refused(env, candidate(case_refs=["CASE-1", "CASE-1"]), "shared_candidate.case_refs")
    assert check(env, candidate(case_refs=["CASE-1", "CASE-2"]))["support_count"] == 2


def test_cross_match_counts_as_one_case(env):
    seed_match(env, "work", "M-1")
    out = check(env, candidate(case_refs=["CASE-1"], cross_matches=["M-1", "M-1"]))
    assert out["support_count"] == 2
    refused(env, candidate(case_refs=["CASE-1"], cross_matches=["M-404"]), "shared_candidate.cross_matches")
    refused(env, candidate(case_refs=[], cross_matches=["M-1"]), "shared_candidate.case_refs")


def test_stated_needs_seed_claim_of_same_category(env):
    claim = seed_claim(env, "work")
    other = seed_claim(env, "work", "communication_style")
    stated = {"basis": "stated", "case_refs": [], "claim_ids": [claim]}
    assert check(env, candidate(**stated))["support_count"] == 1
    refused(env, candidate(basis="stated", case_refs=[], claim_ids=[]), "shared_candidate.claim_ids")
    refused(env, candidate(basis="stated", case_refs=[], claim_ids=[999]), "shared_candidate.claim_ids")
    refused(env, candidate(basis="stated", case_refs=[], claim_ids=[other]), "shared_candidate.claim_ids")
    refused(env, candidate(basis="stated", claim_ids=[claim]), "shared_candidate.case_refs")
    refused(env, candidate(claim_ids=[claim]), "shared_candidate.claim_ids")


def test_bad_basis(env):
    refused(env, candidate(basis="guess"), "shared_candidate.basis")


def test_propose_refuses_outside_allow_list_and_stores_nothing(env, tmp_path):
    root = make_root(tmp_path)
    make_session(root, "s1", "work")
    bad = write_proposal(tmp_path / "p.yaml", candidate(category="secrets"))
    with pytest.raises(GovernanceError) as raised:
        capture_proposal(root, target="projects/demo/service.md", proposal_file=bad, session_id="s1")
    assert raised.value.code == "governance.shared_candidate_invalid"
    assert "shared_candidate.category" in raised.value.message
    assert not list((root / ".eos" / "proposals").glob("*.json"))


def test_propose_takes_origin_profile_from_session_and_stays_private(env, tmp_path):
    root = make_root(tmp_path)
    make_session(root, "s1", "work")
    proposal = capture_proposal(root, target="projects/demo/service.md", session_id="s1",
                                proposal_file=write_proposal(tmp_path / "p.yaml", candidate()))
    assert load_proposal(root, proposal.proposal_id).shared_candidate["origin_profile"] == "work"
    assert shared_files(tmp_path) == []


def test_proposal_without_block_keeps_hash_and_payload(env, tmp_path):
    root = make_root(tmp_path)
    make_session(root, "s1", "work")
    proposal = capture_proposal(root, target="projects/demo/service.md", session_id="s1",
                                proposal_file=write_proposal(tmp_path / "p.yaml", None))
    assert "shared_candidate" not in proposal.payload()
    assert load_proposal(root, proposal.proposal_id) == proposal


def test_cross_match_other_category_refused(env):
    seed_match(env, "work", "M-2", category="communication_style")
    refused(env, candidate(case_refs=["CASE-1"], cross_matches=["M-2"]), "shared_candidate.cross_matches")


def test_cross_match_unconfirmed_case_refused(env):
    seed_match(env, "work", "M-3", confirmed=False)
    refused(env, candidate(case_refs=["CASE-1"], cross_matches=["M-3"]), "shared_candidate.cross_matches")


@pytest.mark.parametrize("field", ["title", "applies_when", "not_applies_when"])
@pytest.mark.parametrize("newline", ["\n", "\r"])
def test_single_line_fields_refuse_line_breaks(env, field, newline):
    block = candidate()
    if field == "title":
        block["title"] = f"Check{newline}base rate"
        key = "shared_candidate.title"
    else:
        block["sanitised"] = {**block["sanitised"], field: f"first{newline}second"}
        key = f"shared_candidate.sanitised.{field}"
    refused(env, block, key)


def test_session_profile_must_own_the_root_at_capture(env, tmp_path):
    root = make_root(tmp_path)
    make_session(root, "s-personal", "personal")
    with pytest.raises(GovernanceError) as raised:
        capture_proposal(root, target="projects/demo/service.md", session_id="s-personal",
                         proposal_file=write_proposal(tmp_path / "p.yaml", candidate()))
    assert raised.value.code == "governance.shared_profile_mismatch"
    assert not list((root / ".eos" / "proposals").glob("*.json"))


def test_unknown_root_refused_at_capture(env, tmp_path):
    root = make_root(tmp_path, "elsewhere")
    make_session(root, "s1", "work")
    with pytest.raises(GovernanceError) as raised:
        capture_proposal(root, target="projects/demo/service.md", session_id="s1",
                         proposal_file=write_proposal(tmp_path / "p.yaml", candidate()))
    assert raised.value.code == "governance.shared_candidate_invalid"


def test_profile_for_root_uses_env_roots_and_defaults(tmp_path):
    from eos_kb.comms.shared_entry import profile_for_root
    home = tmp_path / "h"
    (home / "work" / "knowledge").mkdir(parents=True)
    (home / "personal" / "knowledge").mkdir(parents=True)
    environ = {"HOME": str(home)}
    assert profile_for_root(home / "work" / "knowledge", environ) == "work"
    assert profile_for_root(home / "personal" / "knowledge", environ) == "personal"
    assert profile_for_root(tmp_path / "x", {**environ, "EOS_PERSONAL_KNOWLEDGE_ROOT": str(tmp_path / "x")}) == "personal"
    with pytest.raises(SharedError):
        profile_for_root(tmp_path / "other", environ)


def test_cross_match_backed_through_an_earlier_link(env):
    """observations.case_ref holds only the latest link; a confirmed earlier link still backs the match."""
    seed_match(env, "work", "M-5")
    conn = open_store("work", env)
    conn.execute("INSERT INTO case_index(case_id, confirmation) VALUES ('later-case', 'unconfirmed')")
    oid = conn.execute("SELECT observation_id FROM observation_matches WHERE match_id = 'M-5'").fetchone()[0]
    conn.execute("UPDATE observations SET case_ref = 'later-case' WHERE id = ?", (oid,))
    conn.execute("INSERT INTO observation_cases(observation_id, case_id) VALUES (?, 'later-case')", (oid,))
    conn.commit()
    conn.close()
    assert check(env, candidate(case_refs=["CASE-1"], cross_matches=["M-5"]))["support_count"] == 2
