"""Command adapter example: trusted status file, observed_at, Core freshness."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from watch_dog.config import load_config
from watch_dog.runner import run_check


ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / 'examples' / 'age_status.py'
EXAMPLE_TOML = ROOT / 'examples' / 'watch-dog-age.toml'
CONTRACT = ROOT / 'docs' / 'contracts' / 'adapter-v1.md'
LIMIT = 8192


class AgeExampleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'status.json'

    def write_source(self, payload):
        if isinstance(payload, (bytes, bytearray)):
            self.source.write_bytes(payload)
        elif isinstance(payload, str):
            self.source.write_text(payload, encoding='utf-8')
        else:
            self.source.write_text(json.dumps(payload), encoding='utf-8')

    def run_adapter(self, path=None):
        target = self.source if path is None else path
        completed = subprocess.run(
            [sys.executable, '-B', str(ADAPTER), str(target)],
            cwd=str(self.root),
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode('utf-8', 'replace'))
        self.assertEqual(completed.stderr, b'')
        return json.loads(completed.stdout.decode('utf-8'))

    def run_core(self, max_age=30):
        config_path = self.root / 'watch-dog.toml'
        config_path.write_text(
            'project_id="ageexample"\njournal_path="journal.db"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n'
            '[[checks]]\nid="external-status"\nkind="command"\n'
            f'argv={json.dumps([sys.executable, "-B", str(ADAPTER), str(self.source)])}\n'
            'cwd="."\n'
            f'max_age_seconds={max_age}\n',
            encoding='utf-8',
        )
        cfg = load_config(config_path)
        return run_check(cfg.checks[0])[0]

    def test_example_source_expires_while_collector_is_still_fresh(self):
        from dataclasses import replace
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult, stamp
        from watch_dog.reader import compact_snapshot

        cfg = replace(load_config(EXAMPLE_TOML), journal_path=self.root / 'demo.db')
        spec, = cfg.checks
        self.assertEqual(spec.options['max_age_seconds'], 120)
        observed = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
        collected = observed + timedelta(seconds=2)
        with Journal(cfg) as journal:
            journal.record(spec, ProbeResult('ok', 'ready', observed_at=stamp(observed)), collected, 2)
        for seconds, state, status in ((120, 'fresh', 'ok'), (121, 'stale', None)):
            now = observed + timedelta(seconds=seconds)
            self.assertLess((now - collected).total_seconds(), cfg.gap_seconds)
            row, = compact_snapshot(cfg, now=now)['checks']
            self.assertEqual((row['observation_state'], row['status']), (state, status))

    def test_example_stays_small_and_does_not_check_age(self):
        text = ADAPTER.read_text(encoding='utf-8')
        self.assertLessEqual(len(text.splitlines()), 60)
        self.assertIn('8192', text)
        self.assertNotIn('max_age_seconds', text)
        self.assertNotIn('result_stale', text)
        self.assertNotIn('time.time', text)
        toml = EXAMPLE_TOML.read_text(encoding='utf-8')
        self.assertIn('kind = "command"', toml)
        self.assertIn('max_age_seconds', toml)
        self.assertIn('age_status.py', toml)
        contract = CONTRACT.read_text(encoding='utf-8')
        self.assertIn('examples/age_status.py', contract)
        self.assertIn('observed_at', contract)
        self.assertIn('max_age_seconds', contract)

    def test_fresh_source_keeps_ok_through_core(self):
        observed = datetime.now(timezone.utc).replace(microsecond=0)
        stamp = observed.isoformat().replace('+00:00', 'Z')
        self.write_source({'status': 'ok', 'observed_at': stamp})
        payload = self.run_adapter()
        self.assertEqual(payload['kind'], 'watch_dog.probe')
        self.assertEqual(payload['version'], 1)
        self.assertEqual(payload['status'], 'ok')
        self.assertEqual(payload['reason_code'], 'source_ready')
        self.assertEqual(payload['observed_at'], stamp)
        result = self.run_core(max_age=30)
        self.assertEqual((result.status, result.reason_code), ('ok', 'source_ready'))

    def test_stopped_source_emits_old_observed_at_and_core_marks_stale(self):
        observed = datetime.now(timezone.utc) - timedelta(hours=2)
        stamp = observed.replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        self.write_source({'status': 'ok', 'observed_at': stamp})
        payload = self.run_adapter()
        self.assertEqual(payload['status'], 'ok')
        self.assertEqual(payload['observed_at'], stamp)
        self.assertNotEqual(payload['reason_code'], 'result_stale')
        result = self.run_core(max_age=30)
        self.assertEqual((result.status, result.reason_code), ('fail', 'result_stale'))
        self.assertNotEqual(result.status, 'ok')

    def test_damaged_file_is_not_ok(self):
        cases = (
            '{',
            '[]',
            '{"status":"ok"}',
            '{"status":"down","observed_at":"2026-01-01T12:00:00Z"}',
            b'\xff\xfe{"status":"ok"}',
            b'{"status":"ok","observed_at":"2026-01-01T12:00:00Z"}' + b' ' * (LIMIT + 8),
        )
        for payload in cases:
            with self.subTest(payload=payload[:40]):
                self.write_source(payload)
                body = self.run_adapter()
                self.assertEqual(body['status'], 'fail')
                self.assertEqual(body['reason_code'], 'source_invalid')
                self.assertNotIn('observed_at', body)
                result = self.run_core(max_age=30)
                self.assertNotEqual(result.status, 'ok')
                self.assertEqual((result.status, result.reason_code), ('fail', 'source_invalid'))

    def test_missing_source_is_not_ok(self):
        body = self.run_adapter(self.root / 'missing.json')
        self.assertEqual((body['status'], body['reason_code']), ('fail', 'source_missing'))
        result = self.run_core(max_age=30)
        self.assertNotEqual(result.status, 'ok')
        self.assertEqual((result.status, result.reason_code), ('fail', 'source_missing'))

    def test_directory_is_rejected_as_non_regular_file(self):
        folder = self.root / 'status-dir'
        folder.mkdir()
        body = self.run_adapter(folder)
        self.assertEqual((body['status'], body['reason_code']), ('fail', 'source_invalid'))


if __name__ == '__main__':
    unittest.main()
