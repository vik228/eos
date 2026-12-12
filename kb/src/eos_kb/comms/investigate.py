"""Read-only investigation for the card job: which tools it may use, and a check of what it really called.

The allow-lists are code, not config: config only picks which of the known servers a run may use. A call on an
investigation server to a tool that is not on its read list, or a `sample_call` to a ref that is not a read ref, is a
violation. Notes name tools and refs only, never argument values.
"""

from __future__ import annotations

from typing import Any, Sequence

from .read_tools import normalize_server, split_mcp_name

GATEWAY_SERVER = "sample-gateway"
sample-logs_SERVER = "sample-logs"
INVESTIGATION_SERVERS: tuple[str, ...] = (GATEWAY_SERVER, sample-logs_SERVER)
sample_CALL_TOOL = "sample_call"

GATEWAY_READ_TOOLS: tuple[str, ...] = (
    "sample_search_resources", "sample_describe_resource", sample_CALL_TOOL, "sample_whoami", "list_catalog")
sample-logs_READ_TOOLS: tuple[str, ...] = (
    "search_logs", "get_alerts_overview", "list_alerts", "get_alert", "get_active_alerts_count", "get_histogram",
    "get_log_patterns", "get_emerging_log_patterns", "compare_windows", "get_services", "get_trace",
    "list_datasets", "get_dataset_attributes", "get_field_values", "query_metrics", "get_surrounding_logs")
READ_TOOLS: dict[str, tuple[str, ...]] = {GATEWAY_SERVER: GATEWAY_READ_TOOLS, sample-logs_SERVER: sample-logs_READ_TOOLS}

SCHEMA_CHANGE_READ_REFS: tuple[str, ...] = (
    "@sample_data.schema_change.list", "@sample_data.schema_change.get",
    "@sample_data.tool.sample_list_schema_changes", "@sample_data.tool.sample_get_schema_change")
CDC_READ_NAMES: tuple[str, ...] = (
    "cdc-sources-read", "cdc-source-status", "cdc-source-freshness", "cdc-health-read", "cdc-tables-list",
    "cdc-backfills-list", "cdc-schema-check", "cdc-sync-read", "cdc-exact-counts", "cdc-submission-read")
# Live sample-dev gateway catalog: CDC reads are callable as `@sample_data.tool.<name>`. Only these reads; every other
# sample_cdc_* tool (start, stop, restart, register, set, sync_schema, ...) is a write and stays off the list.
CDC_TOOL_READ_NAMES: tuple[str, ...] = (
    "sample_cdc_get_health", "sample_cdc_get_source_status", "sample_cdc_get_source_freshness", "sample_cdc_get_submission",
    "sample_cdc_list_backfills", "sample_cdc_list_sources", "sample_cdc_list_tables", "sample_cdc_read_sync",
    "sample_cdc_count_exact", "sample_cdc_check_schema_drift")
CDC_READ_REFS: tuple[str, ...] = tuple(f"@sample_data.tool.{name}" for name in CDC_TOOL_READ_NAMES) + tuple(
    f"@sample_data.{ns}.{name}" for ns in ("pipeline_admin", "pipeline") for name in CDC_READ_NAMES)
sample_CALL_READ_REFS: tuple[str, ...] = SCHEMA_CHANGE_READ_REFS + CDC_READ_REFS
sample_CALL_ARG_KEYS = frozenset({"ref", "params"})

ASK_TYPES: dict[str, str] = {
    "schema_change": "sample-gateway sample_call: @sample_data.schema_change.get or .list "
                     "(status, ops summary, failure reason)",
    "prod_issue": "sample-logs: get_alerts_overview, then search_logs in a narrow window",
    "connection": "sample-gateway sample_call: a cdc read ref such as @sample_data.tool.sample_cdc_get_source_status",
    "pr": "gh pr view and gh pr checks (read-only, as in Live state check)",
}

def _get(call: Any, key: str) -> Any:
    return call.get(key) if isinstance(call, dict) else getattr(call, key, None)


def ref_kind(ref: Any) -> str | None:
    """`schema` or `cdc` when the whole ref is exactly an allowed read ref, else None."""
    if isinstance(ref, str):
        if ref in SCHEMA_CHANGE_READ_REFS:
            return "schema"
        if ref in CDC_READ_REFS:
            return "cdc"
    return None


def check_call(server: str, tool: str, args: Any) -> str | None:
    """None when a call on an investigation server (normalized name) is allowed, else a fixed-text note.
    Never echoes a ref or an argument value."""
    if tool not in READ_TOOLS[server]:
        return f"{server}: called {tool[:80]}, which is not a read tool for the card job"
    if server == GATEWAY_SERVER and tool == sample_CALL_TOOL:
        if not isinstance(args, dict):
            return f"{server}: {tool} called without a ref"
        if set(args) - sample_CALL_ARG_KEYS:
            return f"{server}: {tool} called with arguments that are not ref and params"
        if not isinstance(args.get("ref"), str) or not args["ref"].strip():
            return f"{server}: {tool} called without a ref"
        if ref_kind(args["ref"]) is None:
            return f"{server}: {tool} with an unrecognised ref"
        if args.get("params") is not None and not isinstance(args["params"], dict):
            return f"{server}: {tool} called with arguments that are not ref and params"
    return None


def investigation_server(name: str) -> tuple[str, str] | None:
    """(canonical investigation server, tool) for an `mcp__<server>__<tool>` name, else None."""
    parts = split_mcp_name(name)
    servers = {normalize_server(s): s for s in INVESTIGATION_SERVERS}
    if parts is None or normalize_server(parts[0]) not in servers:
        return None
    return servers[normalize_server(parts[0])], parts[1]


def investigation_findings(tool_calls: Sequence[Any]) -> list[str]:
    """One short note per call that left the read-only lists. Failed calls count: an attempt is a violation."""
    out: list[str] = []
    for call in tool_calls:
        hit = investigation_server(str(_get(call, "name") or ""))
        if hit is None:
            continue
        note = check_call(hit[0], hit[1], _get(call, "args"))
        if note:
            out.append(note)
    return out


def investigation_context(cfg: Any) -> dict[str, Any]:
    """The run-context entry `investigation`: the call budget, the usable servers with their read tools."""
    card = cfg.card
    on = card.investigate_max_calls > 0
    servers: dict[str, Any] = {}
    for server in card.investigation_servers if on else ():
        entry: dict[str, Any] = {"tools": list(READ_TOOLS[server])}
        if server == GATEWAY_SERVER:
            entry["sample_call_refs"] = list(sample_CALL_READ_REFS)
        servers[server] = entry
    return {"budget_calls_per_card": card.investigate_max_calls if on else 0, "servers": servers,
            "ask_types": dict(ASK_TYPES)}
