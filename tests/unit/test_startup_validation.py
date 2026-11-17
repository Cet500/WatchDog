import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from watch_dog.cli import main
from watch_dog.config import ConfigError, load_config


class StartupValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, check='', header=''):
        path = self.root / 'watch-dog.toml'
        path.write_text('project_id="test"\njournal_path="journal.db"\n' + header + check, encoding='utf-8')
        return path

    def test_missing_command_and_working_directory_rejected(self):
        for options, message in [
            ('argv=["watchdog-nonexistent-executable-12345"]', 'executable'),
            ('argv=' + json.dumps([sys.executable]) + '\ncwd="absent"', 'cwd'),
        ]:
            with self.subTest(options=options):
                p = self.config('[[checks]]\nid="adapter"\nkind="command"\n' + options)
                with self.assertRaisesRegex(ConfigError, message):
                    load_config(p)

    def test_missing_or_invalid_ca_rejected(self):
        (self.root / 'broken.pem').write_text('not a certificate')
        for name in ('missing.pem', 'broken.pem'):
            with self.subTest(name=name):
                p = self.config('[[checks]]\nid="web"\nkind="http"\nurl="https://localhost"\nca_file=' + json.dumps(name))
                with self.assertRaisesRegex(ConfigError, 'ca_file'):
                    load_config(p)

    def test_invalid_url_ports_are_configuration_errors(self):
        for url in ('http://localhost:abc', 'http://localhost:65536', 'http://localhost:0'):
            with self.subTest(url=url):
                p = self.config('[[checks]]\nid="web"\nkind="http"\nurl=' + json.dumps(url))
                with self.assertRaises(ConfigError):
                    load_config(p)

    def test_nul_and_unreachable_warning_limit_rejected(self):
        for check in (
            '[[checks]]\nid="web"\nkind="http"\nurl="http://localhost\\u0000"',
            '[[checks]]\nid="adapter"\nkind="command"\nargv=["python", "bad\\u0000argument"]',
            '[[checks]]\nid="web"\nkind="http"\nurl="http://localhost"\ntimeout_seconds=1\nwarn_after_ms=2000',
        ):
            with self.subTest(check=check):
                with self.assertRaises(ConfigError):
                    load_config(self.config(check))

    def test_journal_directory_and_blocked_parent_rejected(self):
        (self.root / 'directory').mkdir()
        (self.root / 'blocker').write_text('file')
        for target in ('directory', 'blocker/journal.db'):
            p = self.config()
            p.write_text('project_id="test"\njournal_path=' + json.dumps(target))
            with self.subTest(target=target), self.assertRaisesRegex(ConfigError, 'journal_path'):
                load_config(p)

    def test_invalid_late_check_prevents_any_probe_or_journal(self):
        marker = self.root / 'ran'
        script = self.root / 'adapter.py'
        script.write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()')
        p = self.config('[[checks]]\nid="first"\nkind="command"\nargv=' + json.dumps([sys.executable, str(script)]) +
                        '\n[[checks]]\nid="last"\nkind="command"\nargv=["watchdog-nonexistent-executable-12345"]')
        try:
            result = subprocess.run([sys.executable, '-m', 'watch_dog', 'run', '--config', str(p)],
                                    capture_output=True, text=True, timeout=3)
        except subprocess.TimeoutExpired:
            self.fail('invalid configuration entered the daemon loop instead of failing at startup')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('last', result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / 'journal.db').exists())

    def test_disabled_command_does_not_run_or_invent_duration(self):
        from watch_dog.reader import read_history
        from watch_dog.runner import run_once
        marker = self.root / 'ran.txt'
        script = self.root / 'adapter.py'
        script.write_text(f'open({str(marker)!r}, "w", encoding="utf-8").write("ran")\n', encoding='utf-8')
        config = load_config(self.config(
            '[[checks]]\nid="adapter"\nkind="command"\nenabled=false\n'
            f'argv={json.dumps([sys.executable, str(script)])}\ncwd="."\n'
            '[[checks]]\nid="db"\nkind="mysql"\nenabled=false\n'
            'host="127.0.0.1"\nport=1\nuser="watchdog"\ndatabase="site"\n'
            'password_env="WD_DISABLED_SECRET_NOT_SET"\n'))
        first = run_once(config)
        second = run_once(config)
        self.assertFalse(marker.exists())
        self.assertEqual([item['status'] for item in first], ['disabled', 'disabled'])
        self.assertEqual([item['duration_ms'] for item in second], [None, None])
        rows = read_history(config.journal_path)['intervals']
        self.assertEqual(sorted(row['check_id'] for row in rows), ['adapter', 'db'])
        self.assertTrue(all(row['samples_count'] == 0 and row['duration_ms'] is None and row['duration_sum_ms'] is None for row in rows))
        enabled = load_config(self.config(
            '[[checks]]\nid="adapter"\nkind="command"\n'
            f'argv={json.dumps([sys.executable, str(script)])}\ncwd="."\n'))
        ran = run_once(enabled)
        self.assertTrue(marker.exists())
        self.assertEqual(ran[0]['status'], 'unknown')
        self.assertEqual(ran[0]['reason_code'], 'invalid_result')

    def test_disabled_checks_and_readers_skip_runtime_requirements(self):
        check = '[[checks]]\nid="adapter"\nkind="command"\nargv=["watchdog-nonexistent-executable-12345"]\ncwd="absent"\n'
        load_config(self.config(check + 'enabled=false'))
        load_config(self.config(check), require_runtime=False)

    def test_missing_observed_file_is_a_probe_failure_not_bad_config(self):
        from watch_dog.runner import run_once
        config = load_config(self.config('[[checks]]\nid="file"\nkind="file"\npath="absent"'))
        self.assertEqual(run_once(config)[0]['status'], 'fail')

    def test_platform_timer_limits_rejected_at_startup(self):
        for field in ('interval_seconds', 'timeout_seconds'):
            with self.subTest(field=field), self.assertRaises(ConfigError):
                load_config(self.config(header=f'{field}={threading.TIMEOUT_MAX * 2}\ngap_seconds=1e20\n'))

    def test_config_check_probes_storage_without_creating_database(self):
        p = self.config()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(['config-check', '--config', str(p), '--json']), 0)
        self.assertTrue(json.loads(out.getvalue())['valid'])
        self.assertEqual(sorted(x.name for x in self.root.iterdir()), ['watch-dog.toml'])
        with patch('watch_dog.config.tempfile.TemporaryFile', side_effect=PermissionError):
            with self.assertRaisesRegex(ConfigError, 'journal_path'):
                load_config(p)
            load_config(p, require_runtime=False)


if __name__ == '__main__':
    unittest.main()
