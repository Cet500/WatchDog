"""UTC-hour credibility for damaged rows, dates, statuses and counts."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from watch_dog.model import stamp
from watch_dog.reader import read_hour_counts, read_hour_series

UTC = timezone.utc
H10 = datetime(2026, 11, 12, 10, tzinfo=UTC)
H11, H12, H13 = (H10.replace(hour=hour) for hour in (11, 12, 13))
NEXT = datetime(2026, 11, 13, 11, tzinfo=UTC)


class InvalidHourSamplesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def db(self, name, rows, count_sql='INTEGER NOT NULL'):
        path = self.root / name
        conn = sqlite3.connect(path)
        try:
            conn.executescript(
                'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);'
                'CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL,'
                'definition_id TEXT NOT NULL, status TEXT NOT NULL, reason_code TEXT NOT NULL,'
                'detail TEXT NOT NULL, first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,'
                f'samples_count {count_sql}, duration_ms INTEGER);'
                'CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;')
            conn.execute("INSERT INTO metadata VALUES ('schema_version','1'),('project_id','demo')")
            conn.executemany(
                'INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?)', rows)
            conn.commit()
        finally:
            conn.close()
        return path

    def row(self, check, definition, first, last, samples=1, status='ok'):
        start = first if isinstance(first, str) else stamp(first)
        end = last if isinstance(last, str) else stamp(last)
        return (check, definition, status, 'up', '', start, end, samples, 1)

    def series(self, path, since=H11, until=H12, **kwargs):
        kwargs.setdefault('project_id', 'demo')
        return read_hour_series(path, since, until, **kwargs)

    def counts(self, path, **kwargs):
        kwargs.setdefault('project_id', 'demo')
        return read_hour_counts(path, H11, **kwargs)

    def group(self, payload, check, hour=0):
        return next(item for item in payload['hours'][hour]['groups'] if item['check_id'] == check)

    def test_status_set_and_impossible_counts(self):
        moment = H11.replace(minute=5)
        path = self.db('statuses.db', [
            self.row('web', 'web-def', moment.replace(minute=m), moment.replace(minute=m), n, st)
            for m, n, st in ((5, 1, 'ok'), (6, 2, 'warn'), (7, 3, 'fail'), (8, 0, 'disabled'), (9, 4, 'unknown'))])
        got = self.counts(path, check_id='web', definition_id='web-def')
        self.assertEqual((got['precision'], got['groups'][0]['samples_count']), ('exact', 10), got)
        self.assertEqual(got['groups'][0]['counts'], {'ok': 1, 'warn': 2, 'fail': 3, 'disabled': 0, 'unknown': 4})
        for name, samples, status, count_sql in (
            ('neg.db', -3, 'ok', 'INTEGER NOT NULL'), ('float.db', 1.5, 'ok', 'INTEGER NOT NULL'),
            ('text.db', 'nope', 'ok', 'INTEGER NOT NULL'), ('null.db', None, 'ok', 'INTEGER'),
            ('case.db', 4, 'OK', 'INTEGER NOT NULL')):
            with self.subTest(name=name):
                bad = self.db(name, [
                    self.row('web', 'web-def', moment.replace(minute=10), moment.replace(minute=10), 8),
                    self.row('web', 'web-def', moment, moment, samples, status)], count_sql=count_sql)
                hour = self.series(bad, check_id='web', definition_id='web-def')
                self.assertEqual((hour['precision'], hour['reason']), ('unknown', 'unreadable_interval'), hour)
                self.assertIsNone(self.group(hour, 'web')['samples_count'])
                self.assertIsNone(self.counts(bad, check_id='web', definition_id='web-def')['groups'])

    def test_group_boundary_and_later_good_row(self):
        first, later = H11.replace(minute=1), H11.replace(minute=2)
        path = self.db('order.db', [
            self.row('web', 'web-def', first, first, 7, 'broken'), self.row('web', 'web-def', later, later, 4),
            self.row('web', 'web-def', H12.replace(minute=1), H12.replace(minute=1), 3),
            self.row('disk', 'disk-def', later, later, 6), self.row('web', 'web-def', 'not-a-stamp', 'also-bad', 9)])
        mixed = self.series(path, H11, H13)
        self.assertEqual((mixed['precision'], mixed['reason']), ('unknown', 'unreadable_timestamp'), mixed)
        self.assertEqual(self.group(mixed, 'web', 0)['reason'], 'unreadable_timestamp')
        self.assertIsNone(self.group(mixed, 'web', 1)['samples_count'])
        self.assertEqual((self.group(mixed, 'disk', 0)['precision'], self.group(mixed, 'disk', 0)['samples_count']), ('exact', 6))
        self.assertEqual([item['check_id'] for item in mixed['hours'][1]['groups']], ['web'])
        self.assertIsNone(self.counts(path)['groups'])
        only_disk = self.series(path, H11, H13, check_id='disk', definition_id='disk-def')
        self.assertEqual((only_disk['precision'], only_disk['hours'][0]['groups'][0]['samples_count']), ('exact', 6))
        status = self.db('status-order.db', [
            self.row('web', 'web-def', first, first, 7, 'broken'), self.row('web', 'web-def', later, later, 4),
            self.row('web', 'web-def', H12.replace(minute=1), H12.replace(minute=1), 3)])
        ordered = self.series(status, H11, H13, check_id='web', definition_id='web-def')
        self.assertEqual(ordered['hours'][0]['reason'], 'unreadable_interval')
        self.assertIsNone(self.group(ordered, 'web', 0)['counts'])
        self.assertEqual(self.group(ordered, 'web', 1)['samples_count'], 3)

    def test_mismatched_dates_and_span_reason(self):
        path = self.db('dates.db', [
            self.row('web', 'web-def', H11 - timedelta(microseconds=1), H11 - timedelta(microseconds=1), 9),
            self.row('web', 'web-def', H11, H11, 2),
            self.row('web', 'web-def', H12 - timedelta(microseconds=1), H12 - timedelta(microseconds=1), 3),
            self.row('web', 'web-def', H12, H12, 8), self.row('web', 'web-def', NEXT, NEXT, 11),
            self.row('web', 'old-def', H11.replace(minute=20), H11.replace(minute=20), 5)])
        hour = self.series(path, check_id='web', definition_id='web-def')
        self.assertEqual(hour['hours'][0]['groups'][0]['samples_count'], 5)
        other = self.series(path, NEXT, NEXT + timedelta(hours=1), check_id='web', definition_id='web-def')
        self.assertEqual(other['hours'][0]['groups'][0]['samples_count'], 11)
        reverse = self.db('rev.db', [self.row('web', 'web-def', NEXT.replace(minute=10), H11.replace(minute=10), 6)])
        bad = self.series(reverse, check_id='web', definition_id='web-def')
        self.assertEqual((bad['reason'], bad['hours'][0]['groups'][0]['samples_count']), ('unreadable_timestamp', None))
        span = self.db('span.db', [
            self.row('web', 'web-def', H10.replace(minute=30), H11.replace(minute=30), 4),
            self.row('web', 'web-def', '2026-02-30T11:00:00.000000Z', '2026-02-30T11:00:00.000000Z', 1),
            self.row('disk', 'disk-def', H11.replace(minute=20), H11.replace(minute=20), 2)])
        mixed = self.series(span, H10, H12)
        self.assertEqual((self.group(mixed, 'web', 0)['reason'], self.group(mixed, 'web', 1)['reason']),
                         ('unreadable_timestamp', 'unreadable_timestamp'))
        self.assertEqual((self.group(mixed, 'disk', 1)['precision'], self.group(mixed, 'disk', 1)['samples_count'],
                          [item['check_id'] for item in mixed['hours'][0]['groups']]), ('exact', 2, ['web']))
