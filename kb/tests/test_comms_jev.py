from __future__ import annotations

from types import SimpleNamespace

import pytest

from eos_kb import jev
from eos_kb.comms import jev_gate


def _cfg(mode: str = "allowed") -> SimpleNamespace:
    return SimpleNamespace(sources={"chat": SimpleNamespace(jev=mode)})


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("TYPESAFE_API_KEY", "TYPESAFE_API_KEY_WORK", "TYPESAFE_API_KEY_PERSONAL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []

    def fake_post(url, payload, api_key, timeout=10.0):
        calls.append({"payload": payload, "key": api_key})
        return {
            "model": "jev-test",
            "answers": {"lane": {"type": "choice", "choice": "asks"}},
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    monkeypatch.setattr(jev, "_post", fake_post)
    return calls


def test_profile_api_key_is_strict() -> None:
    env = {"TYPESAFE_API_KEY": "generic", "TYPESAFE_API_KEY_WORK": "w", "TYPESAFE_API_KEY_PERSONAL": "p"}
    assert jev.profile_api_key("work", env) == "w"
    assert jev.profile_api_key("personal", env) == "p"
    assert jev.profile_api_key("other", env) is None
    assert jev.profile_api_key("work", {"TYPESAFE_API_KEY": "generic"}) is None


def test_no_generic_fallback_for_comms(monkeypatch: pytest.MonkeyPatch, posts: list[dict]) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "generic")
    assert jev.profile_api_key("work") is None
    assert not jev_gate.jev_allowed(_cfg(), "work", "chat")
    assert not jev.is_available("work", strict_key=True)
    with pytest.raises(jev.JevError) as err:
        jev.evaluate("text", {}, profile="work", strict_key=True)
    assert err.value.code == "jev.no_api_key"
    assert posts == []
    assert jev_gate.triage_first_pass(_cfg(), "work", [{"id": "t1", "text": "hi"}]) == {}
    assert posts == []


def test_own_key_and_allowed_source() -> None:
    env = {"TYPESAFE_API_KEY_WORK": "w"}
    assert jev_gate.jev_allowed(_cfg("allowed"), "work", "chat", env)
    assert not jev_gate.jev_allowed(_cfg("allowed"), "personal", "chat", env)
    assert not jev_gate.jev_allowed(_cfg("allowed"), "work", "missing", env)


def test_source_never_is_not_allowed() -> None:
    assert not jev_gate.jev_allowed(_cfg("never"), "work", "chat", {"TYPESAFE_API_KEY_WORK": "w"})


def test_triage_first_pass_hints(monkeypatch: pytest.MonkeyPatch, posts: list[dict]) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY_WORK", "w")
    hints = jev_gate.triage_first_pass(
        _cfg(), "work", [{"id": "t1", "source": "chat", "text": "Please review PR 42"}, {"id": "t2", "source": "chat", "text": None},
               {"id": "t3", "text": "no source"}, {"id": "t4", "source": "email", "text": "other source"}]
    )
    assert hints == {"t1": "asks"}  # t3 has no source and t4 a source that is not allowed: skipped
    assert len(posts) == 1
    assert posts[0]["key"] == "w"
    assert posts[0]["payload"]["state"] == "Please review PR 42"
    assert set(posts[0]["payload"]["questions"]["lane"]["criteria"]) == {"asks", "waiting", "none"}


def test_triage_first_pass_never_source_makes_no_call(monkeypatch: pytest.MonkeyPatch, posts: list[dict]) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY_WORK", "w")
    assert jev_gate.triage_first_pass(_cfg("never"), "work", [{"id": "t1", "text": "x"}]) == {}
    assert posts == []


def test_triage_first_pass_jev_error_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY_WORK", "w")

    def boom(*args, **kwargs):
        raise jev.JevError("jev.unavailable", "down")

    monkeypatch.setattr(jev, "_post", boom)
    assert jev_gate.triage_first_pass(_cfg(), "work", [{"id": "t1", "text": "x"}]) == {}


def test_non_strict_behaviour_unchanged(monkeypatch: pytest.MonkeyPatch, posts: list[dict]) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "generic")
    assert jev.is_available("work")
    jev.evaluate("text", {}, profile="work")
    assert posts[0]["key"] == "generic"
