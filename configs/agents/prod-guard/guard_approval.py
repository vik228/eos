"""Phone passkey approvals bound to one exact tool call.

Flow:
1. The hook records a pending request for the call: the canonical call (see
   `canonical_input`), the reason, `action_id` (sha256 of that canonical call),
   a random nonce and an expiry.
2. The approval server shows that exact call on the phone and asks for the
   passkey over the challenge `sha256(domain, action_id, nonce, expiry)`. It
   stores the resulting assertion next to the request.
3. On retry, the hook recomputes `action_id` from the call it is about to run,
   rebuilds the challenge and verifies the assertion against the registered
   public key. It allows the call once.

State layout (a system directory the installer creates):

  pending/            the agent's user writes, the server account reads
  used/               the agent's user writes (single-use ledger, sign counter)
  assertions/         only the server account writes, the agent's user reads
  audit.log           the hook's log (the agent's user)
  audit-server.log    the server's log (only the server account writes)

Nothing in the state directory is trusted for integrity: a forged or edited file
can never produce a valid signature. The state only decides which nonce and
expiry to check, and both are inside the signed challenge. The split keeps an
agent from planting or deleting assertions and from editing the server's log.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Mapping, Optional

from guard_config import is_installed
from guard_webauthn import Passkey, WebAuthnError, verify_assertion

# How long a hook keeps its call on hold, so "Send again" on an expired page still reaches it.
HOLD_SECONDS = 12 * 3600
# Must stay above the hold and above MAX_TTL_SECONDS: used/ markers stop a replay until expiry.
PENDING_MAX_AGE = HOLD_SECONDS + 3600
# A request lives at least 15 minutes, plus reading time for a long call.
MIN_TTL_SECONDS = 900
MAX_TTL_SECONDS = 1800
READ_SECONDS_PER_LINE = 10
READ_CHARS_PER_LINE = 80
# The harness must not stop the hook while it waits for the phone.
HOOK_TIMEOUT_SECONDS = HOLD_SECONDS + 600
POLL_SECONDS = 1.0
MAX_RENEWALS_KEPT = 50
SOURCE_FIELDS = {"agent": 40, "project": 80, "session": 16, "note": 300}
CHALLENGE_DOMAIN = b"eos-prod-guard/approval/v1"
NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
AID_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_STATE_FILE = 65536
# Every parent must be root-owned; /usr/local/var is often user-writable (Homebrew).
SYSTEM_STATE_DIR = Path("/var/db/eos-prod-guard" if sys.platform == "darwin" else "/var/lib/eos-prod-guard")
HOOK_LOG = "audit.log"
SERVER_LOG = "audit-server.log"
# Group-readable: the server account is the group of pending/ and used/.
SHARED_FILE_MODE = 0o640
ASSERTION_FILE_MODE = 0o644
# Per tool, the input fields that change what runs. Only these are bound to an
# approval: hashed into action_id, stored in the pending request, signed through
# the challenge and shown on the phone. Claude Code's Bash input also carries a
# description and a timeout that an agent rewrites on every retry; leaving them
# out lets the retry of an approved command match. A tool not listed keeps its
# full input (MCP tools, file tools, unknown tools): an extra field only makes
# the binding stricter.
ACTION_FIELDS = {"Bash": ("command", "run_in_background", "dangerouslyDisableSandbox")}
# Native inputs used by integrations; Codex 0.178.0 itself emits Bash/command.
for _shell_tool in ("exec_command", "shell", "local_shell", "bash"):
    ACTION_FIELDS[_shell_tool] = ("command", "cmd", "workdir", "cwd", "shell", "login",
                                  "tty", "env", "sandbox_permissions", "additional_permissions")
# Flags whose absence and `false` run the same way, so both hash the same.
DEFAULT_OFF_FLAGS = frozenset({"run_in_background", "dangerouslyDisableSandbox"})


def state_dir(env: Mapping[str, str], installed: Optional[bool] = None) -> Path:
    """The shared approval state. An installed copy ignores the env override."""
    installed = is_installed() if installed is None else installed
    explicit = env.get("EOS_PROD_GUARD_STATE_DIR")
    if explicit and not installed:
        return Path(os.path.expanduser(explicit))
    return SYSTEM_STATE_DIR


def canonical_input(tool_name: str, tool_input: object) -> object:
    """The part of a call that an approval binds: see ACTION_FIELDS."""
    if tool_name in {"exec_command", "shell", "local_shell", "bash"} and (
            not isinstance(tool_input, dict) or not any(k in tool_input for k in ("cmd", "command"))):
        return tool_input
    fields = ACTION_FIELDS.get(tool_name)
    if fields is None or not isinstance(tool_input, dict):
        return tool_input
    return {key: tool_input[key] for key in fields
            if key in tool_input and not (key in DEFAULT_OFF_FLAGS and tool_input[key] is False)}


def action_id(tool_name: str, tool_input: object) -> str:
    payload = json.dumps({"tool_name": tool_name, "tool_input": canonical_input(tool_name, tool_input)},
                         sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def short_id(aid: str) -> str:
    return aid[:12]


def challenge_for(aid: str, nonce: str, expires_at: int) -> bytes:
    parts = [CHALLENGE_DOMAIN, aid.encode("ascii"), nonce.encode("ascii"), str(int(expires_at)).encode("ascii")]
    return hashlib.sha256(b"\0".join(parts)).digest()


# ---- files -------------------------------------------------------------------
def _ensure(state: Path, *subs: str) -> None:
    """Create missing directories (tests and dev). The installer makes the real layout."""
    if not state.is_dir():
        state.mkdir(parents=True, mode=0o700)
    for sub in subs:
        if not (state / sub).is_dir():
            (state / sub).mkdir(mode=0o700)


def _exists(path: Path) -> bool:
    """Like Path.exists, but a directory we may not search counts as absent."""
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def write_private(path: Path, data: dict, mode: int = 0o600) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
    os.chmod(tmp, mode)  # independent of the caller's umask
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


def log_event(state: Path, event: str, log: str = HOOK_LOG, **fields) -> None:
    _ensure(state)
    record = {"ts": round(time.time(), 3), "event": event, **fields}
    fd = os.open(state / log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _prune(state: Path, now: float, subs: tuple) -> None:
    """Remove old files in the caller's own directories."""
    for sub in subs:
        try:
            items = list((state / sub).iterdir())
        except OSError:
            continue
        for old in items:
            try:
                if now - old.lstat().st_mtime > PENDING_MAX_AGE:
                    old.unlink()
            except OSError:
                pass


