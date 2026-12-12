"""Small argument checks shared by the comms tools. Every failure names the field."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator, Mapping, Sequence

from .config import CommsConfig, load_config
from .errors import CommsError
from .store import open_store, utc_now
from .thread_identity import unknown_thread_error


def text_arg(value: object, key: str, *, required: bool = True) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise CommsError(f"{key} must be a non-empty string", key)
    return value


def int_arg(value: object, key: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CommsError(f"{key} must be an integer", key)
    if value < minimum or (maximum is not None and value > maximum):
        raise CommsError(f"{key} is out of range", key)
    return value


def bool_arg(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise CommsError(f"{key} must be true or false", key)
    return value


def choice_arg(value: object, key: str, allowed: Sequence[str], *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise CommsError(f"{key} must be one of: {', '.join(allowed)}", key)
    return value


def list_arg(value: object, key: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in value):
        raise CommsError(f"{key} must be a list of ids", key)
    return [str(v) for v in value]


@contextmanager
def store(profile: str, environ: Mapping[str, str] | None, conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
    if conn is not None:
        yield conn
        return
    opened = open_store(profile, environ)
    try:
        yield opened
    finally:
        opened.close()


def config(profile: str, environ: Mapping[str, str] | None) -> CommsConfig:
    return load_config(profile, environ=environ)


def moment(now: datetime | None) -> datetime:
    return now or utc_now()


def thread_row(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    if row is None:
        raise unknown_thread_error(conn, thread_id)
    return dict(row)
