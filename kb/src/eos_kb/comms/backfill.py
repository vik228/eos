"""eos-comms backfill: read older history of watched conversations through the sync job's agent and skill.

The incremental sync reads only what is after a conversation's cursor (or the last `sync.first_read_days` days
for a new one). A backfill reads further back, for conversations on the watch list, with its own context
(days, a message cap per conversation, the conversations). It never moves a live cursor: the agent is told not
to save one, the sync and light_check locks are held for the whole backfill so neither can move one meanwhile, and any cursor
that changed anyway is put back and the run is `violated`.

The default is a plan that does nothing. A real run needs `--yes`. It respects the daily cap, the runtime lock
and the per-job lock, and records ledger rows with job `backfill` (one per batch of conversations).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

from . import ledger, runner, runtime_lock
from .config import CommsConfig, JobConfig
from .errors import CommsError
from .launch import Launcher, make_default_launcher
from .store import iso, utc_now

JOB = "backfill"
MIN_DAYS, MAX_DAYS = 1, 90
DEFAULT_MAX_MESSAGES = 200
MAX_MESSAGES_LIMIT = 1000
CONVERSATIONS_PER_RUN = 5  # one agent run reads at most this many conversations
LOCK_WAIT_SECONDS = 30  # how long to wait for a busy job lock before skipping
LOCK_POLL_SECONDS = 1.0
LOCKED_JOBS = ("sync", "light_check")  # every other job that can move a cursor
SNAPSHOT_PREFIX = "backfill-snapshot-"
_SEVERITY = ("violated", "failed", "timeout", "source_unavailable", "partial", "ok")

RULES = """

## Backfill mode (overrides the steps above where they differ)

This run reads OLDER history, not new messages. The run context key `backfill` lists the conversations, `days`
(how far back to read) and `max_messages` (the most messages to read per conversation, newest first).
- Read only the conversations in `backfill.conversations`, back to `backfill.since`, ignoring their cursors.
- NEVER call `comms_cursor_put`. A backfill never moves a cursor; the runner restores any that moved and marks the run `violated`.
- Skip the re-read step (step 6). Everything else in the sync steps applies: upsert the conversation first, filter and tag parts, save threads with `comms_thread_upsert`, record unreadable conversations with `comms_sync_skip`.
- Save every thread you first save in this run with state `info`, unless someone is still clearly waiting on the user for it. Older history is context, not a queue of new work.
- Stop a conversation at `max_messages`. Report the number of threads touched per conversation.
"""


@dataclass(frozen=True)
class Plan:
    days: int
    since: str
    max_messages: int
    conversations: list[dict[str, str]]
    batches: list[list[dict[str, str]]]
    agents: dict[str, str] = field(default_factory=dict)  # agent -> "used/cap today"
    runs_available: int | None = None  # None: no cap applies
    notes: list[str] = field(default_factory=list)

    @property
    def estimated_runs(self) -> int:
        return len(self.batches)


def watched(cfg: CommsConfig) -> list[dict[str, str]]:
    """Every conversation on a source's watch list, as {id, name, source}."""
    out: list[dict[str, str]] = []
    for source in cfg.sources.values():
        for entry in source.watch:
            out.append({"id": entry.id, "name": entry.name or "", "source": source.name})
    return out


def backfill_job(cfg: CommsConfig) -> JobConfig:
    sync = cfg.jobs.get("sync")
    if sync is None or sync.runner != "agent" or not sync.skill:
        raise CommsError("backfill: needs an agent `sync` job in the config", "jobs.sync")
    return replace(sync, name=JOB)


def build_plan(cfg: CommsConfig, conn: sqlite3.Connection, *, days: int, conversations: list[str] | None = None,
               max_messages: int = DEFAULT_MAX_MESSAGES, now: datetime | None = None) -> Plan:
    when = now or utc_now()
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise CommsError(f"days: must be between {MIN_DAYS} and {MAX_DAYS}", "days")
    if not 1 <= max_messages <= MAX_MESSAGES_LIMIT:
        raise CommsError(f"max-messages: must be between 1 and {MAX_MESSAGES_LIMIT}", "max-messages")
    job = backfill_job(cfg)
    known = {c["id"]: c for c in watched(cfg)}
    wanted = list(dict.fromkeys(conversations)) if conversations else list(known)
    unknown = [c for c in wanted if c not in known]
    if unknown:
        raise CommsError(f"conversation: not on the watch list: {', '.join(unknown)}", "conversation")
    if not wanted:
        raise CommsError("backfill: the watch list is empty", "conversation")
    chosen = [known[c] for c in wanted]
    batches = [chosen[i:i + CONVERSATIONS_PER_RUN] for i in range(0, len(chosen), CONVERSATIONS_PER_RUN)]
    agents, available = _caps(conn, cfg, job, when)
    notes = []
    if days <= cfg.sync.first_read_days:
        notes.append(f"days {days} is not further back than sync.first_read_days {cfg.sync.first_read_days}")
    return Plan(days, iso(when - timedelta(days=days)), max_messages, chosen, batches, agents, available, notes)


