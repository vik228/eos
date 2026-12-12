from __future__ import annotations

import json

import pytest
from comms_support import env  # noqa: F401

from eos_kb.cli import COMMAND_OWNERSHIP, NESTED_COMMANDS, ExitCode, main
from eos_kb.comms.kbcli import VERBS
from eos_kb.comms.tools import TOOL_FUNCTIONS

TID = "C0TEST0001:1"
CONV = {"id": "C0TEST0001", "source": "chat", "name": "team-a", "kind": "channel"}
THREAD = {"conversation_id": "C0TEST0001", "root_ts": "1", "permalink": "https://example.slack.com/a",
          "parts": [{"text": "Please review PR 42"}], "state": "open_ask", "author": "U0TEST0001", "title": "PR 42"}


@pytest.fixture(autouse=True)
def isolated(env, monkeypatch):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("EOS_COMMS_PROFILE", raising=False)


def run(capsys, *argv):
    code = main(["--json", "comms", *argv])
    captured = capsys.readouterr()
    return code, json.loads(captured.out or captured.err)


def test_grammar_is_wired():
    assert COMMAND_OWNERSHIP["comms"] == "Comms"
    assert set(NESTED_COMMANDS["comms"]) == set(VERBS)
    assert set(VERBS.values()) <= set(TOOL_FUNCTIONS)
    assert len(VERBS) == 31


def test_profile_is_required_unless_env_is_set(capsys, monkeypatch):
    code, out = run(capsys, "pending")
    assert code == ExitCode.VALIDATION and out["error"] == {"code": "comms.profile_required", "field_path": "$.profile"}
    monkeypatch.setenv("EOS_COMMS_PROFILE", "work")
    code, out = run(capsys, "pending")
    assert code == ExitCode.SUCCESS and out["status"] == "comms" and out["data"]["total"] == 0


def test_writes_and_reads_through_args_json(capsys):
    assert run(capsys, "conversation-upsert", "--profile", "work", "--args-json", json.dumps(CONV))[0] == 0
    assert run(capsys, "thread-upsert", "--profile", "work", "--args-json", json.dumps(THREAD))[0] == 0
    code, out = run(capsys, "threads", "--profile", "work", "--untriaged", "--limit", "5")
    assert code == 0 and [t["id"] for t in out["data"]["threads"]] == [TID]
    assert run(capsys, "triage-put", "--profile", "work", "--args-json",
               json.dumps({"thread_id": TID, "lane": "asks"}))[0] == 0
    code, out = run(capsys, "card-put", "--profile", "work", "--args-json",
                    json.dumps({"thread_id": TID, "run_id": 3, "body_md": "[asks] PR 42", "live_state": "state not checked",
                                "title": "Review PR 42", "action": "Review PR 42", "reads": [TID]}))
    card_id = out["data"]["card_id"]
    code, out = run(capsys, "pending", "--profile", "work", "--lane", "asks")
    assert out["data"]["lanes"]["asks"][0]["card_id"] == card_id
    code, out = run(capsys, "card", "--profile", "work", "--id", str(card_id))
    assert code == 0 and out["data"]["run_id"] == 3
    run(capsys, "draft-record", "--profile", "work", "--args-json",
        json.dumps({"thread_id": TID, "draft": "ok", "approved_text": "ok, add a rollback"}))
    code, out = run(capsys, "labels", "--profile", "work", "--last", "1")
    assert out["data"]["labels"][0]["source"] == "draft_edit"
    assert run(capsys, "resolve", "--profile", "work", "--args-json",
               json.dumps({"card_id": card_id, "outcome": "done"}))[0] == 0


def test_bad_input_exits_with_validation(capsys):
    code, out = run(capsys, "label", "--profile", "work", "--args-json", "[1]")
    assert code == ExitCode.VALIDATION and out["error"]["field_path"] == "$.args_json"
    code, out = run(capsys, "label", "--profile", "work", "--args-json", "{not json")
    assert code == ExitCode.VALIDATION
    code, out = run(capsys, "pending", "--profile", "work", "--args-json", '{"lane": "bogus"}')
    assert code == ExitCode.VALIDATION and out["error"]["field_path"] == "$.lane"
    code, out = run(capsys, "status", "--profile", "work", "--args-json", '{"now": "x"}')
    assert code == ExitCode.VALIDATION


def test_text_output_is_the_tool_text(capsys):
    assert main(["comms", "pending", "--profile", "work"]) == 0
    assert capsys.readouterr().out.strip() == "Nothing pending."
    assert main(["comms", "notification-record", "--profile", "work", "--args-json",
                 json.dumps({"kind": "batch", "item_ids": ["1"], "channel": "C0TEST0001", "body": "x"})]) == ExitCode.VALIDATION
    assert "self channel" in capsys.readouterr().err


def test_args_json_from_stdin(capsys, monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(CONV)))
    assert run(capsys, "conversation-upsert", "--profile", "work", "--args-json", "-")[0] == 0
