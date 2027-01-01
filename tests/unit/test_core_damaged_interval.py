"""Damaged interval ends must not block the next journal write."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import read_history

UTC = timezone.utc
H10 = datetime(2026, 11, 12, 10, 10, tzinfo=UTC)
OK = ProbeResult('ok', 'up', 'live')
WARN = ProbeResult('warn', 'slow', 'live')
BAD_FIRST = 'not-a-stamp'
EDGE_FIRST = '0001-01-01T00:00:00+10:00'
BAD_LAST = '2026-02-30T10:10:00.000000Z'
BOUNDARY = (
    BAD_FIRST, EDGE_FIRST, BAD_LAST,
    '2026-11-12T10:10:00.000000', b'not-a-stamp', '9999-12-31T23:59:59-05:00',
)


class DamagedEndTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cfg(self, name, split=False, definition='disk-def'):
        spec = CheckSpec('disk', 'disk', True, 5, None, definition, {'path': '.'})
        return Config('damagedend', self.root / name, 60, 180, (spec,), split_utc_hour=split)

    def rewrite(self, path, first, last):
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                'UPDATE intervals SET first_checked_at=?, last_checked_at=?',
                (first, last),
            )
            conn.commit()
        finally:
            conn.close()

    def history(self, path):
        return list(reversed(read_history(path)['intervals']))

    def test_damaged_ends_keep_old_row_and_accept_next_write(self):
        nxt = H10 + timedelta(seconds=10)
        for split in (False, True):
            for end in ('first', 'last'):
                for index, bad in enumerate(BOUNDARY):
                    name = f'{int(split)}-{end}-{index}.sqlite3'
                    with self.subTest(split=split, end=end, bad=bad):
                        cfg = self.cfg(name, split=split)
                        spec = cfg.checks[0]
                        with Journal(cfg) as journal:
                            journal.record(spec, OK, H10, 1)
                        first = bad if end == 'first' else stamp(H10)
                        last = bad if end == 'last' else stamp(H10)
                        self.rewrite(cfg.journal_path, first, last)
                        error = None
                        try:
                            with Journal(cfg) as journal:
                                journal.record(spec, OK, nxt, 1)
                        except (TypeError, ValueError, OverflowError, OSError) as exc:
                            error = exc
                        rows = self.history(cfg.journal_path)
                        self.assertIsNone(error, error)
                        self.assertEqual(len(rows), 2)
                        self.assertEqual(rows[0]['first_checked_at'], first)
                        self.assertEqual(rows[0]['last_checked_at'], last)
                        self.assertEqual(rows[0]['samples_count'], 1)
                        self.assertEqual(rows[1]['first_checked_at'], stamp(nxt))
                        self.assertEqual(rows[1]['last_checked_at'], stamp(nxt))
                        self.assertEqual(rows[1]['samples_count'], 1)
                        self.assertIsNone(rows[1]['max_gap_ms'])
                        self.assertIsNone(rows[1]['clock_reversed'])

    def test_valid_nearby_sample_still_merges(self):
        for split in (False, True):
            with self.subTest(split=split):
                cfg = self.cfg(f'merge-{int(split)}.sqlite3', split=split)
                spec = cfg.checks[0]
                with Journal(cfg) as journal:
                    journal.record(spec, OK, H10, 1)
                    journal.record(spec, OK, H10 + timedelta(seconds=10), 2)
                rows = self.history(cfg.journal_path)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['samples_count'], 2)
                self.assertEqual(rows[0]['max_gap_ms'], 10_000)
                self.assertEqual(rows[0]['clock_reversed'], 0)

    def test_return_aba_throughput_and_legacy_keep_prior_rules(self):
        path = self.root / 'aba.sqlite3'
        spec_a = CheckSpec('disk', 'disk', True, 5, None, 'def-a', {'path': '.'})
        spec_b = CheckSpec('disk', 'disk', True, 5, None, 'def-b', {'path': '.'})
        cfg_a = Config('damagedend', path, 60, 180, (spec_a,))
        cfg_b = Config('damagedend', path, 60, 180, (spec_b,))
        with Journal(cfg_a) as journal:
            first_id = journal.record(spec_a, OK, H10, 1)
        with Journal(cfg_b) as journal:
            journal.record(spec_b, WARN, H10 + timedelta(seconds=10), 1)
        with Journal(cfg_a) as journal:
            second_id = journal.record(spec_a, OK, H10 + timedelta(seconds=20), 1)
        rows = self.history(path)
        self.assertEqual([row['definition_id'] for row in rows], ['def-a', 'def-b', 'def-a'])
        self.assertEqual([row['samples_count'] for row in rows], [1, 1, 1])
        self.assertNotEqual(first_id, second_id)

        cfg = self.cfg('legacy.sqlite3')
        spec = cfg.checks[0]
        with Journal(cfg) as journal:
            journal.record(spec, OK, H10, 1)
        conn = sqlite3.connect(cfg.journal_path)
        try:
            conn.execute(
                'UPDATE intervals SET samples_count=3, duration_ms=40, '
                'duration_min_ms=NULL, duration_max_ms=NULL, duration_sum_ms=NULL, '
                'duration_min_at=NULL, duration_max_at=NULL, max_gap_ms=NULL, '
                'clock_reversed=NULL'
            )
            conn.commit()
        finally:
            conn.close()
        with Journal(cfg) as journal:
            journal.record(spec, OK, H10 + timedelta(seconds=10), 7)
        kept = self.history(cfg.journal_path)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]['samples_count'], 4)
        self.assertIsNone(kept[0]['max_gap_ms'])
        self.assertIsNone(kept[0]['clock_reversed'])
        self.assertIsNone(kept[0]['duration_sum_ms'])


if __name__ == '__main__':
    unittest.main()
