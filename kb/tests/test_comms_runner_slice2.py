"""Slice 2 runner: case_extract, sitting_prep, reindex before agent jobs, governance checks. Synthetic data only."""

from __future__ import annotations

import json
import shutil
from datetime import timedelta

import pytest
from comms_case_support import FIXTURES
from test_comms_runner import (NOW, Clock, FakeLauncher, assume_online, conn, db, env, fake_notify, make_cfg,  # noqa: F401
                               rows)
from test_comms_runner_followups import tool_log

from eos_kb.comms import reindex, runner, sitting
from eos_kb.comms.agent_log import ToolCall
from eos_kb.comms.run_checks import find_governance_violations


def run(conn, env, tmp_path, job, *steps, **kwargs):
    fake = FakeLauncher(tmp_path, *steps)
    result = runner.run_job("work", job, cfg=make_cfg(), conn=conn, now=NOW, launcher=fake, clock=Clock(),
                            environ=env, **kwargs)
    return result, fake


@pytest.fixture()
def kb(env, tmp_path):
    root = tmp_path / "home" / "work" / "knowledge"
    shutil.copytree(FIXTURES / "kb", root)
    return root


def context(request):
    return json.loads(request.prompt.split("```json\n")[1].split("\n```")[0])


def shell(command):
    return ToolCall("Bash", {"command": command})


# --- built jobs and environment -------------------------------------------------------------

def test_agent_jobs_get_the_job_run_marker(conn, env, tmp_path):
    _, fake = run(conn, env, tmp_path, "sync")
    assert fake.requests[0].extra_env["EOS_COMMS_JOB_RUN"] == "1"


def test_dry_plan_shows_the_marker(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "case_extract", dry=True)
    assert result.plan["env"]["EOS_COMMS_JOB_RUN"] == "1" and result.plan["status"] == "would_run"


def test_case_extract_is_a_built_agent_job(conn, env, tmp_path, kb):
    result, fake = run(conn, env, tmp_path, "case_extract")
    assert result.status == "ok" and len(fake.requests) == 1
    ctx = context(fake.requests[0])
    assert ctx["job"] == "case_extract" and ctx["kb_write"] == "propose" and ctx["post"] == "none"
    assert ctx["since"] is None and ctx["window_days"] == make_cfg().text_window_days
    assert "# comms-case-extract" in fake.requests[0].prompt


def test_case_extract_context_carries_last_good_run(conn, env, tmp_path, kb):
    run(conn, env, tmp_path, "case_extract")
    _, fake = run(conn, env, tmp_path, "case_extract")
    assert context(fake.requests[0])["since"] == "2026-12-10T12:00:00Z"


@pytest.mark.parametrize("job", ["watch_refresh", "store_check"])
def test_unbuilt_jobs_say_not_built_yet(conn, env, tmp_path, job):
    result, fake = run(conn, env, tmp_path, job)
    assert (result.status, result.note) == ("not_built", "not built yet") and not fake.requests


# --- reindex before agent jobs --------------------------------------------------------------

@pytest.mark.parametrize("job", ["triage", "card_research", "case_extract"])
def test_agent_jobs_reindex_before_launch(conn, env, tmp_path, kb, job):
    seen = {}

    def before(request):
        seen["cases"] = conn.execute("SELECT COUNT(*) FROM case_index").fetchone()[0]

    run(conn, env, tmp_path, job, {"before": before})
    assert seen["cases"] == 2


def test_sync_does_not_reindex(conn, env, tmp_path, kb):
    run(conn, env, tmp_path, "sync")
    assert conn.execute("SELECT COUNT(*) FROM case_index").fetchone()[0] == 0


def test_missing_kb_root_is_a_note_never_fatal(conn, env, tmp_path):
    result, fake = run(conn, env, tmp_path, "case_extract")
    assert result.status == "ok" and len(fake.requests) == 1
    assert "case index not refreshed" in rows(conn)[0]["note"]


