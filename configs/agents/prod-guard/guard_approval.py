"""Phone passkey approvals bound to one exact tool call.

Flow:
1. The hook records a pending request for the call: the full call, the reason,
   `action_id` (sha256 of the call), a random nonce and an expiry.
2. The approval server shows that exact call on the phone and asks for the
   passkey over the challenge `sha256(domain, action_id, nonce, expiry)`. It
   stores the resulting assertion next to the request.
3. On retry, the hook recomputes `action_id` from the call it is about to run,
   rebuilds the challenge and verifies the assertion against the registered
   public key. It allows the call once.

Everything in the state directory is written by the agent's own user, so none
of it is trusted: a forged or edited file can never produce a valid signature.
The state only decides which nonce and expiry to check, and both are inside the
signed challenge.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Mapping, Optional

from guard_webauthn import Passkey, WebAuthnError, verify_assertion

PENDING_MAX_AGE = 3600
CHALLENGE_DOMAIN = b"eos-prod-guard/approval/v1"
NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
AID_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_STATE_FILE = 65536


def state_dir(env: Mapping[str, str]) -> Path:
    explicit = env.get("EOS_PROD_GUARD_STATE_DIR")
    if explicit:
        return Path(os.path.expanduser(explicit))
    home = env.get("HOME") or os.path.expanduser("~")
    base = env.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state")
    return Path(base) / "eos" / "prod-guard"


def action_id(tool_name: str, tool_input: object) -> str:
    payload = json.dumps({"tool_name": tool_name, "tool_input": tool_input},
                         sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def short_id(aid: str) -> str:
    return aid[:12]


def challenge_for(aid: str, nonce: str, expires_at: int) -> bytes:
    parts = [CHALLENGE_DOMAIN, aid.encode("ascii"), nonce.encode("ascii"), str(int(expires_at)).encode("ascii")]
    return hashlib.sha256(b"\0".join(parts)).digest()


# ---- files -------------------------------------------------------------------
def _ensure(state: Path) -> None:
    for sub in ("pending", "assertions", "used"):
        (state / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)


def write_private(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[dict]:
    """Read a small JSON object without following a symlink. None if absent or bad."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_STATE_FILE + 1)
    except OSError:
        return None
    if len(raw) > MAX_STATE_FILE:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def log_event(state: Path, event: str, **fields) -> None:
    _ensure(state)
    record = {"ts": round(time.time(), 3), "event": event, **fields}
    fd = os.open(state / "audit.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _prune(state: Path, now: float) -> None:
    for sub in ("pending", "assertions", "used"):
        for old in (state / sub).iterdir():
            try:
                if now - old.lstat().st_mtime > PENDING_MAX_AGE:
                    old.unlink()
            except OSError:
                pass


# ---- requests ----------------------------------------------------------------
def valid_request(entry: Optional[dict], aid: Optional[str] = None) -> bool:
    """Shape check plus: the stored call really hashes to the stored action_id."""
    if not entry:
        return False
    stored = entry.get("action_id")
    if not (isinstance(stored, str) and AID_RE.match(stored)):
        return False
    if aid is not None and stored != aid:
        return False
    if not (isinstance(entry.get("nonce"), str) and NONCE_RE.match(entry["nonce"])):
        return False
    if not isinstance(entry.get("expires_at"), int) or not isinstance(entry.get("tool_name"), str):
        return False
    return action_id(entry["tool_name"], entry.get("tool_input")) == stored


def request_approval(state: Path, tool_name: str, tool_input: object, reason: str, ttl: int,
                     now: Optional[float] = None) -> tuple:
    """Return (request, created). Reuses an unexpired request for the same call."""
    now = time.time() if now is None else now
    _ensure(state)
    _prune(state, now)
    aid = action_id(tool_name, tool_input)
    path = state / "pending" / f"{aid}.json"
    entry = read_json(path)
    if valid_request(entry, aid) and entry["expires_at"] > now and not (state / "used" / entry["nonce"]).exists():
        return entry, False
    entry = {
        "version": 1, "action_id": aid, "tool_name": tool_name, "tool_input": tool_input,
        "reason": reason, "nonce": secrets.token_hex(16), "created_at": round(now, 3),
        "expires_at": int(now) + int(ttl),
    }
    write_private(path, entry)
    log_event(state, "needs_approval", action_id=aid, nonce=entry["nonce"], tool_name=tool_name,
              reason=reason, expires_at=entry["expires_at"])
    return entry, True


def find_request(state: Path, nonce: str, now: Optional[float] = None) -> Optional[dict]:
    """Server side: the unexpired, self-consistent request with this nonce."""
    now = time.time() if now is None else now
    if not NONCE_RE.match(nonce or ""):
        return None
    try:
        files = list((state / "pending").glob("*.json"))
    except OSError:
        return None
    for path in files:
        entry = read_json(path)
        if valid_request(entry) and entry["nonce"] == nonce and path.stem == entry["action_id"]:
            if entry["expires_at"] <= now or (state / "used" / nonce).exists():
                return None
            return entry
    return None


def store_assertion(state: Path, nonce: str, assertion: dict) -> None:
    _ensure(state)
    write_private(state / "assertions" / f"{nonce}.json", assertion)
    log_event(state, "assertion_stored", nonce=nonce)


# ---- sign counter and single use ---------------------------------------------
def _counter_path(ledger: Path, passkey: Passkey) -> Path:
    return ledger / f"counter-{hashlib.sha256(passkey.credential_id).hexdigest()[:16]}.json"


def stored_sign_count(ledger: Path, passkey: Passkey) -> int:
    data = read_json(_counter_path(ledger, passkey)) or {}
    value = data.get("sign_count", 0)
    return value if isinstance(value, int) and value >= 0 else 0


def record_use(ledger: Path, nonce: str, passkey: Passkey, new_count: int) -> bool:
    """Mark a nonce used (atomically, once) and advance the sign counter."""
    ledger.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.close(os.open(ledger / nonce, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    write_private(_counter_path(ledger, passkey), {"sign_count": max(new_count, stored_sign_count(ledger, passkey))})
    return True


def check_assertion(state: Path, entry: dict, passkey: Passkey, ledger: Optional[Path] = None) -> int:
    """Verify the stored assertion for a request without consuming it."""
    ledger = ledger or state / "used"
    assertion = read_json(state / "assertions" / f"{entry['nonce']}.json")
    if assertion is None:
        raise LookupError("no approval yet")
    challenge = challenge_for(entry["action_id"], entry["nonce"], entry["expires_at"])
    return verify_assertion(passkey, assertion, challenge, stored_sign_count(ledger, passkey))


def consume(state: Path, tool_name: str, tool_input: object, passkey: Optional[Passkey],
            now: Optional[float] = None, ledger: Optional[Path] = None) -> str:
    """Use a valid phone approval for this exact call, once.

    Returns "approved", "none" (nothing to use yet), "expired", or
    "rejected: <why>". `ledger` holds used nonces and sign counters; it
    defaults to the state directory and can live somewhere the agent cannot
    write (the credential broker example does this).
    """
    now = time.time() if now is None else now
    ledger = ledger or state / "used"
    aid = action_id(tool_name, tool_input)
    entry = read_json(state / "pending" / f"{aid}.json")
    if entry is None:
        return "none"
    if not valid_request(entry, aid):
        log_event(state, "approval_rejected", action_id=aid, why="pending request is malformed")
        return "rejected: the pending request is malformed"
    nonce = entry["nonce"]
    assertion_path = state / "assertions" / f"{nonce}.json"
    if (ledger / nonce).exists():
        log_event(state, "approval_rejected", action_id=aid, nonce=nonce, why="replay")
        return "rejected: this approval was already used"
    if passkey is None:
        return "none"
    try:
        new_count = check_assertion(state, entry, passkey, ledger)
    except LookupError:
        return "expired" if now >= entry["expires_at"] else "none"
    except WebAuthnError as exc:
        log_event(state, "approval_rejected", action_id=aid, nonce=nonce, why=str(exc))
        _unlink(assertion_path)
        return f"rejected: {exc}"
    if now >= entry["expires_at"]:
        log_event(state, "approval_expired", action_id=aid, nonce=nonce)
        return "expired"
    if not record_use(ledger, nonce, passkey, new_count):
        return "rejected: this approval was already used"
    _unlink(assertion_path)
    _unlink(state / "pending" / f"{aid}.json")
    log_event(state, "consumed", action_id=aid, nonce=nonce, tool_name=tool_name)
    return "approved"


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
