"""Remote coding-agent session launcher and monitor for EOS MCP."""

from __future__ import annotations

import datetime as dt
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from eos_kb import launch_policy, run_limits

ALLOWED_AGENTS_BY_PROFILE: dict[str, frozenset[str]] = {
    "work": frozenset({"claude", "codex"}),
    "personal": frozenset({"claude", "codex", "gemini", "opencode"}),
}

DEFAULT_MAX_TURNS = 8
DEFAULT_MAX_TRANSCRIPT_BYTES = 900_000
DEFAULT_MAX_PARTS = 5

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PART_SUFFIX_RE = re.compile(r"\s*\(part\s+(\d+)\)\s*$", re.IGNORECASE)
# Model IDs such as `claude-opus-5-5`, `opus`, `claude-sonnet-5-5[1m]`, `gpt-5.1-codex`, `openai/o3`.
# A leading dash or whitespace is rejected so the value can never be parsed as another CLI flag.
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}$")
# Agents whose remote launch forwards `--model`. Other agents ignore the parameter.
MODEL_AGENTS: frozenset[str] = frozenset({"claude", "codex"})


class RemoteAgentError(ValueError):
    """Validation, isolation, or lifecycle error for remote agent sessions."""


def _normalize_model(model: str | None) -> str | None:
    """Return a validated model ID, or None when no model was requested."""
    if model is None:
        return None
    cleaned = str(model).strip()
    if not cleaned:
        return None
    if not _MODEL_RE.match(cleaned):
        raise RemoteAgentError(
            f"Invalid model '{cleaned}': use a model ID like 'claude-opus-5-5' or 'opus' "
            "(letters, digits, and . _ : / @ [ ] -; must not start with '-')."
        )
    return cleaned


def _eos_root() -> Path:
    return Path(os.environ.get("EOS_ROOT", str(Path.home() / "personal/eos"))).expanduser().resolve()


def _launch_policy() -> dict[str, Any] | None:
    policy, warning = launch_policy.load(_eos_root())
    if warning:
        print(warning, file=sys.stderr)
    return policy


def _setup_args(profile: str, agent: str, setup: Mapping[str, Any]) -> list[str]:
    """Lean start: harness flags for the "setup" of a task type. None of them turns hooks off.

    Codex has a proven switch for MCP servers only, so "tools" and "no_edit" apply to Claude.
    """
    keep = [] if setup.get("no_mcp") else setup.get("mcp")
    if agent == "codex":
        if keep is None:
            return []
        from eos_kb.comms.harness import codex_disable_args

        return codex_disable_args(keep, _codex_home(profile))
    args = [f"--tools={','.join(setup['tools'])}"] if "tools" in setup else []
    if setup.get("no_edit"):
        args.append("--disallowedTools=Edit,Write,NotebookEdit")
    if setup.get("no_mcp"):
        args.append("--strict-mcp-config")
    elif keep is not None:
        from eos_kb.comms.harness import known_servers

        denied = [{"serverName": n} for n in known_servers(_runs_root(profile) / "launch-mcp-servers.json")
                  if n not in keep]
        if denied:
            args += ["--settings", json.dumps({"deniedMcpServers": denied})]
    return args


def _apply_launch_policy(
    profile: str,
    agent: str,
    model: str | None,
    task_type: str | None,
    *,
    run_id: str,
    job: str | None,
    inherited: bool,
    lean: bool = True,
) -> tuple[str | None, list[str], list[str], str | None]:
    """Model, effort arguments, setup arguments and task type for one launch.

    Jobs and inherited models never fail for being off the list: nobody is there to retry. Only a
    blocked model is replaced by the default of the type, or refused when there is none.
    """
    policy = _launch_policy() if agent in MODEL_AGENTS else None
    if policy is None:
        return model, [], [], task_type
    if job:
        task_type = next((t for p, t in policy["jobs"].items() if fnmatch.fnmatch(job, p)), task_type)
    record = {"check": "agent_start", "harness": agent, "type": task_type, "run_id": run_id}
    chosen, effort, decision, reason = model, None, "allow", ""
    try:
        chosen, effort = launch_policy.pick(policy, agent, model, task_type)
    except launch_policy.Refusal as refusal:
        decision, reason = "refuse", str(refusal)
        if job or inherited:
            if not launch_policy.blocked(policy, model):
                decision = "would_refuse"
            elif task_type in policy["types"]:
                try:
                    chosen, effort = launch_policy.pick(policy, agent, None, task_type)
                    decision = "replaced"
                except launch_policy.Refusal:
                    pass
    if policy["mode"] == "report":
        decision, chosen, effort = ("would_refuse" if reason else "allow"), model, None
    launch_policy.log(**record, model=chosen or model, decision=decision, reason=reason.split(". ")[0][:160])
    if decision == "refuse":
        raise RemoteAgentError(reason)
    args: list[str] = []
    if effort:
        args = ["--effort", effort] if agent == "claude" else ["-c", f'model_reasoning_effort="{effort}"']
    setup: list[str] = []
    # Scheduled jobs bring their own arguments.
    if lean and not job and policy["mode"] == "enforce":
        setup = _setup_args(profile, agent, policy["types"].get(task_type, {}).get("setup", {}))
    return chosen, args, setup, task_type


def _last_context_tokens(profile: str, meta: dict[str, Any]) -> int:
    """Input tokens of the last model call in the session log, 0 when it cannot be read."""
    sid = str(meta.get("session_id") or "")
    codex = meta.get("agent") == "codex"
    if not sid:
        return 0
    if codex:
        path = _resolve_codex_rollout(_codex_home(profile).resolve(), sid, None)
    else:
        path = _claude_transcript_path(profile, sid)
    if path is None:
        return 0
    return run_limits.context_tokens(path, meta.get("agent"))


def _profile_workspace_root(profile: str) -> Path:
    home = Path(os.environ.get("HOME", str(Path.home())))
    if profile == "work":
        return Path(os.environ.get("EOS_WORK_ROOT", str(home / "work"))).expanduser().resolve()
    if profile == "personal":
        return Path(os.environ.get("EOS_PERSONAL_ROOT", str(home / "personal"))).expanduser().resolve()
    raise RemoteAgentError(f"Unsupported profile: {profile}")


def _runs_root(profile: str) -> Path:
    home = Path(os.environ.get("HOME", str(Path.home())))
    base = Path(
        os.environ.get("EOS_REMOTE_AGENTS_DIR", str(home / ".local/share/eos/kb/remote-agents"))
    ).expanduser()
    path = base / profile
    path.mkdir(parents=True, exist_ok=True)
    return path


