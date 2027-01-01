"""Compact UTC-hour sample-count checks on temporary synthetic journals."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import ConfigError, load_config
from watch_dog.config_editor.document import EditSession
from watch_dog.config_editor.model import EditorModel
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import read_history, read_hour_counts, read_hour_series

UTC = timezone.utc
PLUS10 = timezone(timedelta(hours=10))
DAY = datetime(2026, 11, 12, tzinfo=UTC)
H10, H11, H12 = DAY.replace(hour=10), DAY.replace(hour=11), DAY.replace(hour=12)
OK, OFF = ProbeResult('ok', 'disk_ok'), ProbeResult('disabled', 'disabled')
HEAD = (
    'project_id = "hour-demo"\njournal_path = "history.sqlite3"\n'
    'interval_seconds = 60\ngap_seconds = 180\n'
)
CHECK = (
    '\n[[checks]]\nid = "disk-space"\nkind = "disk"\npath = "."\nmin_free_pct = 10\n'
)


class HourExactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'watch-dog.toml'

    def cfg(self, split=False, free=10, journal='history.sqlite3'):
        flag = 'split_utc_hour = true\n' if split else ''
        check = CHECK.replace('min_free_pct = 10', f'min_free_pct = {free}')
        self.path.write_text(HEAD.replace('history.sqlite3', journal) + flag + check, encoding='utf-8')
        return load_config(self.path, require_runtime=False)

    def journal(self, cfg):
        handle = Journal(cfg)
        self.addCleanup(handle.close)
        return handle

    def hour(self, cfg, moment, **kwargs):
        kwargs.setdefault('check_id', cfg.checks[0].id)
        kwargs.setdefault('definition_id', cfg.checks[0].definition_id)
        kwargs.setdefault('project_id', cfg.project_id)
        return read_hour_counts(cfg.journal_path, moment, **kwargs)

    def insert(self, path, check_id, definition_id, first, last, samples=1):
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                'INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?)',
                (check_id, definition_id, 'ok', 'disk_ok', '', first, last, samples, 1),
            )
            conn.commit()
        finally:
            conn.close()

    def test_counterexample_105959_110001(self):
        old = self.cfg(journal='old.sqlite3')
        journal = self.journal(old)
        journal.record(old.checks[0], OK, H10.replace(minute=59, second=59), 1)
        journal.record(old.checks[0], OK, H11.replace(second=1), 1)
        journal.close()
        history = read_history(old.journal_path)
        self.assertEqual(len(history['intervals']), 1)
        self.assertEqual(history['intervals'][0]['samples_count'], 2)
        for moment in (H10, H11):
            got = self.hour(old, moment)
            self.assertEqual((got['precision'], got['reason'], got['groups']),
                             ('unknown', 'interval_spans_utc_hour', None))
        split = self.cfg(split=True, journal='split.sqlite3')
        journal = self.journal(split)
        journal.record(split.checks[0], OK, H10.replace(minute=59, second=59), 1)
        journal.record(split.checks[0], OK, H11.replace(second=1), 1)
        journal.close()
        self.assertEqual(self.hour(split, H10)['groups'][0]['samples_count'], 1)
        self.assertEqual(self.hour(split, H11)['groups'][0]['samples_count'], 1)
        self.assertEqual(self.hour(split, H10)['precision'], 'exact')

    def test_old_journal_mixed_mode_and_real_span(self):
        cfg = self.cfg()
        journal = self.journal(cfg)
        journal.record(cfg.checks[0], OK, H10.replace(minute=59, second=59), 1)
        journal.record(cfg.checks[0], OK, H11.replace(second=1), 1)
        journal.close()
        mixed = self.cfg(split=True)
        journal = self.journal(mixed)
        journal.record(mixed.checks[0], OK, H12, 1)
        journal.record(mixed.checks[0], OK, H12.replace(second=2), 1)
        journal.close()
        self.assertEqual(self.hour(mixed, H11)['reason'], 'interval_spans_utc_hour')
        noon = self.hour(mixed, H12)
        self.assertEqual((noon['precision'], noon['groups'][0]['samples_count']), ('exact', 2))
        self.assertEqual(read_history(mixed.journal_path)['intervals'][-1]['samples_count'], 2)

    def test_zero_samples_and_empty_hour(self):
        cfg = self.cfg(split=True)
        empty = self.hour(cfg, H11)
        self.assertEqual(empty['journal_state'], 'missing')
        journal = self.journal(cfg)
        journal.close()
        blank = self.hour(cfg, H11)
        self.assertEqual((blank['precision'], blank['groups'], blank['reason']), ('exact', [], None))
        journal = self.journal(cfg)
        journal.record(cfg.checks[0], OFF, H11.replace(minute=5), None)
        journal.close()
        zero = self.hour(cfg, H11)
        self.assertEqual(zero['groups'][0]['samples_count'], 0)
        self.assertEqual(zero['groups'][0]['counts']['disabled'], 0)
        other = self.hour(cfg, H11, check_id='absent')
        self.assertEqual(other['groups'], [])

    def test_utc_zones_and_window_bounds(self):
        cfg = self.cfg(split=True)
        journal = self.journal(cfg)
        journal.record(cfg.checks[0], OK, H11, 1)
        journal.record(cfg.checks[0], OK, H11.replace(minute=59, second=59), 1)
        journal.close()
        local = datetime(2026, 11, 12, 21, tzinfo=PLUS10)
        self.assertEqual(self.hour(cfg, local)['groups'][0]['samples_count'], 2)
        self.assertEqual(self.hour(cfg, H10)['groups'], [])
        series = read_hour_series(cfg.journal_path, H11, H12, check_id=cfg.checks[0].id)
        self.assertEqual(len(series['hours']), 1)
        self.assertEqual(series['hours'][0]['hour_end'], stamp(H12))
        with self.assertRaises(ValueError):
            read_hour_counts(cfg.journal_path, datetime(2026, 11, 12, 11))
        with self.assertRaises(ValueError):
            read_hour_counts(cfg.journal_path, H11.replace(minute=1))
        with self.assertRaises(ValueError):
            read_hour_series(cfg.journal_path, H11, H11)
        with self.assertRaises(ValueError):
            read_hour_series(cfg.journal_path, H11, H11 + timedelta(hours=338))
        wide = read_hour_series(cfg.journal_path, H11, H11 + timedelta(hours=337))
        self.assertEqual((wide['precision'], len(wide['hours'])), ('exact', 337))

    def test_foreign_noncanonical_date_is_filtered(self):
        cfg = self.cfg(split=True)
        journal = self.journal(cfg)
        journal.record(cfg.checks[0], OK, H11.replace(minute=10), 1)
        journal.close()
        spec = cfg.checks[0]
        self.insert(cfg.journal_path, 'other', spec.definition_id, 'not-a-stamp', 'also-bad')
        kept = self.hour(cfg, H11)
        self.assertEqual((kept['precision'], kept['groups'][0]['samples_count']), ('exact', 1))
        loose = read_hour_counts(cfg.journal_path, H11, project_id=cfg.project_id)
        self.assertEqual((loose['precision'], loose['reason'], loose['groups']),
                         ('unknown', 'unreadable_timestamp', None))
        self.insert(cfg.journal_path, spec.id, spec.definition_id,
                    '0000-00-00T00:00:00.000000Z', '0000-00-00T00:00:00.000000Z')
        damaged = self.hour(cfg, H11)
        self.assertEqual(damaged['precision'], 'unknown')
        self.assertEqual(read_history(cfg.journal_path, check_id=spec.id)['intervals'][0]['samples_count'], 1)

    def test_config_and_editor_roundtrip(self):
        self.assertFalse(self.cfg().split_utc_hour)
        self.assertTrue(self.cfg(split=True).split_utc_hour)
        self.path.write_text(HEAD + 'split_utc_hour = "yes"\n' + CHECK, encoding='utf-8')
        with self.assertRaises(ConfigError):
            load_config(self.path, require_runtime=False)
        self.cfg()
        session = EditSession.open('core', self.path)
        model = EditorModel(session)
        model.frame.cursor = next(
            i for i, row in enumerate(model.frame.rows) if row.pointer == ('field', 'split_utc_hour'))
        model.handle('enter')
        model.handle('enter')
        self.assertEqual(session.save().status, 'saved')
        self.assertTrue(load_config(self.path, require_runtime=False).split_utc_hour)
        session = EditSession.open('core', self.path)
        session.delete(('field', 'split_utc_hour'))
        self.assertEqual(session.save().status, 'saved')
        self.assertFalse(load_config(self.path, require_runtime=False).split_utc_hour)

    def test_definition_change_keeps_current_hour_readable(self):
        first = self.cfg()
        journal = self.journal(first)
        journal.record(first.checks[0], OK, H10.replace(minute=59, second=59), 1)
        journal.record(first.checks[0], OK, H11.replace(second=1), 1)
        journal.close()
        current = self.cfg(split=True, free=11)
        self.assertNotEqual(first.checks[0].definition_id, current.checks[0].definition_id)
        journal = self.journal(current)
        journal.record(current.checks[0], OK, H11.replace(minute=20), 1)
        journal.close()
        mixed = read_hour_counts(
            current.journal_path, H11, check_id=current.checks[0].id, project_id=current.project_id)
        self.assertEqual(mixed['precision'], 'unknown')
        exact = self.hour(current, H11)
        self.assertEqual((exact['precision'], exact['groups'][0]['samples_count']), ('exact', 1))

    def test_bad_read_and_limit_keep_records(self):
        cfg = self.cfg(split=True)
        journal = self.journal(cfg)
        journal.record(cfg.checks[0], OK, H11.replace(minute=3), 4)
        journal.close()
        before = read_history(cfg.journal_path)
        missing = read_hour_counts(self.root / 'absent.sqlite3', H11)
        self.assertEqual((missing['journal_state'], missing['reason']), ('missing', 'journal_missing'))
        mismatch = self.hour(cfg, H11, project_id='other-project')
        self.assertEqual(mismatch['journal_state'], 'identity_mismatch')
        self.insert(cfg.journal_path, cfg.checks[0].id, cfg.checks[0].definition_id, 'bad', 'worse', 9)
        failed = self.hour(cfg, H11)
        self.assertEqual(failed['precision'], 'unknown')
        after = read_history(cfg.journal_path)
        self.assertEqual(after['intervals'][-1]['samples_count'], before['intervals'][0]['samples_count'])
        self.assertGreaterEqual(len(after['intervals']), len(before['intervals']))

    def test_rollback_does_not_drop_committed_rows(self):
        cfg = self.cfg(split=True)
        journal = self.journal(cfg)
        journal.record(cfg.checks[0], OK, H11.replace(minute=1), 1)
        journal.record(cfg.checks[0], OK, H11.replace(minute=2), 1, commit=False)
        journal.conn.rollback()
        journal.close()
        history = read_history(cfg.journal_path)
        self.assertEqual(len(history['intervals']), 1)
        self.assertEqual(history['intervals'][0]['samples_count'], 1)
        self.cfg()
        original = self.path.read_bytes()
        session = EditSession.open('core', self.path)
        session.set_value(('field', 'split_utc_hour'), True)
        session.reload()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(load_config(self.path, require_runtime=False).split_utc_hour)


if __name__ == '__main__':
    unittest.main()
