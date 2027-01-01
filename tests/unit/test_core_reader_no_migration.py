"""CLI status --compact on a pre-registry Core journal without observed_at."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from watch_dog.cli import main
from watch_dog.config import load_config
from watch_dog.model import stamp

OLD = (
    'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);'
    'CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,'
    ' status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,'
    ' last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER);'
    'CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;'
    'CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=('
    ' SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);')


class CompactOldJournalCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg_path, self.db = self.root / 'watch-dog.toml', self.root / 'history.sqlite3'
        self.cfg_path.write_text(
            'project_id="compactro"\njournal_path="history.sqlite3"\ninterval_seconds=60\n'
            'gap_seconds=120\ntimeout_seconds=5\n[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=10\n',
            encoding='utf-8')
        self.cfg = load_config(self.cfg_path, require_runtime=False)

    def invoke(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['status', '--config', str(self.cfg_path), '--compact'])
        self.assertNotIn('Traceback', err.getvalue())
        return code, json.loads(out.getvalue())

    def names(self):
        return sorted(path.name for path in self.root.iterdir())

    def seed(self, when, wal=False):
        moment, conn = stamp(when), sqlite3.connect(self.db)
        try:
            conn.executescript(OLD)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','compactro')")
            conn.execute('INSERT INTO intervals VALUES (1,?,?,?,?,?,?,?,?,?)',
                         ('disk', self.cfg.checks[0].definition_id, 'ok', 'space_ok', 'kept', moment, moment, 1, 1))
            conn.commit()
            mode = str(conn.execute('PRAGMA journal_mode=' + ('WAL' if wal else 'DELETE')).fetchone()[0]).lower()
            self.assertEqual(mode, 'wal' if wal else 'delete')
        finally:
            conn.close()

    def untouched(self):
        conn = sqlite3.connect(self.db)
        try:
            cols = {row[1] for row in conn.execute('PRAGMA table_info(intervals)')}
            meta = {row[0] for row in conn.execute('SELECT key FROM metadata')}
            names = {row[0] for row in conn.execute('SELECT name FROM sqlite_master')}
            row = conn.execute('SELECT status, detail, samples_count FROM intervals WHERE id=1').fetchone()
        finally:
            conn.close()
        self.assertNotIn('observed_at', cols)
        self.assertNotIn('active_registry', meta)
        self.assertFalse({'active_checks', 'wd_active_latest_v1'} & names)
        self.assertEqual(row, ('ok', 'kept', 1))

    def test_missing_journal_creates_no_db_files(self):
        before = self.names()
        code, data = self.invoke()
        item = data['checks'][0]
        self.assertEqual((code, data['kind'], data['journal_state']), (3, 'watch_dog.compact', 'missing'))
        self.assertEqual((item['observation_state'], item['status'], self.names()), ('missing', None, before))
        self.assertFalse(self.db.exists())

    def test_rollback_old_journal_cli_compact_keeps_bytes_and_dir(self):
        self.seed(datetime.now(timezone.utc))
        before = self.db.read_bytes(), self.names()
        code, data = self.invoke()
        item = data['checks'][0]
        self.assertEqual((code, data['journal_state'], item['observation_state'], item['status']), (0, 'ready', 'fresh', 'ok'))
        self.assertEqual((self.db.read_bytes(), self.names()), before)
        self.untouched()

    def test_stale_ok_on_old_journal_is_not_green(self):
        self.seed(datetime.now(timezone.utc) - timedelta(hours=2))
        before = self.db.read_bytes(), self.names()
        code, data = self.invoke()
        item = data['checks'][0]
        self.assertEqual((code, item['observation_state'], item['status']), (0, 'stale', None))
        self.assertEqual((self.db.read_bytes(), self.names()), before)
        self.untouched()

    def test_reading_old_wal_journal_only_allows_sqlite_sidecars(self):
        self.seed(datetime.now(timezone.utc), wal=True)
        before_bytes, before_names = self.db.read_bytes(), set(self.names())
        code, data = self.invoke()
        item = data['checks'][0]
        self.assertEqual((code, item['observation_state'], item['status']), (0, 'fresh', 'ok'))
        self.assertEqual(self.db.read_bytes(), before_bytes)
        extra = set(self.names()) - before_names
        self.assertTrue(extra <= {self.db.name + '-shm', self.db.name + '-wal'}, extra)
        self.untouched()
