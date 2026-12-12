from __future__ import annotations

import pytest

from eos_kb.comms.config import FilterConfig
from eos_kb.comms.errors import CommsError
from eos_kb.comms.filter import FilterPart, apply_filter, parse_parts

CFG = FilterConfig(
    never_store=("leave", "family", "performance_of_person"),
    terms={"compensation": ("salary", "bonus")},
)


def test_cuts_sensitive_part_keeps_work_part():
    parts = [
        FilterPart("I am on leave tomorrow, family function.", "leave"),
        FilterPart("Asked to look at PR 42; concern: migration order."),
    ]
    result = apply_filter(parts, CFG)
    assert result.text == "Asked to look at PR 42; concern: migration order."
    assert result.filtered_parts == 1 and not result.dropped_whole


def test_combined_tagged_part_counts_one():
    parts = [FilterPart("leave and family", "family"), FilterPart("Please review PR 42.")]
    assert apply_filter(parts, CFG).filtered_parts == 1


def test_counts_each_cut_part():
    parts = [FilterPart("a", "leave"), FilterPart("b", "family"), FilterPart("keep")]
    result = apply_filter(parts, CFG)
    assert result.filtered_parts == 2 and result.text == "keep"


def test_unsure_drops_whole_message():
    parts = [FilterPart("fine"), FilterPart("hmm", unsure=True)]
    result = apply_filter(parts, CFG)
    assert result == type(result)(None, 2, True)


def test_unknown_category_fails_closed():
    result = apply_filter([FilterPart("x", "gossip"), FilterPart("y")], CFG)
    assert result.text is None and result.dropped_whole and result.filtered_parts == 2


def test_performance_opinion_cut():
    parts = [FilterPart("Sam is slow and underperforming.", "performance_of_person"),
             FilterPart("Deploy is blocked on review.")]
    result = apply_filter(parts, CFG)
    assert result.text == "Deploy is blocked on review." and result.filtered_parts == 1


def test_category_not_listed_is_kept():
    result = apply_filter([FilterPart("Doctor visit at 5", "health")], CFG)
    assert result.text == "Doctor visit at 5" and result.filtered_parts == 0


def test_term_backstop_cuts_untagged_part_whole_word():
    parts = [FilterPart("The Bonus plan is out."), FilterPart("Bonuses of code review: fine.")]
    result = apply_filter(parts, CFG)
    assert result.text == "Bonuses of code review: fine." and result.filtered_parts == 1


def test_everything_cut_gives_none():
    result = apply_filter([FilterPart("x", "leave")], CFG)
    assert result.text is None and result.filtered_parts == 1 and not result.dropped_whole


def test_parse_parts():
    parts = parse_parts([{"text": "a", "category": "leave"}, {"text": "b", "unsure": True}])
    assert parts == (FilterPart("a", "leave"), FilterPart("b", None, True))


@pytest.mark.parametrize("raw", ["x", [], [1], [{"text": 1}], [{"text": "a", "category": 3}],
                                 [{"text": "a", "unsure": "yes"}], [{"text": "a", "bad": 1}]])
def test_parse_parts_bad_shape(raw):
    with pytest.raises(CommsError):
        parse_parts(raw)


from eos_kb.comms.filter import scrub_text, term_hit

ALL = FilterConfig(never_store=("leave", "compensation", "performance_of_person", "role_change_of_person",
                                "health", "family", "personal_finance"), terms={})


@pytest.mark.parametrize("text", [
    "Owner Asha is out", "Ravi is away tomorrow", "She is on leave till Monday", "out of office until 12th",
    "OOO this week", "Taking PTO on Friday", "He has a day off", "On vacation next week",
    "Card: Reconnect the mailbox | Owner Asha is out | next step: reply",
])
def test_default_patterns_catch_availability(text):
    assert term_hit(text, ALL) == "leave"


@pytest.mark.parametrize("text,category", [
    ("Discussing his salary revision", "compensation"),
    ("Her performance review is due", "performance_of_person"),
    ("She resigned yesterday", "role_change_of_person"),
    ("He was hospitalised after surgery", "health"),
    ("Family emergency, back soon", "family"),
    ("Needs a home loan statement", "personal_finance"),
    ("Asha has a PIP", "performance_of_person"),
])
def test_default_patterns_other_categories(text, category):
    assert term_hit(text, ALL) == category


@pytest.mark.parametrize("text", [
    "We rolled out the fix", "checkout page fails", "user logged out", "request time out after 30s",
    "Release is out for review", "I'll check the PR", "pip install failed", "feature flag is off",
    "Please reconnect the mailbox and reply to the asker",
    "There is a performance issue on the tracking API", "The job is not performing", "We diagnosed the timeout",
    "Hospital is the client and wants a report", "Ownership transferred to the platform team",
    "Config transferred to the new account", "Change promoted to prod", "Release is out.", "Hotfix is out.", "The fix is out.", "API is off.", "Deploy is off today",
    "Release is out today", "The webhook fired twice",
])
def test_neutral_work_text_has_no_hit(text):
    assert term_hit(text, ALL) is None


def test_default_patterns_only_for_listed_categories():
    assert term_hit("Owner Asha is out", FilterConfig(never_store=("family",), terms={})) is None


def test_scrub_text_removes_sentences_and_reports_categories():
    text = "Reconnect the mailbox. Owner Asha is out. Reply when done!"
    out, cats = scrub_text(text, ALL)
    assert out == "Reconnect the mailbox. Reply when done!" and cats == ["leave"]
    assert scrub_text("Nothing here", ALL) == ("Nothing here", [])
    assert scrub_text("Ravi is away tomorrow", ALL) == (None, ["leave"])
    assert scrub_text(None, ALL) == (None, [])
    out, cats = scrub_text("Step one | Ravi is away tomorrow | step two")
    assert out == "Step one | step two" and cats == ["leave"]


def test_scrub_text_keeps_other_lines_and_newlines():
    body = "Ask: reconnect.\n\nOwner Asha is out.\n- point one\n- point two. Ravi is away tomorrow.\nNext: reply."
    out, cats = scrub_text(body, ALL)
    assert out == "Ask: reconnect.\n\n- point one\n- point two.\nNext: reply." and cats == ["leave", "leave"]


def test_named_person_out_without_time_word_when_clause_ends():
    assert term_hit("Asha is out; Ravi owns it.", ALL) == "leave"
    assert scrub_text("Asha is out; user is the tagged owner.", ALL) == ("user is the tagged owner.", ["leave"])
