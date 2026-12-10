from __future__ import annotations

import pytest
from comms_case_support import FIXTURES, NOW, case_text, cfg, conn, kb  # noqa: F401
from test_comms_reindex import propose, with_row4

import eos_kb.jev_retrieval as jev_retrieval
from eos_kb.comms.case_search import UNCONFIRMED_LABEL, case_search
from eos_kb.comms.reindex import reindex


@pytest.fixture
def indexed(kb, conn):
    reindex(conn, kb, now=NOW)
    return conn


def test_filters_by_people_keywords_and_confirmation(indexed):
    assert {r["case_id"] for r in case_search(indexed, "release migration", people=["ravi"])} == {
        "migration-ordering", "release-freeze"}
    assert [r["case_id"] for r in case_search(indexed, "release migration", people=["Asha"])] == ["migration-ordering"]
    assert [r["case_id"] for r in case_search(indexed, "release migration", keywords=["freeze"])] == ["release-freeze"]
    assert case_search(indexed, "release migration", confirmation="unconfirmed") == []
    assert [r["case_id"] for r in case_search(indexed, "", people=["Ravi"], limit=1)] == ["migration-ordering"]


def test_bm25_orders_by_relevance_and_includes_risks(indexed):
    results = case_search(indexed, "hotfix freeze")
    assert results[0]["case_id"] == "release-freeze" and results[0]["score"] > 0
    assert [r["score"] for r in results] == sorted((r["score"] for r in results), reverse=True)
    both = case_search(indexed, "cache migration")
    risk = next(r for r in both if r["kind"] == "risk")
    assert risk["case_id"] == "cache-layer-drift" and risk["linked_cases"] == ["migration-ordering"]
    assert all(r["kind"] == "case" for r in case_search(indexed, "cache migration", people=["Asha"]))
    assert len(case_search(indexed, "migration cache release", limit=1)) == 1


def test_never_returns_a_superseded_row_as_latest(indexed):
    top = case_search(indexed, "migration")[0]
    assert top["case_id"] == "migration-ordering"
    assert [r["id"] for r in top["latest"]] == ["migration-ordering#2", "migration-ordering#3"]
    assert "migration-ordering#1" not in str(top["latest"])
    assert {"id", "question", "call", "kind", "confirmation"} == set(top["latest"][0])


def test_unconfirmed_is_labelled(kb, conn, tmp_path):
    propose(kb, case_text("hotfix-review", title="Hotfix review"), tmp_path)
    propose(kb, with_row4(kb), tmp_path, "b")
    reindex(conn, kb, now=NOW)
    new = next(r for r in case_search(conn, "hotfix") if r["case_id"] == "hotfix-review")
    assert new["confirmation"] == "unconfirmed" and new["label"] == UNCONFIRMED_LABEL
    assert "does not count" in new["label"]
    old = next(r for r in case_search(conn, "paired migrations") if r["case_id"] == "migration-ordering")
    assert "label" not in old  # the case is confirmed
    assert {r["confirmation"] for r in old["latest"]} == {"confirmed", "unconfirmed"}


def test_jev_is_never_called_without_the_profiles_own_key(indexed, cfg, monkeypatch):
    def fail(*a, **k):
        raise AssertionError("Jev must not be called")

    monkeypatch.setattr(jev_retrieval, "rerank_results", fail)
    env = {"TYPESAFE_API_KEY": "generic-key"}  # the generic fallback key must not count
    sources = {name: type(src)(**{**src.__dict__, "jev": "allowed"}) for name, src in cfg.sources.items()}
    allowed = type(cfg)(**{**cfg.__dict__, "sources": sources})
    assert case_search(indexed, "release migration", cfg=allowed, profile="work", environ=env)
    assert case_search(indexed, "release migration", cfg=cfg, profile="work",
                       environ={"TYPESAFE_API_KEY_WORK": "own"})  # own key, but the source does not allow Jev


def test_jev_reranks_when_key_and_every_source_allow_it(indexed, cfg, monkeypatch):
    seen = {}

    def reverse(query, cards, *, profile, top_k=20):
        seen["profile"] = profile
        return list(reversed(cards)), 5

    monkeypatch.setattr(jev_retrieval, "rerank_results", reverse)
    sources = {name: type(src)(**{**src.__dict__, "jev": "allowed"}) for name, src in cfg.sources.items()}
    allowed = type(cfg)(**{**cfg.__dict__, "sources": sources})
    plain = [r["case_id"] for r in case_search(indexed, "migration cache release")]
    ranked = [r["case_id"] for r in case_search(indexed, "migration cache release", cfg=allowed, profile="work",
                                                environ={"TYPESAFE_API_KEY_WORK": "own"})]
    assert ranked == list(reversed(plain)) and seen["profile"] == "work"
