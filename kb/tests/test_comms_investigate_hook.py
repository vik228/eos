"""PreToolUse hook for the card job (synthetic data only)."""

from __future__ import annotations

from investigation_support import neutral_policy, READ_TOOLS, CALL_TOOL, CALL_READ_REFS

import json
import subprocess
import sys

import pytest

from eos_kb.comms import investigate as inv
from eos_kb.comms import investigate_hook as hook

GW = "mcp__sample-gateway__"


def payload(name, tool_input=None):
    return json.dumps({"tool_name": name, "tool_input": tool_input or {}, "hook_event_name": "PreToolUse"})


def test_decide_allows_reads_and_other_tools():
    assert hook.decide(GW + "sample_call", {"ref": "@sample_data.schema_change.get", "params": {}}) == (True, "")
    assert hook.decide("mcp__sample-logs__search_logs", {"q": "x"}) == (True, "")
    assert hook.decide("mcp__sample-gateway__sample_whoami", {}) == (True, "")
    assert hook.decide("Bash", {"command": "ls"}) == (True, "")
    assert hook.decide("mcp__slack__slack_send_message", {})[0] is False


@pytest.mark.parametrize("name,args", [
    (GW + "sample_call", {"ref": "@sample_data.tool.sample_approve_schema_change#/sample_get_schema_change"}),
    (GW + "sample_call", {"ref": "@core.sample_get_schema_change"}),
    (GW + "sample_call", {"ref": "sample_get_schema_change"}),
    (GW + "sample_call", {"ref": "@sample_data.schema_change.get", "op": "approve"}),
    (GW + "sample_call", {}),
    (GW + "sample_upsert_provider", {}), (GW + "sample_dry_run", {}),
    ("mcp__sample-logs__create_alert_rule", {}), ("mcp__sample-logs__post", {})])
def test_decide_denies(name, args):
    allowed, reason = hook.decide(name, args)
    assert not allowed and reason and "approve" not in reason


@pytest.mark.parametrize("name", ["get_health", "get_source_status", "get_source_freshness", "get_submission",
                                  "list_backfills", "list_sources", "list_tables", "read_sync", "count_exact",
                                  "check_schema_drift"])
def test_decide_allows_each_cdc_read_ref(name):
    assert hook.decide(GW + "sample_call", {"ref": f"@sample_data.tool.sample_cdc_{name}", "params": {}}) == (True, "")


@pytest.mark.parametrize("name", ["restart_source", "start_backfill", "stop_source", "sync_schema"])
def test_decide_denies_cdc_write_refs(name):
    assert not hook.decide(GW + "sample_call", {"ref": f"@sample_data.tool.sample_cdc_{name}"})[0]


def test_decide_matches_findings():
    cases = [(GW + "sample_call", {"ref": r}) for r in (*CALL_READ_REFS, "@x.y", "")]
    for name, args in cases:
        assert hook.decide(name, args)[0] == (inv.investigation_findings(
            [type("C", (), {"name": name, "args": args, "failed": False})()]) == [])


def test_run_deny_json_contract():
    out = json.loads(hook.run(payload(GW + "sample_call", {"ref": "@evil.SECRETREF"})))
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse" and spec["permissionDecision"] == "deny"
    assert spec["permissionDecisionReason"] == hook.DENY_REASON and "SECRETREF" not in json.dumps(out)


def test_run_allows_silently():
    assert hook.run(payload(GW + "sample_whoami")) == ""
    assert hook.run(payload("Bash", {"command": "ls"})) == ""


@pytest.mark.parametrize("text", ["", "not json", "[]", "null", '{"tool_input": {}}', '{"tool_name": 5}'])
def test_bad_input_denies(text):
    assert json.loads(hook.run(text))["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_bad_tool_input_for_investigation_tool_denies():
    bad = json.dumps({"tool_name": GW + "sample_call", "tool_input": "oops"})
    assert json.loads(hook.run(bad))["hookSpecificOutput"]["permissionDecision"] == "deny"


def _cli(stdin):
    return subprocess.run([sys.executable, "-m", "eos_kb.comms.investigate_hook"], input=stdin, text=True,
                          capture_output=True, check=False)


def test_command_line_exit_zero_and_output():
    deny = _cli(payload("mcp__sample-logs__delete_alert_rule"))
    assert deny.returncode == 0 and json.loads(deny.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    ok = _cli(payload("mcp__sample-logs__search_logs"))
    assert ok.returncode == 0 and "deny" in ok.stdout
    bad = _cli("garbage")
    assert bad.returncode == 0 and "deny" in bad.stdout


def test_internal_error_exits_2_with_a_fixed_stderr_reason(monkeypatch, capsys):
    def boom(_text, *args):
        raise RuntimeError("SECRETREF")

    monkeypatch.setattr(hook, "run", boom)
    assert hook.main() == 2
    seen = capsys.readouterr()
    assert seen.out == "" and seen.err.strip() == hook.ERROR_REASON and "SECRETREF" not in seen.err
