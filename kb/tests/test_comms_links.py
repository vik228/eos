"""Matters: forwards, doubtful links, closed primaries and the lane repair (synthetic data only)."""

from __future__ import annotations

import sqlite3

import pytest
from comms_support import CHANNEL, call, conn, env, seed_thread, tid_of  # noqa: F401

from eos_kb.comms import store
from eos_kb.comms.errors import CommsError

P, S, Q = tid_of("P1"), tid_of("S1"), tid_of("Q1")


def card(env, conn, tid, **extra):
    args = dict(thread_id=tid, run_id=1, body_md="[asks] approve change set CS-7", live_state="state not checked",
                title="Approve change set CS-7", action="Approve change set CS-7", reads=[tid])
    args.update(extra)
    return call(env, conn, "comms_card_put", **args)


def link(env, conn, thread_id, other_id, kind="same_matter", key=None, **extra):
    if key is None and kind == "same_matter":
        key = f"forward:{conn.execute('SELECT permalink FROM threads WHERE id = ?', (other_id,)).fetchone()[0]}"
    return call(env, conn, "comms_link_put", thread_id=thread_id, other_id=other_id, kind=kind, key=key, **extra)


def needs(env, conn):
    return [t["id"] for t in call(env, conn, "comms_threads", needs_card=True)["threads"]]


def triaged(env, conn, label, lane="asks"):
    seed_thread(env, conn, label)
    extra = {"owner": "Asha"} if lane == "waiting" else {}
    call(env, conn, "comms_triage_put", thread_id=tid_of(label), lane=lane, **extra)


def test_forward_to_an_already_carded_thread_makes_no_new_card(env, conn):
    triaged(env, conn, "P1")
    triaged(env, conn, "S1")
    p_card = card(env, conn, P)["card_id"]
    s_card = card(env, conn, S)["card_id"]
    out = link(env, conn, S, P)
    assert out["closed_card_id"] == s_card and out["merged_into"] == p_card
    row = conn.execute("SELECT status, merged_into FROM cards WHERE id = ?", (s_card,)).fetchone()
    assert (row["status"], row["merged_into"]) == ("merged", p_card)
    assert conn.execute("SELECT matter_id FROM threads WHERE id = ?", (S,)).fetchone()[0] == P
    assert S not in needs(env, conn)
    with pytest.raises(CommsError, match="part of the matter of"):
        card(env, conn, S)
    assert link(env, conn, S, P)["closed_card_id"] is None  # idempotent
    primary = card(env, conn, P, replaces=p_card)
    assert f"Linked: {S}" in conn.execute("SELECT body_md FROM cards WHERE id = ?", (primary["card_id"],)).fetchone()[0]
    listed = {t["id"]: t for t in call(env, conn, "comms_threads")["threads"]}
    assert listed[S]["matter_id"] == P
    assert [(k["other_id"], k["kind"]) for k in listed[S]["links"]] == [(P, "same_matter")]


def test_link_rules_refuse_chains_self_links_and_bad_keys(env, conn):
    for label in ("P1", "S1", "Q1"):
        triaged(env, conn, label)
    link(env, conn, S, P)
    with pytest.raises(CommsError, match="itself"):
        link(env, conn, S, S)
    with pytest.raises(CommsError, match=P):  # primary is a secondary: names its primary
        link(env, conn, Q, S)
    with pytest.raises(CommsError, match="primary of"):  # would-be secondary is a primary
        link(env, conn, P, Q)
    for bad in ("forward", "oops:x", "pr:not-a-pr", "forward:"):
        with pytest.raises(CommsError) as exc:
            link(env, conn, Q, P, key=bad)
        assert exc.value.key == "key"
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_link_put", thread_id=Q, other_id=P, kind="same_matter")
    assert exc.value.key == "key"
    with pytest.raises(CommsError, match="unknown thread"):
        link(env, conn, Q, f"{CHANNEL}:1.000001", key="ticket:T-1")


