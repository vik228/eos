"""Read-only access to the shared layer: the reviewed patterns every profile may read.

A profile reads only the categories on its own `shared.allow_list`. Nothing outside those category
directories is listed or returned. Symlinks are never followed, and nothing here writes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from ..indexer import is_generated_file
from .shared_entry import SharedEntry, allow_list_for, parse_entry, require_allowed

_MAX_ENTRY_BYTES = 64 * 1024


def _inside(root: Path, path: Path) -> bool:
    return path.resolve().is_relative_to(root)


def _category_entries(root: Path, category: str, warnings: list[str]) -> list[SharedEntry]:
    directory = root / category
    if not directory.exists() and not directory.is_symlink():
        return []
    if directory.is_symlink() or not directory.is_dir() or not _inside(root, directory):
        warnings.append(f"{category}: skipped (not a plain directory inside the shared root)")
        return []
    entries: list[SharedEntry] = []
    for path in sorted(directory.glob("*.md")):
        slug = path.stem
        if path.is_symlink() or not path.is_file() or not _inside(root, path):
            warnings.append(f"{category}/{slug}: skipped (symlink or outside the shared root)")
            continue
        if is_generated_file(path):  # a generated router is not an entry
            continue
        try:
            if path.stat().st_size > _MAX_ENTRY_BYTES:
                raise ValueError("too large")
            entries.append(parse_entry(path.read_text(encoding="utf-8"), category=category, slug=slug))
        except (OSError, ValueError):
            warnings.append(f"{category}/{slug}: skipped (malformed entry)")
    return entries


def _format(entry: SharedEntry) -> str:
    return (f"- [{entry.category}] {entry.title} ({entry.slug})\n"
            f"  Pattern: {entry.pattern}\n"
            f"  Applies when: {entry.applies_when}\n"
            f"  Does not apply when: {entry.not_applies_when}\n"
            f"  Example: {entry.example}")


def shared_profile(profile: str, *, shared_root: Path, environ: Mapping[str, str] | None = None,
                   category: str | None = None) -> dict[str, object]:
    """List the shared entries this profile may read. Raises SharedError when the layer is closed
    for the profile or `category` is not on its allow list."""
    allow_list = allow_list_for(profile, environ)
    if category is not None:
        require_allowed(category, allow_list)
        categories: tuple[str, ...] = (category,)
    else:
        categories = tuple(sorted(allow_list))
    root = Path(shared_root).expanduser().resolve()
    warnings: list[str] = []
    entries: list[SharedEntry] = []
    if root.is_dir():
        for name in categories:
            entries.extend(_category_entries(root, name, warnings))
    entries.sort(key=lambda e: (e.category, e.slug))
    shown = ", ".join(categories) or "none"
    if entries:
        text = f"Shared patterns ({len(entries)}) in: {shown}\n\n" + "\n\n".join(_format(e) for e in entries)
    else:
        text = f"No shared patterns yet in: {shown}"
    if warnings:
        text += "\n\nSkipped:\n" + "\n".join(f"- {w}" for w in warnings)
    return {"text": text, "entries": [e.as_dict() for e in entries], "warnings": warnings}
