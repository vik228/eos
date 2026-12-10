"""The shared layer reads slice 2's real case index, filled by reindex from the case markdown."""

from __future__ import annotations

from comms_case_support import NOW, cfg, conn, kb  # noqa: F401

from eos_kb.comms.observations import backed_observations, confirmed_case_ids, observation_put
from eos_kb.comms.reindex import reindex
from eos_kb.comms.shared_due import eligible_observations


def test_confirmed_cases_come_from_reindexed_markdown(kb, conn):
    assert confirmed_case_ids(conn, ["release-freeze"]) == set()  # nothing indexed yet
    reindex(conn, kb, now=NOW)
    assert confirmed_case_ids(conn, ["release-freeze", "migration-ordering", "ghost-case", ""]) == {
        "release-freeze", "migration-ordering"}
    conn.execute("UPDATE case_index SET confirmation = 'self_confirmed' WHERE case_id = 'migration-ordering'")
    assert confirmed_case_ids(conn, ["migration-ordering"]) == set()  # only the user's own confirmation counts


def test_eligible_observations_follow_observation_cases(kb, conn, cfg):
    reindex(conn, kb, now=NOW)
    backed = observation_put(conn, "Checks a stated constraint first", "reasoning_style", "release-freeze", NOW, cfg=cfg)
    ghost = observation_put(conn, "Asks for a second reviewer", "reasoning_style", "ghost-case", NOW, cfg=cfg)
    other = observation_put(conn, "Writes short replies", "communication_style", "release-freeze", NOW, cfg=cfg)
    assert [r["id"] for r in eligible_observations(conn, ("reasoning_style",))] == [backed["observation_id"]]
    assert eligible_observations(conn, ()) == []
    # A later link moves observations.case_ref to an unconfirmed case; the earlier confirmed link still backs it.
    observation_put(conn, "Checks a stated constraint first", "reasoning_style", "ghost-case", NOW, cfg=cfg)
    assert conn.execute("SELECT case_ref FROM observations WHERE id = ?",
                        (backed["observation_id"],)).fetchone()[0] == "ghost-case"
    ids = [r["id"] for r in backed_observations(conn, ["reasoning_style", "communication_style"])]
    assert ids == [backed["observation_id"], other["observation_id"]] and ghost["observation_id"] not in ids
