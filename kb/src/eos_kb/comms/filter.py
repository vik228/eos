from __future__ import annotations

import re
from dataclasses import dataclass

from .config import FILTER_KINDS, FilterConfig
from .errors import CommsError


@dataclass(frozen=True)
class FilterPart:
    text: str
    category: str | None = None
    unsure: bool = False


@dataclass(frozen=True)
class FilterResult:
    text: str | None
    filtered_parts: int
    dropped_whole: bool


def parse_parts(raw: object) -> tuple[FilterPart, ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise CommsError("parts must be a non-empty list", "parts")
    parts: list[FilterPart] = []
    for i, item in enumerate(raw):
        key = f"parts[{i}]"
        if not isinstance(item, dict):
            raise CommsError(f"{key} must be an object", key)
        extra = set(item) - {"text", "category", "unsure"}
        if extra:
            raise CommsError(f"{key}.{sorted(extra)[0]} is not a known field", f"{key}.{sorted(extra)[0]}")
        text, category, unsure = item.get("text"), item.get("category"), item.get("unsure", False)
        if not isinstance(text, str):
            raise CommsError(f"{key}.text must be a string", f"{key}.text")
        if category is not None and not isinstance(category, str):
            raise CommsError(f"{key}.category must be a string or null", f"{key}.category")
        if not isinstance(unsure, bool):
            raise CommsError(f"{key}.unsure must be true or false", f"{key}.unsure")
        parts.append(FilterPart(text, category, unsure))
    return tuple(parts)


def term_hit(text: str, cfg: FilterConfig) -> str | None:
    """Return the category of the first configured term found in text, else None."""
    for category, words in cfg.terms.items():
        for word in words:
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I):
                return category
    return None


def _has_term(text: str, cfg: FilterConfig) -> bool:
    return term_hit(text, cfg) is not None


def apply_filter(parts: tuple[FilterPart, ...] | list[FilterPart], cfg: FilterConfig) -> FilterResult:
    parts = tuple(parts)
    for part in parts:
        unknown = part.category is not None and part.category not in FILTER_KINDS
        if part.unsure or unknown:
            return FilterResult(None, len(parts), True)
    kept: list[str] = []
    cut = 0
    for part in parts:
        if part.category is not None and part.category in cfg.never_store:
            cut += 1
        elif _has_term(part.text, cfg):
            cut += 1
        elif part.text.strip():
            kept.append(part.text.strip())
    text = " ".join(kept).strip()
    return FilterResult(text or None, cut, False)