def _default_cwd(profile: str) -> Path:
    ws_root = _profile_workspace_root(profile)
    if profile == "work":
        backend_dir = os.environ.get("EOS_BACKEND_DIR", "").strip()
        if backend_dir:
            cand = Path(backend_dir).expanduser().resolve()
            if cand.is_dir() and (cand == ws_root or cand.is_relative_to(ws_root)):
                return cand
    elif profile == "personal":
        for env_key in ("EOS_RESEARCH_DIR", "EOS_EOS_DIR"):
            val = os.environ.get(env_key, "").strip()
            if val:
                cand = Path(val).expanduser().resolve()
                if cand.is_dir() and (cand == ws_root or cand.is_relative_to(ws_root)):
                    return cand
        eos_dir = (ws_root / "eos").resolve()
        if eos_dir.is_dir():
            return eos_dir
    return ws_root


def _resolve_cwd(profile: str, cwd: str | None) -> Path:
    ws_root = _profile_workspace_root(profile)
    cleaned = (cwd or "").strip()
    if not cleaned or cleaned in {".", profile}:
        return _default_cwd(profile)
    raw = Path(cleaned).expanduser()
    candidate = raw.resolve() if raw.is_absolute() else (ws_root / raw).resolve()
    if candidate != ws_root and not candidate.is_relative_to(ws_root):
        raise RemoteAgentError(f"cwd '{cwd}' is outside the '{profile}' workspace root ({ws_root}).")
    if not candidate.is_dir():
        raise RemoteAgentError(f"cwd does not exist or is not a directory: {candidate}")
    return candidate


def _codex_home(profile: str) -> Path:
    """Profile-pinned CODEX_HOME so a run never inherits the other profile's account."""
    home = Path(os.environ.get("HOME", str(Path.home())))
    if profile == "work":
        return Path(os.environ.get("EOS_CODEX_WORK_HOME", str(home / ".codex-work"))).expanduser()
    if profile == "personal":
        return Path(os.environ.get("EOS_CODEX_PERSONAL_HOME", str(home / ".codex-personal"))).expanduser()
    raise RemoteAgentError(f"Unsupported profile: {profile}")


def _resume_command(profile: str, agent: str, session_id: str) -> str:
    """Local command that resumes this session in the profile-specific harness."""
    if agent == "claude":
        return f"claude-{profile} --resume {session_id}"
    if agent == "codex":
        return f"codex-{profile} resume {session_id}"
    if agent == "gemini":
        return f"gemini-eos --resume {session_id}"
    if agent == "opencode":
        return f"opencode-personal -s {session_id}"
    raise RemoteAgentError(f"Unsupported agent: {agent}")


def _ensure_agent_allowed(profile: str, agent: str) -> None:
    allowed = ALLOWED_AGENTS_BY_PROFILE.get(profile, frozenset())
    if agent not in allowed:
        raise RemoteAgentError(
            f"Agent '{agent}' is not permitted on '{profile}' profile. Allowed: {', '.join(sorted(allowed))}."
        )


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _slugify(value: str) -> str:
    return _SLUG_RE.sub("-", value.lower()).strip("-")[:32] or "session"


def _read_meta(run_dir: Path) -> dict[str, Any]:
    meta_path = run_dir / "meta.json"
    if not meta_path.is_file():
        raise RemoteAgentError(f"Unknown run_id: {run_dir.name}")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def _write_meta(run_dir: Path, meta: dict[str, Any]) -> None:
    meta_path = run_dir / "meta.json"
    tmp = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, meta_path)


def _build_agent_command(
    *,
    profile: str,
    agent: str,
    name: str,
    session_id: str,
    prompt: str,
    resume: bool = False,
    permission_mode: str | None = None,
    cwd: Path | None = None,
    model: str | None = None,
    skip_git_repo_check: bool = False,
    extra_args: Sequence[str] = (),
    added_env: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str], str]:
    """The harness command for one run. `extra_args` go before the prompt; `added_env` joins the env."""
    _ensure_agent_allowed(profile, agent)
    root = _eos_root()
    caller_env = dict(added_env or {})
    extra_env: dict[str, str] = {}
    more = list(extra_args)
    model_clean = _normalize_model(model)
    model_args = ["--model", model_clean] if model_clean else []
    if agent == "claude":
        script = root / "scripts" / f"claude-{profile}"
        extra_env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = os.environ.get(
            "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "0"
        )
        if permission_mode:
            extra_env["CLAUDE_PERMISSION_MODE"] = permission_mode
        if resume:
            cmd = [
                str(script),
                "--resume",
                session_id,
                *model_args,
                *more,
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--verbose",
            ]
        else:
            cmd = [
                str(script),
                "-n",
                name,
                "--session-id",
                session_id,
                *model_args,
                *more,
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--verbose",
            ]
        return cmd, {**extra_env, **caller_env}, _resume_command(profile, agent, session_id)

    if agent == "codex":
        # Each profile runs its own harness (codex-work / codex-personal), and
        # CODEX_HOME is pinned so the account, config, and session store
        # (rollouts used by `exec resume`) never cross profiles.
        script = root / "scripts" / f"codex-{profile}"
        extra_env["CODEX_HOME"] = str(_codex_home(profile))
        if cwd is not None:
            extra_env[f"CODEX_{profile.upper()}_DIR"] = str(cwd)
        skip_args = ["--skip-git-repo-check"] if skip_git_repo_check else []
        if resume:
            cmd = [str(script), "exec", *skip_args, "resume", session_id, *model_args, *more, "--json", prompt]
        else:
            cmd = [str(script), "exec", *skip_args, *model_args, *more, "--json", prompt]
        return cmd, {**extra_env, **caller_env}, _resume_command(profile, agent, session_id)

    if profile != "personal":
        raise RemoteAgentError(f"Agent '{agent}' is only allowed on the personal profile.")

    if agent == "gemini":
        script = root / "scripts" / "gemini-eos"
        if resume:
            cmd = [str(script), "--resume", session_id, "-p", prompt, "--output-format", "stream-json"]
        else:
            cmd = [str(script), "--session-id", session_id, "-p", prompt, "--output-format", "stream-json"]
        return cmd, extra_env, _resume_command(profile, agent, session_id)
    if agent == "opencode":
        script = root / "scripts" / "opencode-personal"
        if resume:
            cmd = [str(script), "run", "--session", session_id, "--format", "json", prompt]
        else:
            cmd = [str(script), "run", "--title", name, "--format", "json", prompt]
        return cmd, extra_env, _resume_command(profile, agent, session_id)
    raise RemoteAgentError(f"Unsupported agent: {agent}")


def _extract_native_session_id(agent: str, log_path: Path) -> str | None:
    if not log_path.is_file():
        return None
    for raw in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw_s = raw.strip()
        if not raw_s.startswith("{"):
            continue
        try:
            ev = json.loads(raw_s)
        except json.JSONDecodeError:
            continue
        if agent == "codex" and ev.get("type") == "thread.started" and ev.get("thread_id"):
            return str(ev["thread_id"])
        if agent == "opencode" and ev.get("sessionID"):
            return str(ev["sessionID"])
    return None


