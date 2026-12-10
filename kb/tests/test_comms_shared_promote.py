"""Promote to the origin KB and the shared root. Synthetic data only."""

from __future__ import annotations

import json

import pytest

from comms_shared_support import (RESULT, TARGET, candidate, make_root, make_session, seed_cases, set_env,
                                  shared_files, write_profile, write_proposal, be_human)
from eos_kb import governance
from eos_kb.comms.shared_entry import SharedEntry, parse_entry, render_entry
from eos_kb.comms.shared_publish import publish_entry, withdraw_entry
from eos_kb.comms.shared_entry import SharedError
from eos_kb.governance import (GovernanceError, ProposalState, capture_proposal, load_proposal, promote_proposal,
                               review_proposal)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    be_human(monkeypatch)
    write_profile(tmp_path, "work", ["reasoning_style"])
    env = set_env(monkeypatch, tmp_path)
    seed_cases(env, "work", {"CASE-1": "confirmed", "CASE-2": "confirmed"})
    root = make_root(tmp_path)
    make_session(root, "s1", "work")
    return tmp_path, root, env


def propose(tmp_path, root, block=None):
    block = candidate() if block is None else block
    return capture_proposal(root, target=TARGET, session_id="s1", proposal_file=write_proposal(tmp_path / "p.yaml", block))


def accept(root, proposal):
    return review_proposal(root, proposal.proposal_id, actor="tester", session_id="s1", decision="accepted")


