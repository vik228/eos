"""Privacy checker fixtures never contain owner data."""
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/check-private-data.py'

class PrivacyWordsTests(unittest.TestCase):
    def test_missing_and_literal_terms(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / 'sample.txt'
            sample.write_text('person@example.com')
            def run():
                return subprocess.run(['python3', str(SCRIPT), str(root), str(sample)], capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0)
            self.assertIn('missing', result.stderr)
            sample.write_text('person@' + 'internal.corp')
            self.assertEqual(run().returncode, 1)
            sample.write_text('sample [client]')
            (root / '.privacy-words.local').write_text('[client]\n')
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('[client]', result.stderr)
            sample.write_text('/Users/' + 'private-user/project')
            self.assertEqual(run().returncode, 1)

    def test_clear_placeholders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / 'sample.txt'
            sample.write_text('\n'.join([
                '/Users/you/project', '/Users/<you>/project', '/Users/{name}/project',
                'person@example.com', 'person@company.example', 'person@host.invalid',
                'person@host.test', 'service@17.plist', '$tmp/home/project', '${tmp}/home/project',
                '127.0.0.1', '10.0.0.1', '192.168.1.2', '192.0.2.1', '198.51.100.1',
                '203.0.113.1', '::1', '2001:db8::1']))
            result = subprocess.run(['python3', str(SCRIPT), str(root), str(sample)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_server_addresses_report_location_without_text(self):
        addresses = ['.'.join(['8', '8', '8', '8']), ':'.join(['2606', '4700', '4700', '', '1111']),
                     'node.' + 'compute.' + 'amazonaws.com', 'node.' + 'cloudapp.' + 'azure.com',
                     'node.' + 'compute.' + 'googleusercontent.com']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / 'sample.txt'
            for value in addresses:
                with self.subTest(value=value):
                    sample.write_text('neutral line\n' + value)
                    result = subprocess.run(['python3', str(SCRIPT), str(root), str(sample)], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('sample.txt:2', result.stderr)
                    self.assertNotIn(value, result.stderr + result.stdout)
