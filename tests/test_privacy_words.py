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
            sample.write_text('person@internal.invalid')
            self.assertEqual(run().returncode, 1)
            sample.write_text('sample [client]')
            (root / '.privacy-words.local').write_text('[client]\n')
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('[client]', result.stderr)
            sample.write_text('/Users/private-user/project')
            self.assertEqual(run().returncode, 1)
