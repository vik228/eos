"""Shared setup for the shared-layer tests. Synthetic data only."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from eos_kb.comms.store import open_store
from eos_kb.indexer import index_bundle
from eos_kb.storage import state_directory

WORKTREE = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "comms" / "valid.yaml"
RESULT = ("---\ntype: Decision\ntitle: Service\nresource: kb:demo/service\nfreshness: historical\n---\n"
          "# Service\nCurrent behavior.\n")
TARGET = "projects/demo/service.md"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).isoformat()


def write_profile(tmp_path: Path, profile: str, allow: list[str]) -> None:
    data = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    data["profile"] = profile
    data["shared"]["allow_list"] = allow
    directory = tmp_path / "profiles" / profile
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "comms.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def set_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    values = {"HOME": str(tmp_path / "home"), "EOS_ROOT": str(WORKTREE), "EOS_PROFILE_ROOT": str(tmp_path / "profiles"),
              "EOS_COMMS_STATE_ROOT": str(tmp_path / "cstate"), "EOS_SHARED_KNOWLEDGE_ROOT": str(tmp_path / "shared"),
              "EOS_KB_STATE_ROOT": str(tmp_path / "state"),
              "EOS_WORK_KNOWLEDGE_ROOT": str(tmp_path / "knowledge"),
              "EOS_PERSONAL_KNOWLEDGE_ROOT": str(tmp_path / "personal-kb")}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


def make_session(root: Path, session_id: str, profile: str) -> None:
    path = state_directory(root) / "sessions" / f"{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, "session_id": session_id, "parent_session_id": None,
                                "state": "active", "profile": profile}), encoding="utf-8")


def make_root(tmp_path: Path, name: str = "knowledge") -> Path:
    root = tmp_path / name
    root.mkdir()
    index_bundle(root)
    return root


def seed_cases(env: dict[str, str], profile: str, confirmations: dict[str, str]) -> None:
    conn = open_store(profile, env)
    for case_id, state in confirmations.items():
        conn.execute("INSERT INTO case_index(case_id, confirmation) VALUES (?, ?)", (case_id, state))
    conn.commit()
    conn.close()


def seed_match(env: dict[str, str], profile: str, match_id: str, category: str = "reasoning_style",
               confirmed: bool = True) -> None:
    conn = open_store(profile, env)
    case_ref = f"MCASE-{match_id}"
    conn.execute("INSERT INTO case_index(case_id, confirmation) VALUES (?, ?)",
                 (case_ref, "confirmed" if confirmed else "unconfirmed"))
    cur = conn.execute("INSERT INTO observations(text, category, case_ref, count) VALUES ('synthetic', ?, ?, 1)",
                       (category, case_ref))
    conn.execute("INSERT INTO observation_cases(observation_id, case_id) VALUES (?, ?)", (cur.lastrowid, case_ref))
    conn.execute("INSERT INTO observation_matches(match_id, observation_id, other_profile, matched_at) VALUES (?, ?, 'other', ?)",
                 (match_id, cur.lastrowid, NOW))
    conn.commit()
    conn.close()


def seed_claim(env: dict[str, str], profile: str, category: str = "reasoning_style") -> int:
    conn = open_store(profile, env)
    cur = conn.execute("INSERT INTO seed_claims(category, statement, created_at) VALUES (?, 'synthetic claim', ?)",
                       (category, NOW))
    conn.commit()
    claim_id = int(cur.lastrowid)
    conn.close()
    return claim_id


def candidate(**over: object) -> dict[str, object]:
    block: dict[str, object] = {
        "category": "reasoning_style", "title": "Check the base rate first",
        "original": "At Acme Corp the Zephyr repo owner always asks for the base rate first.",
        "sanitised": {"pattern": "State the base rate before judging a single case.",
                      "applies_when": "A decision rests on one vivid example.",
                      "not_applies_when": "The base rate is unknown and cannot be found.",
                      "example": "Before blaming one release, count how often releases fail."},
        "removed": ["Acme Corp", "Zephyr"], "basis": "cases", "case_refs": ["CASE-1", "CASE-2"],
    }
    block.update(over)
    return block


def write_proposal(path: Path, block: object | None, result: str = RESULT) -> Path:
    data: dict[str, object] = {"schema_version": 1, "summary": "Record durable behavior", "evidence": ["t"],
                               "source_paths": ["s"], "confidence": "high", "known_gaps": [],
                               "suggested_freshness": {"stale_after": "2027-01-01T00:00:00Z"},
                               "conflicts": [], "result_content": result}
    if block is not None:
        data["shared_candidate"] = block
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def shared_files(tmp_path: Path) -> list[Path]:
    root = tmp_path / "shared"
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def be_human(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the user is at a terminal with no agent marker set."""
    from eos_kb.comms import human_gate
    monkeypatch.setattr(human_gate, "is_interactive", lambda: True)
    for name in human_gate.AGENT_MARKERS:
        monkeypatch.delenv(name, raising=False)
