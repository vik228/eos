"""Shared helpers for the comms tool tests. Synthetic ids and https://example.slack.com/ links only."""

from __future__ import annotations

import shutil
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from eos_kb.comms.store import open_store
from eos_kb.comms.tools import TOOL_FUNCTIONS

WORKTREE = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "comms" / "valid.yaml"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
PROFILE = "work"
CHANNEL = "C0TEST0001"
LINK = "https://example.slack.com/archives/C0TEST0001/p1"


@pytest.fixture
def env(tmp_path):
    profile_dir = tmp_path / "profiles" / PROFILE
    profile_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, profile_dir / "comms.yaml")
    return {"HOME": str(tmp_path / "home"), "EOS_ROOT": str(WORKTREE),
            "EOS_PROFILE_ROOT": str(tmp_path / "profiles"), "EOS_COMMS_STATE_ROOT": str(tmp_path / "state")}


@pytest.fixture
def conn(env):
    db = open_store(PROFILE, env)
    yield db
    db.close()


def card_defaults(conn, args):
    """Fill the card fields every card needs, so tests that are not about them stay short."""
    tid = args.get("thread_id")
    row = conn.execute("SELECT state, lane, title FROM threads WHERE id = ?", (tid,)).fetchone() if isinstance(tid, str) else None
    waiting = row is not None and (row["state"] == "waiting_on_other" or row["lane"] == "waiting")
    old = row["title"] if row is not None else None
    args.setdefault("title", old if old and ":" not in old else "Review the open change request")
    args.setdefault("action", "nothing now, waiting on Asha" if waiting else "Review the change request")
    args.setdefault("reads", [tid])
    return args


def call(env, conn, tool, /, now=NOW, **args):
    if tool == "comms_card_put":
        args = card_defaults(conn, args)
    return TOOL_FUNCTIONS[tool](PROFILE, environ=env, conn=conn, now=now, **args)


def seed_conversation(env, conn, cid=CHANNEL, name="team-a"):
    return call(env, conn, "comms_conversation_upsert", id=cid, source="chat", name=name, kind="channel")


def work_part(text="Can you review PR 42?"):
    return [{"text": text, "category": None}]


def ts_of(name):
    """A stable synthetic Slack ts for a test label such as "T1"."""
    return f"1765000000.{zlib.crc32(name.encode()) % 1_000_000:06d}"


def tid_of(name, channel=CHANNEL):
    """The canonical thread id (<conversation_id>:<root_ts>) for a test label."""
    return f"{channel}:{ts_of(name)}"


def seed_thread(env, conn, tid="T1", text="Can you review PR 42?", state="open_ask", now=NOW, **extra):
    """Save a thread. tid is a label ("T1") or a canonical id; the tool builds the id from the ts."""
    seed_conversation(env, conn)
    ts = tid.split(":", 1)[1] if ":" in tid else ts_of(tid)
    args = dict(conversation_id=CHANNEL, root_ts=ts, permalink=f"https://example.slack.com/archives/{CHANNEL}/p{ts.replace('.', '')}", parts=work_part(text),
                state=state, author="U0TEST0001", title=f"Thread {tid}")
    args.update(extra)
    return call(env, conn, "comms_thread_upsert", now=now, **args)
