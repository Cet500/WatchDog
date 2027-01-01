"""read_snapshot keeps one WAL snapshot, hides a partial read, then recovers."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import sqlite3
import tempfile
import time
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult
from watch_dog.reader import connect_readonly, read_snapshot


UTC = timezone.utc
BASE = datetime(2026, 11, 12, 10, tzinfo=UTC)
NOW = BASE + timedelta(seconds=10)
LATEST_VIEW = (
    'CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=('
    'SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id)'
)


def spec(name):
    return CheckSpec(name, 'disk', True, 5, None, name + '-def', {'path': '.'})


class ProbeConnection:
    def __init__(self, conn, after_execute):
        self._conn = conn
        self._after_execute = after_execute

    def execute(self, sql, params=()):
        cursor = self._conn.execute(sql, params)
        self._after_execute(sql)
        return cursor

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name in ('_conn', '_after_execute'):
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)


class ReadySnapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        checks = (spec('disk'), spec('other'))
        self.cfg = Config('demo', Path(self.tmp.name) / 'history.db', 300, 600, checks)
        self.journal = Journal(self.cfg)
        self.addCleanup(self.journal.close)
        self.journal.record(checks[0], ProbeResult('ok', 'space_ok', 'free_pct=40'), BASE, 4)
        self.journal.record(checks[1], ProbeResult('ok', 'space_ok', 'free_pct=41'), BASE, 4)

    def reasons(self, snapshot):
        return [None if item['last_result'] is None else item['last_result']['reason_code']
                for item in snapshot['checks']]

    def test_snapshot_keeps_one_wal_moment_during_writer_commit(self):
        mode = str(self.journal.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower()
        self.assertEqual(mode, 'wal')
        seen = {'latest': 0}

        def after_execute(sql):
            if 'wd_latest_v1' not in sql:
                return
            seen['latest'] += 1
            if seen['latest'] == 1:
                later = BASE + timedelta(seconds=700)
                self.journal.record(self.cfg.checks[0], ProbeResult('fail', 'disk_full', 'no space'), later, 5)
                self.journal.record(self.cfg.checks[1], ProbeResult('fail', 'disk_full', 'no space'), later, 5)

        real = connect_readonly

        def wrapped(path):
            return ProbeConnection(real(path), after_execute)

        with patch('watch_dog.reader.connect_readonly', wrapped):
            snapshot = read_snapshot(self.cfg, NOW)
        self.assertGreaterEqual(seen['latest'], 2)
        self.assertEqual(snapshot['journal_state'], 'ready')
        reasons = self.reasons(snapshot)
        self.assertEqual(reasons[0], reasons[1], reasons)
        self.assertIn(reasons[0], ('space_ok', 'disk_full'))
        later = read_snapshot(self.cfg, BASE + timedelta(seconds=710))
        self.assertEqual(self.reasons(later), ['disk_full', 'disk_full'])

    def test_error_after_first_row_is_broken_and_not_green(self):
        self.journal.conn.execute('DROP VIEW wd_latest_v1')
        self.journal.conn.execute(
            "CREATE VIEW wd_latest_v1 AS SELECT * FROM intervals WHERE "
            "CASE WHEN check_id='other' THEN abs(-9223372036854775808) ELSE 1 END")
        self.journal.conn.commit()
        snapshot = read_snapshot(self.cfg, NOW)
        self.assertEqual(snapshot['journal_state'], 'broken')
        self.assertEqual([item['last_result'] for item in snapshot['checks']], [None, None])
        self.assertEqual([item['observation_state'] for item in snapshot['checks']], ['missing', 'missing'])
        self.assertNotIn('fresh', [item['observation_state'] for item in snapshot['checks']])

    def test_partial_read_error_releases_reader_and_writer(self):
        self.journal.conn.execute('DROP VIEW wd_latest_v1')
        self.journal.conn.execute(
            "CREATE VIEW wd_latest_v1 AS SELECT * FROM intervals WHERE "
            "CASE WHEN check_id='other' THEN abs(-9223372036854775808) ELSE 1 END")
        self.journal.conn.commit()
        broken = read_snapshot(self.cfg, NOW)
        self.assertEqual(broken['journal_state'], 'broken')
        self.journal.conn.execute('DROP VIEW wd_latest_v1')
        self.journal.conn.execute(LATEST_VIEW)
        self.journal.conn.commit()
        started = time.monotonic()
        self.journal.record(
            self.cfg.checks[0], ProbeResult('fail', 'disk_full', 'no space'),
            BASE + timedelta(seconds=700), 5)
        recovered = read_snapshot(self.cfg, BASE + timedelta(seconds=710))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(recovered['journal_state'], 'ready')
        self.assertEqual(recovered['checks'][0]['last_result']['reason_code'], 'disk_full')
        self.assertEqual(recovered['checks'][1]['last_result']['reason_code'], 'space_ok')
        self.assertEqual(recovered['checks'][0]['observation_state'], 'fresh')

    def test_writer_commits_after_successful_snapshot(self):
        first = read_snapshot(self.cfg, NOW)
        self.assertEqual(self.reasons(first), ['space_ok', 'space_ok'])
        started = time.monotonic()
        self.journal.record(
            self.cfg.checks[1], ProbeResult('fail', 'disk_full', 'no space'),
            BASE + timedelta(seconds=700), 5)
        second = read_snapshot(self.cfg, BASE + timedelta(seconds=710))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(second['journal_state'], 'ready')
        self.assertEqual(self.reasons(second), ['space_ok', 'disk_full'])


if __name__ == '__main__':
    unittest.main()
