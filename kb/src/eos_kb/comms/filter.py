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


# Conservative built-in patterns per never_store category. English, word-bounded, case-insensitive
# unless marked. Each one is about a person, never a system or a work item. They run in addition to
# the terms configured in comms.yaml.
_TIME = r"(?:today|tomorrow|this week|next week|till|until|sick)"
_NOT_WORK = (r"(?!(?i:Release|Deploy|Deployment|Build|Server|Version|Hotfix|Patch|Fix|PR|Feature|Update|Service|Job|"
             r"Cron|Sync|Prod|Production|Staging|Dashboard|Report|App|API|Branch|Migration|Change|Alert|Pipeline|"
             r"Image|Model|Agent|Bot|Flag|Test|Tests|Site|System|Cluster|Queue|Worker)\b)")
DEFAULT_PATTERNS: dict[str, tuple[str, ...]] = {
    "leave": (
        r"\b(?:out of (?:the )?office|ooo|pto|day off|days off|vacation|on leave|sick leave|annual leave|"
        r"maternity leave|paternity leave|casual leave)\b",
        rf"(?-i:\b{_NOT_WORK}[A-Z][a-z]+) (?:is|are) (?:out|away|off) {_TIME}\b",
        rf"(?-i:\b{_NOT_WORK}[A-Z][a-z]+) (?:is|are) (?:out|away|off)(?=\s*(?:[;,.:]|$))",
        r"\bowner (?-i:[A-Z][a-z]+) is (?:out|away|off)\b",
        rf"\b(?:i am|i'm|we are|will be) (?:out|away|off) {_TIME}\b",
    ),
    "compensation": (
        r"\b(?:salary|salaries|appraisal|ctc|hike|bonus|pay (?:raise|rise|cut))\b",
    ),
    "performance_of_person": (
        r"\bperformance review\b",
        r"(?-i:\bPIP\b)",
        r"\bunderperform(?:ing|ed|s|ance)?\b",
    ),
    "role_change_of_person": (
        r"\b(?:resigned|resignation|notice period|laid off)\b",
        r"\b(?:got|was|been|being|he|she) fired\b",
    ),
    "health": (
        r"\b(?:medical leave|hospitali[sz]ed|surgery|unwell)\b",
    ),
    "family": (
        r"\b(?:family function|family emergency|wedding|funeral)\b",
    ),
    "personal_finance": (
        r"\bloan\b",
        r"(?-i:\bEMI\b)",
    ),
}
_COMPILED = {cat: tuple(re.compile(p, re.I) for p in pats) for cat, pats in DEFAULT_PATTERNS.items()}
_SENTENCE_SPLIT = re.compile(r"((?<=[.!?;])\s+|\s\|\s)")


def default_hit(text: str, categories: tuple[str, ...] | list[str] | None = None) -> str | None:
    for category, patterns in _COMPILED.items():
        if categories is not None and category not in categories:
            continue
        if any(p.search(text) for p in patterns):
            return category
    return None


def term_hit(text: str, cfg: FilterConfig) -> str | None:
    """Return the category of the first hit in text, else None.

    Checks the configured terms, then the built-in default patterns for every category in
    cfg.never_store.
    """
    for category, words in cfg.terms.items():
        for word in words:
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I):
                return category
    return default_hit(text, cfg.never_store)


def scrub_text(text: str | None, cfg: FilterConfig | None = None,
               categories: tuple[str, ...] | None = None) -> tuple[str | None, list[str]]:
    """Remove each sentence that hits a term or default pattern. Returns (text, categories removed).

    Only the hit sentences go. Every other line and newline stays as it was; a line that becomes
    empty is dropped. With no cfg, the default patterns of `categories` (all when None) apply. None text when nothing is left.
    """
    if text is None:
        return None, []
    removed: list[str] = []
    out_lines: list[str] = []
    for line in text.split("\n"):
        parts = _SENTENCE_SPLIT.split(line)
        kept: list[tuple[str, str]] = []  # (sentence, separator that followed it)
        changed = False
        for i in range(0, len(parts), 2):
            sentence = parts[i]
            sep = parts[i + 1] if i + 1 < len(parts) else ""
            category = (term_hit(sentence, cfg) if cfg is not None else default_hit(sentence, categories)) if sentence.strip() else None
            if category is None:
                kept.append((sentence, sep))
            else:
                removed.append(category)
                changed = True
        if not changed:
            out_lines.append(line)
            continue
        rebuilt = "".join(sent + sep for sent, sep in kept[:-1]) + (kept[-1][0] if kept else "")
        if rebuilt.strip():
            out_lines.append(rebuilt)
    if not removed:
        return text, []
    return ("\n".join(out_lines).strip() or None), removed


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
