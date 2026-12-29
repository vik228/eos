"""Neutral investigation fixtures, never the installed policy."""
import copy
import json
from pathlib import Path

import pytest

from eos_kb.comms import investigation_policy

POLICIES = json.loads((Path(__file__).parents[2] / 'configs/comms/investigation-policy.example.json').read_text())
READ_TOOLS = {s: e['tools'] for s, e in POLICIES['work']['servers'].items()}
CALL_TOOL = 'sample_call'
CALL_READ_REFS = tuple(POLICIES['work']['servers']['sample-gateway']['call_tools'][CALL_TOOL]['refs'])


@pytest.fixture(autouse=True)
def neutral_policy(monkeypatch):
    monkeypatch.setattr(investigation_policy, 'load_policy', lambda: (copy.deepcopy(POLICIES), ''))
