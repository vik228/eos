"""Exact read-only investigation checks shared by the hook and card jobs."""

from typing import Any, Sequence

from .investigation_policy import policy
from .read_tools import normalize_server, split_mcp_name


def _get(call: Any, key: str) -> Any:
    return call.get(key) if isinstance(call, dict) else getattr(call, key, None)


def ref_kind(ref: Any, profile='work') -> str | None:
    if isinstance(ref, str):
        for server in policy(profile)[0]['servers'].values():
            for call in server['call_tools'].values():
                if ref in call['refs']:
                    return call['refs'][ref]
    return None


def check_call(server: str, tool: str, args: Any, profile='work') -> str | None:
    entry = policy(profile)[0]['servers'].get(server, {})
    if tool not in entry.get('tools', ()):
        return f'{server}: called {tool[:80]}, which is not a read tool for the card job'
    call = entry['call_tools'].get(tool)
    if call is not None:
        if not isinstance(args, dict) or not isinstance(args.get('ref'), str):
            return f'{server}: {tool} called without a ref'
        if set(args) - set(call['arg_keys']) or (args.get('params') is not None and not isinstance(args['params'], dict)):
            return f'{server}: {tool} called with arguments outside the policy'
        if args['ref'] not in call['refs']:
            return f'{server}: {tool} with an unrecognised ref'
    return None


def investigation_server(name: str, profile='work') -> tuple[str, str] | None:
    parts = split_mcp_name(name)
    servers = {normalize_server(s): s for s in policy(profile)[0]['servers']}
    if parts is None or normalize_server(parts[0]) not in servers:
        return None
    return servers[normalize_server(parts[0])], parts[1]


def investigation_findings(tool_calls: Sequence[Any], profile='work') -> list[str]:
    out = []
    for call in tool_calls:
        hit = investigation_server(str(_get(call, 'name') or ''), profile)
        if hit and (note := check_call(*hit, _get(call, 'args'), profile)):
            out.append(note)
    return out


def investigation_context(cfg: Any) -> dict[str, Any]:
    entry, reason = policy(cfg.profile)
    servers = {s: entry['servers'][s] for s in cfg.card.investigation_servers
               if cfg.card.investigate_max_calls > 0 and s in entry['servers']}
    return {'budget_calls_per_card': cfg.card.investigate_max_calls if servers else 0, 'servers': servers,
            'ask_types': entry['ask_types'], 'reason': reason}
