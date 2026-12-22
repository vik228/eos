"""The approval server and its tunnel as root-owned LaunchDaemons (macOS).

Why: an agent runs as the human's user. If the approval server ran as that
user too, the agent could stop it, bind its own server on the approval port,
and show a harmless call while the passkey signs the challenge of a harmful
pending request. Here the server and cloudflared run as a dedicated hidden
account (`_eosguard`) from root-owned plists in /Library/LaunchDaemons, so the
agent's user can neither edit nor signal them.

This module holds the parts the installer needs: plist and tunnel config
rendering, the state directory layout, the dscl account setup, and the
ownership self-check. Everything that needs root takes a `run` callable so the
logic is testable without root.
"""
from __future__ import annotations

import json
import plistlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

SERVICE_ACCOUNT = "_eosguard"
SERVICE_REAL_NAME = "EOS prod guard"
SERVER_LABEL = "local.eos.prod-guard.server"
TUNNEL_LABEL = "local.eos.prod-guard.tunnel"
RESUME_LABEL = "local.eos.prod-guard.resume"
LAUNCH_DAEMONS = Path("/Library/LaunchDaemons")
LAUNCH_AGENTS = Path("/Library/LaunchAgents")
LOG_DIR = Path("/Library/Logs/eos-prod-guard")
TUNNEL_DIR = Path("/usr/local/libexec/eos-prod-guard-tunnel")
SYSTEM_PYTHON = "/usr/bin/python3"
# Hidden system accounts live below 500; search from the top to stay clear of Apple's ids.
ID_RANGE = range(499, 299, -1)
LEGACY_TMUX_SESSIONS = ("eos-guard-server", "eos-guard-register", "eos-approve-tunnel")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

Run = Callable[..., subprocess.CompletedProcess]


def default_run(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, check=False, timeout=30)


def plist_path(label: str, daemons: Path = LAUNCH_DAEMONS) -> Path:
    return daemons / f"{label}.plist"


