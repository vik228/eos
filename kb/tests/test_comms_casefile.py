from __future__ import annotations

from pathlib import Path

import pytest
from comms_case_support import FIXTURES, case_text

from eos_kb.comms.casefile import KINDS, CaseFileError, latest, new_subdecisions, parse_case
from eos_kb.comms.errors import CommsError
from eos_kb.comms.kb_root import knowledge_root
from eos_kb.comms.risks import parse_risks

CASE = FIXTURES / "kb" / "projects" / "comms" / "cases" / "migration-ordering.md"


def test_valid_case_parses():
    case = parse_case(CASE.read_text(), expected_id="migration-ordering")
    assert case.title == "Migration ordering" and case.people == ("Asha", "Ravi")
    assert case.allow_list_category is None and case.risk_links == ("cache-layer-drift",)
    assert [r.seq for r in case.subdecisions] == [1, 2, 3]
    assert case.subdecisions[0].superseded_by == 3 and case.subdecisions[1].superseded_by is None
    assert [r.seq for r in latest(case)] == [2, 3]
    assert len(case.quotes) == 1 and case.scope.startswith("Applies when")


def test_kinds_are_never_changed_by_the_parser():
    rows = ["| 1 | 2026-01-01 | Q1? | a / b | a | explicit | 2026-01-01 | 2 |",
            "| 2 | 2026-02-01 | Q1 again? | a / b | b | explicit | 2026-02-01 | |"]
    case = parse_case(case_text(rows=rows))
    assert [r.kind for r in case.subdecisions] == ["explicit", "explicit"]  # a later contradicting call is not 'reversed'


def _fail(text: str, key: str, line: int | None = None, **kw):
    with pytest.raises(CaseFileError) as exc:
        parse_case(text, **kw)
    assert exc.value.key == key, exc.value
    if line is not None:
        assert exc.value.line == line and f"line {line}" in str(exc.value)


ROW = "| 1 | 2026-06-01 | Q? | a / b | a | explicit | 2026-06-01 | |"


@pytest.mark.parametrize("row,key", [
    (ROW.replace("| 1 |", "| 0 |"), "sub_decisions.row 1.id"),
    (ROW.replace("| 1 |", "| x |"), "sub_decisions.row 1.id"),
    (ROW.replace("2026-06-01 | Q?", "2026-13-01 | Q?"), "sub_decisions.row 1.date"),
    (ROW.replace("| explicit |", "| decisive |"), "sub_decisions.row 1.kind"),
    (ROW.replace("| explicit | 2026-06-01", "| explicit | June"), "sub_decisions.row 1.valid_from"),
    (ROW.replace("| |", "| 1 |"), "sub_decisions.id 1.superseded_by"),
    (ROW.replace("| |", "| 7 |"), "sub_decisions.id 1.superseded_by"),
    (ROW.replace("| Q? |", "|  |"), "sub_decisions.row 1.question"),
])
def test_each_row_rule_fails_with_key_and_line(row, key):
    text = case_text(rows=[row])
    line = text.splitlines().index(row) + 1
    _fail(text, key, line)


def test_duplicate_id_and_backward_supersession_fail():
    dup = [ROW, ROW.replace("2026-06-01", "2026-07-01", 1)]
    _fail(case_text(rows=dup), "sub_decisions.id 1")
    back = [ROW.replace("| |", "| 2 |"), ROW.replace("| 1 |", "| 2 |").replace("| |", "| 1 |")]
    _fail(case_text(rows=back), "sub_decisions.id 2.superseded_by")


def test_malformed_table_row_names_the_line():
    text = (FIXTURES / "bad_cases" / "malformed-row.md").read_text()
    _fail(text, "sub_decisions.row 1", 14, expected_id="malformed-row")


def test_case_id_must_equal_the_file_stem():
    _fail(CASE.read_text(), "frontmatter.case_id", 1, expected_id="other-name")
    _fail(CASE.read_text().replace("case_id: migration-ordering", "case_id: Bad_Id"), "frontmatter.case_id", 1)


def test_frontmatter_and_section_rules():
    text = CASE.read_text()
    _fail(text.replace("title: Migration ordering\n", ""), "frontmatter.title", 1)
    _fail(text.replace('people: ["Asha", "Ravi"]', "people: Asha"), "frontmatter.people", 1)
    _fail(text.replace("allow_list_category: null\n", ""), "frontmatter.allow_list_category", 1)
    _fail(text.replace("type: Note", "type: Decision"), "frontmatter.type", 1)
    _fail(text.replace("## Quotes\n", ""), "sections")
    _fail(text.replace("Applies when a schema change needs a data backfill. Does not apply to index-only changes.", ""), "scope")
    _fail(text.replace("risks.md#cache-layer-drift", "see risks"), "linked_risk_items")
    _fail("# no frontmatter\n", "frontmatter", 1)


def test_new_subdecisions_and_kinds_vocabulary():
    base = parse_case(CASE.read_text())
    longer = parse_case(CASE.read_text().replace(
        "\n\n## Quotes", "\n| 4 | 2026-07-01 | Q? | a / b | a | reversed | 2026-07-01 | |\n\n## Quotes"))
    assert [r.seq for r in new_subdecisions(base, longer)] == [4]
    assert [r.seq for r in new_subdecisions(None, base)] == [1, 2, 3]
    assert set(KINDS) == {"explicit", "delegated", "accepted_other_view", "scope_clarified", "reversed"}


def test_risks_parse_and_fail():
    items = parse_risks((FIXTURES / "kb" / "projects" / "comms" / "risks.md").read_text())
    assert [(i.id, i.linked_cases) for i in items] == [("cache-layer-drift", ("migration-ordering",))]
    assert "old key format" in items[0].body and "Linked cases" not in items[0].body
    with pytest.raises(CommsError) as exc:
        parse_risks("## Bad Slug\ntext\n")
    assert exc.value.key == "risks.Bad Slug"
    with pytest.raises(CommsError):
        parse_risks("## a\nx\n## a\ny\n")


def test_knowledge_root_resolution(tmp_path):
    env = {"HOME": str(tmp_path), "EOS_ROOT": str(tmp_path / "repo")}
    assert knowledge_root("work", env) == tmp_path / "work" / "knowledge"
    assert knowledge_root("personal", {**env, "EOS_PERSONAL_KNOWLEDGE_ROOT": str(tmp_path / "pk")}) == tmp_path / "pk"
    assert knowledge_root("work", env, override=tmp_path / "x") == tmp_path / "x"
    with pytest.raises(CommsError) as exc:
        knowledge_root("work", env, override=tmp_path / "repo" / "kb")
    assert exc.value.key == "kb_root"
