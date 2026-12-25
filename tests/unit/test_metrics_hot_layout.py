"""Compact 5 hot-table layout: WITHOUT ROWID rebuild, gaps, refusals, integrity."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, LAYOUT_NAME, METRICS_HISTORY_VIEW, WINDOWS_TRIGGERS, WINDOWS_VIEW,
    _assert_packed_integrity, has_window, register,
)
from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

_CPU = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[disk]
enabled = false
[swap_activity]
enabled = false
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''
_HISTORY = (
    ('host', 0, 1.0), ('cpu:1', 0, 4.0), ('cpu:0', 0, 5.0),
    ('host', 20, 3.0), ('host', 80, 8.0),
)
_SEQUENCE = (
    ('cpu.utilization', 'host', 0, 10),
    ('cpu.utilization', 'host', 20, 10),
    ('cpu.utilization', 'cpu:1', 0, 10),
    ('cpu.utilization', 'cpu:0', 0, 10),
    ('cpu.utilization', 'host', 80, 10),
)
_PAGE = ',\n        '.join(
    f'min{i} REAL, max{i} REAL, sum{i} REAL, cnt{i} INTEGER, ord{i} INTEGER'
    for i in range(HOT_SLOTS))
_SLOTS = ', '.join(f'min{i}, max{i}, sum{i}, cnt{i}, ord{i}' for i in range(HOT_SLOTS))
_MARKS = ', '.join('?' for _ in range(HOT_SLOTS * 5))


def _page_values(slots):
    values, present = [], 0
    for index in range(HOT_SLOTS):
        slot = slots.get(index)
        if slot is None:
            values.extend((None, None, None, None, None))
            continue
        present |= 1 << index
        values.extend(slot)
    return present, values


def _hot_sql(conn):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='window_hot'").fetchone()
    return None if row is None else row[0]


def _hot_pk(conn):
    keyed = [(int(row[5]), row[1]) for row in conn.execute('PRAGMA table_info(window_hot)') if int(row[5])]
    keyed.sort()
    return tuple(name for _pk, name in keyed)


def _object_type(conn, name):
    row = conn.execute('SELECT type FROM sqlite_master WHERE name=?', (name,)).fetchone()
    return None if row is None else row[0]


def _history_points(path):
    return [
        (row['target_id'], int(row['bucket_start']), float(row['min']))
        for row in read_history(path, 'cpu.utilization')
    ]


def _packed_ords(conn):
    rows = []
    for table in ('window_hot', 'window_cold'):
        for slot in range(HOT_SLOTS):
            rows.extend(conn.execute(
                f'''SELECT k.metric, k.target_id, p.base_start + {slot} * p.stride AS bucket_start,
                           p.bucket_seconds, p.ord{slot} AS ord
                    FROM series_keys AS k JOIN {table} AS p ON p.series_id = k.series_id
                    WHERE (p.present & {1 << slot}) != 0'''))
    rows.sort(key=lambda row: int(row['ord']))
    return [(row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']))
            for row in rows]


def _install_public(conn):
    register(conn)
    conn.execute(WINDOWS_VIEW)
    for statement in WINDOWS_TRIGGERS:
        conn.execute(statement)
    conn.execute(METRICS_HISTORY_VIEW)


def _write_compact5(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(f'''
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE series(metric TEXT PRIMARY KEY, unit TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL, profile TEXT NOT NULL);
        CREATE TABLE latest(metric TEXT NOT NULL, target_id TEXT NOT NULL, observed_at INTEGER,
            value REAL, reason TEXT, display_path TEXT, details TEXT, PRIMARY KEY(metric, target_id));
        CREATE TABLE cursors(group_name TEXT PRIMARY KEY, last_slot_start INTEGER NOT NULL);
        CREATE TABLE series_keys(series_id INTEGER PRIMARY KEY, metric TEXT NOT NULL,
            target_id TEXT NOT NULL, UNIQUE(metric, target_id));
        CREATE TABLE window_hot(series_id INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
            base_start INTEGER NOT NULL, stride INTEGER NOT NULL, present INTEGER NOT NULL,
            {_PAGE}, PRIMARY KEY(series_id, bucket_seconds)) WITHOUT ROWID;
        CREATE TABLE window_cold(base_start INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
            series_id INTEGER NOT NULL, stride INTEGER NOT NULL, present INTEGER NOT NULL,
            {_PAGE}, PRIMARY KEY(base_start, bucket_seconds, series_id)) WITHOUT ROWID;
        CREATE INDEX window_cold_by_series ON window_cold(series_id, bucket_seconds, base_start);
    ''')
    conn.executemany('INSERT INTO metadata(key, value) VALUES(?, ?)', (
        ('product_id', PRODUCT_ID), ('schema_version', SCHEMA_VERSION),
        ('layout', LAYOUT_NAME), ('retention_seconds', '100000'), ('window_ord', '5')))
    conn.execute("INSERT INTO series VALUES ('cpu.utilization', 'percent', 10, '[[0, 10], [100, 20]]')")
    conn.execute("INSERT INTO cursors VALUES ('cpu', 80)")
    conn.executemany(
        'INSERT INTO series_keys(series_id, metric, target_id) VALUES (?, ?, ?)',
        ((1, 'cpu.utilization', 'host'), (2, 'cpu.utilization', 'cpu:1'),
         (3, 'cpu.utilization', 'cpu:0')))
    host_present, host_slots = _page_values({0: (1.0, 1.0, 1.0, 1, 1), 2: (3.0, 3.0, 3.0, 1, 2)})
    conn.execute(
        f'INSERT INTO window_hot(series_id, bucket_seconds, base_start, stride, present, {_SLOTS}) '
        f'VALUES (1, 10, 0, 10, ?, {_MARKS})', (host_present, *host_slots))
    for series_id, value, ordinal in ((2, 4.0, 3), (3, 5.0, 4)):
        present, slots = _page_values({0: (value, value, value, 1, ordinal)})
        conn.execute(
            f'INSERT INTO window_hot(series_id, bucket_seconds, base_start, stride, present, {_SLOTS}) '
            f'VALUES (?, 10, 0, 10, ?, {_MARKS})', (series_id, present, *slots))
    cold_present, cold_slots = _page_values({0: (8.0, 8.0, 8.0, 1, 5)})
    conn.execute(
        f'INSERT INTO window_cold(base_start, bucket_seconds, series_id, stride, present, {_SLOTS}) '
        f'VALUES (80, 10, 1, 10, ?, {_MARKS})', (cold_present, *cold_slots))
    _install_public(conn)
    conn.commit()
    sql = _hot_sql(conn)
    conn.close()
    if 'WITHOUT ROWID' not in sql.upper() or 'PRIMARY KEY(series_id, bucket_seconds)' not in sql:
        raise AssertionError('compact 5 fixture is not WITHOUT ROWID')
    return path


def _unkeyed_duplicate_hot(path):
    raw = sqlite3.connect(path)
    raw.row_factory = sqlite3.Row
    for name in ('metrics_history_v1', 'windows'):
        raw.execute(f'DROP VIEW IF EXISTS {name}')
    for name in ('windows_instead_insert', 'windows_instead_delete', 'windows_instead_update'):
        raw.execute(f'DROP TRIGGER IF EXISTS {name}')
    raw.execute(
        f'''CREATE TABLE window_hot_plain(series_id INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
               base_start INTEGER NOT NULL, stride INTEGER NOT NULL, present INTEGER NOT NULL, {_PAGE})''')
    raw.execute('INSERT INTO window_hot_plain SELECT * FROM window_hot')
    raw.execute('DROP TABLE window_hot')
    raw.execute('ALTER TABLE window_hot_plain RENAME TO window_hot')
    raw.execute(
        '''INSERT INTO window_hot(series_id, bucket_seconds, base_start, stride, present,
               min0, max0, sum0, cnt0, ord0) VALUES (1, 10, 0, 10, 1, 9, 9, 9, 1, 99)''')
    _install_public(raw)
    raw.commit()
    raw.close()


class MetricsHotLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hot-layout-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def test_compact5_without_rowid_migrates_and_keeps_gaps_and_sequence(self):
        path = self.root / 'c5.sqlite3'
        _write_compact5(path)
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertIn('WITHOUT ROWID', _hot_sql(raw).upper())
        with self.assertRaises(sqlite3.OperationalError):
            raw.execute('SELECT rowid FROM window_hot').fetchone()
        self.assertEqual(_history_points(path), list(_HISTORY))
        self.assertEqual(_packed_ords(raw), list(_SEQUENCE))
        raw.close()
        store = MetricsStore(self.config('c5.sqlite3'), layout='compact')
        self.addCleanup(store.close)
        self.assertNotIn('WITHOUT ROWID', _hot_sql(store.conn).upper())
        self.assertEqual(_hot_pk(store.conn), ('series_id', 'bucket_seconds'))
        self.assertGreaterEqual(int(store.conn.execute(
            'SELECT rowid FROM window_hot WHERE series_id=1 AND bucket_seconds=10').fetchone()[0]), 1)
        self.assertEqual(_history_points(path), list(_HISTORY))
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        self.assertEqual(
            [row['bucket_start'] for row in read_history(path, 'cpu.utilization', target_id='host')],
            [0, 20, 80])
        self.assertEqual(_packed_ords(store.conn), list(_SEQUENCE))
        self.assertEqual(store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        _assert_packed_integrity(store.conn)
        store.insert_window('cpu.utilization', 'host', 10, 10, 2.0, 2.0, 2.0, 1)
        self.assertEqual(
            [row['bucket_start'] for row in read_history(path, 'cpu.utilization', target_id='host')],
            [0, 10, 20, 80])

    def test_second_open_leaves_ready_hot_table_unchanged(self):
        path = self.root / 'reopen.sqlite3'
        _write_compact5(path)
        first = MetricsStore(self.config('reopen.sqlite3'), layout='compact')
        before, kept = _hot_sql(first.conn), _history_points(path)
        first.close()
        again = MetricsStore(self.config('reopen.sqlite3'), layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(_hot_sql(again.conn), before)
        self.assertEqual(_hot_pk(again.conn), ('series_id', 'bucket_seconds'))
        self.assertIsNone(_object_type(again.conn, 'window_hot_rowid'))
        self.assertEqual(_history_points(path), kept)
        self.assertEqual(_packed_ords(again.conn), list(_SEQUENCE))
        self.assertEqual(again.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_foreign_staging_table_refuses_open_and_keeps_compact5(self):
        path = self.root / 'staging.sqlite3'
        _write_compact5(path)
        raw = sqlite3.connect(path)
        raw.execute('CREATE TABLE window_hot_rowid(note TEXT)')
        raw.execute("INSERT INTO window_hot_rowid(note) VALUES('keep-me')")
        raw.commit()
        raw.close()
        for _ in range(2):
            with self.assertRaises(MetricsStorageError) as raised:
                MetricsStore(self.config('staging.sqlite3'), layout='compact')
            self.assertEqual(str(raised.exception), 'packed hot rebuild is blocked')
        check = sqlite3.connect(path)
        check.row_factory = sqlite3.Row
        self.assertEqual(check.execute('SELECT note FROM window_hot_rowid').fetchone()[0], 'keep-me')
        self.assertIn('WITHOUT ROWID', _hot_sql(check).upper())
        self.assertEqual(_object_type(check, 'windows'), 'view')
        self.assertEqual(_history_points(path), list(_HISTORY))
        check.close()

    def test_primary_key_conflict_is_refused_and_duplicate_pages_block_rebuild(self):
        path = self.root / 'pk.sqlite3'
        _write_compact5(path)
        store = MetricsStore(self.config('pk.sqlite3'), layout='compact')
        self.addCleanup(store.close)
        with self.assertRaises(sqlite3.IntegrityError):
            store.conn.execute(
                '''INSERT INTO window_hot(series_id, bucket_seconds, base_start, stride, present,
                       min0, max0, sum0, cnt0, ord0) VALUES (1, 10, 0, 10, 1, 1, 1, 1, 1, 99)''')
        store.conn.rollback()
        self.assertEqual(_history_points(path), list(_HISTORY))
        store.close()
        dup = self.root / 'dup.sqlite3'
        _write_compact5(dup)
        _unkeyed_duplicate_hot(dup)
        with self.assertRaises(MetricsStorageError) as raised:
            MetricsStore(self.config('dup.sqlite3'), layout='compact')
        self.assertEqual(str(raised.exception), 'packed windows contain a duplicate')
        check = sqlite3.connect(dup)
        check.row_factory = sqlite3.Row
        self.assertEqual(int(check.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0]), 4)
        self.assertEqual(_hot_pk(check), ())
        self.assertEqual(_object_type(check, 'windows'), 'view')
        check.close()

    def test_classic_restore_after_migration_keeps_insertion_sequence(self):
        path = self.root / 'restore.sqlite3'
        _write_compact5(path)
        packed = MetricsStore(self.config('restore.sqlite3'), layout='compact')
        packed.close()
        restored = MetricsStore(self.config('restore.sqlite3'), layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_object_type(restored.conn, 'windows'), 'table')
        rows = [
            (row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']))
            for row in restored.conn.execute(
                'SELECT metric, target_id, bucket_start, bucket_seconds FROM windows ORDER BY rowid')]
        self.assertEqual(rows, list(_SEQUENCE))
        self.assertEqual(_history_points(path), list(_HISTORY))
        self.assertEqual(restored.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')


if __name__ == '__main__':
    unittest.main()
