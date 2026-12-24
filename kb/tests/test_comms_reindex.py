from __future__ import annotations

import json
import shutil
from datetime import timedelta

from comms_case_support import FIXTURES, LATER, NOW, case_text, cfg, conn, kb, user_confirms  # noqa: F401

from eos_kb.comms.reindex import case_kind_for, reindex
from eos_kb.governance import capture_proposal, load_proposal
from eos_kb.sessions import start_session

import yaml

TABLES = ("case_index", "subdecision_index", "risk_index", "case_fts", "case_proposals", "reindex_errors")


def dump(conn):
    out = {}
    for table in TABLES:
        out[table] = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
    return out


def propose(kb, text, tmp_path, name="p"):
    """A proposal made outside comms (plain governance), as the brief's duplicate case needs."""
    session = start_session(kb, cwd=kb, agent="test", profile="work")["session_id"]
    f = tmp_path / f"{name}.yaml"
    f.write_text(yaml.safe_dump({"summary": "s", "evidence": [], "source_paths": [], "confidence": "high",
                                 "known_gaps": [], "suggested_freshness": {}, "conflicts": [],
                                 "result_content": text}), encoding="utf-8")
    case_id = text.split("case_id: ")[1].split("\n")[0]
    return capture_proposal(kb, target=f"projects/comms/cases/{case_id}.md", proposal_file=f, session_id=session)


def with_row4(kb):
    text = (kb / "projects/comms/cases/migration-ordering.md").read_text()
    return text.replace("\n\n## Quotes", "\n| 4 | 2026-07-01 | Who reviews paired migrations? | a / b | Asha | delegated"
                                          " | 2026-07-01 | |\n\n## Quotes")


def test_rebuild_is_byte_for_byte_and_never_uses_the_clock(kb, conn):
    report = reindex(conn, kb, now=NOW)
    assert (report.cases, report.subdecisions, report.risks, report.errors) == (2, 4, 1, 0)
    first = dump(conn)
    reindex(conn, kb, now=NOW + timedelta(days=30))
    assert dump(conn) == first
    for table in TABLES:
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    reindex(conn, kb, now=LATER)
    assert dump(conn) == first
    row = conn.execute("SELECT * FROM case_index WHERE case_id = 'migration-ordering'").fetchone()
    assert row["updated_at"] == "2026-05-20" and row["confirmation"] == "confirmed"
    assert row["latest_subdecision_id"] == "migration-ordering#3"
    assert row["people_json"] == '["Asha","Ravi"]' and row["risk_links_json"] == '["cache-layer-drift"]'
    assert row["error"] is None and row["pending_proposal_id"] is None
    sub = conn.execute("SELECT * FROM subdecision_index WHERE id = 'migration-ordering#1'").fetchone()
    assert sub["superseded_by"] == "migration-ordering#3" and sub["case_seq"] == 1 and sub["kind"] == "explicit"
    risk = conn.execute("SELECT * FROM risk_index").fetchone()
    assert risk["linked_cases_json"] == '["migration-ordering"]'


def test_open_proposal_on_a_new_case_is_unconfirmed(kb, conn, tmp_path):
    new = case_text("hotfix-review", title="Hotfix review")
    proposal = propose(kb, new, tmp_path)
    reindex(conn, kb, now=NOW)
    case = conn.execute("SELECT * FROM case_index WHERE case_id = 'hotfix-review'").fetchone()
    assert case["confirmation"] == "unconfirmed" and case["pending_proposal_id"] == proposal.proposal_id
    sub = conn.execute("SELECT * FROM subdecision_index WHERE case_id = 'hotfix-review'").fetchone()
    assert sub["confirmation"] == "unconfirmed" and sub["proposal_id"] == proposal.proposal_id
    state = conn.execute("SELECT * FROM case_proposals").fetchone()
    assert state["state"] == "ready_for_review" and state["case_kind"] == "accepted_other_view"
    assert json.loads(state["new_kinds_json"]) == ["accepted_other_view"]
    conn.execute("INSERT INTO self_confirmations(proposal_id, case_id, case_kind, confirmed_at) VALUES (?,?,?,?)",
                 (proposal.proposal_id, "hotfix-review", "accepted_other_view", "2026-12-10T12:00:00Z"))
    reindex(conn, kb, now=NOW)
    assert conn.execute("SELECT confirmation FROM case_index WHERE case_id = 'hotfix-review'").fetchone()[0] \
        == "self_confirmed"


def test_proposal_adding_row_4_to_a_confirmed_case(kb, conn, tmp_path):
    proposal = propose(kb, with_row4(kb), tmp_path)
    reindex(conn, kb, now=NOW)
    case = conn.execute("SELECT * FROM case_index WHERE case_id = 'migration-ordering'").fetchone()
    assert case["confirmation"] == "confirmed" and case["pending_proposal_id"] == proposal.proposal_id
    rows = {r["case_seq"]: r for r in conn.execute("SELECT * FROM subdecision_index WHERE case_id = 'migration-ordering'")}
    assert {n: r["confirmation"] for n, r in rows.items()} == {1: "confirmed", 2: "confirmed", 3: "confirmed",
                                                              4: "unconfirmed"}
    assert rows[4]["proposal_id"] == proposal.proposal_id and rows[3]["proposal_id"] is None
    assert rows[3]["superseded_by"] is None and rows[1]["superseded_by"] == "migration-ordering#3"
    assert case["latest_subdecision_id"] == "migration-ordering#3"  # an unconfirmed row never becomes the latest
    assert conn.execute("SELECT case_kind FROM case_proposals").fetchone()[0] == "delegated"


