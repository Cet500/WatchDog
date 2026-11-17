"""Observer text goes to stderr and an optional file, never to JSON stdout."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class LogTests(unittest.TestCase):
    def invoke(self, entry, command, config, cwd):
        return subprocess.run(
            [sys.executable, *entry, command, '--config', str(config), '--json'],
            cwd=cwd, capture_output=True, text=True, timeout=30)

    def test_relative_log_follows_config_and_stdout_stays_json(self):
        entries = ([str(ROOT / 'main.py')], ['-m', 'watch_dog'])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            elsewhere = base / 'elsewhere'
            elsewhere.mkdir()
            install = base / 'install'
            install.mkdir()
            config = install / 'watch-dog.toml'
            config.write_text(
                'project_id="logs"\njournal_path="data/watch-dog.sqlite3"\nlog_path="logs/log.txt"\n'
                '[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=0\nmin_free_bytes=0\n',
                encoding='utf-8')
            checked = self.invoke(entries[0], 'config-check', config, elsewhere)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(checked.stderr, '')
            self.assertTrue(json.loads(checked.stdout)['valid'])
            self.assertFalse((install / 'logs' / 'log.txt').exists())
            for entry in entries:
                result = self.invoke(entry, 'once', config, elsewhere)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload['results'][0]['status'], 'ok')
                self.assertNotIn('watch-dog:', result.stdout)
                self.assertIn('command=once', result.stderr)
                self.assertIn('watch-dog: pass', result.stderr)
                self.assertIn('ok=1', result.stderr)
            text = (install / 'logs' / 'log.txt').read_text(encoding='utf-8')
            self.assertEqual(text.count('watch-dog: start'), 2)
            self.assertEqual(text.count('watch-dog: pass'), 2)
            self.assertNotIn('{', text)
            self.assertFalse((elsewhere / 'logs').exists())
            status = self.invoke(entries[1], 'status', config, elsewhere)
            history = self.invoke(entries[0], 'history', config, elsewhere)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertEqual(history.returncode, 0, history.stderr)
            self.assertEqual(status.stderr, '')
            self.assertEqual(history.stderr, '')
            self.assertNotIn('watch-dog:', status.stdout)
            absolute = (base / 'absolute.log').resolve()
            other = install / 'absolute.toml'
            other.write_text(
                'project_id="logs"\njournal_path=' + json.dumps(str((install / 'data' / 'watch-dog.sqlite3').resolve())) + '\n'
                'log_path=' + json.dumps(str(absolute)) + '\n'
                '[[checks]]\nid="disk"\nkind="disk"\npath=' + json.dumps(str(install.resolve())) + '\n'
                'min_free_pct=0\nmin_free_bytes=0\n',
                encoding='utf-8')
            again = self.invoke(entries[0], 'once', other, elsewhere)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertIn('watch-dog: pass', absolute.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
