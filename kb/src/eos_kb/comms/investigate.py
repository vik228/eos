"""Read-only investigation for the card job: which tools it may use, and a check of what it really called.

The allow-lists are code, not config: config only picks which of the known servers a run may use. A call on an
investigation server to a tool that is not on its read list, or a `nova_call` to a ref that is not a read ref, is a
violation. Notes name tools and refs only, never argument values.
"""

from __future__ import annotations

from typing import Any, Sequence

from .read_tools import normalize_server, split_mcp_name

GATEWAY_SERVER = "nova-gateway"
CTRLB_SERVER = "ctrlb"
INVESTIGATION_SERVERS: tuple[str, ...] = (GATEWAY_SERVER, CTRLB_SERVER)
NOVA_CALL_TOOL = "nova_call"

GATEWAY_READ_TOOLS: tuple[str, ...] = (
    "nova_search_resources", "nova_describe_resource", NOVA_CALL_TOOL, "nova_whoami", "list_catalog")
CTRLB_READ_TOOLS: tuple[str, ...] = (
    "search_logs", "get_alerts_overview", "list_alerts", "get_alert", "get_active_alerts_count", "get_histogram",
    "get_log_patterns", "get_emerging_log_patterns", "compare_windows", "get_services", "get_trace",
    "list_datasets", "get_dataset_attributes", "get_field_values", "query_metrics", "get_surrounding_logs")
READ_TOOLS: dict[str, tuple[str, ...]] = {GATEWAY_SERVER: GATEWAY_READ_TOOLS, CTRLB_SERVER: CTRLB_READ_TOOLS}

SCHEMA_CHANGE_READ_REFS: tuple[str, ...] = (
    "@data_layer.schema_change.list", "@data_layer.schema_change.get",
    "@data_layer.tool.nova_list_schema_changes", "@data_layer.tool.nova_get_schema_change")
CDC_READ_NAMES: tuple[str, ...] = (
    "cdc-sources-read", "cdc-source-status", "cdc-source-freshness", "cdc-health-read", "cdc-tables-list",
    "cdc-backfills-list", "cdc-schema-check", "cdc-sync-read", "cdc-exact-counts", "cdc-submission-read")
# Live nova-dev gateway catalog: CDC reads are callable as `@data_layer.tool.<name>`. Only these reads; every other
# nova_cdc_* tool (start, stop, restart, register, set, sync_schema, ...) is a write and stays off the list.
CDC_TOOL_READ_NAMES: tuple[str, ...] = (
    "nova_cdc_get_health", "nova_cdc_get_source_status", "nova_cdc_get_source_freshness", "nova_cdc_get_submission",
    "nova_cdc_list_backfills", "nova_cdc_list_sources", "nova_cdc_list_tables", "nova_cdc_read_sync",
    "nova_cdc_count_exact", "nova_cdc_check_schema_drift")
CDC_READ_REFS: tuple[str, ...] = tuple(f"@data_layer.tool.{name}" for name in CDC_TOOL_READ_NAMES) + tuple(
    f"@data_layer.{ns}.{name}" for ns in ("pipeline_admin", "pipeline") for name in CDC_READ_NAMES)
NOVA_CALL_READ_REFS: tuple[str, ...] = SCHEMA_CHANGE_READ_REFS + CDC_READ_REFS
NOVA_CALL_ARG_KEYS = frozenset({"ref", "params"})

ASK_TYPES: dict[str, str] = {
    "schema_change": "nova-gateway nova_call: @data_layer.schema_change.get or .list "
                     "(status, ops summary, failure reason)",
    "prod_issue": "ctrlb: get_alerts_overview, then search_logs in a narrow window",
    "connection": "nova-gateway nova_call: a cdc read ref such as @data_layer.tool.nova_cdc_get_source_status",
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
    if server == GATEWAY_SERVER and tool == NOVA_CALL_TOOL:
        if not isinstance(args, dict):
            return f"{server}: {tool} called without a ref"
        if set(args) - NOVA_CALL_ARG_KEYS:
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
            entry["nova_call_refs"] = list(NOVA_CALL_READ_REFS)
        servers[server] = entry
    return {"budget_calls_per_card": card.investigate_max_calls if on else 0, "servers": servers,
            "ask_types": dict(ASK_TYPES)}