def _parse_agent_stream_events(
    agent: str, log_path: Path, max_entries: int | None = 40
) -> tuple[list[str], str | None]:
    if not log_path.is_file():
        return [], None
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: list[str] = []
    final_result: str | None = None
    for raw in lines:
        raw_s = raw.strip()
        if not raw_s:
            continue
        if not raw_s.startswith("{"):
            entries.append(raw_s[:300])
            continue
        try:
            ev = json.loads(raw_s)
        except json.JSONDecodeError:
            entries.append(raw_s[:300])
            continue
        ev_type = ev.get("type")
        if agent == "claude":
            if ev_type == "assistant":
                msg = ev.get("message") or {}
                for block in msg.get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text" and block.get("text"):
                        text = " ".join(str(block["text"]).split())
                        entries.append(f"[assistant] {text[:350]}")
                    elif btype == "tool_use":
                        tname = block.get("name", "tool")
                        tinput = block.get("input") or {}
                        brief_in = json.dumps(tinput, ensure_ascii=False)[:140]
                        entries.append(f"[tool:{tname}] {brief_in}")
            elif ev_type == "result":
                res_text = ev.get("result")
                if isinstance(res_text, str) and res_text.strip():
                    final_result = res_text.strip()
                    entries.append(f"[result] {' '.join(final_result.split())[:400]}")
            elif ev_type == "system" and ev.get("subtype") == "init":
                model = ev.get("model") or ""
                entries.append(f"[init] session={ev.get('session_id', '')} model={model}")
        elif agent == "codex":
            if ev_type == "thread.started" and ev.get("thread_id"):
                entries.append(f"[init] thread={ev['thread_id']}")
            elif ev_type == "item.completed":
                item = ev.get("item") or {}
                itype = item.get("type")
                if itype == "agent_message" and item.get("text"):
                    text = str(item["text"]).strip()
                    final_result = text
                    entries.append(f"[assistant] {' '.join(text.split())[:400]}")
                elif itype in {"command_execution", "mcp_tool_call", "file_change"}:
                    entries.append(f"[tool:{itype}] {json.dumps(item, ensure_ascii=False)[:160]}")
        elif agent == "opencode":
            part = ev.get("part") or {}
            if ev_type == "step_start" and ev.get("sessionID"):
                entries.append(f"[init] session={ev['sessionID']}")
            elif ev_type == "text" and part.get("text"):
                text = str(part["text"]).strip()
                final_result = text
                entries.append(f"[assistant] {' '.join(text.split())[:400]}")
            elif ev_type == "tool_use" or part.get("type") == "tool":
                entries.append(f"[tool] {json.dumps(part, ensure_ascii=False)[:160]}")
        elif agent == "gemini":
            if ev_type in {"message", "assistant", "result"}:
                text = str(ev.get("content") or ev.get("result") or ev.get("text") or "").strip()
                if text:
                    final_result = text
                    entries.append(f"[{ev_type}] {' '.join(text.split())[:400]}")
            elif ev_type == "init" and ev.get("session_id"):
                entries.append(f"[init] session={ev['session_id']}")
    if max_entries is None:
        return entries, final_result
    return entries[-max_entries:], final_result


def _parse_claude_stream_events(log_path: Path, max_entries: int | None = 40) -> tuple[list[str], str | None]:
    return _parse_agent_stream_events("claude", log_path, max_entries=max_entries)


