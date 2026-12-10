"""`kb shared match`: the user marks which observations on two sides describe the same pattern.

This is a terminal command for the user. It is not an MCP tool and not a `kb comms` verb, and nothing
imported by the MCP server may import it. It lists, for each side, the observations that are on that
side's allow list and backed by a confirmed case, then records the pairs the user marks. Each side's own
store gets one `observation_matches` row per pair with the same random match id and only the other
side's profile name. No text ever crosses between the stores. The match id can then be cited in a
shared candidate as `cross_matches`.
"""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping, Sequence

from .argcheck import moment
from .errors import CommsError
from .shared_due import eligible_observations
from .shared_entry import allow_list_for
from .store import iso, open_store

# Variables that exist only inside an agent session or an agent sandbox. CLAUDECODE and
# CLAUDE_CODE_ENTRYPOINT are set by Claude Code for every tool call, CODEX_SANDBOX and CODEX_THREAD_ID by
# Codex, and EOS_AGENT_SESSION_ID / EOS_AGENT_PROFILE are exported only by the EOS agent wrappers
# (scripts/lib-agent-session.sh) around the agent process. Variables the wrappers also set but a user may
# set by hand (EOS_KB_ROOT, CLAUDE_CONFIG_DIR) are deliberately not listed.
AGENT_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX", "CODEX_THREAD_ID",
                 "EOS_AGENT_SESSION_ID", "EOS_AGENT_PROFILE")


def is_interactive() -> bool:
    """True only when both stdin and stdout are terminals. Tests monkeypatch this."""
    return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())


def agent_marker(environ: Mapping[str, str]) -> str | None:
    return next((name for name in AGENT_MARKERS if environ.get(name)), None)


@dataclass(frozen=True)
class Item:
    label: str
    observation_id: int
    category: str
    text: str
    matched: bool


def side_items(profile: str, prefix: str, environ: Mapping[str, str] | None) -> list[Item]:
    allow = allow_list_for(profile, environ)
    conn = open_store(profile, environ)
    try:
        matched = {r[0] for r in conn.execute("SELECT observation_id FROM observation_matches")}
        rows = eligible_observations(conn, allow)
    finally:
        conn.close()
    return [Item(f"{prefix}{n}", r["id"], r["category"], r["text"] or "", r["id"] in matched)
            for n, r in enumerate(rows, 1)]


def _line(item: Item, width: int) -> str:
    text = f"{item.label} [{item.category}] {'(matched) ' if item.matched else ''}{item.text}"
    return text if len(text) <= width else text[:max(width - 3, 1)] + "..."


def render_lists(a: str, b: str, left: Sequence[Item], right: Sequence[Item], width: int | None = None) -> str:
    width = width or shutil.get_terminal_size((100, 24)).columns
    if width >= 100:
        col = (width - 3) // 2
        rows = max(len(left), len(right))
        out = [f"{a:<{col}} | {b}"]
        for i in range(rows):
            l = _line(left[i], col) if i < len(left) else ""
            r = _line(right[i], col) if i < len(right) else ""
            out.append(f"{l:<{col}} | {r}".rstrip())
        return "\n".join(out)
    block = lambda name, items: [f"{name}:", *(_line(i, width) for i in items or ()), *([] if items else ["  (none)"])]
    return "\n".join([*block(a, left), "", *block(b, right)])


def parse_pair(text: str) -> tuple[str, str]:
    parts = text.replace(":", " ").replace(",", " ").split()
    if len(parts) != 2:
        raise CommsError(f"pair '{text}' must look like A3 B1", "pair")
    return parts[0].upper(), parts[1].upper()


def validate_pairs(pairs: Sequence[tuple[str, str]], left: Sequence[Item],
                   right: Sequence[Item]) -> list[tuple[Item, Item]]:
    by_a = {i.label: i for i in left}
    by_b = {i.label: i for i in right}
    used_a: set[str] = set()
    used_b: set[str] = set()
    checked: list[tuple[Item, Item]] = []
    for la, lb in pairs:
        if la not in by_a or lb not in by_b:
            raise CommsError(f"pair {la} {lb}: not in the lists (A... from the first side, B... from the second)", "pair")
        x, y = by_a[la], by_b[lb]
        if x.category != y.category:
            raise CommsError(f"pair {la} {lb}: categories differ ({x.category} vs {y.category})", "pair")
        if x.matched or y.matched or la in used_a or lb in used_b:
            raise CommsError(f"pair {la} {lb}: already matched", "pair")
        used_a.add(la)
        used_b.add(lb)
        checked.append((x, y))
    return checked


def _record(profile: str, other: str, rows: Sequence[tuple[str, int]], at: str,
            environ: Mapping[str, str] | None) -> None:
    conn = open_store(profile, environ)
    try:
        with conn:
            for match_id, observation_id in rows:
                conn.execute("INSERT INTO observation_matches(match_id, observation_id, other_profile, matched_at) "
                             "VALUES (?,?,?,?)", (match_id, observation_id, other, at))
            conn.execute("INSERT INTO shared_match_runs(ran_at, other_profile) VALUES (?,?)", (at, other))
    finally:
        conn.close()


def _ask_pairs(read_line: Callable[[str], str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    while True:
        try:
            line = read_line("pair (e.g. A3 B1, blank to finish): ")
        except EOFError:
            break
        if not line.strip():
            break
        pairs.append(parse_pair(line))
    return pairs


def run_match(profile_a: str, profile_b: str, pair_args: Sequence[str] = (), *,
              environ: Mapping[str, str] | None = None, now: datetime | None = None,
              read_line: Callable[[str], str] = input) -> dict[str, object]:
    env = os.environ if environ is None else environ
    marker = agent_marker(env)
    if marker:
        raise CommsError(f"refused: this looks like an agent session ({marker} is set). "
                         "Run `kb shared match` yourself in a terminal.", "session")
    if not is_interactive():
        raise CommsError("refused: needs a terminal on stdin and stdout. Run it yourself in a terminal.", "tty")
    if profile_a == profile_b:
        raise CommsError("the two profiles must differ", "profile")
    left, right = side_items(profile_a, "A", environ), side_items(profile_b, "B", environ)
    listing = render_lists(profile_a, profile_b, left, right)
    if pair_args:
        pairs = [parse_pair(p) for p in pair_args]
    else:
        print(listing)
        pairs = _ask_pairs(read_line)
    checked = validate_pairs(pairs, left, right)
    at = iso(moment(now))
    ids = [uuid.uuid4().hex for _ in checked]
    _record(profile_a, profile_b, [(m, x.observation_id) for m, (x, _) in zip(ids, checked)], at, environ)
    _record(profile_b, profile_a, [(m, y.observation_id) for m, (_, y) in zip(ids, checked)], at, environ)
    lines = [f"{len(checked)} pair(s) recorded on both sides." if checked else "No pair marked. The run is recorded."]
    lines += [f"- {x.label} {y.label}: match id {m}" for m, (x, y) in zip(ids, checked)]
    if checked:
        lines.append("Cite a match id in a shared candidate as cross_matches.")
    text = "\n".join(lines if not pair_args else [listing, "", *lines])
    return {"text": text, "match_ids": ids, "pairs": len(checked)}
