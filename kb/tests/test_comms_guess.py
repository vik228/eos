from __future__ import annotations

import pytest
from comms_slice2_support import NOW, add_case, add_guess, add_thread
from comms_support import conn, env  # noqa: F401

from eos_kb.comms import guesses
from eos_kb.comms.errors import CommsError


def labels(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM labels ORDER BY id")]


def guess(conn, gid):
    return dict(conn.execute("SELECT * FROM guesses WHERE id = ?", (gid,)).fetchone())


@pytest.fixture
def seeded(conn):
    add_thread(conn, "T1")
    add_case(conn, "case-a", rows=[(1, "explicit", "confirmed", None), (2, "reversed", "confirmed", None)])
    return conn


def test_prepare_guess_validates_and_picks_riskiest_latest_kind(seeded):
    assert guesses.prepare_guess(seeded, ["case-a"]) == "reversed"
    with pytest.raises(CommsError) as exc:
        guesses.prepare_guess(seeded, ["case-a", "missing"])
    assert exc.value.key == "backing_cases"
    add_case(seeded, "case-u", confirmation="unconfirmed", rows=[(1, "delegated", "unconfirmed", None)])
    assert guesses.prepare_guess(seeded, ["case-u"]) is None


def test_prepare_ignores_superseded_rows(conn):
    add_case(conn, "case-b", rows=[(1, "reversed", "confirmed", "case-b#2"), (2, "explicit", "confirmed", None)])
    assert guesses.prepare_guess(conn, ["case-b"]) == "explicit"


def test_auto_score_match_and_contradict_write_auto_label(seeded):
    g1, g2 = add_guess(seeded), add_guess(seeded)
    assert guesses.score_guess(seeded, g1, "approved", "match", "auto", NOW)["scored"] is True
    guesses.score_guess(seeded, g2, "rejected", "contradict", "auto", NOW)
    row = guess(seeded, g1)
    assert (row["score"], row["scored_by"], row["real_call"], row["scored_at"]) == (
        "match", "auto", "approved", "2026-12-10T12:00:00Z")
    assert [(l["subject_kind"], l["source"], l["value"]) for l in labels(seeded)] == [
        ("guess", "auto_score", "match"), ("guess", "auto_score", "contradict")]


def test_unclear_never_scores_and_goes_to_sitting(seeded):
    gid = add_guess(seeded)
    out = guesses.score_guess(seeded, gid, "hmm", "unclear", "auto", NOW)
    assert out["scored"] is False
    assert guess(seeded, gid)["score"] is None and guess(seeded, gid)["scored_by"] is None
    assert labels(seeded) == []
    item = seeded.execute("SELECT kind, subject_id, klass FROM sitting_queue").fetchall()
    assert [tuple(r) for r in item] == [("guess_unclear", str(gid), 3)]
    guesses.score_guess(seeded, gid, "hmm", "unclear", "auto", NOW)  # no duplicate open item
    assert seeded.execute("SELECT COUNT(*) FROM sitting_queue").fetchone()[0] == 1


def test_user_score_is_explicit_and_cannot_be_unclear(seeded):
    gid = add_guess(seeded)
    with pytest.raises(CommsError) as exc:
        guesses.score_guess(seeded, gid, None, "unclear", "user", NOW)
    assert exc.value.key == "verdict"
    guesses.score_guess(seeded, gid, None, "contradict", "user", NOW)
    assert guess(seeded, gid)["scored_by"] == "user"
    assert labels(seeded)[0]["source"] == "explicit"


def test_rescore_refused_and_unknown_guess(seeded):
    gid = add_guess(seeded)
    guesses.score_guess(seeded, gid, "x", "match", "auto", NOW)
    for by, verdict in (("auto", "contradict"), ("user", "match")):
        with pytest.raises(CommsError) as exc:
            guesses.score_guess(seeded, gid, "y", verdict, by, NOW)
        assert exc.value.key == "guess_id"
    assert guess(seeded, gid)["score"] == "match" and len(labels(seeded)) == 1
    with pytest.raises(CommsError):
        guesses.score_guess(seeded, 999, "y", "match", "auto", NOW)


def test_report_counts_only_confirmed_backing_and_percent_at_ten(conn):
    add_thread(conn, "T1")
    add_case(conn, "case-a", rows=[(1, "explicit", "confirmed", None)])
    add_case(conn, "case-u", confirmation="unconfirmed", rows=[(1, "explicit", "unconfirmed", None)])
    add_case(conn, "case-s", confirmation="self_confirmed", rows=[(1, "explicit", "unconfirmed", None)])
    for i in range(9):
        guesses.score_guess(conn, add_guess(conn), "x", "match" if i < 6 else "contradict", "auto", NOW)
    guesses.score_guess(conn, add_guess(conn, backing=("case-u",)), "x", "match", "auto", NOW)  # not counted
    add_guess(conn)  # unscored, not counted
    out = guesses.guess_report(conn)["kinds"]["explicit"]
    assert (out["scored"], out["match"], out["contradict"], out["percent"]) == (9, 6, 3, None)
    assert "agreement 6/9" in guesses.guess_report(conn)["text"]
    guesses.score_guess(conn, add_guess(conn, backing=("case-s",)), "x", "match", "auto", NOW)
    out = guesses.guess_report(conn)
    assert out["kinds"]["explicit"]["scored"] == 10 and out["kinds"]["explicit"]["percent"] == 70
    assert "agreement 7/10 (70%)" in out["text"]


def test_consistency_baseline_from_superseded_confirmed_rows(conn):
    add_case(conn, "c1", rows=[(1, "explicit", "confirmed", "c1#2"), (2, "delegated", "confirmed", "c1#3"),
                               (3, "reversed", "confirmed", None)])
    add_case(conn, "c2", confirmation="unconfirmed", rows=[(1, "explicit", "unconfirmed", "c2#2"),
                                                           (2, "reversed", "unconfirmed", None)])
    out = guesses.guess_report(conn)
    assert out["consistency"] == {"consistent": 1, "total": 2}
    assert "your own consistency 1/2" in out["text"]


def test_unclear_keeps_the_real_call_and_shows_both_calls_in_the_note(seeded):
    gid = add_guess(seeded)
    guesses.score_guess(seeded, gid, "hold the release", "unclear", "auto", NOW)
    g = guess(seeded, gid)
    assert g["real_call"] == "hold the release" and g["score"] is None
    note = seeded.execute("SELECT note FROM sitting_queue").fetchone()[0]
    assert "ship it" in note and "hold the release" in note
    guesses.score_guess(seeded, gid, None, "match", "user", NOW)
    assert guess(seeded, gid)["real_call"] == "hold the release"  # the user's answer keeps it
