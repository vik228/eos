"""Helpers for the case-library tests: a synthetic KB copy, a config, and the user's review path."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from eos_kb.comms.config import parse_config
from eos_kb.comms.store import connect
from eos_kb.governance import promote_proposal, review_proposal
from eos_kb.indexer import index_bundle
from eos_kb.sessions import start_session

FIXTURES = Path(__file__).parent / "fixtures" / "comms"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def kb(tmp_path, monkeypatch):
    monkeypatch.setenv("EOS_KB_STATE_ROOT", str(tmp_path / "kbstate"))
    root = tmp_path / "knowledge"
    shutil.copytree(FIXTURES / "kb", root)
    return root


@pytest.fixture
def conn(tmp_path):
    db = connect(tmp_path / "state" / "comms.sqlite3")
    yield db
    db.close()


@pytest.fixture
def cfg():
    data = yaml.safe_load((FIXTURES / "valid.yaml").read_text(encoding="utf-8"))
    data["filters"]["never_store"] = ["compensation", {"leave": ["sabbatical"]}]
    return parse_config(data, profile="work")


def user_confirms(kb_root: Path, proposal_id: str, decision: str = "accepted", promote: bool = True) -> None:
    """What the user does at a terminal with kb review and kb promote."""
    session = start_session(kb_root, cwd=kb_root, agent="user-terminal", profile="work")["session_id"]
    index_bundle(kb_root).connection.close()
    review_proposal(kb_root, proposal_id, actor="Vikas", session_id=session, decision=decision)
    if promote and decision == "accepted":
        promote_proposal(kb_root, proposal_id, session_id=session)


def case_text(case_id: str = "release-freeze", rows: list[str] | None = None, title: str = "Release freeze windows") -> str:
    rows = rows if rows is not None else [
        "| 1 | 2026-06-01 | May a hotfix ship during a freeze? | yes / no | yes, with a second reviewer"
        " | accepted_other_view | 2026-06-01 | |"]
    header = ("| id | date | question | options | call | kind | valid_from | superseded_by |\n"
              "|----|------|----------|---------|------|------|------------|---------------|\n")
    return (f"---\ntitle: {title}\ntype: Note\ncase_id: {case_id}\npeople: [\"Ravi\"]\nkeywords: [\"release\"]\n"
            f"allow_list_category: null\nfreshness: historical\n---\n# {title}\n\n## Sub-decisions\n{header}" + "\n".join(rows) +
            "\n\n## Quotes\n\n## Scope\nApplies to hotfixes.\n\n## Linked risk items\n")
