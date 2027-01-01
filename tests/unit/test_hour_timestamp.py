"""UTC-hour SQL trust checks for canonical stamps on temporary synthetic journals."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.model import parse_stamp, stamp
from watch_dog.reader import read_hour_counts, read_hour_series

UTC = timezone.utc
HOUR_00 = datetime(2026, 11, 12, 0, tzinfo=UTC)
HOUR_10 = datetime(2026, 11, 12, 10, tzinfo=UTC)
HOUR_11 = datetime(2026, 11, 12, 11, tzinfo=UTC)
HOUR_12 = datetime(2026, 11, 12, 12, tzinfo=UTC)
HOUR_23 = datetime(2026, 11, 12, 23, tzinfo=UTC)
NEXT_00 = datetime(2026, 11, 13, 0, tzinfo=UTC)


class HistoricalTimestampTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def schema1(self, path, nullable=False):
        stamp_type = 'TEXT' if nullable else 'TEXT NOT NULL'
        conn = sqlite3.connect(path)
        try:
            conn.executescript(f'''
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE intervals(
                 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
                 status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL,
                 first_checked_at {stamp_type}, last_checked_at {stamp_type},
                 samples_count INTEGER NOT NULL, duration_ms INTEGER);
                CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
            ''')
            conn.execute("INSERT INTO metadata VALUES ('schema_version','1'),('project_id','demo')")
            conn.commit()
        finally:
            conn.close()

    def insert(self, path, rows):
        conn = sqlite3.connect(path)
        try:
            conn.executemany(
                '''INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,
                   first_checked_at,last_checked_at,samples_count,duration_ms)
                   VALUES (?,?,?,?,?,?,?,?,?)''',
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def test_timezone_offset_overflow_is_unknown_for_affected_check(self):
        for index, bad in enumerate(('0001-01-01T00:00:00+10:00', '9999-12-31T23:59:59-05:00')):
            with self.subTest(stamp=bad):
                path = self.root / f'overflow-{index}.db'
                self.schema1(path)
                good = stamp(HOUR_11)
                self.insert(path, [
                    ('bad', 'bad-def', 'ok', 'up', '', bad, bad, 1, 1),
                    ('web', 'web-def', 'ok', 'up', '', good, good, 1, 1),
                ])
                counted = read_hour_counts(path, HOUR_11, check_id='bad')
                self.assertEqual(counted['reason'], 'unreadable_timestamp')
                self.assertEqual(counted['precision'], 'unknown')
                valid = read_hour_series(path, HOUR_11, HOUR_12, check_id='web')
                self.assertEqual(valid['precision'], 'exact', valid)

    def test_impossible_canonical_february_day_is_unknown(self):
        path = self.root / 'feb30.db'
        self.schema1(path)
        valid = stamp(HOUR_11)
        damaged = '2026-02-30T11:00:00.000000Z'
        self.assertEqual(len(damaged), 27)
        with self.assertRaises(ValueError):
            parse_stamp(damaged)
        self.insert(path, [
            ('web', 'web-def', 'ok', 'up', '', valid, valid, 1, 1),
            ('web', 'web-def', 'ok', 'up', '', damaged, damaged, 1, 1),
        ])
        counted = read_hour_counts(path, HOUR_11, check_id='web', definition_id='web-def')
        series = read_hour_series(
            path, HOUR_11, HOUR_12, check_id='web', definition_id='web-def',
        )
        self.assertEqual(counted['precision'], 'unknown', counted)
        self.assertEqual(counted['reason'], 'unreadable_timestamp')
        self.assertIsNone(counted['groups'])
        self.assertEqual(series['precision'], 'unknown', series)
        self.assertEqual(series['hours'][0]['reason'], 'unreadable_timestamp')

    def test_short_offset_and_old_journal_keep_python_reason(self):
        canonical = stamp(HOUR_11)
        short = '2026-11-12T11:00:00Z'
        offset = '2026-11-12T21:00:00.000000+10:00'
        self.assertEqual(parse_stamp(short), parse_stamp(canonical))
        self.assertEqual(parse_stamp(offset), parse_stamp(canonical))
        short_path = self.root / 'short.db'
        self.schema1(short_path)
        self.insert(short_path, [
            ('web', 'web-def', 'ok', 'up', '', short, short, 3, 1),
        ])
        short_counts = read_hour_counts(short_path, HOUR_11, check_id='web')
        self.assertEqual(short_counts['precision'], 'exact', short_counts)
        self.assertIsNone(short_counts['reason'])
        self.assertEqual(short_counts['groups'][0]['samples_count'], 3)
        offset_path = self.root / 'offset.db'
        self.schema1(offset_path)
        self.insert(offset_path, [
            ('web', 'web-def', 'ok', 'up', '', offset, offset, 3, 1),
        ])
        offset_counts = read_hour_counts(offset_path, HOUR_11, check_id='web')
        self.assertEqual(offset_counts['precision'], 'exact', offset_counts)
        self.assertIsNone(offset_counts['reason'])
        self.assertEqual(offset_counts['groups'][0]['samples_count'], 3)
        old_path = self.root / 'old.db'
        self.schema1(old_path)
        self.insert(old_path, [
            ('web', 'legacy-def', 'ok', 'up', '', stamp(HOUR_10.replace(minute=45)),
             stamp(HOUR_11.replace(minute=5)), 4, 1),
        ])
        spanned = read_hour_counts(old_path, HOUR_11, check_id='web')
        self.assertEqual(spanned['precision'], 'unknown')
        self.assertEqual(spanned['reason'], 'interval_spans_utc_hour')
        self.assertIsNone(spanned['groups'])

    def test_canonical_microseconds_midnight_null_and_year_zero(self):
        late = '2026-11-12T23:59:59.999999Z'
        midnight = '2026-11-12T00:00:00.000000Z'
        year_zero = '0000-01-01T00:00:00.000000Z'
        self.assertEqual(len(late), 27)
        self.assertEqual(parse_stamp(late).hour, 23)
        late_path = self.root / 'late.db'
        self.schema1(late_path)
        self.insert(late_path, [
            ('web', 'web-def', 'ok', 'up', '', late, late, 2, 1),
        ])
        night = read_hour_counts(late_path, HOUR_23, check_id='web')
        morning = read_hour_counts(late_path, NEXT_00, check_id='web')
        self.assertEqual(night['precision'], 'exact', night)
        self.assertEqual(night['groups'][0]['samples_count'], 2)
        self.assertEqual(morning['precision'], 'exact', morning)
        self.assertEqual(morning['groups'], [])
        mid_path = self.root / 'midnight.db'
        self.schema1(mid_path)
        self.insert(mid_path, [
            ('web', 'web-def', 'ok', 'up', '', midnight, midnight, 1, 1),
        ])
        midnight_counts = read_hour_counts(mid_path, HOUR_00, check_id='web')
        self.assertEqual(midnight_counts['precision'], 'exact', midnight_counts)
        self.assertEqual(midnight_counts['groups'][0]['samples_count'], 1)
        zero_path = self.root / 'year0.db'
        self.schema1(zero_path)
        valid = stamp(HOUR_11)
        self.insert(zero_path, [
            ('web', 'web-def', 'ok', 'up', '', valid, valid, 1, 1),
            ('web', 'web-def', 'ok', 'up', '', year_zero, year_zero, 1, 1),
        ])
        zero_counts = read_hour_counts(zero_path, HOUR_11, check_id='web')
        self.assertEqual(zero_counts['precision'], 'unknown', zero_counts)
        self.assertEqual(zero_counts['reason'], 'unreadable_timestamp')
        null_path = self.root / 'nulls.db'
        self.schema1(null_path, nullable=True)
        self.insert(null_path, [
            ('web', 'web-def', 'ok', 'up', '', valid, valid, 1, 1),
            ('web', 'web-def', 'ok', 'up', '', None, valid, 1, 1),
        ])
        null_counts = read_hour_counts(null_path, HOUR_11, check_id='web')
        self.assertEqual(null_counts['precision'], 'unknown', null_counts)
        self.assertEqual(null_counts['reason'], 'unreadable_timestamp')

    def test_zero_samples_differ_from_empty_hour(self):
        path = self.root / 'zeros.db'
        self.schema1(path)
        valid = stamp(HOUR_11)
        self.insert(path, [
            ('web', 'web-def', 'ok', 'up', '', valid, valid, 0, 1),
        ])
        zero = read_hour_counts(path, HOUR_11, check_id='web')
        empty = read_hour_counts(path, HOUR_10, check_id='web')
        self.assertEqual(zero['precision'], 'exact', zero)
        self.assertEqual(zero['groups'][0]['samples_count'], 0)
        self.assertEqual(empty['precision'], 'exact', empty)
        self.assertEqual(empty['groups'], [])
        self.assertNotEqual(zero['groups'], empty['groups'])


if __name__ == '__main__':
    unittest.main()
