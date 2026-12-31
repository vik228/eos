#!/usr/bin/python3 -I
"""Codex PreToolUse adapter for the EOS prod write guard.

Runs only from the root-owned install made by `scripts/eos-prod-guard-install`
(default /usr/local/libexec/eos-prod-guard). Before importing any guard module
it checks that the install directory and the integrity module cannot be changed
by the current user, then checks every file, the config, the passkey, the
interpreter and their parent directories. Any problem fails closed (exit 2).

The engine decides; this file only maps the result:
allow            -> exit 0 with no output (normal permission rules still apply)
approved once    -> exit 0 with a systemMessage noting the approval was used
deny             -> permissionDecision deny
An approvable call waits here for the phone, so the agent continues by itself
after an approval. Without a delivered notification it is denied at once with
the approval link.
`--self-check` prints the install status for a human and exits 0 or 2.
"""
import json
import os
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Installed copies are flat; in the repo the engine sits next to the hooks dir.
ENGINE = HERE if (HERE / "guard_engine.py").is_file() else HERE.parents[1] / "prod-guard"


def preflight() -> list:
    """Stdlib-only check of what must be trusted before any guard import."""
    uid = os.geteuid()
    if uid == 0:
        return []
    problems = []
    for path in (HERE, ENGINE, ENGINE / "guard_integrity.py", Path(__file__)):
        try:
            st = os.lstat(path)
        except OSError as exc:
            problems.append(f"{path}: {exc.strerror}")
            continue
        if st.st_uid == uid or stat.S_ISLNK(st.st_mode) or os.access(path, os.W_OK):
            problems.append(f"{path} can be changed by the current user")
    return problems


def integrity_problems() -> list:
    problems = preflight()
    if problems:
        return problems
    sys.path.insert(0, str(ENGINE))
    from guard_integrity import install_problems
    return install_problems(ENGINE, extra=[Path(__file__).resolve()])


def fail_closed(problems: list) -> None:
    shown = "\n  ".join(problems[:10]) + ("\n  ..." if len(problems) > 10 else "")
    sys.stderr.write("PROD WRITE GUARD: refusing to run from a changeable install; failing closed. "
                     "Reinstall with `sudo scripts/eos-prod-guard-install` (docs/PROD_WRITE_GUARD.md).\n  "
                     f"{shown}\n")
    sys.exit(2)


def emit_deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))


def deny_message(decision) -> str:
    if not decision.action_id:
        return f"PROD WRITE GUARD: {decision.reason}. This is never approvable from an agent."
    head = (f"PROD WRITE GUARD: {decision.reason}. Default is DENY. Tell the user exactly what this "
            f"changes, the risks, and whether it is reversible.")
    if decision.waited:
        return (f"{head} The user was asked on their phone and the call did not run (request "
                f"{decision.action_id[:12]}). Do not retry on your own: tell the user, and retry the identical "
                f"command only when they ask. A retry sends them a new request.")
    if not decision.approval_url:
        return f"{head} Phone approval is not set up, so the user must run it themselves outside the agent."
    import time
    until = time.strftime("%H:%M", time.localtime(decision.expires_at))
    return (f"{head} Only the user can approve this exact call, on their phone with a passkey: "
            f"{decision.approval_url} (request {decision.action_id[:12]}, single use, expires {until}). "
            f"After they approve, retry with the identical command and arguments; only a Bash description "
            f"or timeout may differ, any other change needs a new approval. Never try to approve it yourself.")


def request_source(data: dict) -> dict:
    """Who is asking, for the approval page. Shown there as not verified."""
    tool_input = data.get("tool_input")
    note = tool_input.get("description") if isinstance(tool_input, dict) else None
    return {"agent": "Codex", "project": os.path.basename(str(data.get("cwd") or "").rstrip("/")),
            "session": str(data.get("session_id") or "")[-8:], "note": note}


def self_check() -> None:
    problems = integrity_problems()
    if problems:
        fail_closed(problems)
    from guard_config import config_path, load_config, passkey_path
    from guard_engine import load_passkey
    cfg = load_config(config_path(os.environ))
    passkey = load_passkey(passkey_path(os.environ))
    from guard_approval import state_dir
    print(f"install: {ENGINE} (trusted)")
    print(f"state:   {state_dir(os.environ)}")
    print(f"config:  {'STRICT: ' + cfg.error if cfg.strict else 'ok'}")
    if cfg.approval:
        print(f"approval origin: {cfg.approval.origin} (notifier {cfg.approval.notifier.kind})")
    print(f"passkey: {passkey.fingerprint + ' for ' + passkey.rp_id if passkey else 'MISSING'}")
    from guard_verdict import status_line
    print(f"verdict: {status_line(cfg)}")
    sys.exit(0 if passkey and cfg.approval and not cfg.strict else 2)


def main() -> None:
    if sys.argv[1:] == ["--self-check"]:
        self_check()
    try:
        problems = integrity_problems()
        if problems:
            fail_closed(problems)
        from guard_config import config_path, load_config, passkey_path
        from guard_engine import gate, load_passkey, make_context
        from guard_profile import resolve_profile
        from guard_resume import resume_info
        from guard_verdict import make_judge

        data = json.load(sys.stdin)
        cfg = load_config(config_path(os.environ))
        ctx = make_context(data.get("cwd"))
        profile = resolve_profile("codex", os.environ, transcript=data.get("transcript_path"))
        decision = gate(data.get("tool_name", ""), data.get("tool_input") or {}, cfg,
                        ctx, load_passkey(passkey_path(os.environ)),
                        source=request_source(data), wait=True,
                        resume=resume_info("codex", data.get("session_id"), data.get("cwd"), os.environ, profile),
                        judge=make_judge(cfg, ctx.cwd, profile, os.environ))
    except SystemExit:
        raise
    except Exception as exc:  # fail closed on any guard error: exit 2 blocks the call
        sys.stderr.write(f"PROD WRITE GUARD: guard error ({type(exc).__name__}: {exc}); failing closed\n")
        sys.exit(2)
    if decision.kind == "allow":
        return
    emit_deny(deny_message(decision))


if __name__ == "__main__":
    main()
