"""No tool, verb, job or MCP path can grant autonomy, review or promote. Only the terminal CLI may grant."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

import eos_kb
from eos_kb.comms.kbcli import VERBS
from eos_kb.comms.mcp_defs import COMMS_TOOL_DEFINITIONS
from eos_kb.comms.tools import TOOL_FUNCTIONS, _INTERNAL, dispatch

FORBIDDEN = ("grant", "revoke", "review", "promote")
SRC = Path(eos_kb.__file__).parent


def test_no_comms_tool_or_verb_name_contains_a_forbidden_word():
    names = [*TOOL_FUNCTIONS, *VERBS, *VERBS.values(), *(t["name"] for t in COMMS_TOOL_DEFINITIONS)]
    for name in names:
        # whole words: the existing batch_preview and urgent_preview contain the letters of review
        assert not set(re.split(r"[_-]", name)) & set(FORBIDDEN), name


def test_tool_descriptions_do_not_offer_a_way_to_grant_or_promote():
    for tool in COMMS_TOOL_DEFINITIONS:
        assert not re.search(r"\b(grant|revoke|promote)\b", tool["description"].lower()), tool["name"]


def test_only_the_comms_cli_calls_grant_and_revoke():
    callers = set()
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if re.search(r"\bshadow\.(grant|revoke)\b|from \.shadow import[^\n]*\b(grant|revoke)\b", text) \
                or re.search(r"from eos_kb\.comms\.shadow import[^\n]*\b(grant|revoke)\b", text):
            callers.add(str(path.relative_to(SRC)))
    assert callers <= {"comms/cli.py", "comms/shadow.py"}, callers


def test_no_tool_module_imports_the_review_or_promote_functions():
    for name in ("tools.py", "tools_read.py", "tools_write.py", "tools_cases.py", "notify.py", "kbcli.py"):
        text = (SRC / "comms" / name).read_text(encoding="utf-8")
        assert not re.search(r"review_proposal|promote_proposal|\.grant\(|\.revoke\(", text), name


@pytest.mark.parametrize("key", ["kb_root", "conn", "environ", "now", "profile"])
def test_no_tool_argument_can_set_an_internal_value(key, tmp_path):
    assert key in _INTERNAL
    for name in TOOL_FUNCTIONS:
        with pytest.raises(Exception) as exc:
            dispatch("work", name, {key: tmp_path})
        assert key in str(exc.value) or getattr(exc.value, "key", None) == key


def test_internal_values_are_not_in_any_tool_schema():
    for tool in COMMS_TOOL_DEFINITIONS:
        assert not set(_INTERNAL) & set(tool["inputSchema"]["properties"]), tool["name"]


def test_every_tool_function_is_keyword_only_after_profile():
    for name, fn in TOOL_FUNCTIONS.items():
        params = list(inspect.signature(fn).parameters.values())
        assert all(p.kind is p.KEYWORD_ONLY for p in params[1:]), name
