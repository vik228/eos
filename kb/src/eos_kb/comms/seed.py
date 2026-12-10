"""Seed-interview claims and the evidence mining adds to them.

A claim is something the user stated about themselves in a seed interview, in their own words. It is
stored per profile, never mined. Mining may add evidence to a claim: `observed` (a confirmed case shows it
again) or `contradicts` (a confirmed case shows the opposite). A contradiction is queued for the user.

There is no tool or command that edits, deletes or resolves a claim or a piece of evidence. Only the user
decides what a contradiction means.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any, Mapping

from .argcheck import choice_arg, config, int_arg, moment, store, text_arg
from .errors import CommsError
from .filter import term_hit
from .observations import confirmed_case_ids
from .shared_entry import allow_list_for, require_allowed
from .store import iso

RELATIONS = ("observed", "contradicts")
CONTRADICTION_KIND = "claim_contradiction"
CONTRADICTION_CLASS = 4


def comms_seed_record(profile: str, *, environ: Mapping[str, str] | None = None,
                      conn: sqlite3.Connection | None = None, now: datetime | None = None,
                      category: str = "", question: str | None = None, statement: str = "",
                      scope: str | None = None) -> dict[str, Any]:
    category = text_arg(category, "category")
    statement = text_arg(statement, "statement")
    question = text_arg(question, "question", required=False)
    scope = text_arg(scope, "scope", required=False)
    require_allowed(category, allow_list_for(profile, environ))
    filters = config(profile, environ).filters
    for key, value in (("statement", statement), ("question", question), ("scope", scope)):
        if value is not None and term_hit(value, filters) is not None:
            raise CommsError(f"{key} touches a never_store category; ask the user to say it generically", key)
    with store(profile, environ, conn) as db, db:
        cur = db.execute(
            "INSERT INTO seed_claims(category, question, statement, scope, support, created_at) "
            "VALUES (?,?,?,?, 'stated', ?)", (category, question, statement, scope, iso(moment(now))))
    claim_id = int(cur.lastrowid)
    return {"text": f"Claim #{claim_id} stored for {category} (stated).", "claim_id": claim_id}


def comms_claim_evidence(profile: str, *, environ: Mapping[str, str] | None = None,
                         conn: sqlite3.Connection | None = None, now: datetime | None = None,
                         claim_id: int = 0, relation: str = "", case_ref: str = "",
                         note: str | None = None) -> dict[str, Any]:
    claim_id = int_arg(claim_id, "claim_id", minimum=1)
    relation = choice_arg(relation, "relation", RELATIONS)
    case_ref = text_arg(case_ref, "case_ref")
    note = text_arg(note, "note", required=False)
    if note is not None and term_hit(note, config(profile, environ).filters) is not None:
        raise CommsError("note touches a never_store category", "note")
    cfg, when = config(profile, environ), moment(now)
    at, expires = iso(when), iso(when + timedelta(days=cfg.sitting.expire_unlabelled_days))
    with store(profile, environ, conn) as db:
        if db.execute("SELECT 1 FROM seed_claims WHERE id = ?", (claim_id,)).fetchone() is None:
            raise CommsError(f"unknown claim: {claim_id}", "claim_id")
        if case_ref not in confirmed_case_ids(db, [case_ref]):
            raise CommsError(f"case_ref {case_ref} is not a confirmed case", "case_ref")
        with db:
            cur = db.execute(
                "INSERT INTO claim_evidence(claim_id, relation, case_ref, note, created_at) VALUES (?,?,?,?,?)",
                (claim_id, relation, case_ref, note, at))
            evidence_id = int(cur.lastrowid)
            if relation == "contradicts":
                # Same transaction as the evidence row. Class 4 is "the rest, oldest first" in the sitting order.
                db.execute(
                    "INSERT INTO sitting_queue(kind, subject_id, priority, klass, created_at, expires_at, note) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (CONTRADICTION_KIND, str(evidence_id), CONTRADICTION_CLASS, CONTRADICTION_CLASS, at, expires,
                     f"case {case_ref} contradicts claim #{claim_id}"))
    text = f"Evidence #{evidence_id} ({relation}) added to claim #{claim_id}."
    if relation == "contradicts":
        text += " Queued for the user. Do not resolve it."
    return {"text": text, "evidence_id": evidence_id, "claim_id": claim_id}


def comms_seed_claims(profile: str, *, environ: Mapping[str, str] | None = None,
                      conn: sqlite3.Connection | None = None, now: datetime | None = None,
                      category: str | None = None) -> dict[str, Any]:
    category = text_arg(category, "category", required=False)
    allow = allow_list_for(profile, environ)
    if category is not None:
        require_allowed(category, allow)
    where, params = ("WHERE category = ?", (category,)) if category else ("", ())
    with store(profile, environ, conn) as db:
        claims = [dict(r) for r in db.execute(
            f"SELECT * FROM seed_claims {where} ORDER BY category, id", params)]
        for claim in claims:
            rows = [dict(r) for r in db.execute(
                "SELECT id, relation, case_ref, note FROM claim_evidence WHERE claim_id = ? ORDER BY id",
                (claim["id"],))]
            claim["observed"] = sum(1 for r in rows if r["relation"] == "observed")
            claim["contradictions"] = [{"evidence_id": r["id"], "case_ref": r["case_ref"], "note": r["note"]}
                                       for r in rows if r["relation"] == "contradicts"]
    lines = [f"- #{c['id']} [{c['category']}] {c['statement']}"
             + (f" (when: {c['scope']})" if c["scope"] else "") + f" - observed {c['observed']}x"
             for c in claims]
    clashes = [(c, x) for c in claims for x in c["contradictions"]]
    out = [f"Shared categories on the allow list: {', '.join(allow) or 'none'}.", f"{len(claims)} claims.", *lines]
    if clashes:
        out += ["", "Contradictions - show these to the user as they are. Do not pick a side and do not resolve them:"]
        out += [f"- claim #{c['id']} vs case {x['case_ref']} (evidence #{x['evidence_id']})"
                + (f": {x['note']}" if x["note"] else "") for c, x in clashes]
    return {"text": "\n".join(out), "claims": claims, "allow_list": list(allow)}