def test_doubtful_link_gives_remarks_on_both_and_no_merge(env, conn):
    triaged(env, conn, "P1")
    triaged(env, conn, "S1")
    c1 = card(env, conn, P)["card_id"]
    link(env, conn, S, P, kind="maybe_same")
    assert set(needs(env, conn)) == {S}  # P keeps its card, S still needs one
    with pytest.raises(CommsError) as exc:
        card(env, conn, S)
    assert exc.value.key == "remark"
    with pytest.raises(CommsError):
        card(env, conn, S, remark=f"unrelated {Q}")
    ok = card(env, conn, S, remark=f"may be the same matter as {P}")
    body = conn.execute("SELECT body_md FROM cards WHERE id = ?", (ok["card_id"],)).fetchone()[0]
    assert f"Remark: may be the same matter as {P}" in body and f"Linked: {P}" in body
    with pytest.raises(CommsError) as exc:  # the other side needs one too
        card(env, conn, P, replaces=c1)
    assert exc.value.key == "remark"
    permalink = conn.execute("SELECT permalink FROM threads WHERE id = ?", (S,)).fetchone()[0]
    card(env, conn, P, replaces=c1, remark=f"maybe the same as {permalink}")  # a permalink also names it
    assert [r[0] for r in conn.execute("SELECT matter_id FROM threads WHERE id IN (?, ?)", (P, S))] == [None, None]
    assert conn.execute("SELECT COUNT(*) FROM cards WHERE status = 'merged'").fetchone()[0] == 0
    assert {t["id"] for t in call(env, conn, "comms_threads")["threads"] if t["links"]} == {P, S}


