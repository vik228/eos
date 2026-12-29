"""Card investigation: allow-lists, findings, config, checks field and migration 9 (synthetic data only)."""

from __future__ import annotations

from investigation_support import neutral_policy, READ_TOOLS, CALL_TOOL, CALL_READ_REFS

from types import SimpleNamespace

import pytest
import yaml
from comms_support import PROFILE, call, conn, env, seed_thread, tid_of  # noqa: F401

from eos_kb.comms import investigate as inv, store
from eos_kb.comms.config import CardConfig, CommsConfigError, parse_config
from eos_kb.comms.errors import CommsError

T = tid_of("T1")


def tc(name, args=None, failed=False):
    return SimpleNamespace(name=name, args=args or {}, failed=failed)


@pytest.mark.parametrize("server,tool", [(s, t) for s, ts in READ_TOOLS.items() for t in ts
                                         if t != CALL_TOOL])
def test_every_read_tool_passes(server, tool):
    assert inv.investigation_findings([tc(f"mcp__{server}__{tool}")]) == []
    assert inv.investigation_findings([tc(f"mcp__{server.replace('-', '_')}__{tool}")]) == []


@pytest.mark.parametrize("name", [
    "mcp__sample-gateway__sample_upsert_provider", "mcp__sample-gateway__sample_remove_provider",
    "mcp__sample-gateway__sample_remove_provider_client", "mcp__sample-gateway__sample_bind_provider_agent",
    "mcp__sample-gateway__sample_unbind_provider_agent", "mcp__sample-gateway__sample_disconnect_provider",
    "mcp__sample-gateway__upsert_catalog", "mcp__sample-gateway__sample_dry_run", "mcp__sample-gateway__brand_new",
    "mcp__sample-logs__create_alert_rule", "mcp__sample-logs__update_dashboard", "mcp__sample-logs__delete_alert_rule",
    "mcp__sample-logs__set_alert_rule_state", "mcp__sample-logs__suppress_insight", "mcp__sample-logs__create_saved_view",
    "mcp__sample-logs__post", "mcp__sample-logs__claim", "mcp__sample-logs__task", "mcp__sample-logs__handoff", "mcp__sample-logs__done",
    "mcp__sample-logs__release", "mcp__sample-logs__answer", "mcp__sample-logs__unknown_tool"])
def test_write_and_unknown_tools_are_flagged_even_when_failed(name):
    for failed in (False, True):
        notes = inv.investigation_findings([tc(name, {"x": "SECRETVALUE"}, failed)])
        assert len(notes) == 1 and name.rsplit("__", 1)[1] in notes[0] and "SECRETVALUE" not in notes[0]


def test_other_servers_are_ignored():
    assert inv.investigation_findings([tc("mcp__slack__slack_send_message"), tc("Bash"), tc("mcp__x__")]) == []


@pytest.mark.parametrize("ref", [*CALL_READ_REFS, "@sample_data.schema_change.get",
                                 "@sample_data.pipeline_admin.cdc-source-status"])
def test_sample_call_read_refs_pass(ref):
    assert inv.investigation_findings([tc("mcp__sample-gateway__sample_call", {"ref": ref, "params": {"id": "1"}})]) == []


CDC_TOOL_REFS = [f"@sample_data.tool.sample_cdc_{n}" for n in (
    "get_health", "get_source_status", "get_source_freshness", "get_submission", "list_backfills", "list_sources",
    "list_tables", "read_sync", "count_exact", "check_schema_drift")]


@pytest.mark.parametrize("ref", CDC_TOOL_REFS)
def test_cdc_tool_read_refs_are_allowed_and_classified_cdc(ref):
    assert inv.ref_kind(ref) == "cdc" and ref in CALL_READ_REFS
    assert inv.investigation_findings([tc("mcp__sample-gateway__sample_call", {"ref": ref, "params": {}})]) == []


@pytest.mark.parametrize("ref", [f"@sample_data.tool.sample_cdc_{n}" for n in (
    "restart_source", "start_backfill", "stop_source", "register_source", "sync_schema", "set_config")])