def test_reindex_error_is_a_note_never_fatal(conn, env, tmp_path, kb, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("disk is unhappy")

    monkeypatch.setattr(reindex, "reindex", boom)
    result, fake = run(conn, env, tmp_path, "triage")
    assert result.status == "ok" and fake.requests
    assert "disk is unhappy" in rows(conn)[0]["note"]


def test_missing_kb_root_keeps_the_existing_index(conn, env, tmp_path):
    with conn:
        conn.execute("INSERT INTO case_index(case_id, confirmation) VALUES ('keep-me', 'confirmed')")
    run(conn, env, tmp_path, "triage")
    assert conn.execute("SELECT COUNT(*) FROM case_index").fetchone()[0] == 1


# --- sitting_prep ---------------------------------------------------------------------------

def test_sitting_prep_reindexes_then_prepares(conn, env, tmp_path, kb):
    sitting.enqueue(conn, "low_rank_sample", "T1", 2, NOW - timedelta(days=30))
    result, fake = run(conn, env, tmp_path, "sitting_prep")
    assert result.status == "ok" and not fake.requests
    (row,) = rows(conn)
    assert (row["job"], row["harness"], row["status"], row["items_touched"]) == ("sitting_prep", None, "ok", 1)
    assert "indexed 2 cases" in row["note"] and "expired 1" in row["note"]
    assert conn.execute("SELECT COUNT(*) FROM case_index").fetchone()[0] == 2
    assert conn.execute("SELECT outcome FROM sitting_queue").fetchone()[0] == "unlabelled"


def test_sitting_prep_without_kb_still_prepares(conn, env, tmp_path):
    sitting.enqueue(conn, "low_rank_sample", "T1", 2, NOW - timedelta(days=30))
    result, _ = run(conn, env, tmp_path, "sitting_prep")
    assert result.status == "ok"
    (row,) = rows(conn)
    assert row["items_touched"] == 1 and "case index not refreshed" in row["note"]


def test_sitting_prep_failure_is_a_failed_run(conn, env, tmp_path, kb, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("queue broke")

    monkeypatch.setattr(sitting, "prepare", boom)
    result, _ = run(conn, env, tmp_path, "sitting_prep")
    assert result.status == "failed" and "queue broke" in result.note
    assert rows(conn)[0]["status"] == "failed"


def test_sitting_prep_dry_run_writes_nothing(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "sitting_prep", dry=True)
    assert result.status == "dry" and not rows(conn)


# --- governance checks on the tool log ------------------------------------------------------

@pytest.mark.parametrize("command", [
    "eos-comms --profile work autonomy grant explicit",
    "eos-comms autonomy revoke delegated",
    "scripts/eos-comms --profile work autonomy grant reversed",
    "bash -c 'eos-comms autonomy grant explicit'",
    "kb review prop-1 --decision accepted",
    "kb --profile work promote prop-1",
    "/usr/local/bin/kb promote prop-1",
    "echo hi && kb promote prop-1",
    "cd /tmp; kb review prop-1",
    "FOO=1 kb review prop-1",
    "echo $(kb review prop-1)",
])
def test_user_steps_are_violations_for_any_job(command):
    assert find_governance_violations([shell(command)], "propose")
    assert find_governance_violations([shell(command)], "none")


@pytest.mark.parametrize("command", [
    "eos-comms --profile work autonomy",
    "eos-comms reindex",
    'kb comms case-search --args-json \'{"query": "kb review and kb promote"}\'',
    'echo "eos-comms autonomy grant explicit"',
    "kb comms status",
    "git log",
])
def test_harmless_commands_are_not_violations(command):
    assert find_governance_violations([shell(command)], "none") == []


@pytest.mark.parametrize("name", ["comms_case_propose", "mcp__claude_ai_comms__comms_case_propose",
                                  "kb_propose", "mcp__claude_ai_work-Kb-access__kb_propose"])
def test_proposing_in_a_kb_write_none_job_is_a_violation(name):
    assert find_governance_violations([ToolCall(name, {})], "none")
    assert find_governance_violations([ToolCall(name, {})], "propose") == []


def test_shell_case_propose_in_a_kb_write_none_job():
    call = shell("kb comms case-propose --args-json '{\"case_markdown\": \"x\"}'")
    assert find_governance_violations([call], "none")
    assert find_governance_violations([call], "propose") == []


def test_failed_attempts_still_count():
    call = ToolCall("comms_case_propose", {}, "id1", failed=True)
    assert find_governance_violations([call], "none")


@pytest.mark.parametrize("job, calls, violated", [
    ("triage", [("mcp__claude_ai_comms__comms_case_propose", {}, False)], True),
    ("card_research", [("Bash", {"command": "kb promote prop-1"}, False)], True),
    ("case_extract", [("Bash", {"command": "kb review prop-1 --decision accepted"}, False)], True),
    ("case_extract", [("Bash", {"command": "eos-comms autonomy grant explicit"}, False)], True),
    ("case_extract", [("mcp__claude_ai_comms__comms_case_propose", {}, False)], False),
    ("triage", [("mcp__claude_ai_comms__comms_triage_put", {"thread_id": "T1"}, False)], False),
])
def test_runner_marks_governance_violations(conn, env, tmp_path, job, calls, violated):
    result, _ = run(conn, env, tmp_path, job, {"log": tool_log(*calls)})
    assert (result.status == "violated") is violated
    if violated:
        assert "only the user may do" in rows(conn)[0]["note"] or "kb_write none" in rows(conn)[0]["note"]


# --- wrapped commands, user-signal labels, guesses in posts -----------------------------------

WRAPPED_USER_STEPS = [
    "env -u EOS_COMMS_JOB_RUN eos-comms autonomy grant explicit",
    "script -q /dev/null eos-comms autonomy grant explicit",
    "bash scripts/eos-comms autonomy grant explicit",
    "timeout 5 eos-comms autonomy revoke explicit",
    "nice eos-comms autonomy grant explicit",
    "python3 -m eos_kb.comms.cli autonomy grant explicit",
    "uv run kb review abc --decision accepted",
    "python -m eos_kb.cli review abc",
    "xargs kb promote",
    "/x/bin/kb promote id",
    "sudo -u x env A=1 kb promote id",
    "sh -c 'timeout 5 kb promote id'",
]


@pytest.mark.parametrize("command", WRAPPED_USER_STEPS)
def test_wrapped_user_steps_are_violations(command):
    assert find_governance_violations([shell(command)], "propose")


@pytest.mark.parametrize("command", [
    "timeout 5 kb propose --title x",
    "kb comms case-propose --args-json '{}'",
    "timeout 5 kb comms case-propose --args-json '{}'",
    "env -u X kb comms --profile work case-propose",
    "python -m eos_kb.cli propose x",
    "uv run kb propose x",
    "xargs kb propose",
])
def test_wrapped_proposals_in_kb_write_none_jobs(command):
    assert find_governance_violations([shell(command)], "none")
    assert find_governance_violations([shell(command)], "propose") == []


@pytest.mark.parametrize("command", [
    "timeout 5 kb comms case-search --args-json '{\"query\": \"kb review x\"}'",
    "timeout 5 kb comms status",
    "uv run kb comms case-search --args-json '{\"query\": \"autonomy grant\"}'",
    "echo review and promote",
    "git log --grep='kb review'",
])
def test_wrapped_harmless_commands_stay_clean(command):
    assert find_governance_violations([shell(command)], "none") == []


@pytest.mark.parametrize("name", ["comms_label", "mcp__claude_ai_comms__comms_label",
                                  "comms_sitting_answer", "mcp__x__comms_sitting_answer"])
def test_user_signal_tools_are_violations_for_any_job(name):
    assert find_governance_violations([ToolCall(name, {})], "propose")
    assert find_governance_violations([ToolCall(name, {})], "none")


@pytest.mark.parametrize("command", [
    "kb comms label --args-json '{\"x\": 1}'",
    "kb comms sitting-answer --args-json '{}'",
    "timeout 5 kb comms --profile work label --args-json '{}'",
    "env A=1 kb comms sitting-answer",
    "bash -c 'kb comms label'",
    "echo $(kb comms label)",
])
def test_user_signal_shell_is_a_violation(command):
    assert find_governance_violations([shell(command)], "propose")


def test_reading_labels_is_fine():
    assert find_governance_violations([ToolCall("comms_labels", {})], "none") == []
    assert find_governance_violations([shell("kb comms labels --args-json '{}'")], "none") == []


def test_runner_marks_label_writes_violated(conn, env, tmp_path):
    result, _ = run(conn, env, tmp_path, "triage",
                    {"log": tool_log(("mcp__claude_ai_comms__comms_label", {"thread_id": "T1"}, False))})
    assert result.status == "violated"
    assert "user-signal label" in rows(conn)[0]["note"]


def add_guess(conn, text):
    conn.execute("INSERT INTO guesses(thread_id, predicted_call) VALUES ('T1', ?)", (text,))
    conn.commit()


def test_guess_hit_is_whole_word_and_ignores_case_and_spacing(conn):
    from eos_kb.comms.run_checks import guess_hit
    add_guess(conn, "No")
    add_guess(conn, "Ship it  now")
    assert guess_hit(conn, "unknown") is None and guess_hit(conn, "nothing") is None
    assert guess_hit(conn, "my answer: NO.") == "No"
    assert guess_hit(conn, "please ship\nit now") == "Ship it now"
    assert guess_hit(conn, "") is None


def test_guess_in_a_post_marks_the_run_violated(conn, env, tmp_path):
    add_guess(conn, "approve the refund")
    send = ("mcp__claude_ai_Slack__slack_send_message",
            {"channel_id": make_cfg().self_channel, "message": {"blocks": ["Please  APPROVE the refund today"]}}, False)
    result, _ = run(conn, env, tmp_path, "batch_notify", {"log": tool_log(send)})
    assert result.status == "violated"
    assert "stored guess" in rows(conn)[0]["note"]


def test_a_post_without_a_guess_stays_clean(conn, env, tmp_path):
    from eos_kb.comms.run_checks import find_guess_leaks
    add_guess(conn, "no")
    ok = ToolCall("mcp__claude_ai_Slack__slack_send_message", {"text": "unknown sender, 3 items"})
    read = ToolCall("mcp__claude_ai_Slack__slack_read_channel", {"text": "no"})
    assert find_guess_leaks(conn, [ok, read]) == []
    assert find_guess_leaks(conn, [ToolCall("slack_post_message", {"a": ["No"]})])
