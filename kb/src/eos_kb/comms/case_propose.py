"""comms_case_propose: turn extracted case markdown into a governance proposal. Nothing stable is written."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from eos_kb.governance import GovernanceError, capture_proposal
from eos_kb.sessions import end_session, start_session

from .casefile import CaseFile, CaseFileError, SubDecision, new_subdecisions, parse_case
from .errors import CommsError
from .filter import term_hit
from .reindex import CASES_DIR, OPEN_STATES, case_kind_for, reindex

PENDING_QUEUE = "projects/comms/_pending-kb-updates.md"
_QUEUE_HEADER = "---\ntitle: Pending KB Updates\ntype: Knowledge Proposal\n---\n\n# Pending KB Updates\n\n"


def _check_input(cfg: Any, case_markdown: str, summary: str, evidence: list[str], confidence: Any) -> str:
    if not isinstance(case_markdown, str) or not case_markdown.strip():
        raise CommsError("case_markdown must be a non-empty string", "case_markdown")
    if not isinstance(summary, str) or not summary.strip():
        raise CommsError("summary must be a non-empty string", "summary")
    if not isinstance(evidence, list) or not all(isinstance(e, str) for e in evidence):
        raise CommsError("evidence must be a list of strings", "evidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (str, int, float)) or not str(confidence).strip():
        raise CommsError("confidence must be a non-empty string or a number", "confidence")
    for key, text in (("case_markdown", case_markdown), ("summary", summary), ("evidence", "\n".join(evidence))):
        hit = term_hit(text, cfg.filters)
        if hit:
            raise CommsError(f"{key} contains a filtered term ({hit}); nothing was proposed", key)
    return str(confidence).strip()


def _with_freshness(markdown: str, is_new_file: bool) -> str:
    """A new KB file needs a freshness mode to be promotable; a case is a point-in-time record: historical."""
    lines = markdown.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None or not is_new_file or any(line.startswith("freshness:") for line in lines[:end]):
        return markdown
    lines.insert(end, "freshness: historical")
    return "\n".join(lines) + "\n"


def _confirmed(kb_root: Path, case_id: str) -> CaseFile | None:
    path = kb_root / CASES_DIR / f"{case_id}.md"
    if not path.is_file():
        return None
    try:
        return parse_case(path.read_text(encoding="utf-8"), expected_id=case_id)
    except CaseFileError as exc:
        raise CommsError(f"the existing case file is invalid, fix it first: {exc}", "case_markdown") from exc


def _refuse_confirmed_rewrite(confirmed: CaseFile | None, case: CaseFile) -> None:
    """A proposal may add rows, or fill an empty superseded_by with the id of a new row; nothing else."""
    if confirmed is None:
        return
    mine = {row.seq: row for row in case.subdecisions}
    known = {row.seq for row in confirmed.subdecisions}
    for old in confirmed.subdecisions:
        new = mine.get(old.seq)
        if new is None:
            raise CommsError(f"confirmed sub-decision row {old.seq} was removed; a proposal never deletes a "
                             "confirmed row", "case_markdown")
        if new == old:
            continue
        fills = (old.superseded_by is None and new.superseded_by is not None and new.superseded_by not in known
                 and _same_but_link(old, new))
        if not fills:
            raise CommsError(f"confirmed sub-decision row {old.seq} was changed; only an empty superseded_by "
                             "may be filled, with the id of a new row", "case_markdown")


def _same_but_link(old: SubDecision, new: SubDecision) -> bool:
    return old.superseded_by is None and new.superseded_by is not None and (
        old.seq, old.date, old.question, old.options, old.call, old.kind, old.valid_from) == (
        new.seq, new.date, new.question, new.options, new.call, new.kind, new.valid_from)


def _refuse_second_open(conn: sqlite3.Connection, target: str) -> None:
    marks = ",".join("?" * len(OPEN_STATES))
    row = conn.execute(f"SELECT proposal_id FROM case_proposals WHERE target = ? AND state IN ({marks})"
                       " ORDER BY proposal_id", (target, *OPEN_STATES)).fetchone()
    if row:
        raise CommsError(f"proposal {row[0]} is already open for {target}; review or reject it first",
                         "case_markdown")


def _capture(kb_root: Path, profile: str, target: str, fields: dict[str, Any]):
    session = start_session(kb_root, cwd=kb_root, agent="eos-comms", profile=profile)
    code = 1
    try:
        with tempfile.TemporaryDirectory(prefix="eos-comms-proposal-") as tmp:
            proposal_file = Path(tmp) / "proposal.yaml"
            proposal_file.write_text(yaml.safe_dump(fields, allow_unicode=True, sort_keys=True), encoding="utf-8")
            proposal = capture_proposal(kb_root, target=target, proposal_file=proposal_file,
                                        session_id=session["session_id"])
        code = 0
        return proposal
    except GovernanceError as exc:
        raise CommsError(f"governance refused the proposal: {exc.message}", "case_markdown") from exc
    finally:
        end_session(kb_root, session["session_id"], exit_code=code)


def _queue_pointer(kb_root: Path, profile: str, target: str, title: str, proposal_id: str, summary: str,
                   now: datetime) -> None:
    from eos_kb.mcp_tools import McpToolError, tool_kb_propose  # lazy: mcp_tools imports the comms tools

    queue = kb_root / PENDING_QUEUE
    if not queue.is_file():
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(_QUEUE_HEADER, encoding="utf-8")
    try:
        tool_kb_propose(kb_root, profile, target_path=target, summary=f"Case: {title}",
                        proposed_change=f"governance proposal {proposal_id}; confirm with kb review/kb promote",
                        rationale=summary, today=now.date())
    except McpToolError as exc:
        raise CommsError(f"proposal {proposal_id} was captured but the pending-queue line failed: {exc}",
                         "case_markdown") from exc


def propose_case(conn: sqlite3.Connection, cfg: Any, profile: str, kb_root: Path, *, case_markdown: str,
                 summary: str, evidence: list[str], agent_would_confirm: bool, confidence: Any,
                 now: datetime) -> dict[str, Any]:
    """Capture a governance proposal for one case file. The user confirms with kb review and kb promote."""
    kb_root = Path(kb_root)
    confidence = _check_input(cfg, case_markdown, summary, evidence, confidence)
    if not isinstance(agent_would_confirm, bool):
        raise CommsError("agent_would_confirm must be true or false", "agent_would_confirm")
    case = parse_case(case_markdown)
    target = f"{CASES_DIR}/{case.case_id}.md"
    confirmed = _confirmed(kb_root, case.case_id)
    _refuse_confirmed_rewrite(confirmed, case)
    added = new_subdecisions(confirmed, case)
    if not added:
        raise CommsError("the case adds no new sub-decision to the confirmed file", "case_markdown")
    reindex(conn, kb_root, now=now)
    _refuse_second_open(conn, target)
    kind = case_kind_for({row.kind for row in added})
    proposal = _capture(kb_root, profile, target, {
        "summary": summary.strip(), "evidence": list(evidence), "source_paths": [], "confidence": confidence,
        "known_gaps": [], "suggested_freshness": {}, "conflicts": [], "result_content": _with_freshness(case_markdown, confirmed is None)})
    _queue_pointer(kb_root, profile, target, case.title, proposal.proposal_id, summary.strip(), now)
    from . import shadow  # lazy: shadow imports the reindex tables

    shadow.record(conn, proposal.proposal_id, case.case_id, kind, agent_would_confirm, now, source="extract")
    reindex(conn, kb_root, now=now)
    return {"proposal_id": proposal.proposal_id, "case_id": case.case_id, "case_kind": kind, "target": target,
            "state": proposal.state.value.replace("-", "_"),
            "text": f"Proposed {target} as {proposal.proposal_id} (unconfirmed, case kind {kind}). "
                    f"Confirm with: kb review {proposal.proposal_id} --decision accepted; kb promote "
                    f"{proposal.proposal_id}."}
