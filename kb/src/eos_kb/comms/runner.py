"""Run one comms job: code job or agent job, with caps, fallback, one retry and a post check."""

from __future__ import annotations

import fcntl
import json
import os
import socket
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from eos_kb.paths import eos_root

from . import harness, ledger
from .agent_log import find_post_violations, parse_log
from .config import BUILT_AGENT_JOBS, BUILT_CODE_JOBS, CommsConfig, JobConfig
from .errors import CommsError
from .expiry import expire_text
from .launch import LaunchOutcome, LaunchRequest, Launcher, make_default_launcher
from .reread import GhCheck, pr_check_context, reread_context
from .run_checks import (find_file_writes, find_gh_violations, find_governance_violations,
                         find_guess_leaks, items_touched)
from .store import iso, store_path, utc_now

SLEEP_DRIFT_SECONDS = 120
# `partial` is not `ok` but is not a failure either: the run did its work on part of the watch list.
# `source_unavailable`: a tool the job requires never connected. No cap is used; the next slot retries.
OK_STATUSES = ("ok", "partial", "skipped_cap", "skipped_empty", "skipped_locked", "skipped_offline",
               "not_built", "dry", "source_unavailable")
# Any one reachable host means online. EOS_COMMS_CONNECTIVITY_HOSTS (host:port, comma separated) overrides.
CONNECTIVITY_HOSTS = ("api.anthropic.com:443", "slack.com:443", "chatgpt.com:443")
CONNECT_TIMEOUT_SECONDS = 5.0
PRE_BATCH_JOBS = ("sync", "triage", "card_research", "batch_notify")
# Agent jobs that read the case index start from a fresh one (code, no model).
REINDEX_BEFORE = ("triage", "card_research", "case_extract")
# Set in every agent job's environment, so `eos-comms autonomy grant|revoke` refuses to run there.
JOB_RUN_ENV = "EOS_COMMS_JOB_RUN"
# This many `source_unavailable` runs of one job in a row make the last one `failed`, so a config
# mistake or a connector that never connects shows up and counts against the cap.
SOURCE_UNAVAILABLE_LIMIT = 3
Online = Callable[[], bool]


