"""Synthetic oracle for UTC-hour split, exact counts, rollback, and reverse clocks."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3, tempfile, time, unittest

from watch_dog.config import CheckSpec, Config, load_config
from watch_dog.journal import Journal
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, parse_stamp, stamp
from watch_dog.reader import compact_snapshot, read_history, read_hour_counts, read_hour_series, read_snapshot

UTC, PLUS10 = timezone.utc, timezone(timedelta(hours=10))
DAY = datetime(2026, 11, 12, tzinfo=UTC)
H10, H11, H12, H23 = (DAY.replace(hour=h) for h in (10, 11, 12, 23))
NEXT, OK = datetime(2026, 11, 13, tzinfo=UTC), ProbeResult('ok', 'disk_ok')
HEAD = 'project_id = "hour-example"\njournal_path = "history.sqlite3"\ninterval_seconds = 60\ngap_seconds = 180\n'
CHECK = '\n[[checks]]\nid = "disk"\nkind = "disk"\npath = "."\nmin_free_pct = 10\n'


def oracle(moments, hour):
    end = hour + timedelta(hours=1)
    return sum(1 for moment in moments if hour <= moment.astimezone(UTC) < end)


class HourlyPrecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'watch-dog.toml'

    def cfg(self, split=False, journal='history.sqlite3'):
        flag = 'split_utc_hour = true\n' if split else ''
        self.path.write_text(HEAD.replace('history.sqlite3', journal) + flag + CHECK, encoding='utf-8')
        return load_config(self.path, require_runtime=False)

    def write(self, cfg, moments):
        with Journal(cfg) as journal:
            for moment in moments:
                journal.record(cfg.checks[0], OK, moment, 1)
        return list(moments)

    def hour(self, cfg, moment):
        spec = cfg.checks[0]
        return read_hour_counts(cfg.journal_path, moment, check_id=spec.id,
                                definition_id=spec.definition_id, project_id=cfg.project_id)

    def assert_exact(self, cfg, hour, moments):
        got = self.hour(cfg, hour)
        self.assertEqual((got['journal_state'], got['precision']), ('ready', 'exact'), got)
        expected = oracle(moments, hour)
        self.assertEqual(got['groups'][0]['samples_count'] if expected else got['groups'],
                         expected if expected else [])

    def assert_unknown_span(self, path, hour, **kwargs):
        got = read_hour_counts(path, hour, **kwargs)
        self.assertEqual((got['precision'], got['reason'], got['groups']),
                         ('unknown', 'interval_spans_utc_hour', None), got)

    def readers_ok(self, cfg, now):
        self.assertEqual(read_snapshot(cfg, now=now)['journal_state'], 'ready')
        self.assertEqual(compact_snapshot(cfg, now=now)['journal_state'], 'ready')
        hist = read_history(cfg.journal_path, check_id=cfg.checks[0].id)
        self.assertEqual(hist['journal_state'], 'ready')
        return hist

    def test_split_boundary_utc_and_offset_match_oracle(self):
        moments = [H10.replace(minute=59, second=59, microsecond=999999), H11, H11.replace(second=1)]
        split = self.cfg(split=True, journal='split.sqlite3')
        written = self.write(split, [moment.astimezone(PLUS10) for moment in moments])
        hist = self.readers_ok(split, H11.replace(second=2))
        self.assertEqual((len(hist['intervals']), sum(row['samples_count'] for row in hist['intervals'])), (2, 3))
        self.assert_exact(split, H10, written); self.assert_exact(split, H11, written)
        merged = self.cfg(split=False, journal='merged.sqlite3')
        written = self.write(merged, moments)
        hist = self.readers_ok(merged, H11.replace(second=2))
        self.assertEqual((len(hist['intervals']), hist['intervals'][0]['samples_count']), (1, 3))
        spec = merged.checks[0]
        for hour in (H10, H11):
            self.assert_unknown_span(merged.journal_path, hour, check_id=spec.id,
                                     definition_id=spec.definition_id, project_id=merged.project_id)

    def test_enable_split_does_not_extend_old_span(self):
        self.write(self.cfg(split=False), [H10.replace(minute=59, second=50), H11.replace(second=10)])
        current = self.cfg(split=True)
        moments = [H10.replace(minute=59, second=50), H11.replace(second=10),
                   H11.replace(second=20), H12.replace(second=5)]
        self.write(current, moments[2:])
        self.assertEqual([row['samples_count'] for row in read_history(current.journal_path)['intervals']], [1, 1, 2])
        spec = current.checks[0]
        for hour in (H10, H11):
            self.assert_unknown_span(current.journal_path, hour, check_id=spec.id,
                                     definition_id=spec.definition_id, project_id=current.project_id)
        self.assert_exact(current, H12, moments)

    def test_clock_reverse_and_midnight_keep_exact_hours(self):
        cfg = self.cfg(split=True)
        moments = [H11.replace(second=10), H10.replace(minute=59, second=50),
                   H10.replace(minute=59, second=55), H23.replace(minute=59, second=59), NEXT.replace(second=1)]
        self.write(cfg, moments)
        hist = self.readers_ok(cfg, NEXT.replace(second=2))
        self.assertGreaterEqual(len(hist['intervals']), 4)
        self.assertTrue(any(row['clock_reversed'] == 1 for row in hist['intervals']))
        for hour in (H10, H11, H23, NEXT):
            self.assert_exact(cfg, hour, moments)
        series = read_hour_series(cfg.journal_path, H10, H12, check_id=cfg.checks[0].id,
                                  definition_id=cfg.checks[0].definition_id, project_id=cfg.project_id)
        self.assertEqual(series['precision'], 'exact')
        self.assertEqual([bucket['groups'][0]['samples_count'] for bucket in series['hours']],
                         [oracle(moments, H10), oracle(moments, H11)])

    def test_rollback_keeps_committed_hour_counts(self):
        cfg = self.cfg(split=True)
        committed = [H10.replace(minute=59, second=40), H10.replace(minute=59, second=50)]
        self.write(cfg, committed)
        journal = Journal(cfg)
        journal.record(cfg.checks[0], OK, H11.replace(second=5), 1, commit=False)
        journal.conn.rollback(); journal.close()
        self.readers_ok(cfg, H10.replace(minute=59, second=51))
        self.assert_exact(cfg, H10, committed)
        self.assertEqual((self.hour(cfg, H11)['precision'], self.hour(cfg, H11)['groups']), ('exact', []))
        journal = Journal(cfg)
        journal.record(cfg.checks[0], OK, H11.replace(second=5), 1, commit=False)
        journal.record(cfg.checks[0], OK, H11.replace(second=8), 1, commit=False)
        journal.conn.rollback(); journal.close()
        self.assert_exact(cfg, H11, committed)
        with Journal(cfg) as writer:
            writer.record(cfg.checks[0], OK, H11.replace(second=5), 1)
        self.assert_exact(cfg, H11, committed + [H11.replace(second=5)])

    def test_legacy_import_span_is_unknown_not_exact(self):
        source, target = self.root / 'legacy.sqlite3', self.root / 'imported.sqlite3'
        conn = sqlite3.connect(source)
        conn.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)')
        conn.executemany('INSERT INTO service_checks VALUES (?,?,?,?,?)', [
            (1, 'disk', 1, 'up', '2026-11-12T10:59:00+00:00'), (2, 'disk', 1, 'up', '2026-11-12T11:01:00+00:00')])
        conn.commit(); conn.close()
        self.assertEqual(import_legacy(source, target, project_id='hour-example', source_id='legacy-qa')['imported'], 2)
        hist = read_history(target)
        self.assertEqual((len(hist['intervals']), hist['intervals'][0]['samples_count']), (1, 2))
        for hour in (H10, H11):
            self.assert_unknown_span(target, hour, check_id='disk', project_id='hour-example')

    def test_schema1_old_utc_rows_do_not_crash_or_invent_counts(self):
        path = self.root / 'schema1.sqlite3'
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
            "status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
            "last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER);"
            "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
            "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
            "SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);")
        conn.execute("INSERT INTO metadata VALUES ('schema_version','1'),('project_id','hour-example')")
        first, last, point = stamp(H10.replace(minute=45)), stamp(H11.replace(minute=5)), stamp(H12.replace(minute=10))
        conn.executemany(
            'INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?)',
            [('disk', 'disk-def', 'ok', 'disk_ok', '', first, last, 4, 1),
             ('disk', 'disk-def', 'ok', 'disk_ok', '', point, point, 1, 1)])
        conn.commit(); conn.close()
        spec = CheckSpec('disk', 'disk', True, 5, None, 'disk-def', {'path': '.', 'min_free_pct': 10})
        cfg = Config('hour-example', path, 60, 180, (spec,))
        self.assertEqual(read_snapshot(cfg, now=H12.replace(minute=11))['journal_state'], 'ready')
        self.assertEqual(compact_snapshot(cfg, now=H12.replace(minute=11))['journal_state'], 'ready')
        self.assertEqual([row['samples_count'] for row in read_history(path, check_id='disk')['intervals']], [1, 4])
        self.assert_unknown_span(path, H11, check_id='disk', definition_id='disk-def', project_id='hour-example')
        noon = read_hour_counts(path, H12, check_id='disk', definition_id='disk-def', project_id='hour-example')
        self.assertEqual((noon['precision'], noon['groups'][0]['samples_count']), ('exact', 1))
        with Journal(cfg) as journal:
            journal.record(spec, OK, H12.replace(minute=12), 1)
        after = read_hour_counts(path, H12, check_id='disk', definition_id='disk-def', project_id='hour-example')
        self.assertEqual((after['precision'], after['groups'][0]['samples_count']), ('exact', 2))

    def test_hour_series_simple_window_stays_bounded(self):
        cfg = self.cfg(split=True)
        moments = [H10 + timedelta(hours=index, minutes=1) for index in range(24)]
        self.write(cfg, moments)
        started = time.monotonic()
        series = read_hour_series(cfg.journal_path, H10, H10 + timedelta(hours=24), check_id=cfg.checks[0].id,
                                  definition_id=cfg.checks[0].definition_id, project_id=cfg.project_id)
        elapsed = time.monotonic() - started
        self.assertEqual((series['precision'], len(series['hours']), parse_stamp(series['since'])), ('exact', 24, H10))
        for index, bucket in enumerate(series['hours']):
            self.assertEqual(bucket['groups'][0]['samples_count'], oracle(moments, H10 + timedelta(hours=index)))
        self.assertLess(elapsed, 5.0)


if __name__ == '__main__':
    unittest.main()
