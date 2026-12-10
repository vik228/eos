"""Shared helpers for the comms tool tests. Synthetic ids and https://example.slack.com/ links only."""

from __future__ import annotations

import shutil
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


def call(env, conn, tool, /, now=NOW, **args):
    return TOOL_FUNCTIONS[tool](PROFILE, environ=env, conn=conn, now=now, **args)


def seed_conversation(env, conn, cid=CHANNEL, name="team-a"):
    return call(env, conn, "comms_conversation_upsert", id=cid, source="chat", name=name, kind="channel")


def work_part(text="Can you review PR 42?"):
    return [{"text": text, "category": None}]


def seed_thread(env, conn, tid="T1", text="Can you review PR 42?", state="open_ask", now=NOW, **extra):
    seed_conversation(env, conn)
    args = dict(id=tid, conversation_id=CHANNEL, root_ts="1.1", permalink=LINK + tid, parts=work_part(text),
                state=state, author="U0TEST0001", title=f"Thread {tid}")
    args.update(extra)
    return call(env, conn, "comms_thread_upsert", now=now, **args)
