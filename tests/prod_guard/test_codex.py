"""Codex registration and decision coverage, entirely in temporary fixtures."""
import json
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'configs/agents/prod-guard'))
from guard_codex import merge, register  # noqa: E402
from test_integrity import load_script, INSTALLER  # noqa: E402


class CodexTests(unittest.TestCase):
    def test_merge_roundtrip(self):
        entry = {'matcher': '.*', 'hooks': [{'type': 'command', 'command': '/fixture/guard'}]}
        original = '{ "hooks" : { "PreToolUse" : [\n {"matcher":"Bash","hooks":[]} ], "Stop": [] }, "description":"keep"}\n'
        added = merge(original, entry)
        self.assertEqual(merge(added, entry), added)
        self.assertEqual(merge(added, entry, True), original)
        self.assertEqual(json.loads(added)['hooks']['PreToolUse'][1], json.loads(original)['hooks']['PreToolUse'][0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'hooks.json'
            path.write_text(original)
            register(path, entry)
            self.assertEqual(next(Path(tmp).glob('*.backup.*')).read_text(), original)
            register(path, entry)
            self.assertEqual(len(list(Path(tmp).glob('*.backup.*'))), 1)
            register(path, entry, remove=True)
            self.assertEqual(path.read_text(), original)

    def test_claude_user_hooks_untouched(self):
        installer = load_script(INSTALLER, 'installer_codex_test')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = root / 'settings.json'
            original = b'{ "hooks": { "PreToolUse": [] } }\n'
            user.write_bytes(original)
            installer.write_managed(root / 'managed', root / 'prefix', owner=None)
            self.assertEqual(user.read_bytes(), original)

    def test_codex_adapter_mapping(self):
        adapter = load_script(ROOT / 'configs/agents/prod-guard/guard_codex_adapter.py', 'codex_adapter_test')
        import contextlib
        import io
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            adapter.emit_deny('approval required')
        self.assertEqual(json.loads(output.getvalue())['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_adapter_calls_engine(self):
        from unittest.mock import patch
        import io
        import contextlib
        from guard_config import parse_config
        adapter = load_script(ROOT / 'configs/agents/prod-guard/guard_codex_adapter.py', 'codex_decisions')
        cfg = parse_config({'version': 1, 'admin_aws_profiles': ['fixture-admin'],
                            'prod_markers': ['marker.example.test']})
        for command, blocked in [
            ('aws s3 rm s3://b/k --profile fixture-admin', True),
            ("curl http://marker.example.test:8123 --data 'DROP TABLE t'", True),
            ('cat README.md', False),
        ]:
            output = io.StringIO()
            with patch.object(adapter, 'integrity_problems', return_value=[]), \
                 patch('guard_config.load_config', return_value=cfg), \
                 patch('guard_engine.load_passkey', return_value=None), \
                 patch('sys.stdin', io.StringIO(json.dumps({'tool_name':'Bash', 'tool_input':{'command':command}}))), \
                 contextlib.redirect_stdout(output):
                adapter.main()
            self.assertEqual(bool(output.getvalue()), blocked)

    def test_native_shell_binding(self):
        from guard_approval import action_id
        original = {'cmd': 'cat README.md', 'workdir': '/fixture', 'yield_time_ms': 1000}
        self.assertEqual(action_id('exec_command', original), action_id('exec_command', dict(original, yield_time_ms=2000)))
        self.assertNotEqual(action_id('exec_command', original), action_id('exec_command', dict(original, workdir='/other')))

    def test_mcp_and_patch_payloads(self):
        from guard_config import parse_config
        from guard_engine import evaluate, make_context
        cfg = parse_config({'version': 1, 'mcp_sql_tools': [{'prefix': 'mcp__fixture__', 'fields': ['query']}]})
        self.assertEqual(evaluate('mcp__fixture__query', {'query': 'DROP TABLE t'}, cfg, make_context(str(ROOT))).kind, 'needs_approval')
        self.assertEqual(evaluate('apply_patch', {'command': '*** Begin Patch\n*** End Patch'}, cfg, make_context(str(ROOT))).kind, 'allow')