def test_promoted_and_rejected_proposals_are_recorded(kb, conn, tmp_path):
    first = propose(kb, case_text("hotfix-review", title="Hotfix review"), tmp_path, "a")
    second = propose(kb, case_text("rollback-owner", title="Rollback owner"), tmp_path, "b")
    user_confirms(kb, first.proposal_id)
    user_confirms(kb, second.proposal_id, decision="rejected")
    reindex(conn, kb, now=NOW)
    states = {r["proposal_id"]: r["state"] for r in conn.execute("SELECT * FROM case_proposals")}
    assert states == {first.proposal_id: "promoted", second.proposal_id: "rejected"}
    assert load_proposal(kb, first.proposal_id).state.value == "promoted"
    confirmation = {r["case_id"]: r["confirmation"] for r in conn.execute("SELECT * FROM case_index")}
    assert confirmation["hotfix-review"] == "confirmed" and "rollback-owner" not in confirmation


def test_a_bad_file_is_an_error_row_and_others_still_index(kb, conn):
    shutil.copy(FIXTURES / "bad_cases" / "malformed-row.md", kb / "projects/comms/cases/malformed-row.md")
    (kb / "projects/comms/cases/wrong-name.md").write_text(case_text("not-the-stem"))
    report = reindex(conn, kb, now=NOW)
    assert report.cases == 2 and report.errors == 2
    errors = {r["path"]: r["error"] for r in conn.execute("SELECT * FROM reindex_errors")}
    assert "line 14" in errors["projects/comms/cases/malformed-row.md"]
    assert "frontmatter.case_id" in errors["projects/comms/cases/wrong-name.md"]
    assert conn.execute("SELECT COUNT(*) FROM case_index WHERE case_id = 'malformed-row'").fetchone()[0] == 0


def test_bad_risk_link_and_bad_risks_file(kb, conn):
    (kb / "projects/comms/risks.md").write_text("## Bad Slug\nx\n")
    report = reindex(conn, kb, now=NOW)
    assert report.errors == 1 and report.risks == 0
    assert conn.execute("SELECT path FROM reindex_errors").fetchone()[0] == "projects/comms/risks.md"
    assert "cache-layer-drift" in conn.execute("SELECT error FROM case_index WHERE case_id = 'migration-ordering'"
                                               ).fetchone()[0]


def test_two_open_proposals_for_one_target_index_the_smallest_id(kb, conn, tmp_path):
    text = case_text("hotfix-review", title="Hotfix review")
    a, b = propose(kb, text, tmp_path, "a"), propose(kb, text, tmp_path, "b")
    low, high = sorted([a.proposal_id, b.proposal_id])
    reindex(conn, kb, now=NOW)
    assert conn.execute("SELECT pending_proposal_id FROM case_index WHERE case_id = 'hotfix-review'").fetchone()[0] == low
    errors = [dict(r) for r in conn.execute("SELECT * FROM reindex_errors")]
    assert len(errors) == 1 and high in errors[0]["path"] and low in errors[0]["error"]
    assert conn.execute("SELECT COUNT(*) FROM case_proposals").fetchone()[0] == 2


def test_case_kind_for_picks_the_riskiest():
    assert case_kind_for(["explicit", "delegated"]) == "delegated"
    assert case_kind_for(["scope_clarified", "accepted_other_view", "explicit"]) == "accepted_other_view"
    assert case_kind_for(["reversed", "accepted_other_view"]) == "reversed"


ROUTER = "---\ntitle: Cases\ntype: Router\ngenerated: true\n---\n# Cases\n\n- [a case](a-case.md)\n"


def test_a_generated_router_in_the_cases_directory_is_not_a_case(kb, conn):
    (kb / "projects/comms/cases/index.md").write_text(ROUTER, encoding="utf-8")
    report = reindex(conn, kb, now=NOW)
    assert (report.cases, report.errors) == (2, 0)
    assert conn.execute("SELECT COUNT(*) FROM reindex_errors").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM case_index WHERE case_id = 'index'").fetchone()[0] == 0


def test_a_malformed_real_case_is_still_reported_beside_a_router(kb, conn):
    (kb / "projects/comms/cases/index.md").write_text(ROUTER, encoding="utf-8")
    (kb / "projects/comms/cases/broken.md").write_text("---\ntitle: Broken\ntype: Note\n---\nno case sections\n",
                                                       encoding="utf-8")
    report = reindex(conn, kb, now=NOW)
    assert report.errors == 1
    assert conn.execute("SELECT path FROM reindex_errors").fetchone()[0] == "projects/comms/cases/broken.md"


def test_a_non_generated_file_named_index_is_still_reported(kb, conn):
    (kb / "projects/comms/cases/index.md").write_text("---\ntitle: X\ntype: Note\n---\nbody\n", encoding="utf-8")
    report = reindex(conn, kb, now=NOW)
    assert report.errors == 1
