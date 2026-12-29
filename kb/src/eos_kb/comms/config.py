from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from eos_kb.paths import eos_root
from eos_kb.remote_agents import ALLOWED_AGENTS_BY_PROFILE

from .errors import CommsConfigError
from .investigate import INVESTIGATION_SERVERS

KNOWN_JOBS = ("sync", "light_check", "triage", "card_research", "batch_notify", "case_extract",
              "watch_refresh", "sitting_prep", "text_expiry", "store_check", "usage_snapshot", "usage_report")
# Jobs the runner can run today. watch_refresh and store_check are still not built.
BUILT_AGENT_JOBS = ("sync", "light_check", "triage", "card_research", "batch_notify", "case_extract", "usage_report")
BUILT_CODE_JOBS = ("text_expiry", "sitting_prep", "usage_snapshot")
CODE_JOBS = ("sitting_prep", "text_expiry", "usage_snapshot")
FILTER_KINDS = ("leave", "compensation", "performance_of_person", "role_change_of_person",
                     "health", "family", "personal_finance")
SIZES = ("small", "mid", "large")
SITTING_DEFAULTS = {
    "trigger_items": 20, "max_age_days": 7, "max_items": 20, "max_per_day": 1,
    "expire_unlabelled_days": 21, "cross_side_trigger_observations": 5, "cross_side_max_days": 30,
}
_DAYS = "mon|tue|wed|thu|fri|sat|sun"
_EVERY_RE = re.compile(r"^every (\d+)m$")
_WINDOW_RE = re.compile(r"every (\d+)m (\d{2}:\d{2})-(\d{2}:\d{2})")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_WEEKLY_RE = re.compile(rf"^weekly(?: ({_DAYS}) ([01]\d|2[0-3]):[0-5]\d)?$")
_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+$")
CAPABILITIES = {"read": "read_tool", "post": "post_tool"}


@dataclass(frozen=True)
class WatchEntry:
    """One watched conversation. The id is what jobs use; the name is only for people reading the config."""
    id: str
    name: str | None = None

    def as_context(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name} if self.name else {"id": self.id}


@dataclass(frozen=True)
class SourceConfig:
    name: str
    kind: str = "connector"
    watch: tuple[WatchEntry, ...] = ()
    direct_messages: str = "none"
    mode: str = "full"
    jev: str = "never"
    server: str | None = None  # the MCP server that serves this source, as the harness names it
    read_tool: str | None = None
    post_tool: str | None = None
    workspace_url: str | None = None  # base of permalinks, e.g. https://example.slack.com

    def tool_for(self, capability: str) -> str | None:
        return getattr(self, CAPABILITIES[capability])

    def as_context(self) -> dict[str, Any]:
        data: dict[str, Any] = {"watch": [w.as_context() for w in self.watch],
                                "direct_messages": self.direct_messages, "mode": self.mode}
        if self.workspace_url:
            data["workspace_url"] = self.workspace_url
        return data


_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{6,}$")
DM_KINDS = ("dm", "im", "mpim", "group_dm")  # "im" and "mpim" only for rows stored before kinds were validated
CONVERSATION_KINDS = ("channel", "private_channel", "dm", "group_dm")
_KIND_ALIASES = {"im": "dm", "mpim": "group_dm", "mpdm": "group_dm", "public_channel": "channel",
                 "private": "private_channel"}


def normalize_kind(kind: str) -> str:
    """The conversation kind as one of CONVERSATION_KINDS. Known Slack aliases are mapped; anything else is refused."""
    value = (kind or "").strip().lower()
    value = _KIND_ALIASES.get(value, value)
    if value not in CONVERSATION_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(CONVERSATION_KINDS)} "
                         f"(Slack im = dm, mpim or mpdm = group_dm)")
    return value


