from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPORT = Path(__file__).resolve().parents[2] / "scripts" / "eos-launch-report"
NOW = dt.datetime.now(dt.timezone.utc)
STAMP = NOW.isoformat()
TODAY = NOW.date().isoformat()


def write(path: Path, *rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture
def home(tmp_path: Path) -> Path:
    usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "output_tokens": 2}
    spawn = {"type": "tool_use", "name": "Agent", "input": {}}
    message = {"id": "m1", "model": "claude-x", "usage": usage, "content": [spawn]}
    write(
        tmp_path / "claude/projects/p/s1.jsonl",
        {"type": "assistant", "timestamp": STAMP, "message": message},
        {"type": "assistant", "timestamp": STAMP, "message": message | {"content": []}},
    )
    window = {"window_minutes": 10080, "used_percent": 12.5}
    info = {"last_token_usage": {"input_tokens": 500, "cached_input_tokens": 100, "output_tokens": 3}}
    write(
        tmp_path / "codex/sessions/rollout-x.jsonl",
        {"type": "session_meta", "payload": {"id": "c1"}},
        {"type": "turn_context", "payload": {"model": "gpt-x"}},
        {
            "type": "event_msg",
            "timestamp": STAMP,
            "payload": {"type": "token_count", "info": info, "rate_limits": {"secondary": window}},
        },
    )
    run = tmp_path / "runs" / f"{NOW:%Y%m%d}-000000-a"
    write(run / "meta.json", {"run_id": run.name, "session_id": "s1", "model": "sonnet"})
    write(run / "handoff.json", {"state": "needs_input"})
    write(
        tmp_path / "launch.jsonl",
        {"ts": STAMP, "check": "agent_start", "decision": "refuse"},
        {"ts": STAMP, "check": "calls", "decision": "over_limit", "run_id": run.name},
    )
    claude = tmp_path / "claude-bin"
    claude.write_text("#!/bin/sh\necho 'Current week (all models): 34% used'\n")
    claude.chmod(0o755)
    return tmp_path


def report(home: Path, *args: str, claude: str = "claude-bin") -> str:
    env = os.environ | {"EOS_LAUNCH_LOG": str(home / "launch.jsonl"), "CLAUDE_BIN": str(home / claude)}
    dirs = [
        "--claude-dir",
        str(home / "claude"),
        "--codex-home",
        str(home / "codex"),
        "--runs-dir",
        str(home / "runs"),
        "--out",
        str(home / "usage.jsonl"),
    ]
    done = subprocess.run(
        [sys.executable, str(REPORT), *args, *dirs], env=env, capture_output=True, text=True, check=True
    )
    assert done.stderr == ""
    return done.stdout


def lines(home: Path) -> list[dict]:
    return [json.loads(line) for line in (home / "usage.jsonl").read_text().splitlines()]


def test_snapshot_writes_one_line_of_numbers_per_day(home: Path) -> None:
    report(home, "snapshot")
    report(home, "snapshot")
    (line,) = lines(home)
    assert line["day"] == TODAY
    assert (line["claude calls"], line["claude context tokens"], line["codex calls"]) == (1, 1010, 1)
    assert (line["claude launches without model"], line["agent runs"]) == (1, 1)
    assert (line["claude weekly percent"], line["codex weekly percent"]) == (34.0, 12.5)
    assert (home / "usage.jsonl").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("args", "claude"), [((), "missing"), (("--day", TODAY), "claude-bin")], ids=["no-cli", "a-given-day"]
)
def test_snapshot_leaves_the_claude_percent_out(home: Path, args: tuple, claude: str) -> None:
    report(home, "snapshot", *args, claude=claude)
    assert "claude weekly percent" not in lines(home)[0]


def test_week_text(home: Path) -> None:
    (home / "baseline.md").write_text("claude context per call: 2,000\n")
    text = report(home, "week", "--baseline", str(home / "baseline.md"))
    assert "Launches refused: 1, would refuse: 0" in text
    assert "claude context per call: 1,010 (baseline 2,000)" in text
    assert "Runs over the call limit: 1" in text
    assert "Runs that came back with a question: 1" in text
    assert f"sonnet  {NOW:%Y%m%d}-000000-a" in text
