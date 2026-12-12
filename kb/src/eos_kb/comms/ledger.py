"""Run ledger: one row per job attempt, and daily caps per harness."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .store import iso, utc_now

STATUSES = ("running", "ok", "partial", "failed", "violated", "timeout", "skipped_cap", "skipped_empty",
            "skipped_locked", "skipped_offline", "not_built", "source_unavailable")


def start_run(conn: sqlite3.Connection, job: str, harness: str | None, model: str | None, *,
              now: datetime | None = None, attempt: int = 1, status: str = "running",
              note: str | None = None) -> int:
    """Insert a ledger row and return its id (the comms run id)."""
    if status not in STATUSES:
        raise ValueError(f"unknown run status: {status}")
    with conn:
        cursor = conn.execute(
            "INSERT INTO runs(job, harness, model, started_at, status, attempt, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job, harness, model, iso(now or utc_now()), status, attempt, note),
        )
    return int(cursor.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, *, now: datetime | None = None,
               exit_code: int | None = None, tokens_in: int | None = None,
               tokens_out: int | None = None, note: str | None = None,
               agent_run_id: str | None = None, items_touched: int | None = None) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown run status: {status}")
    with conn:
        conn.execute(
            "UPDATE runs SET status = ?, ended_at = ?, exit = ?, tokens_in = ?, tokens_out = ?, "
            "note = COALESCE(?, note), agent_run_id = COALESCE(?, agent_run_id), "
            "items_touched = COALESCE(?, items_touched) WHERE id = ?",
            (status, iso(now or utc_now()), exit_code, tokens_in, tokens_out, note, agent_run_id,
             items_touched, run_id),
        )


def set_agent_run_id(conn: sqlite3.Connection, run_id: int, agent_run_id: str) -> None:
    with conn:
        conn.execute("UPDATE runs SET agent_run_id = ? WHERE id = ?", (agent_run_id, run_id))


def running_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every row still `running`, oldest first."""
    return conn.execute("SELECT * FROM runs WHERE status = 'running' ORDER BY id").fetchall()


def record_outcome(conn: sqlite3.Connection, job: str, status: str, *, harness: str | None = None,
                   now: datetime | None = None, attempt: int = 1, note: str | None = None) -> int:
    """One finished row for a run that never started an agent (skipped, not built)."""
    when = now or utc_now()
    run_id = start_run(conn, job, harness, None, now=when, attempt=attempt, note=note)
    finish_run(conn, run_id, status, now=when, note=note)
    return run_id


def mark_stale_running(conn: sqlite3.Connection, job: str, timeout_minutes: int, *,
                       now: datetime) -> int:
    """Fallback: mark `running` rows of this job older than its timeout as failed. Returns the count.

    The runner first closes rows whose job lock is free (the run is dead) at the start of any job.
    This covers a row whose lock is still held but that has outlived its timeout.
    """
    rows = conn.execute("SELECT id, started_at FROM runs WHERE job = ? AND status = 'running'",
                        (job,)).fetchall()
    limit = timedelta(minutes=timeout_minutes)
    stale = [r["id"] for r in rows if r["started_at"] and now - _parse(r["started_at"]) > limit]
    for run_id in stale:
        finish_run(conn, run_id, "failed", now=now, note="stale running row")
    return len(stale)


def _parse(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def runs_today(conn: sqlite3.Connection, agent: str, tz: str, now: datetime) -> int:
    """Attempts that used this agent on the current local date in tz.

    Skipped rows and runs whose source never connected (`source_unavailable`) do not count.
    """
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    rows = conn.execute(
        "SELECT started_at FROM runs WHERE harness = ? AND started_at IS NOT NULL "
        "AND COALESCE(status, '') NOT LIKE 'skipped%' "
        "AND COALESCE(status, '') NOT IN ('not_built', 'source_unavailable')",
        (agent,),
    ).fetchall()
    return sum(1 for row in rows if _parse(row[0]).astimezone(zone).date() == today)


def last_runs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The newest row of every job, ordered by job name."""
    return conn.execute(
        "SELECT r.* FROM runs r WHERE r.id = (SELECT MAX(id) FROM runs WHERE job = r.job) "
        "ORDER BY r.job"
    ).fetchall()
