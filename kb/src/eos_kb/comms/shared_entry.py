"""The shared layer's on-disk contract: where the shared root is, what an entry looks like, which
categories a profile may use.

The shared root is a third knowledge root, next to the work and personal ones. Every profile's MCP
endpoint can read it; no tool on any endpoint can write it. The only writer is `kb promote` of an
accepted proposal that carries a `shared_candidate` block (see `shared_publish`).

Layout: `<shared root>/<category>/<slug>.md`, one entry per file. The category is always one of the
reading or writing profile's `shared.allow_list`. One list governs both directions: a profile can only
promote into, and only read from, the categories on its own list.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

import yaml

from eos_kb.paths import eos_root

from .config import load_config
from .errors import CommsConfigError, CommsError

BASES = ("cases", "stated")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,95}$")
_FIELDS = ("category", "title", "pattern", "applies_when", "not_applies_when", "example", "basis",
           "support_count", "origin_profile", "proposal_id", "promoted_at")


class SharedError(CommsError):
    """A shared-layer rule refused the request."""


@dataclass(frozen=True)
class SharedEntry:
    category: str
    slug: str
    title: str
    pattern: str
    applies_when: str
    not_applies_when: str
    example: str
    basis: str
    support_count: int
    origin_profile: str
    proposal_id: str
    promoted_at: str

    def as_dict(self) -> dict[str, object]:
        return {"slug": self.slug, **{name: getattr(self, name) for name in _FIELDS}}


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def shared_root_path(environ: Mapping[str, str] | None = None) -> Path:
    """`EOS_SHARED_KNOWLEDGE_ROOT`, default `$HOME/.local/share/eos/shared-knowledge`. Never inside the repo."""
    env = _env(environ)
    home = str(Path(env.get("HOME", str(Path.home()))).expanduser())
    configured = env.get("EOS_SHARED_KNOWLEDGE_ROOT")
    if configured:
        if configured == "~" or configured.startswith("~/"):
            configured = home + configured[1:]
        root = Path(configured.replace("$HOME", home)).expanduser()
    else:
        root = Path(home) / ".local" / "share" / "eos" / "shared-knowledge"
    repo = (Path(env["EOS_ROOT"]).expanduser() if env.get("EOS_ROOT") else eos_root()).resolve()
    if root.resolve().is_relative_to(repo):
        raise SharedError(f"shared_root: {root} is inside the EOS repo", "shared_root")
    return root


def check_disjoint(shared_root: Path, kb_roots: Iterable[Path]) -> None:
    """The shared root and every profile root must not contain each other.

    If they overlapped, a profile's own write tools (kb_log, kb_propose) could reach the shared root,
    or the shared reader could reach a profile's private files.
    """
    shared = Path(shared_root).expanduser().resolve()
    for root in kb_roots:
        kb = Path(root).expanduser().resolve()
        if shared == kb or shared.is_relative_to(kb) or kb.is_relative_to(shared):
            raise SharedError(f"shared_root: {shared} overlaps the knowledge root {kb}", "shared_root")


def profile_roots(environ: Mapping[str, str] | None = None) -> dict[str, Path]:
    """The two profile KB roots, resolved like `mcp_server.load_config_from_env` does."""
    env = _env(environ)
    home = Path(env.get("HOME", str(Path.home())))
    return {
        "work": Path(env.get("EOS_WORK_KNOWLEDGE_ROOT", str(home / "work/knowledge"))).expanduser().resolve(),
        "personal": Path(env.get("EOS_PERSONAL_KNOWLEDGE_ROOT", str(home / "personal/knowledge"))).expanduser().resolve(),
    }


def profile_for_root(root: Path, environ: Mapping[str, str] | None = None) -> str:
    """The profile whose KB root is `root`. A KB that is not a known profile root cannot hold shared candidates."""
    resolved = Path(root).expanduser().resolve()
    for profile, known in profile_roots(environ).items():
        if known == resolved:
            return profile
    raise SharedError(f"shared candidates are refused in {resolved}: it is not a known profile knowledge root",
                      "shared_root")


def allow_list_for(profile: str, environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The profile's `shared.allow_list`. No comms config means the shared layer is closed for it."""
    try:
        config = load_config(profile, environ=environ)
    except CommsConfigError as exc:
        raise SharedError(f"shared layer is closed for profile '{profile}': {exc}", "shared.allow_list") from exc
    return config.shared.allow_list


def require_allowed(category: str, allow_list: tuple[str, ...], *, key: str = "category") -> str:
    if category not in allow_list:
        listed = ", ".join(allow_list) or "none"
        raise SharedError(f"{key}: '{category}' is not in shared.allow_list ({listed})", key)
    return category


def entry_path(shared_root: Path, category: str, slug: str) -> Path:
    if not _SLUG_RE.match(slug):
        raise SharedError(f"slug: '{slug}' is not a plain slug", "slug")
    return Path(shared_root) / category / f"{slug}.md"


def make_slug(title: str, proposal_id: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].strip("-") or "entry"
    suffix = re.sub(r"[^a-z0-9]", "", proposal_id.lower())[:8] or "0"
    return f"{base}-{suffix}"


def render_entry(entry: SharedEntry) -> str:
    front = {name: getattr(entry, name) for name in _FIELDS if name not in
             ("pattern", "applies_when", "not_applies_when", "example")}
    front = {"title": entry.title, "type": "Shared Pattern", **{k: v for k, v in front.items() if k != "title"}}
    head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip()
    return (f"---\n{head}\n---\n# {entry.title}\n\n## Pattern\n{entry.pattern.strip()}\n\n"
            f"## Scope\nApplies when: {entry.applies_when.strip()}\n"
            f"Does not apply when: {entry.not_applies_when.strip()}\n\n"
            f"## Example\n{entry.example.strip()}\n")


_BODY_RE = re.compile(
    r"\A# (?P<title>[^\n]+)\n\n## Pattern\n(?P<pattern>.+?)\n\n## Scope\nApplies when: (?P<applies>[^\n]+)\n"
    r"Does not apply when: (?P<not_applies>[^\n]+)\n\n## Example\n(?P<example>.+?)\n?\Z", re.S)


def parse_entry(text: str, *, category: str, slug: str) -> SharedEntry:
    """Parse one entry file. Raises SharedError when the file is not a well-formed entry."""
    if not text.startswith("---\n"):
        raise SharedError(f"{category}/{slug}: missing front matter", "entry")
    try:
        head, body = text[4:].split("\n---\n", 1)
        front = yaml.safe_load(head)
    except (ValueError, yaml.YAMLError) as exc:
        raise SharedError(f"{category}/{slug}: unreadable front matter", "entry") from exc
    match = _BODY_RE.match(body)
    if not isinstance(front, dict) or match is None:
        raise SharedError(f"{category}/{slug}: not a shared entry", "entry")
    if front.get("type") != "Shared Pattern" or front.get("category") != category:
        raise SharedError(f"{category}/{slug}: category or type does not match its location", "entry")
    if front.get("basis") not in BASES or not isinstance(front.get("support_count"), int):
        raise SharedError(f"{category}/{slug}: invalid basis or support_count", "entry")
    return SharedEntry(
        category=category, slug=slug, title=str(front.get("title", "")), pattern=match["pattern"].strip(),
        applies_when=match["applies"].strip(), not_applies_when=match["not_applies"].strip(),
        example=match["example"].strip(), basis=str(front["basis"]), support_count=int(front["support_count"]),
        origin_profile=str(front.get("origin_profile", "")), proposal_id=str(front.get("proposal_id", "")),
        promoted_at=str(front.get("promoted_at", "")),
    )
