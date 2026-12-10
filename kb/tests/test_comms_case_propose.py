from __future__ import annotations

import json

import pytest
from comms_case_support import NOW, case_text, cfg, conn, kb, user_confirms  # noqa: F401
from test_comms_reindex import with_row4

from eos_kb.comms.case_propose import PENDING_QUEUE, propose_case
from eos_kb.comms.errors import CommsError
from eos_kb.comms.reindex import reindex
from eos_kb.governance import load_proposal

CASE = "hotfix-review"


def run(conn, cfg, kb, text=None, **kw):
    args = dict(case_markdown=text or case_text(CASE, title="Hotfix review"), summary="Hotfix review call",
                evidence=["https://example.slack.com/archives/C0TEST0001/p1"], agent_would_confirm=True,
                confidence="high", now=NOW)
    args.update(kw)
    return propose_case(conn, cfg, "work", kb, **args)


def test_creates_a_governance_proposal_and_never_the_case_file(conn, cfg, kb):
    out = run(conn, cfg, kb)
    assert out["case_id"] == CASE and out["case_kind"] == "accepted_other_view"
    assert out["state"] == "ready_for_review" and out["proposal_id"] in out["text"]
    assert not (kb / "projects/comms/cases" / f"{CASE}.md").exists()
    proposal = load_proposal(kb, out["proposal_id"])
    assert proposal.state.value == "ready-for-review" and proposal.target == f"projects/comms/cases/{CASE}.md"
    assert "case_id: hotfix-review" in proposal.result_content and "freshness: historical" in proposal.result_content
    assert proposal.summary == "Hotfix review call"
    assert not list(kb.rglob("proposal.yaml"))  # the proposal input lived outside the KB
    row = conn.execute("SELECT * FROM case_index WHERE case_id = ?", (CASE,)).fetchone()
    assert row["confirmation"] == "unconfirmed" and row["pending_proposal_id"] == out["proposal_id"]
    shadow = conn.execute("SELECT * FROM shadow").fetchone()
    assert (shadow["proposal_id"], shadow["case_kind"], shadow["agent_would_confirm"], shadow["source"]) == (
        out["proposal_id"], "accepted_other_view", 1, "extract")
    assert shadow["user_decision"] is None


def test_writes_the_pending_queue_pointer(conn, cfg, kb):
    out = run(conn, cfg, kb)
    queue = (kb / PENDING_QUEUE).read_text()
    assert "Case: Hotfix review" in queue and f"projects/comms/cases/{CASE}.md" in queue
    assert f"governance proposal {out['proposal_id']}; confirm with kb review/kb promote" in queue
    assert not (kb / "_pending-kb-updates.md").exists()


def test_refuses_a_second_open_proposal(conn, cfg, kb):
    first = run(conn, cfg, kb)
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, text=case_text(CASE, title="Hotfix review again"))
    assert exc.value.key == "case_markdown" and first["proposal_id"] in str(exc.value)
    assert conn.execute("SELECT COUNT(*) FROM shadow").fetchone()[0] == 1
    assert len(list((kb / ".eos/proposals").glob("*.json"))) == 1


def test_refuses_a_filtered_term_and_bad_input(conn, cfg, kb):
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, text=case_text(CASE).replace("Applies to hotfixes.", "Cover for a sabbatical."))
    assert exc.value.key == "case_markdown" and "leave" in str(exc.value)
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, summary="Covers a sabbatical")
    assert exc.value.key == "summary"
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, text="# not a case")
    assert exc.value.key == "frontmatter"
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, agent_would_confirm="yes")
    assert exc.value.key == "agent_would_confirm"
    assert not (kb / ".eos/proposals").exists() and conn.execute("SELECT COUNT(*) FROM shadow").fetchone()[0] == 0


def test_refuses_a_proposal_that_adds_nothing_to_a_confirmed_case(conn, cfg, kb):
    text = (kb / "projects/comms/cases/migration-ordering.md").read_text()
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, text=text)
    assert "no new sub-decision" in str(exc.value)


