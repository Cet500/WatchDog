"""Audit findings from 17 November 2026: migration atomicity, log safety, probe classification."""
import io
import json
import os
import sqlite3
import stat
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest

from watch_dog.checks import safe_probe
from watch_dog.cli import main
from watch_dog.config import CheckSpec, Config, ConfigError, load_config
from watch_dog.journal import Journal, JournalError
from watch_dog.reader import read_history
from watch_dog.runner import run_once


BASE_COLUMNS = '''
 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('ok','warn','fail')),
 reason_code TEXT NOT NULL, detail TEXT NOT NULL,
 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
 samples_count INTEGER NOT NULL, duration_ms INTEGER'''
EXTRA = {
    1: '',
    2: ', duration_min_ms INTEGER, duration_max_ms INTEGER, duration_sum_ms INTEGER, duration_min_at TEXT, duration_max_at TEXT',
    3: ', duration_min_ms INTEGER, duration_max_ms INTEGER, duration_sum_ms INTEGER, duration_min_at TEXT, duration_max_at TEXT, max_gap_ms INTEGER, clock_reversed INTEGER',
    4: ', duration_min_ms INTEGER, duration_max_ms INTEGER, duration_sum_ms INTEGER, duration_min_at TEXT, duration_max_at TEXT, max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL',
}


def write_old(path, version):
    conn = sqlite3.connect(path)
    try:
        conn.executescript(f'''
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE intervals({BASE_COLUMNS}{EXTRA[version]});
            CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,
             PRIMARY KEY(source_id,row_id));
            CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
            CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
             SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
        ''')
        conn.execute("INSERT INTO metadata VALUES ('schema_version',?),('project_id','demo')", (str(version),))
        conn.execute('''INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms)
            VALUES (7,'web','legacy','fail','timeout','old', '2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',2,40)''')
        conn.execute("INSERT INTO imports VALUES ('legacy',7,'digest','{\"status\":\"fail\"}')")
        conn.commit()
    finally:
        conn.close()


def deny_append(path, workspace):
    """Make an existing file refuse append for this process, including POSIX root."""
    os.chmod(path, stat.S_IREAD)
    try:
        with path.open('ab'):
            blocked = False
    except OSError:
        blocked = True

    def restore():
        if hasattr(os, 'geteuid') and os.geteuid() != 0 and state['dropped']:
            os.seteuid(0)
            os.setegid(0)
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)

    state = {'dropped': False}
    if blocked:
        return restore
    import pwd
    user = pwd.getpwnam('nobody')
    os.chmod(workspace, 0o777)
    for child in workspace.rglob('*'):
        if child.is_dir():
            os.chmod(child, 0o777)
    os.chown(path, user.pw_uid, user.pw_gid)
    os.chmod(path, 0o444)
    os.setegid(user.pw_gid)
    os.seteuid(user.pw_uid)
    state['dropped'] = True
    return restore


def open_journal(path):
    spec = CheckSpec('web', 'http', True, 5, None, 'legacy', {})
    return Journal(Config('demo', path, 300, 600, (spec,)))


class MigrationAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_schemas_1_to_4_keep_rows_ids_imports_and_fail(self):
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                path = self.root / f'v{version}.db'
                write_old(path, version)
                journal = open_journal(path)
                self.addCleanup(journal.close)
                self.assertEqual(journal.conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '5')
                self.assertEqual(journal.conn.execute('PRAGMA quick_check').fetchone()[0], 'ok')
                row = journal.conn.execute('SELECT id,status,reason_code,samples_count FROM intervals').fetchone()
                self.assertEqual(tuple(row), (7, 'fail', 'timeout', 2))
                self.assertEqual(journal.conn.execute('SELECT raw_json FROM imports').fetchone()[0], '{"status":"fail"}')
                self.assertIsNotNone(journal.conn.execute("SELECT name FROM sqlite_master WHERE type='view' AND name='wd_intervals_v1'").fetchone())
                history = read_history(path)
                self.assertEqual(history['intervals'][0]['status'], 'fail')
                self.assertEqual(history['intervals'][0]['id'], 7)
                journal.close()

    def test_interrupted_migration_rolls_back_and_retries(self):
        path = self.root / 'interrupt.db'
        write_old(path, 1)
        original = Journal._ensure_status_values

        def stop(self, conn):
            original(self, conn)
            raise sqlite3.OperationalError('interrupted migration')

        with patch.object(Journal, '_ensure_status_values', stop):
            with self.assertRaises(JournalError):
                open_journal(path)
        conn = sqlite3.connect(path)
        try:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            self.assertNotIn('intervals_next', names)
            self.assertIn('wd_intervals_v1', names)
            self.assertEqual(conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '1')
            self.assertEqual(conn.execute('SELECT id,status,reason_code FROM intervals').fetchone(), (7, 'fail', 'timeout'))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM imports').fetchone()[0], 1)
        finally:
            conn.close()
        journal = open_journal(path)
        self.addCleanup(journal.close)
        self.assertEqual(journal.conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '5')
        self.assertEqual(tuple(journal.conn.execute('SELECT id,status FROM intervals').fetchone()), (7, 'fail'))
        self.assertIsNone(journal.conn.execute("SELECT name FROM sqlite_master WHERE name='intervals_next'").fetchone())

    def test_existing_intervals_next_is_not_deleted(self):
        path = self.root / 'partial.db'
        write_old(path, 1)
        conn = sqlite3.connect(path)
        try:
            conn.execute('CREATE TABLE intervals_next(id INTEGER PRIMARY KEY, note TEXT)')
            conn.execute("INSERT INTO intervals_next VALUES (9,'keep-me')")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(JournalError):
            open_journal(path)
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute('SELECT id,status FROM intervals').fetchone(), (7, 'fail'))
            self.assertEqual(conn.execute('SELECT note FROM intervals_next').fetchone()[0], 'keep-me')
            self.assertEqual(conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '1')
        finally:
            conn.close()

    def test_interrupted_create_retries_cleanly(self):
        path = self.root / 'fresh.db'
        spec = CheckSpec('web', 'disk', True, 5, None, 'def', {'path': '.'})
        cfg = Config('demo', path, 300, 600, (spec,))
        original = Journal._in_transaction

        def stop(self, conn, work):
            def wrapped():
                work()
                raise sqlite3.OperationalError('interrupted create')
            return original(self, conn, wrapped)

        with patch.object(Journal, '_in_transaction', stop):
            with self.assertRaises(JournalError):
                Journal(cfg)
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0], 0)
        finally:
            conn.close()
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        self.assertEqual(journal.conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '5')
        self.assertEqual(journal.conn.execute('PRAGMA quick_check').fetchone()[0], 'ok')


class LogPathAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write_config(self, journal, log, name='watch-dog.toml'):
        path = self.root / name
        path.write_text(
            'project_id="audit"\n'
            f'journal_path={json.dumps(journal)}\n'
            f'log_path={json.dumps(log)}\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=0\nmin_free_bytes=0\n',
            encoding='utf-8')
        return path

    def test_resolved_collisions_do_not_change_protected_files(self):
        journal = self.root / 'data' / 'watch-dog.sqlite3'
        journal.parent.mkdir()
        journal.write_bytes(b'protected-journal')
        (journal.parent / 'watch-dog.sqlite3-wal').write_bytes(b'protected-wal')
        lock = Path(str(journal) + '.lock')
        lock.write_bytes(b'protected-lock')
        cases = [
            ('data/watch-dog.sqlite3', 'data/watch-dog.sqlite3', journal),
            ('data/watch-dog.sqlite3', 'nested/../data/watch-dog.sqlite3', journal),
            (str(journal), 'data/watch-dog.sqlite3', journal),
            ('data/watch-dog.sqlite3', str(journal), journal),
            ('data/watch-dog.sqlite3', 'data/watch-dog.sqlite3-wal', journal.parent / 'watch-dog.sqlite3-wal'),
            ('data/watch-dog.sqlite3', 'data/watch-dog.sqlite3-shm', None),
            ('data/watch-dog.sqlite3', 'data/watch-dog.sqlite3.lock', lock),
            ('data/watch-dog.sqlite3', 'watch-dog.toml', self.root / 'watch-dog.toml'),
        ]
        for journal_text, log_text, protected in cases:
            with self.subTest(log=log_text):
                config = self.write_config(journal_text, log_text)
                before = {item: item.read_bytes() for item in (journal, lock, journal.parent / 'watch-dog.sqlite3-wal', config)}
                with self.assertRaises(ConfigError) as caught:
                    load_config(config)
                self.assertIn('log_path', str(caught.exception))
                for item, content in before.items():
                    self.assertEqual(item.read_bytes(), content)
                self.assertFalse((journal.parent / 'watch-dog.sqlite3-shm').exists())
                if protected is not None and protected.exists():
                    self.assertIn(protected.read_bytes(), before.values())

    def test_file_aliases_are_rejected_when_the_os_allows_them(self):
        journal = self.root / 'data' / 'watch-dog.sqlite3'
        journal.parent.mkdir()
        journal.write_bytes(b'protected-journal')
        checked = []
        for name, make in (('hardlink', os.link), ('symlink', os.symlink)):
            link = self.root / name
            try:
                make(journal, link)
            except OSError:
                continue
            config = self.write_config('data/watch-dog.sqlite3', str(link), name=f'{name}.toml')
            before = journal.read_bytes()
            with self.assertRaises(ConfigError):
                load_config(config)
            self.assertEqual(journal.read_bytes(), before)
            checked.append(name)
        self.assertTrue(checked, 'neither hard links nor symlinks could be created')

    def test_readonly_existing_log_is_rejected_without_changing_it(self):
        log = self.root / 'observer.log'
        log.write_bytes(b'keep-log')
        config = self.write_config('data/watch-dog.sqlite3', 'observer.log')
        restore = deny_append(log, self.root)
        err = io.StringIO()
        try:
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = main(['config-check', '--config', str(config), '--json'])
        finally:
            restore()
        self.assertEqual(code, 2)
        self.assertNotIn('Traceback', err.getvalue())
        self.assertEqual(log.read_bytes(), b'keep-log')
        self.assertFalse((self.root / 'data' / 'watch-dog.sqlite3').exists())

    def test_log_failure_after_start_does_not_stop_observations(self):
        log = self.root / 'observer.log'
        log.write_bytes(b'keep-log')
        config = self.write_config('data/journal.db', 'observer.log')
        loaded = load_config(config)
        restore = deny_append(log, self.root)
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                results = run_once(loaded)
        finally:
            restore()
        self.assertEqual(results[0]['status'], 'ok')
        self.assertIn('watch-dog: log unavailable', err.getvalue())
        self.assertIn('watch-dog: pass', err.getvalue())
        self.assertEqual(log.read_bytes(), b'keep-log')
        history = read_history(loaded.journal_path)
        self.assertEqual(history['intervals'][0]['samples_count'], 1)

    def test_write_error_keeps_stdout_json_and_exit_zero(self):
        log = self.root / 'observer.log'
        log.write_text('keep-log', encoding='utf-8')
        config = self.write_config('data/journal.db', 'observer.log')
        real = Path.open

        def broken(self, mode='r', *args, **kwargs):
            if Path(self).resolve() == log.resolve() and mode == 'a':
                raise OSError('flush failed')
            return real(self, mode, *args, **kwargs)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(Path, 'open', broken), redirect_stdout(out), redirect_stderr(err):
            code = main(['once', '--config', str(config), '--json'])
        self.assertEqual(code, 0, err.getvalue())
        self.assertNotIn('Traceback', err.getvalue())
        self.assertIn('watch-dog: log unavailable', err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['results'][0]['status'], 'ok')
        self.assertNotIn('watch-dog:', out.getvalue())
        self.assertEqual(log.read_text(encoding='utf-8'), 'keep-log')

    def test_storage_handler_returns_3_when_log_note_fails(self):
        journal = self.root / 'data' / 'broken.db'
        journal.parent.mkdir()
        journal.write_bytes(b'not a database')
        log = self.root / 'observer.log'
        log.write_bytes(b'keep-log')
        config = self.write_config('data/broken.db', 'observer.log')

        def explode(self, message):
            raise OSError('log down')

        out, err = io.StringIO(), io.StringIO()
        with patch('watch_dog.log.ObserverLog.note', explode), redirect_stdout(out), redirect_stderr(err):
            code = main(['once', '--config', str(config), '--json'])
        self.assertEqual(code, 3)
        self.assertNotIn('Traceback', err.getvalue())
        self.assertIn('storage/execution error', err.getvalue())
        self.assertEqual(log.read_bytes(), b'keep-log')


class ReaderLogAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def config(self, journal):
        path = self.root / 'watch-dog.toml'
        path.write_text(
            'project_id="audit"\n'
            f'journal_path={json.dumps(journal)}\n'
            'log_path="logs/observer.log"\n'
            '[[checks]]\nid="disk"\nkind="disk"\n',
            encoding='utf-8')
        return path

    def invoke(self, command):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([command, '--config', str(self.config_path), '--json'])
        self.assertNotIn('Traceback', err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def assert_log_untouched(self):
        self.assertFalse((self.root / 'logs').exists())

    def test_status_and_history_do_not_create_a_log(self):
        self.config_path = self.config('missing.db')
        code, out, err = self.invoke('status')
        self.assertEqual(code, 3, err)
        self.assertEqual(json.loads(out)['journal_state'], 'missing')
        code, out, err = self.invoke('history')
        self.assertEqual(code, 3, err)
        self.assertEqual(json.loads(out)['journal_state'], 'missing')
        self.assert_log_untouched()

        journal = self.root / 'other.db'
        conn = sqlite3.connect(journal)
        try:
            conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','someone-else')")
            conn.execute('CREATE TABLE intervals(id INTEGER PRIMARY KEY)')
            conn.commit()
        finally:
            conn.close()
        self.config_path = self.config('other.db')
        code, out, err = self.invoke('status')
        self.assertEqual(code, 3, err)
        self.assertEqual(json.loads(out)['journal_state'], 'identity_mismatch')
        code, _, err = self.invoke('history')
        self.assertEqual(code, 3, err)
        self.assertIn('storage/execution error', err)
        self.assert_log_untouched()

        broken = self.root / 'broken.db'
        broken.write_bytes(b'not a database')
        kept = self.root / 'logs'
        kept.mkdir()
        (kept / 'observer.log').write_bytes(b'already-there')
        self.config_path = self.config('broken.db')
        code, _, err = self.invoke('history')
        self.assertEqual(code, 3, err)
        code, out, err = self.invoke('status')
        self.assertEqual(code, 3, err)
        self.assertEqual(json.loads(out)['journal_state'], 'broken')
        self.assertEqual((kept / 'observer.log').read_bytes(), b'already-there')


class ProbeClassificationAuditTests(unittest.TestCase):
    def test_unexpected_probe_exception_is_unknown_without_its_text(self):
        with patch('watch_dog.checks.probe', side_effect=RuntimeError('CANARY_SECRET')):
            result = safe_probe('disk', {'path': '.', 'min_free_bytes': 0, 'min_free_pct': 0}, 1)
        self.assertEqual(result.status, 'unknown')
        self.assertEqual(result.reason_code, 'probe_error')
        self.assertNotIn('CANARY_SECRET', result.detail)

    def test_classified_timeout_stays_fail_and_bad_heartbeat_stays_fail(self):
        with patch('watch_dog.checks.probe', side_effect=TimeoutError('slow')):
            result = safe_probe('http', {'url': 'http://example.invalid'}, 1)
        self.assertEqual(result.status, 'fail')
        self.assertEqual(result.reason_code, 'timeout')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'heartbeat.json'
            path.write_text('invalid', encoding='utf-8')
            beat = safe_probe('heartbeat', {'path': str(path)}, 1)
        self.assertEqual(beat.status, 'fail')
        self.assertEqual(beat.reason_code, 'probe_error')

    def test_old_fail_row_is_not_relabelled_when_a_new_probe_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / 'history.db'
            write_old(journal, 1)
            config = root / 'watch-dog.toml'
            config.write_text(
                'project_id="demo"\njournal_path="history.db"\n'
                '[[checks]]\nid="web"\nkind="disk"\npath="."\nmin_free_pct=0\nmin_free_bytes=0\n',
                encoding='utf-8')
            loaded = load_config(config)
            with patch('watch_dog.checks.probe', side_effect=RuntimeError('CANARY')):
                err = io.StringIO()
                with redirect_stderr(err):
                    results = run_once(loaded)
            self.assertEqual(results[0]['status'], 'unknown')
            self.assertNotIn('CANARY', results[0]['detail'])
            rows = read_history(journal)['intervals']
            statuses = {item['status'] for item in rows}
            self.assertIn('fail', statuses)
            self.assertIn('unknown', statuses)
            old = next(item for item in rows if item['status'] == 'fail')
            self.assertEqual(old['id'], 7)
            self.assertEqual(old['reason_code'], 'timeout')


if __name__ == '__main__':
    unittest.main()
