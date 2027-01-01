"""Old schema: >64 definitions survive first publication; blob stays unreadable."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import stamp
from watch_dog.reader import connect_readonly, read_history, read_snapshot
BASE, LIVE = datetime(2026, 11, 12, 10, tzinfo=timezone.utc), 'now-live'
NOW = BASE + timedelta(seconds=8)
OLD = (
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
    " status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
    " last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER);"
    "CREATE INDEX check_definition ON intervals(check_id,definition_id,id);"
    "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
    "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
    " SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);")
COLS = 'id,check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms'
PAST = [f'0-{n:02d}' for n in range(64)]

class ManyDefinitionsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.spec = Path(tmp.name), CheckSpec('web', 'disk', True, 5, None, LIVE, {'path': '.'})

    def journal(self, name, definitions):
        path, moment, conn = self.root / name, stamp(BASE), sqlite3.connect(self.root / name)
        try:
            conn.executescript(OLD)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','demo')")
            conn.executemany(f'INSERT INTO intervals({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)',
                             [(i, 'web', d, 'ok', 'space_ok', 'row', moment, moment, 1, 1)
                              for i, d in enumerate(definitions, 1)])
            conn.commit()
        finally:
            conn.close()
        return path

    def cfg(self, path):
        return Config('demo', path, 300, 600, (self.spec,))

    def snap(self, path):
        item = read_snapshot(self.cfg(path), NOW)
        row = item['checks'][0]
        last = None if row['last_result'] is None else row['last_result']['id']
        return item['journal_state'], row['observation_state'], last

    def rows(self, path, sql):
        conn = connect_readonly(path)
        try:
            return [dict(row) for row in conn.execute(sql)]
        finally:
            conn.close()

    def history_ids(self, path):
        return [row['id'] for row in read_history(path, limit=1000)['intervals']]

    def publish(self, path):
        Journal(self.cfg(path)).close()

    def test_first_publish_keeps_history_after_more_than_64_definitions(self):
        path = self.journal('keep.db', PAST + [LIVE])
        self.assertGreater(len({*PAST, LIVE}), 64)
        self.assertNotIn('active_checks', {row['name'] for row in self.rows(path, 'SELECT name FROM sqlite_master')})
        self.assertEqual(self.snap(path), ('ready', 'fresh', 65))
        before = self.history_ids(path)
        self.publish(path)
        self.assertEqual(self.rows(path, "SELECT definition_id, after_id FROM active_checks WHERE check_id='web'"),
                         [{'definition_id': LIVE, 'after_id': 0}])
        self.assertEqual((self.snap(path), self.history_ids(path)), (('ready', 'fresh', 65), before))

    def test_sixty_fifth_legacy_abc_stays_fresh_through_first_publish(self):
        path = self.journal('legacy.db', PAST[:63] + [LIVE, 'legacy:abc'])
        ids = [row['definition_id'] for row in self.rows(path, 'SELECT definition_id FROM intervals ORDER BY id')]
        self.assertEqual((ids[64], len(set(ids)), self.snap(path)), ('legacy:abc', 65, ('ready', 'fresh', 64)))
        before = self.history_ids(path)
        self.publish(path)
        self.assertEqual(self.rows(path, "SELECT after_id FROM active_checks WHERE check_id='web'"), [{'after_id': 0}])
        self.assertEqual((self.snap(path), self.history_ids(path)), (('ready', 'fresh', 64), before))

    def test_foreign_definition_beyond_64_is_not_false_green(self):
        path = self.journal('foreign.db', PAST + [LIVE, 'zzz-next'])
        self.assertEqual(self.snap(path)[:2], ('ready', 'stale'))
        before = self.history_ids(path)
        self.publish(path)
        self.assertGreater(self.rows(path, "SELECT after_id FROM active_checks WHERE check_id='web'")[0]['after_id'], 0)
        self.assertEqual((self.snap(path)[:2], self.history_ids(path)), (('ready', 'stale'), before))

    def test_blob_definition_id_is_not_treated_as_fresh(self):
        path, moment = self.journal('blob.db', PAST + [LIVE]), stamp(BASE)
        conn = sqlite3.connect(path)
        try:
            conn.execute(f'INSERT INTO intervals({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (66, 'web', b'\x00\xff', 'ok', 'space_ok', 'blob', moment, moment, 1, 1))
            conn.commit()
            self.assertEqual(conn.execute("SELECT typeof(definition_id) FROM intervals WHERE id=66").fetchone()[0], 'blob')
        finally:
            conn.close()
        self.assertEqual(self.snap(path)[0], 'ready')
        self.assertNotEqual(self.snap(path)[1], 'fresh')
        self.assertEqual(self.history_ids(path), [66, 65, *range(64, 0, -1)])
