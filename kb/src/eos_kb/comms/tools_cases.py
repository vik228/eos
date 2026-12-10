"""Case library, observation, guess scoring and sitting tools. None of them sends a message.

Nothing here grants autonomy, reviews or promotes a proposal. The user does that at a terminal.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from . import guesses, observations, shadow, sitting
from .argcheck import choice_arg, config, int_arg, list_arg, moment, store, text_arg
from .case_propose import propose_case
from .case_search import case_search
from .errors import CommsError
from .kb_root import knowledge_root

CONFIRMATIONS = ("unconfirmed", "confirmed", "self_confirmed")


def comms_case_search(profile: str, *, environ: Mapping[str, str] | None = None,
                      conn: sqlite3.Connection | None = None, now: datetime | None = None,
                      query: str = "", limit: int = 10, people: Any = None, keywords: Any = None,
                      confirmation: str | None = None) -> dict[str, Any]:
    query = text_arg(query, "query")
    limit = int_arg(limit, "limit", minimum=1, maximum=50)
    people = list_arg(people, "people") if people is not None else None
    keywords = list_arg(keywords, "keywords") if keywords is not None else None
    confirmation = choice_arg(confirmation, "confirmation", CONFIRMATIONS, optional=True)
    cfg = config(profile, environ)
    with store(profile, environ, conn) as db:
        results = case_search(db, query, limit=limit, people=people, keywords=keywords,
                              confirmation=confirmation, cfg=cfg, profile=profile, environ=environ)
    lines = []
    for r in results:
        head = f"- {r['case_id']} ({r['kind']}, {r['confirmation']}): {r.get('topic') or ''}"
        if r.get("label"):
            head += f" [{r['label']}]"
        lines.append(head)
        lines += [f"    {s['id']} {s.get('kind') or ''}: {s.get('call') or ''}" for s in r.get("latest") or r.get("subdecisions") or []]
    return {"text": "\n".join([f"{len(results)} case results.", *lines]), "results": results}


def comms_shadow_report(profile: str, *, environ: Mapping[str, str] | None = None,
                        conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    with store(profile, environ, conn) as db:
        return shadow.report(db)


def comms_guess_report(profile: str, *, environ: Mapping[str, str] | None = None,
                       conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict[str, Any]:
    with store(profile, environ, conn) as db:
        return guesses.guess_report(db)


def comms_case_propose(profile: str, *, environ: Mapping[str, str] | None = None,
                       conn: sqlite3.Connection | None = None, now: datetime | None = None,
                       kb_root: Path | str | None = None, case_markdown: str = "", summary: str = "",
                       evidence: Any = None, agent_would_confirm: Any = None,
                       confidence: Any = None) -> dict[str, Any]:
    """Propose a case file. The proposal stays unconfirmed until the user runs kb review and kb promote."""
    root = knowledge_root(profile, environ, override=kb_root)
    cfg = config(profile, environ)
    with store(profile, environ, conn) as db:
        return propose_case(db, cfg, profile, root, case_markdown=case_markdown, summary=summary,
                            evidence=evidence if evidence is not None else [],
                            agent_would_confirm=agent_would_confirm, confidence=confidence, now=moment(now))


def comms_observation_put(profile: str, *, environ: Mapping[str, str] | None = None,
                          conn: sqlite3.Connection | None = None, now: datetime | None = None,
                          text: str = "", category: str = "", case_ref: str = "") -> dict[str, Any]:
    text, category = text_arg(text, "text"), text_arg(category, "category")
    case_ref = text_arg(case_ref, "case_ref")
    cfg = config(profile, environ)
    with store(profile, environ, conn) as db:
        return observations.observation_put(db, text, category, case_ref, moment(now), cfg=cfg)


def comms_guess_score(profile: str, *, environ: Mapping[str, str] | None = None,
                      conn: sqlite3.Connection | None = None, now: datetime | None = None,
                      guess_id: int = 0, real_call: str = "", verdict: str = "") -> dict[str, Any]:
    """Automatic score only. The user's own answer goes through comms_sitting_answer."""
    gid = int_arg(guess_id, "guess_id", minimum=1)
    call = text_arg(real_call, "real_call")
    verdict = choice_arg(verdict, "verdict", ("match", "contradict", "unclear"))
    with store(profile, environ, conn) as db:
        return guesses.score_guess(db, gid, call, verdict, "auto", moment(now))


def comms_sitting_answer(profile: str, *, environ: Mapping[str, str] | None = None,
                         conn: sqlite3.Connection | None = None, now: datetime | None = None,
                         item_id: int = 0, value: str = "") -> dict[str, Any]:
    iid = int_arg(item_id, "item_id", minimum=1)
    value = text_arg(value, "value")
    with store(profile, environ, conn) as db:
        return sitting.answer(db, iid, value, moment(now))
