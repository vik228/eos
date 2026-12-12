from __future__ import annotations

import pytest

from eos_kb.comms import store
from eos_kb.comms.argcheck import thread_row
from eos_kb.comms.errors import CommsError
from eos_kb.comms.thread_identity import (canonical_thread_id, guess_canonical, permalink_root,
                                          resolve_thread_id, unknown_thread_error)

LINK = "https://example.slack.com/archives/C0TEST0101/p1700000500000200"


def test_canonical_basic_and_normalisation():
    assert canonical_thread_id("C0TEST0101", "1700000000.000100") == "C0TEST0101:1700000000.000100"
    assert canonical_thread_id("C0TEST0101", "1700000000000100") == "C0TEST0101:1700000000.000100"
    assert canonical_thread_id("gmail", "msg-abc") == "gmail:msg-abc"


@pytest.mark.parametrize("conv,ts,field", [("", "1.0", "conversation_id"), ("C:1", "1.0", "conversation_id"),
                                           ("C 1", "1.0", "conversation_id"), ("C1", "", "root_ts"),
                                           ("C1", "1:0", "root_ts"), ("C1", "a b", "root_ts")])
def test_canonical_rejects(conv, ts, field):
    with pytest.raises(CommsError) as err:
        canonical_thread_id(conv, ts)
    assert err.value.key == field


def test_permalink_root():
    assert permalink_root(LINK) == ("C0TEST0101", "1700000500.000200")
    assert permalink_root(LINK + "?thread_ts=1700000000.000100&cid=C0TEST0101") == ("C0TEST0101", "1700000000.000100")
    assert permalink_root(LINK + "?thread_ts=1700000000000100") == ("C0TEST0101", "1700000000.000100")
    assert permalink_root("https://example.com/x") is None
    assert permalink_root(None) is None


def test_resolve_ok_and_given_id():
    assert resolve_thread_id(conversation_id="C0TEST0101", root_ts="1700000500.000200", permalink=LINK,
                             given_id="C0TEST0101:1700000500.000200") == "C0TEST0101:1700000500.000200"


def test_resolve_rejects_reply_ts_and_names_root():
    with pytest.raises(CommsError) as err:
        resolve_thread_id(conversation_id="C0TEST0101", root_ts="1700000500.000200",
                          permalink=LINK + "?thread_ts=1700000000.000100")
    assert "C0TEST0101:1700000000.000100" in str(err.value)


def test_resolve_rejects_non_canonical_given_id():
    with pytest.raises(CommsError) as err:
        resolve_thread_id(conversation_id="C0TEST0101", root_ts="1700000500.000200", given_id="thr-abc")
    assert err.value.key == "id" and "C0TEST0101:1700000500.000200" in str(err.value)


def test_guess_canonical():
    assert guess_canonical("chat-C0TEST0101-1700000500000200") == "C0TEST0101:1700000500.000200"
    assert guess_canonical("slack:C0TEST0101:1700000500.000200") == "C0TEST0101:1700000500.000200"
    assert guess_canonical("thr-mailbox") is None


def test_unknown_thread_error_and_thread_row(tmp_path):
    conn = store.connect(tmp_path / "c.sqlite3")
    conn.execute("INSERT INTO threads(id) VALUES ('C0TEST0101:1700000500.000200')")
    conn.execute("INSERT INTO thread_aliases VALUES ('old-id', 'C0TEST0101:1700000000.000100', 'x')")
    assert "merged into C0TEST0101:1700000000.000100" in str(unknown_thread_error(conn, "old-id"))
    assert "canonical id is C0TEST0101:1700000500.000200" in str(
        unknown_thread_error(conn, "chat-C0TEST0101-1700000500000200"))
    assert str(unknown_thread_error(conn, "nope")) == "unknown thread: nope"
    with pytest.raises(CommsError, match="use C0TEST0101"):
        thread_row(conn, "old-id")
    assert thread_row(conn, "C0TEST0101:1700000500.000200")["id"]


def test_resolve_permalink_without_thread_ts_does_not_suggest_that_ts_as_root():
    with pytest.raises(CommsError) as err:
        resolve_thread_id(conversation_id="C0TEST0101", root_ts="1700000000.000100", permalink=LINK)
    msg = str(err.value)
    assert "disagree" in msg and "thread_ts=<parent ts>" in msg and "Pass root_ts" not in msg