def _caps(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, now: datetime) -> tuple[dict[str, str], int | None]:
    specs = [cfg.harness.primary] + ([cfg.harness.fallback] if cfg.harness.fallback and job.fallback else [])
    shown: dict[str, str] = {}
    available: int | None = 0
    for spec in specs:
        cap = cfg.harness.daily_caps.get(spec.agent)
        used = ledger.runs_today(conn, spec.agent, cfg.delivery.timezone, now)
        shown[spec.agent] = f"{used}/{cap}" if cap is not None else f"{used}/no cap"
        if cap is None:
            available = None
        elif available is not None:
            available += max(cap - used, 0)
    return shown, available


def render_plan(plan: Plan, *, dry: bool) -> str:
    lines = [f"backfill plan ({'dry run, nothing will run' if dry else 'will run'})",
             f"window: last {plan.days} days (since {plan.since})",
             f"max messages per conversation: {plan.max_messages}",
             f"conversations ({len(plan.conversations)}):"]
    lines += [f"  {c['id']} {c['name']}".rstrip() + f" [{c['source']}]" for c in plan.conversations]
    lines.append(f"estimated agent runs: {plan.estimated_runs} ({CONVERSATIONS_PER_RUN} conversations per run)")
    lines.append("daily cap used today: " + ", ".join(f"{a} {v}" for a, v in plan.agents.items()))
    if plan.runs_available is not None and plan.runs_available < plan.estimated_runs:
        lines.append(f"warning: only {plan.runs_available} runs fit under the daily caps; the rest are skipped")
    lines += [f"note: {n}" for n in plan.notes]
    if dry:
        lines.append("pass --yes to run it")
    return "\n".join(lines)


def _extras(cfg: CommsConfig, plan: Plan, batch: list[dict[str, str]]) -> dict[str, Any]:
    ids = {c["id"] for c in batch}
    sources = {}
    for name, source in cfg.sources.items():
        sources[name] = replace(source, watch=tuple(w for w in source.watch if w.id in ids),
                                direct_messages="none").as_context()
    return {"first_read_days": plan.days, "sources": sources, "sync_limits": cfg.sync.context(),
            "backfill": {"days": plan.days, "since": plan.since, "max_messages": plan.max_messages,
                         "conversations": batch}}


def _cursors(conn: sqlite3.Connection) -> dict[str, tuple[Any, Any]]:
    return {r["id"]: (r["cursor"], r["last_synced_at"])
            for r in conn.execute("SELECT id, cursor, last_synced_at FROM conversations")}


def _restore_cursors(conn: sqlite3.Connection, before: Mapping[str, Any]) -> list[str]:
    """Put every cursor back to its snapshot value; a conversation not in the snapshot goes back to NULL."""
    moved: list[str] = []
    with conn:
        for cid, now in _cursors(conn).items():
            was = tuple(before[cid]) if cid in before else (None, None)
            if was != now:
                moved.append(cid)
                conn.execute("UPDATE conversations SET cursor = ?, last_synced_at = ? WHERE id = ?", (*was, cid))
    return moved


def _snapshot_dir(conn: sqlite3.Connection, profile: str, env: Mapping[str, str]) -> Path:
    return runner.lock_path(conn, profile, JOB, env).parent


def _write_snapshot(directory: Path, before: Mapping[str, Any]) -> Path:
    """Ids and cursor values only, no text. Written before the agent launches so a dead run can be undone."""
    path = directory / f"{SNAPSHOT_PREFIX}{uuid.uuid4().hex}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({cid: list(v) for cid, v in before.items()}, handle)
    return path


def _recover_snapshots(conn: sqlite3.Connection, directory: Path) -> list[str]:
    """Undo what a dead backfill left: restore from each leftover snapshot, then delete it."""
    moved: list[str] = []
    for path in sorted(directory.glob(f"{SNAPSHOT_PREFIX}*.json")):
        try:
            before = json.loads(path.read_text())
        except (OSError, ValueError):
            path.unlink(missing_ok=True)  # unreadable: nothing to restore from
            continue
        moved += _restore_cursors(conn, before)
        path.unlink(missing_ok=True)
    return moved


