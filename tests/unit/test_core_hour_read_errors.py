"""Reliability checks for read_hour_series on temporary synthetic journals."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import sqlite3, tempfile, unittest

from watch_dog import hours
from watch_dog.model import stamp
from watch_dog.reader import read_hour_series

UTC = timezone.utc
H10 = datetime(2026, 11, 12, 10, tzinfo=UTC)
H11, H12, H13 = H10.replace(hour=11), H10.replace(hour=12), H10.replace(hour=13)

class Proxy:
    def __init__(self, conn, seen, on_sql=None):
        self._c, self._seen, self._on_sql, self.closed = conn, seen, on_sql, False

    def execute(self, sql, params=()):
        if self._on_sql:
            self._on_sql(sql)
        return self._c.execute(sql, params)

    def set_progress_handler(self, handler, n):
        self._seen.append(handler)
        return self._c.set_progress_handler(handler, n)

    def close(self):
        self.closed = True
        return self._c.close()

    isolation_level = property(lambda self: self._c.isolation_level,
                               lambda self, value: setattr(self._c, 'isolation_level', value))

class HourFaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def db(self, name, rows, schema='1'):
        path = self.root / name
        conn = sqlite3.connect(path)
        try:
            conn.executescript(
                'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);'
                'CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL,'
                'definition_id TEXT NOT NULL, status TEXT NOT NULL, reason_code TEXT NOT NULL,'
                'detail TEXT NOT NULL, first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,'
                'samples_count INTEGER NOT NULL, duration_ms INTEGER);'
                'CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;')
            conn.execute("INSERT INTO metadata VALUES ('schema_version',?),('project_id','demo')", (schema,))
            conn.executemany(
                'INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?)', rows)
            conn.commit()
        finally:
            conn.close()
        return path

    def row(self, first, last, samples=1, status='ok'):
        return ('web', 'web-def', status, 'up', '', stamp(first), stamp(last), samples, 1)

    def series(self, path, since=H11, until=H12):
        return read_hour_series(path, since, until, check_id='web', definition_id='web-def', project_id='demo')

    def stored(self, path):
        conn = sqlite3.connect(path)
        try:
            return list(conn.execute('SELECT status, samples_count FROM intervals ORDER BY id'))
        finally:
            conn.close()

    def hooked(self, on_sql=None):
        seen, real = {'handlers': [], 'proxy': None}, hours._connect_readonly

        def connect(path):
            seen['proxy'] = Proxy(real(path), seen['handlers'], on_sql)
            return seen['proxy']

        return seen, connect

    def assert_closed(self, seen):
        self.assertIsNotNone(seen['handlers'][0])
        self.assertIsNone(seen['handlers'][-1])
        self.assertTrue(seen['proxy'].closed)
        with self.assertRaises(sqlite3.ProgrammingError):
            seen['proxy']._c.execute('SELECT 1')

    def test_unreadable_status_and_count_hide_sums(self):
        path = self.db('status.db', [
            self.row(H11.replace(minute=1), H11.replace(minute=1), 4),
            self.row(H11.replace(minute=2), H11.replace(minute=2), 7, status='broken'),
            self.row(H11.replace(minute=3), H11.replace(minute=3), -2),
            self.row(H12.replace(minute=1), H12.replace(minute=1), 3),
            self.row(H10.replace(minute=30), H11.replace(minute=30), 5)])
        before = self.stored(path)
        bad, mixed, good = self.series(path), self.series(path, H10, H13), self.series(path, H12, H13)
        group = bad['hours'][0]['groups'][0]
        self.assertEqual((bad['reason'], group['counts'], group['samples_count']),
                         ('unreadable_interval', None, None))
        self.assertEqual((mixed['reason'], good['hours'][0]['groups'][0]['samples_count']),
                         ('partial_unknown', 3))
        self.assertEqual(self.stored(path), before)

    def test_half_open_window_and_reverse_interval(self):
        path = self.db('bounds.db', [
            self.row(H11 - timedelta(microseconds=1), H11 - timedelta(microseconds=1), 9),
            self.row(H11, H11, 2), self.row(H12 - timedelta(microseconds=1), H12 - timedelta(microseconds=1), 3),
            self.row(H12, H12, 8)])
        self.assertEqual(self.series(path)['hours'][0]['groups'][0]['samples_count'], 5)
        self.assertEqual(self.series(path, H10, H11)['hours'][0]['groups'][0]['samples_count'], 9)
        self.assertEqual(self.series(path, H12, H13)['hours'][0]['groups'][0]['samples_count'], 8)
        bad = self.series(self.db('rev.db', [self.row(H11.replace(minute=10), H11.replace(minute=5), 6)]))
        self.assertEqual((bad['reason'], bad['hours'][0]['groups'][0]['samples_count']),
                         ('unreadable_timestamp', None))

    def test_timeout_scan_limit_and_handler_close(self):
        path = self.db('limit.db', [self.row(H11.replace(minute=i), H11.replace(minute=i)) for i in range(3)])
        before, clock = self.stored(path), {'now': 0.0}
        seen, connect = self.hooked(lambda sql: clock.__setitem__('now', 10.0) if 'wd_intervals_v1' in str(sql) else None)
        with patch.object(hours.time, 'monotonic', lambda: clock['now']), patch.object(hours, '_connect_readonly', connect):
            timed = self.series(path)
        self.assertEqual((timed['reason'], timed['hours']), ('read_timeout', None))
        self.assert_closed(seen)
        with patch.object(hours, 'MAX_HOUR_SERIES_ROWS', 2):
            self.assertEqual(self.series(path)['reason'], 'scan_limit')
            span = self.db('span.db', [self.row(H10.replace(minute=30), H12.replace(minute=30), 4)])
            self.assertEqual(self.series(span, H10, H13)['reason'], 'scan_limit')
        seen, connect = self.hooked()
        with patch.object(hours, '_connect_readonly', connect):
            exact = self.series(self.db('close.db', [self.row(H11, H11, 1)]))
        self.assertEqual(exact['hours'][0]['groups'][0]['samples_count'], 1)
        self.assert_closed(seen)
        self.assertEqual(self.stored(path), before)

    def test_operational_error_and_schema_rollback_close(self):
        path = self.db('op.db', [self.row(H11, H11, 4)])
        conn = sqlite3.connect(path)
        conn.execute('DROP VIEW wd_intervals_v1'); conn.commit(); conn.close()
        seen, connect = self.hooked()
        with patch.object(hours, '_connect_readonly', connect):
            with self.assertRaises(sqlite3.OperationalError):
                self.series(path)
        self.assert_closed(seen)
        self.assertEqual(self.stored(path)[0][1], 4)
        bad = self.db('schema.db', [self.row(H11, H11, 4)], schema='9')
        seen, connect = self.hooked()
        with patch.object(hours, '_connect_readonly', connect):
            with self.assertRaises(ValueError):
                self.series(bad)
        self.assert_closed(seen)
        self.assertEqual(self.stored(bad)[0][1], 4)
