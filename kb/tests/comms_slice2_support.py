"""Seeding helpers for the slice 2 guess, sitting and shadow tests. Synthetic data only."""

from __future__ import annotations

import dataclasses
import sys
import types
from datetime import datetime, timezone

import pytest

from eos_kb.comms.config import load_config

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
OPEN = "ready_for_review"


def make_cfg(env, **sitting):
    cfg = load_config("work", environ=env)
    return dataclasses.replace(cfg, sitting=dataclasses.replace(cfg.sitting, **sitting))


def add_case(conn, case_id, confirmation="confirmed", rows=(), pending=None):
    conn.execute("INSERT INTO case_index(case_id, confirmation, pending_proposal_id) VALUES (?,?,?)",
                 (case_id, confirmation, pending))
    for seq, kind, conf, sup in rows:
        conn.execute("INSERT INTO subdecision_index(id, case_id, case_seq, kind, confirmation, superseded_by) "
                     "VALUES (?,?,?,?,?,?)", (f"{case_id}#{seq}", case_id, seq, kind, conf, sup))
    conn.commit()


def add_proposal(conn, pid, case_id="case-a", state=OPEN, kinds=("explicit",), case_kind="explicit",
                 shadow=None, now=NOW):
    import json
    conn.execute("INSERT INTO case_proposals(proposal_id, case_id, target, state, case_kind, new_kinds_json) "
                 "VALUES (?,?,?,?,?,?)", (pid, case_id, f"projects/comms/cases/{case_id}.md", state, case_kind,
                                          json.dumps(sorted(kinds))))
    if shadow is not None:
        from eos_kb.comms import shadow as sh
        sh.record(conn, pid, case_id, case_kind, shadow, now)
    conn.commit()


def add_thread(conn, tid, guess_case_kind=None):
    conn.execute("INSERT INTO threads(id, state) VALUES (?, 'open_ask')", (tid,))
    conn.commit()


def add_guess(conn, thread="T1", backing=("case-a",), case_kind="explicit"):
    import json
    cur = conn.execute("INSERT INTO guesses(thread_id, predicted_call, backing_cases_json, confidence, case_kind) "
                       "VALUES (?, 'ship it', ?, 0.5, ?)", (thread, json.dumps(list(backing)), case_kind))
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def pattern_cases(monkeypatch):
    """Fake observations.would_complete_pattern so these tests do not depend on that module."""
    cases: set[str] = set()
    fake = types.ModuleType("eos_kb.comms.observations")
    fake.would_complete_pattern = lambda conn, case_id: case_id in cases
    monkeypatch.setitem(sys.modules, "eos_kb.comms.observations", fake)
    return cases
