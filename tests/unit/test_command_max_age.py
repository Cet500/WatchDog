"""Compact command max_age_seconds checks on temporary synthetic adapters."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

from watch_dog.config import ConfigError, load_config
from watch_dog.config_catalog import configuration_catalog
from watch_dog.model import ProbeResult, stamp, utc_now
from watch_dog.reader import read_history
from watch_dog.runner import apply_command_freshness, run_check, run_once

ROOT = Path(__file__).resolve().parents[2]


def probe(status='ok', reason='ready', **extra):
    body = {'kind': 'watch_dog.probe', 'version': 1, 'status': status,
            'reason_code': reason, 'detail': 'live'}
    body.update(extra)
    return body


class AgeCases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write_cfg(self, check):
        path = self.root / 'watch-dog.toml'
        path.write_text(
            'project_id="agecases"\njournal_path="journal.db"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n' + check,
            encoding='utf-8')
        return path

    def adapter(self, payload, name='adapter.py'):
        script = self.root / name
        text = payload if isinstance(payload, str) else (
            'print(' + repr(json.dumps(payload, allow_nan=True)) + ')\n')
        script.write_text(text, encoding='utf-8')
        return script

    def cmd(self, script, extra='', cwd='.'):
        return (f'[[checks]]\nid="adapter"\nkind="command"\n'
                f'argv={json.dumps([sys.executable, str(script)])}\n'
                f'cwd={json.dumps(str(cwd))}\n' + extra)

    def load(self, script, extra=''):
        return load_config(self.write_cfg(self.cmd(script, extra)))

    def run_payload(self, payload, extra=''):
        cfg = self.load(self.adapter(payload), extra)
        return run_check(cfg.checks[0])[0], cfg

    def test_legacy_adapter_without_option_still_works(self):
        result, _cfg = self.run_payload(probe())
        self.assertEqual((result.status, result.reason_code), ('ok', 'ready'))
        extra, _cfg = self.run_payload(probe(observed_at='not-a-time'))
        self.assertEqual((extra.status, extra.reason_code), ('ok', 'ready'))
        argv = json.dumps([sys.executable, '-m', 'examples.adapter'])
        cfg = load_config(self.write_cfg(
            f'[[checks]]\nid="legacy"\nkind="command"\nargv={argv}\n'
            f'cwd={json.dumps(str(ROOT))}\n'))
        old = run_check(cfg.checks[0])[0]
        self.assertEqual((old.status, old.reason_code), ('warn', 'index_underfilled'))

    def test_optimistic_stale_ok_is_never_green(self):
        result, cfg = self.run_payload(
            probe(observed_at=time.time() - 180), 'max_age_seconds=20\n')
        self.assertNotEqual(result.status, 'ok')
        self.assertEqual((result.status, result.reason_code), ('fail', 'result_stale'))
        recorded = run_once(cfg)[0]
        self.assertNotEqual(recorded['status'], 'ok')
        self.assertEqual((recorded['status'], recorded['reason_code']), ('fail', 'result_stale'))

    def test_threshold_zones_types_future_and_missing(self):
        now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        ok = ProbeResult('ok', 'ready', 'live')
        kept = apply_command_freshness(
            ok, {'observed_at': (now - timedelta(seconds=12)).timestamp()}, 12, now=now)
        self.assertEqual((kept.status, kept.reason_code), ('ok', 'ready'))
        over = apply_command_freshness(
            ok, {'observed_at': (now - timedelta(seconds=12, microseconds=1)).timestamp()},
            12, now=now)
        self.assertEqual((over.status, over.reason_code), ('fail', 'result_stale'))
        zulu = stamp(utc_now() - timedelta(seconds=2))
        offset = (utc_now() - timedelta(seconds=2)).astimezone(
            timezone(timedelta(hours=10))).isoformat(timespec='seconds')
        for value in (zulu, offset, time.time(), int(time.time())):
            with self.subTest(fresh=value):
                result, _cfg = self.run_payload(probe(observed_at=value), 'max_age_seconds=30\n')
                self.assertEqual((result.status, result.reason_code), ('ok', 'ready'))
        for value in (True, False, None, {'t': 1}, ['2026-01-01T00:00:00Z'],
                      float('nan'), float('inf'), 'yesterday', '2026-06-15T12:00:00'):
            with self.subTest(bad=value):
                result, _cfg = self.run_payload(probe(observed_at=value), 'max_age_seconds=30\n')
                self.assertNotEqual(result.status, 'ok')
                self.assertEqual(result.reason_code, 'observed_at_invalid')
        missing, _cfg = self.run_payload(probe(), 'max_age_seconds=30\n')
        self.assertEqual((missing.status, missing.reason_code), ('unknown', 'observed_at_missing'))
        future, _cfg = self.run_payload(
            probe(observed_at=time.time() + 3600), 'max_age_seconds=30\n')
        self.assertEqual((future.status, future.reason_code), ('unknown', 'observed_at_future'))
        self.assertNotEqual(future.status, 'ok')

    def test_validation_catalog_and_hash_follow_parameter(self):
        kinds = configuration_catalog()['modules']['core']['check_kinds']
        self.assertEqual(kinds['command'], ['argv', 'cwd', 'env', 'max_age_seconds'])
        script = self.adapter(probe())
        for raw in ('-1', 'true', '"30"', 'nan', 'inf'):
            with self.subTest(raw=raw), self.assertRaises(ConfigError):
                load_config(self.write_cfg(self.cmd(script, f'max_age_seconds={raw}\n')))
        self.assertEqual(self.load(script, 'max_age_seconds=0\n').checks[0].options['max_age_seconds'], 0)
        plain, aged = self.load(script), self.load(script, 'max_age_seconds=30\n')
        again, other = self.load(script, 'max_age_seconds=30\n'), self.load(script, 'max_age_seconds=45\n')
        self.assertEqual(aged.checks[0].definition_id, again.checks[0].definition_id)
        self.assertNotEqual(plain.checks[0].definition_id, aged.checks[0].definition_id)
        self.assertNotEqual(aged.checks[0].definition_id, other.checks[0].definition_id)

    def test_freshness_is_not_duration_or_poll_time(self):
        observed = time.time() - 8
        cfg = self.load(self.adapter(probe(observed_at=observed, duration_ms=12)), 'max_age_seconds=60\n')
        before = utc_now()
        result, duration = run_check(cfg.checks[0])
        after = utc_now()
        self.assertEqual(result.status, 'ok')
        self.assertLess(duration, 5000)
        run_once(cfg)
        row = read_history(cfg.journal_path, check_id='adapter')['intervals'][0]
        checked = datetime.fromisoformat(row['last_checked_at'].replace('Z', '+00:00'))
        self.assertGreaterEqual(checked, before - timedelta(seconds=2))
        self.assertLessEqual(checked, after + timedelta(seconds=5))
        self.assertGreater((checked - datetime.fromtimestamp(observed, timezone.utc)).total_seconds(), 5)
        only_ms, _cfg = self.run_payload(
            probe(duration_ms=int(time.time() * 1000)), 'max_age_seconds=30\n')
        self.assertEqual((only_ms.status, only_ms.reason_code), ('unknown', 'observed_at_missing'))
        slow = self.adapter(
            'import time\ntime.sleep(0.05)\n'
            + 'print(' + repr(json.dumps(probe(observed_at=time.time()))) + ')\n',
            name='slow.py')
        warned, took = run_check(load_config(self.write_cfg(
            self.cmd(slow, 'max_age_seconds=30\nwarn_after_ms=1\n'))).checks[0])
        self.assertGreaterEqual(took, 1)
        self.assertEqual((warned.status, warned.reason_code), ('warn', 'slow_response'))


if __name__ == '__main__':
    unittest.main()