def on_watch_list(source: SourceConfig | None, cid: str, name: str | None = None, kind: str | None = None) -> bool:
    """Whether a Slack channel id (C or G) is on the source's watch list.

    Anything that is not a channel id (a DM, an MPIM kind, an email source id) is not decided here: DMs follow
    `direct_messages`. A watch entry given by name (not an id) also matches the conversation's name.
    """
    if not _CHANNEL_ID.match(cid or "") or (kind or "") in DM_KINDS:
        return True
    if source is None:
        return False
    plain = (name or "").strip().lstrip("#")
    for entry in source.watch:
        if entry.id == cid:
            return True
        if not _CHANNEL_ID.match(entry.id) and plain and plain in (entry.id.lstrip("#"), (entry.name or "").lstrip("#")):
            return True
    return False


@dataclass(frozen=True)
class FilterConfig:
    never_store: tuple[str, ...]
    terms: dict[str, tuple[str, ...]]
    on_unsure: str = "drop_message"


@dataclass(frozen=True)
class LanesConfig:
    urgent_judge: str = "agent"


@dataclass(frozen=True)
class DeliveryConfig:
    batch_times: tuple[str, ...]
    timezone: str
    empty_batch: str = "skip"
    offline_catch_up_hours: int = 3


@dataclass(frozen=True)
class SittingConfig:
    trigger_items: int = 20
    max_age_days: int = 7
    max_items: int = 20
    max_per_day: int = 1
    expire_unlabelled_days: int = 21
    cross_side_trigger_observations: int = 5
    cross_side_max_days: int = 30


@dataclass(frozen=True)
class SharedConfig:
    allow_list: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncConfig:
    first_read_days: int = 7  # how far back the first sync of a conversation reads
    reread_max_threads: int = 40  # open threads whose replies a sync re-reads per run
    reread_max_age_days: int = 14  # threads quiet for longer are not re-read
    dm_context_messages: int = 20  # earlier messages of a DM the agent reads before judging a new DM message

    def context(self) -> dict[str, int]:
        """The sync keys the agent sees in its run context."""
        return {"dm_context_messages": self.dm_context_messages}


@dataclass(frozen=True)
class CardConfig:
    read_max_threads: int = 4  # threads a card run may read in full: its own plus forwarded or linked originals
    read_max_messages: int = 200  # messages read per thread
    refresh_max_per_run: int = 5  # stale open cards a card run rewrites (0 = none)
    investigate_max_calls: int = 4  # read-only investigation calls per card (0 = no investigation)
    investigation_servers: tuple[str, ...] = INVESTIGATION_SERVERS  # MCP servers the investigation may use


@dataclass(frozen=True)
class HarnessSpec:
    agent: str
    small: str | None = None
    mid: str | None = None
    large: str | None = None


@dataclass(frozen=True)
class HarnessConfig:
    primary: HarnessSpec
    fallback: HarnessSpec | None
    daily_caps: dict[str, int] = field(default_factory=dict)
    mcp_startup_wait_seconds: int = 60

    def model_for(self, which: str, size: str | None) -> str | None:
        spec = self.primary if which == "primary" else self.fallback
        if spec is None or size is None:
            return None
        return getattr(spec, size, None)


@dataclass(frozen=True)
class JobConfig:
    name: str
    schedule: str
    runner: str
    size: str | None = None
    skill: str | None = None
    harness: str = "primary"
    post: str = "none"
    kb_write: str = "none"
    timeout_minutes: int = 20
    fallback: bool = True
    requires: tuple[str, ...] = ()  # `<source>.read` or `<source>.post`
    mcp_servers: tuple[str, ...] | None = None  # the only MCP servers the run keeps; None keeps all
    cwd: str | None = None
    baseline: str | None = None


