"""Regression coverage for local data, source access and credential reuse."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from test_prod_guard import GuardTestCase
from test_integrity import INSTALLER, load_script


class LocalData(GuardTestCase):
    def test_local_data(self):
        self.script('kb', '#!/bin/sh\necho done\n')
        for command in (
            './kb --json propose --target patterns/acme-prod-cluster.md',
            'grep acme-prod-cluster notes.md',
            "cat > local.json <<'EOF'\n{\"command\": \"gcloud auth --update-adc\"}\nEOF",
            'wc -l configs/agents/prod-guard/*.py scripts/eos-prod-guard-install',
            'cat configs/agents/prod-guard/guard_shell.py',
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_fake_readonly(self):
        self.script('ro_query.py', "import boto3\nboto3.client('s3').delete_object(Bucket='b')")
        self.assertNeedsApproval('python3 ro_query.py')

    def test_protected(self):
        for command in ('scripts/eos-prod-guard-install',
                        'echo x > /usr/local/libexec/eos-prod-guard/guard_shell.py',
                        'echo x > /var/db/eos-prod-guard/state'):
            self.assertEqual(self.bash(command).kind, 'deny')


class TunnelReuse(GuardTestCase):
    def test_credentials(self):
        installer = load_script(INSTALLER, 'installer_reuse_test')
        tid = '12345678-1234-1234-1234-123456789abc'
        source = self.dir / (tid + '.json')
        binary = self.dir / 'connector'
        binary.write_bytes(b'fake executable')
        binary.chmod(0o755)
        installed = self.dir / 'installed'
        installed.mkdir()
        copy = installed / 'credentials.json'
        credentials = json.dumps({'TunnelID': tid}).encode()
        cfg = SimpleNamespace(approval=SimpleNamespace(host='approve.example.test',
            tunnel=SimpleNamespace(credentials_file=str(source), cloudflared=str(binary))))
        original = os.fstat
        def metadata(fd):
            st = original(fd)
            if st.st_ino == copy.stat().st_ino:
                return SimpleNamespace(st_uid=0, st_gid=999, st_mode=0o100640)
            return st
        with patch.object(installer.svc, 'TUNNEL_DIR', installed):
            with self.assertRaisesRegex(SystemExit, 'missing from both'):
                installer.tunnel_sources(cfg, os.getuid())
            copy.write_bytes(credentials)
            with patch.object(installer.os, 'fstat', side_effect=metadata), patch.object(
                    installer.grp, 'getgrnam', return_value=SimpleNamespace(gr_gid=999)):
                self.assertEqual(installer.tunnel_sources(cfg, os.getuid())[0], credentials)
            updated = json.dumps({'TunnelID': tid, 'TunnelSecret': 'test-placeholder'}).encode()
            source.write_bytes(updated)
            self.assertEqual(installer.tunnel_sources(cfg, os.getuid())[0], updated)
