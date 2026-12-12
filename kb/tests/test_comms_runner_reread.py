"""Run context: open threads a sync re-reads (with limits) and the gh availability probe for card research."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

from test_comms_runner import (NOW, Clock, FakeLauncher, assume_online, conn, db, env, make_cfg)  # noqa: F401

from eos_kb.comms import reread, runner
from eos_kb.comms.config import SyncConfig
from eos_kb.comms.store import iso

CONV = "C0TEST0101"


def add_thread(conn, ts, state="open_ask", *, conv=CONV, age_days=1, read_at=None, owner=None, lane="asks"):
    with conn:
        conn.execute("INSERT OR IGNORE INTO conversations(id, source, name, kind, watch_state) "
                     "VALUES (?, 'chat', ?, 'channel', 'watched')", (conv, conv))
        conn.execute(
            "INSERT INTO threads(id, conversation_id, root_ts, permalink, state, lane, owner, last_activity_at, "
            "last_read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"{conv}:{ts}", conv, ts, f"https://example.slack.com/archives/{conv}/p{ts.replace('.', '')}",
             state, lane, owner, None if age_days is None else iso(NOW - timedelta(days=age_days)), read_at))


def context_of(fake):
    return json.loads(fake.requests[0].prompt.split("```json\n")[1].split("\n```")[0])


def run(conn, env, tmp_path, job, cfg=None, **kwargs):
    fake = FakeLauncher(tmp_path, {})
    runner.run_job("work", job, cfg=cfg or make_cfg(), conn=conn, now=NOW, launcher=fake, clock=Clock(),
                   environ=env, online=lambda: True, catch_up=False, **kwargs)
    return fake


def test_sync_context_lists_open_and_waiting_threads_with_limits(conn, env, tmp_path):
    add_thread(conn, "1796000001.000100", "open_ask", owner="Asha")
    add_thread(conn, "1796000002.000100", "waiting_on_other", lane="waiting", owner="Ravi")
    add_thread(conn, "1796000003.000100", "closed")
    add_thread(conn, "1796000004.000100", "answered")
    context = context_of(run(conn, env, tmp_path, "sync"))
    items = context["open_threads_to_reread"]
    assert {i["id"] for i in items} == {f"{CONV}:1796000001.000100", f"{CONV}:1796000002.000100"}
    first = next(i for i in items if i["state"] == "open_ask")
    assert set(first) == {"id", "conversation_id", "root_ts", "state", "lane", "owner", "permalink"}
    assert first["conversation_id"] == CONV and first["root_ts"] == "1796000001.000100"
    assert context["reread_limits"] == {"max_threads": 40, "max_age_days": 14}


def test_excluded_conversations_and_old_threads_are_left_out(conn, env, tmp_path):
    add_thread(conn, "1796000001.000100", conv="C0TEST0999")
    with conn:
        conn.execute("UPDATE conversations SET watch_state = 'excluded' WHERE id = 'C0TEST0999'")
    add_thread(conn, "1796000002.000100", age_days=30)
    add_thread(conn, "1796000003.000100", age_days=None)
    add_thread(conn, "1796000004.000100", age_days=13)
    ids = [i["root_ts"] for i in context_of(run(conn, env, tmp_path, "sync"))["open_threads_to_reread"]]
    assert sorted(ids) == ["1796000003.000100", "1796000004.000100"]


def test_order_is_never_read_first_then_oldest_read_and_is_capped(conn, env, tmp_path):
    add_thread(conn, "1796000001.000100", read_at="2026-12-10T08:00:00Z", age_days=1)
    add_thread(conn, "1796000002.000100", read_at="2026-12-09T08:00:00Z", age_days=1)
    add_thread(conn, "1796000003.000100", read_at=None, age_days=2)
    add_thread(conn, "1796000004.000100", read_at=None, age_days=5)
    cfg = make_cfg()
    cfg = replace(cfg, sync=SyncConfig(7, 3, 14))
    items = context_of(run(conn, env, tmp_path, "sync", cfg=cfg))["open_threads_to_reread"]
    assert [i["root_ts"] for i in items] == ["1796000004.000100", "1796000003.000100", "1796000002.000100"]
    assert context_of(run(conn, env, tmp_path, "sync", cfg=cfg))["reread_limits"]["max_threads"] == 3


def test_light_check_gets_the_same_list_and_other_jobs_do_not(conn, env, tmp_path):
    add_thread(conn, "1796000001.000100")
    light = context_of(run(conn, env, tmp_path, "light_check"))
    assert [i["root_ts"] for i in light["open_threads_to_reread"]] == ["1796000001.000100"]
    assert "open_threads_to_reread" not in context_of(run(conn, env, tmp_path, "triage"))


def test_card_research_context_says_whether_gh_can_be_used(conn, env, tmp_path):
    seen = []
    on = context_of(run(conn, env, tmp_path, "card_research", gh_check=lambda e: seen.append(e) or True))
    assert on["pr_check"] == {"tool": "gh", "available": True} and seen == [env]
    off = context_of(run(conn, env, tmp_path, "card_research", gh_check=lambda e: False))
    assert off["pr_check"] == {"tool": "gh", "available": False}

    def boom(_):
        raise RuntimeError("no gh")
    assert context_of(run(conn, env, tmp_path, "card_research", gh_check=boom))["pr_check"]["available"] is False
    assert "pr_check" not in context_of(run(conn, env, tmp_path, "sync"))


def test_card_research_context_carries_read_limits(conn, env, tmp_path):
    ctx = context_of(run(conn, env, tmp_path, "card_research", gh_check=lambda e: True))
    assert ctx["read_limits"] == {"max_threads": 4, "max_messages": 200}
    assert "read_limits" not in context_of(run(conn, env, tmp_path, "sync"))


def test_gh_probe_needs_gh_on_path_and_a_successful_auth_status(tmp_path):
    assert reread.gh_available({"PATH": str(tmp_path)}) is False  # no gh there
    for code, expected in ((0, True), (1, False)):
        bin_dir = tmp_path / f"bin{code}"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(f"#!/bin/sh\n[ \"$1 $2\" = \"auth status\" ] && exit {code}\nexit 9\n")
        gh.chmod(0o755)
        assert reread.gh_available({"PATH": str(bin_dir)}) is expected


def test_dismissed_threads_are_not_reread(conn, env, tmp_path):
    add_thread(conn, "1796000001.000100")
    add_thread(conn, "1796000002.000100")
    with conn:
        conn.execute("UPDATE threads SET resolved_at = '2026-12-10T10:00:00Z' WHERE root_ts = '1796000002.000100'")
    items = context_of(run(conn, env, tmp_path, "sync"))["open_threads_to_reread"]
    assert [i["root_ts"] for i in items] == ["1796000001.000100"]


def test_gh_probe_never_asks_for_the_token(tmp_path, monkeypatch):
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return type("R", (), {"returncode": 0})()
    monkeypatch.setattr(reread.shutil, "which", lambda *a, **k: "/usr/bin/gh")
    monkeypatch.setattr(reread.subprocess, "run", fake_run)
    assert reread.gh_available({"PATH": "/usr/bin"}) is True
    assert seen == [["/usr/bin/gh", "auth", "status"]]