@dataclass(frozen=True)
class CommsConfig:
    version: int
    profile: str
    self_channel: str
    sources: dict[str, SourceConfig]
    filters: FilterConfig
    text_window_days: int
    lanes: LanesConfig
    delivery: DeliveryConfig
    sitting: SittingConfig
    shared: SharedConfig
    harness: HarnessConfig
    jobs: dict[str, JobConfig]
    path: Path | None = None
    sync: SyncConfig = SyncConfig()
    card: CardConfig = CardConfig()

    def required_tools(self, job: JobConfig) -> list[str]:
        """Tool names a job needs, from its `requires` entries."""
        tools = []
        for entry in job.requires:
            source, capability = entry.split(".", 1)
            tool = self.sources[source].tool_for(capability)
            if tool:
                tools.append(tool)
        return tools


def _fail(key: str, message: str) -> CommsConfigError:
    return CommsConfigError(f"{key}: {message}", key)


def _join(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _mapping(value: object, key: str, allowed: tuple[str, ...], required: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(key, "must be a mapping")
    for name in value:
        if name not in allowed:
            raise _fail(_join(key, str(name)), "unknown key")
    for name in required:
        if name not in value:
            raise _fail(_join(key, name), "is required")
    return value


def _string(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(key, "must be a non-empty string")
    return value.strip()


def _positive_int(value: object, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _fail(key, "must be a positive integer")
    return value


def _bounded_int(value: object, key: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _fail(key, f"must be an integer from {low} to {high}")
    return value


def _choice(value: object, key: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _fail(key, f"must be one of: {', '.join(allowed)}")
    return value


def _optional_string(value: object, key: str) -> str | None:
    return None if value is None else _string(value, key)


def _string_list(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise _fail(key, "must be a list")
    return tuple(_string(item, f"{key}[{i}]") for i, item in enumerate(value))


_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _allow_list(value: object) -> tuple[str, ...]:
    """Shared-layer categories. Each one is a directory name in the shared root, so it must be a plain slug."""
    items = _string_list(value, "shared.allow_list")
    for i, item in enumerate(items):
        if not _CATEGORY_RE.match(item):
            raise _fail(f"shared.allow_list[{i}]", "must be a lowercase slug (a-z, 0-9, _)")
    if len(set(items)) != len(items):
        raise _fail("shared.allow_list", "has a duplicate category")
    return items


def _watch_list(value: object, key: str) -> tuple[WatchEntry, ...]:
    if not isinstance(value, list):
        raise _fail(key, "must be a list")
    entries: list[WatchEntry] = []
    for i, item in enumerate(value):
        item_key = f"{key}[{i}]"
        if isinstance(item, dict):
            data = _mapping(item, item_key, ("id", "name"), ("id",))
            name = _string(data["name"], f"{item_key}.name") if data.get("name") is not None else None
            entry = WatchEntry(_string(data["id"], f"{item_key}.id"), name)
        else:
            entry = WatchEntry(_string(item, item_key))
        if any(e.id == entry.id for e in entries):
            raise _fail(f"{item_key}.id", f"'{entry.id}' is listed twice")
        entries.append(entry)
    return tuple(entries)


def _parse_sources(value: object) -> dict[str, SourceConfig]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _fail("sources", "must be a mapping")
    result: dict[str, SourceConfig] = {}
    for name, raw in value.items():
        key = f"sources.{name}"
        data = _mapping(raw, key, ("kind", "watch", "direct_messages", "mode", "jev", "server", "read_tool",
                                   "post_tool", "workspace_url"))
        url = _optional_string(data.get("workspace_url"), f"{key}.workspace_url")
        if url is not None and not _URL_RE.match(url.rstrip("/")):
            raise _fail(f"{key}.workspace_url", "must be an https URL with no path, e.g. https://example.slack.com")
        result[str(name)] = SourceConfig(
            name=str(name),
            kind=_choice(data.get("kind", "connector"), f"{key}.kind", ("connector",)),
            watch=_watch_list(data.get("watch", []), f"{key}.watch"),
            direct_messages=_choice(data.get("direct_messages", "none"), f"{key}.direct_messages",
                                    ("none", "filtered")),
            mode=_choice(data.get("mode", "full"), f"{key}.mode", ("full", "trigger_only")),
            jev=_choice(data.get("jev", "never"), f"{key}.jev", ("allowed", "never")),
            server=_optional_string(data.get("server"), f"{key}.server"),
            read_tool=_optional_string(data.get("read_tool"), f"{key}.read_tool"),
            post_tool=_optional_string(data.get("post_tool"), f"{key}.post_tool"),
            workspace_url=url.rstrip("/") if url else None,
        )
    return result


def _parse_filters(value: object) -> FilterConfig:
    data = _mapping(value, "filters", ("never_store", "on_unsure"), ("never_store", "on_unsure"))
    on_unsure = _choice(data["on_unsure"], "filters.on_unsure", ("drop_message",))
    entries = data["never_store"]
    if not isinstance(entries, list) or not entries:
        raise _fail("filters.never_store", "must be a non-empty list")
    categories: list[str] = []
    terms: dict[str, tuple[str, ...]] = {}
    for i, entry in enumerate(entries):
        key = f"filters.never_store[{i}]"
        if isinstance(entry, str):
            category, words = entry, ()
        elif isinstance(entry, dict) and len(entry) == 1:
            category, raw_words = next(iter(entry.items()))
            words = _string_list(raw_words, key)
        else:
            raise _fail(key, "must be a category or a one-key mapping of category to terms")
        _choice(category, key, FILTER_KINDS)
        if category not in categories:
            categories.append(category)
        if words:
            terms[category] = terms.get(category, ()) + words
    return FilterConfig(tuple(categories), terms, on_unsure)


def _parse_delivery(value: object) -> DeliveryConfig:
    data = _mapping(value, "delivery", ("batch_times", "timezone", "empty_batch", "offline_catch_up_hours"),
                    ("batch_times", "timezone"))
    times = _string_list(data["batch_times"], "delivery.batch_times")
    if not times:
        raise _fail("delivery.batch_times", "must not be empty")
    for i, item in enumerate(times):
        if not _TIME_RE.match(item):
            raise _fail(f"delivery.batch_times[{i}]", "must be HH:MM")
    zone = _string(data["timezone"], "delivery.timezone")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise _fail("delivery.timezone", "is not a valid time zone") from exc
    return DeliveryConfig(times, zone, _choice(data.get("empty_batch", "skip"), "delivery.empty_batch", ("skip",)),
                          _positive_int(data.get("offline_catch_up_hours", 3), "delivery.offline_catch_up_hours"))


def _parse_sitting(value: object) -> SittingConfig:
    if value is None:
        return SittingConfig()
    data = _mapping(value, "sitting", tuple(SITTING_DEFAULTS))
    return SittingConfig(**{name: _positive_int(data.get(name, default), f"sitting.{name}")
                            for name, default in SITTING_DEFAULTS.items()})


def _parse_spec(value: object, key: str, profile: str) -> HarnessSpec:
    data = _mapping(value, key, ("agent", *SIZES), ("agent",))
    agent = _string(data["agent"], f"{key}.agent")
    allowed = ALLOWED_AGENTS_BY_PROFILE.get(profile, frozenset())
    if agent not in allowed:
        raise _fail(f"{key}.agent", f"'{agent}' is not allowed on profile '{profile}'")
    models = {size: _string(data[size], f"{key}.{size}") for size in SIZES if data.get(size) is not None}
    return HarnessSpec(agent=agent, **models)


def _parse_harness(value: object, profile: str) -> HarnessConfig:
    data = _mapping(value, "harness", ("primary", "fallback", "daily_caps", "mcp_startup_wait_seconds"),
                    ("primary",))
    primary = _parse_spec(data["primary"], "harness.primary", profile)
    fallback = _parse_spec(data["fallback"], "harness.fallback", profile) if data.get("fallback") else None
    caps_raw = data.get("daily_caps", {})
    if not isinstance(caps_raw, dict):
        raise _fail("harness.daily_caps", "must be a mapping")
    caps = {str(name): _positive_int(cap, f"harness.daily_caps.{name}") for name, cap in caps_raw.items()}
    named = {primary.agent} | ({fallback.agent} if fallback else set())
    for name in caps:
        if name not in named:
            raise _fail(f"harness.daily_caps.{name}", "must be an agent named in harness.primary or harness.fallback")
    wait = _positive_int(data.get("mcp_startup_wait_seconds", 60), "harness.mcp_startup_wait_seconds")
    return HarnessConfig(primary, fallback, caps, wait)


def _check_schedule(value: object, key: str) -> str:
    text = _string(value, key)
    window = _WINDOW_RE.fullmatch(text)
    if window:
        step, start, end = window.groups()
        if not int(step) or 60 % int(step):
            raise _fail(key, "window interval N must divide 60")
        if not _TIME_RE.fullmatch(start) or not (_TIME_RE.fullmatch(end) or end == "24:00"):
            raise _fail(key, "window times must be HH:MM; only the end may be 24:00")
        if start >= end:
            raise _fail(key, "window start must be before its end")
        return text
    match = _EVERY_RE.match(text)
    if match:
        if not 5 <= int(match.group(1)) <= 720:
            raise _fail(key, "'every Nm' needs N from 5 to 720")
        return text
    if text in ("before_batch", "batch_times", "hourly") or _WEEKLY_RE.match(text):
        return text
    if text.startswith("daily ") and _TIME_RE.match(text[6:]):
        return text
    raise _fail(key, "is not a valid schedule")


def _parse_job(name: str, raw: object) -> JobConfig:
    key = f"jobs.{name}"
    data = _mapping(raw, key, ("schedule", "runner", "size", "skill", "harness", "post", "kb_write",
                               "timeout_minutes", "fallback", "requires", "mcp_servers", "cwd", "baseline"), ("schedule", "runner"))
    runner = _choice(data["runner"], f"{key}.runner", ("agent", "code"))
    size = _choice(data["size"], f"{key}.size", SIZES) if data.get("size") is not None else None
    skill = _string(data["skill"], f"{key}.skill") if data.get("skill") is not None else None
    default_post = "self_channel_only" if name in ("light_check", "batch_notify") else "none"
    post = _choice(data.get("post", default_post), f"{key}.post", ("self_channel_only", "none"))
    kb_default = "propose" if name == "case_extract" else "none"
    kb_write = _choice(data.get("kb_write", kb_default), f"{key}.kb_write", ("propose", "none"))
    fallback = data.get("fallback", True)
    if not isinstance(fallback, bool):
        raise _fail(f"{key}.fallback", "must be true or false")
    if runner == "code" and (size or skill or post == "self_channel_only"):
        raise _fail(key, "a code job cannot have size, skill or post: self_channel_only")
    if runner == "agent" and not (size and skill):
        raise _fail(key, "an agent job needs size and skill")
    if name == "usage_snapshot" and runner != "code":
        raise _fail(key, "usage_snapshot needs runner: code")
    if name == "usage_report" and (runner != "agent" or size != "small" or fallback
                                   or post != "self_channel_only" or kb_write != "none"
                                   or skill != "comms-usage-report" or not data.get("requires")):
        raise _fail(key, "usage_report needs one small agent, comms-usage-report, self_channel_only, "
                         "requires with a post tool, kb_write: none and fallback: false")
    return JobConfig(
        name=name, schedule=_check_schedule(data["schedule"], f"{key}.schedule"), runner=runner,
        size=size, skill=skill, harness=_choice(data.get("harness", "primary"), f"{key}.harness",
                                                ("primary", "fallback")),
        post=post, kb_write=kb_write, cwd=_optional_string(data.get("cwd"), f"{key}.cwd"),
        timeout_minutes=_positive_int(data.get("timeout_minutes", 20), f"{key}.timeout_minutes"),
        fallback=fallback, baseline=_optional_string(data.get("baseline"), f"{key}.baseline"),
        requires=_string_list(data.get("requires", []), f"{key}.requires"),
        mcp_servers=(_string_list(data["mcp_servers"], f"{key}.mcp_servers")
                     if data.get("mcp_servers") is not None else None),
    )


def _check_requires(sources: dict[str, SourceConfig], jobs: dict[str, JobConfig]) -> None:
    """Every `requires` entry names a source capability with a tool, served by a server the job keeps."""
    for name, job in jobs.items():
        for i, entry in enumerate(job.requires):
            key = f"jobs.{name}.requires[{i}]"
            source_name, _, capability = entry.partition(".")
            source = sources.get(source_name)
            if source is None or capability not in CAPABILITIES:
                raise _fail(key, "must be <source>.read or <source>.post for a configured source")
            if name == "usage_report" and capability != "post":
                raise _fail(key, "usage_report requires a post tool")
            if not source.tool_for(capability):
                raise _fail(key, f"sources.{source_name}.{CAPABILITIES[capability]} is not set")
            if job.mcp_servers is not None and not source.server:
                raise _fail(f"sources.{source_name}.server",
                            f"is required: jobs.{name} limits its MCP servers and requires {entry}")
            if job.mcp_servers is not None and source.server and source.server not in job.mcp_servers:
                raise _fail(f"jobs.{name}.mcp_servers", f"must keep '{source.server}', which {entry} needs")


def _parse_jobs(value: object) -> dict[str, JobConfig]:
    if not isinstance(value, dict) or not value:
        raise _fail("jobs", "must be a non-empty mapping")
    for name in value:
        if name not in KNOWN_JOBS:
            raise _fail(f"jobs.{name}", "unknown job")
    return {name: _parse_job(name, raw) for name, raw in value.items()}


def _check_caps(harness: HarnessConfig, jobs: dict[str, JobConfig]) -> None:
    """Every harness an agent job can run on needs a daily cap, so no harness runs without a limit."""
    agent_jobs = [job for job in jobs.values() if job.runner == "agent"]
    usable = []
    if any(job.harness == "primary" for job in agent_jobs):
        usable.append(harness.primary.agent)
    if harness.fallback is not None and any(job.harness == "fallback" or job.fallback for job in agent_jobs):
        usable.append(harness.fallback.agent)
    for agent in usable:
        if agent not in harness.daily_caps:
            raise _fail(f"harness.daily_caps.{agent}", "is required: every harness a job can run on needs a daily cap")


def _investigation_servers(value: object) -> tuple[str, ...]:
    items = _string_list(value, "card.investigation_servers")
    for i, item in enumerate(items):
        if item not in INVESTIGATION_SERVERS:
            raise _fail(f"card.investigation_servers[{i}]",
                        f"must be one of: {', '.join(INVESTIGATION_SERVERS)}")
    if len(set(items)) != len(items):
        raise _fail("card.investigation_servers", "has a duplicate server")
    return items


def parse_config(data: object, *, profile: str | None = None) -> CommsConfig:
    top = ("version", "profile", "self_channel", "sources", "filters", "text_window_days", "lanes",
           "delivery", "sitting", "shared", "harness", "jobs", "sync", "card")
    required = ("version", "profile", "self_channel", "filters", "delivery", "harness", "jobs")
    root = _mapping(data, "", top, required)
    if root["version"] != 1 or isinstance(root["version"], bool):
        raise _fail("version", "must be 1")
    name = _string(root["profile"], "profile")
    if profile is not None and name != profile:
        raise _fail("profile", f"is '{name}' but profile '{profile}' was requested")
    lanes = _mapping(root.get("lanes", {}), "lanes", ("urgent_judge",))
    shared = _mapping(root.get("shared", {}), "shared", ("allow_list",))
    harness, jobs = _parse_harness(root["harness"], name), _parse_jobs(root["jobs"])
    for job_name, job in jobs.items():
        if job.harness == "fallback" and harness.fallback is None:
            raise _fail(f"jobs.{job_name}.harness", "is fallback but harness.fallback is not configured")
    _check_caps(harness, jobs)
    sources = _parse_sources(root.get("sources"))
    _check_requires(sources, jobs)
    sync = _mapping(root.get("sync") or {}, "sync", ("first_read_days", "reread_max_threads",
                                                         "reread_max_age_days", "dm_context_messages"))
    card = _mapping(root.get("card") or {}, "card", ("read_max_threads", "read_max_messages",
                                                     "refresh_max_per_run", "investigate_max_calls",
                                                     "investigation_servers"))
    return CommsConfig(
        version=1, profile=name, self_channel=_string(root["self_channel"], "self_channel"),
        sources=sources, filters=_parse_filters(root["filters"]),
        text_window_days=_positive_int(root.get("text_window_days", 90), "text_window_days"),
        lanes=LanesConfig(_choice(lanes.get("urgent_judge", "agent"), "lanes.urgent_judge", ("agent",))),
        delivery=_parse_delivery(root["delivery"]), sitting=_parse_sitting(root.get("sitting")),
        shared=SharedConfig(_allow_list(shared.get("allow_list", []))),
        harness=harness, jobs=jobs,
        sync=SyncConfig(
            _positive_int(sync.get("first_read_days", 7), "sync.first_read_days"),
            _positive_int(sync.get("reread_max_threads", 40), "sync.reread_max_threads"),
            _positive_int(sync.get("reread_max_age_days", 14), "sync.reread_max_age_days"),
            _bounded_int(sync.get("dm_context_messages", 20), "sync.dm_context_messages", 0, 200)),
        card=CardConfig(
            _bounded_int(card.get("read_max_threads", 4), "card.read_max_threads", 1, 20),
            _bounded_int(card.get("read_max_messages", 200), "card.read_max_messages", 1, 1000),
            _bounded_int(card.get("refresh_max_per_run", 5), "card.refresh_max_per_run", 0, 50),
            _bounded_int(card.get("investigate_max_calls", 4), "card.investigate_max_calls", 0, 20),
            _investigation_servers(card.get("investigation_servers", list(INVESTIGATION_SERVERS)))),
    )


def _expand(value: str, home: str) -> Path:
    if value == "~" or value.startswith("~/"):
        value = home + value[1:]
    return Path(value.replace("$HOME", home)).expanduser()


def comms_config_path(profile: str, environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    home = env.get("HOME", str(Path.home()))
    configured = env.get("EOS_PROFILE_ROOT")
    root = _expand(configured, home) if configured else Path(home) / ".config" / "eos" / "profiles"
    return root / profile / "comms.yaml"


def ensure_outside_repo(path: Path, environ: Mapping[str, str] | None) -> None:
    env = os.environ if environ is None else environ
    root = Path(env["EOS_ROOT"]).expanduser() if env.get("EOS_ROOT") else eos_root()
    if Path(path).expanduser().resolve().is_relative_to(root.resolve()):
        raise CommsConfigError(f"path: {path} is inside the EOS repo", "path")


def load_config(profile: str, *, path: Path | None = None,
                environ: Mapping[str, str] | None = None) -> CommsConfig:
    target = Path(path) if path is not None else comms_config_path(profile, environ)
    ensure_outside_repo(target, environ)
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CommsConfigError(f"path: cannot read {target}: {exc.strerror}", "path") from exc
    except yaml.YAMLError as exc:
        raise CommsConfigError(f"path: {target} is not valid YAML", "path") from exc
    config = parse_config(data, profile=profile)
    return CommsConfig(**{**config.__dict__, "path": target})
