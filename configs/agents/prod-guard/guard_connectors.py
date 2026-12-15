"""Find cloudflared connectors for the approval tunnel among running processes.

Why: the approval tunnel must have exactly one connector, the root-owned
LaunchDaemon. A second connector run by the agent's user would let it receive
approval traffic. Other tunnels on the same machine (for example the KB
tunnel) are unrelated and must not block the install.

A process counts as an approval connector only when its command line names the
approval tunnel id or credentials file, or when the config file it runs with
(`--config`, else `~/.cloudflared/config.yml`) has that tunnel id or
credentials file. A process this cannot resolve is reported as unknown, so the
installer warns instead of guessing.
"""
from __future__ import annotations

import base64
import json
import os
import pwd
import re
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from guard_service import UUID_RE, Run, default_run

APPROVAL, OTHER, UNKNOWN = "approval", "other", "unknown"
DEFAULT_CONFIG = "~/.cloudflared/config.yml"
MAX_CONFIG = 256 * 1024
NOT_CONNECTORS = {"access", "update", "version", "login", "help"}
CONFIG_KEY_RE = re.compile(r"""^(tunnel|credentials-file)\s*:\s*["']?([^"'#\s]+)""", re.MULTILINE)

Reader = Callable[[str], Optional[str]]


@dataclass(frozen=True)
class Connector:
    pid: int
    uid: int
    command: str
    verdict: str
    reason: str


def parse_ps(text: str) -> List[Tuple[int, int, str]]:
    """(pid, uid, command) per line of `ps -o pid=,uid=,command=` output."""
    found = []
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            found.append((int(parts[0]), int(parts[1]), parts[2]))
    return found


def is_cloudflared(command: str) -> bool:
    return os.path.basename(command.split(None, 1)[0]) == "cloudflared" if command.strip() else False


def read_small(path: str) -> Optional[str]:
    """A config or credentials file's text, or None when it is unreadable or too large."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_CONFIG + 1)
    except OSError:
        return None
    if len(data) > MAX_CONFIG:
        return None
    return data.decode("utf-8", "replace")


def option(args: Sequence[str], name: str) -> Optional[str]:
    """Value of `--name value`, `--name=value` or the single-dash forms cloudflared also accepts."""
    for i, arg in enumerate(args):
        for flag in (f"--{name}", f"-{name}"):
            if arg == flag and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(flag + "="):
                return arg[len(flag) + 1:]
    return None


def _expand(path: str, home: Optional[str]) -> Optional[str]:
    if path == "~" or path.startswith("~/"):
        if not home:
            return None
        path = home + path[1:]
    return os.path.normpath(path) if os.path.isabs(path) else None


def _token_tunnel(token: str) -> Optional[str]:
    try:
        value = json.loads(base64.b64decode(token + "=" * (-len(token) % 4))).get("t")
    except (ValueError, AttributeError):
        return None
    return value.lower() if isinstance(value, str) and UUID_RE.match(value.lower()) else None


def _creds_tunnel(path: Optional[str], read: Reader) -> Optional[str]:
    text = read(path) if path else None
    try:
        value = json.loads(text).get("TunnelID") if text else None
    except (ValueError, AttributeError):
        return None
    return value.lower() if isinstance(value, str) and UUID_RE.match(value.lower()) else None


def _first_positional(args: Sequence[str]) -> Optional[str]:
    return next((arg for arg in args[1:] if not arg.startswith("-")), None)


def classify(command: str, tunnel_id: str, credentials_file: str, home: Optional[str],
             read: Reader = read_small) -> Tuple[str, str]:
    """(verdict, reason) for one cloudflared command line."""
    tid = tunnel_id.lower()
    creds = os.path.normpath(credentials_file)
    args = command.split()
    if _first_positional(args) in NOT_CONNECTORS:
        return OTHER, f"`cloudflared {_first_positional(args)}` is not a tunnel connector"
    if any(tid in arg.lower() for arg in args):
        return APPROVAL, f"the command line names the approval tunnel id {tid}"
    for arg in args:
        value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        if _expand(value, home) == creds:
            return APPROVAL, f"the command line names the approval credentials file {creds}"
    token = option(args, "token")
    if token is not None:
        found = _token_tunnel(token)
        if found is None:
            return UNKNOWN, "it runs with a --token this check cannot decode"
        return (APPROVAL, "its --token is for the approval tunnel") if found == tid else \
            (OTHER, f"its --token is for tunnel {found}")
    cred_arg = option(args, "credentials-file") or option(args, "cred-file")
    if cred_arg is not None:
        found = _creds_tunnel(_expand(cred_arg, home), read)
        if found:
            return (APPROVAL, f"{cred_arg} is for the approval tunnel") if found == tid else \
                (OTHER, f"its credentials file {cred_arg} is for tunnel {found}")
    config_arg = option(args, "config")
    config = _expand(config_arg or DEFAULT_CONFIG, home)
    if config is None:
        return UNKNOWN, f"cannot resolve its config path {config_arg or DEFAULT_CONFIG}"
    text = read(config)
    if text is None:
        return UNKNOWN, f"cannot read its config {config}"
    values = dict(CONFIG_KEY_RE.findall(text))
    if "credentials-file" in values and _expand(values["credentials-file"], home) == creds:
        return APPROVAL, f"its config {config} uses the approval credentials file"
    tunnel = values.get("tunnel", "").lower()
    if tunnel == tid:
        return APPROVAL, f"its config {config} has tunnel {tid}"
    if UUID_RE.match(tunnel):
        return OTHER, f"its config {config} has tunnel {tunnel}"
    found = _creds_tunnel(_expand(values["credentials-file"], home), read) if "credentials-file" in values else None
    if found:
        return (APPROVAL, f"its config {config} uses credentials for the approval tunnel") if found == tid else \
            (OTHER, f"its config {config} uses credentials for tunnel {found}")
    return UNKNOWN, f"its config {config} has no tunnel id (tunnel: {tunnel or 'missing'})"


def _home(uid: int) -> Optional[str]:
    try:
        return pwd.getpwuid(uid).pw_dir
    except KeyError:
        return None


def find_connectors(tunnel_id: str, credentials_file: str, exclude_uids: Iterable[Optional[int]] = (),
                    run: Run = default_run, home_of: Callable[[int], Optional[str]] = _home,
                    read: Reader = read_small) -> List[Connector]:
    """Every cloudflared process outside `exclude_uids`, with a verdict for the approval tunnel."""
    out = run(["/bin/ps", "-axww", "-o", "pid=,uid=,command="])
    skip = {uid for uid in exclude_uids if uid is not None}
    found = []
    for pid, uid, command in parse_ps(out.stdout):
        if uid in skip or not is_cloudflared(command):
            continue
        home = home_of(uid)
        verdict, reason = classify(command, tunnel_id, os.path.expanduser(credentials_file), home, read)
        found.append(Connector(pid, uid, command, verdict, reason))
    return found


def report(found: Sequence[Connector]) -> Tuple[List[str], List[str]]:
    """(problems, warnings): approval connectors block, unresolvable ones only warn."""
    problems = [f"pid {c.pid} (uid {c.uid}) is a second connector for the approval tunnel: {c.reason}. "
                f"Stop it (kill {c.pid}, or tmux kill-session -t eos-approve-tunnel) and rerun. Command: {c.command}"
                for c in found if c.verdict == APPROVAL]
    warnings = [f"cloudflared pid {c.pid} (uid {c.uid}) may be an approval connector: {c.reason}. "
                f"Check it yourself. Command: {c.command}"
                for c in found if c.verdict == UNKNOWN]
    return problems, warnings
