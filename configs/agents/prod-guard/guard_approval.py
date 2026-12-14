"""One-shot approvals bound to one exact tool call.

The hook records a pending entry holding the full tool call. The user approves
it by id with `eos-prod-guard-approve`, which recomputes the id from the stored
call, so the text shown is exactly the call that gets approved. An approval is
valid for one matching call within the TTL and every step is logged.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Mapping, Optional

TTL_SECONDS = 600
PENDING_MAX_AGE = 3600


def state_dir(env: Mapping[str, str]) -> Path:
    explicit = env.get("EOS_PROD_GUARD_STATE_DIR")
    if explicit:
        return Path(os.path.expanduser(explicit))
    base = env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "eos" / "prod-guard"


def action_id(tool_name: str, tool_input: object) -> str:
    payload = json.dumps({"tool_name": tool_name, "tool_input": tool_input},
                         sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _ensure(state: Path) -> None:
    (state / "pending").mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)


def _write_private(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
    os.replace(tmp, path)


def log_event(state: Path, event: str, **fields) -> None:
    _ensure(state)
    record = {"ts": round(time.time(), 3), "event": event, **fields}
    fd = os.open(state / "audit.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def record_pending(state: Path, tool_name: str, tool_input: object, reason: str,
                   now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    _ensure(state)
    for old in (state / "pending").glob("*.json"):
        try:
            if now - old.stat().st_mtime > PENDING_MAX_AGE:
                old.unlink()
        except OSError:
            pass
    aid = action_id(tool_name, tool_input)
    _write_private(state / "pending" / f"{aid}.json", {
        "action_id": aid, "tool_name": tool_name, "tool_input": tool_input,
        "reason": reason, "created_at": now,
    })
    log_event(state, "needs_approval", action_id=aid, tool_name=tool_name, reason=reason)
    return aid


def load_pending(state: Path, aid: str) -> dict:
    if not (len(aid) == 16 and all(c in "0123456789abcdef" for c in aid)):
        raise ValueError("an action id is 16 lowercase hex characters")
    path = state / "pending" / f"{aid}.json"
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"no pending action {aid}") from exc
    if action_id(entry.get("tool_name", ""), entry.get("tool_input")) != aid:
        raise ValueError(f"pending action {aid} does not match its stored call")
    return entry


def approve(state: Path, aid: str, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    entry = load_pending(state, aid)
    _write_private(state / "approval.json", {"action_id": aid, "expires_at": now + TTL_SECONDS})
    log_event(state, "approved", action_id=aid, tool_name=entry.get("tool_name"),
              expires_at=now + TTL_SECONDS)
    return entry


def consume(state: Path, aid: str, now: Optional[float] = None) -> bool:
    """Use the approval if it matches this exact call and is unexpired."""
    now = time.time() if now is None else now
    token = state / "approval.json"
    try:
        data = json.loads(token.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or data.get("action_id") != aid:
        return False
    claimed = token.with_name(f"approval.used.{os.getpid()}")
    try:
        os.rename(token, claimed)
    except OSError:
        return False
    try:
        data = json.loads(claimed.read_text(encoding="utf-8"))
    finally:
        claimed.unlink(missing_ok=True)
    expires = data.get("expires_at")
    if data.get("action_id") != aid or not isinstance(expires, (int, float)) or now >= expires:
        log_event(state, "approval_expired", action_id=aid)
        return False
    try:
        (state / "pending" / f"{aid}.json").unlink()
    except OSError:
        pass
    log_event(state, "consumed", action_id=aid)
    return True
