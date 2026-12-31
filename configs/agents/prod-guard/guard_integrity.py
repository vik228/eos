"""Install integrity: the guard refuses to run from files its user can change.

An agent runs as the same user as the hook. If that user can modify the guard
code, its config, the registered passkey, the Python interpreter, or any parent
directory of them, the agent could rewrite the classifier or swap the key. The
hook therefore runs only from a root-owned install (see
`scripts/eos-prod-guard-install`) and fails closed otherwise.

A path counts as changeable when the current user owns it (an owner can always
chmod) or can write it (`os.access`, which includes ACLs). Root is exempt: root
can change anything, so the check has nothing to protect against.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Callable, Iterable, List, Optional

MANIFEST_NAME = "manifest.json"
IGNORED_ENTRIES = {"__pycache__"}


def _chain(path: Path) -> list:
    """The path, every ancestor, and the same for its resolved target."""
    absolute = Path(os.path.abspath(str(path)))
    items = [absolute, *absolute.parents]
    resolved = absolute.resolve()
    items += [resolved, *resolved.parents]
    seen, out = set(), []
    for item in items:
        if str(item) not in seen:
            seen.add(str(item))
            out.append(item)
    return out


def default_writable(path: Path) -> bool:
    return os.access(str(path), os.W_OK)


def changeable_paths(paths: Iterable[Path], uid: Optional[int] = None,
                     writable: Optional[Callable[[Path], bool]] = None) -> List[str]:
    """Problems, one per path the user could change. Empty list means trusted."""
    uid = os.geteuid() if uid is None else uid
    if uid == 0:
        return []
    writable = writable or default_writable
    problems, seen = [], set()
    for path in paths:
        for item in _chain(path):
            if str(item) in seen:
                continue
            seen.add(str(item))
            try:
                st = os.lstat(str(item))
            except OSError as exc:
                problems.append(f"{item}: cannot stat ({exc.strerror})")
                continue
            if st.st_uid == uid:
                problems.append(f"{item} is owned by the current user")
            elif not stat.S_ISLNK(st.st_mode) and writable(item):
                problems.append(f"{item} is writable by the current user")
    return problems


def binary_problems(path: Path, uid: Optional[int] = None,
                    writable: Optional[Callable[[Path], bool]] = None) -> List[str]:
    """Why a program outside the manifest must not be run. Used for the verdict agent's Claude copy.

    Ownership is the check, as for the install itself. The file is too large to
    hash on every use, and only root can replace it when this returns nothing.
    """
    try:
        st = os.lstat(str(path))
    except OSError as exc:
        return [f"{path}: {exc.strerror}"]
    if not stat.S_ISREG(st.st_mode) or not st.st_mode & 0o111:
        return [f"{path} is not a regular executable file"]
    if st.st_uid != 0:
        return [f"{path} is not owned by root"]
    return changeable_paths([path], uid, writable)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_problems(install_dir: Path) -> List[str]:
    """The install must match its manifest exactly: same files, same hashes."""
    try:
        manifest = json.loads((install_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        files = manifest["files"]
        if not isinstance(files, dict) or not files:
            raise ValueError("no files")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"{install_dir} is not an installed copy ({MANIFEST_NAME}: {exc})"]
    problems = []
    for name, digest in sorted(files.items()):
        path = install_dir / name
        if "/" in name or not path.is_file() or path.is_symlink():
            problems.append(f"{path} is missing or not a regular file")
        elif file_sha256(path) != digest:
            problems.append(f"{path} does not match the manifest")
    extra = {p.name for p in install_dir.iterdir()} - set(files) - {MANIFEST_NAME} - IGNORED_ENTRIES
    problems += [f"{install_dir / name} is not in the manifest" for name in sorted(extra)]
    return problems


def install_problems(install_dir: Path, extra: Iterable[Path] = (), uid: Optional[int] = None,
                     writable: Optional[Callable[[Path], bool]] = None) -> List[str]:
    """Everything the hook depends on: its files, the interpreter, their parents."""
    install_dir = Path(os.path.abspath(str(install_dir)))
    problems = manifest_problems(install_dir)
    paths = [install_dir, *install_dir.iterdir(), Path(sys.executable), *extra]
    cache = install_dir / "__pycache__"
    if cache.is_dir():
        paths += list(cache.iterdir())
    return problems + changeable_paths(paths, uid, writable)