def test_cdc_tool_write_refs_are_flagged(ref):
    assert inv.ref_kind(ref) is None
    assert len(inv.investigation_findings([tc("mcp__sample-gateway__sample_call", {"ref": ref, "params": {}})])) == 1


@pytest.mark.parametrize("ref", [
    "@sample_data.tool.sample_submit_schema_change", "sample_approve_schema_change", "cdc-source-restart",
    "@x.cdc-backfill-start", "@x.sample_get_schema_change_now", "evil/sample_get_schema_change/delete", "", None, 5,
    "@sample_data.tool.sample_approve_schema_change#/sample_get_schema_change",
    "@sample_data.tool.sample_approve_schema_change?x=:sample_get_schema_change", "@core.sample_get_schema_change",
    "sample_get_schema_change", "cdc-source-status", "@sample_data.pipeline_admin.cdc-source-status/restart",
    " @sample_data.schema_change.get", "@sample_data.schema_change.approve"])
def test_sample_call_write_refs_are_flagged_without_args(ref):
    notes = inv.investigation_findings([tc("mcp__sample-gateway__sample_call",
                                           {"ref": ref, "params": {"tenant_id": "TENANTVALUE"}}, failed=True)])
    assert len(notes) == 1 and "TENANTVALUE" not in notes[0]


def test_sample_call_missing_ref_or_args():
    assert len(inv.investigation_findings([tc("mcp__sample-gateway__sample_call")])) == 1
    assert len(inv.investigation_findings([SimpleNamespace(name="mcp__sample-gateway__sample_call", args=None,
                                                           failed=False)])) == 1


def test_config_defaults():
    card = CardConfig()
    assert card.investigate_max_calls == 4 and card.investigation_servers == ("sample-gateway", "sample-logs")


@pytest.fixture
def parse(env):
    data = yaml.safe_load(open(env["EOS_PROFILE_ROOT"] + f"/{PROFILE}/comms.yaml"))
    return lambda extra: parse_config({**data, "card": extra}, profile=PROFILE)


def test_configparse(parse):
    assert parse({}).card.investigate_max_calls == 4
    ok = parse({"investigate_max_calls": 0, "investigation_servers": ["sample-logs"]}).card
    assert ok.investigate_max_calls == 0 and ok.investigation_servers == ("sample-logs",)
    assert parse({"investigate_max_calls": 20}).card.investigate_max_calls == 20
    for bad in ({"investigate_max_calls": 21}, {"investigate_max_calls": -1}, {"investigate_max_calls": True},
                {"investigation_servers": "sample-logs"},
                {"investigation_servers": ["sample-logs", "sample-logs"]}):
        with pytest.raises(CommsConfigError):
            parse(bad)


def test_investigation_context(parse):
    cfg = parse({})
    ctx = inv.investigation_context(cfg)
    assert ctx["budget_calls_per_card"] == 4 and set(ctx["servers"]) == {"sample-gateway", "sample-logs"}
    assert "@sample_data.pipeline_admin.cdc-source-status" in ctx["servers"]["sample-gateway"]["call_tools"]["sample_call"]["refs"]
    assert "search_logs" in ctx["servers"]["sample-logs"]["tools"] and set(ctx["ask_types"]) >= {"schema_change", "pr"}
    off = inv.investigation_context(parse({"investigate_max_calls": 0}))
    assert off["budget_calls_per_card"] == 0 and off["servers"] == {}
    only = inv.investigation_context(parse({"investigation_servers": ["sample-logs"]}))
    assert list(only["servers"]) == ["sample-logs"]


def put(env, conn, **extra):
    seed_thread(env, conn, "T1", title=None)
    call(env, conn, "comms_triage_put", thread_id=T, lane="asks")
    args = dict(thread_id=T, run_id=1, body_md="[asks] review change set", live_state="state not checked",
                title="Approve the schema change for billing", action="Approve the change set", reads=[T])
    args.update(extra)
    return call(env, conn, "comms_card_put", **args)


