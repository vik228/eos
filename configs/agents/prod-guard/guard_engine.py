"""Harness-agnostic prod write guard engine.

`evaluate(tool_name, tool_input, cfg, ctx)` returns a Decision:

- allow: the call is not a guarded write.
- needs_approval: a guarded write; allowed once only with a matching approval.
- deny: never allowed, not even with approval (touches the approval machinery
  or the guard config).

Harness adapters translate the Decision into their own hook output. The CLI
form (`python3 guard_engine.py`) reads {"tool_name", "tool_input", "cwd"} on
stdin and prints the Decision as JSON, so any harness can shell out to it.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from guard_approval import action_id, consume, record_pending, state_dir  # noqa: E402
from guard_config import GuardConfig, config_path, load_config  # noqa: E402
from guard_mcp import mcp_reason  # noqa: E402
from guard_shell import ShellAnalyzer, ShellContext  # noqa: E402

PATH_FIELDS = ("file_path", "path", "notebook_path", "pattern")
FILE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "bash", "shell", "exec_command", "local_shell"}
# Approval state and approval commands, current and legacy names.
PROTECTED_RE = re.compile(r"prod-guard[/\\](approval|pending|audit)|eos-prod-guard-approve|prod-write-approv(?:al|e)")


@dataclass
class Decision:
    kind: str  # allow | needs_approval | deny
    reason: str = ""
    action_id: str = ""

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
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool_name in SHELL_TOOLS or tool_name.startswith("mcp__"):
        scanned = tool_input
    else:
        # File tools: only the target path matters, so the guard source itself stays editable.
        scanned = {k: tool_input.get(k) for k in PATH_FIELDS}
    if PROTECTED_RE.search(json.dumps(scanned, ensure_ascii=False)):
        return Decision("deny", "the call touches the prod guard approval state or approval command")
    config_name = cfg.path.name if cfg.path else ".prod-guard.local.json"
    if tool_name in FILE_WRITE_TOOLS:
        target = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        if target and cfg.path and _same_path(target, cfg.path, ctx.cwd):
            return Decision("deny", "the call edits the prod guard config")
        return Decision("allow")

    reason = None
    if tool_name in SHELL_TOOLS:
        command = _command_text(tool_input)
        if config_name in command:
            reason = "the command touches the prod guard config"
        else:
            reason = ShellAnalyzer(cfg, ctx).analyze(command)
    elif tool_name.startswith("mcp__"):
        reason = mcp_reason(tool_name, tool_input, cfg,
                            lambda text: ShellAnalyzer(cfg, ctx).analyze(text))
    if reason is None:
        return Decision("allow")
    if cfg.strict:
        reason = f"{reason} [failing closed: {cfg.error}]"
    return Decision("needs_approval", reason, action_id(tool_name, tool_input))


def _same_path(raw: str, config: Path, cwd: Path) -> bool:
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve() == config.resolve()
    except OSError:
        return path.name == config.name


def gate(tool_name: str, tool_input: object, cfg: GuardConfig, ctx: ShellContext,
         env=None) -> Decision:
    """Evaluate and apply the approval step. Returns allow or deny only.

    A needs_approval call is allowed once when a matching approval exists
    (reason starts with "approved:"); otherwise it is recorded as pending and
    denied, with action_id set so the adapter can print the approve command.
    """
    decision = evaluate(tool_name, tool_input, cfg, ctx)
    if decision.kind != "needs_approval":
        return decision
    state = state_dir(os.environ if env is None else env)
    if consume(state, decision.action_id):
        return Decision("allow", f"approved: {decision.reason}", decision.action_id)
    record_pending(state, tool_name, tool_input, decision.reason)
    return Decision("deny", decision.reason, decision.action_id)


def main(argv: list) -> int:
    """CLI for other harnesses: stdin {"tool_name","tool_input","cwd"} -> Decision JSON.

    Default prints the raw evaluation; --gate also applies the approval step.
    """
    data = json.load(sys.stdin)
    cfg = load_config(config_path(os.environ))
    ctx = make_context(data.get("cwd"))
    name, tool_input = data.get("tool_name", ""), data.get("tool_input") or {}
    if argv[:1] == ["--gate"]:
        decision = gate(name, tool_input, cfg, ctx)
    else:
        decision = evaluate(name, tool_input, cfg, ctx)
    print(json.dumps(decision.to_dict()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
