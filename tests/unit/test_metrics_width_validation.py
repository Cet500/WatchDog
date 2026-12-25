"""Check access to windows with invalid widths.

Supporting: valid reads, classic migrate, C5 reopen, REAL/BLOB bucket_seconds.
Optional: unknown extra table, second C5 reopen. Progress handler bounds SQLite.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, covers_slot, expired_after, expired_head, latest_before,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

_CPU = (
    '[storage]\npath="__DB__"\nretention_seconds=100000\n'
    '[[storage.stages]]\nstart_age_seconds=0\nbucket_seconds=10\n'
    '[[storage.stages]]\nstart_age_seconds=100\nbucket_seconds=20\n'
    '[cpu]\ninterval_seconds=10\n[memory]\nenabled=false\n[swap]\nenabled=false\n'
    '[volumes]\nenabled=false\n[disk]\nenabled=false\n[swap_activity]\nenabled=false\n'
    '[network]\nenabled=false\n[cores]\nenabled=false\n[temperature]\nenabled=false\n'
    '[smart]\nenabled=false\n'
)
_SLOTS = ', '.join(
    f'min{i} REAL, max{i} REAL, sum{i} REAL, cnt{i} INTEGER, ord{i} INTEGER'
    for i in range(HOT_SLOTS))
_COLS = 'series_id, bucket_seconds, base_start, stride, present, ' + ', '.join(
    f'{name}{i}' for i in range(HOT_SLOTS) for name in ('min', 'max', 'sum', 'cnt', 'ord'))
_VIEWS = (
    'windows', 'windows_instead_insert', 'windows_instead_delete',
    'windows_instead_update', 'metrics_history_v1')


class SeriesWidthConsumerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, db_name, layout='compact'):
        kwargs = {} if layout is None else {'layout': layout}
        store = MetricsStore(self.config(db_name), **kwargs)
        self.addCleanup(store.close)
        return store

    def seed(self, db_name):
        store = self.open(db_name)
        store.insert_window('cpu.utilization', 'host', 0, 20, 7, 7, 7, 1)
        store.insert_window('cpu.utilization', 'host', 70, 10, 9, 9, 9, 1)
        return store

    def public_rows(self, conn):
        return [
            (int(row[0]), row[1], float(row[2]), float(row[3]))
            for row in conn.execute(
                'SELECT bucket_start, bucket_seconds, value_min, value_max FROM windows '
                "WHERE metric='cpu.utilization' AND target_id='host' "
                'ORDER BY bucket_start, bucket_seconds')]

    def stored_widths(self, conn):
        found = []
        for table in ('window_hot', 'window_cold'):
            found.extend(
                (table, row[0], row[1]) for row in conn.execute(
                    f'SELECT typeof(bucket_seconds), bucket_seconds FROM {table}'))
        return found

    def guarded(self, conn, fn):
        state = {'n': 0, 'hit': False}

        def progress():
            state['n'] += 1
            if state['n'] > 40000:
                state['hit'] = True
                return 1
            return 0

        conn.set_progress_handler(progress, 50)
        try:
            return 'ok', fn(conn), state
        except Exception as exc:
            return 'err', exc, state
        finally:
            conn.set_progress_handler(None, 0)

    def consumers(self):
        metric, target = 'cpu.utilization', 'host'
        return (
            ('latest_before', lambda conn: latest_before(conn, metric, target, 80)),
            ('expired_head', lambda conn: expired_head(conn, metric, target, 80)),
            ('expired_after', lambda conn: expired_after(conn, metric, target, 0, 0, 80)),
            ('covers_slot', lambda conn: covers_slot(conn, metric, target, 5, 10, 20)),
        )

    def test_valid_compact_consumers_see_stored_windows(self):
        store = self.seed('valid.sqlite3')
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 80)
        self.assertEqual((previous['bucket_start'], previous['value_max']), (70, 9.0))
        self.assertEqual(expired_head(store.conn, 'cpu.utilization', 'host', 80)[:2], (0, 20))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 5, 10, 20))
        history = read_history(store.config.storage.path, 'cpu.utilization', target_id='host')
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds']) for row in history], [(0, 20), (70, 10)])

    def test_classic_migrate_keeps_windows_and_consumers(self):
        classic = self.open('migrate.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 20, 7, 7, 7, 1)
        classic.insert_window('cpu.utilization', 'host', 70, 10, 9, 9, 9, 1)
        kept = [(row['bucket_start'], row['bucket_seconds'], row['value_max'])
                for row in classic.windows()]
        cfg = classic.config
        classic.close()
        packed = MetricsStore(cfg, layout='compact')
        self.addCleanup(packed.close)
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max'])
             for row in packed.windows()], kept)
        self.assertEqual(latest_before(packed.conn, 'cpu.utilization', 'host', 80)['bucket_start'], 70)

    def rewrite_c5(self, path):
        raw = sqlite3.connect(path)
        saved = dict(raw.execute(
            "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name IN "
            "('windows','metrics_history_v1','windows_instead_insert',"
            "'windows_instead_delete','windows_instead_update')"))
        for name in reversed(_VIEWS):
            kind = 'TRIGGER' if 'instead' in name else 'VIEW'
            raw.execute(f'DROP {kind} IF EXISTS {name}')
        raw.execute(
            'CREATE TABLE window_hot_c5(series_id INTEGER NOT NULL, '
            'bucket_seconds INTEGER NOT NULL, base_start INTEGER NOT NULL, '
            f'stride INTEGER NOT NULL, present INTEGER NOT NULL, {_SLOTS}, '
            'PRIMARY KEY(series_id, bucket_seconds)) WITHOUT ROWID')
        raw.execute(f'INSERT INTO window_hot_c5({_COLS}) SELECT {_COLS} FROM window_hot')
        raw.execute('DROP TABLE window_hot')
        raw.execute('ALTER TABLE window_hot_c5 RENAME TO window_hot')
        raw.execute('DROP INDEX IF EXISTS window_cold_by_series')
        raw.execute(
            'CREATE INDEX window_cold_by_series ON window_cold(series_id, bucket_seconds, base_start)')
        for name in _VIEWS:
            if name in saved:
                raw.execute(saved[name])
        raw.commit()
        raw.close()

    def test_c5_file_stays_readable_after_open(self):
        store = self.seed('c5.sqlite3')
        kept, path, cfg = self.public_rows(store.conn), store.config.storage.path, store.config
        store.close()
        self.rewrite_c5(path)
        opened = MetricsStore(cfg)
        self.addCleanup(opened.close)
        self.assertEqual(self.public_rows(opened.conn), kept)
        self.assertEqual(latest_before(opened.conn, 'cpu.utilization', 'host', 80)['bucket_start'], 70)
        opened.close()
        again = MetricsStore(cfg)
        self.addCleanup(again.close)
        self.assertEqual(self.public_rows(again.conn), kept)

    def corrupt(self, db_name, assignment, table='both'):
        store = self.seed(db_name) if table == 'both' else self.open(db_name)
        if table != 'both':
            store.insert_window('cpu.utilization', 'host', 0, 10, 4, 4, 4, 1)
        path, cfg, before = store.config.storage.path, store.config, self.public_rows(store.conn)
        store.close()
        raw = sqlite3.connect(path)
        tables = ('window_hot', 'window_cold') if table == 'both' else (table,)
        for name in tables:
            raw.execute(f'UPDATE {name} SET bucket_seconds={assignment} WHERE bucket_seconds=10')
        raw.commit()
        widths = self.stored_widths(raw)
        raw.close()
        return path, cfg, before, widths

    def assert_corrupt_safe(self, db_name, assignment):
        path, cfg, before, widths = self.corrupt(db_name, assignment)
        store = MetricsStore(cfg)
        self.addCleanup(store.close)
        public = self.public_rows(store.conn)
        self.assertEqual((len(public), self.stored_widths(store.conn)), (len(before), widths))
        self.assertEqual([row for row in public if row[1] == 20], [(0, 20, 7.0, 7.0)])
        for label, fn in self.consumers():
            status, payload, state = self.guarded(store.conn, fn)
            self.assertFalse(state['hit'], f'{db_name}:{label} hung in the packed width walk')
            if status != 'ok':
                continue
            if label == 'latest_before':
                self.assertIsNotNone(payload, f'{label} hid a stored window')
                match = next(row for row in public if row[0] == payload['bucket_start'])
                self.assertEqual(payload['value_max'], match[3])
            elif label == 'expired_head':
                self.assertIsNotNone(payload, f'{label} hid a stored window')
                self.assertIn((payload[0], payload[1]), {(row[0], row[1]) for row in public})
        self.assertEqual((self.stored_widths(store.conn), self.public_rows(store.conn)), (widths, public))
        self.assertEqual(len(read_history(path, 'cpu.utilization', target_id='host')), len(public))

    def test_real_bucket_seconds_cannot_hang_or_drop_windows(self):
        self.assert_corrupt_safe('real-width.sqlite3', '10.5')

    def test_blob_bucket_seconds_cannot_hang_or_drop_windows(self):
        self.assert_corrupt_safe('blob-width.sqlite3', "x'3130'")

    def test_hot_real_width_cannot_silently_normalize(self):
        path, cfg, _before, widths = self.corrupt('hot-real.sqlite3', '10.5', table='window_hot')
        opened = MetricsStore(cfg)
        self.addCleanup(opened.close)
        public = self.public_rows(opened.conn)
        self.assertEqual(public, [(0, 10.5, 4.0, 4.0)])
        status, payload, state = self.guarded(
            opened.conn, lambda conn: latest_before(conn, 'cpu.utilization', 'host', 10))
        self.assertFalse(state['hit'], 'hot-real:latest_before hung')
        if status == 'ok':
            self.assertEqual((payload or {}).get('bucket_start'), 0)
        status, payload, state = self.guarded(
            opened.conn, lambda conn: expired_head(conn, 'cpu.utilization', 'host', 10))
        self.assertFalse(state['hit'], 'hot-real:expired_head hung')
        if status == 'ok':
            self.assertEqual(None if payload is None else payload[:2], (0, 10.5))
        self.assertEqual(self.stored_widths(opened.conn), widths)
        self.assertEqual(len(read_history(path, 'cpu.utilization', target_id='host')), 1)

    def test_unknown_extra_table_is_optional_and_keeps_history(self):
        store = self.seed('extra.sqlite3')
        kept, path, cfg = self.public_rows(store.conn), store.config.storage.path, store.config
        store.close()
        raw = sqlite3.connect(path)
        raw.execute('CREATE TABLE lab_note(note TEXT)')
        raw.execute("INSERT INTO lab_note(note) VALUES('keep')")
        raw.commit()
        raw.close()
        try:
            opened = MetricsStore(cfg)
        except MetricsStorageError:
            check = sqlite3.connect(path)
            self.assertEqual(check.execute('SELECT note FROM lab_note').fetchone()[0], 'keep')
            check.close()
            return
        self.addCleanup(opened.close)
        self.assertEqual(self.public_rows(opened.conn), kept)
        self.assertEqual(opened.conn.execute('SELECT note FROM lab_note').fetchone()[0], 'keep')
