"""Old v5 journal: first publication, last definition match, and legacy tail."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3, tempfile, unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import connect_readonly, read_snapshot

BASE = datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
OK, FAIL = ProbeResult('ok', 'space_ok', 'old-a'), ProbeResult('fail', 'disk_full', 'old-b')
WARN, BACK = ProbeResult('warn', 'low_space', 'new-a'), ProbeResult('ok', 'space_ok', 'back-a')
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


class ActiveUpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root, self.path = Path(tmp.name), Path(tmp.name) / 'history.db'
        self.a = CheckSpec('web', 'disk', True, 5, None, 'def-a', {'path': '.'})
        self.checks = (self.a, CheckSpec('idle', 'disk', True, 5, None, 'idle-a', {'path': '.'}))

    def rows(self, sql):
        conn = connect_readonly(self.path)
        try:
            return [dict(row) for row in conn.execute(sql)]
        finally:
            conn.close()

    def item(self, now, check_id='web'):
        snap = read_snapshot(Config('demo', self.path, 300, 600, self.checks), now)
        return {row['check_id']: row for row in snap['checks']}[check_id]

    def kept(self):
        return self.rows('SELECT id,definition_id,status,detail,last_checked_at FROM intervals ORDER BY id')

    def open_journal(self):
        journal = Journal(Config('demo', self.path, 300, 600, self.checks)); self.addCleanup(journal.close)
        return journal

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

    def write_legacy(self):
        source, conn = self.root / 'legacy.db', sqlite3.connect(self.root / 'legacy.db')
        try:
            conn.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)')
            conn.execute("INSERT INTO service_checks VALUES (1,'web',1,'up','2026-11-12T10:00:04+00:00')")
            conn.commit()
        finally:
            conn.close()
        return source

    def test_old_other_last_then_new_writer_and_legacy_import(self):
        self.insert_old(1, 'def-a', OK, BASE, create=True)
        self.insert_old(2, 'def-b', FAIL, BASE - timedelta(hours=2))
        self.assertNotIn('active_checks', {row['name'] for row in self.rows('SELECT name FROM sqlite_master')})
        before = self.kept()
        stale = self.item(BASE + timedelta(seconds=3))
        self.assertEqual((stale['last_result']['detail'], stale['observation_state']), ('old-a', 'stale'))
        self.assertEqual(self.item(BASE + timedelta(seconds=3), 'idle')['observation_state'], 'missing')
        self.assertEqual(self.kept(), before)
        self.assertEqual((self.item(BASE + timedelta(seconds=4))['observation_state'], self.kept()), ('stale', before))
        journal = self.open_journal()
        self.assertEqual(self.rows("SELECT definition_id, after_id FROM active_checks WHERE check_id='web'"),
                         [{'definition_id': 'def-a', 'after_id': 2}])
        self.assertEqual(self.item(BASE + timedelta(seconds=5))['observation_state'], 'stale')
        new_id = journal.record(self.a, WARN, BASE + timedelta(seconds=8), 1); journal.close()
        fresh = self.item(BASE + timedelta(seconds=9))
        self.assertEqual((fresh['observation_state'], fresh['last_result']['id']), ('fresh', new_id))
        self.insert_old(new_id + 1, 'def-b', FAIL, BASE - timedelta(hours=3))
        hidden = self.item(BASE + timedelta(seconds=10))
        self.assertEqual((hidden['last_result']['detail'], hidden['observation_state']), ('new-a', 'stale'))
        self.assertEqual(self.rows("SELECT * FROM wd_active_latest_v1 WHERE check_id='web'"), [])
        journal = self.open_journal()
        back_id = journal.record(self.a, BACK, BASE + timedelta(seconds=12), 1); journal.close()
        current = self.item(BASE + timedelta(seconds=13))
        self.assertEqual((current['observation_state'], current['last_result']['id']), ('fresh', back_id))
        published = self.rows('SELECT check_id, definition_id, after_id FROM active_checks')
        self.assertEqual(import_legacy(self.write_legacy(), self.path, project_id='demo', source_id='legacy-src')['imported'], 1)
        self.assertEqual(self.rows('SELECT check_id, definition_id, after_id FROM active_checks'), published)
        after = self.item(BASE + timedelta(seconds=14))
        self.assertEqual((after['observation_state'], after['last_result']['id'], self.kept()[:2]), ('fresh', back_id, before))

    def test_old_matching_last_and_legacy_tail_before_upgrade(self):
        self.insert_old(1, 'def-a', OK, BASE, create=True)
        self.insert_old(2, 'def-b', FAIL, BASE - timedelta(hours=1))
        self.insert_old(3, 'def-a', BACK, BASE + timedelta(seconds=2))
        before = self.kept()
        matched = self.item(BASE + timedelta(seconds=4))
        self.assertEqual((matched['last_result']['detail'], matched['observation_state']), ('back-a', 'fresh'))
        self.assertEqual(self.item(BASE + timedelta(seconds=4), 'idle')['observation_state'], 'missing')
        self.assertEqual(self.kept(), before)
        self.insert_old(4, 'legacy:tail', ProbeResult('ok', 'legacy_ok', 'tail-a'), BASE + timedelta(seconds=5))
        self.assertNotIn('active_checks', {row['name'] for row in self.rows('SELECT name FROM sqlite_master')})
        tail = self.item(BASE + timedelta(seconds=6))
        self.assertEqual((tail['last_result']['detail'], tail['observation_state'], self.kept()[:3]), ('back-a', 'fresh', before))
        self.open_journal().close()
        self.assertEqual(self.rows("SELECT definition_id, after_id FROM active_checks WHERE check_id='web'"),
                         [{'definition_id': 'def-a', 'after_id': 0}])
        upgraded = self.item(BASE + timedelta(seconds=7))
        self.assertEqual((upgraded['observation_state'], upgraded['last_result']['id'], self.kept()[:3]), ('fresh', 3, before))
        self.assertEqual((self.item(BASE + timedelta(seconds=8))['observation_state'], self.kept()[:3]), ('fresh', before))

if __name__ == '__main__':
    unittest.main()