# ---- rendering -----------------------------------------------------------------
def _daemon(label: str, args: List[str], log: Path, account: str) -> dict:
    return {
        "Label": label,
        "ProgramArguments": args,
        "UserName": account,
        "GroupName": account,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        # Assertions must stay readable by the hook's user: files 0644, never 0640.
        "Umask": 0o022,
        "WorkingDirectory": "/",
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/var/empty"},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def server_plist(prefix: Path, log_dir: Path = LOG_DIR, account: str = SERVICE_ACCOUNT) -> bytes:
    args = [SYSTEM_PYTHON, "-I", "-B", str(prefix / "eos-prod-guard-server"), "serve"]
    return plistlib.dumps(_daemon(SERVER_LABEL, args, log_dir / "server.log", account))


def tunnel_plist(tunnel_dir: Path = TUNNEL_DIR, log_dir: Path = LOG_DIR, account: str = SERVICE_ACCOUNT) -> bytes:
    args = [str(tunnel_dir / "cloudflared"), "tunnel", "--config", str(tunnel_dir / "config.yml"), "run"]
    return plistlib.dumps(_daemon(TUNNEL_LABEL, args, log_dir / "tunnel.log", account))


def resume_plist(prefix: Path, eos_root: Path, uid: int) -> bytes:
    """The helper that reopens closed sessions. It needs your login session, so it is a LaunchAgent.

    macOS starts it for every user who logs in; for anyone but `uid` it ends at once and stays ended.
    """
    return plistlib.dumps({
        "Label": RESUME_LABEL,
        "ProgramArguments": [SYSTEM_PYTHON, "-I", "-B", str(prefix / "guard_resume.py"), str(eos_root), str(uid)],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "WorkingDirectory": "/",
    })


def tunnel_id(credentials: bytes) -> str:
    """The tunnel UUID from a cloudflared credentials file; anything else is refused."""
    try:
        value = json.loads(credentials.decode("utf-8")).get("TunnelID")
    except (UnicodeDecodeError, ValueError, AttributeError):
        value = None
    if not isinstance(value, str) or not UUID_RE.match(value.lower()):
        raise ValueError("the tunnel credentials file has no valid TunnelID")
    return value.lower()


def tunnel_config(tunnel: str, hostname: str, listen_host: str, port: int,
                  tunnel_dir: Path = TUNNEL_DIR) -> str:
    """A minimal cloudflared config: only the approval host, everything else 404."""
    if not UUID_RE.match(tunnel) or not re.match(r"^[a-z0-9.-]+$", hostname):
        raise ValueError("bad tunnel id or host name")
    target = f"[{listen_host}]" if ":" in listen_host else listen_host
    return (f"tunnel: {tunnel}\n"
            f"credentials-file: {tunnel_dir / 'credentials.json'}\n"
            "no-autoupdate: true\n"
            "ingress:\n"
            f"  - hostname: {hostname}\n"
            f"    service: http://{target}:{port}\n"
            "  - service: http_status:404\n")


# ---- state layout --------------------------------------------------------------
@dataclass(frozen=True)
class Entry:
    path: Path
    kind: str  # dir | file
    uid: int
    gid: int
    mode: int


def state_plan(state: Path, agent_uid: int, agent_gid: int, svc_uid: int, svc_gid: int) -> List[Entry]:
    """Who owns what in the shared state directory.

    pending/ and used/ belong to the agent's user (the hook writes them) with the
    server account as group, setgid so new files inherit that group. assertions/
    and the server log belong to the server account only. The root directory is
    root-owned, so neither side can rename or replace the other's entries.
    """
    return [
        Entry(state, "dir", 0, 0, 0o755),
        Entry(state / "pending", "dir", agent_uid, svc_gid, 0o2750),
        Entry(state / "used", "dir", agent_uid, svc_gid, 0o2750),
        Entry(state / "assertions", "dir", svc_uid, svc_gid, 0o755),
        Entry(state / "audit.log", "file", agent_uid, agent_gid, 0o600),
        Entry(state / "audit-server.log", "file", svc_uid, svc_gid, 0o644),
    ]


def log_plan(log_dir: Path, svc_uid: int, svc_gid: int) -> List[Entry]:
    return [Entry(log_dir, "dir", 0, 0, 0o755),
            Entry(log_dir / "server.log", "file", svc_uid, svc_gid, 0o644),
            Entry(log_dir / "tunnel.log", "file", svc_uid, svc_gid, 0o644)]


# ---- service account -----------------------------------------------------------
def _dscl_ids(run: Run, kind: str, key: str) -> Dict[str, int]:
    out = run(["/usr/bin/dscl", ".", "-list", f"/{kind}", key])
    ids = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("-").isdigit():
            ids[parts[0]] = int(parts[1])
    return ids


def free_id(used: set) -> int:
    for candidate in ID_RANGE:
        if candidate not in used:
            return candidate
    raise SystemExit("no free system id between 300 and 499 for the service account")


def ensure_account(run: Run = default_run, name: str = SERVICE_ACCOUNT) -> Tuple[int, int]:
    """Create the hidden service user and group if missing. Returns (uid, gid). Idempotent."""
    users, groups = _dscl_ids(run, "Users", "UniqueID"), _dscl_ids(run, "Groups", "PrimaryGroupID")
    gid = groups.get(name)
    if gid is None:
        gid = free_id(set(groups.values()) | set(users.values()))
        for args in (["-create", f"/Groups/{name}"], ["-create", f"/Groups/{name}", "PrimaryGroupID", str(gid)],
                     ["-create", f"/Groups/{name}", "RealName", SERVICE_REAL_NAME],
                     ["-create", f"/Groups/{name}", "Password", "*"]):
            _dscl(run, args)
    uid = users.get(name)
    if uid is None:
        uid = gid if gid not in users.values() else free_id(set(users.values()) | set(groups.values()))
        for key, value in (("UniqueID", str(uid)), ("PrimaryGroupID", str(gid)), ("UserShell", "/usr/bin/false"),
                           ("NFSHomeDirectory", "/var/empty"), ("RealName", SERVICE_REAL_NAME),
                           ("Password", "*"), ("IsHidden", "1")):
            if key == "UniqueID":
                _dscl(run, ["-create", f"/Users/{name}"])
            _dscl(run, ["-create", f"/Users/{name}", key, value])
    if uid < 300 or uid >= 500 or uid == 0:
        raise SystemExit(f"{name} has uid {uid}, outside the hidden system range; fix it by hand")
    return uid, gid


def remove_account(run: Run = default_run, name: str = SERVICE_ACCOUNT) -> List[str]:
    done = []
    for path in (f"/Users/{name}", f"/Groups/{name}"):
        if run(["/usr/bin/dscl", ".", "-read", path]).returncode == 0:
            _dscl(run, ["-delete", path])
            done.append(f"removed {path}")
    return done


def _dscl(run: Run, args: List[str]) -> None:
    out = run(["/usr/bin/dscl", ".", *args])
    if out.returncode != 0:
        raise SystemExit(f"dscl {' '.join(args)} failed: {out.stderr.strip()}")


# ---- probes --------------------------------------------------------------------
def parse_lsof(text: str) -> List[Tuple[int, int]]:
    """(pid, uid) per process from `lsof -F pu` output."""
    found, pid = [], None
    for line in text.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("u") and line[1:].isdigit() and pid is not None:
            found.append((pid, int(line[1:])))
            pid = None
    return found


def listeners(port: int, run: Run = default_run) -> List[Tuple[int, int]]:
    """Processes listening on the TCP port. Run as root to see every user's sockets."""
    out = run(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-F", "pu"])
    return parse_lsof(out.stdout)


def parse_launchd(text: str) -> Tuple[Optional[str], Optional[int]]:
    """(state, pid) from `launchctl print system/<label>`; only the top-level keys count."""
    state = re.search(r"^\tstate = (.+)$", text, re.M)
    pid = re.search(r"^\tpid = (\d+)$", text, re.M)
    return (state.group(1) if state else None, int(pid.group(1)) if pid else None)


def launchd_job(label: str, run: Run = default_run) -> Tuple[bool, Optional[str], Optional[int]]:
    out = run(["/bin/launchctl", "print", f"system/{label}"])
    if out.returncode != 0:
        return False, None, None
    return (True, *parse_launchd(out.stdout))


def process_uid(pid: int, run: Run = default_run) -> Optional[int]:
    out = run(["/bin/ps", "-o", "uid=", "-p", str(pid)])
    text = out.stdout.strip()
    return int(text) if out.returncode == 0 and text.isdigit() else None


# ---- decisions -----------------------------------------------------------------
def port_conflicts(found: List[Tuple[int, int]], svc_uid: Optional[int]) -> List[Tuple[int, int]]:
    """Listeners on the approval port that are not the service account."""
    return [(pid, uid) for pid, uid in found if uid != svc_uid]


def stop_legacy_hint(conflicts: List[Tuple[int, int]], port: int,
                     sessions: Sequence[str] = LEGACY_TMUX_SESSIONS) -> str:
    held = ", ".join(f"pid {pid} (uid {uid})" for pid, uid in conflicts)
    lines = [f"port {port} is already in use by {held}.",
             "Stop the old user-run server and tunnel yourself (as your normal user, not root), then rerun:"]
    lines += [f"  tmux kill-session -t {name}" for name in sessions]
    lines += [f"  lsof -nP -iTCP:{port} -sTCP:LISTEN    # must print nothing"]
    return "\n".join(lines)


@dataclass(frozen=True)
class Job:
    loaded: bool
    state: Optional[str]
    pid: Optional[int]
    uid: Optional[int]


def daemon_problems(server: Job, port_holders: List[Tuple[int, int]], svc_uid: int, agent_uid: int,
                    tunnel: Optional[Job] = None) -> List[str]:
    """Empty when the server daemon runs as the service account and alone holds the port."""
    problems = []
    for name, job in (("server", server), ("tunnel", tunnel)):
        if job is None:
            continue
        if not job.loaded:
            problems.append(f"the {name} LaunchDaemon is not loaded")
        elif job.state != "running" or job.pid is None:
            problems.append(f"the {name} LaunchDaemon is not running (state {job.state})")
        elif job.uid != svc_uid:
            problems.append(f"the {name} runs as uid {job.uid}, not {SERVICE_ACCOUNT} ({svc_uid})")
    if not port_holders:
        problems.append("nothing listens on the approval port")
    for pid, uid in port_holders:
        if uid == agent_uid:
            problems.append(f"the approval port is held by pid {pid} of the agent's user (uid {uid})")
        elif uid != svc_uid or pid != server.pid:
            problems.append(f"the approval port is held by pid {pid} (uid {uid}), not the server daemon")
    return problems
