"""The only code that writes into the shared root.

Called from `kb promote` of an accepted proposal with a `shared_candidate`. Writes are atomic
(tmp file in the same directory, fsync, rename). The target must stay inside the shared root and no
path part may be a symlink.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .shared_entry import SharedEntry, SharedError, entry_path, parse_entry, render_entry


def _checked_target(shared_root: Path, entry: SharedEntry) -> Path:
    root = Path(shared_root)
    target = entry_path(root, entry.category, entry.slug)
    if not entry.category or "/" in entry.category or entry.category in (".", ".."):
        raise SharedError(f"category: '{entry.category}' is not a plain category", "category")
    for part in (root, target.parent, target):
        if part.is_symlink():
            raise SharedError(f"shared_root: {part} is a symlink", "shared_root")
    if not root.resolve() in target.resolve().parents:
        raise SharedError(f"shared_root: {target} leaves the shared root", "shared_root")
    return target


def publish_entry(shared_root: Path, entry: SharedEntry) -> tuple[Path, bool]:
    """Write the entry. Returns (path, created). Identical existing file -> created False."""
    target = _checked_target(shared_root, entry)
    text = render_entry(entry)
    try:
        round_trips = parse_entry(text, category=entry.category, slug=entry.slug) == entry
    except SharedError:
        round_trips = False
    if not round_trips:
        raise SharedError("entry: does not survive a write and read back (check for line breaks in single-line fields)",
                          "entry")
    data = text.encode("utf-8")
    if target.exists():
        if target.read_bytes() == data:
            return target, False
        raise SharedError(f"governance conflict: {target.name} already exists with different content",
                          "shared_entry")
    Path(shared_root).mkdir(parents=True, exist_ok=True, mode=0o700)
    target.parent.mkdir(exist_ok=True, mode=0o700)
    if target.parent.is_symlink():
        raise SharedError(f"shared_root: {target.parent} is a symlink", "shared_root")
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.link(tmp_name, target)  # fails if another writer created it first
    except FileExistsError as exc:
        raise SharedError(f"governance conflict: {target.name} was created by another writer",
                          "shared_entry") from exc
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return target, True


def withdraw_entry(path: Path) -> None:
    Path(path).unlink(missing_ok=True)
