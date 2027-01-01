"""Optional once --timing: worker probe_ms and remainder, duration_ms unchanged."""
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from watch_dog.bounded import Outcome
from watch_dog.cli import main
from watch_dog.config import load_config
from watch_dog.model import ProbeResult
from watch_dog.runner import run_check
from watch_dog import worker

HEALTH = ('[[checks]]\nid="health"\nkind="datasaver"\npath="missing.json"\n'
          'project_id="site"\ninstance_id="backup"\n')


class ProbeTimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write_cfg(self, body):
        path = self.root / 'watch-dog.toml'
        path.write_text(
            'project_id="roletime"\njournal_path="journal.sqlite3"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n' + body,
            encoding='utf-8')
        return path

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        self.assertNotIn('Traceback', err.getvalue())
        return code, json.loads(out.getvalue())

    def test_worker_probe_ms_is_safe_probe_monotonic_span(self):
        def delayed(kind, options, timeout, stop=None):
            time.sleep(0.04)
            return ProbeResult('ok', 'space_ok', 'synthetic')
        raw = json.dumps({'kind': 'disk', 'options': {'path': str(self.root)},
                          'timeout_seconds': 5, 'timing': True}).encode()
        stdin, out = type('S', (), {'buffer': BytesIO(raw)})(), StringIO()
        with patch('watch_dog.worker.sys.stdin', stdin), patch(
                'watch_dog.worker.checks.safe_probe', delayed), redirect_stdout(out):
            worker.main()
        body = json.loads(out.getvalue())
        self.assertEqual((body['kind'], body['version'], body['status']), ('watch_dog.probe', 1, 'ok'))
        self.assertIs(type(body['probe_ms']), int)
        self.assertGreaterEqual(body['probe_ms'], 30)

    def test_timing_reads_internal_worker_and_keeps_duration_ms(self):
        spec = load_config(self.write_cfg(HEALTH)).checks[0]
        plain, duration = run_check(spec)
        clock = {}
        timed, took = run_check(spec, timing=clock)
        self.assertEqual((plain.status, plain.reason_code), (timed.status, timed.reason_code))
        self.assertIs(type(duration), int)
        self.assertIs(type(took), int)
        self.assertIs(type(clock['probe_ms']), int)
        self.assertGreaterEqual(clock['overhead_ms'], 0)
        self.assertEqual(clock['overhead_ms'], max(0, took - clock['probe_ms']))

    def test_command_adapter_cannot_supply_probe_ms(self):
        script = self.root / 'adapter.py'
        script.write_text('print(\'{"kind":"watch_dog.probe","version":1,"status":"ok",'
                          '"reason_code":"up","detail":"x","probe_ms":1}\')\n', encoding='utf-8')
        spec = load_config(self.write_cfg(
            '[[checks]]\nid="adapter"\nkind="command"\n'
            f'argv={json.dumps([sys.executable, str(script)])}\n'
            f'cwd={json.dumps(str(self.root))}\n')).checks[0]
        clock = {}
        result, duration = run_check(spec, timing=clock)
        self.assertEqual((result.status, result.reason_code), ('ok', 'up'))
        self.assertIs(type(duration), int)
        self.assertEqual((clock['probe_ms'], clock['overhead_ms']), (None, None))

    def test_bad_or_missing_internal_probe_ms_is_null(self):
        spec = load_config(self.write_cfg(HEALTH)).checks[0]
        payload = {'kind': 'watch_dog.probe', 'version': 1, 'status': 'unknown',
                   'reason_code': 'export_missing', 'detail': 'gone'}
        for extra in ({}, {'probe_ms': True}, {'probe_ms': -1}, {'probe_ms': 10**12}, {'probe_ms': '9'}):
            clock = {}
            body = json.dumps(dict(payload, **extra)).encode()
            with patch('watch_dog.runner.run_bounded', return_value=Outcome(0, body)):
                run_check(spec, timing=clock)
            self.assertEqual((clock['probe_ms'], clock['overhead_ms']), (None, None))

    def test_once_timing_flag_is_optional_and_journal_stays_v1(self):
        disk = self.write_cfg('[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=0\n')
        code, plain = self.invoke('once', '--config', str(disk), '--json')
        self.assertEqual((code, plain['kind']), (0, 'watch_dog.run'))
        self.assertNotIn('probe_ms', plain['results'][0])
        code, timed = self.invoke('once', '--config', str(disk), '--json', '--timing')
        item = timed['results'][0]
        self.assertEqual((code, item['check_id']), (0, 'disk'))
        self.assertEqual((item['probe_ms'], item['overhead_ms']), (None, None))
        self.assertIs(type(item['duration_ms']), int)
        health = self.write_cfg(HEALTH)
        _code, diagnosed = self.invoke('once', '--config', str(health), '--json', '--timing')
        row = diagnosed['results'][0]
        self.assertEqual(row['check_id'], 'health')
        self.assertIs(type(row['probe_ms']), int)
        self.assertGreaterEqual(row['overhead_ms'], 0)
        conn = sqlite3.connect(self.root / 'journal.sqlite3')
        try:
            cols = [info[1] for info in conn.execute('PRAGMA table_info(intervals)')]
        finally:
            conn.close()
        self.assertNotIn('probe_ms', cols)
        self.assertNotIn('overhead_ms', cols)