def _note(conn: sqlite3.Connection, run_id: int, status: str, note: str) -> None:
    with conn:
        conn.execute("UPDATE runs SET status = ?, note = CASE WHEN note IS NULL OR note = '' THEN ? "
                     "ELSE note || '; ' || ? END WHERE id = ?", (status, note, note, run_id))


def _acquire(stack: ExitStack, path: Path, wait: float) -> bool:
    """Take a job lock, retrying briefly while it is busy."""
    deadline = time.monotonic() + wait
    while True:
        if stack.enter_context(runner._job_lock(path)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(LOCK_POLL_SECONDS)


def run_backfill(profile: str, *, cfg: CommsConfig, conn: sqlite3.Connection, plan: Plan,
                 launcher: Launcher | None = None, clock: Any = None, environ: Mapping[str, str] | None = None,
                 online: Any = None, now: datetime | Callable[[], datetime] | None = None) -> runner.RunResult:
    env = os.environ if environ is None else environ
    tick: Callable[[], datetime] = now if callable(now) else (lambda: now) if now else utc_now
    when = tick()
    job = backfill_job(cfg)
    with runtime_lock.shared(env) as free:
        if not free:
            rid = ledger.record_outcome(conn, JOB, "skipped_locked", now=when, note="runtime is being deployed")
            return runner.RunResult(JOB, "skipped_locked", "runtime is being deployed", [rid])
        with ExitStack() as stack:
            # Every job that can move a cursor is held for the whole backfill, so nothing but the agent can.
            for name in (JOB, *LOCKED_JOBS):
                if not _acquire(stack, runner.lock_path(conn, profile, name, env), LOCK_WAIT_SECONDS):
                    note = "backfill is running" if name == JOB else f"{name} is running"
                    rid = ledger.record_outcome(conn, JOB, "skipped_locked", now=when, note=note)
                    return runner.RunResult(JOB, "skipped_locked", note, [rid])
            runner.recover_dead_runs(conn, cfg, profile, env, JOB, when)
            _recover_snapshots(conn, _snapshot_dir(conn, profile, env))
            return _run_batches(profile, cfg, conn, job, plan, launcher or make_default_launcher(env),
                                clock or runner.SystemClock(), env,
                                online or (lambda: runner.default_online(env)), tick)


def _run_batches(profile: str, cfg: CommsConfig, conn: sqlite3.Connection, job: JobConfig, plan: Plan,
                 launcher: Launcher, clock: Any, env: Mapping[str, str], online: Any,
                 tick: Callable[[], datetime]) -> runner.RunResult:
    skill = runner._skill_text(job, env) + RULES
    cache = runner.servers_cache(conn, profile, env)
    directory = _snapshot_dir(conn, profile, env)
    statuses: list[str] = []
    run_ids: list[int] = []
    notes: list[str] = []
    for number, batch in enumerate(plan.batches, 1):
        now = tick()  # a fresh clock per batch: started_at and the daily-cap date
        if not online():
            run_ids.append(ledger.record_outcome(conn, JOB, "skipped_offline", now=now, note="no network connection"))
            statuses.append("skipped_offline")
            break
        pick = runner._pick(conn, cfg, job, now)
        if pick is None:
            run_ids.append(ledger.record_outcome(conn, JOB, "skipped_cap", now=now,
                                                 note="harness at daily cap, no fallback available"))
            statuses.append("skipped_cap")
            break
        before = _cursors(conn)
        snapshot = _write_snapshot(directory, before)
        attempt = runner._attempt(conn, cfg, job, profile, pick, 1, now, launcher, clock, skill,
                                  _extras(cfg, plan, batch), cache, (), env)
        run_ids.append(attempt.run_id)
        status = attempt.status
        moved = _restore_cursors(conn, before)
        snapshot.unlink(missing_ok=True)  # only a completed restore removes it; a crash leaves it for next time
        if moved:
            status = "violated"
            _note(conn, attempt.run_id, status, f"cursor moved and restored: {', '.join(moved)}")
        statuses.append(status)
        notes.append(f"batch {number}/{len(plan.batches)}: {status}")
        if status == "violated":
            break
    final = next((s for s in _SEVERITY if s in statuses), statuses[-1] if statuses else "skipped_empty")
    return runner.RunResult(JOB, final, "; ".join(notes) or None, run_ids)
