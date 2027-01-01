"""Unpublished empty active_checks must not look like a published empty collector."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3, tempfile, unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import connect_readonly, read_snapshot

BASE = datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
OK, FAIL = ProbeResult('ok', 'space_ok', 'live-a'), ProbeResult('fail', 'disk_full', 'live-b')
V5 = (
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
    " status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
    " last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER, duration_min_ms INTEGER,"
    " duration_max_ms INTEGER, duration_sum_ms INTEGER, duration_min_at TEXT, duration_max_at TEXT,"
    " max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL);"
    "CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,"
    " PRIMARY KEY(source_id,row_id));"
    "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
    "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
    " SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);"
)
COLS = ('id,check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,'
        'duration_ms,duration_min_ms,duration_max_ms,duration_sum_ms,duration_min_at,duration_max_at,'
        'max_gap_ms,clock_reversed,schedule_interval_seconds')
ACTIVE_DDL = (
    'CREATE TABLE active_checks(check_id TEXT PRIMARY KEY, definition_id TEXT NOT NULL, '
    'after_id INTEGER NOT NULL DEFAULT 0)'
)


class UnpublishedActiveSetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root, self.path = Path(tmp.name), Path(tmp.name) / 'history.db'
        self.a = CheckSpec('web', 'disk', True, 5, None, 'def-a', {'path': '.'})
        self.b = CheckSpec('web', 'disk', True, 5, None, 'def-b', {'path': '.'})
        self.cfg = Config('demo', self.path, 300, 600, (self.a,))

    def rows(self, sql):
        conn = connect_readonly(self.path)
        try:
            return [dict(row) for row in conn.execute(sql)]
        finally:
            conn.close()

    def names(self):
        return {row['name'] for row in self.rows("SELECT name FROM sqlite_master WHERE type='table'")}

    def marker(self):
        return self.rows("SELECT value FROM metadata WHERE key='active_registry'")

    def item(self, now, spec=None):
        cfg = self.cfg if spec is None else Config('demo', self.path, 300, 600, (spec,))
        return read_snapshot(cfg, now)['checks'][0]

    def insert_old(self, ident, definition_id, result, at, create=False):
        moment = stamp(at)
        conn = sqlite3.connect(self.path)
        try:
            if create:
                conn.executescript(V5)
                conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','demo')")
            conn.execute(
                f'INSERT INTO intervals({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (ident, 'web', definition_id, result.status, result.reason_code, result.detail,
                 moment, moment, 1, 1, 1, 1, 1, moment, moment, None, 1, 300))
            conn.commit()
        finally:
            conn.close()

    def exec_sql(self, sql):
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(sql)
            conn.commit()
        finally:
            conn.close()

    def write_legacy(self):
        source, conn = self.root / 'legacy.db', sqlite3.connect(self.root / 'legacy.db')
        try:
            conn.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)')
            conn.execute("INSERT INTO service_checks VALUES (1,'mysql',1,'up','2026-11-12T10:00:04+00:00')")
            conn.commit()
        finally:
            conn.close()
        return source

    def test_legacy_import_after_green_v5_keeps_fresh_until_publish(self):
        self.insert_old(1, 'def-a', OK, BASE, create=True)
        self.assertNotIn('active_checks', self.names())
        before = self.path.read_bytes()
        green = self.item(BASE + timedelta(seconds=3))
        self.assertEqual((green['observation_state'], green['last_result']['detail']), ('fresh', 'live-a'))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(import_legacy(self.write_legacy(), self.path, project_id='demo', source_id='legacy-src')['imported'], 1)
        self.assertIn('active_checks', self.names())
        self.assertEqual(self.rows('SELECT check_id FROM active_checks'), [])
        self.assertEqual(self.marker(), [])
        kept = self.path.read_bytes()
        after = self.item(BASE + timedelta(seconds=5))
        self.assertEqual((after['observation_state'], after['last_result']['detail'], after['last_result']['id']),
                         ('fresh', 'live-a', 1))
        self.assertEqual(self.path.read_bytes(), kept)
        Journal(self.cfg).close()
        self.assertEqual(self.marker(), [{'value': '1'}])
        published = self.item(BASE + timedelta(seconds=6))
        self.assertEqual((published['observation_state'], published['last_result']['id']), ('fresh', 1))

    def test_ddl_window_legacy_tail_and_ab_before_first_publish(self):
        self.insert_old(1, 'def-a', OK, BASE, create=True)
        self.exec_sql(ACTIVE_DDL)
        self.assertEqual(self.rows('SELECT check_id FROM active_checks'), [])
        self.assertEqual(self.marker(), [])
        window = self.item(BASE + timedelta(seconds=3))
        self.assertEqual((window['observation_state'], window['last_result']['id']), ('fresh', 1))
        self.insert_old(2, 'legacy:tail', ProbeResult('ok', 'legacy_ok', 'tail-a'), BASE + timedelta(seconds=4))
        tail = self.item(BASE + timedelta(seconds=5))
        self.assertEqual((tail['observation_state'], tail['last_result']['detail']), ('fresh', 'live-a'))
        self.insert_old(3, 'def-b', FAIL, BASE + timedelta(seconds=6))
        switched = self.item(BASE + timedelta(seconds=7))
        self.assertEqual((switched['last_result']['detail'], switched['observation_state']), ('live-a', 'stale'))
        self.assertEqual(self.item(BASE + timedelta(seconds=7), self.b)['observation_state'], 'fresh')

    def test_published_empty_collector_hides_previous_fresh_row(self):
        journal = Journal(self.cfg)
        kept = journal.record(self.a, OK, BASE, 1)
        journal.close()
        self.assertEqual(self.item(BASE + timedelta(seconds=2))['observation_state'], 'fresh')
        Journal(Config('demo', self.path, 300, 600, ())).close()
        self.assertEqual(self.rows('SELECT check_id FROM active_checks'), [])
        self.assertEqual(self.marker(), [{'value': '1'}])
        hidden = self.item(BASE + timedelta(seconds=4))
        self.assertEqual((hidden['last_result']['id'], hidden['observation_state']), (kept, 'stale'))
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1'), [])


if __name__ == '__main__':
    unittest.main()
