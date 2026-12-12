"""Round 4a: card reads are stored and checked, stale cards are refreshed, a reply that fulfils the user's own
request is not an ask, and forwards from channels outside the watch list store no thread."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from comms_support import CHANNEL, NOW, PROFILE, call, conn, env, seed_conversation, seed_thread, tid_of, ts_of, work_part  # noqa: F401
from eos_kb.comms.card_reads import flag_unread_cards, unread_card_reads, unread_resolves
from eos_kb.comms.config import load_config, parse_config
from eos_kb.comms.errors import CommsError, CommsConfigError
from eos_kb.comms.lanes import apply_reply, new_ask_in
from eos_kb.comms.tools_card import CARD_FORMAT_VERSION

OTHER = "C0TESTOTH1"


def pl(ts, channel=CHANNEL):
    return f"https://example.slack.com/archives/{channel}/p{ts.replace('.', '')}"


def tc(name, channel, ts, failed=False):
    return SimpleNamespace(name=name, args={"channel_id": channel, "message_ts": ts}, failed=failed)


def triaged(env, conn, label="T1", **extra):
    seed_thread(env, conn, label, **extra)
    tid = tid_of(label)
    call(env, conn, "comms_triage_put", thread_id=tid, lane="asks", stakes_level="low", stakes_reason="x")
    return tid


def card(env, conn, tid, run_id=1, reads=None, **kw):
    return call(env, conn, "comms_card_put", thread_id=tid, run_id=run_id, body_md="[asks] x", live_state="state not checked",
                reads=reads if reads is not None else [tid], **kw)["card_id"]


# ---- A: reads stored and checked ----

def test_card_put_stores_reads_and_format_version(env, conn):
    tid = triaged(env, conn)
    cid = card(env, conn, tid, reads=[tid, "https://example.slack.com/archives/C0TEST0001/p1765000000000001"])
    row = conn.execute("SELECT reads_json, format_version FROM cards WHERE id = ?", (cid,)).fetchone()
    assert json.loads(row["reads_json"])[0] == tid and row["format_version"] == CARD_FORMAT_VERSION == 2


def test_unread_reads_reports_only_missing_threads(env, conn):
    tid = triaged(env, conn)
    other = tid_of("T2")
    cid = card(env, conn, tid, reads=[tid, other])
    root = tid.split(":", 1)[1]
    calls = [tc("mcp__claude_ai_Slack__slack_read_thread", CHANNEL, root), tc("slack_read_thread", CHANNEL, ts_of("T2"), failed=True)]
    assert unread_card_reads(conn, 1, calls) == [(cid, [other])]
    calls.append(tc("slack_read_thread", CHANNEL, ts_of("T2")))
    assert unread_card_reads(conn, 1, calls) == []


def test_unread_reads_accepts_permalink_and_ignores_other_tools(env, conn):
    tid = triaged(env, conn)
    root = tid.split(":", 1)[1]
    link = f"https://example.slack.com/archives/{CHANNEL}/p{root.replace('.', '')}"
    cid = card(env, conn, tid, reads=[tid, link])  # the permalink is stored as the canonical id, once
    assert json.loads(conn.execute("SELECT reads_json FROM cards WHERE id = ?", (cid,)).fetchone()[0]) == [tid]
    assert unread_card_reads(conn, 1, [tc("slack_read_channel", CHANNEL, root)]) == [(cid, [tid])]
    assert unread_card_reads(conn, 1, [tc("slack_read_thread", CHANNEL, root)]) == []
    assert unread_card_reads(conn, 2, []) == []


def test_unread_reads_accepts_a_merged_alias(env, conn):
    tid = triaged(env, conn)
    alias = f"{CHANNEL}:1765000999.000001"
    conn.execute("INSERT INTO thread_aliases(alias_id, canonical_id, merged_at) VALUES (?,?,?)", (alias, tid, "x"))
    cid = card(env, conn, tid)
    assert unread_card_reads(conn, 1, [tc("slack_read_thread", CHANNEL, "1765000999.000001")]) == []
    conn.execute("UPDATE cards SET reads_json = ? WHERE id = ?", (json.dumps([alias]), cid))
    assert unread_card_reads(conn, 1, [tc("slack_read_thread", CHANNEL, tid.split(":")[1])]) == []


def test_flag_unread_cards_keeps_the_card_open_and_says_so(env, conn):
    tid = triaged(env, conn)
    cid = card(env, conn, tid, remark="doubtful")
    flag_unread_cards(conn, [(cid, [tid])], 1)
    row = conn.execute("SELECT status, remark, body_md FROM cards WHERE id = ?", (cid,)).fetchone()
    line = f"Not verified: thread(s) {tid} were not read in run 1"
    assert row["status"] == "open" and row["remark"].startswith(line) and "doubtful" in row["remark"]
    assert row["body_md"].rstrip().endswith(line)
    flag_unread_cards(conn, [(cid, [tid])], 1)  # twice adds nothing
    assert conn.execute("SELECT remark FROM cards WHERE id = ?", (cid,)).fetchone()["remark"].count("Not verified") == 1


# ---- B: stale cards are refreshed ----

def needs(env, conn):
    return call(env, conn, "comms_threads", needs_card=True)["threads"]


def test_old_format_card_comes_back_with_refresh_card_id(env, conn):
    tid = triaged(env, conn)
    cid = card(env, conn, tid)
    assert needs(env, conn) == []
    conn.execute("UPDATE cards SET format_version = NULL, title = NULL, action = NULL WHERE id = ?", (cid,))
    rows = needs(env, conn)
    assert [(r["id"], r["refresh_card_id"]) for r in rows] == [(tid, cid)]
    assert f"#{cid}" in call(env, conn, "comms_threads", needs_card=True)["text"]


def test_card_older_than_thread_activity_is_refreshed(env, conn):
    tid = triaged(env, conn)
    cid = card(env, conn, tid)
    conn.execute("UPDATE threads SET last_activity_at = '2999-01-01T00:00:00Z' WHERE id = ?", (tid,))
    assert [r["refresh_card_id"] for r in needs(env, conn)] == [cid]
    new = card(env, conn, tid, replaces=cid)
    conn.execute("UPDATE cards SET created_at = '2999-01-02T00:00:00Z' WHERE id = ?", (new,))
    assert needs(env, conn) == []


def test_new_cards_come_first_and_refresh_is_bounded(env, conn):
    path = env["EOS_PROFILE_ROOT"] + f"/{PROFILE}/comms.yaml"
    with open(path, "a") as f:
        f.write("card:\n  refresh_max_per_run: 2\n")
    old = [triaged(env, conn, f"O{i}") for i in range(3)]
    for i, tid in enumerate(old):
        cid = card(env, conn, tid)
        conn.execute("UPDATE cards SET format_version = NULL, created_at = ? WHERE id = ?", (f"2026-01-0{i + 1}T00:00:00Z", cid))
    fresh = triaged(env, conn, "NEW")
    rows = needs(env, conn)
    assert [r["id"] for r in rows] == [fresh, old[0], old[1]]
    assert rows[0]["refresh_card_id"] is None


def test_refresh_zero_returns_only_new_threads(env, conn):
    path = env["EOS_PROFILE_ROOT"] + f"/{PROFILE}/comms.yaml"
    with open(path, "a") as f:
        f.write("card:\n  refresh_max_per_run: 0\n")
    tid = triaged(env, conn)
    conn.execute("UPDATE cards SET format_version = NULL WHERE id = ?", (card(env, conn, tid),))
    assert needs(env, conn) == []


def test_config_keys_and_ranges(env):
    cfg = load_config(PROFILE, environ=env)
    assert cfg.card.refresh_max_per_run == 5 and cfg.sync.dm_context_messages == 20
    assert cfg.sync.context() == {"dm_context_messages": 20}
    import yaml
    data = yaml.safe_load(open(env["EOS_PROFILE_ROOT"] + f"/{PROFILE}/comms.yaml"))
    for section, key, bad in (("card", "refresh_max_per_run", 51), ("card", "refresh_max_per_run", -1),
                              ("sync", "dm_context_messages", 201), ("sync", "dm_context_messages", -1)):
        broken = {**data, section: {key: bad}}
        with pytest.raises(CommsConfigError):
            parse_config(broken, profile=PROFILE)
    ok = parse_config({**data, "sync": {"dm_context_messages": 0}, "card": {"refresh_max_per_run": 50}}, profile=PROFILE)
    assert ok.sync.dm_context_messages == 0 and ok.card.refresh_max_per_run == 50


# ---- C: a reply that fulfils the user's own request ----

def waiting_thread(env, conn, label="W1"):
    seed_thread(env, conn, label, state="waiting_on_other", handover_to="Asha", owner="Asha")
    return tid_of(label)


ASK_TEXTS = ["Added the config. Review the PR and approve before EOD.", "Enabled it, need your approval on the release",
             "Deployed to staging, please check the logs and update the dashboard config",
             "I have added you as reviewer", "Enabled. pls fill the form", "Enabled, kindly approve",
             "switched it on, please check", "Enabled it, can you check?", "Deployed to staging",
             "turned on for your account", "granted, please verify"]


@pytest.mark.parametrize("text", ASK_TEXTS)
def test_apply_reply_has_no_keyword_fulfil_closing(text):
    assert apply_reply("waiting_on_other", by="other", text=text)[0] == "waiting_on_other"


@pytest.mark.parametrize("text", ["done", "approved and merged"])
def test_apply_reply_still_closes_on_close_words(text):
    assert apply_reply("waiting_on_other", by="other", text=text)[0] == "closed"


def test_fulfil_words_do_not_close_a_plain_ask():
    assert apply_reply("open_ask", by="other", text="switched it on, please check")[0] == "open_ask"


def test_new_ask_detection_is_strict():
    for ok in ("switched it on, please check", "Switched it on. Can you check?", "Enabled, pls check", "Done, check now",
               "Enabled it, please verify."):
        assert not new_ask_in(ok), ok
    for bad in ("switched it on, can you review the PR?", "enabled. Which env do you want?", "Added the config. Review the PR",
                "Enabled, kindly approve", "I have added you as reviewer", "Enabled. pls fill the form",
                "Deployed, please check the logs", "Enabled, let me know", "ok? please check"):
        assert new_ask_in(bad), bad


@pytest.mark.parametrize("text", ASK_TEXTS)
def test_waiting_thread_is_not_closed_through_the_tool(env, conn, text):
    tid = waiting_thread(env, conn)
    out = call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=tid.split(":")[1],
               permalink=pl(tid.split(":")[1]), parts=work_part(text), reply_by="other",
               reply_text=text, last_activity_at="2026-12-10T11:00:00Z")
    assert out["state"] == "waiting_on_other"


def test_commitment_thread_never_auto_closes(env, conn):
    seed_thread(env, conn, "C1", text="Can you approve the sets once staging has them?")
    tid = tid_of("C1")
    ts = tid.split(":")[1]
    call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts, permalink=pl(ts),
         parts=work_part("I will approve once on staging"), commitment="approve the sets",
         waiting_trigger="sets are deployed to staging", owner="U0TEST0001", reply_by="user",
         reply_text="I will approve once on staging", last_activity_at="2026-12-10T10:00:00Z")
    for text in ("Deployed the sets to staging, please check", "Enabled, kindly approve"):
        out = call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts, permalink=pl(ts),
                   parts=work_part(text), reply_by="other", reply_text=text, last_activity_at="2026-12-10T11:00:00Z")
        assert out["state"] == "waiting_on_other"
    with pytest.raises(CommsError) as err:  # and the agent path refuses it too
        call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts, permalink=pl(ts),
             parts=work_part("Deployed to staging, please check"), fulfils_user_request="1764999999.000100",
             last_activity_at="2026-12-10T11:00:00Z")
    assert err.value.key == "fulfils_user_request"
    assert conn.execute("SELECT state FROM threads WHERE id = ?", (tid,)).fetchone()[0] == "waiting_on_other"


def fulfil(env, conn, ts, ref="1764999999.000100", text="switched it on, please check", channel=CHANNEL, **kw):
    kw.setdefault("last_activity_at", "2026-12-10T11:00:00Z")
    return call(env, conn, "comms_thread_upsert", conversation_id=channel, root_ts=ts, permalink=pl(ts, channel),
                parts=work_part(text), fulfils_user_request=ref, **kw)


def test_fulfils_user_request_dm_happy_path_closes_without_a_card(env, conn):
    seed_conversation(env, conn)
    ts = ts_of("D1")
    out = fulfil(env, conn, ts, state="open_ask", author="U0TEST0002")
    tid = f"{CHANNEL}:{ts}"
    assert out["state"] == "closed"
    note = conn.execute("SELECT value FROM labels WHERE subject_id = ? AND kind = 'fulfils_user_request'", (tid,)).fetchone()
    assert "1764999999.000100" in note["value"]
    with pytest.raises(CommsError, match="closed"):
        card(env, conn, tid)
    assert tid not in [r["id"] for r in needs(env, conn)]


def test_fulfils_user_request_closes_the_users_own_waiting_thread(env, conn):
    tid = waiting_thread(env, conn)
    ts = tid.split(":")[1]
    out = fulfil(env, conn, ts, ref=f"{CHANNEL}:{ts}", reply_by="other", reply_text="switched it on, please check")
    assert out["state"] == "closed"
    # a permalink of a message in the same conversation is fine too
    tid2 = waiting_thread(env, conn, "W2")
    ts2 = tid2.split(":")[1]
    assert fulfil(env, conn, ts2, ref=pl(ts2))["state"] == "closed"


def test_fulfils_user_request_refuses_a_thread_that_is_not_the_users_waiting_request(env, conn):
    for state in ("open_ask", "answered", "closed", "info"):
        seed_thread(env, conn, f"S-{state}", state=state)
        with pytest.raises(CommsError) as err:
            fulfil(env, conn, ts_of(f"S-{state}"))
        assert err.value.key == "fulfils_user_request"
        assert conn.execute("SELECT state FROM threads WHERE id = ?", (tid_of(f"S-{state}"),)).fetchone()[0] == state


def test_fulfils_user_request_refuses_a_thread_with_an_open_card(env, conn):
    tid = waiting_thread(env, conn)
    call(env, conn, "comms_triage_put", thread_id=tid, lane="waiting", stakes_level="low", stakes_reason="x")
    card(env, conn, tid)
    with pytest.raises(CommsError, match="comms_resolve"):
        fulfil(env, conn, tid.split(":")[1])
    assert conn.execute("SELECT state FROM threads WHERE id = ?", (tid,)).fetchone()[0] == "waiting_on_other"


def test_fulfils_user_request_ref_must_be_in_the_same_conversation_and_not_newer(env, conn):
    seed_conversation(env, conn)
    ts = ts_of("D5")
    for ref in (f"{OTHER}:1764999999.000100", pl("1764999999.000100", OTHER), "1799999999.000100",
                f"{CHANNEL}:1799999999.000100", "yesterday", f"{CHANNEL}:"):
        with pytest.raises(CommsError) as err:
            fulfil(env, conn, ts, ref=ref, state="open_ask")
        assert err.value.key == "fulfils_user_request", ref
    assert conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 0
    # without last_activity_at the message ts is the root ts
    with pytest.raises(CommsError):
        fulfil(env, conn, ts, ref="1765000999.000100", state="open_ask", last_activity_at=None)
    assert fulfil(env, conn, ts, ref=ts, state="open_ask", last_activity_at=None)["state"] == "closed"


def test_fulfils_user_request_refused_when_the_message_asks_something_new(env, conn):
    seed_conversation(env, conn)
    for i, text in enumerate(("switched it on. Can you approve the PR?", "done - what should the retention be?",
                              "enabled, please review PR 9", *ASK_TEXTS[:6])):
        with pytest.raises(CommsError) as err:
            fulfil(env, conn, ts_of(f"D2{i}"), text=text, state="open_ask")
        assert err.value.key == "fulfils_user_request"
    assert conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 0


def test_fulfils_user_request_refused_for_a_bad_reference_or_a_user_reply(env, conn):
    seed_conversation(env, conn)
    for extra in ({"fulfils_user_request": "yesterday"}, {"fulfils_user_request": "1764999999.000100", "reply_by": "user"}):
        with pytest.raises(CommsError):
            call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("D3"), permalink=pl(ts_of("D3")),
                 parts=work_part("done"), state="open_ask", **extra)


# ---- reads must be ids or permalinks ----

def test_card_put_refuses_reads_that_are_not_thread_ids_or_permalinks(env, conn):
    tid = triaged(env, conn)
    for bad in ("please approve the release by Friday", "T1", "C0TEST0001", "see https://example.com/page", "a:b c:1.2", ""):
        with pytest.raises(CommsError) as err:
            card(env, conn, tid, reads=[tid, bad])
        assert err.value.key == "reads"
    with pytest.raises(CommsError):
        card(env, conn, tid, reads=[tid, 5])
    assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0


def test_flag_notes_carry_canonical_ids_only(env, conn):
    tid = triaged(env, conn)
    cid = card(env, conn, tid)
    conn.execute("UPDATE cards SET reads_json = ? WHERE id = ?",
                 (json.dumps(["Please wire the money to account 123", pl(ts_of("T1"))]), cid))
    findings = unread_card_reads(conn, 1, [])
    assert findings == [(cid, ["unrecognised entry", tid])]
    flag_unread_cards(conn, findings, 1)
    row = conn.execute("SELECT remark, body_md FROM cards WHERE id = ?", (cid,)).fetchone()
    assert "wire the money" not in row["remark"] + row["body_md"] and tid in row["remark"]


# ---- verification by window, and resolves ----

def test_window_checks_cards_whatever_their_run_id_or_status(env, conn):
    tid = triaged(env, conn)
    old = card(env, conn, tid, run_id=99)  # the agent passed another run id
    new = card(env, conn, tid, run_id=98, replaces=old)  # supersedes the first
    conn.execute("UPDATE cards SET created_at = '2026-12-10T12:00:00Z'")
    assert unread_card_reads(conn, 1, []) == []  # run id 1: no card
    got = unread_card_reads(conn, 1, [], window=("2026-12-10T11:00:00Z", "2026-12-10T13:00:00Z"))
    assert [c for c, _ in got] == [old, new]
    assert unread_card_reads(conn, 1, [], window=("2026-12-10T13:00:01Z", "2026-12-10T14:00:00Z")) == []
    flag_unread_cards(conn, got, 1)
    status = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM cards")}
    assert status[new] == "open" and status[old] == "superseded"
    assert "Not verified" in conn.execute("SELECT remark FROM cards WHERE id = ?", (new,)).fetchone()[0]
    assert conn.execute("SELECT remark FROM cards WHERE id = ?", (old,)).fetchone()[0] is None


def resolve_call(card_id, failed=False, name="mcp__eos__comms_resolve"):
    return SimpleNamespace(name=name, args={"card_id": card_id, "outcome": "done"}, failed=failed)


def test_unread_resolves(env, conn):
    t1, t2, t3 = triaged(env, conn, "R1"), triaged(env, conn, "R2"), triaged(env, conn, "R3")
    c1, c2, c3 = card(env, conn, t1), card(env, conn, t2), card(env, conn, t3)
    calls = [resolve_call(c1), resolve_call(str(c2)), resolve_call(c3, failed=True), resolve_call(9999),
             tc("slack_read_thread", CHANNEL, ts_of("R2"))]
    assert unread_resolves(conn, calls) == [t1]
    assert unread_resolves(conn, calls, read_tools=("slack_read_thread",)) == [t1]
    assert unread_resolves(conn, calls[:1] + [tc("slack_read_thread", CHANNEL, ts_of("R1"), failed=True)]) == [t1]
    assert unread_resolves(conn, calls + [tc("mcp__x__slack_read_thread", CHANNEL, ts_of("R1"))]) == []
    assert unread_resolves(conn, []) == []


# ---- unwatched threads ----

def test_needs_card_leaves_out_unwatched_threads_and_lists_them(env, conn):
    mine = triaged(env, conn)
    conn.execute("INSERT INTO conversations(id, source, name, kind, watch_state) VALUES (?, 'chat', 'random', 'channel', 'watched')", (OTHER,))
    for i in range(60):
        ts = f"1765000{i:03d}.000001"
        conn.execute("INSERT INTO threads(id, conversation_id, root_ts, permalink, state, lane, last_activity_at, created_at) "
                     "VALUES (?,?,?,?, 'open_ask', 'asks', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                     (f"{OTHER}:{ts}", OTHER, ts, ""))
    conn.commit()
    out = call(env, conn, "comms_threads", needs_card=True, limit=50)
    assert [r["id"] for r in out["threads"]] == [mine]
    assert len(out["unwatched_open"]) == 50 and all(u["conversation_id"] == OTHER for u in out["unwatched_open"])
    assert "unwatched conversations" in out["text"]
    assert "unwatched_open" not in call(env, conn, "comms_threads", untriaged=True)
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE state = 'open_ask'").fetchone()[0] == 61  # nothing closed


# ---- conversation kinds ----

def test_conversation_kind_is_validated_and_aliases_mapped(env, conn):
    seed_conversation(env, conn)
    for given, stored in (("im", "dm"), ("mpim", "group_dm"), ("mpdm", "group_dm"), ("dm", "dm"), ("group_dm", "group_dm")):
        cid = f"D0TESTK{len(stored)}{given}".upper()[:11]
        call(env, conn, "comms_conversation_upsert", id=cid, source="chat", name="x", kind=given)
        assert conn.execute("SELECT kind FROM conversations WHERE id = ?", (cid,)).fetchone()[0] == stored
    for bad in ("whatever", "DM please", "channel; drop", ""):
        with pytest.raises(CommsError) as err:
            call(env, conn, "comms_conversation_upsert", id="D0TESTBAD1", source="chat", name="x", kind=bad)
        assert err.value.key == "kind"
    assert conn.execute("SELECT COUNT(*) FROM conversations WHERE id = 'D0TESTBAD1'").fetchone()[0] == 0


def test_a_channel_id_cannot_claim_to_be_a_dm(env, conn):
    with pytest.raises(CommsError) as err:
        call(env, conn, "comms_conversation_upsert", id=OTHER, source="chat", name="random", kind="dm")
    assert err.value.key == "kind"
    call(env, conn, "comms_conversation_upsert", id="G0TESTMPIM1", source="chat", name="group", kind="mpim")


def test_existing_rows_keep_their_stored_kind(env, conn):
    conn.execute("INSERT INTO conversations(id, source, name, kind, watch_state) VALUES ('D0TESTOLD1', 'chat', 'old', 'im', 'watched')")
    call(env, conn, "comms_conversation_upsert", id="D0TESTOLD1", source="chat", name="renamed", kind="im")
    row = conn.execute("SELECT name, kind FROM conversations WHERE id = 'D0TESTOLD1'").fetchone()
    assert (row["name"], row["kind"]) == ("renamed", "im")


# ---- D: forwards from channels outside the watch list ----

def test_conversation_upsert_refuses_a_channel_outside_the_watch_list(env, conn):
    with pytest.raises(CommsError) as err:
        call(env, conn, "comms_conversation_upsert", id=OTHER, source="chat", name="random", kind="channel")
    assert err.value.key == "id" and "watch list" in str(err.value)
    assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0


def test_conversation_upsert_allows_watched_dm_and_existing_rows(env, conn):
    seed_conversation(env, conn)  # watched: name team-a
    call(env, conn, "comms_conversation_upsert", id="D0TESTDIR1", source="chat", name="Asha", kind="dm")
    conn.execute("INSERT INTO conversations(id, source, name, kind, watch_state) VALUES (?, 'chat', 'old', 'channel', 'watched')", (OTHER,))
    call(env, conn, "comms_conversation_upsert", id=OTHER, source="chat", name="renamed", kind="channel")  # existing row untouched rule
    assert conn.execute("SELECT name FROM conversations WHERE id = ?", (OTHER,)).fetchone()["name"] == "renamed"


def unwatched_thread(conn, ts="1765000100.000001"):
    conn.execute("INSERT INTO conversations(id, source, name, kind, watch_state) VALUES (?, 'chat', 'random', 'channel', 'watched')", (OTHER,))
    tid = f"{OTHER}:{ts}"
    conn.execute("INSERT INTO threads(id, conversation_id, root_ts, permalink, state, lane, last_activity_at, created_at) "
                 "VALUES (?,?,?,?, 'open_ask', 'asks', '2026-12-09T00:00:00Z', '2026-12-09T00:00:00Z')", (tid, OTHER, ts, ""))
    conn.commit()
    return tid


def test_thread_upsert_card_put_and_link_put_refuse_unwatched_conversations(env, conn):
    tid = unwatched_thread(conn)
    with pytest.raises(CommsError, match="watch list"):
        call(env, conn, "comms_thread_upsert", conversation_id=OTHER, root_ts="1765000100.000002", permalink=pl("1765000100.000002", OTHER),
             parts=work_part("forwarded text"), state="open_ask")
    with pytest.raises(CommsError, match="watch list"):
        card(env, conn, tid)
    mine = triaged(env, conn)
    with pytest.raises(CommsError, match="watch list"):
        call(env, conn, "comms_link_put", thread_id=mine, other_id=tid, kind="maybe_same", key="ticket:T-1")
    assert conn.execute("SELECT COUNT(*) FROM thread_links").fetchone()[0] == 0
    # a watched_state other than watched is refused too
    conn.execute("UPDATE conversations SET watch_state = 'excluded' WHERE id = ?", (CHANNEL,))
    with pytest.raises(CommsError, match="watch list"):
        card(env, conn, mine)


def test_preload_list_covers_every_lazy_import_in_the_runner_sources():
    import ast
    import sys
    from pathlib import Path

    import eos_kb.comms as comms_pkg
    from eos_kb.comms import runner

    base = Path(comms_pkg.__file__).parent
    found: set[str] = set()
    for rel in ("runner.py", "launch.py", "read_tools.py"):
        tree = ast.parse((base / rel).read_text())
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for node in ast.walk(fn):
                if isinstance(node, ast.Import):
                    found.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if node.level == 1:
                        parent = "eos_kb.comms"
                    elif node.level == 2:
                        parent = "eos_kb"
                    else:
                        parent = ""
                    full = f"{parent}.{mod}" if parent and mod else (parent or mod)
                    found.add(full)
                    found.update(f"{full}.{a.name}" for a in node.names)
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "import_module" and node.args
                      and isinstance(node.args[0], ast.Constant)):
                    found.add(node.args[0].value)
    import importlib.util

    found = {n for n in found if n.split(".")[0] not in sys.stdlib_module_names or n == "zoneinfo"}
    def is_module(name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, AttributeError, ValueError):  # "pkg.module.attribute" is a name, not a module
            return False

    found = {n for n in found if n not in ("eos_kb", "eos_kb.comms") and is_module(n)}
    assert found, "scan found no lazy imports"
    assert found <= set(runner.PRELOAD_MODULES), sorted(found - set(runner.PRELOAD_MODULES))
    runner.preload_modules()
    assert all(name in sys.modules for name in runner.PRELOAD_MODULES if name != "eos_kb.comms.card_reads"
               or "eos_kb.comms.card_reads" in sys.modules)


def test_run_pre_batch_preloads_before_anything_else(monkeypatch):
    from eos_kb.comms import runner

    calls = []
    monkeypatch.setattr(runner, "preload_modules", lambda: calls.append("preload") or [])

    class Stop(Exception):
        pass

    def boom(*a, **k):
        calls.append("next")
        raise Stop

    monkeypatch.setattr(runner, "utc_now", boom)
    with pytest.raises(Stop):
        runner.run_pre_batch("work", cfg=None, conn=None, environ={})
    assert calls == ["preload", "next"]
