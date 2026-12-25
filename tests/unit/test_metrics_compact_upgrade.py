"""Reopen existing Compact databases and validate unexpected schemas."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, SERIES_BLOCK, CompactError, ensure_hot_rowid, latest_before, list_windows,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

_OFF = '[swap]\nenabled=false\n[volumes]\nenabled=false\n[disk]\nenabled=false\n[swap_activity]\nenabled=false\n[network]\nenabled=false\n[cores]\nenabled=false\n[temperature]\nenabled=false\n[smart]\nenabled=false\n'
_CPU = '[storage]\npath="__DB__"\nretention_seconds=100000\n[[storage.stages]]\nstart_age_seconds=0\nbucket_seconds=10\n[[storage.stages]]\nstart_age_seconds=100\nbucket_seconds=20\n[cpu]\ninterval_seconds=10\n[memory]\nenabled=false\n' + _OFF
_PAGE = 'series_id, bucket_seconds, base_start, stride, present, ' + ', '.join(
    f'{field}{index}' for index in range(HOT_SLOTS) for field in ('min', 'max', 'sum', 'cnt', 'ord'))
_SLOTS = ', '.join(
    f'{kind}{index} {decl}' for index in range(HOT_SLOTS)
    for kind, decl in (('min', 'REAL'), ('max', 'REAL'), ('sum', 'REAL'), ('cnt', 'INTEGER'), ('ord', 'INTEGER')))


def _drop_public(conn):
    for kind, name in (
            ('VIEW', 'metrics_history_v1'), ('TRIGGER', 'windows_instead_insert'),
            ('TRIGGER', 'windows_instead_delete'), ('TRIGGER', 'windows_instead_update'),
            ('VIEW', 'windows')):
        conn.execute(f'DROP {kind} IF EXISTS {name}')
    conn.execute('CREATE VIEW windows AS SELECT 1 AS metric')


def _halt_after(conn, limit=80):
    hits = {'n': 0}

    def progress():
        hits['n'] += 1
        return 1 if hits['n'] > limit else 0

    conn.set_progress_handler(progress, 50)


class CompactUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, db_name):
        store = MetricsStore(self.config(db_name), layout='compact')
        self.addCleanup(store.close)
        return store

    def fill(self, store):
        for width in (10, 20):
            for index in range(HOT_SLOTS):
                store.insert_window(
                    'cpu.utilization', 'host', index * width, width,
                    float(index + 1), float(index + 1), float(index + 1), 1)
        store.insert_window('cpu.utilization', 'host', 160, 10, 8, 8, 8, 1)

    def rewrite_c5(self, path, extra_hot=None, extra_index=False, cold_index='c5'):
        conn = sqlite3.connect(path)
        _drop_public(conn)
        conn.execute(
            f'''CREATE TABLE window_hot_c5(
                series_id INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
                base_start INTEGER NOT NULL, stride INTEGER NOT NULL,
                present INTEGER NOT NULL, {_SLOTS},
                PRIMARY KEY(series_id, bucket_seconds)) WITHOUT ROWID''')
        conn.execute(f'INSERT INTO window_hot_c5({_PAGE}) SELECT {_PAGE} FROM window_hot')
        conn.execute('DROP TABLE window_hot')
        conn.execute('ALTER TABLE window_hot_c5 RENAME TO window_hot')
        if extra_hot:
            conn.execute(f'ALTER TABLE window_hot ADD COLUMN {extra_hot} INTEGER')
        if extra_index:
            conn.execute('CREATE INDEX window_hot_extra ON window_hot(base_start)')
        conn.execute('DROP INDEX IF EXISTS window_cold_by_series')
        if cold_index == 'c5':
            conn.execute(
                'CREATE INDEX window_cold_by_series ON window_cold(series_id, bucket_seconds, base_start)')
        elif cold_index == 'odd':
            conn.execute('CREATE INDEX window_cold_by_series ON window_cold(series_id)')
        conn.commit()
        conn.close()

    def test_compact5_reopen_roundtrip_and_width_walk(self):
        store = self.open('c5.sqlite3')
        self.fill(store)
        before = [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in store.windows()]
        path = store.config.storage.path
        store.close()
        self.rewrite_c5(path)
        again = self.open('c5.sqlite3')
        hot_sql = again.conn.execute("SELECT sql FROM sqlite_master WHERE name='window_hot'").fetchone()[0]
        self.assertNotIn('WITHOUT ROWID', hot_sql.upper())
        index_sql = again.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='window_cold_by_series'").fetchone()[0]
        compact = ''.join(index_sql.split()).lower()
        self.assertIn(f'series_id/{SERIES_BLOCK}', compact)
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in again.windows()],
            before)
        self.assertEqual(len(read_history(path, 'cpu.utilization', target_id='host')), len(before))
        self.assertEqual(latest_before(again.conn, 'cpu.utilization', 'host', 170)['bucket_start'], 160)
        widths = [int(row[0]) for row in again.conn.execute(
            'SELECT DISTINCT bucket_seconds FROM window_cold ORDER BY bucket_seconds')]
        self.assertEqual(widths, [10, 20])
        self.assertEqual(len(list_windows(again.conn)), len(before))
        again.insert_window('cpu.utilization', 'host', 170, 10, 4, 4, 4, 1)
        self.assertEqual(again.windows()[-1]['bucket_start'], 170)

    def test_hot_lookup_uses_series_key_not_cold_index(self):
        store = self.open('hot-plan.sqlite3')
        self.fill(store)
        plan = ' '.join(str(row[-1]) for row in store.conn.execute(
            'EXPLAIN QUERY PLAN SELECT rowid FROM window_hot WHERE series_id=? AND bucket_seconds=?',
            (1, 10)))
        self.assertNotIn('window_cold_by_series', plan)

    def test_corrupt_width_raises_without_hanging(self):
        store = self.open('corrupt.sqlite3')
        self.fill(store)
        store.conn.execute('UPDATE window_cold SET bucket_seconds=5.5 WHERE bucket_seconds=10')
        store.conn.commit()
        _halt_after(store.conn)
        with self.assertRaises(CompactError):
            latest_before(store.conn, 'cpu.utilization', 'host', 170)
        stored = store.conn.execute(
            'SELECT typeof(bucket_seconds), bucket_seconds FROM window_cold '
            'WHERE typeof(bucket_seconds)=\'real\' LIMIT 1').fetchone()
        self.assertEqual((stored[0], stored[1]), ('real', 5.5))
        store.conn.execute("UPDATE window_cold SET bucket_seconds=x'3130' WHERE typeof(bucket_seconds)='real'")
        store.conn.commit()
        _halt_after(store.conn)
        with self.assertRaises(CompactError):
            latest_before(store.conn, 'cpu.utilization', 'host', 170)
        self.assertEqual(
            store.conn.execute(
                "SELECT typeof(bucket_seconds) FROM window_cold "
                "WHERE typeof(bucket_seconds)='blob' LIMIT 1").fetchone()[0],
            'blob')

    def test_unknown_hot_schema_is_refused_before_drop(self):
        store = self.open('hot-extra.sqlite3')
        self.fill(store)
        path = store.config.storage.path
        store.close()
        self.rewrite_c5(path, extra_hot='extra_note')
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config('hot-extra.sqlite3'), layout='compact')
        raw = sqlite3.connect(path)
        self.assertIn('extra_note', [row[1] for row in raw.execute('PRAGMA table_info(window_hot)')])
        self.assertGreaterEqual(raw.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 1)
        raw.close()
        store = self.open('hot-index.sqlite3')
        self.fill(store)
        path = store.config.storage.path
        store.close()
        self.rewrite_c5(path, extra_index=True)
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config('hot-index.sqlite3'), layout='compact')
        raw = sqlite3.connect(path)
        self.assertIn('window_hot_extra', {
            row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")})
        raw.close()

    def test_foreign_or_unknown_cold_index_is_refused_before_drop(self):
        store = self.open('cold-odd.sqlite3')
        self.fill(store)
        path = store.config.storage.path
        store.close()
        self.rewrite_c5(path, cold_index='odd')
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config('cold-odd.sqlite3'), layout='compact')
        raw = sqlite3.connect(path)
        sql = raw.execute("SELECT sql FROM sqlite_master WHERE name='window_cold_by_series'").fetchone()[0]
        self.assertIn('series_id)', ''.join(sql.split()))
        raw.close()
        store = self.open('cold-foreign.sqlite3')
        self.fill(store)
        path = store.config.storage.path
        store.close()
        conn = sqlite3.connect(path)
        _drop_public(conn)
        conn.execute('DROP INDEX IF EXISTS window_cold_by_series')
        conn.execute('CREATE TABLE leftover(x INTEGER)')
        conn.execute('CREATE INDEX window_cold_by_series ON leftover(x)')
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config('cold-foreign.sqlite3'), layout='compact')
        raw = sqlite3.connect(path)
        self.assertEqual(raw.execute(
            "SELECT tbl_name FROM sqlite_master WHERE name='window_cold_by_series'").fetchone()[0],
            'leftover')
        raw.close()

    def test_hot_rebuild_requires_a_transaction(self):
        store = self.open('hot-tx.sqlite3')
        self.fill(store)
        path = store.config.storage.path
        store.close()
        self.rewrite_c5(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        with self.assertRaises(CompactError):
            ensure_hot_rowid(conn)
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='window_hot'").fetchone()[0]
        self.assertIn('WITHOUT ROWID', sql.upper())
        conn.close()


if __name__ == '__main__':
    unittest.main()
