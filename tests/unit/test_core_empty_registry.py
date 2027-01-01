"""Empty first publication must mark the registry; a later return waits for a probe."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3, tempfile, unittest
from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import connect_readonly, read_snapshot
BASE, OK = datetime(2026, 11, 12, 10, tzinfo=timezone.utc), ProbeResult('ok', 'space_ok', 'old-ok')
V5 = ("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
      "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
      " status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
      " last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER, duration_min_ms INTEGER,"
      " duration_max_ms INTEGER, duration_sum_ms INTEGER, duration_min_at TEXT, duration_max_at TEXT,"
      " max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL);"
      "CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,"
      " PRIMARY KEY(source_id,row_id)); CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
      "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
      " SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);")

class EmptyStartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root, self.path = Path(tmp.name), Path(tmp.name) / 'history.db'
        self.web = CheckSpec('web', 'disk', True, 5, None, 'def-a', {'path': '.'})

    def cfg(self, checks, path=None):
        return Config('demo', path or self.path, 300, 600, tuple(checks))

    def rows(self, sql, path=None):
        conn = connect_readonly(path or self.path)
        try: return [dict(row) for row in conn.execute(sql)]
        finally: conn.close()

    def state(self, now, path=None):
        return {row['check_id']: row for row in read_snapshot(self.cfg([self.web], path), now)['checks']}['web']['observation_state']

    def mark(self, path=None):
        return self.rows("SELECT value FROM metadata WHERE key='active_registry'", path)

    def write_v5_ok(self):
        moment, conn = stamp(BASE), sqlite3.connect(self.path)
        try:
            conn.executescript(V5)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','demo')")
            conn.execute('INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,'
                         'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (1,?,?,?,?,?,?,?,?,?)',
                         ('web', 'def-a', OK.status, OK.reason_code, OK.detail, moment, moment, 1, 1))
            conn.commit()
        finally: conn.close()

    def test_v5_empty_publish_then_old_return_is_not_fresh(self):
        self.write_v5_ok()
        self.assertEqual(self.state(BASE + timedelta(seconds=2)), 'fresh')
        Journal(self.cfg([])).close()
        self.assertEqual((self.mark(), self.rows('SELECT * FROM active_checks')), ([{'value': '1'}], []))
        Journal(self.cfg([self.web])).close()
        self.assertNotEqual(self.state(BASE + timedelta(seconds=3)), 'fresh')
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1'), [])

    def test_import_legacy_does_not_publish_until_direct_empty(self):
        source, imported = self.root / 'legacy.db', self.root / 'imported.db'
        conn = sqlite3.connect(source)
        try:
            conn.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)')
            conn.execute("INSERT INTO service_checks VALUES (1,'web',1,'up','2026-11-12T10:00:00+00:00')"); conn.commit()
        finally: conn.close()
        self.assertEqual(import_legacy(source, imported, project_id='demo', source_id='legacy-src')['imported'], 1)
        self.web = CheckSpec('web', 'disk', True, 5, None, self.rows('SELECT definition_id FROM intervals', imported)[0]['definition_id'], {'path': '.'})
        self.assertEqual(self.mark(imported), [])
        Journal(self.cfg([], imported), publish_active=False).close()
        self.assertEqual(self.mark(imported), [])
        Journal(self.cfg([], imported)).close()
        self.assertEqual(self.mark(imported), [{'value': '1'}])
        Journal(self.cfg([self.web], imported)).close()
        self.assertNotEqual(self.state(BASE + timedelta(seconds=3), imported), 'fresh')

    def test_unchanged_nonempty_restart_does_not_rewrite_active_set(self):
        journal = Journal(self.cfg([self.web])); journal.record(self.web, OK, BASE, 1); journal.close()
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript('CREATE TABLE active_writes(n INTEGER);'
                               'CREATE TRIGGER ai AFTER INSERT ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
                               'CREATE TRIGGER au AFTER UPDATE ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
                               'CREATE TRIGGER ad AFTER DELETE ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;')
            conn.commit()
        finally: conn.close()
        Journal(self.cfg([self.web])).close()
        self.assertEqual((self.rows('SELECT COUNT(*) AS n FROM active_writes')[0]['n'], self.state(BASE + timedelta(seconds=2))), (0, 'fresh'))
