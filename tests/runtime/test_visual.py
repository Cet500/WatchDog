"""Both entry points stay plain text when Visual has no terminal."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class VisualEntrypointTests(unittest.TestCase):
    def test_both_entries_refuse_a_pipe_and_leave_the_journal_alone(self):
        entries = ([str(ROOT / 'main.py')], ['-m', 'watch_dog'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            elsewhere = root / 'elsewhere'
            elsewhere.mkdir()
            install = root / 'install'
            install.mkdir()
            config = install / 'watch-dog.toml'
            config.write_text(
                'project_id="visual"\njournal_path="data/watch-dog.sqlite3"\nlog_path="logs/log.txt"\n'
                '[[checks]]\nid="db"\nkind="mysql"\nhost="127.0.0.1"\nuser="u"\ndatabase="d"\n'
                'password_env="VISUAL_TEST_SECRET"\n',
                encoding='utf-8')
            outputs = []
            processes = install / 'data' / 'processes.sqlite3'
            for entry in entries:
                result = subprocess.run(
                    [sys.executable, *entry, 'visual', '--config', str(config), '--processes', str(processes)],
                    cwd=elsewhere, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
                outputs.append(result)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('not a terminal', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertNotIn('VISUAL_TEST_SECRET', result.stderr)
                self.assertNotIn('\x1b', result.stdout)
                self.assertNotIn('\x1b', result.stderr)
            self.assertEqual(outputs[0].stderr, outputs[1].stderr)
            self.assertFalse((install / 'data' / 'watch-dog.sqlite3').exists())
            self.assertFalse(processes.exists())
            self.assertFalse((install / 'logs').exists())
            status = subprocess.run(
                [sys.executable, '-m', 'watch_dog', 'status', '--config', str(config), '--json'],
                cwd=elsewhere, capture_output=True, text=True, timeout=20)
            self.assertEqual(status.returncode, 3, status.stderr)
            self.assertNotIn('\x1b', status.stdout)
            self.assertIn('missing', status.stdout)


if __name__ == '__main__':
    unittest.main()
