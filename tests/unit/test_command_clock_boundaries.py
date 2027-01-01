"""Foreign, damaged, reverse, and UTC-hour clocks on temporary synthetic journals."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3, tempfile, threading, unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import compact_snapshot, read_history, read_snapshot
from watch_dog.runner import apply_command_freshness, run_daemon

UTC, PLUS10 = timezone.utc, timezone(timedelta(hours=10))
NOW, OK = datetime(2026, 6, 15, 12, 0, tzinfo=UTC), ProbeResult('ok', 'up', 'live')
H10 = datetime(2026, 11, 12, 10, 10, tzinfo=UTC)


class FaultClockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cfg(self, name, split=False):
        spec = CheckSpec('disk', 'disk', True, 5, None, 'disk-def', {'path': '.'})
        return Config('faultclock', self.root / name, 60, 180, (spec,), split_utc_hour=split)

    def rewrite(self, path, first, last):
        conn = sqlite3.connect(path)
        try:
            conn.execute('UPDATE intervals SET first_checked_at=?, last_checked_at=?', (first, last))
            conn.commit()
        finally:
            conn.close()

    def test_foreign_invalid_and_future_observed_at(self):
        ok = ProbeResult('ok', 'ready', 'live')
        kept = apply_command_freshness(ok, {'observed_at': '2026-06-15t21:59:50+10:00'}, 30, now=NOW)
        self.assertEqual((kept.status, kept.observed_at), ('ok', stamp(NOW - timedelta(seconds=10))))
        unix = apply_command_freshness(ok, {'observed_at': (NOW - timedelta(seconds=5)).timestamp()}, 30, now=NOW)
        self.assertEqual((unix.status, unix.observed_at), ('ok', stamp(NOW - timedelta(seconds=5))))
        for bad in (True, None, '', float('nan'), float('inf'), 1e20, -1e20, 10**12,
                    '2026-02-30T12:00:00Z', '2026-06-15T12:00:00', '2026-06-15 12:00:00Z'):
            with self.subTest(bad=bad):
                got = apply_command_freshness(ok, {'observed_at': bad}, 30, now=NOW)
                self.assertEqual((got.status, got.reason_code, got.observed_at),
                                 ('unknown', 'observed_at_invalid', None))
        future = apply_command_freshness(ok, {'observed_at': '2026-06-15T22:10:00+10:00'}, 30, now=NOW)
        self.assertEqual((future.status, future.reason_code, future.observed_at),
                         ('unknown', 'observed_at_future', stamp(NOW + timedelta(minutes=10))))
        for value in ('', 1, True):
            with self.subTest(observed_at=value), self.assertRaises(ValueError):
                ProbeResult('ok', 'ready', observed_at=value)

    def test_reverse_offset_and_utc_hour_keep_prior_rows(self):
        cfg = self.cfg('rev.sqlite3', split=True)
        spec = cfg.checks[0]
        first, nxt, back = H10.replace(minute=59, second=50), H10.replace(hour=11, minute=0, second=5), H10.replace(minute=59, second=55)
        with Journal(cfg) as journal:
            journal.record(spec, OK, first.astimezone(PLUS10), 1)
            journal.record(spec, OK, nxt, 1)
            journal.record(spec, OK, back, 1)
        hist = read_history(cfg.journal_path)['intervals']
        self.assertEqual([row['samples_count'] for row in hist], [1, 1, 1])
        self.assertEqual(hist[0]['clock_reversed'], 1)
        self.assertEqual(hist[-1]['first_checked_at'], stamp(first))
        self.assertEqual(read_snapshot(cfg, nxt)['journal_state'], 'ready')

    def test_offset_history_merges_same_utc_hour_then_splits(self):
        cfg = self.cfg('off.sqlite3', split=True)
        spec = cfg.checks[0]
        with Journal(cfg) as journal:
            journal.record(spec, OK, H10, 1)
        self.rewrite(cfg.journal_path, '2026-11-12T20:10:00+10:00', '2026-11-12T20:10:00+10:00')
        with Journal(cfg) as journal:
            journal.record(spec, OK, H10 + timedelta(seconds=10), 1)
            journal.record(spec, OK, H10.replace(hour=11, minute=0, second=5), 1)
        rows = list(reversed(read_history(cfg.journal_path)['intervals']))
        self.assertEqual([(row['samples_count'], row['first_checked_at']) for row in rows],
                         [(2, '2026-11-12T20:10:00+10:00'), (1, stamp(H10.replace(hour=11, minute=0, second=5)))])

    def test_damaged_or_overflow_stamps_do_not_erase_history(self):
        for name, first, last in (
            ('bad', 'not-a-stamp', stamp(H10)),
            ('edge', '0001-01-01T00:00:00+10:00', stamp(H10)),
            ('last', stamp(H10), '2026-02-30T10:10:00.000000Z'),
        ):
            with self.subTest(name=name):
                cfg = self.cfg(name + '.sqlite3', split=True)
                with Journal(cfg) as journal:
                    journal.record(cfg.checks[0], OK, H10, 1)
                self.rewrite(cfg.journal_path, first, last)
                error = None
                try:
                    with Journal(cfg) as journal:
                        journal.record(cfg.checks[0], OK, H10.replace(minute=20), 1)
                except (TypeError, ValueError, OverflowError, OSError) as exc:
                    error = exc
                rows = read_history(cfg.journal_path)['intervals']
                self.assertEqual(rows[-1]['first_checked_at'], first)
                self.assertEqual(rows[-1]['last_checked_at'], last)
                self.assertIsNone(error, error)
                self.assertGreaterEqual(len(rows), 2)

    def test_compact_hides_unreadable_last_checked_at(self):
        cfg = self.cfg('cmp.sqlite3')
        with Journal(cfg) as journal:
            journal.record(cfg.checks[0], OK, NOW, 1)
        for bad in ('', 'not-a-stamp', '2026-02-30T12:00:00.000000Z', '0001-01-01T00:00:00+10:00'):
            with self.subTest(bad=bad):
                self.rewrite(cfg.journal_path, stamp(NOW), bad)
                compact = compact_snapshot(cfg, NOW)['checks'][0]
                self.assertIsNone(compact['last_checked_at'])
                self.assertEqual(read_history(cfg.journal_path)['intervals'][0]['last_checked_at'], bad)

    def test_daemon_ready_callback_runs_when_stop_is_set(self):
        stop, seen = threading.Event(), []
        stop.set()
        run_daemon(self.cfg('ready.sqlite3'), stop, on_ready=lambda: seen.append('ready'))
        self.assertEqual(seen, ['ready'])