def test_linking_cannot_hide_a_live_ask(env, conn):
    triaged(env, conn, "P1")
    triaged(env, conn, "S1")
    call(env, conn, "comms_resolve", card_id=card(env, conn, P)["card_id"], outcome="done")
    with pytest.raises(CommsError, match="primary .* is closed; read the secondary"):
        link(env, conn, S, P)
    assert S in needs(env, conn)
    # a link made while the primary was live comes back when the primary is later resolved
    triaged(env, conn, "P2")
    card(env, conn, tid_of("P2"))
    link(env, conn, S, tid_of("P2"))
    assert S not in needs(env, conn)
    call(env, conn, "comms_resolve", card_id=conn.execute(
        "SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (tid_of("P2"),)).fetchone()[0], outcome="done")
    assert S in needs(env, conn)
    assert card(env, conn, S)["card_id"]  # the card is allowed again


def test_kind_none_removes_the_link(env, conn):
    triaged(env, conn, "P1")
    triaged(env, conn, "S1")
    link(env, conn, S, P)
    call(env, conn, "comms_link_put", thread_id=S, other_id=P, kind="none")
    assert conn.execute("SELECT matter_id FROM threads WHERE id = ?", (S,)).fetchone()[0] is None
    assert conn.execute("SELECT COUNT(*) FROM thread_links").fetchone()[0] == 0
    assert S in needs(env, conn)


def v6_store(path):
    raw = sqlite3.connect(path)
    raw.row_factory = sqlite3.Row
    for version, script in store.MIGRATIONS[:6]:
        raw.executescript(script)
        raw.execute("INSERT INTO schema_version VALUES (?, 'x')", (version,))
    for tid, state, lane, owner in (("C1:1.1", "waiting_on_other", "asks", "Asha"), ("C1:2.1", "waiting_on_other", "asks", None),
                                    ("C1:3.1", "open_ask", "waiting", "Asha"), ("C1:4.1", "open_ask", "asks", None),
                                    ("C1:5.1", "waiting_on_other", "decisions", None), ("C1:6.1", "waiting_on_other", "waiting", None),
                                    ("C1:7.1", "waiting_on_other", None, None)):
        raw.execute("INSERT INTO threads(id, conversation_id, state, lane, owner) VALUES (?,?,?,?,?)",
                    (tid, "C1", state, lane, owner))
    raw.execute("INSERT INTO cards(thread_id, body_md, status) VALUES ('C1:1.1', 'b', 'open')")
    raw.commit()
    return raw


def test_migration_7_repairs_lane_state_and_keeps_all_rows(tmp_path):
    path = tmp_path / "c.sqlite3"
    v6_store(path).close()
    db = store.connect(path)
    assert store.schema_version(db) == 8
    got = {r["id"]: (r["state"], r["lane"]) for r in db.execute("SELECT * FROM threads")}
    assert got == {"C1:1.1": ("waiting_on_other", "waiting"), "C1:2.1": ("open_ask", "asks"),
                   "C1:3.1": ("open_ask", "waiting"), "C1:4.1": ("open_ask", "asks"),
                   "C1:5.1": ("open_ask", "decisions"), "C1:6.1": ("open_ask", "asks"), "C1:7.1": ("open_ask", "asks")}
    assert db.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 1
    cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")} | {r[1] for r in db.execute("PRAGMA table_info(cards)")}
    assert {"matter_id", "waiting_trigger", "title", "action", "remark"} <= cols
    assert db.execute("SELECT COUNT(*) FROM thread_links").fetchone()[0] == 0


def test_forward_wrapper_dm_is_linked_and_the_card_goes_on_the_real_ask(env, conn):
    """A DM forwards a channel thread's 'please review and approve this PR' plus a dashboard note."""
    seed_thread(env, conn, "S1", text="Fwd: please review and approve this PR. Also the dashboard goes live today.")
    call(env, conn, "comms_triage_put", thread_id=S, lane="asks")
    seed_thread(env, conn, "P1", text="Please review and approve PR 42")
    call(env, conn, "comms_triage_put", thread_id=P, lane="asks")
    assert conn.execute("SELECT COUNT(*) FROM cards WHERE thread_id = ?", (P,)).fetchone()[0] == 0
    assert set(needs(env, conn)) == {S, P}
    link(env, conn, S, P)  # key forward:<P permalink>
    assert conn.execute("SELECT key FROM thread_links").fetchone()[0].startswith("forward:https://")
    assert set(needs(env, conn)) == {S, P}  # the primary has no card yet, so nothing is hidden
    card(env, conn, P, title="Approve PR 42 for the billing change", action="Approve PR 42", reads=[S, P])
    assert needs(env, conn) == []
    with pytest.raises(CommsError, match=P):
        card(env, conn, S, title="Check the dashboards", action="Check the dashboards")
    text = call(env, conn, "comms_pending")["text"]
    assert "Approve PR 42 for the billing change" in text and "(+1 linked)" in text
    assert "dashboards" not in text


def _live_primary(env, conn, lane="asks", **card_args):
    triaged(env, conn, "P1", lane)
    triaged(env, conn, "S1")
    card(env, conn, P, **card_args)
    return link(env, conn, S, P)


def test_secondary_is_hidden_only_while_the_primary_card_asks_the_user(env, conn):
    _live_primary(env, conn)
    assert S not in needs(env, conn)


def test_secondary_shows_when_the_primary_is_waiting(env, conn):
    _live_primary(env, conn, lane="waiting", action="nothing now, waiting on Asha")
    assert S in needs(env, conn)
    assert card(env, conn, S)["card_id"]


def test_secondary_shows_when_the_primary_has_no_card(env, conn):
    triaged(env, conn, "P1")
    triaged(env, conn, "S1")
    card(env, conn, S)
    out = link(env, conn, S, P)  # S's card is merged into nothing
    assert out["closed_card_id"] and out["merged_into"] is None
    assert S in needs(env, conn)
    card(env, conn, P, reads=[P, S])
    assert S not in needs(env, conn)


def test_secondary_shows_when_it_has_activity_newer_than_the_primary_card(env, conn):
    _live_primary(env, conn)
    conn.execute("UPDATE threads SET last_activity_at = '2099-01-01T00:00:00Z' WHERE id = ?", (S,))
    assert S in needs(env, conn)
    assert card(env, conn, S)["card_id"]


def test_link_key_is_one_short_line_and_filtered(env, conn):
    triaged(env, conn, "P1")
    triaged(env, conn, "S1")
    for bad in ("ticket:" + "x" * 300, "ticket:a\nb", "ticket:Asha is on leave tomorrow"):
        with pytest.raises(CommsError) as exc:
            link(env, conn, S, P, key=bad)
        assert exc.value.key == "key"


def test_refreshing_a_primary_must_read_secondaries_with_new_activity(env, conn):
    c1 = _live_primary(env, conn) and conn.execute(
        "SELECT id FROM cards WHERE thread_id = ? AND status = 'open'", (P,)).fetchone()[0]
    conn.execute("UPDATE threads SET last_activity_at = '2099-01-01T00:00:00Z' WHERE id = ?", (S,))
    assert S in needs(env, conn)
    with pytest.raises(CommsError, match=S) as exc:
        card(env, conn, P, replaces=c1, reads=[P])
    assert exc.value.key == "reads"
    card(env, conn, P, replaces=c1, reads=[P, S])
    assert S not in needs(env, conn)
