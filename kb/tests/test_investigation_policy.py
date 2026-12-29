"""Policy trust boundary and shared-consumer regressions, with synthetic inputs."""
import copy
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from investigation_support import POLICIES
from eos_kb.comms import investigate, investigate_hook, investigation_policy as loader, runner
from test_comms_runner_trim import (conn, env, db, assume_online, fake_notify, research, research_cfg,
                                    settings_of, card_run, one_check)


@pytest.fixture
def policy_file(tmp_path, monkeypatch):
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(POLICIES))
    monkeypatch.setattr(loader, 'POLICY_PATH', path)
    loader.load_policy.cache_clear()
    yield path
    loader.load_policy.cache_clear()


@pytest.mark.parametrize('content', ['', '[]', 'null', '{', '{"work": 3}', '{"work": {}}'])
def test_bad_shape_is_empty_with_reason(policy_file, content):
    policy_file.write_text(content)
    assert loader.load_policy(lambda _: True)[0] == {}
    assert '\n' not in loader.load_policy(lambda _: True)[1]


def test_missing_untrusted_and_cached(policy_file):
    assert loader.load_policy(lambda _: False)[0] == {}
    trust = lambda _: True
    first = loader.load_policy(trust)
    policy_file.unlink()
    assert loader.load_policy(trust) is first
    loader.load_policy.cache_clear()
    assert loader.load_policy(trust)[0] == {}


def test_valid_policy_loads_and_is_cached(policy_file):
    trust = lambda _: True
    data, reason = loader.load_policy(trust)
    assert data == POLICIES and reason == ''
    policy_file.write_text('{}')
    assert loader.load_policy(trust)[0] is data


def test_mac_trust_checks_real_etc_and_every_parent(monkeypatch):
    seen = []
    def info(path):
        seen.append(path)
        mode = stat.S_IFREG | 0o644 if path.name == 'investigation-policy.json' else stat.S_IFDIR | 0o755
        return SimpleNamespace(st_mode=mode, st_uid=0)
    monkeypatch.setattr(loader.sys, 'platform', 'darwin')
    monkeypatch.setattr(Path, 'lstat', info)
    assert loader.trusted(Path('/etc/eos/investigation-policy.json'))
    assert seen == [Path(p) for p in ('/private/etc/eos/investigation-policy.json',
                                    '/private/etc/eos', '/private/etc', '/private', '/')]


@pytest.mark.parametrize('bad_mode,bad_uid', [(stat.S_IFLNK | 0o755, 0), (stat.S_IFDIR | 0o777, 0),
                                           (stat.S_IFDIR | 0o755, 501)])
def test_unsafe_parents_rejected(monkeypatch, bad_mode, bad_uid):
    def info(path):
        if path.name == 'investigation-policy.json':
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0)
        return SimpleNamespace(st_mode=bad_mode, st_uid=bad_uid)
    monkeypatch.setattr(Path, 'lstat', info)
    assert not loader.trusted(Path('/etc/eos/investigation-policy.json'))


@pytest.mark.parametrize('mode,uid', [(stat.S_IFLNK | 0o644, 0), (stat.S_IFREG | 0o666, 0),
                                   (stat.S_IFREG | 0o644, 501)])
def test_unsafe_file_rejected(monkeypatch, mode, uid):
    monkeypatch.setattr(Path, 'lstat', lambda _: SimpleNamespace(st_mode=mode, st_uid=uid))
    assert not loader.trusted(Path('/etc/eos/investigation-policy.json'))


def test_empty_policy_drops_servers_flags_claim_and_reports_note(conn, env, tmp_path, monkeypatch):
    monkeypatch.setattr(loader, 'load_policy', lambda: ({}, 'investigation not checked: missing policy'))
    cfg = research_cfg(investigation_servers=('sample-gateway', 'sample-logs'))
    assert runner.kept_investigation_servers(cfg, cfg.jobs['card_research']) == ()
    assert not investigate_hook.decide('mcp__sample-gateway__sample_call', {'ref': '@sample_data.schema_change.get'})[0]
    result, fake = card_run(conn, env, tmp_path, checks=one_check('schema change 77'))
    assert 'investigation not checked' in conn.execute('SELECT note FROM runs').fetchone()['note']
    assert 'Not verified' in conn.execute('SELECT remark FROM cards').fetchone()['remark']
    assert investigate.investigation_context(cfg)['servers'] == {}


def test_same_policy_in_all_consumers(monkeypatch):
    monkeypatch.setattr(loader, 'load_policy', lambda: (copy.deepcopy(POLICIES), ''))
    cfg = research_cfg()
    context = investigate.investigation_context(cfg)
    for server, entry in context['servers'].items():
        for tool in entry['tools']:
            refs = entry['call_tools'].get(tool, {}).get('refs', {'unused': 'any'})
            for ref in refs:
                args = {'ref': ref, 'params': {}} if tool in entry['call_tools'] else {}
                name = f'mcp__{server}__{tool}'
                assert investigate_hook.decide(name, args)[0]
                assert investigate.investigation_findings([{'name': name, 'args': args}]) == []
                if tool in entry['call_tools']:
                    for invalid in (ref + '.write', 'prefix' + ref, ref + '*'):
                        assert not investigate_hook.decide(name, {'ref': invalid})[0]
                    assert not investigate_hook.decide(name, {**args, 'operation': 'write'})[0]
        for tool in (*entry['write_tools'], 'unknown_write'):
            assert not investigate_hook.decide(f'mcp__{server}__{tool}', {})[0]


def test_skill_reads_only_context():
    skill = (Path(__file__).parents[2] / 'configs/comms/skills/comms-card/SKILL.md').read_text()
    assert 'run context' in skill
    for server in POLICIES['work']['servers']:
        assert server not in skill
