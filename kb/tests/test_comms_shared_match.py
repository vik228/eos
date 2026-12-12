from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from comms_support import FIXTURE, NOW, WORKTREE, call, conn, env  # noqa: F401

from eos_kb.cli import main
from eos_kb.comms import shared_match
from eos_kb.comms.config import load_config
from eos_kb.comms.errors import CommsError
from eos_kb.comms.kbcli import VERBS
from eos_kb.comms.mcp_defs import COMMS_TOOL_DEFINITIONS
from eos_kb.comms.shared_due import match_due
from eos_kb.comms import human_gate
from eos_kb.comms.human_gate import AGENT_MARKERS
from eos_kb.comms.shared_match import run_match
from eos_kb.comms.store import iso, open_store
from eos_kb.comms.tools import TOOL_FUNCTIONS


@pytest.fixture
def two(env, tmp_path):
    """Profiles 'work' and 'personal' with their own stores. 'personal' allows a different category set."""
    home_dir = tmp_path / "profiles" / "personal"
    home_dir.mkdir(parents=True)
    text = FIXTURE.read_text().replace("profile: work", "profile: personal").replace(
        "allow_list: [reasoning_style, communication_style]", "allow_list: [reasoning_style, learning_interests]")
    (home_dir / "comms.yaml").write_text(text)
    return env


def obs(db, text, category, case_ref, first="2026-12-01T00:00:00Z", confirmed=True):
    if confirmed:
        db.execute("INSERT OR IGNORE INTO case_index(case_id, confirmation) VALUES (?, 'confirmed')", (case_ref,))
    cur = db.execute("INSERT INTO observations(text, category, case_ref, count, first_seen_at, last_seen_at) "
                     "VALUES (?,?,?,?,?,?)", (text, category, case_ref, 1, first, first))
    db.execute("INSERT INTO observation_cases(observation_id, case_id) VALUES (?,?)", (cur.lastrowid, case_ref))
    db.commit()


@pytest.fixture
def seeded(two):
    a, b = open_store("work", two), open_store("personal", two)
    obs(a, "WORK-TEXT-ONE", "reasoning_style", "CA1")
    obs(a, "WORK-TEXT-TWO", "communication_style", "CA2")
    obs(a, "WORK-UNLISTED", "technical_skills", "CA3")
    obs(a, "WORK-UNCONFIRMED", "reasoning_style", "CA4", confirmed=False)
    obs(b, "HOME-TEXT-ONE", "reasoning_style", "CB1")
    obs(b, "HOME-TEXT-TWO", "learning_interests", "CB2")
    a.close(); b.close()
    return two


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(human_gate, "is_interactive", lambda: True)
    for name in AGENT_MARKERS:
        monkeypatch.delenv(name, raising=False)


def rows(profile, env, sql):
    db = open_store(profile, env)
    try:
        return [tuple(r) for r in db.execute(sql)]
    finally:
        db.close()


def test_refuses_without_tty(seeded, monkeypatch):
    monkeypatch.setattr(human_gate, "is_interactive", lambda: False)
    with pytest.raises(CommsError) as exc:
        run_match("work", "personal", ["A1 B1"], environ=seeded)
    assert exc.value.key == "tty"
    assert rows("work", seeded, "SELECT * FROM shared_match_runs") == []


def test_default_is_interactive_check_false_under_pytest_capture(seeded):
    assert human_gate.is_interactive() is False


@pytest.mark.parametrize("marker", AGENT_MARKERS)
def test_refuses_with_each_agent_marker(seeded, tty, marker):
    with pytest.raises(CommsError) as exc:
        run_match("work", "personal", ["A1 B1"], environ={**seeded, marker: "1"})
    assert exc.value.key == "session" and marker in str(exc.value)


def test_refuses_same_profile(seeded, tty):
    with pytest.raises(CommsError) as exc:
        run_match("work", "work", [], environ=seeded)
    assert exc.value.key == "profile"


def test_lists_only_allowed_confirmed_observations_per_side(seeded, tty):
    out = run_match("work", "personal", [], environ=seeded, now=NOW, read_line=lambda _: "")["text"]
    assert out.startswith("No pair marked")
    left = shared_match.side_items("work", "A", seeded)
    right = shared_match.side_items("personal", "B", seeded)
    assert [(i.label, i.text) for i in left] == [("A1", "WORK-TEXT-ONE"), ("A2", "WORK-TEXT-TWO")]
    assert [(i.label, i.text) for i in right] == [("B1", "HOME-TEXT-ONE"), ("B2", "HOME-TEXT-TWO")]
    wide = shared_match.render_lists("work", "personal", left, right, width=120)
    narrow = shared_match.render_lists("work", "personal", left, right, width=60)
    for text in (wide, narrow):
        assert "WORK-UNLISTED" not in text and "WORK-UNCONFIRMED" not in text and "HOME-TEXT-ONE" in text
    assert " | " in wide and "work:" in narrow


