"""The rendered chat targets and the MCP chat-rule tools agree on every sha."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from eos_kb.chat_rules import ChatRulesError, eos_rules, eos_skill
from eos_kb.paths import eos_root

GENERATED = eos_root() / "configs" / "agents" / "chat" / "generated"


def _sha_without_line(text: str, label: str) -> tuple[str, str]:
    lines = text.split("\n")
    hits = [i for i, line in enumerate(lines) if line.startswith(f"{label}: ")]
    assert len(hits) == 1, f"{label} must appear exactly once"
    recorded = lines.pop(hits[0]).split(": ", 1)[1]
    return recorded, hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12]


def test_recorded_shas_match_content_and_manifest() -> None:
    manifest = json.loads((GENERATED / "manifest.json").read_text(encoding="utf-8"))
    recorded, actual = _sha_without_line((GENERATED / "CORE.md").read_text(encoding="utf-8"), "eos-core-sha")
    assert recorded == actual == manifest["core_sha"]
    recorded, actual = _sha_without_line((GENERATED / "RULES.md").read_text(encoding="utf-8"), "eos-rules-sha")
    assert recorded == actual == manifest["rules_sha"]
    for name, meta in manifest["skills"].items():
        text = (GENERATED / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        recorded, actual = _sha_without_line(text, "eos-sha")
        assert recorded == actual == meta["sha"]


def test_core_fits_the_smallest_surface_budget() -> None:
    assert len((GENERATED / "CORE.md").read_text(encoding="utf-8")) <= 4500


def test_chat_branching_skill_leaves_kb_saves_to_the_user() -> None:
    text = eos_skill("branching-discussion")["text"]
    assert "whether and where it is saved is the user's decision" in text
    assert "Only on a yes" in text
    assert "Version check (step 0" in text
    assert "hand the doc to `knowledge-management`" not in text


@pytest.mark.parametrize("profile", ["work", "personal"])
def test_eos_rules_names_the_profile_and_lists_skill_shas(profile: str) -> None:
    result = eos_rules(profile)
    manifest = result["manifest"]
    assert result["text"].startswith(f"Active profile: {profile}.")
    for name, meta in manifest["skills"].items():
        assert f"- {name}: {meta['sha']}" in result["text"]
    assert f"core {manifest['core_sha']}" in result["text"]


def test_missing_render_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ChatRulesError, match="not rendered"):
        eos_rules("work", generated=tmp_path)
