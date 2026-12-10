"""Search the case index: filter, BM25 rank, then Jev re-rank only with the profile's own key."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

from .jev_gate import jev_allowed

UNCONFIRMED_LABEL = "unconfirmed - context only, does not count"


def _members(raw: str | None) -> set[str]:
    return {v.casefold() for v in json.loads(raw or "[]")}


def _fts_match(query: str) -> str:
    tokens = dict.fromkeys(re.findall(r"\w+", query.casefold()))
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _filtered_cases(conn: sqlite3.Connection, people, keywords, confirmation) -> dict[str, sqlite3.Row]:
    want_people = {p.casefold() for p in people or ()}
    want_keywords = {k.casefold() for k in keywords or ()}
    out: dict[str, sqlite3.Row] = {}
    for row in conn.execute("SELECT * FROM case_index ORDER BY case_id"):
        if confirmation and row["confirmation"] != confirmation:
            continue
        if want_people - _members(row["people_json"]) or want_keywords - _members(row["keywords_json"]):
            continue
        out[row["case_id"]] = row
    return out


def _ranked(conn: sqlite3.Connection, query: str) -> list[tuple[str, str, float]] | None:
    match = _fts_match(query)
    if not match:
        return None
    rows = conn.execute("SELECT ref, ref_kind, bm25(case_fts) AS rank FROM case_fts WHERE case_fts MATCH ?"
                        " ORDER BY rank, ref", (match,)).fetchall()
    return [(r["ref"], r["ref_kind"], -float(r["rank"])) for r in rows]


def _latest(conn: sqlite3.Connection, case_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id, question, call, kind, confirmation FROM subdecision_index"
                        " WHERE case_id = ? AND superseded_by IS NULL ORDER BY case_seq", (case_id,))
    return [dict(r) for r in rows]


def _case_result(conn: sqlite3.Connection, row: sqlite3.Row, score: float) -> dict[str, Any]:
    result = {"case_id": row["case_id"], "path": row["path"], "topic": row["topic"], "kind": "case",
              "confirmation": row["confirmation"], "latest": _latest(conn, row["case_id"]), "score": score,
              "excerpt": row["scope"] or ""}
    if row["confirmation"] == "unconfirmed":
        result["label"] = UNCONFIRMED_LABEL
    return result


def _risk_result(conn: sqlite3.Connection, slug: str, score: float) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM risk_index WHERE id = ?", (slug,)).fetchone()
    if row is None:
        return None
    return {"case_id": slug, "path": f"projects/comms/risks.md#{slug}", "topic": row["title"], "kind": "risk",
            "confirmation": None, "latest": [], "score": score, "excerpt": row["body"] or "",
            "linked_cases": json.loads(row["linked_cases_json"] or "[]")}


def _jev_rerank(results: list[dict[str, Any]], query: str, profile: str) -> list[dict[str, Any]]:
    from eos_kb.jev_retrieval import rerank_results
    from eos_kb.retrieval import ResultCard

    cards = [ResultCard(relative_file=r["case_id"], resource=r["path"], title=r["topic"], type=r["kind"],
                        status="stable", trust="unverified", freshness="unknown", authority_label="",
                        score=r["score"], reasons=(), excerpt=r["excerpt"]) for r in results]
    ranked, _ = rerank_results(query, cards, profile=profile)
    order = {card.relative_file: n for n, card in enumerate(ranked)}
    return sorted(results, key=lambda r: order.get(r["case_id"], len(order)))


def case_search(conn: sqlite3.Connection, query: str, *, limit: int = 10, people: list[str] | None = None,
                keywords: list[str] | None = None, confirmation: str | None = None, cfg: Any = None,
                profile: str | None = None, environ: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    cases = _filtered_cases(conn, people, keywords, confirmation)
    ranked = _ranked(conn, query)
    unfiltered = not (people or keywords or confirmation)
    results: list[dict[str, Any]] = []
    if ranked is None:  # empty query: the filtered cases, no ranking
        results = [_case_result(conn, row, 0.0) for row in cases.values()]
    else:
        for ref, ref_kind, score in ranked:
            if ref_kind == "case" and ref in cases:
                results.append(_case_result(conn, cases[ref], score))
            elif ref_kind == "risk" and unfiltered:
                item = _risk_result(conn, ref, score)
                if item:
                    results.append(item)
    if ranked and len(results) > 1 and _may_use_jev(cfg, profile, environ):
        results = _jev_rerank(results, query, profile)
    return results[:max(0, limit)]


def _may_use_jev(cfg: Any, profile: str | None, environ: Mapping[str, str] | None) -> bool:
    """Own-key and every-source-allows gate. Never the generic key."""
    if cfg is None or not profile or not cfg.sources:
        return False
    return all(jev_allowed(cfg, profile, name, environ) for name in cfg.sources)
