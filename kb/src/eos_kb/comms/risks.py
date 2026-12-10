"""Parse risks.md: one '## <slug>' heading per drift item, free text, optional 'Linked cases:' line."""

from __future__ import annotations

from dataclasses import dataclass

from .casefile import SLUG
from .errors import CommsError

_LINKED = "linked cases:"


@dataclass(frozen=True)
class RiskItem:
    id: str
    title: str
    body: str
    linked_cases: tuple[str, ...]


def parse_risks(text: str) -> tuple[RiskItem, ...]:
    lines = text.splitlines()
    start = 0
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is None:
            raise CommsError("risks.frontmatter: the frontmatter block is not closed (line 1)", "risks.frontmatter")
        start = end + 1
    heads = [i for i in range(start, len(lines)) if lines[i].startswith("## ")]
    items: list[RiskItem] = []
    for n, i in enumerate(heads):
        slug = lines[i][3:].strip()
        if not SLUG.fullmatch(slug):
            raise CommsError(f"risks.{slug}: heading must be a slug of a-z, 0-9 and - (line {i + 1})", f"risks.{slug}")
        if any(item.id == slug for item in items):
            raise CommsError(f"risks.{slug}: duplicate heading (line {i + 1})", f"risks.{slug}")
        block = lines[i + 1:heads[n + 1] if n + 1 < len(heads) else len(lines)]
        items.append(_item(slug, block, i + 1))
    return tuple(items)


def _item(slug: str, block: list[str], line: int) -> RiskItem:
    linked: list[str] = []
    body: list[str] = []
    for offset, raw in enumerate(block, start=1):
        if raw.strip().casefold().startswith(_LINKED):
            for case_id in raw.strip()[len(_LINKED):].split(","):
                case_id = case_id.strip()
                if case_id and not SLUG.fullmatch(case_id):
                    raise CommsError(f"risks.{slug}: linked case {case_id!r} is not a slug (line {line + offset})",
                                     f"risks.{slug}")
                if case_id:
                    linked.append(case_id)
        else:
            body.append(raw.rstrip())
    return RiskItem(slug, slug, "\n".join(body).strip(), tuple(sorted(set(linked))))
