"""Last stored interval of a check is the row with the greatest id."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp

UTC = timezone.utc
AT = datetime(2026, 11, 12, 10, tzinfo=UTC)
OK = ProbeResult('ok', 'up', 'live')


class JournalLastRowInvariantTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'j.sqlite3'
        self.spec = CheckSpec('web', 'disk', True, 5, None, 'cur', {})
        self.journal = Journal(Config('demo', self.path, 300, 600, (self.spec,)))
        self.addCleanup(self.journal.close)
        self.db = sqlite3.connect(self.path, timeout=2)
        self.addCleanup(self.db.close)

    def put(self, ident, check_id, definition, minutes, detail):
        value = stamp(AT + timedelta(minutes=minutes))
        self.db.execute(
            'INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,'
            'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (ident, check_id, definition, 'ok', 'up', detail, value, value, 1, 1))

    def last_web(self):
        return self.journal.conn.execute(
            'SELECT id,definition_id,samples_count,detail,last_checked_at FROM intervals '
            'WHERE check_id=? ORDER BY id DESC LIMIT 1', ('web',)).fetchone()

    def fill_other(self, start, stop):
        for ident in range(start, stop):
            self.put(ident, 'disk', 'other', 0, 'x')
        self.db.commit()

    def test_max_id_survives_mixed_defs_gaps_window_rollback_and_external_write(self):
        self.put(1, 'web', 'old-a', 8, 'late-a')
        self.put(2, 'web', 'old-b', 1, 'early-b')
        self.db.commit()
        self.assertEqual(self.journal.last_detail('web'), 'early-b')
        old_b = replace(self.spec, definition_id='old-b')
        self.journal.record(old_b, OK, AT + timedelta(minutes=2), 1)
        row = self.last_web()
        self.assertEqual((row['id'], row['definition_id'], row['samples_count']), (2, 'old-b', 2))

        self.db.execute('DELETE FROM intervals WHERE id=1')
        self.db.commit()
        self.assertIsNone(self.journal.conn.execute(
            "SELECT 1 FROM intervals WHERE definition_id='old-a'").fetchone())
        self.assertEqual(self.journal.last_detail('web'), 'live')
        self.put(5, 'web', 'old-b', 3, 'gapped')
        self.db.commit()
        self.assertEqual(self.journal.last_detail('web'), 'gapped')

        self.put(6, 'web', 'cur', 4, 'far')
        self.db.commit()
        self.fill_other(7, 77)
        self.assertEqual(self.journal.conn.execute('SELECT MAX(id) FROM intervals').fetchone()[0] - 6, 70)
        self.assertEqual(self.journal.last_detail('web'), 'far')
        self.journal.record(self.spec, OK, AT + timedelta(minutes=5), 1)
        row = self.last_web()
        self.assertEqual((row['id'], row['samples_count'], row['detail']), (6, 2, 'live'))

        self.put(77, 'web', 'cur', 6, 'bound')
        self.db.commit()
        self.fill_other(78, 142)
        self.assertEqual(self.journal.conn.execute('SELECT MAX(id) FROM intervals').fetchone()[0] - 77, 64)
        self.assertEqual(self.journal.last_detail('web'), 'bound')
        self.journal.record(self.spec, OK, AT + timedelta(minutes=7), 1)
        row = self.last_web()
        self.assertEqual((row['id'], row['samples_count']), (77, 2))

        before = (row['samples_count'], row['detail'])
        self.journal.record(self.spec, OK, AT + timedelta(minutes=8), 1, commit=False)
        self.assertEqual(self.last_web()['samples_count'], 3)
        self.journal.conn.rollback()
        row = self.last_web()
        self.assertEqual((row['samples_count'], row['detail']), before)

        moved = stamp(AT + timedelta(minutes=20))
        self.db.execute('UPDATE intervals SET last_checked_at=?, detail=? WHERE id=77', (moved, 'ext'))
        self.db.commit()
        self.assertEqual(self.journal.last_detail('web'), 'ext')
        self.journal.record(self.spec, OK, AT + timedelta(minutes=21), 1)
        row = self.last_web()
        self.assertEqual((row['id'], row['samples_count'], row['detail']), (77, 3, 'live'))
        self.assertEqual(self.journal.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
