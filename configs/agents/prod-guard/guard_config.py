"""Local configuration for the prod write guard.

Every environment-specific value (profile names, cluster contexts, host names,
MCP server names, the approval origin) lives in an ignored local JSON file. A
missing, unreadable or invalid file never weakens the guard: `load_config`
returns a strict config that treats every profile as admin and every cluster as
production, and has no approval path.

Layouts:
- repo: the source checkout. Config defaults to `.prod-guard.local.json` at the
  repo root and can be overridden with EOS_PROD_GUARD_CONFIG.
- installed: a root-owned copy made by `scripts/eos-prod-guard-install`,
  marked by `manifest.json`. Config and passkey are read only from the install
  directory and environment overrides are ignored.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional
from urllib.parse import urlsplit

ENGINE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_NAME = ".prod-guard.local.json"
DEFAULT_PASSKEY_NAME = ".prod-guard.passkey.json"
MANIFEST_NAME = "manifest.json"
DEFAULT_AWS_MCP_SERVERS = ("aws-mcp", "aws_mcp")
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79}$")
VERDICT_PROFILES = ("work", "personal")
DEFAULT_VERDICT_MODEL = "sonnet"
NOTIFIER_KINDS = {"none", "ntfy", "slack_webhook"}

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
    "approval",
    "verdict",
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
class Notifier:
    kind: str = "none"
    url: str = ""
    include_reason: bool = False


@dataclass(frozen=True)
class TunnelConfig:
    """A Cloudflare Tunnel the installer runs as a LaunchDaemon next to the server."""
    kind: str
    credentials_file: str
    cloudflared: str


@dataclass(frozen=True)
class ApprovalConfig:
    rp_id: str
    origin: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    ttl_seconds: int = 900
    notifier: Notifier = Notifier()
    tunnel: Optional[TunnelConfig] = None

    @property
    def host(self) -> str:
        return urlsplit(self.origin).hostname or ""


@dataclass(frozen=True)
class VerdictConfig:
    """The agent that double-checks flagged calls (guard_verdict)."""
    timeout_seconds: int = 45
    models: Mapping[str, str] = field(default_factory=lambda: dict.fromkeys(VERDICT_PROFILES, DEFAULT_VERDICT_MODEL))
    claude_binary: str = ""  # only the installer reads it: what to copy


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
    approval: Optional[ApprovalConfig] = None
    verdict: VerdictConfig = VerdictConfig()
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


def is_installed(engine_dir: Path = ENGINE_DIR) -> bool:
    return (engine_dir / MANIFEST_NAME).is_file()


def repo_root(engine_dir: Path = ENGINE_DIR) -> Path:
    return engine_dir.parents[2]


def config_path(env: Mapping[str, str], engine_dir: Path = ENGINE_DIR) -> Path:
    if is_installed(engine_dir):
        return engine_dir / "config.json"
    explicit = env.get("EOS_PROD_GUARD_CONFIG")
    if explicit:
        return Path(os.path.expanduser(explicit))
    return repo_root(engine_dir) / DEFAULT_CONFIG_NAME


def passkey_path(env: Mapping[str, str], engine_dir: Path = ENGINE_DIR) -> Path:
    if is_installed(engine_dir):
        return engine_dir / "passkey.json"
    explicit = env.get("EOS_PROD_GUARD_PASSKEY")
    if explicit:
        return Path(os.path.expanduser(explicit))
    return repo_root(engine_dir) / DEFAULT_PASSKEY_NAME


def _int_in(value: object, key: str, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ConfigError(f"{key} must be an integer from {low} to {high}")
    return value


def parse_approval(data: object) -> ApprovalConfig:
    if not isinstance(data, dict):
        raise ConfigError("approval must be an object")
    unknown = set(data) - {"rp_id", "origin", "listen_host", "listen_port", "ttl_seconds", "notifier", "tunnel",
                           "$comment"}
    if unknown:
        raise ConfigError(f"unknown approval keys: {', '.join(sorted(unknown))}")
    rp_id = data.get("rp_id")
    if not isinstance(rp_id, str) or not HOST_RE.match(rp_id) or _is_ip(rp_id):
        raise ConfigError("approval.rp_id must be a lowercase host name (not an IP address)")
    origin = data.get("origin")
    parts = urlsplit(origin) if isinstance(origin, str) else None
    if parts is None or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        raise ConfigError("approval.origin must be a bare origin such as https://approve.example.com")
    host = (parts.hostname or "").lower()
    secure = parts.scheme == "https" or (parts.scheme == "http" and host == "localhost")
    if not secure or not (host == rp_id or host.endswith("." + rp_id)):
        raise ConfigError("approval.origin must be https (or http://localhost) on rp_id or a subdomain of it")
    listen_host = data.get("listen_host", "127.0.0.1")
    if listen_host not in LOOPBACK_HOSTS:
        raise ConfigError("approval.listen_host must be a loopback address; put a tunnel in front instead")
    notifier = data.get("notifier", {"kind": "none"})
    if not isinstance(notifier, dict) or notifier.get("kind") not in NOTIFIER_KINDS \
            or set(notifier) - {"kind", "url", "include_reason"}:
        raise ConfigError("approval.notifier needs kind none, ntfy or slack_webhook")
    url = notifier.get("url", "")
    if notifier["kind"] != "none" and not (isinstance(url, str) and url.startswith("https://")):
        raise ConfigError("approval.notifier.url must be an https URL")
    include_reason = notifier.get("include_reason", False)
    if not isinstance(include_reason, bool):
        raise ConfigError("approval.notifier.include_reason must be true or false")
    return ApprovalConfig(
        rp_id=rp_id, origin=origin.rstrip("/"), listen_host=listen_host,
        listen_port=_int_in(data.get("listen_port", 8765), "approval.listen_port", 1024, 65535),
        ttl_seconds=_int_in(data.get("ttl_seconds", 900), "approval.ttl_seconds", 60, 1800),
        notifier=Notifier(notifier["kind"], url if notifier["kind"] != "none" else "", include_reason),
        tunnel=parse_tunnel(data["tunnel"]) if "tunnel" in data else None,
    )


def parse_tunnel(data: object) -> TunnelConfig:
    if not isinstance(data, dict) or set(data) - {"kind", "credentials_file", "cloudflared", "$comment"}:
        raise ConfigError("approval.tunnel needs only kind, credentials_file and cloudflared")
    if data.get("kind") != "cloudflared":
        raise ConfigError("approval.tunnel.kind must be cloudflared")
    paths = {}
    for key in ("credentials_file", "cloudflared"):
        value = data.get(key)
        if not isinstance(value, str) or not os.path.isabs(os.path.expanduser(value)):
            raise ConfigError(f"approval.tunnel.{key} must be an absolute path")
        paths[key] = value
    return TunnelConfig("cloudflared", **paths)


def parse_verdict(data: object) -> VerdictConfig:
    if not isinstance(data, dict) or set(data) - {"timeout_seconds", "profiles", "claude_binary", "$comment"}:
        raise ConfigError("verdict takes only timeout_seconds, profiles and claude_binary")
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict) or set(profiles) - set(VERDICT_PROFILES):
        raise ConfigError("verdict.profiles takes only work and personal")
    models = dict(VerdictConfig().models)
    for name, options in profiles.items():
        if not isinstance(options, dict) or set(options) - {"model"}:
            raise ConfigError(f"verdict.profiles.{name} takes only a model")
        model = options.get("model", DEFAULT_VERDICT_MODEL)
        if not isinstance(model, str) or not MODEL_RE.match(model):
            raise ConfigError(f"verdict.profiles.{name}.model must be a Claude model name or alias")
        models[name] = model
    binary = data.get("claude_binary", "")
    if not isinstance(binary, str) or (binary and not os.path.isabs(os.path.expanduser(binary))):
        raise ConfigError("verdict.claude_binary must be an absolute path")
    return VerdictConfig(_int_in(data.get("timeout_seconds", 45), "verdict.timeout_seconds", 5, 120), models, binary)


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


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
        approval=parse_approval(data["approval"]) if "approval" in data else None,
        verdict=parse_verdict(data.get("verdict", {})),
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
