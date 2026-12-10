"""Validate and normalise the `shared_candidate` block of a governance proposal.

The block says: promote this sanitised pattern to the shared layer when the proposal is promoted.
Every refusal names the exact key, for example `shared_candidate.sanitised.example`. The origin
profile is never read from the block; the caller passes the proposing session's profile.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

from .observations import confirmed_case_ids, pattern_cases
from .shared_entry import BASES, SharedError, allow_list_for, require_allowed
from .store import open_store

KEY = "shared_candidate"
SANITISED_FIELDS = ("pattern", "applies_when", "not_applies_when", "example")
_KNOWN = ("category", "title", "original", "sanitised", "removed", "basis", "case_refs", "cross_matches", "claim_ids")
MIN_CASE_SUPPORT = 2


def _fail(key: str, message: str) -> SharedError:
    return SharedError(f"{key}: {message}", key)


def _text(block: Mapping[str, Any], name: str, path: str) -> str:
    value = block.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _fail(path, "must be a non-empty string")
    return value.strip()


def _list(block: Mapping[str, Any], name: str, *, required: bool = False) -> list[Any]:
    path = f"{KEY}.{name}"
    value = block.get(name)
    if value is None:
        if required:
            raise _fail(path, "is required (use an empty list when nothing was removed)")
        return []
    if not isinstance(value, list):
        raise _fail(path, "must be a list")
    return value


def _strings(block: Mapping[str, Any], name: str, *, required: bool = False) -> list[str]:
    items = _list(block, name, required=required)
    if any(not isinstance(item, str) or not item.strip() for item in items):
        raise _fail(f"{KEY}.{name}", "must hold only non-empty strings")
    return sorted({item.strip() for item in items})


def _ints(block: Mapping[str, Any], name: str) -> list[int]:
    items = _list(block, name)
    if any(isinstance(item, bool) or not isinstance(item, int) for item in items):
        raise _fail(f"{KEY}.{name}", "must hold only integer ids")
    return sorted(set(items))


def _count_case_support(conn: sqlite3.Connection, refs: list[str], matches: list[str], category: str) -> int:
    confirmed = confirmed_case_ids(conn, refs)
    missing = [ref for ref in refs if ref not in confirmed]
    if missing:
        raise _fail(f"{KEY}.case_refs", f"not confirmed cases: {', '.join(missing)}")
    known: set[str] = set()
    if matches:
        marks = ",".join("?" for _ in matches)
        rows = conn.execute(
            "SELECT m.match_id, o.category, o.id FROM observation_matches m "
            f"JOIN observations o ON o.id = m.observation_id WHERE m.match_id IN ({marks})", matches).fetchall()
        # Backed through observation_cases, as for `kb shared match`; observations.case_ref is only the latest link.
        backed = {r[2] for r in rows if pattern_cases(conn, int(r[2]))}
        known = {str(r[0]) for r in rows}
        unknown = [match for match in matches if match not in known]
        if unknown:
            raise _fail(f"{KEY}.cross_matches", f"unknown match ids: {', '.join(unknown)}")
        bad = [str(r[0]) for r in rows if r[1] != category or r[2] not in backed]
        if bad:
            raise _fail(f"{KEY}.cross_matches",
                        f"matches whose observation is not in category '{category}' or not backed by a "
                        f"confirmed case: {', '.join(bad)}")
    return len(confirmed) + len(known)


def _check_claims(conn: sqlite3.Connection, ids: list[int], category: str) -> None:
    marks = ",".join("?" for _ in ids)
    found = {int(r[0]): r[1] for r in conn.execute(
        f"SELECT id, category FROM seed_claims WHERE id IN ({marks})", ids)}
    for claim_id in ids:
        if claim_id not in found:
            raise _fail(f"{KEY}.claim_ids", f"claim {claim_id} does not exist")
        if found[claim_id] != category:
            raise _fail(f"{KEY}.claim_ids", f"claim {claim_id} has a different category")


def validate_candidate(block: Any, *, origin_profile: str, environ: Mapping[str, str] | None = None,
                       conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    if not isinstance(block, Mapping):
        raise _fail(KEY, "must be a mapping")
    for name in block:
        if name not in _KNOWN:
            raise _fail(f"{KEY}.{name}", "is not a known key")
    category = require_allowed(_text(block, "category", f"{KEY}.category"),
                               allow_list_for(origin_profile, environ), key=f"{KEY}.category")
    title = _text(block, "title", f"{KEY}.title")
    original = _text(block, "original", f"{KEY}.original")
    raw = block.get("sanitised")
    if not isinstance(raw, Mapping):
        raise _fail(f"{KEY}.sanitised", "must be a mapping")
    for name in raw:
        if name not in SANITISED_FIELDS:
            raise _fail(f"{KEY}.sanitised.{name}", "is not a known key")
    sanitised = {name: _text(raw, name, f"{KEY}.sanitised.{name}") for name in SANITISED_FIELDS}
    for path, value in ((f"{KEY}.title", title), (f"{KEY}.sanitised.applies_when", sanitised["applies_when"]),
                        (f"{KEY}.sanitised.not_applies_when", sanitised["not_applies_when"])):
        if "\n" in value or "\r" in value:
            raise _fail(path, "must be a single line")
    removed = _strings(block, "removed", required=True)
    fields = {"title": title, **{f"sanitised.{n}": v for n, v in sanitised.items()}}
    for term in removed:
        for name, value in fields.items():
            if term.lower() in value.lower():
                raise _fail(f"{KEY}.{name}", f"still contains the removed term '{term}'")
    basis = block.get("basis")
    if basis not in BASES:
        raise _fail(f"{KEY}.basis", f"must be one of: {', '.join(BASES)}")
    refs, matches, claims = _strings(block, "case_refs"), _strings(block, "cross_matches"), _ints(block, "claim_ids")
    if basis == "cases" and claims:
        raise _fail(f"{KEY}.claim_ids", "belongs to basis 'stated'")
    if basis == "stated" and (refs or matches):
        raise _fail(f"{KEY}.case_refs" if refs else f"{KEY}.cross_matches", "belongs to basis 'cases'")
    if basis == "stated" and not claims:
        raise _fail(f"{KEY}.claim_ids", "needs at least one seed claim")
    own = conn is None
    db = open_store(origin_profile, environ) if own else conn
    try:
        if basis == "cases":
            support = _count_case_support(db, refs, matches, category)
            if support < MIN_CASE_SUPPORT:
                raise _fail(f"{KEY}.case_refs",
                            f"needs at least {MIN_CASE_SUPPORT} confirmed cases or cross matches, found {support}")
        else:
            _check_claims(db, claims, category)
            support = len(claims)
    finally:
        if own:
            db.close()
    return {"category": category, "title": title, "original": original, "sanitised": sanitised,
            "removed": removed, "basis": basis, "case_refs": refs, "cross_matches": matches,
            "claim_ids": claims, "origin_profile": origin_profile, "support_count": support}
