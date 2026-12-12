"""Run-context helpers: open threads a sync re-reads, and whether the `gh` read-only check can run."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping

from .config import CommsConfig
from .store import iso

GH_TIMEOUT_SECONDS = 5.0
GhCheck = Callable[[Mapping[str, str]], bool]


def gh_available(environ: Mapping[str, str]) -> bool:
    """True when `gh` is on PATH and `gh auth status` succeeds. Any error counts as not available."""
    try:
        path = environ.get("PATH") if "PATH" in environ else None
        exe = shutil.which("gh", path=path)
        if exe is None:
            return False
        done = subprocess.run([exe, "auth", "status"], env=dict(environ), capture_output=True,
                              timeout=GH_TIMEOUT_SECONDS, check=False)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def pr_check_context(environ: Mapping[str, str], check: GhCheck | None = None) -> dict[str, Any]:
    try:
        available = bool((check or gh_available)(environ))
    except Exception:  # noqa: BLE001 - a failing probe means gh is not usable
        available = False
    return {"tool": "gh", "available": available}


def open_threads_to_reread(conn: sqlite3.Connection, cfg: CommsConfig, now: datetime) -> list[dict[str, Any]]:
    """Open or waiting threads whose replies a sync should read again, least recently read first."""
    cutoff = iso(now - timedelta(days=cfg.sync.reread_max_age_days))
    rows = conn.execute(
        "SELECT t.id, t.conversation_id, t.root_ts, t.state, t.lane, t.owner, t.permalink FROM threads t "
        "LEFT JOIN conversations c ON c.id = t.conversation_id "
        "WHERE t.state IN ('open_ask', 'waiting_on_other') AND t.resolved_at IS NULL "
        "AND COALESCE(c.watch_state, '') != 'excluded' "
        "AND (t.last_activity_at IS NULL OR t.last_activity_at >= ?) "
        "ORDER BY t.last_read_at IS NOT NULL, t.last_read_at, COALESCE(t.last_activity_at, ''), t.id LIMIT ?",
        (cutoff, cfg.sync.reread_max_threads)).fetchall()
    return [{key: row[key] for key in ("id", "conversation_id", "root_ts", "state", "lane", "owner", "permalink")}
            for row in rows]


def reread_context(conn: sqlite3.Connection, cfg: CommsConfig, now: datetime) -> dict[str, Any]:
    return {"open_threads_to_reread": open_threads_to_reread(conn, cfg, now),
            "reread_limits": {"max_threads": cfg.sync.reread_max_threads,
                              "max_age_days": cfg.sync.reread_max_age_days}}