class SystemClock:
    def wall(self) -> float:
        return time.time()

    def mono(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def default_online(environ: Mapping[str, str]) -> bool:
    """True when a TCP connection to any connectivity host succeeds."""
    raw = environ.get("EOS_COMMS_CONNECTIVITY_HOSTS")
    hosts = [h.strip() for h in raw.split(",") if h.strip()] if raw else list(CONNECTIVITY_HOSTS)
    for item in hosts:
        host, _, port = item.rpartition(":")
        try:
            sock = socket.create_connection((host, int(port)), timeout=CONNECT_TIMEOUT_SECONDS)
        except (OSError, ValueError):
            continue
        sock.close()
        return True
    return False


@dataclass
class RunResult:
    job: str
    status: str
    note: str | None = None
    run_ids: list[int] = field(default_factory=list)
    plan: dict[str, Any] | None = None

    @property
    def exit_code(self) -> int:
        return 0 if self.status in OK_STATUSES else 1


@dataclass(frozen=True)
class Pick:
    which: str
    agent: str
    model: str | None


def lock_path(conn: sqlite3.Connection, profile: str, job: str, environ: Mapping[str, str] | None) -> Path:
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row[2] if row and row[2] else ""
    base = Path(db_file) if db_file else store_path(profile, environ)
    return base.parent / f"comms-{job}.lock"


def servers_cache(conn: sqlite3.Connection, profile: str, environ: Mapping[str, str] | None) -> Path:
    """Where MCP server names seen in earlier runs are kept, next to the store."""
    return lock_path(conn, profile, "x", environ).parent / "comms-mcp-servers.json"


@contextmanager
def _job_lock(path: Path) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = path.open("a")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def _at_cap(conn: sqlite3.Connection, cfg: CommsConfig, agent: str, now: datetime) -> bool:
    cap = cfg.harness.daily_caps.get(agent)
    return cap is not None and ledger.runs_today(conn, agent, cfg.delivery.timezone, now) >= cap


def _spec(cfg: CommsConfig, which: str):
    return cfg.harness.primary if which == "primary" else cfg.harness.fallback


def _pick(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, now: datetime) -> Pick | None:
    """The harness for the first attempt, or None when it is at its cap and no fallback may run."""
    spec = _spec(cfg, job.harness)
    if spec is None:
        return None
    if not _at_cap(conn, cfg, spec.agent, now):
        return Pick(job.harness, spec.agent, cfg.harness.model_for(job.harness, job.size))
    return _fallback_pick(conn, cfg, job, now) if job.harness == "primary" else None


def _fallback_pick(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, now: datetime) -> Pick | None:
    spec = cfg.harness.fallback
    if not job.fallback or spec is None or _at_cap(conn, cfg, spec.agent, now):
        return None
    return Pick("fallback", spec.agent, cfg.harness.model_for("fallback", job.size))


def _skill_text(job: JobConfig, environ: Mapping[str, str]) -> str:
    root = Path(environ["EOS_ROOT"]).expanduser() if environ.get("EOS_ROOT") else eos_root()
    path = root / "configs" / "comms" / "skills" / str(job.skill) / "SKILL.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CommsError(f"skill: cannot read {path}: {exc.strerror}", f"jobs.{job.name}.skill") from exc


def _jev_hints(conn: sqlite3.Connection, cfg: CommsConfig, profile: str,
               environ: Mapping[str, str] | None) -> dict[str, str]:
    from . import jev_gate

    rows = conn.execute(
        "SELECT t.id AS id, t.text AS text, c.source AS source FROM threads t "
        "LEFT JOIN conversations c ON c.id = t.conversation_id "
        "WHERE t.lane IS NULL AND t.text IS NOT NULL").fetchall()
    threads = [{"id": r["id"], "text": r["text"], "source": r["source"]} for r in rows]
    try:
        return dict(jev_gate.triage_first_pass(cfg, profile, threads, environ))
    except Exception:  # noqa: BLE001 - hints are optional; never block the run on them
        return {}


def allowed_targets(conn: sqlite3.Connection, cfg: CommsConfig) -> set[str]:
    """Post targets come only from trusted config: the self channel id, without a leading '#'.

    Stored rows are agent-writable and are never consulted here.
    """
    return {cfg.self_channel.strip().lstrip("#")}


def _urgent(conn: sqlite3.Connection, cfg: CommsConfig, now: datetime) -> list[dict[str, str]]:
    from .notify import urgent_messages

    return [{"thread_id": thread_id, "text": text} for thread_id, text in urgent_messages(conn, cfg, now=now)]


def _batch(conn: sqlite3.Connection, cfg: CommsConfig, now: datetime) -> tuple[str | None, list[str]]:
    from .notify import batch_message

    return batch_message(conn, cfg, now=now)


def _context(profile: str, job: JobConfig, cfg: CommsConfig, now: datetime,
             extra: dict[str, Any]) -> dict[str, Any]:
    return {
        "profile": profile, "job": job.name, "self_channel": cfg.self_channel,
        "post": job.post, "kb_write": job.kb_write,
        "sources": {n: s.as_context() for n, s in cfg.sources.items()},
        "required_tools": cfg.required_tools(job), "first_read_days": cfg.sync.first_read_days,
        "never_store": list(cfg.filters.never_store),
        "filter_terms": {k: list(v) for k, v in cfg.filters.terms.items()},
        "text_window_days": cfg.text_window_days, "now": iso(now),
        "delivery_timezone": cfg.delivery.timezone, **extra,
    }


def build_prompt(skill: str, context: dict[str, Any]) -> str:
    return f"{skill.rstrip()}\n\n## Run context\n\n```json\n{json.dumps(context, indent=2)}\n```\n"


def _extras(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
            environ: Mapping[str, str] | None, batch: tuple[str | None, list[str]] | None,
            gh_check: GhCheck | None = None) -> dict[str, Any]:
    if job.name == "sync":
        return reread_context(conn, cfg, now)
    if job.name == "card_research":
        return {"pr_check": pr_check_context(os.environ if environ is None else environ, gh_check),
                "read_limits": {"max_threads": cfg.card.read_max_threads,
                                "max_messages": cfg.card.read_max_messages}}
    if job.name == "triage":
        return {"jev_hints": _jev_hints(conn, cfg, profile, environ)}
    if job.name == "case_extract":
        return _case_extract_extras(conn, cfg)
    if job.name == "light_check":
        return {"urgent_to_announce": _urgent(conn, cfg, now), **reread_context(conn, cfg, now)}
    if job.name == "batch_notify" and batch is not None:
        return {"batch_text": batch[0], "card_ids": batch[1]}
    return {}


def _case_extract_extras(conn: sqlite3.Connection, cfg: CommsConfig) -> dict[str, Any]:
    """What case_extract needs beyond the common context. Threads and cases are read through the tools."""
    row = conn.execute("SELECT started_at FROM runs WHERE job = 'case_extract' AND status IN ('ok', 'partial') "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    return {"since": row["started_at"] if row else None, "window_days": cfg.text_window_days}


def refresh_case_index(conn: sqlite3.Connection, profile: str, environ: Mapping[str, str] | None,
                       now: datetime) -> tuple[str | None, str | None]:
    """Rebuild the case index from the profile's KB. Returns (note, None) on failure, else (None, summary).

    A missing KB root is a note, not an error, and the index is left as it was.
    """
    from . import kb_root, reindex

    try:
        root = kb_root.knowledge_root(profile, environ)
        if not root.is_dir():
            return f"case index not refreshed: KB root {root} does not exist", None
        report = reindex.reindex(conn, root, now=now)
    except Exception as exc:  # noqa: BLE001 - a stale index never blocks a job
        return f"case index not refreshed: {exc}", None
    return None, (f"indexed {report.cases} cases, {report.subdecisions} sub-decisions"
                  + (f", {report.errors} files with errors" if report.errors else ""))


def _status_of(outcome: LaunchOutcome) -> str:
    if outcome.timed_out:
        return "timeout"
    return "ok" if outcome.exit_code == 0 else "failed"


def _last_notification_id(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM notifications").fetchone()[0])


def _record_batch(conn: sqlite3.Connection, cfg: CommsConfig, batch: tuple[str | None, list[str]],
                  before_id: int, now: datetime) -> None:
    from .notify import record_notification

    text, card_ids = batch
    if text is None:
        return
    seen = conn.execute("SELECT 1 FROM notifications WHERE kind = 'batch' AND id > ?",
                        (before_id,)).fetchone()
    if not seen:  # the skill may already have recorded it through comms_notification_record
        record_notification(conn, "batch", card_ids, cfg.self_channel, text, now=now)


def sync_coverage(conn: sqlite3.Connection, cfg: CommsConfig, run_id: int, started: datetime) -> str | None:
    """None when the run read every watched conversation, else what it skipped and why.

    A conversation counts as read when its cursor was saved during this run. Reasons come from
    `comms_sync_skip` rows for this run id.
    """
    watch = [entry for source in cfg.sources.values() for entry in source.watch]
    if not watch:
        return None
    read = {row[0] for row in conn.execute("SELECT id FROM conversations WHERE last_synced_at >= ?",
                                           (iso(started),))}
    reasons = {row[0]: row[1] for row in conn.execute(
        "SELECT conversation_id, reason FROM sync_skips WHERE run_id = ? ORDER BY id", (run_id,))}
    missed = [entry for entry in watch if entry.id not in read]
    if not missed:
        return None
    parts = [f"{e.id}{f' ({e.name})' if e.name else ''}: {reasons.get(e.id, 'not read, no reason given')}"
             for e in missed]
    return f"read {len(watch) - len(missed)} of {len(watch)} watched; skipped " + "; ".join(parts)


def _unavailable_streak(conn: sqlite3.Connection, job: str, run_id: int) -> int:
    """How many of this job's latest finished runs before `run_id` were `source_unavailable`, in a row.

    Skipped rows (offline, locked, cap) launched nothing, so they neither count nor break the streak.
    """
    streak = 0
    for row in conn.execute("SELECT status FROM runs WHERE job = ? AND id < ? AND status != 'running' "
                            "AND status NOT LIKE 'skipped%' "
                            "ORDER BY id DESC LIMIT ?", (job, run_id, SOURCE_UNAVAILABLE_LIMIT)):
        if row[0] != "source_unavailable":
            break
        streak += 1
    return streak


@dataclass
class _Attempt:
    status: str
    rate_limited: bool
    run_id: int


def _attempt(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, pick: Pick,
             number: int, now: datetime, launcher: Launcher, clock: Any, skill: str,
             extras: dict[str, Any], cache: Path, pre_notes: tuple[str, ...] = ()) -> _Attempt:
    run_id = ledger.start_run(conn, job.name, pick.agent, pick.model, now=now, attempt=number)
    prompt = build_prompt(skill, _context(profile, job, cfg, now, {"comms_run_id": run_id, **extras}))
    args, env = harness.launch_options(pick.agent, job.mcp_servers, cache,
                                       wait_seconds=cfg.harness.mcp_startup_wait_seconds)
    env = {**env, JOB_RUN_ENV: "1"}
    request = LaunchRequest(profile, job.name, f"comms-{job.name}", prompt, pick.agent, pick.model,
                            job.timeout_minutes * 60.0, run_id, tuple(args), env)
    wall0, mono0 = clock.wall(), clock.mono()
    try:
        outcome = launcher(request)
    except Exception as exc:  # noqa: BLE001 - a launcher failure is a failed run, not a crash
        ledger.finish_run(conn, run_id, "failed", now=now, note=f"launch failed: {exc}")
        return _Attempt("failed", False, run_id)
    wall, mono = clock.wall() - wall0, clock.mono() - mono0
    ended = now + timedelta(seconds=max(wall, 0.0))
    log_ok = bool(outcome.log_path) and Path(outcome.log_path).is_file()
    log = parse_log(Path(outcome.log_path)) if log_ok else parse_log(Path("/nonexistent"))
    status, notes = _status_of(outcome), list(pre_notes)
    rate_limited = log.rate_limited and status != "ok"
    if rate_limited:
        notes.append("rate limited")
    run_dir = Path(outcome.log_path).parent if log_ok else None
    missing = harness.missing_tools(log, cfg.required_tools(job)) if log_ok else []
    source_servers = tuple(src.server for src in cfg.sources.values() if src.server)
    violations = find_post_violations(log.tool_calls, job.post, allowed_targets(conn, cfg),
                                      job_servers=job.mcp_servers, source_servers=source_servers)
    violations += find_file_writes(log.tool_calls, run_dir) if log_ok else []
    violations += find_governance_violations(log.tool_calls, job.kb_write)
    violations += find_gh_violations(log.tool_calls)
    violations += find_guess_leaks(conn, log.tool_calls)
    if violations:
        status = "violated"
        notes.extend(violations)
    elif not log_ok:
        status = "failed"
        notes.append("no agent log, post check impossible")
    elif missing and status == "ok":  # a failed or timed-out run stays a failure
        status = "source_unavailable"
        notes.append("required tool never connected: " + ", ".join(missing))
        if _unavailable_streak(conn, job.name, run_id) >= SOURCE_UNAVAILABLE_LIMIT - 1:
            status = "failed"
            notes.append(f"source unavailable {SOURCE_UNAVAILABLE_LIMIT} runs in a row")
    elif status == "ok" and wall - mono > SLEEP_DRIFT_SECONDS:
        status = "failed"
        notes.append("system slept during run")
    if log.mcp_servers and not harness.remember_servers(cache, log.mcp_servers):
        notes.append("could not save the MCP server list")
    if status == "ok" and job.name == "sync":
        coverage = sync_coverage(conn, cfg, run_id, now)
        if coverage is not None:
            status = "partial"
            notes.append(coverage)
    ledger.finish_run(conn, run_id, status, now=ended, exit_code=outcome.exit_code,
                      tokens_in=log.tokens_in, tokens_out=log.tokens_out,
                      note="; ".join(notes) or None, agent_run_id=outcome.agent_run_id,
                      items_touched=items_touched(log.tool_calls))
    return _Attempt(status, rate_limited, run_id)


def _run_agent(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
               launcher: Launcher | None, clock: Any, environ: Mapping[str, str], online: Online,
               gh_check: GhCheck | None = None) -> RunResult:
    if not online():
        # Not a failure: no harness is chosen, no cap is used and nothing is retried.
        run_id = ledger.record_outcome(conn, job.name, "skipped_offline", now=now, note="no network connection")
        return RunResult(job.name, "skipped_offline", "no network connection", [run_id])
    batch = _batch(conn, cfg, now) if job.name == "batch_notify" else None
    if batch is not None and batch[0] is None:
        run_id = ledger.record_outcome(conn, job.name, "skipped_empty", now=now, note="empty batch")
        return RunResult(job.name, "skipped_empty", "empty batch", [run_id])
    pick = _pick(conn, cfg, job, now)
    if pick is None:
        run_id = ledger.record_outcome(conn, job.name, "skipped_cap", now=now,
                                       note="harness at daily cap, no fallback available")
        return RunResult(job.name, "skipped_cap", "harness at daily cap", [run_id])
    skill = _skill_text(job, environ)
    extras = _extras(conn, cfg, job, profile, now, environ, batch, gh_check)
    run = launcher or make_default_launcher(environ)
    before_id = _last_notification_id(conn)
    ledger.mark_stale_running(conn, job.name, job.timeout_minutes, now=now)
    cache = servers_cache(conn, profile, environ)
    pre_notes: tuple[str, ...] = ()
    if job.name in REINDEX_BEFORE:
        failure, _summary = refresh_case_index(conn, profile, environ, now)
        pre_notes = (failure,) if failure else ()
    first = _attempt(conn, cfg, job, profile, pick, 1, now, run, clock, skill, extras, cache, pre_notes)
    result = RunResult(job.name, first.status, run_ids=[first.run_id])
    last = first
    if first.rate_limited and first.status != "violated" and pick.which == "primary":
        retry = _fallback_pick(conn, cfg, job, now)
        if retry is not None:
            last = _attempt(conn, cfg, job, profile, retry, 2, now, run, clock, skill, extras, cache,
                            pre_notes)
            result.status = "violated" if "violated" in (first.status, last.status) else last.status
            result.run_ids.append(last.run_id)
    if result.status == "ok" and batch is not None:
        _record_batch(conn, cfg, batch, before_id, now)
    return result


def _run_text_expiry(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, now: datetime) -> RunResult:
    run_id = ledger.start_run(conn, job.name, None, None, now=now)
    try:
        count = expire_text(conn, now=now, window_days=cfg.text_window_days)
    except Exception as exc:  # noqa: BLE001
        ledger.finish_run(conn, run_id, "failed", now=now, note=str(exc))
        return RunResult(job.name, "failed", str(exc), [run_id])
    ledger.finish_run(conn, run_id, "ok", now=now, exit_code=0, items_touched=count)
    return RunResult(job.name, "ok", f"expired text on {count} threads", [run_id])


def _run_sitting_prep(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
                      environ: Mapping[str, str]) -> RunResult:
    """Reindex the case library, then prepare the sitting. A missing KB or a reindex error is a note."""
    from . import sitting

    run_id = ledger.start_run(conn, job.name, None, None, now=now)
    failure, summary = refresh_case_index(conn, profile, environ, now)
    try:
        report = sitting.prepare(conn, cfg, now)
    except Exception as exc:  # noqa: BLE001
        note = "; ".join(filter(None, [failure, f"sitting prepare failed: {exc}"]))
        ledger.finish_run(conn, run_id, "failed", now=now, note=note)
        return RunResult(job.name, "failed", note, [run_id])
    note = "; ".join(filter(None, [failure or summary,
                                   f"expired {report.expired}, resolved {report.resolved}, "
                                   f"enqueued {report.enqueued}, sitting items {report.assigned}"]))
    ledger.finish_run(conn, run_id, "ok", now=now, exit_code=0, note=note, items_touched=report.items_touched)
    return RunResult(job.name, "ok", note, [run_id])


def _run_code(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, now: datetime,
              profile: str = "", environ: Mapping[str, str] | None = None) -> RunResult:
    if job.name == "text_expiry":
        return _run_text_expiry(conn, cfg, job, now)
    if job.name == "sitting_prep":
        return _run_sitting_prep(conn, cfg, job, profile, now, os.environ if environ is None else environ)
    run_id = ledger.record_outcome(conn, job.name, "not_built", now=now, note="not built yet")
    return RunResult(job.name, "not_built", "not built yet", [run_id])


def _plan(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
          environ: Mapping[str, str]) -> RunResult:
    from eos_kb.remote_agents import _build_agent_command

    plan: dict[str, Any] = {"job": job.name, "dry": True}
    if job.runner == "code" or job.name not in BUILT_AGENT_JOBS:
        built = job.name in BUILT_CODE_JOBS
        plan["status"] = "would_run" if built else "not_built"
        return RunResult(job.name, "dry" if built else "not_built", plan=plan)
    batch = _batch(conn, cfg, now) if job.name == "batch_notify" else None
    if batch is not None and batch[0] is None:
        plan["status"] = "skipped_empty"
        return RunResult(job.name, "skipped_empty", plan=plan)
    pick = _pick(conn, cfg, job, now)
    if pick is None:
        plan["status"] = "skipped_cap"
        return RunResult(job.name, "skipped_cap", plan=plan)
    prompt = build_prompt(_skill_text(job, environ), _context(profile, job, cfg, now, {"comms_run_id": 0}))
    short = f"<prompt: {len(prompt)} characters, skill {job.skill}>"
    args, env = harness.launch_options(pick.agent, job.mcp_servers, servers_cache(conn, profile, environ),
                                       wait_seconds=cfg.harness.mcp_startup_wait_seconds)
    command, _, _ = _build_agent_command(profile=profile, agent=pick.agent, name=f"comms-{job.name}",
                                         session_id="dry-run", prompt=short, model=pick.model,
                                         skip_git_repo_check=(pick.agent == "codex"), extra_args=args)
    plan.update(status="would_run", harness=pick.which, agent=pick.agent, model=pick.model, command=command,
                env={**env, JOB_RUN_ENV: "1"}, required_tools=cfg.required_tools(job))
    if job.name in ("sync", "light_check"):
        plan["conversations"] = {n: s.as_context() for n, s in cfg.sources.items()}
    if batch is not None:
        plan["batch_text"], plan["card_ids"] = batch
    return RunResult(job.name, "dry", plan=plan)


def pending_offline_batch(conn: sqlite3.Connection, cfg: CommsConfig, now: datetime) -> bool:
    """True when the newest batch_notify row was skipped offline less than the catch-up window ago."""
    row = conn.execute("SELECT status, started_at FROM runs WHERE job = 'batch_notify' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    if row is None or row["status"] != "skipped_offline" or not row["started_at"]:
        return False
    started = datetime.strptime(row["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return now - started < timedelta(hours=cfg.delivery.offline_catch_up_hours)


def _catch_up_batch(conn: sqlite3.Connection, cfg: CommsConfig, profile: str, now: datetime,
                    launcher: Launcher | None, clock: Any, environ: Mapping[str, str],
                    online: Online) -> RunResult | None:
    """Send a batch skipped offline on the next online check. An older one folds into the next batch."""
    job = cfg.jobs.get("batch_notify")
    if job is None or job.runner != "agent" or not pending_offline_batch(conn, cfg, now) or not online():
        return None
    with _job_lock(lock_path(conn, profile, job.name, environ)) as acquired:
        if not acquired or not pending_offline_batch(conn, cfg, now):  # another job may have sent it
            return None
        return _run_agent(conn, cfg, job, profile, now, launcher, clock, environ, lambda: True)


def run_job(profile: str, job_name: str, *, cfg: CommsConfig, conn: sqlite3.Connection, dry: bool = False,
            now: datetime | None = None, launcher: Launcher | None = None, clock: Any = None,
            environ: Mapping[str, str] | None = None, online: Online | None = None,
            catch_up: bool = True, gh_check: GhCheck | None = None) -> RunResult:
    env = os.environ if environ is None else environ
    check = online or (lambda: default_online(env))
    job = cfg.jobs.get(job_name)
    if job is None:
        raise CommsError(f"jobs.{job_name}: job is not in the config", f"jobs.{job_name}")
    when = now or utc_now()
    if dry:
        return _plan(conn, cfg, job, profile, when, env)
    with _job_lock(lock_path(conn, profile, job_name, env)) as acquired:
        if not acquired:
            run_id = ledger.record_outcome(conn, job_name, "skipped_locked", now=when, note="job is running")
            return RunResult(job_name, "skipped_locked", "job is already running", [run_id])
        if job.runner == "code":
            return _run_code(conn, cfg, job, when, profile, env)
        if job_name not in BUILT_AGENT_JOBS:
            run_id = ledger.record_outcome(conn, job_name, "not_built", now=when, note="not built yet")
            return RunResult(job_name, "not_built", "not built yet", [run_id])
        result = _run_agent(conn, cfg, job, profile, when, launcher, clock or SystemClock(), env, check,
                            gh_check)
    if catch_up and job_name != "batch_notify" and result.status not in ("skipped_offline", "violated"):
        late = _catch_up_batch(conn, cfg, profile, now or utc_now(), launcher, clock or SystemClock(), env, check)
        if late is not None:
            result.note = "; ".join(filter(None, [result.note, f"late batch: {late.status}"]))
            result.run_ids.extend(late.run_ids)
    return result


def _next_batch_time(cfg: CommsConfig, started: datetime) -> datetime | None:
    """The first batch time at or after `started`, if it is within the next hour."""
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(cfg.delivery.timezone)
    local = started.astimezone(zone)
    for day in (local.date(), local.date() + timedelta(days=1)):
        for item in sorted(cfg.delivery.batch_times):
            hour, minute = (int(part) for part in item.split(":"))
            moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            if moment >= local:
                return moment if moment - local <= timedelta(hours=1) else None
    return None


def run_pre_batch(profile: str, *, cfg: CommsConfig, conn: sqlite3.Connection, now: datetime | None = None,
                  launcher: Launcher | None = None, clock: Any = None, environ: Mapping[str, str] | None = None,
                  online: Online | None = None) -> list[RunResult]:
    """Run sync, triage and card_research in order, then batch_notify at the batch time.

    Each step keeps its own lock and ledger row. A violation stops the sequence. A partial or
    failed step does not: the batch still goes out with what is stored.
    """
    env = os.environ if environ is None else environ
    timer = clock or SystemClock()
    started, wall0 = now or utc_now(), timer.wall()
    target = _next_batch_time(cfg, started)
    results: list[RunResult] = []
    with _job_lock(lock_path(conn, profile, "pre_batch", env)) as acquired:
        if not acquired:
            return [RunResult("pre_batch", "skipped_locked", "sequence is already running")]
        for name in PRE_BATCH_JOBS:
            if name not in cfg.jobs:
                continue
            if name == "batch_notify" and target is not None:
                remaining = (target - started).total_seconds() - (timer.wall() - wall0)
                if remaining > 0:
                    getattr(timer, "sleep", time.sleep)(remaining)
            try:
                result = run_job(profile, name, cfg=cfg, conn=conn, now=now, launcher=launcher, clock=timer,
                                 environ=env, online=online, catch_up=False)
            except Exception as exc:  # noqa: BLE001 - one broken step must not cost the batch
                note = f"step error: {exc}"
                result = RunResult(name, "failed", note,
                                   [ledger.record_outcome(conn, name, "failed", now=now or utc_now(), note=note)])
            results.append(result)
            if result.status == "violated":
                break
    return results
