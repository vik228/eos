from __future__ import annotations

import json
from datetime import timedelta

import pytest
from comms_support import CHANNEL, NOW, call, conn, env, seed_thread, tid_of, ts_of  # noqa: F401

from eos_kb.comms.config import load_config
from eos_kb.comms.errors import CommsError
from eos_kb.comms.notify import batch_message, record_notification, urgent_messages


def triaged(env, conn, label, lane, *, age_hours, card=True, **triage):
    tid = tid_of(label)
    stamp = (NOW - timedelta(hours=age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seed_thread(env, conn, tid, last_activity_at=stamp, author="Asha", title=f"Title {label}")
    call(env, conn, "comms_triage_put", thread_id=tid, lane=lane, **({"owner": "Owner"} if lane == "waiting" else {}), **triage)
    if card:
        call(env, conn, "comms_card_put", live_state="state not checked", thread_id=tid, run_id=1, body_md="body")


def cfg(env):
    return load_config("work", environ=env)


def test_empty_batch_gives_no_message(env, conn):
    assert batch_message(conn, cfg(env), now=NOW) == (None, [])
    out = call(env, conn, "comms_batch_preview")
    assert out["message"] is None and out["card_ids"] == [] and "Post nothing" in out["text"]


def test_batch_message_counts_lines_and_order(env, conn):
    triaged(env, conn, "A1", "asks", age_hours=3)
    triaged(env, conn, "A2", "asks", age_hours=50)
    triaged(env, conn, "A3", "asks", age_hours=1, blocked=True)
    triaged(env, conn, "W1", "waiting", age_hours=5)
    triaged(env, conn, "NOCARD", "asks", age_hours=9, card=False)
    text, ids = batch_message(conn, cfg(env), now=NOW)
    assert text.splitlines() == [
        "4 pending. Asks: 3. Decisions: 0. Waiting on others: 1.",
        "- [asks] Title A3 - do: Review the change request (Asha, 1h)",
        "- [asks] Title A2 - do: Review the change request (Asha, 2d)",
        "- [asks] Title A1 - do: Review the change request (Asha, 3h)",
        "- [waiting] Title W1 - do: nothing now, waiting on Asha (Asha, 5h)",
    ]
    assert len(ids) == 4
    out = call(env, conn, "comms_batch_preview")
    assert out["message"] == text and out["card_ids"] == ids and text in out["text"]
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0  # preview writes nothing


def test_resolved_and_closed_items_leave_the_batch(env, conn):
    triaged(env, conn, "A1", "asks", age_hours=3)
    triaged(env, conn, "A2", "asks", age_hours=4)
    call(env, conn, "comms_thread_upsert", conversation_id=CHANNEL, root_ts=ts_of("A1"), permalink="https://example.slack.com/x",
         parts=[{"text": "ok"}], user_reply="done")
    text, ids = batch_message(conn, cfg(env), now=NOW)
    assert text.startswith("1 pending.") and "Title A2" in text


def test_urgent_messages_skip_announced(env, conn):
    triaged(env, conn, "U1", "asks", age_hours=1, urgent=True, card=False)
    triaged(env, conn, "U2", "asks", age_hours=1, urgent=True, card=False)
    triaged(env, conn, "N1", "asks", age_hours=1, card=False)
    got = urgent_messages(conn, cfg(env), now=NOW)
    got = sorted(got, key=lambda g: g[1])  # same age: the order of ties is not part of the contract
    assert [t for t, _ in got] == [tid_of("U1"), tid_of("U2")]
    assert got[0][1] == f"Urgent: Title U1 (Asha) https://example.slack.com/archives/C0TEST0001/p{ts_of('U1').replace('.', '')}"
    record_notification(conn, "urgent", [tid_of("U1")], "self-dm", got[0][1], now=NOW)
    assert [t for t, _ in urgent_messages(conn, cfg(env), now=NOW)] == [tid_of("U2")]


def test_record_notification_row(env, conn):
    nid = record_notification(conn, "batch", ["1", "2"], "self-dm", "body", now=NOW)
    row = conn.execute("SELECT * FROM notifications WHERE id = ?", (nid,)).fetchone()
    assert (row["kind"], row["channel"], row["body"], row["sent_at"]) == ("batch", "self-dm", "body", "2026-12-10T12:00:00Z")
    assert json.loads(row["item_ids_json"]) == ["1", "2"]


def test_notification_record_refuses_other_channels(env, conn):
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_notification_record", kind="batch", item_ids=["1"], channel="C0TEST0001", body="x")
    assert exc.value.key == "channel"
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
    out = call(env, conn, "comms_notification_record", kind="urgent", item_ids=[tid_of("T1")], channel="self-dm", body="x")
    assert conn.execute("SELECT id FROM notifications").fetchone()[0] == out["notification_id"]


@pytest.mark.parametrize("bad", [
    dict(kind="reply", item_ids=["1"], channel="self-dm", body="x"),
    dict(kind="batch", item_ids=[], channel="self-dm", body="x"),
    dict(kind="batch", item_ids=["1"], channel="self-dm", body=""),
])
def test_notification_record_validates(env, conn, bad):
    with pytest.raises(CommsError):
        call(env, conn, "comms_notification_record", **bad)


def _guess(conn, call_text):
    conn.execute("INSERT INTO threads(id, state) VALUES ('TG', 'open_ask') ON CONFLICT DO NOTHING")
    conn.execute("INSERT INTO guesses(thread_id, predicted_call, backing_cases_json, confidence) VALUES ('TG', ?, '[]', 0.5)",
                 (call_text,))
    conn.commit()


def test_guess_hit_is_word_bounded_case_and_whitespace_insensitive(conn):
    from eos_kb.comms.notify import guess_hit, scrub_guesses

    _guess(conn, "no")
    _guess(conn, "Ship it now")
    assert guess_hit(conn, "status unknown, see yesterday") is None
    assert scrub_guesses(conn, "status unknown") == "status unknown"
    assert guess_hit(conn, "The answer is NO.") == "no"
    assert guess_hit(conn, "please ship\nit   now") == "Ship it now"
    assert scrub_guesses(conn, "please ship\nit   now ok") == "please [withheld] ok"


def test_notification_record_refuses_guess_variants_but_not_lookalikes(env, conn):
    _guess(conn, "yes")
    with pytest.raises(CommsError) as exc:
        call(env, conn, "comms_notification_record", kind="batch", item_ids=["1"], channel="self-dm", body="Yes\n")
    assert exc.value.key == "body"
    call(env, conn, "comms_notification_record", kind="batch", item_ids=["1"], channel="self-dm", body="yesterday")