def test_pair_recorded_on_both_sides_without_foreign_text(seeded, tty):
    out = run_match("work", "personal", ["A1 B1"], environ=seeded, now=NOW)
    (match_id,) = out["match_ids"]
    a = rows("work", seeded, "SELECT match_id, observation_id, other_profile, matched_at FROM observation_matches")
    b = rows("personal", seeded, "SELECT match_id, observation_id, other_profile, matched_at FROM observation_matches")
    assert a == [(match_id, 1, "personal", iso(NOW))] and b == [(match_id, 1, "work", iso(NOW))]
    assert len(match_id) == 32 and match_id in out["text"]
    assert rows("work", seeded, "SELECT other_profile FROM shared_match_runs") == [("personal",)]
    assert rows("personal", seeded, "SELECT other_profile FROM shared_match_runs") == [("work",)]
    # no text from the other side in any text column of either store
    for profile, foreign in (("work", "HOME-"), ("personal", "WORK-")):
        db = open_store(profile, seeded)
        try:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                for row in db.execute(f"SELECT * FROM {table}"):
                    assert not any(isinstance(v, str) and foreign in v for v in tuple(row)), (profile, table)
        finally:
            db.close()


def test_run_row_written_without_pairs(seeded, tty):
    run_match("work", "personal", [], environ=seeded, now=NOW, read_line=lambda _: "")
    assert len(rows("work", seeded, "SELECT * FROM shared_match_runs")) == 1
    assert len(rows("personal", seeded, "SELECT * FROM shared_match_runs")) == 1
    assert rows("work", seeded, "SELECT * FROM observation_matches") == []


def test_interactive_pairs(seeded, tty, capsys):
    lines = iter(["a1 b1", ""])
    out = run_match("work", "personal", [], environ=seeded, now=NOW, read_line=lambda _: next(lines))
    assert out["pairs"] == 1 and "WORK-TEXT-ONE" in capsys.readouterr().out


def test_refuses_cross_category_unknown_and_repeat(seeded, tty):
    for bad in ("A1 B2", "A9 B1", "A1"):
        with pytest.raises(CommsError):
            run_match("work", "personal", [bad], environ=seeded, now=NOW)
    with pytest.raises(CommsError):
        run_match("work", "personal", ["A1 B1", "A1 B1"], environ=seeded, now=NOW)
    assert rows("work", seeded, "SELECT * FROM observation_matches") == []
    assert rows("work", seeded, "SELECT * FROM shared_match_runs") == []
    run_match("work", "personal", ["A1 B1"], environ=seeded, now=NOW)
    with pytest.raises(CommsError) as exc:
        run_match("work", "personal", ["A1 B1"], environ=seeded, now=NOW)
    assert "already matched" in str(exc.value)
    assert "(matched)" in shared_match.render_lists(
        "work", "personal", shared_match.side_items("work", "A", seeded), [], width=60)


def test_cli_main(seeded, tty, monkeypatch, capsys):
    for key, value in seeded.items():
        monkeypatch.setenv(key, value)
    assert main(["shared", "match", "work", "personal", "--pair", "A1:B1"]) == 0
    assert "match id" in capsys.readouterr().out
    assert main(["shared", "match", "work", "work", "--pair", "A1:B1"]) != 0
    assert "must differ" in capsys.readouterr().err
    monkeypatch.setattr(human_gate, "is_interactive", lambda: False)
    assert main(["--json", "shared", "match", "work", "personal"]) != 0
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "shared.error"