# ---- requests ----------------------------------------------------------------
def approval_ttl(base: int, tool_name: str, tool_input: object) -> int:
    """Request lifetime: `base` (at least 15 minutes) plus reading time, at most 30 minutes."""
    call = canonical_input(tool_name, tool_input)
    values = call.values() if isinstance(call, dict) else [call]
    texts = [v if isinstance(v, str) else json.dumps(v, indent=2, default=str) for v in values]
    lines = sum(1 + len(line) // READ_CHARS_PER_LINE for text in texts for line in text.split("\n"))
    return min(MAX_TTL_SECONDS, max(MIN_TTL_SECONDS, int(base)) + lines * READ_SECONDS_PER_LINE)


def clean_source(source: object) -> dict:
    """Who asked, for display only. It comes from the agent's side and is never signed."""
    if not isinstance(source, dict):
        return {}
    return {key: source[key][:limit] for key, limit in SOURCE_FIELDS.items()
            if isinstance(source.get(key), str) and source[key].strip()}


def valid_request(entry: Optional[dict], aid: Optional[str] = None) -> bool:
    """Shape check plus: the stored call is canonical and hashes to the stored action_id."""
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
    tool_input = entry.get("tool_input")
    if canonical_input(entry["tool_name"], tool_input) != tool_input:
        return False  # what the phone shows must be exactly what is signed
    return action_id(entry["tool_name"], tool_input) == stored


def request_approval(state: Path, tool_name: str, tool_input: object, reason: str, ttl: int,
                     now: Optional[float] = None, source: Optional[dict] = None,
                     resume: Optional[dict] = None, renews: tuple = ()) -> tuple:
    """Return (request, created). Reuses an unexpired request for the same canonical call.

    `resume` tells guard_resume how to reopen the session; `renews` lists the
    expired nonces this request replaces. Neither is signed or trusted.
    """
    now = time.time() if now is None else now
    _ensure(state, "pending", "used")
    _prune(state, now, ("pending", "used"))
    aid = action_id(tool_name, tool_input)
    path = state / "pending" / f"{aid}.json"
    entry = read_json(path)
    if valid_request(entry, aid) and entry["expires_at"] > now and not _exists(state / "used" / entry["nonce"]):
        return entry, False
    entry = {
        "version": 1, "action_id": aid, "tool_name": tool_name,
        "tool_input": canonical_input(tool_name, tool_input),
        "reason": reason, "nonce": secrets.token_hex(16), "created_at": round(now, 3),
        "expires_at": int(now) + int(ttl), "source": clean_source(source),
        "resume": resume or {}, "renews": list(renews)[-MAX_RENEWALS_KEPT:],
    }
    write_private(path, entry, SHARED_FILE_MODE)
    log_event(state, "needs_approval", action_id=aid, nonce=entry["nonce"], tool_name=tool_name,
              reason=reason, expires_at=entry["expires_at"])
    return entry, True


def mark_notified(state: Path, entry: dict) -> None:
    """Remember that the phone got the link, so a retry of the same call may wait for it."""
    entry["notified"] = True
    write_private(state / "pending" / f"{entry['action_id']}.json", entry, SHARED_FILE_MODE)


def ask_renewal(state: Path, nonce: str) -> None:
    """Server side: the user tapped "Send again" on an expired request.

    This only asks for a new request. The hook (or guard_resume when no hook
    waits) creates it with a new nonce, and it needs its own passkey approval.
    """
    _ensure(state, "assertions")
    write_private(state / "assertions" / f"renew-{nonce}.json", {"asked_at": round(time.time(), 3)}, ASSERTION_FILE_MODE)


def renewal_asked(state: Path, nonce: str) -> bool:
    return _exists(state / "assertions" / f"renew-{nonce}.json")


def renew(state: Path, entry: dict, now: float) -> dict:
    """Replace an expired request with a new one for the same call."""
    ttl = min(MAX_TTL_SECONDS, max(MIN_TTL_SECONDS, entry["expires_at"] - int(entry.get("created_at") or 0)))
    old = [n for n in entry.get("renews") or [] if isinstance(n, str)]
    fresh, created = request_approval(state, entry["tool_name"], entry["tool_input"], str(entry.get("reason", "")), ttl,
                                      now, entry.get("source"), entry.get("resume"), (*old, entry["nonce"]))
    if created:
        mark_notified(state, fresh)  # the user is on the page, so the phone has the link
    return fresh


@contextlib.contextmanager
def hold_lock(state: Path, aid: str):
    """Held for as long as a hook waits. The kernel drops it if the hook is killed."""
    fd = os.open(state / "pending" / f"{aid}.wait", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), SHARED_FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def someone_waits(state: Path, aid: str) -> bool:
    try:
        fd = os.open(state / "pending" / f"{aid}.wait", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def lookup_request(state: Path, nonce: str, now: Optional[float] = None) -> tuple:
    """Server side: (status, request) for a nonce.

    Status is waiting, approved, expired, replaced, used or unknown. For
    replaced, the request is the newer one. The request is None when it is used
    or unknown, or when its file is not self-consistent.
    """
    now = time.time() if now is None else now
    if not NONCE_RE.match(nonce or ""):
        return "unknown", None
    if _exists(state / "used" / nonce):
        return "used", None
    try:
        files = list((state / "pending").glob("*.json"))
    except OSError:
        return "unknown", None
    for path in files:
        entry = read_json(path)
        if not valid_request(entry) or path.stem != entry["action_id"]:
            continue
        if entry["nonce"] == nonce:
            if entry["expires_at"] <= now:
                return "expired", entry
            return ("approved" if _exists(state / "assertions" / f"{nonce}.json") else "waiting"), entry
        if isinstance(entry.get("renews"), list) and nonce in entry["renews"]:
            return "replaced", entry
    return "unknown", None


def find_request(state: Path, nonce: str, now: Optional[float] = None) -> Optional[dict]:
    """Server side: the unexpired, unused, self-consistent request with this nonce."""
    status, entry = lookup_request(state, nonce, now)
    return entry if status in ("waiting", "approved") else None


def store_assertion(state: Path, entry: dict, assertion: dict, now: Optional[float] = None) -> None:
    """Server side: store a verified assertion and log exactly what it approves."""
    now = time.time() if now is None else now
    _ensure(state, "assertions")
    _prune(state, now, ("assertions",))
    nonce = entry["nonce"]
    write_private(state / "assertions" / f"{nonce}.json", assertion, ASSERTION_FILE_MODE)
    log_event(state, "assertion_stored", log=SERVER_LOG, nonce=nonce, action_id=entry["action_id"],
              tool_name=entry["tool_name"])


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
        os.close(os.open(ledger / nonce, os.O_WRONLY | os.O_CREAT | os.O_EXCL, SHARED_FILE_MODE))
    except FileExistsError:
        return False
    write_private(_counter_path(ledger, passkey), {"sign_count": max(new_count, stored_sign_count(ledger, passkey))},
                  SHARED_FILE_MODE)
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
    if _exists(ledger / nonce):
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


def wait_for_approval(state: Path, tool_name: str, tool_input: object, passkey: Passkey, entry: dict,
                      clock=time.time, sleep=time.sleep, hold: float = HOLD_SECONDS) -> str:
    """Keep the call on hold until it is approved or `hold` seconds pass. Same results as `consume`.

    Every check goes through `consume`, so waiting changes nothing about what
    an approval must prove or how often it can be used. A request that expires
    stays expired; the wait goes on only so that "Send again" on the phone can
    replace it with a new request for the same call.
    """
    aid = entry["action_id"]
    deadline = clock() + hold
    with hold_lock(state, aid):
        while True:
            now = clock()
            status = consume(state, tool_name, tool_input, passkey, now) if now < entry["expires_at"] else "expired"
            if status not in ("none", "expired"):
                return status
            if _exists(state / "used" / entry["nonce"]):
                return "rejected: another identical call used this approval"
            current = read_json(state / "pending" / f"{aid}.json")
            if not valid_request(current, aid):
                return "rejected: the pending request was removed"
            if current["nonce"] != entry["nonce"]:  # a newer request for this same call
                entry = current
                continue
            if status == "expired" and renewal_asked(state, entry["nonce"]):
                entry = renew(state, entry, now)
                continue
            if now >= deadline:
                return "expired"
            sleep(POLL_SECONDS)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
