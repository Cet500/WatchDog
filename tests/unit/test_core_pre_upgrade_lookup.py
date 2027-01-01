"""Old-schema active-range lookup: later foreign rows, legacy tails, bounded reads."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.model import stamp
from watch_dog.reader import _interval_in_active_range, connect_readonly, read_snapshot

BASE = datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
OLD_SQL = (
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
    " status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
    " last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER);"
    "CREATE INDEX check_definition ON intervals(check_id,definition_id,id);"
    "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
    "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
    " SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);"
)
COLS = ('id,check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms')
TAIL_SQL = (
    "SELECT 1 FROM intervals NOT INDEXED WHERE id>? AND check_id=? "
    "AND definition_id NOT GLOB 'legacy:*' LIMIT 1"
)


class OldSchemaActiveRangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'history.db'
        self.web = CheckSpec('web', 'disk', True, 5, None, 'def-a', {'path': '.'})
        self.rare = CheckSpec('rare', 'disk', True, 5, None, 'rare-a', {'path': '.'})

    def create(self, indexed=True):
        conn = sqlite3.connect(self.path)
        try:
            sql = OLD_SQL if indexed else OLD_SQL.replace(
                'CREATE INDEX check_definition ON intervals(check_id,definition_id,id);', '')
            conn.executescript(sql)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','demo')")
            conn.commit()
        finally:
            conn.close()

    def write(self, rows):
        moment = stamp(BASE)
        conn = sqlite3.connect(self.path)
        try:
            conn.executemany(
                f'INSERT INTO intervals({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)',
                [(ident, check_id, definition_id, 'ok', 'space_ok', 'row', moment, moment, 1, 1)
                 for ident, check_id, definition_id in rows])
            conn.commit()
        finally:
            conn.close()

    def fill(self, start, stop, check_id, definition_id):
        self.write((ident, check_id, definition_id) for ident in range(start, stop))

    def latest(self, check_id, definition_id):
        conn = connect_readonly(self.path)
        try:
            return dict(conn.execute(
                'SELECT * FROM wd_latest_v1 WHERE check_id=? AND definition_id=?',
                (check_id, definition_id)).fetchone())
        finally:
            conn.close()

    def owned(self, spec, item):
        conn = connect_readonly(self.path)
        try:
            return _interval_in_active_range(conn, None, spec, item)
        finally:
            conn.close()

    def snapshot_state(self, spec):
        snap = read_snapshot(Config('demo', self.path, 300, 600, (spec,)), BASE + timedelta(seconds=3))
        self.assertEqual(snap['journal_state'], 'ready')
        self.assertNotIn('active_checks', self.table_names())
        return snap['checks'][0]['observation_state']

    def table_names(self):
        conn = connect_readonly(self.path)
        try:
            return {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()

    def count_steps(self, runner, n=100):
        conn = connect_readonly(self.path)
        steps = {'n': 0}

        def handler():
            steps['n'] += 1
            return 0

        try:
            conn.set_progress_handler(handler, n)
            result = runner(conn)
            conn.set_progress_handler(None, n)
            return result, steps['n'] * n
        finally:
            conn.close()

    def test_last_probe_stays_current_until_later_foreign_definition(self):
        self.create()
        self.write([(1, 'web', 'def-a')])
        item = self.latest('web', 'def-a')
        self.assertTrue(self.owned(self.web, item))
        self.assertEqual(self.snapshot_state(self.web), 'fresh')
        self.write([(2, 'other', 'other-a'), (3, 'web', 'legacy:tail')])
        self.assertTrue(self.owned(self.web, item))
        self.assertEqual(self.snapshot_state(self.web), 'fresh')
        self.write([(4, 'web', 'def-b')])
        self.assertFalse(self.owned(self.web, item))
        self.assertEqual(self.snapshot_state(self.web), 'stale')

    def test_returning_definition_needs_its_own_later_probe(self):
        self.create()
        self.write([(1, 'web', 'def-a'), (2, 'web', 'def-b'), (3, 'web', 'def-a')])
        current = self.latest('web', 'def-a')
        previous = {'id': 1}
        self.assertTrue(self.owned(self.web, current))
        self.assertFalse(self.owned(self.web, previous))
        self.assertEqual(self.snapshot_state(self.web), 'fresh')

    def test_journal_without_lookup_index_keeps_same_ownership(self):
        self.create(indexed=False)
        self.write([(1, 'web', 'def-a'), (2, 'web', 'legacy:tail')])
        item = self.latest('web', 'def-a')
        self.assertTrue(self.owned(self.web, item))
        self.write([(3, 'web', 'def-b')])
        self.assertFalse(self.owned(self.web, item))
        self.assertEqual(self.snapshot_state(self.web), 'stale')

    def test_progress_handler_counters_for_three_shapes(self):
        report = {}

        self.create()
        self.write([(1, 'web', 'def-a')])
        item = self.latest('web', 'def-a')
        owned, steps = self.count_steps(lambda conn: _interval_in_active_range(conn, None, self.web, item))
        report['last_record'] = {'owned': owned, 'fn_steps': steps}
        self.path.unlink()

        self.create()
        self.write([(1, 'rare', 'rare-a')])
        self.fill(2, 50002, 'other', 'other-a')
        item = self.latest('rare', 'rare-a')
        owned, steps = self.count_steps(lambda conn: _interval_in_active_range(conn, None, self.rare, item))
        _, tail_steps = self.count_steps(lambda conn: conn.execute(TAIL_SQL, (item['id'], 'rare')).fetchone())
        report['rare_among_50k'] = {'owned': owned, 'fn_steps': steps, 'tail_sql_steps': tail_steps}
        self.assertEqual(self.snapshot_state(self.rare), 'fresh')
        self.path.unlink()

        self.create()
        rows = []
        ident = 1
        for version in range(12):
            rows.extend((row_id, 'web', f'def-old-{version:02d}') for row_id in range(ident, ident + 1500))
            ident += 1500
        rows.append((ident, 'web', 'def-a'))
        last_a = ident
        ident += 1
        rows.extend((row_id, 'web', 'legacy:tail') for row_id in range(ident, ident + 20000))
        self.write(rows)
        item = self.latest('web', 'def-a')
        owned, steps = self.count_steps(lambda conn: _interval_in_active_range(conn, None, self.web, item))
        _, tail_steps = self.count_steps(lambda conn: conn.execute(TAIL_SQL, (item['id'], 'web')).fetchone())
        report['version_a_legacy_and_old'] = {
            'last_a': last_a, 'owned': owned, 'fn_steps': steps, 'tail_sql_steps': tail_steps}
        self.assertEqual(self.snapshot_state(self.web), 'fresh')

        self.assertTrue(report['last_record']['owned'])
        # Compare work on the same SQLite engine. Opcode counts vary by version.
        for shape in ('rare_among_50k', 'version_a_legacy_and_old'):
            with self.subTest(shape=shape):
                row = report[shape]
                self.assertTrue(row['owned'])
                self.assertLess(row['fn_steps'], row['tail_sql_steps'])

    def test_rare_id_loses_ownership_after_later_foreign_definition(self):
        self.create()
        self.write([(1, 'rare', 'rare-a')])
        self.fill(2, 50002, 'other', 'other-a')
        self.write([(50002, 'rare', 'rare-b')])
        item = self.latest('rare', 'rare-a')
        self.assertFalse(self.owned(self.rare, item))
        self.assertEqual(self.snapshot_state(self.rare), 'stale')
