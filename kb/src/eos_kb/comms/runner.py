"""Run one comms job: code job or agent job, with caps, fallback, one retry and a post check."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Mapping

from eos_kb.paths import eos_root

from . import ledger
from .agent_log import find_post_violations, parse_log
from .config import SLICE1_AGENT_JOBS, CommsConfig, JobConfig
from .errors import CommsError
from .expiry import expire_text
from .launch import LaunchOutcome, LaunchRequest, Launcher, make_default_launcher
from .store import iso, store_path, utc_now

SLEEP_DRIFT_SECONDS = 120
OK_STATUSES = ("ok", "skipped_cap", "skipped_empty", "skipped_locked", "not_built", "dry")


class SystemClock:
    def wall(self) -> float:
        return time.time()

    def mono(self) -> float:
        return time.monotonic()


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
    """The self channel as configured, plus the ids of stored conversations that are the self channel."""
    own = cfg.self_channel.strip().lstrip("#")
    found = {cfg.self_channel, own}
    rows = conn.execute("SELECT id FROM conversations WHERE id = ? OR name = ?", (cfg.self_channel, own)).fetchall()
    found.update(str(row[0]) for row in rows)
    return found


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
        "sources": {n: {"watch": list(s.watch), "direct_messages": s.direct_messages, "mode": s.mode}
                    for n, s in cfg.sources.items()},
        "never_store": list(cfg.filters.never_store),
        "filter_terms": {k: list(v) for k, v in cfg.filters.terms.items()},
        "text_window_days": cfg.text_window_days, "now": iso(now),
        "delivery_timezone": cfg.delivery.timezone, **extra,
    }


def build_prompt(skill: str, context: dict[str, Any]) -> str:
    return f"{skill.rstrip()}\n\n## Run context\n\n```json\n{json.dumps(context, indent=2)}\n```\n"


def _extras(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
            environ: Mapping[str, str] | None, batch: tuple[str | None, list[str]] | None) -> dict[str, Any]:
    if job.name == "triage":
        return {"jev_hints": _jev_hints(conn, cfg, profile, environ)}
    if job.name == "light_check":
        return {"urgent_to_announce": _urgent(conn, cfg, now)}
    if job.name == "batch_notify" and batch is not None:
        return {"batch_text": batch[0], "card_ids": batch[1]}
    return {}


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


@dataclass
class _Attempt:
    status: str
    rate_limited: bool
    run_id: int


def _attempt(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, pick: Pick,
             number: int, now: datetime, launcher: Launcher, clock: Any, skill: str,
             extras: dict[str, Any]) -> _Attempt:
    run_id = ledger.start_run(conn, job.name, pick.agent, pick.model, now=now, attempt=number)
    prompt = build_prompt(skill, _context(profile, job, cfg, now, {"comms_run_id": run_id, **extras}))
    request = LaunchRequest(profile, job.name, f"comms-{job.name}", prompt, pick.agent, pick.model,
                            job.timeout_minutes * 60.0, run_id)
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
    status, notes = _status_of(outcome), []
    rate_limited = log.rate_limited and status != "ok"
    if rate_limited:
        notes.append("rate limited")
    violations = find_post_violations(log.tool_calls, job.post, allowed_targets(conn, cfg))
    if violations:
        status = "violated"
        notes.extend(violations)
    elif not log_ok:
        status = "failed"
        notes.append("no agent log, post check impossible")
    elif status == "ok" and wall - mono > SLEEP_DRIFT_SECONDS:
        status = "failed"
        notes.append("system slept during run")
    ledger.finish_run(conn, run_id, status, now=ended, exit_code=outcome.exit_code,
                      tokens_in=log.tokens_in, tokens_out=log.tokens_out,
                      note="; ".join(notes) or None, agent_run_id=outcome.agent_run_id)
    return _Attempt(status, rate_limited, run_id)


def _run_agent(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
               launcher: Launcher | None, clock: Any, environ: Mapping[str, str]) -> RunResult:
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
    extras = _extras(conn, cfg, job, profile, now, environ, batch)
    run = launcher or make_default_launcher(environ)
    before_id = _last_notification_id(conn)
    ledger.mark_stale_running(conn, job.name, job.timeout_minutes, now=now)
    first = _attempt(conn, cfg, job, profile, pick, 1, now, run, clock, skill, extras)
    result = RunResult(job.name, first.status, run_ids=[first.run_id])
    last = first
    if first.rate_limited and first.status != "violated" and pick.which == "primary":
        retry = _fallback_pick(conn, cfg, job, now)
        if retry is not None:
            last = _attempt(conn, cfg, job, profile, retry, 2, now, run, clock, skill, extras)
            result.status = "violated" if "violated" in (first.status, last.status) else last.status
            result.run_ids.append(last.run_id)
    if result.status == "ok" and batch is not None:
        _record_batch(conn, cfg, batch, before_id, now)
    return result


def _run_code(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, now: datetime) -> RunResult:
    if job.name != "text_expiry":
        run_id = ledger.record_outcome(conn, job.name, "not_built", now=now, note="planned for slice 2")
        return RunResult(job.name, "not_built", "planned for slice 2", [run_id])
    run_id = ledger.start_run(conn, job.name, None, None, now=now)
    try:
        count = expire_text(conn, now=now, window_days=cfg.text_window_days)
    except Exception as exc:  # noqa: BLE001
        ledger.finish_run(conn, run_id, "failed", now=now, note=str(exc))
        return RunResult(job.name, "failed", str(exc), [run_id])
    ledger.finish_run(conn, run_id, "ok", now=now, exit_code=0, items_touched=count)
    return RunResult(job.name, "ok", f"expired text on {count} threads", [run_id])


def _plan(conn: sqlite3.Connection, cfg: CommsConfig, job: JobConfig, profile: str, now: datetime,
          environ: Mapping[str, str]) -> RunResult:
    from eos_kb.remote_agents import _build_agent_command

    plan: dict[str, Any] = {"job": job.name, "dry": True}
    if job.runner == "code" or job.name not in SLICE1_AGENT_JOBS:
        built = job.name == "text_expiry"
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
    command, _, _ = _build_agent_command(profile=profile, agent=pick.agent, name=f"comms-{job.name}",
                                         session_id="dry-run", prompt=short, model=pick.model,
                                         skip_git_repo_check=(pick.agent == "codex"))
    plan.update(status="would_run", harness=pick.which, agent=pick.agent, model=pick.model, command=command)
    if job.name in ("sync", "light_check"):
        plan["conversations"] = {n: {"watch": list(s.watch), "direct_messages": s.direct_messages,
                                     "mode": s.mode} for n, s in cfg.sources.items()}
    if batch is not None:
        plan["batch_text"], plan["card_ids"] = batch
    return RunResult(job.name, "dry", plan=plan)


def run_job(profile: str, job_name: str, *, cfg: CommsConfig, conn: sqlite3.Connection, dry: bool = False,
            now: datetime | None = None, launcher: Launcher | None = None, clock: Any = None,
            environ: Mapping[str, str] | None = None) -> RunResult:
    env = os.environ if environ is None else environ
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
            return _run_code(conn, cfg, job, when)
        if job_name not in SLICE1_AGENT_JOBS:
            run_id = ledger.record_outcome(conn, job_name, "not_built", now=when, note="planned for slice 2")
            return RunResult(job_name, "not_built", "planned for slice 2", [run_id])
        return _run_agent(conn, cfg, job, profile, when, launcher, clock or SystemClock(), env)
