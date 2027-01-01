"""Public-ready bounds: once --timing, command JSON, compact, published active_checks."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json, sqlite3, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from watch_dog.bounded import Outcome
from watch_dog.cli import main
from watch_dog.config import load_config
from watch_dog.reader import compact_snapshot, read_snapshot
from watch_dog.runner import run_check

SECRET = 'password=s3cret-token host=db.internal'
HEALTH = ('[[checks]]\nid="health"\nkind="datasaver"\npath="missing.json"\n'
          'project_id="site"\ninstance_id="backup"\n')
ITEM = {'check_id', 'definition_id', 'observation_state', 'status', 'last_checked_at'}
HIDDEN = (SECRET, 's3cret-token', 'db.internal', '"detail"', '"reason_code"', '"duration_ms"',
          '"probe_ms"', '"overhead_ms"', '"last_result"', 'journal.sqlite3', 'missing.json')


class TimingContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def write_cfg(self, body, name='watch-dog.toml'):
        path = self.root / name
        path.write_text('project_id="timing-test"\njournal_path="journal.sqlite3"\n'
                        'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n' + body, encoding='utf-8')
        return path

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        self.assertNotIn('Traceback', err.getvalue()); return code, out.getvalue()

    def sql(self, query):
        conn = sqlite3.connect(self.root / 'journal.sqlite3')
        try: return conn.execute(query).fetchall()
        finally: conn.close()

    def test_command_json_cannot_replace_measured_duration_or_timing(self):
        script = self.root / 'adapter.py'
        script.write_text('print(\'{"kind":"watch_dog.probe","version":1,"status":"ok","reason_code":"up",'
                          '"detail":"' + SECRET + '","duration_ms":999999,"probe_ms":1,"overhead_ms":0}\')\n', encoding='utf-8')
        path = self.write_cfg('[[checks]]\nid="adapter"\nkind="command"\n'
                              f'argv={json.dumps([sys.executable, "-B", str(script)])}\ncwd={json.dumps(str(self.root))}\n')
        code, text = self.invoke('once', '--config', str(path), '--json', '--timing')
        item = json.loads(text)['results'][0]
        self.assertEqual((code, item['status'], item['probe_ms'], item['overhead_ms']), (0, 'ok', None, None))
        self.assertIs(type(item['duration_ms']), int); self.assertNotEqual(item['duration_ms'], 999999)
        self.assertEqual(self.sql('SELECT duration_ms FROM intervals')[0][0], item['duration_ms'])

    def test_internal_probe_ms_cannot_exceed_duration_ms(self):
        spec = load_config(self.write_cfg(HEALTH)).checks[0]
        payload = {'kind': 'watch_dog.probe', 'version': 1, 'status': 'unknown', 'reason_code': 'export_missing', 'detail': 'gone'}
        def timed(probe_ms):
            ticks, clock = iter((1000.0, 1000.04)), {}
            body = json.dumps(payload if probe_ms is None else dict(payload, probe_ms=probe_ms)).encode()
            with patch('watch_dog.runner.time.monotonic', side_effect=lambda: next(ticks)), patch(
                    'watch_dog.runner.run_bounded', return_value=Outcome(0, body)):
                return run_check(spec, timing=clock)[1], clock
        duration, _clock = timed(None)
        equal, accepted = timed(duration)
        self.assertEqual((equal, accepted['probe_ms'], accepted['overhead_ms']), (duration, duration, 0))
        for raw in (duration + 1, float(duration), True, '9'):
            self.assertEqual(timed(raw)[1], {'probe_ms': None, 'overhead_ms': None})

    def test_once_timing_compact_and_published_active_checks(self):
        path = self.write_cfg(HEALTH + '\n[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=0\n')
        cfg = load_config(path, require_runtime=False)
        by_id = {item['check_id']: item for item in json.loads(self.invoke('once', '--config', str(path), '--json', '--timing')[1])['results']}
        self.assertLessEqual(by_id['health']['probe_ms'], by_id['health']['duration_ms'])
        self.assertEqual(by_id['health']['overhead_ms'], by_id['health']['duration_ms'] - by_id['health']['probe_ms'])
        self.assertEqual((by_id['disk']['probe_ms'], by_id['disk']['overhead_ms']), (None, None))
        published = dict(self.sql('SELECT check_id, definition_id FROM active_checks'))
        self.assertEqual(published, {spec.id: spec.definition_id for spec in cfg.checks})
        snap, compact = read_snapshot(cfg), compact_snapshot(cfg)
        self.assertEqual([c['check_id'] for c in json.loads(self.invoke('status', '--config', str(path), '--json')[1])['checks']], [c['check_id'] for c in snap['checks']])
        cli = json.loads(self.invoke('status', '--config', str(path), '--compact')[1])
        self.assertEqual((cli['kind'], cli['checks']), (compact['kind'], compact['checks']))
        blob = json.dumps(compact) + json.dumps(cli)
        self.assertTrue(all(set(item) == ITEM and item['definition_id'] == published[item['check_id']] for item in compact['checks']))
        self.assertTrue(all(marker not in blob for marker in HIDDEN))
        cfg_b = load_config(self.write_cfg(HEALTH + '\n[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=40\n', 'b.toml'), require_runtime=False)
        disk = next(item for item in read_snapshot(cfg_b)['checks'] if item['check_id'] == 'disk')
        self.assertEqual((disk['observation_state'], disk['last_result']), ('missing', None))
        self.assertIsNone(next(item['status'] for item in compact_snapshot(cfg_b)['checks'] if item['check_id'] == 'disk'))
        self.assertEqual(dict(self.sql('SELECT check_id, definition_id FROM active_checks')), published)
        self.assertEqual(self.invoke('once', '--config', str(self.root / 'b.toml'), '--json')[0], 0)
        self.assertEqual({row[0] for row in self.sql('SELECT definition_id FROM wd_active_latest_v1')}, {spec.definition_id for spec in cfg_b.checks})
