"""Reopen a closed agent session after its request was approved on the phone.

While a session is open, its hook waits for the approval and the call simply
continues, so this helper does nothing. It acts only when no hook waits:

- approved, and the session's process is gone: open a tmux window that resumes
  the session by id and tells it to retry the identical command.
- approved, but the process is still there: the user stopped the wait on
  purpose, so leave the session alone and say so on the page.
- expired, and the user tapped "Send again": create the new request.

It runs as the agent's user (a LaunchAgent), from the root-owned install. It
cannot approve anything: the resumed agent's retry goes through the hook, which
verifies the passkey signature as always. The pending files it reads are
writable by that same user, so every field is checked and no shell parses them.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from guard_approval import (SHARED_FILE_MODE, _exists, log_event, read_json, renew, renewal_asked, short_id,  # noqa: E402
                            someone_waits, state_dir, valid_request, write_private)
from guard_profile import PROFILES  # noqa: E402

POLL_SECONDS = 2.0
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,79}$")
WRAPPERS = {"claude": "claude-{}", "codex": "codex-{}", "opencode": "opencode-{}", "antigravity": "antigravity-full"}
# Processes between the hook and the agent itself.
BETWEEN = re.compile(r"^-?(sh|bash|zsh|dash|env|sudo|python[0-9.]*|Python)$")
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
PROMPT = ("The user approved prod write request {} on their phone. Retry the identical command now, once. "
          "If the guard denies it, stop and tell the user.")


# ---- hook side: what to remember about the session -------------------------------
def _ps(pid: int, fields: str) -> str:
    try:
        out = subprocess.run(["/bin/ps", "-o", fields, "-p", str(pid)], capture_output=True, text=True, timeout=5,
                             check=False, env={"LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()


def agent_process(pid: int) -> dict:
    """The agent process above the hook: its pid and start time."""
    for _ in range(8):
        parent, _, comm = _ps(pid, "ppid=,comm=").partition(" ")
        if not comm:
            break
        if not BETWEEN.match(os.path.basename(comm.strip())):
            return {"pid": pid, "started": _ps(pid, "lstart=")}
        if not parent.isdigit() or int(parent) <= 1:
            break
        pid = int(parent)
    return {}


def resume_info(agent: str, session: object, cwd: object, env: Mapping[str, str], profile: str) -> dict:
    """`profile` is guard_profile.resolve_profile's answer, the same one the verdict agent uses."""
    return {"agent": agent, "session": str(session or ""), "cwd": str(cwd or ""),
            "profile": profile, "tmux": env.get("TMUX", "").split(",")[0],
            **agent_process(os.getppid())}


# ---- helper side -----------------------------------------------------------------
def is_open(resume: dict) -> bool:
    """The recorded agent process still runs (same pid and same start time)."""
    pid, started = resume.get("pid"), resume.get("started")
    return isinstance(pid, int) and pid > 1 and bool(started) and _ps(pid, "lstart=") == started


def resume_argv(resume: dict, root: Path, request: str) -> Optional[list]:
    """The EOS wrapper call that resumes this session, or None when a field is not usable."""
    agent, session, profile = resume.get("agent"), resume.get("session"), resume.get("profile")
    if agent not in WRAPPERS or profile not in PROFILES or not SESSION_RE.match(str(session)):
        return None
    wrapper = root / "scripts" / WRAPPERS[agent].format(profile)
    if not os.access(wrapper, os.X_OK):
        return None
    prompt = PROMPT.format(request)
    flags = {"claude": ["--resume", session, prompt], "codex": ["resume", session, prompt],
             "opencode": ["--session", session, "--prompt", prompt],
             "antigravity": ["--conversation", session, "--prompt-interactive", prompt]}[agent]
    return [str(wrapper), *flags]


def _tmux_socket(raw: object) -> list:
    """The session's own tmux server when its socket is still there and ours."""
    try:
        st = os.lstat(str(raw))
        if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.geteuid():
            return ["-S", str(raw)]
    except (OSError, ValueError):
        pass
    return ["-L", "eos-approved"]


def open_window(argv: list, resume: dict, run: Callable = subprocess.run) -> bool:
    cwd = resume.get("cwd")
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        return False
    # A login shell gives the same PATH as your terminal; the arguments are never parsed as shell.
    inner = ["/bin/zsh", "-lic", 'exec "$@"', "zsh", *argv]
    base = ["/usr/bin/env", f"PATH={PATH}", "tmux", *_tmux_socket(resume.get("tmux"))]
    for start in (["new-window", "-d", "-n", "approved"], ["new-session", "-d", "-s", "approved", "-n", "approved"]):
        try:
            if run([*base, *start, "-c", cwd, "--", *inner], capture_output=True, timeout=20, check=False).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            return False
    return False


def handle(state: Path, entry: dict, root: Path, now: float, start: Callable = open_window) -> Optional[str]:
    """Do what one unattended request needs. Returns started, open, failed, renewed or None."""
    aid, nonce = entry["action_id"], entry["nonce"]
    if _exists(state / "used" / nonce) or someone_waits(state, aid):
        return None
    if entry["expires_at"] <= now:
        if not renewal_asked(state, nonce):
            return None
        renew(state, entry, now)
        return "renewed"
    if entry.get("resumed") or not _exists(state / "assertions" / f"{nonce}.json"):
        return None
    resume = entry.get("resume") if isinstance(entry.get("resume"), dict) else {}
    path = state / "pending" / f"{aid}.json"

    def note(result: str) -> None:
        if (read_json(path) or {}).get("nonce") == nonce:
            write_private(path, {**entry, "resumed": result}, SHARED_FILE_MODE)

    if is_open(resume):
        note("open")
        return "open"
    argv = resume_argv(resume, root, short_id(aid))
    note("started" if argv else "failed")  # before the start, so one approval opens one window
    if argv and start(argv, resume):
        return "started"
    note("failed")
    return "failed"


def scan(state: Path, root: Path, now: float, start: Callable = open_window) -> list:
    done = []
    try:
        paths = list((state / "pending").glob("*.json"))
    except OSError:
        return done
    for path in paths:
        entry = read_json(path)
        if not valid_request(entry) or path.stem != entry["action_id"]:
            continue
        result = handle(state, entry, root, now, start)
        if result:
            log_event(state, "resume", action_id=entry["action_id"], nonce=entry["nonce"], result=result)
            done.append(result)
    return done


def main(argv: list) -> int:
    if len(argv) != 2 or not argv[1].isdigit():
        print("usage: guard_resume.py EOS_ROOT UID", file=sys.stderr)
        return 2
    if os.getuid() != int(argv[1]):
        return 0  # another user's login session
    from guard_config import ENGINE_DIR
    from guard_integrity import install_problems
    problems = install_problems(ENGINE_DIR)
    if problems:
        print("refusing to run from a changeable install:\n  " + "\n  ".join(problems[:10]), file=sys.stderr)
        return 2
    state = state_dir(os.environ)
    while True:
        try:
            scan(state, Path(argv[0]), time.time())
        except Exception as exc:  # keep serving other requests
            print(f"resume scan failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
