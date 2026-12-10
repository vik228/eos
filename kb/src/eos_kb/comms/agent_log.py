"""Read an agent output log (JSON lines): tool calls, token counts, rate-limit signs, post checks."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_RATE_LIMIT_RE = re.compile(r"rate[ _-]?limit|\b429\b|usage[ _-]?limit", re.IGNORECASE)
_WRITE_RE = re.compile(
    r"(?<![a-z0-9])(?:send|post|schedule|reply|forward|reaction|react|update_message|draft)(?![a-z0-9])"
)
_CHANNEL_KEYS = ("channel_id", "channel", "conversation_id", "to", "recipient", "user_id")
_SHELL_MARKERS = ("chat.postMessage", "slack.com/api/chat.")
_SEGMENT_SPLIT = re.compile(r"__|\.|/")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentLog:
    tool_calls: tuple[ToolCall, ...] = ()
    tokens_in: int | None = None
    tokens_out: int | None = None
    rate_limited: bool = False


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class _Collector:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []
        self.seen_items: set[str] = set()
        self.tokens_in: int | None = None
        self.tokens_out: int | None = None
        self.codex_in = 0
        self.codex_out = 0
        self.codex_usage = False
        self.rate_limited = False

    def claude_assistant(self, event: dict[str, Any]) -> None:
        for block in _dict(event.get("message")).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                self.calls.append(ToolCall(str(block.get("name", "")), _dict(block.get("input"))))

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
        if kind not in ("mcp_tool_call", "command_execution"):
            return
        key = str(item.get("id") or "")
        if key:
            if key in self.seen_items:
                return
            self.seen_items.add(key)
        if kind == "mcp_tool_call":
            name = f"mcp__{item.get('server', '')}__{item.get('tool', '')}"
            self.calls.append(ToolCall(name, _dict(item.get("arguments"))))
        else:
            self.calls.append(ToolCall("command_execution", {"command": str(item.get("command", ""))}))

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
        if kind == "assistant":
            self.claude_assistant(event)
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
    return AgentLog(tuple(collector.calls), tokens_in, tokens_out, collector.rate_limited)


def _last_segment(name: str) -> str:
    segment = _SEGMENT_SPLIT.split(name)[-1]
    return _CAMEL.sub("_", segment).lower()


def _same_channel(value: Any, self_channel: str) -> bool:
    return isinstance(value, str) and value.strip().lstrip("#") == self_channel.strip().lstrip("#")


def _is_source_write(name: str) -> bool:
    segment = _last_segment(name)
    if segment.startswith("comms_"):
        return False
    return bool(_WRITE_RE.search(segment))


def find_post_violations(tool_calls: Any, post_rule: str, self_channel: str) -> list[str]:
    """Describe every tool call that wrote to a source outside what the job's post rule allows."""
    found: list[str] = []
    for call in tool_calls:
        command = call.args.get("command")
        if isinstance(command, str) and any(marker in command for marker in _SHELL_MARKERS):
            found.append(f"{call.name}: shell command posts to a chat API")
            continue
        if not _is_source_write(call.name):
            continue
        targets = [call.args[key] for key in _CHANNEL_KEYS if key in call.args]
        allowed = (post_rule == "self_channel_only" and bool(targets)
                   and all(_same_channel(target, self_channel) for target in targets))
        if not allowed:
            found.append(f"{call.name}: write outside the self channel")
    return found
