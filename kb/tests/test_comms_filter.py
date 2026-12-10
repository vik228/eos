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
