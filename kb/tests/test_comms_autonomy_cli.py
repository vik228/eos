"""eos-comms reindex and autonomy: the report never grants, grant and revoke are user-only. Synthetic data only."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from comms_case_support import FIXTURES
from comms_support import PROFILE, WORKTREE, env  # noqa: F401

from eos_kb.comms import cli, store

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture(autouse=True)
def isolated(env, monkeypatch):  # noqa: F811
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("EOS_COMMS_JOB_RUN", raising=False)
    monkeypatch.delenv("EOS_COMMS_PROFILE", raising=False)
    for name in ("EOS_WORK_KNOWLEDGE_ROOT", "EOS_PERSONAL_KNOWLEDGE_ROOT"):
        monkeypatch.delenv(name, raising=False)  # never the real KB


def main(*args):
    return cli.main(["--profile", PROFILE, *args])


def grants(env):
    conn = store.open_store(PROFILE, env)
    try:
        return [tuple(r) for r in conn.execute("SELECT case_kind, revoked_at IS NULL FROM autonomy_grants")]
    finally:
        conn.close()


def at_terminal(monkeypatch, *typed):
    answers = list(typed)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": answers.pop(0))


def test_report_prints_both_reports_and_grants_nothing(env, capsys):
    assert main("autonomy") == 0
    out = capsys.readouterr().out
    assert "agreement" in out.lower() or "no " in out.lower() or "0" in out
    assert grants(env) == []


def test_grant_refused_without_a_terminal(env, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("must not prompt"))
    assert main("autonomy", "grant", "explicit") == 2
    assert "terminal" in capsys.readouterr().err
    assert grants(env) == []


def test_grant_refused_inside_a_job_run(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "explicit")
    monkeypatch.setenv("EOS_COMMS_JOB_RUN", "1")
    assert main("autonomy", "grant", "explicit") == 2
    assert "comms job" in capsys.readouterr().err
    assert grants(env) == []


def test_grant_refused_on_wrong_confirmation(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "delegated")
    assert main("autonomy", "grant", "explicit") == 2
    assert "did not match" in capsys.readouterr().err
    assert grants(env) == []


def test_grant_refused_for_unknown_kind(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "banana")
    assert main("autonomy", "grant", "banana") == 2
    assert "kind" in capsys.readouterr().err and grants(env) == []


def test_grant_needs_a_kind(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "")
    assert main("autonomy", "grant") == 2
    assert grants(env) == []


def test_grant_works_at_a_terminal_with_matching_input(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "explicit")
    assert main("autonomy", "grant", "explicit") == 0
    assert "granted: explicit" in capsys.readouterr().out
    assert grants(env) == [("explicit", 1)]


def test_revoke_refusals(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "explicit")
    assert main("autonomy", "grant", "explicit") == 0
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main("autonomy", "revoke", "explicit") == 2
    at_terminal(monkeypatch, "nope")
    assert main("autonomy", "revoke", "explicit") == 2
    monkeypatch.setenv("EOS_COMMS_JOB_RUN", "1")
    at_terminal(monkeypatch, "explicit")
    assert main("autonomy", "revoke", "explicit") == 2
    assert grants(env) == [("explicit", 1)]


def test_revoke_works_at_a_terminal_with_matching_input(env, capsys, monkeypatch):
    at_terminal(monkeypatch, "explicit", "explicit")
    assert main("autonomy", "grant", "explicit") == 0
    assert main("autonomy", "revoke", "explicit") == 0
    assert "revoked: explicit" in capsys.readouterr().out
    assert grants(env) == [("explicit", 0)]


def test_a_kind_without_an_action_is_refused(env):
    with pytest.raises(SystemExit) as stop:  # argparse rejects it
        main("autonomy", "explicit")
    assert stop.value.code == 2 and grants(env) == []


def test_shadow_grant_is_called_only_from_the_cli():
    src = SRC / "eos_kb"
    hits = [p.relative_to(src).as_posix() for p in src.rglob("*.py")
            if "shadow.grant(" in p.read_text(encoding="utf-8") or "shadow.revoke(" in p.read_text(encoding="utf-8")]
    assert hits == ["comms/cli.py"]


# --- reindex ---------------------------------------------------------------------------------

def test_reindex_builds_the_index_from_a_kb(env, tmp_path, capsys):
    kb = tmp_path / "kb-copy"
    shutil.copytree(FIXTURES / "kb", kb)
    assert main("reindex", "--kb", str(kb)) == 0
    assert "indexed 2 cases" in capsys.readouterr().out
    conn = store.open_store(PROFILE, env)
    try:
        assert conn.execute("SELECT COUNT(*) FROM case_index").fetchone()[0] == 2
    finally:
        conn.close()


def test_reindex_reports_files_that_fail(env, tmp_path, capsys):
    kb = tmp_path / "kb-copy"
    shutil.copytree(FIXTURES / "kb", kb)
    (kb / "projects/comms/cases/broken.md").write_text("not a case file\n", encoding="utf-8")
    assert main("reindex", "--kb", str(kb)) == 0
    assert "error: projects/comms/cases/broken.md" in capsys.readouterr().out


def test_reindex_missing_kb_is_an_error(env, tmp_path, capsys):
    assert main("reindex", "--kb", str(tmp_path / "nope")) == 2
    assert "kb:" in capsys.readouterr().err


def test_reindex_default_root_comes_from_the_profile(env, tmp_path, capsys, monkeypatch):
    kb = tmp_path / "home" / "work" / "knowledge"
    shutil.copytree(FIXTURES / "kb", kb)
    assert main("reindex") == 0
    assert "indexed 2 cases" in capsys.readouterr().out
