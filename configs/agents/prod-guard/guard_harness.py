"""Translate opencode and Antigravity tool calls for the guard, and answer in their format.

The `eos-prod-guard` hook runs with `--harness opencode|antigravity`. Both send
their own tool names and fields; `normalize` maps them to the names the engine
and the Claude hook use, so every rule applies the same way. A payload it does
not understand raises ValueError, and the hook then fails closed.
"""
from __future__ import annotations

import json
import os

from guard_config import GuardConfig

HARNESSES = {"claude": "Claude Code", "opencode": "opencode", "antigravity": "Antigravity"}
# Harnesses whose hook may hold a call until the phone answers. Antigravity runs
# the call when a hook times out, and it is not verified that it honours a long
# timeout, so there the guard denies at once and the user asks for a retry.
WAITS = frozenset({"claude", "opencode"})
OPENCODE_FILE_TOOLS = {"write": "Write", "edit": "Edit", "multiedit": "MultiEdit", "read": "Read", "grep": "Grep", "glob": "Glob"}
ANTIGRAVITY_FILE_TOOLS = {"write_file": "Write", "edit_file": "Edit", "read_file": "Read",
                          "write_to_file": "Write", "replace_file_content": "Edit", "view_file": "Read"}


def _fields(value: object, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{what} is not an object")
    return value


def _path_input(args: dict) -> dict:
    path = next((args[k] for k in ("filePath", "file_path", "path", "Path", "TargetFile", "AbsolutePath")
                 if isinstance(args.get(k), str)), "")
    return {"file_path": path, "pattern": args.get("pattern", "")}


def mcp_name(name: str, prefix: str, cfg: GuardConfig) -> str:
    """`<prefix><server>_<tool>` as `mcp__<server>__<tool>` for the servers the config knows."""
    rest = name[len(prefix):]
    servers = {*cfg.aws_mcp_servers, *(r.prefix[5:].rstrip("_") for r in (*cfg.mcp_sql_tools, *cfg.mcp_write_tools)
                                       if r.prefix.startswith("mcp__"))}
    for server in sorted(servers, key=len, reverse=True):
        for spelled in (server, server.replace("-", "_")):
            if rest.startswith(spelled + "_"):
                return f"mcp__{server}__{rest[len(spelled):].lstrip('_')}"
    return ""


def normalize(harness: str, data: dict, cfg: GuardConfig) -> dict:
    """{tool_name, tool_input, cwd, session, note} for the engine."""
    if harness == "claude":
        tool_input = data.get("tool_input") or {}
        return {"tool_name": data.get("tool_name", ""), "tool_input": tool_input, "cwd": data.get("cwd"),
                "session": data.get("session_id"),
                "note": tool_input.get("description") if isinstance(tool_input, dict) else None}
    return (_opencode if harness == "opencode" else _antigravity)(data, cfg)


def _opencode(data: dict, cfg: GuardConfig) -> dict:
    name, args = data.get("tool"), _fields(data.get("input"), "opencode tool input")
    if not isinstance(name, str) or not name:
        raise ValueError("opencode payload without a tool name")
    cwd = data.get("cwd")
    note = args.get("description")
    if name.lower() in ("shell", "bash"):
        if not isinstance(args.get("command"), str):
            raise ValueError("opencode shell call without a command")
        name, args = "bash", {k: v for k, v in args.items() if k not in ("description", "timeout")}
        if isinstance(args.get("workdir"), str):
            cwd = os.path.join(str(cwd or ""), args["workdir"])
    elif name.lower() in OPENCODE_FILE_TOOLS:
        name, args = OPENCODE_FILE_TOOLS[name.lower()], _path_input(args)
    elif name.lower() in ("patch", "apply_patch"):
        text = next((v for k, v in args.items() if k in ("patchText", "patch", "input") and isinstance(v, str)), "")
        name, args = "apply_patch", {"patch": text}
    else:
        name = mcp_name(name, "", cfg) or name
    return {"tool_name": name, "tool_input": args, "cwd": cwd, "session": data.get("session"), "note": note}


def _antigravity(data: dict, cfg: GuardConfig) -> dict:
    call = data.get("toolCall")
    if not isinstance(call, dict) or not isinstance(call.get("name"), str) or not call["name"]:
        raise ValueError("Antigravity payload without a tool call")
    name, args = call["name"], _fields(call.get("args"), "Antigravity tool args")
    cwd = data.get("cwd") or next(iter(data.get("workspacePaths") or []), None)
    note = args.get("toolSummary")
    if name == "run_command":
        if not isinstance(args.get("CommandLine"), str):
            raise ValueError("Antigravity run_command without a CommandLine")
        shell = {"command": args["CommandLine"]}  # "bash" also binds the folder and the sandbox to the approval
        if isinstance(args.get("Cwd"), str):
            cwd = os.path.join(str(cwd or ""), args["Cwd"])
            shell["workdir"] = args["Cwd"]
        if args.get("BypassSandbox"):
            shell["sandbox_permissions"] = "bypass"
        name, args = "bash", shell
    elif name in ANTIGRAVITY_FILE_TOOLS:
        name, args = ANTIGRAVITY_FILE_TOOLS[name], _path_input(args)
    elif name == "call_mcp_tool":
        inner = args.get("Arguments")
        if isinstance(inner, str):
            inner = json.loads(inner)  # not JSON: ValueError, so the call is blocked
        name, args = f"mcp__{args.get('ServerName', '')}__{args.get('ToolName', '')}", _fields(inner, "MCP arguments")
    elif name.startswith("mcp_"):
        name = mcp_name(name, "mcp_", cfg) or name
    return {"tool_name": name, "tool_input": args, "cwd": cwd,
            "session": data.get("rootConversationId") or data.get("conversationId"), "note": note}


def answer(harness: str, deny_reason: str = "") -> str:
    """What the hook prints. An empty `deny_reason` leaves the harness's own permission rules in charge."""
    if harness == "claude":
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                  "permissionDecisionReason": deny_reason}}) if deny_reason else ""
    return json.dumps({"decision": "deny", "reason": deny_reason} if deny_reason else {})
