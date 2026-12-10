from __future__ import annotations

import pytest
from comms_case_support import NOW, case_text, cfg, conn, kb, user_confirms  # noqa: F401
from test_comms_reindex import propose

from eos_kb.comms.errors import CommsError
from eos_kb.comms.observations import is_pattern, observation_put, pattern_cases, would_complete_pattern
from eos_kb.comms.reindex import reindex

TEXT = "Asks for a second reviewer on risky changes"


def put(conn, cfg, case_ref, text=TEXT, category="review"):
    return observation_put(conn, text, category, case_ref, NOW, cfg=cfg)


def test_upsert_normalises_text_and_bumps_count(conn, cfg):
    first = put(conn, cfg, "migration-ordering")
    again = put(conn, cfg, "release-freeze", text="  asks for a SECOND reviewer   on risky changes ")
    other = put(conn, cfg, "release-freeze", category="style")
    assert first["observation_id"] == again["observation_id"] != other["observation_id"]
    assert again["count"] == 2 and other["count"] == 1
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 2
    put(conn, cfg, "release-freeze")  # the same case twice is still one link
    assert conn.execute("SELECT COUNT(*) FROM observation_cases").fetchone()[0] == 3


def test_filtered_text_is_refused(conn, cfg):
    with pytest.raises(CommsError) as exc:
        put(conn, cfg, "release-freeze", text="Went on sabbatical, so asked for cover")
    assert exc.value.key == "text"
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0
    with pytest.raises(CommsError) as exc:
        put(conn, cfg, "Not A Slug")
    assert exc.value.key == "case_ref"


def test_two_subdecisions_in_one_topic_count_as_one_case(kb, conn, cfg):
    reindex(conn, kb, now=NOW)
    oid = put(conn, cfg, "migration-ordering")["observation_id"]
    put(conn, cfg, "migration-ordering")  # another sub-decision of the same topic repeats it
    assert pattern_cases(conn, oid) == {"migration-ordering"} and not is_pattern(conn, oid)


def test_two_confirmed_cases_make_a_pattern(kb, conn, cfg):
    reindex(conn, kb, now=NOW)
    oid = put(conn, cfg, "migration-ordering")["observation_id"]
    out = put(conn, cfg, "release-freeze")
    assert out["pattern"] is True and out["confirmed_cases"] == ["migration-ordering", "release-freeze"]
    assert is_pattern(conn, oid)


def test_unconfirmed_cases_never_count(kb, conn, cfg, tmp_path):
    propose(kb, case_text("hotfix-review", title="Hotfix review"), tmp_path)
    reindex(conn, kb, now=NOW)
    oid = put(conn, cfg, "migration-ordering")["observation_id"]
    put(conn, cfg, "hotfix-review")
    put(conn, cfg, "never-indexed")
    assert pattern_cases(conn, oid) == {"migration-ordering"} and not is_pattern(conn, oid)
    conn.execute("INSERT INTO self_confirmations(proposal_id, case_id, case_kind, confirmed_at) "
                 "SELECT pending_proposal_id, case_id, 'accepted_other_view', 'x' FROM case_index "
                 "WHERE case_id = 'hotfix-review'")
    reindex(conn, kb, now=NOW)
    assert not is_pattern(conn, oid)  # self_confirmed does not count either


def test_would_complete_pattern(kb, conn, cfg, tmp_path):
    proposal = propose(kb, case_text("hotfix-review", title="Hotfix review"), tmp_path)
    reindex(conn, kb, now=NOW)
    assert not would_complete_pattern(conn, "hotfix-review")  # not linked to anything yet
    oid = put(conn, cfg, "migration-ordering")["observation_id"]
    assert not would_complete_pattern(conn, "hotfix-review")  # still not linked
    put(conn, cfg, "hotfix-review")
    assert would_complete_pattern(conn, "hotfix-review")      # one confirmed case, this one would be the second
    assert not would_complete_pattern(conn, "migration-ordering")  # already confirmed
    put(conn, cfg, "release-freeze")  # a second confirmed case: the pattern already exists
    assert is_pattern(conn, oid) and not would_complete_pattern(conn, "hotfix-review")
    user_confirms(kb, proposal.proposal_id)
    reindex(conn, kb, now=NOW)
    assert len(pattern_cases(conn, oid)) == 3
