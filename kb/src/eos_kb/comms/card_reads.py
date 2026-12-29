"""Check that the threads a card says it read were really read by the card_research run.

`comms_card_put` stores `reads` as given. After the run, the runner compares them with the run's own tool
calls. A card with an unread thread stays open (an ask is never hidden) but says so on its face.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Sequence

from .thread_identity import normalize_ts, permalink_root

_NOT_VERIFIED = "Not verified: thread(s) {ids} were not read in run {run}"


def _base_name(name: object) -> str:
    return str(name or "").rsplit("__", 1)[-1]


_CONV = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}")
_TS = re.compile(r"\d+(?:\.\d+)?")


def _entry_root(entry: str) -> tuple[str, str] | None:
    """(conversation id, root ts) of a thread id or a Slack permalink; None when it is neither."""
    entry = entry.strip()
    root = permalink_root(entry)
    if root is not None:
        return root
    conv, sep, ts = entry.rpartition(":")
    if sep and _CONV.fullmatch(conv) and _TS.fullmatch(ts):
        return conv, normalize_ts(ts)
    return None


def canonical_id(entry: str) -> str | None:
    """The canonical thread id '<conversation>:<root ts>' of a thread id or permalink; None for anything else."""
    root = _entry_root(entry) if isinstance(entry, str) else None
    return None if root is None else f"{root[0]}:{root[1]}"


def _alias_roots(conn: sqlite3.Connection, root: tuple[str, str]) -> set[tuple[str, str]]:
    """The root itself plus its canonical id and every alias of that canonical id (merged threads)."""
    tid = f"{root[0]}:{root[1]}"
    canonical = conn.execute("SELECT canonical_id FROM thread_aliases WHERE alias_id = ?", (tid,)).fetchone()
    base = canonical["canonical_id"] if canonical else tid
    ids = {tid, base} | {r["alias_id"] for r in conn.execute(
        "SELECT alias_id FROM thread_aliases WHERE canonical_id = ?", (base,))}
    return {r for r in (_entry_root(i) for i in ids) if r is not None}


def _successful_reads(tool_calls: Sequence[Any], read_tools: Sequence[str]) -> set[tuple[str, str]]:
    wanted = {_base_name(t) for t in read_tools}
    done: set[tuple[str, str]] = set()
    for call in tool_calls:
        args = getattr(call, "args", None)
        if _base_name(getattr(call, "name", "")) not in wanted or getattr(call, "failed", False):
            continue
        if not isinstance(args, dict):
            continue
        channel = args.get("channel_id") or args.get("channel")
        ts = args.get("message_ts") or args.get("thread_ts") or args.get("ts")
        if isinstance(channel, str) and isinstance(ts, (str, int, float)):
            done.add((channel.strip(), normalize_ts(str(ts).strip())))
    return done


def _entries(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    return [e.strip() for e in data if isinstance(e, str) and e.strip()] if isinstance(data, list) else []


def _missing(conn: sqlite3.Connection, raw: str | None, done: set[tuple[str, str]]) -> list[str]:
    """Canonical ids of the entries no read covers. A stored entry that is no id or permalink (old data) is
    reported as 'unrecognised entry', never copied."""
    out: list[str] = []
    for entry in _entries(raw):
        root = _entry_root(entry)
        if root is None:
            name = "unrecognised entry"
        elif _alias_roots(conn, root) & done:
            continue
        else:
            name = f"{root[0]}:{root[1]}"
        if name not in out:
            out.append(name)
    return out


def unread_card_reads(conn: sqlite3.Connection, run_id: int, tool_calls: Sequence[Any], *,
                      read_tools: Sequence[str] = ("slack_read_thread",),
                      window: tuple[str, str] | None = None) -> list[tuple[int, list[str]]]:
    """(card id, canonical ids of its reads that no successful read call covers), cards with any.

    Cards are those of `run_id`, unless `window` (the run's started_at and ended_at, ISO) is given: then every
    card created inside the window counts, whatever its run_id or current status (a superseded or resolved card
    is still checked; `flag_unread_cards` only touches open ones).
    """
    done = _successful_reads(tool_calls, read_tools)
    if window is not None:
        rows = conn.execute("SELECT id, reads_json FROM cards WHERE created_at >= ? AND created_at <= ? ORDER BY id",
                            (window[0], window[1])).fetchall()
    else:
        rows = conn.execute("SELECT id, reads_json FROM cards WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
    out: list[tuple[int, list[str]]] = []
    for card in rows:
        missing = _missing(conn, card["reads_json"], done)
        if missing:
            out.append((card["id"], missing))
    return out


def unread_resolves(conn: sqlite3.Connection, tool_calls: Sequence[Any],
                    read_tools: Sequence[str] = ("slack_read_thread",)) -> list[str]:
    """Thread ids resolved by a successful comms_resolve call of the log without a successful read of that
    thread in the same log. Each id once, in call order."""
    done = _successful_reads(tool_calls, read_tools)
    out: list[str] = []
    for call in tool_calls:
        args = getattr(call, "args", None)
        if _base_name(getattr(call, "name", "")) != "comms_resolve" or getattr(call, "failed", False):
            continue
        raw = args.get("card_id") if isinstance(args, dict) else None
        try:
            card_id = int(raw)
        except (TypeError, ValueError):
            continue
        row = conn.execute("SELECT thread_id FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None or row["thread_id"] in out:
            continue
        root = _entry_root(row["thread_id"])
        if root is None or not (_alias_roots(conn, root) & done):
            out.append(row["thread_id"])
    return out


def flag_unread_cards(conn: sqlite3.Connection, findings: Sequence[tuple[int, list[str]]], run_id: int) -> None:
    """Keep each open card, but say on it that its reads were not verified (remark first, then a body line)."""
    _flag(conn, [(card_id, _NOT_VERIFIED.format(ids=", ".join(missing), run=run_id))
                 for card_id, missing in findings])


_NOT_CHECKED = "Not verified: check '{what}' had no matching tool call in run {run}"
_GH_PR_READ = re.compile(r"\s*gh\s+pr\s+(?:view|checks)\b[^;&|`$<>\n]*")
_WHAT_LIMIT = 60
_KIND_WORDS = (
    ("schema", re.compile(r"schema|change[\s_-]?set")),
    ("cdc", re.compile(r"cdc|connection|connector|source")),
    ("logs", re.compile(r"log|alert|error|\bprod|incident")),
    ("pr", re.compile(r"\bprs?\b|pull[\s_-]?request")))
_ID_TOKEN = re.compile(r"[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*|\b[0-9a-fA-F]{6,}\b")


def check_kind(what: str) -> str:
    """The call kind a claimed check needs: schema, cdc, logs, pr, or any."""
    low = what.lower()
    return next((kind for kind, pat in _KIND_WORDS if pat.search(low)), "any")


def _id_tokens(what: str) -> list[str]:
    return [t.lstrip("#").lower() for t in _ID_TOKEN.findall(what.replace("#", " ")) if t.strip("-_")]


def _call_kinds(call: Any, servers: set[str], profile="work") -> tuple[set[str], str]:
    """(kinds a successful allowed read call can verify, its stringified args); empty set when it counts for none."""
    from .investigate import check_call, investigation_server
    from .investigation_policy import policy

    if getattr(call, "failed", False):
        return set(), ""
    name = str(getattr(call, "name", "") or "")
    args = getattr(call, "args", None)
    text = json.dumps(args, default=str, sort_keys=True).lower()
    hit = investigation_server(name, profile)
    if hit is not None:
        server, tool = hit
        if re.sub(r"[^A-Za-z0-9_-]", "_", server) not in servers or check_call(server, tool, args, profile) is not None:
            return set(), ""
        entry = policy(profile)[0]['servers'][server]
        call = entry['call_tools'].get(tool)
        kind = call['refs'][args['ref']] if call else entry['kind']
        return {'any', kind}, text
    command = args.get("command") if isinstance(args, dict) else None
    if name == "Bash" and isinstance(command, str) and _GH_PR_READ.fullmatch(command):
        return {"any", "pr"}, text
    return set(), ""


def unverified_checks(conn: sqlite3.Connection, tool_calls: Sequence[Any], filters: Any,
                      servers: Sequence[str], window: tuple[str, str], *, profile="work") -> list[tuple[int, list[str]]]:
    """(card id, `what` of each claimed check) for cards created in `window` whose `checks_json` has a `result`
    entry that no successful read call of the right kind backs. Each claimed check consumes one call of its kind
    (schema and cdc: exact policy refs; logs: a policy log read; pr:
    `gh pr view|checks`; other: any allowed read); an id-like token in `what` must appear in that call's args.
    The text is cut to 60 characters and replaced by `(filtered)` when the never-store terms hit it."""
    from .filter import term_hit

    wanted = {re.sub(r"[^A-Za-z0-9_-]", "_", s) for s in servers}
    calls = [_call_kinds(c, wanted, profile) for c in tool_calls]
    claims: list[tuple[int, str, str, list[str]]] = []
    for row in conn.execute("SELECT id, checks_json FROM cards WHERE created_at >= ? AND created_at <= ? "
                            "AND checks_json IS NOT NULL ORDER BY id", window).fetchall():
        try:
            checks = json.loads(row["checks_json"])
        except (TypeError, ValueError):
            continue
        for c in checks if isinstance(checks, list) else []:
            if isinstance(c, dict) and c.get("result"):
                what = " ".join(str(c.get("what", "")).split())
                claims.append((int(row["id"]), what, check_kind(what), _id_tokens(what)))
    used: set[int] = set()
    bad: set[int] = set()
    order = sorted(range(len(claims)), key=lambda i: (claims[i][2] == "any", not claims[i][3], i))
    for i in order:
        _, _, kind, tokens = claims[i]
        pick = next((j for j, (kinds, text) in enumerate(calls)
                     if j not in used and kind in kinds and all(t in text for t in tokens)), None)
        if pick is None:
            bad.add(i)
        else:
            used.add(pick)
    out: dict[int, list[str]] = {}
    for i, (card_id, what, _, _) in enumerate(claims):
        if i in bad:
            out.setdefault(card_id, []).append(
                "(filtered)" if filters is not None and term_hit(what, filters) else what[:_WHAT_LIMIT])
    return sorted(out.items())


def flag_unverified_checks(conn: sqlite3.Connection, findings: Sequence[tuple[int, list[str]]],
                           run_id: int) -> None:
    _flag(conn, [(card_id, _NOT_CHECKED.format(what=what, run=run_id)) for card_id, whats in findings
                 for what in whats])


def _flag(conn: sqlite3.Connection, lines: Sequence[tuple[int, str]]) -> None:
    for card_id, line in lines:
        row = conn.execute("SELECT remark, body_md FROM cards WHERE id = ? AND status = 'open'",
                           (card_id,)).fetchone()
        if row is None:
            continue
        remark, body = row["remark"], row["body_md"]
        if remark and line in remark:
            continue
        conn.execute("UPDATE cards SET remark = ?, body_md = ? WHERE id = ?",
                     (f"{line}; {remark}" if remark else line,
                      f"{body.rstrip()}\n{line}" if body else line, card_id))
    conn.commit()
