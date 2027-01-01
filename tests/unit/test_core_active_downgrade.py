"""Rollback: old Core B after new A must not revive the previous A as fresh."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import connect_readonly, read_snapshot

UTC = timezone.utc
BASE = datetime(2026, 11, 12, 10, tzinfo=UTC)
OK, FAIL, WARN = ProbeResult('ok', 'space_ok', 'live-a'), ProbeResult('fail', 'disk_full', 'old-b'), ProbeResult('warn', 'low_space', 'new-a')


def spec(name, definition):
    return CheckSpec(name, 'disk', True, 5, None, definition, {'path': '.'})


def cfg(path, checks):
    return Config('demo', path, 300, 600, tuple(checks))


class ActiveDowngradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'history.db'
        self.a, self.b = spec('web', 'def-a'), spec('web', 'def-b')

    def rows(self, sql, params=()):
        conn = connect_readonly(self.path)
        try:
            return [dict(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def item(self, checks, now):
        found = {row['check_id']: row for row in read_snapshot(cfg(self.path, checks), now)['checks']}
        return found['web']

    def open_journal(self, checks):
        journal = Journal(cfg(self.path, checks))
        self.addCleanup(journal.close)
        return journal

    def insert_old(self, ident, definition_id, result, at):
        moment = stamp(at)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute(
                'INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (ident, 'web', definition_id, result.status, result.reason_code, result.detail, moment, moment, 1, 1),
            )
            conn.commit()
        finally:
            conn.close()

    def arm_active_writes(self):
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(
                'CREATE TABLE active_writes(n INTEGER);'
                'CREATE TRIGGER ai AFTER INSERT ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
                'CREATE TRIGGER au AFTER UPDATE ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
                'CREATE TRIGGER ad AFTER DELETE ON active_checks BEGIN INSERT INTO active_writes VALUES (1); END;'
            )
            conn.commit()
        finally:
            conn.close()

    def write_legacy(self, service_id):
        source = self.root / 'legacy.db'
        conn = sqlite3.connect(source)
        try:
            conn.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)')
            conn.execute('INSERT INTO service_checks VALUES (1,?,?,?,?)', (service_id, 1, 'up', '2026-11-12T10:00:00+00:00'))
            conn.commit()
        finally:
            conn.close()
        return source

    def test_old_b_after_new_a_hides_previous_ok_until_probe(self):
        journal = self.open_journal([self.a])
        kept = journal.record(self.a, OK, BASE, 1)
        journal.close()
        self.assertEqual(self.item([self.a], BASE + timedelta(seconds=2))['observation_state'], 'fresh')
        self.insert_old(kept + 1, 'def-b', FAIL, BASE + timedelta(seconds=3))
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1'), [])
        self.open_journal([self.a]).close()
        restored = self.item([self.a], BASE + timedelta(seconds=4))
        self.assertEqual((restored['last_result']['detail'], restored['observation_state']), ('live-a', 'stale'))
        self.assertEqual(self.rows('SELECT * FROM wd_active_latest_v1'), [])
        journal = self.open_journal([self.a])
        probe = journal.record(self.a, WARN, BASE + timedelta(seconds=6), 1)
        journal.close()
        current = self.item([self.a], BASE + timedelta(seconds=7))
        self.assertEqual((current['observation_state'], current['last_result']['status']), ('fresh', 'warn'))
        self.assertEqual(self.rows('SELECT id FROM wd_active_latest_v1'), [{'id': probe}])

    def test_stable_a_reopen_and_same_id_legacy_do_not_rewrite_set(self):
        journal = self.open_journal([self.a])
        kept = journal.record(self.a, OK, BASE, 1)
        journal.close()
        self.arm_active_writes()
        journal = self.open_journal([self.a])
        journal.record(self.a, OK, BASE + timedelta(seconds=1), 1)
        journal.close()
        self.open_journal([self.a]).close()
        self.assertEqual(self.rows('SELECT COUNT(*) AS n FROM active_writes')[0]['n'], 0)
        before = self.rows('SELECT check_id, definition_id, after_id FROM active_checks')
        self.assertEqual(import_legacy(self.write_legacy('web'), self.path, project_id='demo', source_id='legacy-src')['imported'], 1)
        self.assertEqual(self.rows('SELECT check_id, definition_id, after_id FROM active_checks'), before)
        found = self.item([self.a], BASE + timedelta(seconds=3))
        self.assertEqual((found['observation_state'], found['last_result']['id'], found['last_result']['status']), ('fresh', kept, 'ok'))
        self.assertEqual(self.rows('SELECT id FROM wd_active_latest_v1'), [{'id': kept}])


if __name__ == '__main__':
    unittest.main()
