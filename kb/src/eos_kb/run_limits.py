"""Limits inside a run that agent_start started. Stdlib and Python 3.9: the hook imports it.

The runner marks its agent with EOS_AGENT_RUN_DIR, so interactive terminals are never touched.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from eos_kb import launch_policy

# Only the end of a session log is read, so that the hook stays fast.
TAIL_BYTES = 1 << 20
HANDOFF_KEYS = '"state", "goal", "summary" (what is done), "decisions", "files", "next_step", "questions"'


def context_tokens(path, harness):
    """Input tokens of the last model call in a session log, 0 when they cannot be read."""
    try:
        with open(path, "rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - TAIL_BYTES))
            lines = log.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return 0
    for raw in reversed(lines):
        try:
            event = json.loads(raw)
            if harness == "codex":
                if event["payload"]["type"] == "token_count":
                    return int(event["payload"]["info"]["last_token_usage"]["input_tokens"])
            elif event["type"] == "assistant" and not event.get("isSidechain"):
                usage = event["message"]["usage"]
                keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                return sum(int(usage.get(k) or 0) for k in keys)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return 0


def _first_time(marker):
    try:
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    return True


def _count_call(run_dir, meta, policy):
    """One byte per tool call. The limit is for the task, so all its parts are added up."""
    with open(run_dir / "calls", "a") as out:
        out.write(".")
    task_type = meta.get("task_type")
    limit = policy["types"].get(task_type, {}).get("calls")
    if not limit:
        return
    total, part, parent = 0, run_dir, meta.get("parent_run_id")
    for _ in range(50):
        calls = part / "calls"
        total += calls.stat().st_size if calls.is_file() else 0
        if not parent:
            break
        part = run_dir.parent / parent
        parent = json.loads((part / "meta.json").read_text(encoding="utf-8")).get("parent_run_id")
    if total > limit and _first_time(run_dir / "over-calls"):
        launch_policy.log(
            check="calls",
            type=task_type,
            run_id=part.name,
            decision="over_limit",
            reason=f"{total} calls (limit {limit})",
        )


def _writes_handoff(data, handoff):
    """The two forms that stay open after the stop: the file tools, or one quoted heredoc."""
    tool, args = data.get("tool_name"), data.get("tool_input") or {}
    if tool in ("Write", "Edit", "Read"):
        return os.path.realpath(str(args.get("file_path"))) == os.path.realpath(handoff)
    found = re.fullmatch(
        r"\s*cat\s*>\s*(['\"]?)(.+?)\1\s*<<\s*'(\w+)'\n(.*?)\n\3\s*", str(args.get("command")), re.DOTALL
    )
    return bool(found) and found[2] == handoff and found[3] not in found[4].splitlines()


def check(data, harness, policy, run_dir):
    """(refusal or '', notice or '') for one tool call. Scheduled jobs are only counted and logged."""
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    _count_call(run_dir, meta, policy)
    if data.get("agent_id"):  # a subagent has its own context
        return "", ""
    used = context_tokens(data.get("transcript_path"), harness)
    soft, hard = policy["rollover_tokens"], policy.get("handoff_tokens", 0)
    enforce = policy["mode"] == "enforce" and not meta.get("job")
    handoff = str(run_dir / "handoff.json")
    record = {"harness": harness, "type": meta.get("task_type"), "run_id": run_dir.name}
    if hard > 0 and used >= hard:
        # The runner starts the next part when it finds "limit-stop", also if the handoff is the first call.
        if _first_time(run_dir / ("limit-stop" if enforce else "limit-stop.report")):
            decision = "refuse" if enforce else "would_refuse"
            launch_policy.log(check="handoff", decision=decision, reason=f"context {used} tokens", **record)
        if not enforce or _writes_handoff(data, handoff):
            return "", ""
        return (
            f"context is {used} tokens (limit {hard}). No more tool calls, except writing the handoff. "
            f"Write {handoff} now with {HANDOFF_KEYS}, with Write or with: cat > {handoff} <<'EOF' "
            '(JSON lines, then EOF). Set "state" to "continue" if work is left, then end your turn: '
            "the next part starts by itself."
        ), ""
    if soft > 0 and used >= soft and _first_time(run_dir / "limit-notice"):
        launch_policy.log(check="notice", decision="notice", reason=f"context {used} tokens", **record)
        if enforce:
            return "", (
                f"Launch policy: context is {used} tokens (limit {soft}). Finish the current step, then "
                f'write {handoff} with {HANDOFF_KEYS} and end your turn. Set "state" to "continue" if work is '
                "left: the next part then starts by itself."
            )
    return "", ""
