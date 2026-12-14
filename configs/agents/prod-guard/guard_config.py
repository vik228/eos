"""Local configuration for the prod write guard.

Every environment-specific value (profile names, cluster contexts, host names,
MCP server names) lives in an ignored local JSON file. A missing, unreadable or
invalid file never weakens the guard: `load_config` returns a strict config that
treats every profile as admin and every cluster as production.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_NAME = ".prod-guard.local.json"
DEFAULT_AWS_MCP_SERVERS = ("aws-mcp", "aws_mcp")

LIST_KEYS = (
    "admin_aws_profiles",
    "readonly_aws_profiles",
    "prod_markers",
    "prod_kube_contexts",
    "readonly_commands",
    "aws_mcp_servers",
)
KNOWN_KEYS = set(LIST_KEYS) | {
    "version",
    "unlisted_profiles_are_admin",
    "mcp_write_tools",
    "mcp_sql_tools",
    "$comment",
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class McpWriteRule:
    prefix: str
    write_pattern: "re.Pattern[str]"


@dataclass(frozen=True)
class McpSqlRule:
    prefix: str
    fields: tuple


@dataclass(frozen=True)
class GuardConfig:
    admin_aws_profiles: frozenset = frozenset()
    readonly_aws_profiles: frozenset = frozenset()
    unlisted_profiles_are_admin: bool = True
    prod_markers: tuple = ()
    prod_kube_contexts: tuple = ()
    readonly_commands: frozenset = frozenset()
    aws_mcp_servers: tuple = DEFAULT_AWS_MCP_SERVERS
    mcp_write_tools: tuple = ()
    mcp_sql_tools: tuple = ()
    path: Optional[Path] = None
    strict: bool = False
    error: str = ""

    def profile_is_admin(self, profile: Optional[str]) -> bool:
        """None means the profile could not be resolved; that counts as admin."""
        if profile is None or self.strict:
            return True
        if profile in self.admin_aws_profiles:
            return True
        if profile in self.readonly_aws_profiles:
            return False
        return self.unlisted_profiles_are_admin

    def has_prod_marker(self, text: str) -> bool:
        lowered = text.lower()
        return any(marker in lowered for marker in self.prod_markers)

    def kube_context_is_prod(self, context: Optional[str]) -> bool:
        if context is None or self.strict:
            return True
        lowered = context.lower()
        return any(p in lowered for p in self.prod_kube_contexts) or self.has_prod_marker(context)


def strict_config(error: str, path: Optional[Path] = None) -> GuardConfig:
    return GuardConfig(strict=True, error=error, path=path)


def config_path(env: Mapping[str, str]) -> Path:
    explicit = env.get("EOS_PROD_GUARD_CONFIG")
    if explicit:
        return Path(os.path.expanduser(explicit))
    return REPO_ROOT / DEFAULT_CONFIG_NAME


def _string_list(data: dict, key: str) -> tuple:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"{key} must be a list of non-empty strings")
    return tuple(v.strip() for v in value)


def _rules(data: dict, key: str) -> list:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise ConfigError(f"{key} must be a list of objects")
    return value


def parse_config(data: object, path: Optional[Path] = None) -> GuardConfig:
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
    unknown = set(data) - KNOWN_KEYS
    if unknown:
        raise ConfigError(f"unknown keys: {', '.join(sorted(unknown))}")
    if data.get("version") != 1:
        raise ConfigError("version must be 1")
    unlisted = data.get("unlisted_profiles_are_admin", True)
    if not isinstance(unlisted, bool):
        raise ConfigError("unlisted_profiles_are_admin must be true or false")
    lists = {key: _string_list(data, key) for key in LIST_KEYS}
    write_rules = []
    for rule in _rules(data, "mcp_write_tools"):
        prefix, pattern = rule.get("prefix"), rule.get("write_pattern")
        if not (isinstance(prefix, str) and prefix.startswith("mcp__") and isinstance(pattern, str)):
            raise ConfigError("mcp_write_tools entries need an mcp__ prefix and a write_pattern")
        try:
            write_rules.append(McpWriteRule(prefix, re.compile(pattern)))
        except re.error as exc:
            raise ConfigError(f"bad write_pattern {pattern!r}: {exc}") from exc
    sql_rules = []
    for rule in _rules(data, "mcp_sql_tools"):
        prefix, fields = rule.get("prefix"), rule.get("fields")
        if not (isinstance(prefix, str) and prefix.startswith("mcp__") and isinstance(fields, list)
                and fields and all(isinstance(f, str) for f in fields)):
            raise ConfigError("mcp_sql_tools entries need an mcp__ prefix and a fields list")
        sql_rules.append(McpSqlRule(prefix, tuple(fields)))
    return GuardConfig(
        admin_aws_profiles=frozenset(lists["admin_aws_profiles"]),
        readonly_aws_profiles=frozenset(lists["readonly_aws_profiles"]),
        unlisted_profiles_are_admin=unlisted,
        prod_markers=tuple(m.lower() for m in lists["prod_markers"]),
        prod_kube_contexts=tuple(c.lower() for c in lists["prod_kube_contexts"]),
        readonly_commands=frozenset(lists["readonly_commands"]),
        aws_mcp_servers=lists["aws_mcp_servers"] or DEFAULT_AWS_MCP_SERVERS,
        mcp_write_tools=tuple(write_rules),
        mcp_sql_tools=tuple(sql_rules),
        path=path,
    )


def load_config(path: Path) -> GuardConfig:
    """Load the local config. Any failure returns a strict (fail-closed) config."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return strict_config(f"config file {path} is missing", path)
    except (OSError, UnicodeDecodeError) as exc:
        return strict_config(f"config file {path} is unreadable: {exc}", path)
    except json.JSONDecodeError as exc:
        return strict_config(f"config file {path} is not valid JSON: {exc}", path)
    try:
        return parse_config(data, path)
    except ConfigError as exc:
        return strict_config(f"config file {path} is invalid: {exc}", path)