def test_checks_are_stored_and_rendered(env, conn):
    checks = [{"what": "change set 50cd0fe0", "result": "rejected, 3 ops"},
              {"what": "prod logs", "not_checked": "sample-logs not reachable"}]
    cid = put(env, conn, checks=checks)["card_id"]
    body = call(env, conn, "comms_card", id=cid)["card"]["body_md"]
    assert "Checked: change set 50cd0fe0 - rejected, 3 ops" in body
    assert "Not checked: prod logs (sample-logs not reachable)" in body
    assert body.splitlines()[-1].startswith("Live state:")
    import json
    assert json.loads(conn.execute("SELECT checks_json FROM cards WHERE id = ?", (cid,)).fetchone()[0]) == checks


def test_checks_absent_and_not_duplicated(env, conn):
    cid = put(env, conn, body_md="[asks] x\nChecked: a - b", checks=[{"what": "a", "result": "b"}])["card_id"]
    assert call(env, conn, "comms_card", id=cid)["card"]["body_md"].count("Checked: a - b") == 1
    assert conn.execute("SELECT checks_json FROM cards WHERE id = ?", (cid,)).fetchone()[0] is not None


def test_no_checks_stores_null(env, conn):
    cid = put(env, conn)["card_id"]
    assert conn.execute("SELECT checks_json FROM cards WHERE id = ?", (cid,)).fetchone()[0] is None


@pytest.mark.parametrize("bad", [
    "x", [{"what": "a"}], [{"what": "a", "result": "b", "not_checked": "c"}], [{"result": "b"}],
    [{"what": "a", "result": "b", "extra": "c"}], [{"what": "a\nb", "result": "c"}], [{"what": "", "result": "c"}],
    [{"what": "a", "result": 5}], ["a"], [{"what": "a", "result": "b"}] * 7])
def test_bad_checks_are_refused(env, conn, bad):
    with pytest.raises(CommsError) as exc:
        put(env, conn, checks=bad)
    assert exc.value.key.startswith("checks")
    assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0


def test_six_checks_allowed(env, conn):
    put(env, conn, checks=[{"what": f"w{i}", "result": "ok"} for i in range(6)])


def test_checks_pass_the_sensitive_filter(env, conn):
    with pytest.raises(CommsError) as exc:
        put(env, conn, checks=[{"what": "request", "result": "asks for a salary advance"}])
    assert exc.value.key == "checks[0]"


def test_migration_9_adds_checks_column(tmp_path):
    assert store.MIGRATIONS[-1][0] == 9
    db = store.connect(tmp_path / "s" / "c.sqlite3")
    assert "checks_json" in {r[1] for r in db.execute("PRAGMA table_info(cards)")}
    assert store.schema_version(db) == 9


@pytest.mark.parametrize("extra", [{"op": "approve"}, {"operation": "x"}, {"action": "y"}, {"tenant": "t"}])
def test_sample_call_extra_args_are_flagged(extra):
    args = {"ref": "@sample_data.schema_change.get", "params": {"id": "1"}, **extra}
    notes = inv.investigation_findings([tc("mcp__sample-gateway__sample_call", args)])
    assert len(notes) == 1 and "approve" not in notes[0]


def test_unrecognised_ref_note_is_fixed_text():
    notes = inv.investigation_findings([tc("mcp__sample-gateway__sample_call", {"ref": "@evil.REFSECRET"})])
    assert notes == ["sample-gateway: sample_call with an unrecognised ref"]


@pytest.mark.parametrize("bad", [
    [{"what": "a" * 81, "result": "b"}], [{"what": "a", "result": "b" * 161}], [{"what": "a", "not_checked": "c" * 161}],
    [{"what": "db", "result": "postgres://u:p@h/db"}], [{"what": "db", "result": "https://user:pw@host/x"}],
    [{"what": "x", "result": "password=abc"}], [{"what": "x", "result": "token=abc"}],
    [{"what": "x", "result": "secret: abc"}], [{"what": "x", "result": "Bearer abcdef"}],
    [{"what": "x", "result": "key AKIAABCDEFGHIJKLMNOP"}], [{"what": "x", "result": "xoxb-123"}],
    [{"what": "x", "result": "-----BEGIN KEY"}], [{"what": "x", "result": "a" * 40}],
    [{"what": "x", "not_checked": "mongodb+srv://host/db"}], [{"what": "x", "result": "redis://host"}],
    [{"what": "x", "result": "mysql://host"}]])
