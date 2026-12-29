"""Rebuild the case index from markdown. The KB is the source of truth; the index can always be rebuilt."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from eos_kb.governance import GovernanceError, load_proposal
from eos_kb.indexer import is_generated_file

from .casefile import KIND_RISK_ORDER, CaseFile, CaseFileError, new_subdecisions, parse_case
from .errors import CommsError
from .risks import RiskItem, parse_risks
from .store import utc_now

CASES_DIR = "projects/comms/cases"
RISKS_FILE = "projects/comms/risks.md"
OPEN_STATES = ("captured", "ready_for_review", "accepted")
_TABLES = ("case_index", "subdecision_index", "risk_index", "case_fts", "case_proposals", "reindex_errors")


@dataclass(frozen=True)
class ReindexReport:
    cases: int
    subdecisions: int
    risks: int
    errors: int


@dataclass(frozen=True)
class _Proposal:
    proposal_id: str
    case_id: str
    state: str
    case: CaseFile | None  # None when result_content fails validation


def case_kind_for(new_kinds) -> str:
    """The riskiest kind of a non-empty collection of kinds."""
    kinds = list(new_kinds)
    if not kinds:
        raise CommsError("no sub-decision kinds to rank", "kind")
    return max(kinds, key=KIND_RISK_ORDER.index)


def _json(values) -> str:
    return json.dumps(sorted(values), ensure_ascii=False, separators=(",", ":"))


def _read_confirmed(kb_root: Path, errors: dict[str, str]) -> dict[str, CaseFile]:
    confirmed: dict[str, CaseFile] = {}
    for path in sorted((kb_root / CASES_DIR).glob("*.md")):
        if is_generated_file(path):  # the KB's generated router (index.md) is not a case
            continue
        rel = path.relative_to(kb_root).as_posix()
        try:
            confirmed[path.stem] = parse_case(path.read_text(encoding="utf-8"), expected_id=path.stem)
        except (CaseFileError, OSError, UnicodeDecodeError) as exc:
            errors[rel] = str(exc)
    return confirmed


def _read_proposals(kb_root: Path, errors: dict[str, str]) -> list[_Proposal]:
    found: list[_Proposal] = []
    for path in sorted((kb_root / ".eos" / "proposals").glob("*.json")):
        rel = path.relative_to(kb_root).as_posix()
        try:
            target = str(json.loads(path.read_text(encoding="utf-8")).get("target", ""))
        except (OSError, ValueError, AttributeError):
            continue  # not ours to judge: governance reports its own broken files
        if not (target.startswith(CASES_DIR + "/") and target.endswith(".md")):
            continue
        case_id = Path(target).stem
        try:
            proposal = load_proposal(kb_root, path.stem)
        except GovernanceError as exc:
            errors[rel] = exc.message
            continue
        try:
            case = parse_case(proposal.result_content, expected_id=case_id)
        except CaseFileError as exc:
            errors[rel] = str(exc)
            case = None
        found.append(_Proposal(proposal.proposal_id, case_id, proposal.state.value.replace("-", "_"), case))
    return found


def _open_by_case(proposals: list[_Proposal], errors: dict[str, str]) -> dict[str, _Proposal]:
    chosen: dict[str, _Proposal] = {}
    for proposal in sorted(proposals, key=lambda p: p.proposal_id):
        if proposal.state not in OPEN_STATES or proposal.case is None:
            continue
        first = chosen.setdefault(proposal.case_id, proposal)
        if first is not proposal:
            errors[f".eos/proposals/{proposal.proposal_id}.json"] = (
                f"second open proposal for {CASES_DIR}/{proposal.case_id}.md; {first.proposal_id} is indexed")
    return chosen


def _proposal_rows(proposals: list[_Proposal], confirmed: dict[str, CaseFile]) -> list[tuple]:
    rows = []
    for p in sorted(proposals, key=lambda p: p.proposal_id):
        kinds = None  # a promoted proposal's base is gone from the markdown, so its kinds are not recoverable
        if p.case is not None and p.state != "promoted":
            kinds = sorted({row.kind for row in new_subdecisions(confirmed.get(p.case_id), p.case)})
        rows.append((p.proposal_id, p.case_id, f"{CASES_DIR}/{p.case_id}.md", p.state,
                     case_kind_for(kinds) if kinds else None, _json(kinds) if kinds is not None else None))
    return rows


def _sub_row(case_id: str, row, confirmation: str, proposal_id: str | None) -> tuple:
    sup = f"{case_id}#{row.superseded_by}" if row.superseded_by else None
    return (f"{case_id}#{row.seq}", case_id, row.question, row.call, row.valid_from, sup, row.seq, row.date,
            row.options, row.kind, confirmation, proposal_id)


def _case_rows(kb_root: Path, confirmed: dict[str, CaseFile], opened: dict[str, _Proposal],
               risk_slugs: set[str], self_confirmed: set[str]):
    cases, subs, fts = [], [], []
    for case_id in sorted(set(confirmed) | set(opened)):
        base, proposal = confirmed.get(case_id), opened.get(case_id)
        meta = base or proposal.case
        confirmation = "confirmed" if base else ("self_confirmed" if proposal.proposal_id in self_confirmed
                                                 else "unconfirmed")
        rows = [_sub_row(case_id, r, "confirmed", None) for r in (base.subdecisions if base else ())]
        if proposal:
            added = new_subdecisions(base, proposal.case)
            rows += [_sub_row(case_id, r, "unconfirmed" if base else confirmation, proposal.proposal_id)
                     for r in added]
        seqs = [r[6] for r in rows if r[5] is None and (r[10] == "confirmed" or not base)]
        missing = sorted(set(meta.risk_links) - risk_slugs)
        error = f"linked risk item not found in risks.md: {', '.join(missing)}" if missing else None
        cases.append((case_id, f"{CASES_DIR}/{case_id}.md", meta.title, _json(meta.people), _json(meta.keywords),
                      confirmation, f"{case_id}#{max(seqs)}" if seqs else None, max(r[7] for r in rows),
                      meta.scope, _json(meta.risk_links), proposal.proposal_id if proposal else None, error))
        subs += rows
        body = [meta.title, " ".join(meta.people), " ".join(meta.keywords), meta.scope]
        body += [f"{r[2]} {r[3]}" for r in rows]
        fts.append((case_id, "case", "\n".join(body)))
    return cases, subs, fts


def _risk_rows(risks: tuple[RiskItem, ...], cases: list[tuple]):
    by_risk: dict[str, set[str]] = {r.id: set(r.linked_cases) for r in risks}
    for case in cases:
        for slug in json.loads(case[9]):
            if slug in by_risk:
                by_risk[slug].add(case[0])
    rows = [(r.id, r.title, r.body, _json(by_risk[r.id])) for r in risks]
    return rows, [(r.id, "risk", f"{r.title}\n{r.body}") for r in risks]


def _read_risks(kb_root: Path, errors: dict[str, str]) -> tuple[RiskItem, ...]:
    path = kb_root / RISKS_FILE
    if not path.is_file():
        return ()
    try:
        return parse_risks(path.read_text(encoding="utf-8"))
    except (CommsError, OSError, UnicodeDecodeError) as exc:
        errors[RISKS_FILE] = str(exc)
        return ()


def reindex(conn: sqlite3.Connection, kb_root: Path, *, now: datetime | None = None) -> ReindexReport:
    kb_root = Path(kb_root)
    errors: dict[str, str] = {}
    confirmed = _read_confirmed(kb_root, errors)
    proposals = _read_proposals(kb_root, errors)
    opened = _open_by_case(proposals, errors)
    risks = _read_risks(kb_root, errors)
    self_confirmed = {r[0] for r in conn.execute("SELECT proposal_id FROM self_confirmations")}
    cases, subs, fts = _case_rows(kb_root, confirmed, opened, {r.id for r in risks}, self_confirmed)
    risk_rows, risk_fts = _risk_rows(risks, cases)
    with conn:
        for table in _TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.executemany("INSERT INTO case_index(case_id, path, topic, people_json, keywords_json, confirmation,"
                         " latest_subdecision_id, updated_at, scope, risk_links_json, pending_proposal_id, error)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", cases)
        conn.executemany("INSERT INTO subdecision_index(id, case_id, question, call, valid_from, superseded_by,"
                         " case_seq, date, options, kind, confirmation, proposal_id)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", subs)
        conn.executemany("INSERT INTO risk_index(id, title, body, linked_cases_json) VALUES (?,?,?,?)", risk_rows)
        conn.executemany("INSERT INTO case_fts(ref, ref_kind, body) VALUES (?,?,?)", fts + risk_fts)
        conn.executemany("INSERT INTO case_proposals(proposal_id, case_id, target, state, case_kind, new_kinds_json)"
                         " VALUES (?,?,?,?,?,?)", _proposal_rows(proposals, confirmed))
        conn.executemany("INSERT INTO reindex_errors(path, error) VALUES (?,?)", sorted(errors.items()))
    from . import shadow  # lazy: shadow reads the tables rebuilt above
    shadow.sync_decisions(conn, now or utc_now())
    return ReindexReport(len(cases), len(subs), len(risk_rows), len(errors))
