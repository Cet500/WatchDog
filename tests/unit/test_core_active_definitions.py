"""Active-set regressions on real SQLite: current config, leave/return, old readers."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal, JournalError
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import connect_readonly, read_history, read_snapshot

UTC = timezone.utc
BASE = datetime(2026, 11, 12, 10, tzinfo=UTC)
OK, FAIL = ProbeResult('ok', 'space_ok', 'first-a'), ProbeResult('fail', 'disk_full', 'mid-b')
WARN, OFF = ProbeResult('warn', 'low_space', 'second-a'), ProbeResult('disabled', 'config_disabled', '')
OLD_SQL = (
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL, status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER);"
    "CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL, PRIMARY KEY(source_id,row_id));"
    "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
    "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);"
)


def spec(name, definition, enabled=True):
    return CheckSpec(name, 'disk', enabled, 5, None, definition, {'path': '.'})


def cfg(path, checks):
    return Config('demo', path, 300, 600, tuple(checks))


def write_legacy(path, service_id, ok):
    conn = sqlite3.connect(path)
    try:
        conn.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)')
        conn.execute('INSERT INTO service_checks VALUES (1,?,?,?,?)', (service_id, ok, 'up' if ok else 'down', '2026-11-12T10:00:00+00:00'))
        conn.commit()
    finally:
        conn.close()


class ActiveContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'history.db'

    def open_journal(self, checks, path=None):
        journal = Journal(cfg(path or self.path, checks))
        self.addCleanup(journal.close)
        return journal

    def run_checks(self, checks, at, result=OK, path=None):
        journal = self.open_journal(checks, path)
        for item in checks:
            payload = OFF if not item.enabled else result
            journal.record(item, payload, at, None if payload.status == 'disabled' else 1)
        journal.close()

    def rows(self, sql, params=(), path=None):
        conn = connect_readonly(path or self.path)
        try:
            return [dict(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def item(self, checks, now, check_id, path=None):
        snapshot = read_snapshot(cfg(path or self.path, checks), now)
        found = {row['check_id']: row for row in snapshot['checks']}
        return snapshot, found.get(check_id)

    def exec_sql(self, sql, path=None):
        conn = sqlite3.connect(path or self.path)
        try:
            conn.executescript(sql)
            conn.commit()
        finally:
            conn.close()

    def test_eleven_definition_changes_leave_latest_22_and_active_11(self):
        first = [spec(f'c{n}', f'a{n}') for n in range(11)]
        second = [spec(f'c{n}', f'b{n}') for n in range(11)]
        self.run_checks(first, BASE)
        self.run_checks(second, BASE + timedelta(seconds=30), FAIL)
        self.assertEqual(len(self.rows('SELECT check_id FROM wd_latest_v1')), 22)
        self.assertEqual({row['check_id']: row['definition_id'] for row in self.rows(
            'SELECT check_id, definition_id FROM wd_active_latest_v1')}, {f'c{n}': f'b{n}' for n in range(11)})
        self.assertEqual(len(read_history(self.path, limit=100)['intervals']), 22)
        snapshot, item = self.item(second, BASE + timedelta(seconds=31), 'c0')
        self.assertEqual((len(snapshot['checks']), item['observation_state'], item['last_result']['definition_id']),
                         (11, 'fresh', 'b0'))

    def test_disabled_stays_published_and_reenable_is_not_fresh(self):
        live, off = spec('live', 'live-def'), spec('off', 'off-def', enabled=False)
        self.run_checks([live, off], BASE)
        self.assertEqual({row['check_id']: row['status'] for row in self.rows(
            'SELECT check_id, status FROM wd_active_latest_v1')}, {'live': 'ok', 'off': 'disabled'})
        enabled, disabled, path = spec('web', 'on-def'), spec('web', 'off-web', False), self.root / 't.db'
        journal = self.open_journal([enabled], path=path)
        journal.record(enabled, OK, BASE, 1)
        journal.close()
        journal = self.open_journal([disabled], path=path)
        self.assertEqual(self.item([disabled], BASE + timedelta(seconds=2), 'web', path)[1]['observation_state'], 'missing')
        journal.record(disabled, OFF, BASE + timedelta(seconds=5), None)
        journal.close()
        self.open_journal([enabled], path=path).close()
        restored = self.item([enabled], BASE + timedelta(seconds=8), 'web', path)[1]
        self.assertEqual((restored['last_result']['status'], restored['observation_state']), ('ok', 'stale'))
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1', path=path), [])
        self.assertEqual({(row['definition_id'], row['status']) for row in read_history(path)['intervals']},
                         {('on-def', 'ok'), ('off-web', 'disabled')})

    def test_deleted_id_keeps_history_and_return_waits_for_probe(self):
        keep, gone = spec('keep', 'keep-def'), spec('gone', 'gone-def')
        self.run_checks([keep, gone], BASE)
        self.open_journal([keep]).close()
        snapshot, missing = self.item([keep], BASE + timedelta(seconds=3), 'gone')
        self.assertEqual(([row['check_id'] for row in snapshot['checks']], missing), (['keep'], None))
        self.assertEqual({row['check_id'] for row in self.rows('SELECT check_id FROM wd_active_latest_v1')}, {'keep'})
        self.assertTrue(any(row['check_id'] == 'gone' for row in read_history(self.path)['intervals']))
        self.open_journal([keep, gone]).close()
        returned = self.item([keep, gone], BASE + timedelta(seconds=5), 'gone')[1]
        self.assertEqual((returned['last_result']['status'], returned['observation_state']), ('ok', 'stale'))
        self.assertEqual({row['check_id'] for row in self.rows('SELECT check_id FROM wd_active_latest_v1')}, {'keep'})

    def test_aba_and_empty_b_require_a_new_probe(self):
        a, b = spec('web', 'def-a'), spec('web', 'def-b')
        journal = self.open_journal([a])
        journal.record(a, OK, BASE, 1)
        journal.close()
        self.run_checks([b], BASE + timedelta(seconds=10), FAIL)
        self.open_journal([a]).close()
        restored = self.item([a], BASE + timedelta(seconds=12), 'web')[1]
        self.assertEqual((restored['last_result']['detail'], restored['observation_state']), ('first-a', 'stale'))
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1'), [])
        self.run_checks([a], BASE + timedelta(seconds=20), WARN)
        current = self.item([a], BASE + timedelta(seconds=21), 'web')[1]
        self.assertEqual((current['observation_state'], current['last_result']['status']), ('fresh', 'warn'))
        self.assertEqual(len(self.rows('SELECT * FROM wd_latest_v1')), 2)
        path = self.root / 'empty-b.db'
        journal = self.open_journal([a], path=path)
        kept_id = journal.record(a, OK, BASE, 1)
        journal.close()
        self.open_journal([b], path=path).close()
        self.assertEqual(self.item([b], BASE + timedelta(seconds=2), 'web', path)[1]['observation_state'], 'missing')
        self.open_journal([a], path=path).close()
        self.assertEqual(self.item([a], BASE + timedelta(seconds=4), 'web', path)[1]['observation_state'], 'stale')
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1', path=path), [])
        journal = self.open_journal([a], path=path)
        second_id = journal.record(a, OK, BASE + timedelta(seconds=6), 1)
        journal.close()
        self.assertNotEqual(second_id, kept_id)
        self.assertEqual([row['samples_count'] for row in self.rows('SELECT samples_count FROM intervals WHERE check_id=? ORDER BY id', ('web',), path)], [1, 1])
        self.assertEqual(self.rows('SELECT id FROM wd_active_latest_v1', path=path), [{'id': second_id}])

    def test_unchanged_restart_does_not_rewrite_active_set(self):
        checks = [spec('web', 'same-def'), spec('db', 'db-def')]
        self.run_checks(checks, BASE)
        self.exec_sql(
            'CREATE TABLE active_writes(n INTEGER);'
            'CREATE TRIGGER ai AFTER INSERT ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
            'CREATE TRIGGER au AFTER UPDATE ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
            'CREATE TRIGGER ad AFTER DELETE ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
        )
        journal = self.open_journal(list(reversed(checks)))
        journal.record(checks[0], OK, BASE + timedelta(seconds=1), 1)
        journal.close()
        self.open_journal(checks).close()
        self.assertEqual(self.rows('SELECT COUNT(*) AS n FROM active_writes')[0]['n'], 0)
        self.assertEqual(self.item(checks, BASE + timedelta(seconds=2), 'web')[1]['observation_state'], 'fresh')
        self.assertEqual(len(self.rows('SELECT * FROM wd_active_latest_v1')), 2)

    def test_failed_publish_rolls_back_previous_active_set(self):
        a, b = spec('web', 'def-a'), spec('web', 'def-b')
        journal = self.open_journal([a])
        journal.record(a, OK, BASE, 1)
        journal.close()
        self.exec_sql("CREATE TRIGGER block_active BEFORE UPDATE ON active_checks BEGIN SELECT RAISE(ABORT, 'blocked publish'); END;")
        with self.assertRaises(JournalError):
            Journal(cfg(self.path, [b]))
        self.assertEqual(self.rows('SELECT definition_id, status FROM wd_active_latest_v1'),
                         [{'definition_id': 'def-a', 'status': 'ok'}])
        self.assertEqual(self.item([a], BASE + timedelta(seconds=2), 'web')[1]['observation_state'], 'fresh')
        self.exec_sql('DROP TRIGGER block_active;')
        self.open_journal([b]).close()
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1'), [])
        self.assertEqual(self.item([b], BASE + timedelta(seconds=3), 'web')[1]['observation_state'], 'missing')

    def test_old_journal_without_active_table_stays_readable_then_upgrades(self):
        path, web, moment = self.root / 'old.db', spec('web', 'legacy-def'), stamp(BASE)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(OLD_SQL)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','1'),('project_id','demo')")
            conn.execute("INSERT INTO intervals VALUES (7,'web','legacy-def','fail','timeout','old',?,?,2,40)", (moment, moment))
            conn.commit()
        finally:
            conn.close()
        before = path.read_bytes()
        snapshot, found = self.item([web], BASE, 'web', path)
        self.assertEqual((snapshot['journal_state'], found['last_result']['status'], found['observation_state']),
                         ('ready', 'fail', 'fresh'))
        self.assertEqual(read_history(path)['intervals'][0]['id'], 7)
        self.assertEqual(self.rows('SELECT status FROM wd_latest_v1', path=path), [{'status': 'fail'}])
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn('active_checks', {row['name'] for row in self.rows('SELECT name FROM sqlite_master', path=path)})
        journal = self.open_journal([web], path=path)
        self.assertEqual(tuple(journal.conn.execute('SELECT id,status,samples_count FROM intervals').fetchone()),
                         (7, 'fail', 2))
        self.assertEqual(self.rows('SELECT id, definition_id, status FROM wd_active_latest_v1', path=path),
                         [{'id': 7, 'definition_id': 'legacy-def', 'status': 'fail'}])
        self.assertEqual(self.rows('SELECT status FROM wd_latest_v1', path=path), [{'status': 'fail'}])

    def test_legacy_import_keeps_published_set_and_old_readers(self):
        source, disk = self.root / 'legacy.db', spec('disk', 'disk-def')
        write_legacy(source, 'mysql', 0)
        journal = self.open_journal([disk])
        journal.record(disk, OK, BASE, 1)
        journal.close()
        before = self.rows('SELECT check_id, definition_id FROM wd_active_latest_v1')
        self.assertEqual(import_legacy(source, self.path, project_id='demo', source_id='legacy-src')['imported'], 1)
        self.assertEqual(self.rows('SELECT check_id, definition_id FROM wd_active_latest_v1'), before)
        self.assertEqual({row['check_id'] for row in self.rows('SELECT check_id FROM wd_latest_v1')}, {'disk', 'mysql'})
        self.assertEqual({row['check_id'] for row in read_history(self.path)['intervals']}, {'disk', 'mysql'})
        found = self.item([disk], BASE + timedelta(seconds=3), 'disk')[1]
        self.assertEqual((found['observation_state'], found['last_result']['status']), ('fresh', 'ok'))
        empty, fresh = self.root / 'imported.db', self.root / 'legacy-new.db'
        write_legacy(fresh, 'web', 1)
        self.assertEqual(import_legacy(fresh, empty, project_id='demo', source_id='legacy-new')['imported'], 1)
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1', path=empty), [])
        self.assertEqual(read_history(empty)['intervals'][0]['check_id'], 'web')
        self.assertEqual(self.rows('SELECT check_id FROM wd_latest_v1', path=empty), [{'check_id': 'web'}])

if __name__ == '__main__':
    unittest.main()
