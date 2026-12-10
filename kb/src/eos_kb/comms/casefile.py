"""Parse and validate a comms case file (spec section 12). The parser never changes a kind."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

import yaml

from .errors import CommsError

KINDS = ("explicit", "delegated", "accepted_other_view", "scope_clarified", "reversed")
# Low to high; used only to pick one kind for a proposal.
KIND_RISK_ORDER = ("explicit", "delegated", "scope_clarified", "accepted_other_view", "reversed")
SECTIONS = ("Sub-decisions", "Quotes", "Scope", "Linked risk items")
TABLE_COLUMNS = ("id", "date", "question", "options", "call", "kind", "valid_from", "superseded_by")
SLUG = re.compile(r"[a-z0-9-]+")
_RISK_LINK = re.compile(r"-\s*risks\.md#([a-z0-9-]+)")


class CaseFileError(CommsError):
    """A case file failed validation. `line` is 1-based, or None when it applies to the whole file."""

    def __init__(self, message: str, key: str, line: int | None = None) -> None:
        super().__init__(f"{key}: {message}" + (f" (line {line})" if line else ""), key)
        self.line = line


@dataclass(frozen=True)
class SubDecision:
    seq: int
    date: str
    question: str
    options: str
    call: str
    kind: str
    valid_from: str
    superseded_by: int | None


@dataclass(frozen=True)
class CaseFile:
    case_id: str
    title: str
    people: tuple[str, ...]
    keywords: tuple[str, ...]
    allow_list_category: str | None
    subdecisions: tuple[SubDecision, ...]
    quotes: tuple[str, ...]
    scope: str
    risk_links: tuple[str, ...]


def latest(case: CaseFile) -> list[SubDecision]:
    return [row for row in case.subdecisions if row.superseded_by is None]


def new_subdecisions(confirmed: CaseFile | None, proposed: CaseFile) -> list[SubDecision]:
    known = {row.seq for row in confirmed.subdecisions} if confirmed else set()
    return [row for row in proposed.subdecisions if row.seq not in known]


def parse_case(text: str, *, expected_id: str | None = None) -> CaseFile:
    lines = text.splitlines()
    meta, body_start = _frontmatter(lines)
    case_id = _case_id(meta, expected_id)
    sections = _sections(lines, body_start)
    rows = _table(lines, *sections["Sub-decisions"])
    return CaseFile(
        case_id=case_id,
        title=_text(meta, "title"),
        people=_str_list(meta, "people"),
        keywords=_str_list(meta, "keywords"),
        allow_list_category=_category(meta),
        subdecisions=rows,
        quotes=tuple(s[2:].strip() for s in _body(lines, *sections["Quotes"]) if s.startswith("- ")),
        scope=_scope(lines, *sections["Scope"]),
        risk_links=_risk_links(lines, *sections["Linked risk items"]),
    )


def _frontmatter(lines: list[str]) -> tuple[dict, int]:
    if not lines or lines[0].strip() != "---":
        raise CaseFileError("the file must start with a --- frontmatter block", "frontmatter", 1)
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise CaseFileError("the frontmatter block is not closed with ---", "frontmatter", 1)
    try:
        meta = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise CaseFileError("frontmatter is not valid YAML", "frontmatter", 1) from exc
    if not isinstance(meta, dict):
        raise CaseFileError("frontmatter must be a mapping", "frontmatter", 1)
    return meta, end + 1


def _text(meta: dict, name: str) -> str:
    value = meta.get(name)
    if not isinstance(value, str) or not value.strip():
        raise CaseFileError("must be a non-empty string", f"frontmatter.{name}", 1)
    return value.strip()


def _str_list(meta: dict, name: str) -> tuple[str, ...]:
    value = meta.get(name)
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise CaseFileError("must be a list of non-empty strings", f"frontmatter.{name}", 1)
    return tuple(v.strip() for v in value)


def _category(meta: dict) -> str | None:
    if "allow_list_category" not in meta:
        raise CaseFileError("is required (a string or null)", "frontmatter.allow_list_category", 1)
    value = meta["allow_list_category"]
    if value is not None and not isinstance(value, str):
        raise CaseFileError("must be a string or null", "frontmatter.allow_list_category", 1)
    return value


def _case_id(meta: dict, expected: str | None) -> str:
    if meta.get("type") != "Note":
        raise CaseFileError("must be Note", "frontmatter.type", 1)
    case_id = meta.get("case_id")
    if not isinstance(case_id, str) or not SLUG.fullmatch(case_id):
        raise CaseFileError("must be a slug of a-z, 0-9 and -", "frontmatter.case_id", 1)
    if expected is not None and case_id != expected:
        raise CaseFileError(f"must equal the file name ({expected})", "frontmatter.case_id", 1)
    return case_id


def _sections(lines: list[str], start: int) -> dict[str, tuple[int, int]]:
    """Map each required section to its (first body line, end) index range, in order."""
    heads = [(i, line[3:].strip()) for i, line in enumerate(lines) if i >= start and line.startswith("## ")]
    names = tuple(name for _, name in heads)
    if names != SECTIONS:
        missing = [s for s in SECTIONS if s not in names]
        detail = f"missing section {missing[0]!r}" if missing else f"sections must be exactly {list(SECTIONS)} in order"
        raise CaseFileError(detail, "sections", heads[0][0] + 1 if heads else None)
    bounds = [i for i, _ in heads] + [len(lines)]
    return {name: (bounds[n] + 1, bounds[n + 1]) for n, (_, name) in enumerate(heads)}


def _body(lines: list[str], start: int, end: int) -> list[str]:
    return [line.strip() for line in lines[start:end] if line.strip()]


def _scope(lines: list[str], start: int, end: int) -> str:
    scope = "\n".join(_body(lines, start, end))
    if not scope:
        raise CaseFileError("must not be empty", "scope", start)
    return scope


def _risk_links(lines: list[str], start: int, end: int) -> tuple[str, ...]:
    links = []
    for i in range(start, end):
        item = lines[i].strip()
        if not item:
            continue
        match = _RISK_LINK.fullmatch(item)
        if not match:
            raise CaseFileError("each item must look like '- risks.md#<slug>'", "linked_risk_items", i + 1)
        links.append(match.group(1))
    return tuple(dict.fromkeys(links))


def _cells(line: str) -> list[str]:
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") else inner
    return [cell.strip() for cell in inner.split("|")]


def _table(lines: list[str], start: int, end: int) -> tuple[SubDecision, ...]:
    body = [(i, lines[i]) for i in range(start, end) if lines[i].strip()]
    if len(body) < 3:
        raise CaseFileError("needs a header, a separator and at least one row", "sub_decisions", start)
    (hline, header), (sline, sep) = body[0], body[1]
    if tuple(_cells(header)) != TABLE_COLUMNS:
        raise CaseFileError(f"header must be {' | '.join(TABLE_COLUMNS)}", "sub_decisions.header", hline + 1)
    if not re.fullmatch(r"[\s|:-]+", sep) or len(_cells(sep)) != len(TABLE_COLUMNS):
        raise CaseFileError("the second table line must be the --- separator row", "sub_decisions.header", sline + 1)
    rows = [_row(i, line, n) for n, (i, line) in enumerate(body[2:], start=1)]
    _check_links(rows)
    return tuple(row for _, row in rows)


def _row(index: int, line: str, number: int) -> tuple[int, SubDecision]:
    key = f"sub_decisions.row {number}"
    cells = _cells(line)
    if len(cells) != len(TABLE_COLUMNS):
        raise CaseFileError(f"expected {len(TABLE_COLUMNS)} columns, found {len(cells)}", key, index + 1)
    cid, day, question, options, call, kind, valid_from, sup = cells
    ln = index + 1
    seq = _positive_int(cid, f"{key}.id", ln)
    if not question or not call:
        raise CaseFileError("question and call must not be empty", f"{key}.question", ln)
    if kind not in KINDS:
        raise CaseFileError(f"kind must be one of {', '.join(KINDS)}", f"{key}.kind", ln)
    return ln, SubDecision(seq, _iso_date(day, f"{key}.date", ln), question, options, call, kind,
                           _iso_date(valid_from, f"{key}.valid_from", ln),
                           _positive_int(sup, f"{key}.superseded_by", ln) if sup else None)


def _positive_int(value: str, key: str, line: int) -> int:
    if not re.fullmatch(r"\d+", value) or int(value) < 1:
        raise CaseFileError("must be a positive integer", key, line)
    return int(value)


def _iso_date(value: str, key: str, line: int) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise CaseFileError("must be an ISO date (YYYY-MM-DD)", key, line) from exc
    return value


def _check_links(rows: list[tuple[int, SubDecision]]) -> None:
    seen: dict[int, int] = {}
    for line, row in rows:
        if row.seq in seen:
            raise CaseFileError(f"duplicate id {row.seq}", f"sub_decisions.id {row.seq}", line)
        seen[row.seq] = line
    for line, row in rows:
        if row.superseded_by is None:
            continue
        if row.superseded_by <= row.seq or row.superseded_by not in seen:
            raise CaseFileError(f"superseded_by {row.superseded_by} must be the id of a later row",
                                f"sub_decisions.id {row.seq}.superseded_by", line)
