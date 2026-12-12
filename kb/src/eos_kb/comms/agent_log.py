"""Read an agent output log (JSON lines): tool calls, token counts, rate-limit signs, post checks."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .read_tools import is_kb_read_call
from .shell_text import data_view, dynamic_findings

_RATE_LIMIT_RE = re.compile(r"rate[ _-]?limit|\b429\b|usage[ _-]?limit", re.IGNORECASE)
_TARGET_KEYS = ("channel_id", "channel", "conversation_id", "to", "recipient", "user_id")
_SEGMENT_SPLIT = re.compile(r"__|\.|/")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
READ_VERBS = frozenset({"get", "list", "read", "search", "fetch", "describe", "view", "query", "find",
                        "lookup", "show", "check", "whoami", "count"})
WRITE_VERBS = frozenset({"send", "post", "schedule", "reply", "forward", "react", "add", "create", "update",
                         "edit", "delete", "remove", "set", "put", "upload", "share", "comment", "invite",
                         "archive", "merge", "approve", "close", "move", "trash", "label", "mark", "apply",
                         "publish", "write", "transition"})
SEND_VERBS = frozenset({"send", "post"})
LOCAL_TOOLS = frozenset({"Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep", "TodoWrite", "Task", "Agent",
                         "WebSearch", "WebFetch", "ToolSearch", "Skill"})
SHELL_TOOLS = frozenset({"Bash", "command_execution"})
# The shell check is a best-effort deny list. An interpreter such as `python -c` with urllib
# cannot be caught by a regex; the real guard is the post-run review of the tool calls.
_CMD_START = r"(?:^|[\s;&|(`'\"])"
_NETWORK_RE = re.compile(
    _CMD_START + r"(?:\S*/)?(?:curl|wget|nc|ssh|scp|sendmail|mail)\b|https?://|\bgit\b[^;&|\n]*\bpush\b"
    r"|chat\.postMessage|/dev/(?:tcp|udp)/")
_DEV_NET = re.compile(r"/dev/(?:tcp|udp)/")  # bash network redirects, checked on the whole command
_GH_RE = re.compile(_CMD_START + r"(?:\S*/)?[\"']?gh[\"']?(?=[\s)`\"'])(?:\s+(\S+))?(?:\s+(\S+))?")
_GH_TOKEN = re.compile(_CMD_START + r"(?:\S*/)?[\"']?gh[\"']?\s+auth\s+status\b[^;&|\n]*\s(?:--show-token|-[A-Za-z]*t[A-Za-z]*)(?=\s|$)")
_GH_READ = {("pr", "view"), ("pr", "list"), ("pr", "diff"), ("pr", "checks"),
            ("issue", "view"), ("issue", "list"), ("pr", "status"), ("auth", "status")}


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    call_id: str = field(default="", compare=False)
    failed: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class AgentLog:
    tool_calls: tuple[ToolCall, ...] = ()
    tokens_in: int | None = None
    tokens_out: int | None = None
    rate_limited: bool = False
    init_tools: tuple[str, ...] = ()  # tools listed at start (Claude `init`); empty for Codex
    mcp_servers: tuple[str, ...] = ()  # MCP server names listed at start, whatever their status
    found_tools: tuple[str, ...] = ()  # tools a ToolSearch call returned (Claude `tool_reference`)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class _Collector:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []
        self.failed_ids: set[str] = set()
        self.seen_items: set[str] = set()
        self.tokens_in: int | None = None
        self.tokens_out: int | None = None
        self.codex_in = 0
        self.codex_out = 0
        self.codex_usage = False
        self.rate_limited = False
        self.init_tools: list[str] = []
        self.mcp_servers: list[str] = []
        self.found_tools: list[str] = []
        self.search_ids: set[str] = set()

    def claude_init(self, event: dict[str, Any]) -> None:
        if self.init_tools or self.mcp_servers:
            return  # the first init line describes the start of the run
        self.init_tools = [t for t in event.get("tools") or [] if isinstance(t, str)]
        self.mcp_servers = [str(_dict(s).get("name")) for s in event.get("mcp_servers") or [] if _dict(s).get("name")]

    def claude_assistant(self, event: dict[str, Any]) -> None:
        for block in _dict(event.get("message")).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if block.get("name") == "ToolSearch" and block.get("id"):
                    self.search_ids.add(str(block["id"]))
                self.calls.append(ToolCall(str(block.get("name", "")), _dict(block.get("input")),
                                           str(block.get("id") or "")))

    def claude_user(self, event: dict[str, Any]) -> None:
        content = _dict(event.get("message")).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            if block.get("is_error") is True:
                self.failed_ids.add(str(block.get("tool_use_id") or ""))
                continue
            if str(block.get("tool_use_id") or "") not in self.search_ids:
                continue  # only a ToolSearch result says which tools are connected
            inner = block.get("content")
            for ref in inner if isinstance(inner, list) else []:
                if isinstance(ref, dict) and ref.get("type") == "tool_reference" and ref.get("tool_name"):
                    self.found_tools.append(str(ref["tool_name"]))

    def claude_result(self, event: dict[str, Any]) -> None:
        usage = _dict(event.get("usage"))
        if usage:
            self.tokens_in = _int(usage.get("input_tokens"))
            self.tokens_out = _int(usage.get("output_tokens"))
        if event.get("is_error") or str(event.get("subtype", "")).startswith("error"):
            self.check_limit(json.dumps(event))

    def codex_item(self, event: dict[str, Any]) -> None:
        item = _dict(event.get("item"))
        kind = item.get("type")
        key = str(item.get("id") or "")
        if key and item.get("status") == "failed":
            self.failed_ids.add(key)
        if kind not in ("mcp_tool_call", "command_execution", "file_change"):
            return
        if key:
            if key in self.seen_items:
                return
            self.seen_items.add(key)
        if kind == "mcp_tool_call":
            name = f"mcp__{item.get('server', '')}__{item.get('tool', '')}"
            self.calls.append(ToolCall(name, _dict(item.get("arguments")), key))
        elif kind == "file_change":
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            paths = [str(_dict(c).get("path", "")) for c in changes]
            self.calls.append(ToolCall("file_change", {"paths": paths}, key))
        else:
            self.calls.append(ToolCall("command_execution", {"command": str(item.get("command", ""))}, key))

    def codex_turn(self, event: dict[str, Any]) -> None:
        usage = _dict(event.get("usage"))
        if usage:
            self.codex_usage = True
            self.codex_in += _int(usage.get("input_tokens"))
            self.codex_out += _int(usage.get("output_tokens"))

    def check_limit(self, text: str) -> None:
        if _RATE_LIMIT_RE.search(text):
            self.rate_limited = True

    def event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.claude_init(event)
        elif kind == "assistant":
            self.claude_assistant(event)
        elif kind == "user":
            self.claude_user(event)
        elif kind == "result":
            self.claude_result(event)
        elif kind in ("item.started", "item.completed"):
            self.codex_item(event)
        elif kind == "turn.completed":
            self.codex_turn(event)
        elif kind in ("error", "turn.failed"):
            self.check_limit(json.dumps(event))


def parse_log(path: Path) -> AgentLog:
    collector = _Collector()
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return AgentLog()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("{"):
            collector.check_limit(line)
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            collector.check_limit(line)
            continue
        if isinstance(event, dict):
            collector.event(event)
    tokens_in, tokens_out = collector.tokens_in, collector.tokens_out
    if collector.codex_usage:
        tokens_in = (tokens_in or 0) + collector.codex_in
        tokens_out = (tokens_out or 0) + collector.codex_out
    calls = tuple(replace(c, failed=True) if c.call_id and c.call_id in collector.failed_ids else c
                  for c in collector.calls)
    return AgentLog(calls, tokens_in, tokens_out, collector.rate_limited, tuple(collector.init_tools),
                    tuple(collector.mcp_servers), tuple(collector.found_tools))


def _words(name: str) -> list[str]:
    segment = _SEGMENT_SPLIT.split(name)[-1]
    return [w for w in _CAMEL.sub("_", segment).lower().split("_") if w]


def _verb(name: str) -> str | None:
    """The verb of a tool name: any write word wins; a read verb counts only with no write word."""
    words = _words(name)
    for word in words:
        if word in WRITE_VERBS:
            return word
    for word in words:
        if word in READ_VERBS:
            return word
    return None


def _norm(value: Any) -> str | None:
    return value.strip().lstrip("#") if isinstance(value, str) else None


def _shell_violation(command: str) -> bool:
    # `kb comms` arguments are data for the local store; everything else is checked as written.
    view = data_view(command)
    text = view if view is not None else command.strip()
    if _NETWORK_RE.search(text) or _DEV_NET.search(command) or dynamic_findings(command):
        return True
    if _GH_TOKEN.search(text):
        return True
    return any((m.group(1), m.group(2)) not in _GH_READ for m in _GH_RE.finditer(text))


def _write_allowed(call: ToolCall, verb: str | None, post_rule: str, allowed: set[str]) -> bool:
    if post_rule != "self_channel_only" or verb not in SEND_VERBS:
        return False
    targets = [_norm(call.args[key]) for key in _TARGET_KEYS if key in call.args]
    return bool(targets) and all(t is not None and t in allowed for t in targets)


def find_post_violations(tool_calls: Any, post_rule: str, allowed_targets: set[str], *,
                         job_servers: tuple[str, ...] | None = (),
                         source_servers: tuple[str, ...] = ()) -> list[str]:
    """Describe every tool call that is not a read, a comms tool or an allowed send (fail closed).

    A read-only KB connector tool (per its definition) is a read when its server is not a source server
    and, if `job_servers` lists any, is one of them. The default `job_servers=()` allows no server, so
    callers that pass nothing get no KB read exemption; `None` means the job keeps all servers.
    """
    allowed = {t.strip().lstrip("#") for t in allowed_targets}
    found: list[str] = []
    for call in tool_calls:
        if call.name in LOCAL_TOOLS:
            continue
        if call.name in SHELL_TOOLS:
            command = call.args.get("command")
            if not isinstance(command, str) or _shell_violation(command):
                found.append(f"{call.name}: shell command may write to a source or the network")
            continue
        words = _words(call.name)
        if words and words[0] == "comms":
            continue
        if is_kb_read_call(call.name, job_servers, source_servers):
            continue
        verb = _verb(call.name)
        if verb in READ_VERBS:
            continue
        if not _write_allowed(call, verb, post_rule, allowed):
            found.append(f"{call.name}: write outside what the post rule allows")
    return found
