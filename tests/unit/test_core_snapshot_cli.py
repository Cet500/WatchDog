"""External-user E2E of current Core ids, definitions, adapter age, and compact."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import json
import sqlite3
import sys
import tempfile
import unittest

from watch_dog.cli import main
from watch_dog.config import load_config

SECRET = 'password=s3cret-token host=db.internal'
IDS = tuple(f'c{n:02d}' for n in range(11))


class CoreSnapshotCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db = self.root / 'history.sqlite3'

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        self.assertNotIn('Traceback', err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def write(self, name, body):
        path = self.root / name
        path.write_text(
            'project_id="example-site"\njournal_path="history.sqlite3"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n' + body,
            encoding='utf-8')
        return path, load_config(path, require_runtime=False)

    def disks(self, pct):
        return ''.join(
            f'\n[[checks]]\nid="{cid}"\nkind="disk"\npath="."\nmin_free_pct={pct}\n'
            for cid in IDS)

    def sql(self, query):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(query).fetchall()
        finally:
            conn.close()

    def test_cli_ids_update_missing_slices_and_aba(self):
        path_a, cfg_a = self.write('a.toml', self.disks(1))
        self.assertEqual(self.invoke('once', '--config', str(path_a), '--json')[0], 0)
        code, text, err = self.invoke('status', '--config', str(path_a), '--json')
        self.assertEqual(code, 0, err)
        snap = json.loads(text)
        defs_a = {spec.id: spec.definition_id for spec in cfg_a.checks}
        self.assertEqual(snap['kind'], 'watch_dog.snapshot')
        self.assertEqual([item['check_id'] for item in snap['checks']], list(IDS))
        for item in snap['checks']:
            self.assertEqual(item['observation_state'], 'fresh')
            self.assertEqual(item['last_result']['definition_id'], defs_a[item['check_id']])
        compact = json.loads(self.invoke('status', '--config', str(path_a), '--compact')[1])
        self.assertEqual(compact['kind'], 'watch_dog.compact')
        self.assertEqual([item['definition_id'] for item in compact['checks']], [defs_a[i] for i in IDS])

        path_b, cfg_b = self.write('b.toml', self.disks(40))
        defs_b = {spec.id: spec.definition_id for spec in cfg_b.checks}
        self.assertTrue(all(defs_a[i] != defs_b[i] for i in IDS))
        missing = json.loads(self.invoke('status', '--config', str(path_b), '--json')[1])
        self.assertTrue(all(item['observation_state'] == 'missing' and item['last_result'] is None
                            for item in missing['checks']))
        pending = json.loads(self.invoke('status', '--config', str(path_b), '--compact')[1])
        self.assertEqual([item['definition_id'] for item in pending['checks']], [defs_b[i] for i in IDS])
        self.assertTrue(all(item['status'] is None for item in pending['checks']))

        self.assertEqual(self.invoke('once', '--config', str(path_b), '--json')[0], 0)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM wd_latest_v1')[0][0], 22)
        active = self.sql('SELECT definition_id FROM wd_active_latest_v1')
        self.assertEqual(len(active), 11)
        self.assertEqual({row[0] for row in active}, set(defs_b.values()))
        updated = json.loads(self.invoke('status', '--config', str(path_b), '--json')[1])
        self.assertTrue(all(item['last_result']['definition_id'] == defs_b[item['check_id']]
                            for item in updated['checks']))

        path_back, cfg_back = self.write('a2.toml', self.disks(1))
        self.assertEqual({spec.id: spec.definition_id for spec in cfg_back.checks}, defs_a)
        back = json.loads(self.invoke('status', '--config', str(path_back), '--json')[1])
        short = json.loads(self.invoke('status', '--config', str(path_back), '--compact')[1])
        for item, row in zip(back['checks'], short['checks']):
            last = item['last_result']
            green = item['observation_state'] == 'fresh' and last and last['status'] == 'ok'
            self.assertFalse(green)
            self.assertIn(item['observation_state'], ('stale', 'missing'))
            self.assertIsNone(row['status'])
        self.assertEqual(self.invoke('once', '--config', str(path_back), '--json')[0], 0)
        restored = json.loads(self.invoke('status', '--config', str(path_back), '--json')[1])
        self.assertTrue(all(item['observation_state'] == 'fresh' for item in restored['checks']))

    def test_command_adapter_max_age_and_compact_hides_secrets(self):
        source, adapter = self.root / 'status.json', self.root / 'adapter.py'
        adapter.write_text(
            'import json,sys\nfrom pathlib import Path\n'
            'data=json.loads(Path(sys.argv[1]).read_text())\n'
            'print(json.dumps({"kind":"watch_dog.probe","version":1,"status":data["status"],'
            '"reason_code":"source_ready","detail":data["detail"],"observed_at":data["observed_at"]}))\n',
            encoding='utf-8')
        path, cfg = self.write(
            'cmd.toml',
            '\n[[checks]]\nid="ext"\nkind="command"\n'
            f'argv={json.dumps([sys.executable, "-B", str(adapter), str(source)])}\n'
            'cwd="."\nmax_age_seconds=30\n')
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0)
        source.write_text(json.dumps({
            'status': 'ok', 'observed_at': old.isoformat().replace('+00:00', 'Z'), 'detail': SECRET,
        }), encoding='utf-8')
        self.assertEqual(self.invoke('once', '--config', str(path), '--json')[0], 0)
        stale = json.loads(self.invoke('status', '--config', str(path), '--json')[1])
        last = stale['checks'][0]['last_result']
        self.assertEqual((last['status'], last['reason_code']), ('fail', 'result_stale'))
        compact_text = self.invoke('status', '--config', str(path), '--compact')[1]
        self.assertEqual(json.loads(compact_text)['checks'][0]['status'], 'fail')
        self.assertEqual(json.loads(compact_text)['checks'][0]['definition_id'], cfg.checks[0].definition_id)
        for marker in (SECRET, 's3cret-token', 'db.internal', '"detail"', '"reason_code"'):
            self.assertNotIn(marker, compact_text)

        fresh = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        source.write_text(json.dumps({'status': 'ok', 'observed_at': fresh, 'detail': SECRET}), encoding='utf-8')
        self.assertEqual(self.invoke('once', '--config', str(path), '--json')[0], 0)
        recovered = json.loads(self.invoke('status', '--config', str(path), '--json')[1])
        self.assertEqual(recovered['checks'][0]['observation_state'], 'fresh')
        self.assertEqual(recovered['checks'][0]['last_result']['status'], 'ok')
        self.assertIn(SECRET, recovered['checks'][0]['last_result']['detail'])
        compact_ok = self.invoke('status', '--config', str(path), '--compact')[1]
        self.assertEqual(json.loads(compact_ok)['checks'][0]['status'], 'ok')
        self.assertNotIn(SECRET, compact_ok)
        self.assertNotIn('"detail"', compact_ok)


if __name__ == '__main__':
    unittest.main()