def test_new_row_on_a_confirmed_case_picks_its_kind(conn, cfg, kb):
    out = run(conn, cfg, kb, text=with_row4(kb))
    assert out["case_kind"] == "delegated"
    assert json.loads(conn.execute("SELECT new_kinds_json FROM case_proposals").fetchone()[0]) == ["delegated"]
    original = (kb / "projects/comms/cases/migration-ordering.md").read_text()
    assert "| 4 |" not in original  # the confirmed file is untouched


def test_user_review_and_promote_makes_the_case_confirmed(conn, cfg, kb):
    out = run(conn, cfg, kb)
    user_confirms(kb, out["proposal_id"])
    assert (kb / "projects/comms/cases" / f"{CASE}.md").is_file()
    reindex(conn, kb, now=NOW)
    row = conn.execute("SELECT * FROM case_index WHERE case_id = ?", (CASE,)).fetchone()
    assert row["confirmation"] == "confirmed" and row["pending_proposal_id"] is None
    assert conn.execute("SELECT state FROM case_proposals").fetchone()[0] == "promoted"
    shadow = conn.execute("SELECT user_decision, decided_at FROM shadow").fetchone()
    assert shadow["user_decision"] == "confirmed" and shadow["decided_at"]
    run(conn, cfg, kb, text=case_text(CASE, rows=[  # a new proposal is allowed once the first is promoted
        "| 1 | 2026-06-01 | May a hotfix ship during a freeze? | yes / no | yes, with a second reviewer"
        " | accepted_other_view | 2026-06-01 | |",
        "| 2 | 2026-07-01 | Who signs off? | a / b | Ravi | explicit | 2026-07-01 | |"], title="Hotfix review"))


def test_rejected_proposal_stays_unconfirmed_in_the_record(conn, cfg, kb):
    out = run(conn, cfg, kb)
    user_confirms(kb, out["proposal_id"], decision="rejected")
    reindex(conn, kb, now=NOW)
    assert conn.execute("SELECT COUNT(*) FROM case_index WHERE case_id = ?", (CASE,)).fetchone()[0] == 0
    assert conn.execute("SELECT user_decision FROM shadow").fetchone()[0] == "rejected"
    run(conn, cfg, kb)  # a rejected proposal no longer blocks a new one


def _migration_text(kb, row3=None, row4=None, sup3=None):
    text = (kb / "projects/comms/cases/migration-ordering.md").read_text()
    if row3:
        text = text.replace("scope_clarified", row3)
    if sup3:
        text = text.replace("| 2026-05-20 | |", f"| 2026-05-20 | {sup3} |")
    if row4:
        text = text.replace("\n\n## Quotes", f"\n{row4}\n\n## Quotes")
    return text


ROW4 = "| 4 | 2026-07-01 | Who reviews paired migrations? | a / b | Asha | explicit | 2026-07-01 | |"


def test_refuses_to_rewrite_a_confirmed_row(conn, cfg, kb):
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, text=_migration_text(kb, row3="reversed", row4=ROW4))
    assert exc.value.key == "case_markdown" and "row 3" in str(exc.value)
    assert conn.execute("SELECT COUNT(*) FROM case_proposals").fetchone()[0] == 0


def test_refuses_to_remove_a_confirmed_row(conn, cfg, kb):
    text = _migration_text(kb, row4=ROW4)
    text = "\n".join(line for line in text.splitlines() if not line.startswith("| 2 |"))
    with pytest.raises(CommsError) as exc:
        run(conn, cfg, kb, text=text)
    assert exc.value.key == "case_markdown" and "row 2" in str(exc.value)


def test_allows_filling_superseded_by_with_a_new_row(conn, cfg, kb):
    out = run(conn, cfg, kb, text=_migration_text(kb, row4=ROW4, sup3="4"))
    assert out["case_kind"] == "explicit"


def test_closing_frontmatter_line_with_trailing_spaces(conn, cfg, kb):
    text = case_text(CASE, title="Hotfix review").replace("freshness: historical\n---\n", "---  \n", 1)
    out = run(conn, cfg, kb, text=text)
    assert "freshness: historical" in load_proposal(kb, out["proposal_id"]).result_content