def test_checks_length_and_secret_guard(env, conn, bad):
    with pytest.raises(CommsError):
        put(env, conn, checks=bad)


def test_checks_at_the_limits_pass(env, conn):
    put(env, conn, checks=[{"what": "word " * 16, "result": "b " * 79}])


# check kind vs call kind (card_reads.unverified_checks)

import json as _json
from eos_kb.comms import card_reads


def _card_with(conn, checks):
    conn.execute("INSERT INTO cards(thread_id, run_id, created_at, body_md, pointers_json, status, checks_json) "
                 "VALUES (?, 1, '2026-01-01T00:00:00Z', 'b', '[]', 'open', ?)", (T, _json.dumps(checks)))
    conn.commit()


def _unverified(conn, calls):
    out = card_reads.unverified_checks(conn, calls, None, ["sample-gateway", "sample-logs"],
                                       ("2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z"))
    return [w for _, ws in out for w in ws]


def _gw(ref, **params):
    return tc("mcp__sample-gateway__sample_call", {"ref": ref, "params": params})


def test_check_kinds():
    k = card_reads.check_kind
    assert k("schema change 50cd0fe0") == "schema" and k("change set x") == "schema"
    assert k("cdc connector lag") == "cdc" and k("source status") == "cdc"
    assert k("prod logs") == "logs" and k("open alert") == "logs"
    assert k("PR 42 state") == "pr" and k("pull request merged") == "pr" and k("something") == "any"


def test_matching_call_verifies(env, conn):
    seed_thread(env, conn, "T1", title=None)
    _card_with(conn, [{"what": "schema change 50cd0fe0", "result": "rejected"}])
    assert _unverified(conn, [_gw("@sample_data.schema_change.get", id="50cd0fe0")]) == []


@pytest.mark.parametrize("calls", [
    [tc("mcp__sample-gateway__sample_whoami")],
    [_gw("@sample_data.pipeline_admin.cdc-source-status", id="50cd0fe0")],
    [tc("mcp__sample-logs__search_logs", {"q": "50cd0fe0"})],
    [_gw("@sample_data.schema_change.get", id="aaaaaaaa")],
    [tc("mcp__sample-gateway__sample_call", {"ref": "@sample_data.schema_change.get", "op": "approve",
                                         "params": {"id": "50cd0fe0"}})],
    [tc("mcp__sample-gateway__sample_call", {"ref": "@sample_data.schema_change.get", "params": {"id": "50cd0fe0"}},
        failed=True)],
    [tc("Bash", {"command": "gh api -X POST repos/o/r/issues -f id=50cd0fe0"})]])
def test_wrong_or_missing_call_does_not_verify_schema_check(env, conn, calls):
    seed_thread(env, conn, "T1", title=None)
    _card_with(conn, [{"what": "schema change 50cd0fe0", "result": "rejected"}])
    assert _unverified(conn, calls) == ["schema change 50cd0fe0"]


def test_count_of_calls_must_cover_claims(env, conn):
    seed_thread(env, conn, "T1", title=None)
    _card_with(conn, [{"what": "prod logs", "result": "ok"}, {"what": "open alerts", "result": "none"}])
    assert len(_unverified(conn, [tc("mcp__sample-logs__search_logs")])) == 1
    assert _unverified(conn, [tc("mcp__sample-logs__search_logs"), tc("mcp__sample-logs__list_alerts")]) == []


def test_pr_check_needs_gh_pr_read(env, conn):
    seed_thread(env, conn, "T1", title=None)
    _card_with(conn, [{"what": "PR 42 state", "result": "merged"}])
    ok = tc("Bash", {"command": "gh pr view 42 -R o/r --json state"})
    assert _unverified(conn, [ok]) == []
    for cmd in ("gh api -X POST repos/o/r/pulls/42", "gh pr view 42; gh api -X POST x", "gh pr merge 42",
                "gh pr view 41 -R o/r"):
        assert _unverified(conn, [tc("Bash", {"command": cmd})]) == ["PR 42 state"]
    assert _unverified(conn, [tc("mcp__sample-logs__search_logs")]) == ["PR 42 state"]