def test_import_graph_keeps_match_out_of_mcp():
    code = ("import sys, eos_kb.mcp_tools, eos_kb.comms.tools, eos_kb.comms.kbcli\n"
            "assert 'eos_kb.comms.shared_match' not in sys.modules\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env={"PATH": "", "EOS_ROOT": str(WORKTREE), "PYTHONPATH": str(WORKTREE / "kb" / "src")})
    assert done.returncode == 0, done.stderr


def test_no_mcp_tool_or_comms_verb_is_a_match_command():
    names = set(TOOL_FUNCTIONS) | {d["name"] for d in COMMS_TOOL_DEFINITIONS} | set(VERBS) | set(VERBS.values())
    assert not [n for n in names if "match" in n and n != "comms_batch_preview"]


# match_due

def due(conn, env, now=NOW):
    return match_due(conn, load_config("work", environ=env), now)


def test_not_due_on_empty_store(env, conn):
    assert due(conn, env) == {"due": False, "reason": "no new observations since the last match",
                              "new_observations": 0}


def test_due_by_count_counts_only_allowed_confirmed(env, conn):
    for n in range(4):
        obs(conn, f"t{n}", "reasoning_style", f"C{n}")
    obs(conn, "x", "technical_skills", "CX")
    obs(conn, "y", "reasoning_style", "CY", confirmed=False)
    assert due(conn, env)["due"] is False and due(conn, env)["new_observations"] == 4
    obs(conn, "t5", "communication_style", "C5")
    assert due(conn, env)["due"] is True and due(conn, env)["new_observations"] == 5


def test_due_by_age_and_reset_by_run(env, conn):
    obs(conn, "old", "reasoning_style", "C1", first="2026-10-01T00:00:00Z")
    assert due(conn, env)["due"] is True
    obs(conn, "new", "reasoning_style", "C2", first="2026-12-09T00:00:00Z")
    conn.execute("INSERT INTO shared_match_runs(ran_at, other_profile) VALUES (?, 'personal')", ("2026-12-05T00:00:00Z",))
    conn.commit()
    assert due(conn, env) == {"due": False, "reason": "1 new observations, below the trigger of 5",
                              "new_observations": 1}
    later = NOW + timedelta(days=40)
    assert due(conn, env, later)["due"] is True


def test_due_reads_only_its_own_store(env, tmp_path, conn):
    other = open_store("elsewhere", env)
    for n in range(6):
        obs(other, f"t{n}", "reasoning_style", f"C{n}")
    other.close()
    assert due(conn, env)["new_observations"] == 0


def test_due_in_status_and_batch_line(env, conn):
    from comms_support import seed_thread, tid_of
    assert call(env, conn, "comms_status")["cross_side_match"]["due"] is False
    seed_thread(env, conn, "A1", last_activity_at="2026-12-10T10:00:00Z")
    call(env, conn, "comms_triage_put", thread_id=tid_of("A1"), lane="asks")
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("A1"), run_id=1, body_md="b")
    assert "Cross-side match" not in call(env, conn, "comms_batch_preview")["message"]
    for n in range(5):
        obs(conn, f"t{n}", "reasoning_style", f"C{n}")
    status = call(env, conn, "comms_status")
    assert status["cross_side_match"]["due"] is True and "DUE" in status["text"]
    msg = call(env, conn, "comms_batch_preview")["message"]
    assert msg.splitlines()[-1] == "Cross-side match ready: run `kb shared match` at a terminal."


def test_due_alone_does_not_make_an_empty_batch(env, conn):
    for n in range(5):
        obs(conn, f"t{n}", "reasoning_style", f"C{n}")
    assert call(env, conn, "comms_batch_preview")["message"] is None


def test_due_is_time_zone_independent(env, conn, monkeypatch):
    import time
    obs(conn, "a", "reasoning_style", "C1", first="2026-11-09T20:00:00Z")
    results = []
    for tz in ("UTC", "Asia/Kolkata"):
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        results.append(due(conn, env, datetime(2026, 12, 9, 20, 30, tzinfo=timezone.utc)))
    time.tzset()
    assert results[0] == results[1] and results[0]["due"] is True


def test_labels_are_observation_ids_not_positions(seeded, tty):
    db = open_store("work", seeded)
    obs(db, "WORK-LATE", "reasoning_style", "CA2", first="2026-12-02T00:00:00Z")
    late_id = db.execute("SELECT id FROM observations WHERE text='WORK-LATE'").fetchone()[0]
    db.close()
    left = shared_match.side_items("work", "A", seeded)
    assert [i.label for i in left] == ["A1", "A2", f"A{late_id}"]
    # a list that shrank (first observation no longer eligible) keeps the other labels the same
    db = open_store("work", seeded)
    db.execute("UPDATE case_index SET confirmation='unconfirmed' WHERE case_id='CA1'")
    db.commit()
    db.close()
    assert [i.label for i in shared_match.side_items("work", "A", seeded)] == ["A2", f"A{late_id}"]
    with pytest.raises(CommsError):  # A1 is gone; it must not silently mean another observation
        run_match("work", "personal", ["A1 B1"], environ=seeded, now=NOW)
    out = run_match("work", "personal", [f"A{late_id} B1"], environ=seeded, now=NOW)
    assert out["pairs"] == 1
    assert rows("work", seeded, "SELECT observation_id FROM observation_matches") == [(late_id,)]
