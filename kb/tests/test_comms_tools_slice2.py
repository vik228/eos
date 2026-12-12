"""Slice 2 tools: case search and propose, observations, guess scoring, sitting, decisions lane."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from comms_case_support import case_text, kb, user_confirms  # noqa: F401
from comms_support import NOW, PROFILE, call, conn, seed_thread, tid_of  # noqa: F401
from comms_support import env as base_env

from eos_kb.comms.errors import CommsError
from eos_kb.comms.reindex import reindex
from eos_kb.comms.tools import TOOL_FUNCTIONS, dispatch


@pytest.fixture
def env(base_env):  # the same env, with a configured sensitive term
    env = base_env
    path = Path(env["EOS_PROFILE_ROOT"]) / PROFILE / "comms.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["filters"]["never_store"] = ["compensation", {"leave": ["sabbatical"]}]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return env


def indexed(conn, kb):
    reindex(conn, kb, now=NOW)


def test_case_search_returns_latest_rows_only(env, conn, kb):
    indexed(conn, kb)
    out = call(env, conn, "comms_case_search", query="migration")
    hit = next(r for r in out["results"] if r["case_id"] == "migration-ordering")
    assert hit["confirmation"] == "confirmed"
    assert {s["id"] for s in hit["latest"]} == {"migration-ordering#2", "migration-ordering#3"}
    assert "migration-ordering" in out["text"]


def test_case_search_checks_arguments(env, conn):
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_case_search", query="x", confirmation="maybe")
    assert exc.value.key == "confirmation"
    with pytest.raises(CommsError):
        call(env, conn, "comms_case_search", query="")


def test_case_propose_makes_an_unconfirmed_case_and_a_shadow_row(env, conn, kb):
    out = call(env, conn, "comms_case_propose", kb_root=kb, case_markdown=case_text("hotfix-review", title="Hotfix review"), summary="Hotfix rule",
               evidence=["thread T1"], agent_would_confirm=True, confidence="high")
    assert out["case_id"] == "hotfix-review" and out["case_kind"] == "accepted_other_view"
    found = call(env, conn, "comms_case_search", query="hotfix", confirmation="unconfirmed")["results"]
    assert found and "unconfirmed" in found[0]["label"]
    assert conn.execute("SELECT COUNT(*) FROM shadow WHERE proposal_id = ?", (out["proposal_id"],)).fetchone()[0] == 1
    with pytest.raises(CommsError) as exc:  # a second open proposal for the same case
        call(env, conn, "comms_case_propose", kb_root=kb, case_markdown=case_text("hotfix-review", title="Hotfix review"), summary="again",
             evidence=[], agent_would_confirm=False, confidence="low")
    assert out["proposal_id"] in str(exc.value)
    user_confirms(kb, out["proposal_id"])
    reindex(conn, kb, now=NOW)
    assert conn.execute("SELECT confirmation FROM case_index WHERE case_id = 'release-freeze'").fetchone()[0] == "confirmed"
    report = call(env, conn, "comms_shadow_report")
    assert "text" in report


def test_case_propose_refuses_a_filtered_term(env, conn, kb):
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_case_propose", kb_root=kb, case_markdown=case_text("hotfix-review", title="Hotfix review").replace("hotfixes", "sabbatical plans"),
             summary="s", evidence=[], agent_would_confirm=True, confidence="high")
    assert exc.value.key == "case_markdown"


def test_observation_put_filters_and_counts(env, conn, kb):
    indexed(conn, kb)
    out = call(env, conn, "comms_observation_put", text="Prefers paired migrations", category="process",
               case_ref="migration-ordering")
    assert isinstance(out, dict)
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_observation_put", text="talks about a sabbatical", category="x", case_ref="migration-ordering")
    assert exc.value.key == "text"


def _guess(env, conn, backing):
    seed_thread(env, conn, tid_of("T1"))
    return call(env, conn, "comms_guess_put", thread_id=tid_of("T1"), predicted_call="pair the migrations",
                backing_cases=backing, confidence=0.7)["guess_id"]


def test_guess_put_validates_backing_cases_and_stores_kind(env, conn, kb):
    indexed(conn, kb)
    seed_thread(env, conn, tid_of("T1"))
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_guess_put", thread_id=tid_of("T1"), predicted_call="x", backing_cases=["nope"], confidence=0.5)
    assert exc.value.key == "backing_cases"
    gid = _guess(env, conn, ["migration-ordering"])
    row = conn.execute("SELECT * FROM guesses WHERE id = ?", (gid,)).fetchone()
    assert row["created_at"] == "2026-12-10T12:00:00Z" and row["case_kind"] == "scope_clarified"


def test_guess_score_auto_and_user_paths(env, conn, kb):
    indexed(conn, kb)
    gid = _guess(env, conn, ["migration-ordering"])
    with pytest.raises(CommsError):
        call(env, conn, "comms_guess_score", guess_id=gid, real_call="x", verdict="maybe")
    unclear = call(env, conn, "comms_guess_score", guess_id=gid, real_call="paired, with a note", verdict="unclear")
    assert unclear["scored"] is False
    item = conn.execute("SELECT * FROM sitting_queue WHERE kind = 'guess_unclear'").fetchone()
    assert item["subject_id"] == str(gid)
    sitting = call(env, conn, "comms_sitting")
    assert "sitting" in sitting and "items" in sitting
    # the user's answer goes through the sitting, never through comms_guess_score
    conn.execute("INSERT INTO sittings(id, opened_at, local_day) VALUES (1, '2026-12-10T10:00:00Z', '2026-12-10')")
    conn.execute("UPDATE sitting_queue SET sitting_id = 1 WHERE id = ?", (item["id"],))
    conn.commit()
    assert call(env, conn, "comms_sitting")["sitting"]["items"][0]["kind"] == "guess_unclear"
    call(env, conn, "comms_sitting_answer", item_id=item["id"], value="match")
    scored = conn.execute("SELECT score, scored_by FROM guesses WHERE id = ?", (gid,)).fetchone()
    assert tuple(scored) == ("match", "user")
    with pytest.raises(CommsError):
        call(env, conn, "comms_guess_score", guess_id=gid, real_call="x", verdict="match")
    assert "agreement" in call(env, conn, "comms_guess_report")["text"]


def test_guess_score_has_no_by_argument(env):
    with pytest.raises(CommsError):
        dispatch(PROFILE, "comms_guess_score", {"guess_id": 1, "real_call": "x", "verdict": "match", "by": "user"},
                 environ=env)


def test_decisions_lane_needs_a_latest_conflict_or_none(env, conn, kb):
    indexed(conn, kb)
    seed_thread(env, conn, tid_of("T1"))
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions")
    assert exc.value.key == "conflicts_with"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions", conflicts_with="migration-ordering#1")
    assert "migration-ordering#2" in str(exc.value) and "migration-ordering#3" in str(exc.value)
    assert conn.execute("SELECT lane FROM threads WHERE id = ?", (tid_of("T1"),)).fetchone()[0] is None
    with pytest.raises(CommsError):
        call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions", conflicts_with="migration-ordering#9")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions", conflicts_with="migration-ordering#3")
    assert conn.execute("SELECT lane, conflicts_with FROM threads WHERE id = ?", (tid_of("T1"),)).fetchone()[:] == (
        "decisions", "migration-ordering#3")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions", conflicts_with="none")
    assert conn.execute("SELECT conflicts_with FROM threads WHERE id = ?", (tid_of("T1"),)).fetchone()[0] == "none"


def test_conflicts_with_is_not_allowed_with_other_lanes(env, conn, kb):
    indexed(conn, kb)
    seed_thread(env, conn, tid_of("T1"))
    for lane in ("asks", "waiting", None):
        with pytest.raises(CommsError) as exc:
            call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane=lane, conflicts_with="none")
        assert exc.value.key == "conflicts_with"
    with pytest.raises(CommsError):  # without a lane in the same call
        call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), conflicts_with="none")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="decisions", conflicts_with="none")
    call(env, conn, "comms_triage_put", thread_id=tid_of("T1"), lane="asks")
    assert conn.execute("SELECT conflicts_with FROM threads WHERE id = ?", (tid_of("T1"),)).fetchone()[0] is None


def test_dispatch_resolves_kb_root_internally(env, kb):
    out = dispatch(PROFILE, "comms_case_propose",
                   {"case_markdown": case_text("hotfix-review", title="Hotfix review"), "summary": "s", "evidence": [], "agent_would_confirm": True,
                    "confidence": "high"}, environ=env, kb_root=kb)
    assert out["case_id"] == "hotfix-review"
    with pytest.raises(CommsError) as exc:
        dispatch(PROFILE, "comms_case_propose", {"kb_root": "/tmp/x"}, environ=env, kb_root=kb)
    assert exc.value.key == "kb_root"


def test_mcp_dispatch_passes_the_server_kb_root(env, kb, monkeypatch):
    from eos_kb.mcp_tools import dispatch_tool

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    out = dispatch_tool(kb, PROFILE, "comms_case_propose",
                        {"case_markdown": case_text("hotfix-review", title="Hotfix review"), "summary": "s", "evidence": [], "agent_would_confirm": False,
                         "confidence": "low"})
    assert out["case_id"] == "hotfix-review" and json.dumps(out)


def test_new_kb_comms_verbs_work_through_the_cli(env, kb, monkeypatch, capsys):
    from eos_kb.cli import ExitCode, main

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("EOS_WORK_KNOWLEDGE_ROOT", str(kb))

    def run(verb, **args):
        code = main(["--json", "comms", verb, "--profile", PROFILE, "--args-json", json.dumps(args)])
        captured = capsys.readouterr()
        return code, json.loads(captured.out or captured.err)

    code, out = run("case-propose", case_markdown=case_text("hotfix-review", title="Hotfix review"), summary="s",
                    evidence=[], agent_would_confirm=True, confidence="high")
    assert code == ExitCode.SUCCESS and out["data"]["case_id"] == "hotfix-review"
    code, out = run("case-search", query="hotfix", confirmation="unconfirmed")
    assert code == ExitCode.SUCCESS and out["data"]["results"][0]["case_id"] == "hotfix-review"
    assert run("observation-put", text="Pairs backfills", category="process", case_ref="hotfix-review")[0] == 0
    conv = {"id": "C0TEST0001", "source": "chat", "name": "team-a", "kind": "channel"}
    thread = {"conversation_id": "C0TEST0001", "root_ts": "1", "permalink": "https://example.slack.com/a",
              "parts": [{"text": "Please review PR 42"}], "state": "open_ask"}
    assert run("conversation-upsert", **conv)[0] == 0 and run("thread-upsert", **thread)[0] == 0
    code, out = run("guess-put", thread_id="C0TEST0001:1", predicted_call="ship it", backing_cases=[], confidence=0.5)
    gid = out["data"]["guess_id"]
    code, out = run("guess-score", guess_id=gid, real_call="ship it", verdict="match")
    assert code == ExitCode.SUCCESS and out["data"]["score"] == "match"
    assert "consistency" in run("guess-report")[1]["data"]["text"]
    assert run("shadow-report")[0] == 0
    assert run("sitting-answer", item_id=99, value="match")[0] == ExitCode.VALIDATION
    assert run("sitting")[0] == 0


def test_stored_guess_is_shown_with_its_id_and_auto_scored(env, conn, kb):
    indexed(conn, kb)
    gid = _guess(env, conn, ["migration-ordering"])
    call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid_of("T1"), run_id=1, body_md="[decisions] T1")
    card_id = conn.execute("SELECT id FROM cards").fetchone()[0]
    threads = call(env, conn, "comms_threads")
    guess = threads["threads"][0]["guesses"][0]
    assert guess["id"] == gid and guess["unscored"] is True and guess["score"] is None
    assert guess["backing_cases"] == ["migration-ordering"] and guess["confidence"] == 0.7
    assert f"guess #{gid} (guess, not a decision)" in threads["text"]
    shown = call(env, conn, "comms_card", id=card_id)
    assert shown["guesses"][0]["id"] == gid and "guess, not a decision" in shown["text"]
    call(env, conn, "comms_guess_score", guess_id=gid, real_call="paired", verdict="match")
    label = conn.execute("SELECT * FROM labels WHERE subject_kind = 'guess'").fetchone()
    assert (label["subject_id"], label["kind"], label["source"]) == (str(gid), "score", "auto_score")
    after = call(env, conn, "comms_threads")["threads"][0]["guesses"][0]
    assert after["score"] == "match" and after["scored_by"] == "auto" and after["unscored"] is False