def test_promotes_to_both_roots_without_private_text(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    assert promote_proposal(root, proposal.proposal_id, session_id="s1").state is ProposalState.PROMOTED
    assert (root / TARGET).read_text(encoding="utf-8") == RESULT
    (path,) = shared_files(tmp_path)
    text = path.read_text(encoding="utf-8")
    entry = parse_entry(text, category=path.parent.name, slug=path.stem)
    assert entry.origin_profile == "work" and entry.support_count == 2 and entry.proposal_id == proposal.proposal_id
    assert entry.basis == "cases"
    for private in ("Acme", "Zephyr", "owner always asks"):
        assert private.lower() not in text.lower()


def test_candidate_stays_in_origin_until_promote_and_reject_never_publishes(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    assert shared_files(tmp_path) == []
    accept(root, proposal)
    assert shared_files(tmp_path) == []
    other = propose(tmp_path, root)
    review_proposal(root, other.proposal_id, actor="tester", session_id="s1", decision="rejected")
    with pytest.raises(GovernanceError):
        promote_proposal(root, other.proposal_id, session_id="s1")
    assert shared_files(tmp_path) == []


def test_unaccepted_never_publishes(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert raised.value.code == "governance.proposal_not_accepted"
    assert shared_files(tmp_path) == []


def test_allow_list_changed_after_capture_refused_at_promote(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    write_profile(tmp_path, "work", ["communication_style"])
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert raised.value.code == "governance.shared_candidate_invalid"
    assert shared_files(tmp_path) == []
    assert not (root / TARGET).exists()
    assert load_proposal(root, proposal.proposal_id).state is ProposalState.ACCEPTED


def test_case_state_changed_after_capture_refused_at_promote(setup):
    tmp_path, root, env = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    from eos_kb.comms.store import open_store
    conn = open_store("work", env)
    conn.execute("UPDATE case_index SET confirmation='unconfirmed' WHERE case_id='CASE-2'")
    conn.commit()
    conn.close()
    with pytest.raises(GovernanceError):
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert shared_files(tmp_path) == []


def test_session_profile_mismatch_refused(setup):
    tmp_path, root, _ = setup
    make_session(root, "s2", "personal")
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s2")
    assert raised.value.code == "governance.shared_profile_mismatch"
    assert shared_files(tmp_path) == []


def test_origin_transaction_failure_removes_shared_entry(setup, monkeypatch):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(governance, "_transaction", boom)
    with pytest.raises(OSError):
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert shared_files(tmp_path) == []
    assert not (root / TARGET).exists()


def test_existing_identical_entry_survives_failed_origin(setup, monkeypatch):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    with pytest.raises(OSError):
        with monkeypatch.context() as patch:
            patch.setattr(governance, "_transaction", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
            promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert shared_files(tmp_path) == []


def entry(**over):
    values = dict(category="reasoning_style", slug="a-1", title="A", pattern="p", applies_when="w",
                  not_applies_when="n", example="e", basis="stated", support_count=1, origin_profile="work",
                  proposal_id="p1", promoted_at="2026-12-10T00:00:00+00:00")
    values.update(over)
    return SharedEntry(**values)


def test_publish_is_idempotent_and_conflicts_on_difference(tmp_path):
    root = tmp_path / "shared"
    path, created = publish_entry(root, entry())
    assert created and path.read_text(encoding="utf-8") == render_entry(entry())
    assert (root / "reasoning_style").stat().st_mode & 0o777 == 0o700
    assert publish_entry(root, entry()) == (path, False)
    with pytest.raises(SharedError) as raised:
        publish_entry(root, entry(pattern="changed"))
    assert "governance conflict" in str(raised.value)
    assert [p.name for p in root.rglob("*") if p.is_file()] == ["a-1.md"]
    withdraw_entry(path)
    assert not path.exists()


def test_conflict_maps_to_governance_error(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    slug = governance_slug(proposal)
    publish_entry(tmp_path / "shared", entry(slug=slug, pattern="different"))
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert raised.value.code == "governance.shared_conflict"
    assert not (root / TARGET).exists()
    assert len(shared_files(tmp_path)) == 1


def governance_slug(proposal):
    from eos_kb.comms.shared_entry import make_slug
    return make_slug(proposal.shared_candidate["title"], proposal.proposal_id)


def test_publish_refuses_symlinks(tmp_path):
    root = tmp_path / "shared"
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir()
    (root / "reasoning_style").symlink_to(outside)
    with pytest.raises(SharedError):
        publish_entry(root, entry())
    assert list(outside.iterdir()) == []


def test_personal_session_on_work_root_refused_at_promote(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    make_session(root, "s-personal", "personal")
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s-personal")
    assert raised.value.code == "governance.shared_profile_mismatch"
    assert shared_files(tmp_path) == []


def test_shared_root_overlapping_other_profile_root_refused(setup, monkeypatch):
    tmp_path, root, env = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    monkeypatch.setenv("EOS_SHARED_KNOWLEDGE_ROOT", str(tmp_path / "personal-kb" / "shared"))
    with pytest.raises(GovernanceError):
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert not (tmp_path / "personal-kb").exists() or not list((tmp_path / "personal-kb").rglob("*.md"))
    assert not (root / TARGET).exists()


def test_retry_after_crash_finds_identical_file(setup, monkeypatch):
    """A crash after the shared write but before the origin write leaves the entry; the retry continues."""
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    # Simulate a crash that skips cleanup: publish first, exactly as promote would, then promote.
    loaded = load_proposal(root, proposal.proposal_id)
    approval = governance._approved(root, loaded)
    entry_ = SharedEntry(
        category="reasoning_style", slug=governance_slug(proposal), title=loaded.shared_candidate["title"],
        basis="cases", support_count=2, origin_profile="work", proposal_id=proposal.proposal_id,
        promoted_at=approval["timestamp"], **loaded.shared_candidate["sanitised"])
    publish_entry(tmp_path / "shared", entry_)
    (path,) = shared_files(tmp_path)
    before = path.read_bytes()
    assert promote_proposal(root, proposal.proposal_id, session_id="s1").state is ProposalState.PROMOTED
    assert path.read_bytes() == before and shared_files(tmp_path) == [path]
    assert (root / TARGET).read_text(encoding="utf-8") == RESULT


def test_promoted_at_is_the_approval_timestamp(setup):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    accept(root, proposal)
    approval = json.loads((root / ".eos" / "approvals.jsonl").read_text().splitlines()[-1])
    promote_proposal(root, proposal.proposal_id, session_id="s1")
    (path,) = shared_files(tmp_path)
    assert parse_entry(path.read_text(encoding="utf-8"), category=path.parent.name, slug=path.stem).promoted_at \
        == approval["timestamp"]


def test_publish_refuses_line_breaks_in_single_line_fields(tmp_path):
    root = tmp_path / "shared"
    for field in ("title", "applies_when", "not_applies_when"):
        with pytest.raises(SharedError):
            publish_entry(root, entry(**{field: "one\ntwo"}))
    assert not root.exists() or not [p for p in root.rglob("*") if p.is_file()]


def agent_marker_env(monkeypatch, name="CLAUDECODE"):
    monkeypatch.setenv(name, "1")


def test_agent_marker_refuses_review_accept_and_promote(setup, monkeypatch):
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    agent_marker_env(monkeypatch)
    with pytest.raises(GovernanceError) as raised:
        accept(root, proposal)
    assert raised.value.code == "governance.human_required"
    assert load_proposal(root, proposal.proposal_id).state is ProposalState.READY_FOR_REVIEW
    monkeypatch.delenv("CLAUDECODE")
    accept(root, proposal)
    agent_marker_env(monkeypatch, "CODEX_SANDBOX")
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert raised.value.code == "governance.human_required"
    assert shared_files(tmp_path) == [] and not (root / TARGET).exists()


def test_no_tty_refuses_review_accept_and_promote(setup, monkeypatch):
    from eos_kb.comms import human_gate
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    monkeypatch.setattr(human_gate, "is_interactive", lambda: False)
    with pytest.raises(GovernanceError) as raised:
        accept(root, proposal)
    assert raised.value.code == "governance.human_required"
    monkeypatch.setattr(human_gate, "is_interactive", lambda: True)
    accept(root, proposal)
    monkeypatch.setattr(human_gate, "is_interactive", lambda: False)
    with pytest.raises(GovernanceError) as raised:
        promote_proposal(root, proposal.proposal_id, session_id="s1")
    assert raised.value.code == "governance.human_required"
    assert shared_files(tmp_path) == []


def test_rejecting_a_candidate_is_allowed_without_a_human(setup, monkeypatch):
    from eos_kb.comms import human_gate
    tmp_path, root, _ = setup
    proposal = propose(tmp_path, root)
    monkeypatch.setattr(human_gate, "is_interactive", lambda: False)
    agent_marker_env(monkeypatch)
    review_proposal(root, proposal.proposal_id, actor="tester", session_id="s1", decision="rejected")
    assert load_proposal(root, proposal.proposal_id).state is ProposalState.REJECTED


def test_plain_proposal_unaffected_by_the_human_gate(setup, monkeypatch):
    from eos_kb.comms import human_gate
    tmp_path, root, _ = setup
    plain = capture_proposal(root, target=TARGET, session_id="s1", proposal_file=write_proposal(tmp_path / "q.yaml", None))
    monkeypatch.setattr(human_gate, "is_interactive", lambda: False)
    agent_marker_env(monkeypatch)
    accept(root, plain)
    assert promote_proposal(root, plain.proposal_id, session_id="s1").state is ProposalState.PROMOTED
    assert shared_files(tmp_path) == []
