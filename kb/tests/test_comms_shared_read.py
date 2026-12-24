"""The shared reader: allow list on read, malformed and symlinked entries, order, UTF-8."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from eos_kb.comms.shared_entry import SharedEntry, SharedError, entry_path, render_entry
from eos_kb.comms.shared_read import shared_profile

WORKTREE = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "comms" / "valid.yaml"


@pytest.fixture
def env(tmp_path):
    profile_dir = tmp_path / "profiles" / "work"
    profile_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, profile_dir / "comms.yaml")  # allow list: reasoning_style, communication_style
    return {"HOME": str(tmp_path / "home"), "EOS_ROOT": str(WORKTREE), "EOS_PROFILE_ROOT": str(tmp_path / "profiles")}


@pytest.fixture
def root(tmp_path) -> Path:
    path = tmp_path / "shared"
    path.mkdir()
    return path


def _entry(category: str, title: str, pattern: str = "Ask for the goal first.") -> SharedEntry:
    return SharedEntry(category=category, slug=title.lower().replace(" ", "-"), title=title, pattern=pattern,
                       applies_when="a request is vague", not_applies_when="the goal is stated",
                       example="Ask what outcome is needed.", basis="cases", support_count=2,
                       origin_profile="personal", proposal_id="p1", promoted_at="2026-12-10T00:00:00+00:00")


def _write(root: Path, entry: SharedEntry) -> Path:
    path = entry_path(root, entry.category, entry.slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_entry(entry), encoding="utf-8")
    return path


def test_reads_allowed_categories_only(env, root):
    _write(root, _entry("reasoning_style", "Goal first"))
    _write(root, _entry("planning_style", "UNLISTED-MARKER pattern"))
    out = shared_profile("work", shared_root=root, environ=env)
    assert [e["slug"] for e in out["entries"]] == ["goal-first"]
    assert "UNLISTED-MARKER" not in out["text"] and "planning_style" not in out["text"]
    assert out["warnings"] == []
    assert "Goal first" in out["text"] and "Applies when" in out["text"]


def test_unlisted_category_refused_even_when_present(env, root):
    _write(root, _entry("planning_style", "Hidden one"))
    with pytest.raises(SharedError) as info:
        shared_profile("work", shared_root=root, environ=env, category="planning_style")
    assert info.value.key == "category"
    ok = shared_profile("work", shared_root=root, environ=env, category="reasoning_style")
    assert ok["entries"] == []


def test_no_comms_config_closes_the_layer(env, root, tmp_path):
    _write(root, _entry("reasoning_style", "Goal first"))
    with pytest.raises(SharedError):
        shared_profile("other", shared_root=root, environ=env)


def test_missing_root_is_empty_not_error(env, tmp_path):
    out = shared_profile("work", shared_root=tmp_path / "nope", environ=env)
    assert out["entries"] == [] and out["warnings"] == []
    assert not (tmp_path / "nope").exists()


def test_malformed_entry_skipped_with_warning_without_content(env, root):
    _write(root, _entry("reasoning_style", "Good one"))
    bad = root / "reasoning_style" / "broken.md"
    bad.write_text("---\ntitle: x\n---\nSECRET-BODY-MARKER\n", encoding="utf-8")
    out = shared_profile("work", shared_root=root, environ=env)
    assert [e["slug"] for e in out["entries"]] == ["good-one"]
    assert out["warnings"] == ["reasoning_style/broken: skipped (malformed entry)"]
    assert "SECRET-BODY-MARKER" not in out["text"]


def test_symlinked_file_and_dir_escaping_root_skipped(env, root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = _entry("reasoning_style", "Outside one", pattern="OUTSIDE-MARKER")
    (outside / "outside-one.md").write_text(render_entry(secret), encoding="utf-8")
    cat = root / "reasoning_style"
    cat.mkdir()
    (cat / "linked.md").symlink_to(outside / "outside-one.md")
    (root / "communication_style").symlink_to(outside, target_is_directory=True)
    out = shared_profile("work", shared_root=root, environ=env)
    assert out["entries"] == []
    assert "OUTSIDE-MARKER" not in out["text"]
    assert sorted(out["warnings"]) == [
        "communication_style: skipped (not a plain directory inside the shared root)",
        "reasoning_style/linked: skipped (symlink or outside the shared root)",
    ]


def test_symlink_to_file_inside_root_is_still_skipped(env, root):
    path = _write(root, _entry("reasoning_style", "Real one"))
    (path.parent / "alias.md").symlink_to(path)
    out = shared_profile("work", shared_root=root, environ=env)
    assert [e["slug"] for e in out["entries"]] == ["real-one"]
    assert len(out["warnings"]) == 1


def test_deterministic_order(env, root):
    for category, title in (("reasoning_style", "Zeta"), ("communication_style", "Mid"),
                            ("reasoning_style", "Alpha")):
        _write(root, _entry(category, title))
    first = shared_profile("work", shared_root=root, environ=env)
    second = shared_profile("work", shared_root=root, environ=env)
    assert first == second
    assert [(e["category"], e["slug"]) for e in first["entries"]] == [
        ("communication_style", "mid"), ("reasoning_style", "alpha"), ("reasoning_style", "zeta")]


def test_utf8_content_round_trips(env, root):
    _write(root, _entry("reasoning_style", "Unicode", pattern="Prefer café notes and 日本語 examples."))
    out = shared_profile("work", shared_root=root, environ=env)
    assert out["entries"][0]["pattern"] == "Prefer café notes and 日本語 examples."
    assert "日本語" in out["text"]


def test_a_generated_router_in_a_category_is_skipped_without_a_warning(root, env):
    _write(root, _entry("reasoning_style", "Goal first"))
    (root / "reasoning_style" / "index.md").write_text(
        "---\ntitle: Router\ntype: Router\ngenerated: true\n---\n# Router\n", encoding="utf-8")
    result = shared_profile("work", shared_root=root, environ=env)
    assert result["warnings"] == [] and "Goal first" in str(result)
