"""Harness-agnostic prod write guard engine.

`evaluate(tool_name, tool_input, cfg, ctx)` returns a Decision:

- allow: the call is not a guarded write.
- needs_approval: looks like a guarded write. `gate` lets the verdict agent
  check it first (guard_verdict); unless that proves a read, it is allowed once
  only with a valid phone passkey approval for this exact call.
- deny: never allowed, not even with approval (touches the approval state,
  the passkey staging file, the guard config, or the install/registration
  commands).

`gate` applies the approval step. Harness adapters translate the Decision into
their own hook output. The CLI form (`python3 guard_engine.py`) reads
{"tool_name", "tool_input", "cwd"} on stdin and prints the Decision as JSON, so
any harness can shell out to it; `--gate` also applies approvals and runs only
from a root-owned install.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from guard_approval import (action_id, approval_ttl, consume, log_event, mark_notified, request_approval,  # noqa: E402
                            short_id, state_dir, wait_for_approval)
from guard_config import (DEFAULT_CONFIG_NAME, GuardConfig, config_path, is_installed, load_config,  # noqa: E402
                          passkey_path)
from guard_mcp import mcp_reason  # noqa: E402
from guard_profile import resolve_profile  # noqa: E402
from guard_shell import ShellAnalyzer, ShellContext, HumanOnlyInvocation, InteractiveShellDenied  # noqa: E402
from guard_verdict import VERDICT_ENV, Verdict, make_judge  # noqa: E402
from guard_webauthn import Passkey, WebAuthnError, parse_passkey  # noqa: E402

PATH_FIELDS = ("file_path", "path", "notebook_path", "pattern")
FILE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "bash", "shell", "exec_command", "local_shell"}
# Approval state and the passkey staging file, for every tool. Signatures make
# forged state useless; this keeps agents from touching it by accident.
PROTECTED_STATE_RE = re.compile(
    r"prod-guard[/\\](approval|pending|assertions|used|audit)|\.prod-guard\.passkey|prod-write-approval"
    r"|plugins[/\\]eos-prod-guard\.js")


@dataclass
class Decision:
    kind: str  # allow | needs_approval | deny
    reason: str = ""
    action_id: str = ""
    approval_url: str = ""
    expires_at: int = 0
    waited: bool = False  # the hook waited for the phone and got no usable approval
    protected: bool = False  # touches the guard's own config: only the phone may allow it

    def to_dict(self) -> dict:
        return asdict(self)


def current_kube_context() -> Optional[str]:
    try:
        out = subprocess.run(["kubectl", "config", "current-context"], capture_output=True,
                             text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def make_context(cwd: Optional[str], env=None) -> ShellContext:
    env = dict(os.environ if env is None else env)
    return ShellContext(cwd=Path(cwd or os.getcwd()), env=env,
                        home=Path(env.get("HOME") or os.path.expanduser("~")).resolve(),
                        kube_context=current_kube_context)


def _command_text(tool_input: dict) -> str:
    command = tool_input.get("command", tool_input.get("cmd", ""))
    if isinstance(command, list):
        return " ".join(str(c) for c in command)
    return command if isinstance(command, str) else ""


def evaluate(tool_name: str, tool_input: object, cfg: GuardConfig, ctx: ShellContext) -> Decision:
    if tool_name == 'apply_patch':
        patch = tool_input if isinstance(tool_input, str) else (tool_input or {}).get('command', (tool_input or {}).get('input', (tool_input or {}).get('patch', '')))
        targets = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', patch, re.M)
        for target in targets:
            path = str((ctx.cwd / Path(target).expanduser()).resolve())
            if (any(part in path for part in ('/configs/agents/prod-guard/',
                    '/usr/local/libexec/eos-prod-guard', '/var/db/eos-prod-guard',
                    '/etc/codex/', '/Library/Application Support/ClaudeCode/',
                    '/Library/LaunchDaemons/', '/managed-settings', '/hooks/'))
                    or Path(path).name in {'hooks.json', 'settings.json', 'settings.local.json',
                        '.prod-guard.local.json', '.prod-guard.passkey.json',
                        'eos-prod-guard-install', 'eos-prod-guard-server'}
                    or (cfg.path and Path(path) == cfg.path.resolve())):
                return Decision('deny', 'the patch changes guard code or protected configuration')
        return Decision('allow')
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool_name in SHELL_TOOLS or tool_name.startswith("mcp__"):
        scanned = tool_input
    else:
        # File tools: only the target path matters, so the guard source itself stays editable.
        scanned = {k: tool_input.get(k) for k in PATH_FIELDS}
    text = json.dumps(scanned, ensure_ascii=False)
    installed_target = any(p in text for p in (
        "/usr/local/libexec/eos-prod-guard", "/var/db/eos-prod-guard",
        "/Library/Application Support/ClaudeCode", "/Library/LaunchDaemons/"))
    if PROTECTED_STATE_RE.search(text) or installed_target:
        return Decision("deny", "the call touches the prod guard approval state, passkey, or human-only commands")
    # The checkout's config name; an installed config is root-owned and needs no shell rule.
    config_names = {DEFAULT_CONFIG_NAME}
    if cfg.path and not is_installed(cfg.path.parent):
        config_names.add(cfg.path.name)
    if tool_name in FILE_WRITE_TOOLS:
        target = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        if target and cfg.path and _same_path(target, cfg.path, ctx.cwd):
            return Decision("deny", "the call edits the prod guard config")
        return Decision("allow")

    reason, protected = None, False
    if tool_name in SHELL_TOOLS:
        command = _command_text(tool_input)
        if not command.strip() and tool_input.get('tty'):
            return Decision('deny', 'bare interactive shell with tty')
        if any(name in command for name in config_names):
            reason, protected = "the command touches the prod guard config", True
        else:
            try:
                reason = ShellAnalyzer(cfg, replace(ctx, tty=bool(tool_input.get('tty')))).analyze(command)
            except HumanOnlyInvocation as exc:
                return Decision("deny", f"human-only command: {exc}")
            except InteractiveShellDenied as exc:
                return Decision('deny', str(exc))
    elif tool_name.startswith("mcp__"):
        try:
            reason = mcp_reason(tool_name, tool_input, cfg,
                                lambda text: ShellAnalyzer(cfg, ctx).analyze(text))
        except (HumanOnlyInvocation, InteractiveShellDenied) as exc:
            return Decision('deny', str(exc))
    if reason is None:
        return Decision("allow")
    if cfg.strict:
        reason = f"{reason} [failing closed: {cfg.error}]"
    return Decision("needs_approval", reason, action_id(tool_name, tool_input), protected=protected)


def _same_path(raw: str, config: Path, cwd: Path) -> bool:
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve() == config.resolve()
    except OSError:
        return path.name == config.name


def load_passkey(path: Path) -> Optional[Passkey]:
    try:
        return parse_passkey(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, WebAuthnError):
        return None


def default_notify(cfg: GuardConfig, url: str, short: str, reason: str) -> bool:
    from guard_notify import send
    return send(cfg.approval.notifier, url, short, reason)


def judged(judge: Callable, state: Path, tool_name: str, tool_input: object, decision: Decision) -> Verdict:
    """The verdict, written to the audit log. A read that cannot be logged does not count."""
    started = time.monotonic()
    try:
        verdict = judge(tool_name, tool_input, decision.reason)
        kind = verdict.kind
    except Exception as exc:
        verdict, kind = Verdict("unsure", "failed", type(exc).__name__), "unsure"
    try:
        log_event(state, "verdict", action_id=decision.action_id, tool_name=tool_name, static=decision.reason,
                  verdict=kind, note=verdict.note, why=verdict.reason, seconds=round(time.monotonic() - started, 1))
    except OSError:
        return Verdict("unsure", "not logged") if kind == "read" else verdict
    return verdict


def gate(tool_name: str, tool_input: object, cfg: GuardConfig, ctx: ShellContext,
         passkey: Optional[Passkey], env=None, notify: Callable = default_notify,
         now: Optional[float] = None, source: Optional[dict] = None, wait: bool = False,
         clock: Callable = time.time, sleep: Callable = time.sleep, resume: Optional[dict] = None,
         judge: Optional[Callable] = None) -> Decision:
    """Evaluate and apply the approval step. Returns allow or deny only.

    A needs_approval call is allowed once when a valid passkey assertion for
    this exact call exists (reason starts with "approved:"). Otherwise `judge`
    (guard_verdict) looks at it: only its `read` allows the call (reason starts
    with "verified read:"). It is not asked about calls that are allowed or
    denied outright, or that touch the guard's own config. After that a
    pending request is recorded, a notification is sent the first time, and
    the call is denied with the approval URL.

    With `wait`, and only when the phone was notified, the call is held until
    the user approves (then it is allowed, so the agent just continues) or the
    hold ends (then it is denied). `source` names the agent and project for the
    approval page; it is shown as unverified and never signed. `resume` is what
    guard_resume needs to reopen the session if it closes before the approval.
    """
    fixed_now, now = now, clock() if now is None else now
    decision = evaluate(tool_name, tool_input, cfg, ctx)
    if decision.kind != "needs_approval":
        return decision
    env = os.environ if env is None else env
    state = state_dir(env)
    aid = decision.action_id
    if env.get(VERDICT_ENV):  # the verdict agent itself, or someone posing as it: no approval, request or agent
        return Decision("deny", f"{decision.reason}; not available inside a verdict check")
    paired = (cfg.approval is not None and passkey is not None
              and (passkey.rp_id, passkey.origin) == (cfg.approval.rp_id, cfg.approval.origin))
    status = consume(state, tool_name, tool_input, passkey, now) if paired else "none"
    if status == "approved":
        return Decision("allow", f"approved: {decision.reason}", aid)
    if judge is not None and not decision.protected and not cfg.strict:
        verdict = judged(judge, state, tool_name, tool_input, decision)
        if verdict.kind == "read":
            return Decision("allow", f"verified read: {decision.reason}", aid)
        decision = replace(decision, reason=f"{decision.reason} [verdict agent: {verdict.note}]")
        now = clock() if fixed_now is None else fixed_now  # the request's lifetime starts after the check
    if cfg.approval is None or passkey is None:
        missing = "approval settings" if cfg.approval is None else "registered passkey"
        return Decision("deny", f"{decision.reason}; phone approval is unavailable (no {missing})", aid)
    if not paired:
        return Decision("deny", f"{decision.reason}; the passkey was registered for another origin", aid)
    entry, created = request_approval(state, tool_name, tool_input, decision.reason,
                                      approval_ttl(cfg.approval.ttl_seconds, tool_name, tool_input), now, source, resume)
    url = f"{cfg.approval.origin}/r/{entry['nonce']}"
    if created:
        try:
            if notify(cfg, url, short_id(aid), decision.reason):
                mark_notified(state, entry)
                log_event(state, "notified", action_id=aid)
        except Exception as exc:  # a failed notification never allows anything
            log_event(state, "notify_failed", action_id=aid, error=f"{type(exc).__name__}: {exc}")
    if wait and entry.get("notified") is True:
        status = wait_for_approval(state, tool_name, tool_input, passkey, entry, clock, sleep)
        if status == "approved":
            return Decision("allow", f"approved: {decision.reason}", aid)
        log_event(state, "wait_ended", action_id=aid, nonce=entry["nonce"], why=status)
        return Decision("deny", f"{decision.reason} (phone approval {status})", aid, waited=True)
    reason = decision.reason if status == "none" else f"{decision.reason} (previous approval {status})"
    return Decision("deny", reason, aid, approval_url=url, expires_at=entry["expires_at"])


def main(argv: list) -> int:
    """CLI for other harnesses: stdin {"tool_name","tool_input","cwd"} -> Decision JSON.

    Default prints the raw evaluation (a dry run, safe from the repo). --gate
    also applies approvals and refuses to run unless this is a root-owned
    install that the current user cannot change.
    """
    gating = argv[:1] == ["--gate"]
    if gating:
        from guard_integrity import install_problems
        problems = install_problems(Path(__file__).resolve().parent)
        if problems:
            sys.stderr.write("PROD WRITE GUARD: refusing to run from a changeable install:\n  "
                             + "\n  ".join(problems[:10]) + "\n")
            return 2
    data = json.load(sys.stdin)
    cfg = load_config(config_path(os.environ))
    ctx = make_context(data.get("cwd"))
    name, tool_input = data.get("tool_name", ""), data.get("tool_input") or {}
    if gating:
        judge = make_judge(cfg, ctx.cwd, resolve_profile("", os.environ), os.environ)
        decision = gate(name, tool_input, cfg, ctx, load_passkey(passkey_path(os.environ)), judge=judge)
    else:
        decision = evaluate(name, tool_input, cfg, ctx)
    print(json.dumps(decision.to_dict()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
