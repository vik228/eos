"""Literal text and invocation boundaries, using only local fixtures."""
from test_prod_guard import GuardTestCase


class HumanCommands(GuardTestCase):
    def test_patch_targets(self):
        for operation in ('Add File', 'Update File', 'Delete File', 'Move to'):
            for path in ('configs/agents/prod-guard/guard_engine.py',
                         '/etc/codex/hooks.json', '.prod-guard.local.json',
                         '/usr/local/libexec/eos-prod-guard/guard_engine.py',
                         '.claude/hooks/check.py', '.claude/settings.json'):
                with self.subTest(operation=operation, path=path):
                    patch = f'*** Begin Patch\n*** {operation}: {path}\n*** End Patch'
                    for field in ('command', 'input', 'patch'):
                        self.assertEqual(self.decide('apply_patch', {field: patch}).kind, 'deny')
        self.assertEqual(self.decide('apply_patch', {'input':
            '*** Begin Patch\n*** Add File: app.py\n+print(1)\n*** End Patch'}).kind, 'allow')

    def test_interactive_sessions(self):
        for command in ('', 'bash', 'env bash', 'bash -i', '(zsh)'):
            self.assertEqual(self.decide('exec_command', {'cmd': command, 'tty': True}).kind, 'deny')
        for command in ('psql -h db.prod.acme.test', 'mysql -h db.prod.acme.test',
                        'psql -q -h db.prod.acme.test',
                        'ssh db.prod.acme.test', 'clickhouse-client --host db.prod.acme.test'):
            self.assertNeedsApproval(command)
        self.assertAllowed('psql -h db.prod.acme.test -c"SELECT 1"')
        self.assertAllowed('ssh db.prod.acme.test echo ok')
        self.assertEqual(self.decide('exec_command', {'cmd': 'bash -c "echo ok"', 'tty': True}).kind, 'allow')

    def test_literal_names(self):
        for name in ('prod-write-approve', 'eos-prod-guard-install'):
            for command in (f'echo "{name}"', f'printf "%s" "{name}"',
                            f'git commit -m "mention {name}"',
                            f'grep "{name}" notes.txt',
                            f"cat <<'EOF'\n{name}\nEOF"):
                with self.subTest(command=command):
                    self.assertAllowed(command)
            self.assertAllowed(f'cat <<EOF\n{name}\nEOF')
            self.assertAllowed(f"tee notes.txt <<'EOF'\n{name}\nEOF")

    def test_invocations(self):
        for name in ('prod-write-approve', 'eos-prod-guard-install'):
            for command in (name, f'/opt/bin/{name}', f'sudo {name}',
                            f'env {name}', f'bash -c "{name}"',
                            f'xargs {name}', f'echo x | {name}', f'({name})'):
                with self.subTest(command=command):
                    self.assertEqual(self.bash(command).kind, 'deny')