def _read_cursor(run_dir: Path) -> int:
    path = run_dir / "cursor.txt"
    if not path.is_file():
        return 0
    try:
        return max(0, int(path.read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return 0


def _write_cursor(run_dir: Path, offset: int) -> None:
    (run_dir / "cursor.txt").write_text(f"{max(0, offset)}\n", encoding="utf-8")


def wait_remote_agent(
    profile: str,
    *,
    run_id: str | None = None,
    wait_seconds: int = 20,
) -> dict[str, Any]:
    resolved_id = _resolve_run_id(profile, run_id)
    run_dir = _runs_root(profile) / resolved_id
    capped_wait = max(0, min(int(wait_seconds), 45))
    deadline = time.monotonic() + capped_wait
    meta = _sync_live_state(run_dir)
    while meta.get("status") == "running" and time.monotonic() < deadline:
        time.sleep(0.5)
        meta = _sync_live_state(run_dir)

    log_path = run_dir / "output.log"
    agent = str(meta.get("agent") or "claude")
    all_events, final_result = _parse_agent_stream_events(agent, log_path, max_entries=None)

    cursor = _read_cursor(run_dir)
    new_events = all_events[cursor:]
    _write_cursor(run_dir, len(all_events))
    handoff = _read_handoff(run_dir)
    return {
        **meta,
        "handoff": handoff,
        "new_events": new_events[-40:],
        "total_events": len(all_events),
        "final_result": final_result,
    }


def _compose_remote_prompt(user_prompt: str, handoff_path: Path, *, is_followup: bool = False) -> str:
    header = "User reply to your previous turn:" if is_followup else "Task:"
    contract = (
        f"\n\n[Remote Session Handoff Contract]\n"
        f"You are running in a remote session monitored asynchronously by the user via MCP.\n"
        f"- Before ending this turn, ALWAYS write a JSON file at `{handoff_path}`.\n"
        f"- If you have ANY doubt, blocker, or decision that needs the user's input, DO NOT guess silently. "
        f"Write `{handoff_path}` with:\n"
        f'  {{"state": "needs_input", "summary": "<progress so far>", "questions": ["<clear question>"], "next_step": "<what you will do after reply>"}}\n'
        f"  and end your turn so the user can reply and resume this exact session.\n"
        f"- If the task is complete, write `{handoff_path}` with:\n"
        f'  {{"state": "completed", "summary": "<final outcome>", "questions": [], "next_step": ""}}\n'
        f'- In both cases also add "goal", "decisions" and "files" (changed or needed).\n'
    )
    return f"{header}\n{user_prompt}{contract}"


def _read_handoff(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "handoff.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _sync_live_state(run_dir: Path) -> dict[str, Any]:
    meta = _read_meta(run_dir)
    agent = str(meta.get("agent") or "claude")
    native_sid = _extract_native_session_id(agent, run_dir / "output.log")
    changed = False
    if native_sid and meta.get("session_id") != native_sid:
        meta["session_id"] = native_sid
        if agent in {"codex", "opencode"}:
            meta["resume_command"] = _resume_command(str(meta.get("profile") or ""), agent, native_sid)
        changed = True
    if meta.get("status") == "running":
        exit_file = run_dir / "exit_code"
        if exit_file.is_file():
            try:
                code = int(exit_file.read_text(encoding="utf-8").strip())
            except ValueError:
                code = -1
            meta["exit_code"] = code
            handoff = _read_handoff(run_dir)
            if code == 0 and handoff and (
                str(handoff.get("state") or "").lower() == "needs_input" or bool(handoff.get("questions"))
            ):
                meta["status"] = "needs_input"
            else:
                meta["status"] = "completed" if code == 0 else "failed"
            meta["ended_at"] = meta.get("ended_at") or _now_iso()
            changed = True
        elif not _pid_alive(meta.get("pid")):
            meta["status"] = "exited"
            meta["ended_at"] = meta.get("ended_at") or _now_iso()
            changed = True
    if changed:
        _write_meta(run_dir, meta)
    return meta


def _default_tmux_profile(profile: str) -> str:
    if profile == "work":
        return os.environ.get("EOS_MCP_WORK_TMUX_PROFILE", "backend").strip()
    if profile == "personal":
        return os.environ.get("EOS_MCP_PERSONAL_TMUX_PROFILE", "research").strip()
    return ""


def _tmux_session_exists(socket_name: str, session_name: str) -> bool:
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return False
    res = subprocess.run(
        [tmux_bin, "-L", socket_name, "has-session", "-t", session_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def _active_run_file(profile: str) -> Path:
    return _runs_root(profile) / "active_run.txt"


def set_active_run(profile: str, run_id: str) -> None:
    _active_run_file(profile).write_text(f"{run_id.strip()}\n", encoding="utf-8")


def get_active_run(profile: str) -> str | None:
    path = _active_run_file(profile)
    if not path.is_file():
        return None
    val = path.read_text(encoding="utf-8").strip()
    if not val or not _RUN_ID_RE.match(val) or not _run_owned_by(profile, _runs_root(profile) / val):
        return None
    return val


def _run_owned_by(profile: str, run_dir: Path) -> bool:
    """True only for a run directory directly inside this profile's registry and recorded for it."""
    root = _runs_root(profile).resolve()
    try:
        resolved = run_dir.resolve()
    except OSError:
        return False
    if resolved.parent != root or not (resolved / "meta.json").is_file():
        return False
    try:
        meta = json.loads((resolved / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(meta, dict) and meta.get("profile", profile) == profile


def _resolve_run_id(profile: str, selector: str | None) -> str:
    cleaned = (selector or "").strip()
    root = _runs_root(profile)
    if not cleaned:
        active = get_active_run(profile)
        if not active:
            raise RemoteAgentError(
                f"No active remote agent session for '{profile}'. Start one with agent_start or pass run_id."
            )
        return active

    # 1. Exact run_id directory match (plain names only: no path traversal into another profile)
    if _RUN_ID_RE.match(cleaned) and _run_owned_by(profile, root / cleaned):
        return cleaned

    # 2. Match by native session_id (exact or prefix), logical_name, or display name
    entries = [
        entry
        for entry in sorted(root.iterdir(), reverse=True)
        if entry.is_dir() and _run_owned_by(profile, entry)
    ]
    cleaned_cf = cleaned.casefold()
    # Exact session_id or exact name/logical_name match first
    for entry in entries:
        meta = _read_meta(entry)
        sid = str(meta.get("session_id") or "")
        name = str(meta.get("name") or "")
        logical = str(meta.get("logical_name") or name)
        if sid == cleaned or (len(cleaned) >= 6 and sid.startswith(cleaned)):
            return entry.name
        if name.casefold() == cleaned_cf or logical.casefold() == cleaned_cf:
            return entry.name

    # Substring match on name/logical_name/run_id
    for entry in entries:
        meta = _read_meta(entry)
        name = str(meta.get("name") or "")
        logical = str(meta.get("logical_name") or name)
        if cleaned_cf in name.casefold() or cleaned_cf in logical.casefold() or cleaned_cf in entry.name.casefold():
            return entry.name

    raise RemoteAgentError(f"Unknown session or run_id '{cleaned}' for profile '{profile}'.")


def _find_reusable_run(profile: str, *, name: str, cwd: Path, agent: str = "claude") -> str | None:
    root = _runs_root(profile)
    base_name = _PART_SUFFIX_RE.sub("", name).strip().casefold()
    for entry in sorted(root.iterdir(), reverse=True):
        if not entry.is_dir() or not _run_owned_by(profile, entry):
            continue
        meta = _sync_live_state(entry)
        if meta.get("status") == "stopped":
            continue
        if meta.get("agent") != agent:
            continue
        logical = _PART_SUFFIX_RE.sub("", str(meta.get("logical_name") or meta.get("name") or "")).strip().casefold()
        if logical == base_name and Path(str(meta.get("cwd") or "")).resolve() == cwd.resolve():
            return entry.name
    return None


def _claude_config_dir(profile: str) -> Path:
    if profile == "work":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude-work"))).expanduser()
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude-personal"))).expanduser()


def _claude_transcript_path(profile: str, session_id: str) -> Path | None:
    cfg = _claude_config_dir(profile)
    projects = cfg / "projects"
    if not projects.is_dir():
        return None
    for candidate in projects.glob(f"*/{session_id}.jsonl"):
        if candidate.is_file():
            return candidate
    return None


def _needs_rollover(profile: str, meta: dict[str, Any]) -> tuple[bool, str]:
    max_turns = int(os.environ.get("EOS_REMOTE_AGENT_MAX_TURNS", str(DEFAULT_MAX_TURNS)))
    max_bytes = int(os.environ.get("EOS_REMOTE_AGENT_MAX_BYTES", str(DEFAULT_MAX_TRANSCRIPT_BYTES)))
    turns = int(meta.get("turns", 1))
    if max_turns > 0 and turns >= max_turns:
        return True, f"reached {turns} turns (limit {max_turns})"
    transcript = _claude_transcript_path(profile, str(meta.get("session_id") or ""))
    if transcript is not None and max_bytes > 0:
        size = transcript.stat().st_size
        if size >= max_bytes:
            return True, f"transcript size {size // 1024} KB (limit {max_bytes // 1024} KB)"
    policy = _launch_policy()
    limit = policy["rollover_tokens"] if policy else 0
    used = _last_context_tokens(profile, meta) if limit > 0 else 0
    if limit > 0 and used >= limit:
        reason = f"context {used} tokens (limit {limit})"
        if policy and policy["mode"] == "enforce":
            return True, reason
        launch_policy.log(check="rollover", run_id=meta.get("run_id"), decision="would_rollover", reason=reason)
    return False, ""


def _build_rollover_prompt(prev_run_dir: Path, prev_meta: dict[str, Any], new_prompt: str, reason: str) -> str:
    handoff = _read_handoff(prev_run_dir) or {}
    summary = str(handoff.get("summary") or "").strip()
    questions = handoff.get("questions") or []
    next_step = str(handoff.get("next_step") or "").strip()
    prev_agent = str(prev_meta.get("agent") or "claude")
    _, last_result = _parse_agent_stream_events(prev_agent, prev_run_dir / "output.log", max_entries=15)

    lines = [
        f"[Context Rollover from Previous Session `{prev_meta['run_id']}` ({reason})]",
        f"- Logical session: {prev_meta.get('logical_name') or prev_meta.get('name')}",
        f"- Previous {prev_agent} session ID: {prev_meta.get('session_id')}",
        f"- Original goal: {prev_meta.get('goal') or prev_meta.get('prompt') or ''}",
    ]
    for key in ("goal", "decisions", "files"):
        if handoff.get(key):
            lines.append(f"- Handoff {key}: {json.dumps(handoff[key], ensure_ascii=False)[:800]}")
    if summary:
        lines.append(f"- Progress summary so far: {summary[:800]}")
    elif last_result:
        lines.append(f"- Last result: {last_result[:800]}")
    if questions:
        lines.append("- Previous open questions: " + "; ".join(str(q) for q in questions))
    if next_step:
        lines.append(f"- Planned next step: {next_step}")
    lines.extend(["", "[New User Instruction]", new_prompt])
    return "\n".join(lines)


def _mark_session_resumable_in_picker(profile: str, session_id: str) -> None:
    """Rewrite sdk-cli entrypoint to cli so -p sessions appear in Claude's /resume picker."""
    transcript = _claude_transcript_path(profile, session_id)
    if transcript is None:
        return
    try:
        raw = transcript.read_text(encoding="utf-8")
    except OSError:
        return
    updated = raw.replace('"entrypoint":"sdk-cli"', '"entrypoint":"cli"').replace('"entrypoint": "sdk-cli"', '"entrypoint": "cli"')
    if updated == raw:
        return
    tmp = transcript.with_suffix(".jsonl.tmp")
    tmp.write_text(updated, encoding="utf-8")
    os.replace(tmp, transcript)


def _promote_codex_sqlite(
    codex_home: Path, session_id: str, clean_name: str
) -> Path | None:
    """Promote a remote `codex exec` thread row to `cli` in `state_*.sqlite`."""
    rollout_from_db: Path | None = None
    for db_path in sorted(codex_home.glob("state_*.sqlite")):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(threads)").fetchall()}
            if "id" not in cols or "source" not in cols:
                continue
            select_cols = ["source"]
            for opt in ("rollout_path", "originator", "name"):
                if opt in cols:
                    select_cols.append(opt)
            row = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM threads WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                continue
            existing = dict(zip(select_cols, row))
            raw_rollout = str(existing.get("rollout_path") or "").strip()
            if raw_rollout:
                rollout_from_db = Path(raw_rollout)

            updates: list[str] = []
            params: list[Any] = []
            if existing.get("source") != "cli":
                updates.append("source = ?")
                params.append("cli")
            if "originator" in cols and existing.get("originator") in (None, "", "codex_exec"):
                updates.append("originator = ?")
                params.append("codex-tui")
            if "name" in cols and clean_name and not str(existing.get("name") or "").strip():
                updates.append("name = ?")
                params.append(clean_name)
            if updates:
                params.append(session_id)
                conn.execute(f"UPDATE threads SET {', '.join(updates)} WHERE id = ?", params)
                conn.commit()
        except sqlite3.Error:
            continue
        finally:
            if conn is not None:
                conn.close()
    return rollout_from_db


def _resolve_codex_rollout(codex_home: Path, session_id: str, db_candidate: Path | None) -> Path | None:
    if db_candidate is not None:
        try:
            resolved = db_candidate.expanduser().resolve()
            if resolved.is_file() and resolved.is_relative_to(codex_home):
                return resolved
        except OSError:
            pass
    sessions_dir = codex_home / "sessions"
    if not sessions_dir.is_dir():
        return None
    for match in sorted(sessions_dir.glob(f"**/rollout-*-{session_id}.jsonl")):
        if match.is_file():
            return match
    return None


def _promote_codex_rollout(rollout: Path) -> None:
    try:
        raw = rollout.read_text(encoding="utf-8")
    except OSError:
        return
    lines = raw.splitlines(keepends=True)
    if not lines:
        return
    first = lines[0]
    eol = "\r\n" if first.endswith("\r\n") else ("\n" if first.endswith("\n") else "")
    body = first[: len(first) - len(eol)] if eol else first
    try:
        obj = json.loads(body)
    except json.JSONDecodeError:
        return
    if not isinstance(obj, dict) or obj.get("type") != "session_meta":
        return
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return
    changed = False
    if payload.get("source") == "exec":
        payload["source"] = "cli"
        changed = True
    if payload.get("originator") == "codex_exec":
        payload["originator"] = "codex-tui"
        changed = True
    if not changed:
        return
    lines[0] = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + eol
    tmp = rollout.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    os.replace(tmp, rollout)


def _register_codex_session_name(codex_home: Path, session_id: str, clean_name: str) -> None:
    if not clean_name:
        return
    index_path = codex_home / "session_index.jsonl"
    last_name: str | None = None
    if index_path.is_file():
        try:
            for raw in index_path.read_text(encoding="utf-8").splitlines():
                s = raw.strip()
                if not s:
                    continue
                try:
                    entry = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict) and entry.get("id") == session_id:
                    last_name = str(entry.get("thread_name") or "")
        except OSError:
            return
    if last_name == clean_name:
        return
    record = json.dumps(
        {"id": session_id, "thread_name": clean_name, "updated_at": _now_iso()},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    with index_path.open("a", encoding="utf-8") as fh:
        fh.write(record + "\n")


def _mark_codex_session_resumable_in_picker(
    profile: str, session_id: str, *, name: str | None = None
) -> None:
    """Promote this remote `codex exec` thread so it appears in Codex's `/resume` picker."""
    sid = (session_id or "").strip()
    if not sid:
        return
    codex_home = _codex_home(profile).resolve()
    if not codex_home.is_dir():
        return
    clean_name = (name or "").strip()
    rollout_candidate = _promote_codex_sqlite(codex_home, sid, clean_name)
    rollout = _resolve_codex_rollout(codex_home, sid, rollout_candidate)
    if rollout is not None:
        _promote_codex_rollout(rollout)
    _register_codex_session_name(codex_home, sid, clean_name)


def _trigger_kb_capture(profile: str, session_id: str) -> None:
    if os.environ.get("EOS_REMOTE_AGENTS_SKIP_CAPTURE") == "1":
        return
    transcript = _claude_transcript_path(profile, session_id)
    if transcript is None:
        return
    root = _eos_root()
    capture_script = root / "scripts" / "eos-kb-capture"
    if not (capture_script.is_file() and os.access(capture_script, os.X_OK)):
        return
    kb_root = (
        os.environ.get("EOS_WORK_KNOWLEDGE_ROOT", str(Path.home() / "work/knowledge"))
        if profile == "work"
        else os.environ.get("EOS_PERSONAL_KNOWLEDGE_ROOT", str(Path.home() / "personal/knowledge"))
    )
    env = os.environ.copy()
    env["EOS_CAPTURE_AGENT"] = "claude"
    env["EOS_CAPTURE_PROFILE"] = profile
    env["EOS_CAPTURE_KB_ROOT"] = str(Path(kb_root).expanduser())
    env["EOS_CAPTURE_WORKSPACE_ROOT"] = str(_profile_workspace_root(profile))
    subprocess.Popen(
        [str(capture_script), "SessionEnd", str(transcript)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def _ensure_tmux_profile_running(socket_name: str, session_name: str, cwd: Path) -> bool:
    if _tmux_session_exists(socket_name, session_name):
        return True
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return False
    ws_script = _eos_root() / "scripts" / "eos-workspace"
    if ws_script.is_file() and os.access(ws_script, os.X_OK):
        env = os.environ.copy()
        env["EOS_NO_ATTACH"] = "1"
        env["EOS_WORKSPACE_FORCE_TMUX"] = "1"
        subprocess.run(
            [str(ws_script), session_name],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if _tmux_session_exists(socket_name, session_name):
            return True
    # Fallback: start a clean detached tmux session on the EOS socket
    res = subprocess.run(
        [tmux_bin, "-L", socket_name, "new-session", "-d", "-s", session_name, "-c", str(cwd)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0 and _tmux_session_exists(socket_name, session_name)


def start_remote_agent(
    profile: str,
    *,
    name: str,
    prompt: str,
    cwd: str | None = None,
    agent: str = "claude",
    permission_mode: str | None = None,
    tmux_profile: str | None = None,
    session: str | None = None,
    reuse_existing: bool = True,
    force_new: bool = False,
    parent_run_id: str | None = None,
    logical_name: str | None = None,
    part: int = 1,
    auto_parts: int = 1,
    command_override: list[str] | None = None,
    model: str | None = None,
    skip_git_repo_check: bool = False,
    extra_args: Sequence[str] = (),
    extra_env: Mapping[str, str] | None = None,
    task_type: str | None = None,
    job: str | None = None,
    inherited: bool = False,
    goal: str | None = None,
) -> dict[str, Any]:
    agent_clean = (agent or "claude").strip().lower()
    _ensure_agent_allowed(profile, agent_clean)
    model_clean = _normalize_model(model)
    name_clean = (name or "").strip()
    prompt_clean = (prompt or "").strip()
    if not name_clean:
        raise RemoteAgentError("name must be non-empty so the session can be identified later.")
    if not prompt_clean:
        raise RemoteAgentError("prompt must be non-empty.")

    # Continue an explicitly requested session or an existing logical session with the same name
    if not force_new and command_override is None:
        if session and session.strip():
            return followup_remote_agent(profile, run_id=session.strip(), prompt=prompt_clean, model=model_clean)
        if reuse_existing:
            resolved_cwd_check = _resolve_cwd(profile, cwd)
            existing_id = _find_reusable_run(profile, name=name_clean, cwd=resolved_cwd_check, agent=agent_clean)
            if existing_id:
                return followup_remote_agent(profile, run_id=existing_id, prompt=prompt_clean, model=model_clean)

    resolved_cwd = _resolve_cwd(profile, cwd)
    base_logical = (logical_name or _PART_SUFFIX_RE.sub("", name_clean)).strip()

    session_id = str(uuid.uuid4())
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{ts}-{_slugify(name_clean)}-{session_id[:6]}"
    model_clean, policy_args, setup_args, task_type = _apply_launch_policy(
        profile, agent_clean, model_clean, task_type, run_id=run_id, job=job, inherited=inherited
    )
    run_dir = _runs_root(profile) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    handoff_path = run_dir / "handoff.json"
    full_prompt = _compose_remote_prompt(prompt_clean, handoff_path, is_followup=False)
    if setup_args:
        full_prompt += (
            "- This run starts with fewer tools. If you need a tool or MCP server that is missing, "
            "stop and name it in the handoff questions.\n"
        )
    if command_override is not None:
        cmd, extra_env, resume_cmd = command_override, {}, f"{agent_clean} --resume {session_id}"
    else:
        cmd, extra_env, resume_cmd = _build_agent_command(
            profile=profile,
            agent=agent_clean,
            name=name_clean,
            session_id=session_id,
            prompt=full_prompt,
            resume=False,
            permission_mode=permission_mode,
            cwd=resolved_cwd,
            model=model_clean,
            skip_git_repo_check=skip_git_repo_check,
            extra_args=[*extra_args, *policy_args, *setup_args],
            added_env=extra_env,
        )

    explicit_tmux = (tmux_profile or "").strip()
    use_tmux_env = os.environ.get("EOS_REMOTE_AGENTS_USE_TMUX") == "1"
    target_tmux = explicit_tmux or (_default_tmux_profile(profile) if use_tmux_env else "")
    tmux_socket = f"eos-{target_tmux}" if target_tmux else None
    use_tmux = (
        command_override is None
        and os.environ.get("EOS_REMOTE_AGENTS_NO_TMUX") != "1"
        and (bool(explicit_tmux) or use_tmux_env)
        and bool(tmux_socket and target_tmux)
        and _ensure_tmux_profile_running(tmux_socket, target_tmux, resolved_cwd)
    )
    window_name = _slugify(name_clean)[:24] if use_tmux else None

    meta: dict[str, Any] = {
        "run_id": run_id,
        "profile": profile,
        "agent": agent_clean,
        "name": name_clean,
        "logical_name": base_logical,
        "part": part,
        "auto_parts": auto_parts,
        "parent_run_id": parent_run_id,
        "session_id": session_id,
        "cwd": str(resolved_cwd),
        "prompt": prompt_clean,
        "model": model_clean if agent_clean in MODEL_AGENTS else None,
        "task_type": task_type,
        "job": job,
        "goal": goal or prompt_clean,
        "skip_git_repo_check": bool(skip_git_repo_check),
        "status": "running",
        "pid": None,
        "started_at": _now_iso(),
        "ended_at": None,
        "exit_code": None,
        "resume_command": resume_cmd,
        "tmux_socket": tmux_socket if use_tmux else None,
        "tmux_session": target_tmux if use_tmux else None,
        "tmux_window": window_name,
        "turns": 1,
        "cmd": cmd,
        "extra_env": extra_env,
    }
    _write_meta(run_dir, meta)

    if use_tmux and tmux_socket and window_name:
        pane_pid = _spawn_in_tmux(
            run_dir,
            socket_name=tmux_socket,
            session_name=target_tmux,
            window_name=window_name,
            cwd=resolved_cwd,
            resume_cmd=resume_cmd,
        )
        meta["pid"] = pane_pid
    else:
        proc = _spawn_detached_runner(run_dir)
        meta["pid"] = proc.pid
    _write_meta(run_dir, meta)
    set_active_run(profile, run_id)
    return meta


def _spawn_in_tmux(
    run_dir: Path,
    *,
    socket_name: str,
    session_name: str,
    window_name: str,
    cwd: Path,
    resume_cmd: str,
) -> int | None:
    tmux_bin = shutil.which("tmux") or "tmux"
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    py_cmd = (
        f"PYTHONPATH={shlex.quote(pkg_parent)}:${{PYTHONPATH:-}} "
        f"{shlex.quote(sys.executable)} -m eos_kb.remote_agents _exec {shlex.quote(str(run_dir))}"
    )
    shell_cmd = (
        f"{py_cmd}; "
        f"echo; echo '=== Remote turn finished ==='; "
        f"echo 'Resume interactively: {resume_cmd}'; "
        f"exec ${{SHELL:-/bin/zsh}} -l"
    )
    res = subprocess.run(
        [
            tmux_bin,
            "-L",
            socket_name,
            "new-window",
            "-d",
            "-P",
            "-F",
            "#{pane_pid}",
            "-t",
            session_name,
            "-n",
            window_name,
            "-c",
            str(cwd),
            shell_cmd,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    raw_pid = res.stdout.strip()
    return int(raw_pid) if raw_pid.isdigit() else None


def _spawn_detached_runner(run_dir: Path) -> subprocess.Popen[bytes]:
    runner_err = (run_dir / "runner.log").open("ab")
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pkg_parent}{os.pathsep}{existing_pp}" if existing_pp else pkg_parent
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "eos_kb.remote_agents", "_exec", str(run_dir)],
            stdin=subprocess.DEVNULL,
            stdout=runner_err,
            stderr=runner_err,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        # Reap the child in a daemon thread so long-lived servers never leak zombies.
        threading.Thread(target=proc.wait, daemon=True).start()
        return proc
    finally:
        runner_err.close()


def _start_next_part(
    profile: str,
    run_dir: Path,
    meta: dict[str, Any],
    prompt: str,
    reason: str,
    *,
    model: str | None,
    inherited: bool,
    command_override: list[str] | None = None,
    auto_parts: int = 1,
) -> dict[str, Any]:
    """A fresh session that goes on from the handoff of `meta`."""
    base_logical = str(meta.get("logical_name") or _PART_SUFFIX_RE.sub("", str(meta.get("name") or ""))).strip()
    next_part = int(meta.get("part", 1)) + 1
    new_meta = start_remote_agent(
        profile,
        name=f"{base_logical} (part {next_part})",
        prompt=_build_rollover_prompt(run_dir, meta, prompt, reason),
        cwd=meta["cwd"],
        agent=str(meta.get("agent") or "claude"),
        permission_mode=(meta.get("extra_env") or {}).get("CLAUDE_PERMISSION_MODE"),
        tmux_profile=meta.get("tmux_session"),
        force_new=True,
        parent_run_id=run_dir.name,
        logical_name=base_logical,
        part=next_part,
        auto_parts=auto_parts,
        command_override=command_override,
        model=model,
        skip_git_repo_check=bool(meta.get("skip_git_repo_check", False)),
        task_type=meta.get("task_type"),
        job=meta.get("job"),
        inherited=inherited,
        goal=meta.get("goal") or meta.get("prompt"),
    )
    new_meta["rolled_over_from"] = run_dir.name
    new_meta["rollover_reason"] = reason
    return new_meta


def _continue_after_stop(run_dir: Path, meta: dict[str, Any]) -> None:
    """After a stop or a handoff at a context limit, start the next part so that nobody has to come back."""
    if meta.get("status") != "completed" or meta.get("job"):
        return
    state = str((_read_handoff(run_dir) or {}).get("state") or "").lower()
    stopped = (run_dir / "limit-stop").is_file() and state != "completed"
    # After the notice alone, only the agent's own "continue" says that work is left.
    if not stopped and not ((run_dir / "limit-notice").is_file() and state == "continue"):
        return
    policy = _launch_policy()
    if not policy or policy["mode"] != "enforce":
        return
    cap = policy.get("max_parts", DEFAULT_MAX_PARTS)
    if int(meta.get("auto_parts", 1)) >= cap:
        meta.update(status="needs_input", note=f"Not finished after {cap} parts. Follow up to go on.")
        return
    prompt = "Go on with the next step of the handoff until the original goal is reached."
    if meta.get("last_prompt"):
        prompt += f" The latest instruction was: {meta['last_prompt']}"
    try:
        new_meta = _start_next_part(
            str(meta["profile"]),
            run_dir,
            meta,
            prompt,
            "context limit",
            auto_parts=int(meta.get("auto_parts", 1)) + 1,
            model=meta.get("model"),
            inherited=True,
        )
    except Exception as exc:  # noqa: BLE001 - the finished part must still be recorded
        meta.update(status="needs_input", note=f"The next part did not start: {exc}")
        return
    meta.update(status="continued", next_run_id=new_meta["run_id"])


def followup_remote_agent(
    profile: str,
    *,
    run_id: str | None = None,
    prompt: str,
    command_override: list[str] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    prompt_clean = (prompt or "").strip()
    if not prompt_clean:
        raise RemoteAgentError("prompt must be non-empty.")
    model_clean = _normalize_model(model)
    resolved_id = _resolve_run_id(profile, run_id)
    run_dir = _runs_root(profile) / resolved_id
    meta = _sync_live_state(run_dir)
    while meta.get("next_run_id"):
        resolved_id = str(meta["next_run_id"])
        run_dir = _runs_root(profile) / resolved_id
        meta = _sync_live_state(run_dir)
    agent = str(meta.get("agent") or "claude")
    if meta.get("status") == "running" and _pid_alive(meta.get("pid")):
        raise RemoteAgentError(f"Run '{resolved_id}' is still running; wait for it to finish or stop it first.")
    _ensure_agent_allowed(profile, agent)
    # An explicit model switches this and later turns; otherwise keep the model the run started with.
    effective_model = (model_clean or _normalize_model(meta.get("model"))) if agent in MODEL_AGENTS else None
    # Re-canonicalize the stored cwd: a directory swapped for a symlink after start must not
    # move the resumed turn outside this profile's workspace.
    skip_git = bool(meta.get("skip_git_repo_check", False))
    run_cwd = _resolve_cwd(profile, str(meta.get("cwd") or ""))
    if str(run_cwd) != str(meta.get("cwd")):
        raise RemoteAgentError(
            f"Run '{resolved_id}' cwd no longer canonicalizes to {meta.get('cwd')} (now {run_cwd}); start a new session."
        )

    should_rollover, rollover_reason = _needs_rollover(profile, meta)
    if should_rollover:
        return _start_next_part(
            profile,
            run_dir,
            meta,
            prompt_clean,
            rollover_reason,
            model=effective_model,
            inherited=not model_clean,
            command_override=command_override,
        )

    task_type = meta.get("task_type")
    effective_model, policy_args, setup_args, _ = _apply_launch_policy(
        profile,
        agent,
        effective_model,
        task_type,
        run_id=resolved_id,
        job=None,
        inherited=not model_clean or not task_type,
        lean=not meta.get("job"),
    )

    handoff_path = run_dir / "handoff.json"
    if handoff_path.is_file():
        archived = run_dir / f"handoff-turn-{meta.get('turns', 1)}.json"
        os.replace(handoff_path, archived)

    full_prompt = _compose_remote_prompt(prompt_clean, handoff_path, is_followup=True)
    if command_override is not None:
        cmd, extra_env = command_override, {}
    else:
        cmd, extra_env, _ = _build_agent_command(
            profile=profile,
            agent=agent,
            name=meta["name"],
            session_id=meta["session_id"],
            prompt=full_prompt,
            resume=True,
            cwd=run_cwd,
            model=effective_model,
            skip_git_repo_check=skip_git,
            extra_args=[*policy_args, *setup_args],
        )

    exit_file = run_dir / "exit_code"
    for stale in (exit_file, run_dir / "limit-stop", run_dir / "limit-notice"):
        stale.unlink(missing_ok=True)
    meta.pop("note", None)
    meta["cmd"] = cmd
    meta["extra_env"] = extra_env
    meta["model"] = effective_model
    meta["status"] = "running"
    meta["ended_at"] = None
    meta["exit_code"] = None
    meta["auto_parts"] = 1
    meta["turns"] = int(meta.get("turns", 1)) + 1
    meta["last_prompt"] = prompt_clean
    _write_meta(run_dir, meta)

    proc = _spawn_detached_runner(run_dir)
    meta["pid"] = proc.pid
    _write_meta(run_dir, meta)
    set_active_run(profile, resolved_id)
    return meta


def list_remote_agents(profile: str, *, limit: int = 10) -> list[dict[str, Any]]:
    root = _runs_root(profile)
    runs: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), reverse=True):
        if not entry.is_dir() or not _run_owned_by(profile, entry):
            continue
        runs.append(_sync_live_state(entry))
        if len(runs) >= max(1, min(limit, 50)):
            break
    return runs


def status_remote_agent(profile: str, *, run_id: str | None = None) -> dict[str, Any]:
    resolved_id = _resolve_run_id(profile, run_id)
    run_dir = _runs_root(profile) / resolved_id
    meta = _sync_live_state(run_dir)
    log_path = run_dir / "output.log"
    agent = str(meta.get("agent") or "claude")
    recent, final_result = _parse_agent_stream_events(agent, log_path, max_entries=12)
    handoff = _read_handoff(run_dir)
    return {**meta, "handoff": handoff, "recent_events": recent, "final_result": final_result}


def logs_remote_agent(profile: str, *, run_id: str | None = None, tail_lines: int = 40) -> dict[str, Any]:
    resolved_id = _resolve_run_id(profile, run_id)
    run_dir = _runs_root(profile) / resolved_id
    meta = _sync_live_state(run_dir)
    log_path = run_dir / "output.log"
    tail_n = max(5, min(int(tail_lines), 200))
    agent = str(meta.get("agent") or "claude")
    entries, final_result = _parse_agent_stream_events(agent, log_path, max_entries=tail_n)
    text = "\n".join(entries) if entries else "(no output yet)"
    return {"run_id": resolved_id, "status": meta["status"], "name": meta["name"], "text": text, "final_result": final_result}


def stop_remote_agent(profile: str, *, run_id: str | None = None) -> dict[str, Any]:
    resolved_id = _resolve_run_id(profile, run_id)
    run_dir = _runs_root(profile) / resolved_id
    meta = _sync_live_state(run_dir)
    pid = meta.get("pid")
    if pid and _pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        for _ in range(10):
            if not _pid_alive(pid):
                break
            time.sleep(0.2)
        if _pid_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
    meta["status"] = "stopped"
    meta["ended_at"] = _now_iso()
    _write_meta(run_dir, meta)
    return meta


def _exec_run(run_dir: Path) -> int:
    meta = _read_meta(run_dir)
    cmd = list(meta["cmd"])
    cwd = meta["cwd"]
    env = os.environ.copy()
    env.update({str(k): str(v) for k, v in (meta.get("extra_env") or {}).items()})
    env["EOS_AGENT_CWD"] = cwd
    env["EOS_AGENT_RUN_DIR"] = str(run_dir)  # marks a run for the limits in the launch hook
    log_path = run_dir / "output.log"
    with log_path.open("ab") as out:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        code = proc.wait()
    meta = _read_meta(run_dir)
    if meta.get("status") != "stopped":
        handoff = _read_handoff(run_dir)
        if code == 0 and handoff and (
            str(handoff.get("state") or "").lower() == "needs_input" or bool(handoff.get("questions"))
        ):
            meta["status"] = "needs_input"
        else:
            meta["status"] = "completed" if code == 0 else "failed"
    meta["exit_code"] = code
    meta["ended_at"] = _now_iso()
    agent = str(meta.get("agent") or "claude")
    native_sid = _extract_native_session_id(agent, log_path)
    if native_sid:
        meta["session_id"] = native_sid
        if agent in {"codex", "opencode"}:
            meta["resume_command"] = _resume_command(str(meta.get("profile") or ""), agent, native_sid)
    if agent == "claude":
        from eos_kb.comms.agent_log import parse_log
        from eos_kb.comms.harness import remember_servers

        remember_servers(_runs_root(str(meta["profile"])) / "launch-mcp-servers.json",
                         parse_log(log_path).mcp_servers)
        _mark_session_resumable_in_picker(str(meta.get("profile") or ""), str(meta.get("session_id") or ""))
    elif agent == "codex":
        _mark_codex_session_resumable_in_picker(
            str(meta.get("profile") or ""),
            str(meta.get("session_id") or ""),
            name=str(meta.get("name") or ""),
        )
    _continue_after_stop(run_dir, meta)
    _write_meta(run_dir, meta)
    # Write exit_code last so pollers never observe completion before meta.json and picker promotion land.
    (run_dir / "exit_code").write_text(f"{code}\n", encoding="utf-8")
    if code == 0 and agent == "claude":
        _trigger_kb_capture(str(meta.get("profile") or ""), str(meta.get("session_id") or ""))
    return code


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "_exec":
        return _exec_run(Path(args[1]))
    print("Usage: python -m eos_kb.remote_agents _exec <run_dir>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
