"""read_history must match one SQLite snapshot across concurrent writes.

This checks public rows, order, UTC stamps, newest, after and limit.
It does not inspect SQL text and does not require the reader to issue more
than one statement. A write is injected after every completed reader
statement so a multi-statement compact path cannot skip hot-to-cold, rollup
or restart.
"""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from watch_dog.metrics import reader as metrics_reader
from watch_dog.metrics.compact import HOT_SLOTS
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStore
from watch_dog.storage import connect_database


_OFF = '''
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
''' + _OFF

_PUBLIC = (
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
)


def _utc_stamp(seconds):
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (epoch + timedelta(seconds=int(seconds))).strftime('%Y-%m-%dT%H:%M:%SZ')


def _fingerprint(rows):
    return [tuple(row[name] for name in _PUBLIC) for row in rows]


def _keys(rows):
    return [
        (row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']))
        for row in rows
    ]


class _Materialized:
    def __init__(self, rows):
        self._rows = list(rows)
        self._index = 0

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        rest = self._rows[self._index:]
        self._index = len(self._rows)
        return rest

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row


class _HookedConnection:
    """Finish each reader statement, then optionally commit a real write."""

    def __init__(self, conn, on_statement):
        self._conn = conn
        self._on_statement = on_statement

    def execute(self, sql, args=()):
        rows = self._conn.execute(sql, args).fetchall()
        self._on_statement()
        return _Materialized(rows)

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


class HistorySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def _open(self, db_name, layout):
        store = MetricsStore(self._config(db_name), layout=layout)
        self.addCleanup(store.close)
        mode = str(store.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower()
        self.assertEqual(mode, 'wal')
        return store

    def _fill_hot_tail(self, store):
        # One sealed cold page plus a live hot page of HOT_SLOTS-1 windows.
        for index in range(HOT_SLOTS + HOT_SLOTS - 1):
            value = float(index + 1)
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
        hot = store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0]
        cold = store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0]
        self.assertEqual(int(hot), 1)
        self.assertEqual(int(cold), 1)

    def _fill_rollup_source(self, store):
        for index in range(HOT_SLOTS):
            value = float(index + 1)
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)

    def _assert_public_shape(self, rows):
        keys = _keys(rows)
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), len(set(keys)))
        for row in rows:
            begin = int(row['bucket_start'])
            width = int(row['bucket_seconds'])
            self.assertEqual(int(row['bucket_end']), begin + width)
            self.assertEqual(row['bucket_start_utc'], _utc_stamp(begin))
            self.assertEqual(row['bucket_end_utc'], _utc_stamp(begin + width))
            self.assertEqual(row['average'], row['sum'] / row['count'])

    def _read(self, path, **kwargs):
        rows = read_history(path, 'cpu.utilization', **kwargs)
        self._assert_public_shape(rows)
        return rows

    def _count_statements(self, path, **kwargs):
        seen = {'n': 0}
        real = metrics_reader.connect_database

        def wrapped(db_path, *, readonly=False, check_same_thread=True):
            conn = real(db_path, readonly=readonly, check_same_thread=check_same_thread)
            if not readonly:
                return conn

            def on_statement():
                seen['n'] += 1

            return _HookedConnection(conn, on_statement)

        with patch.object(metrics_reader, 'connect_database', wrapped):
            self._read(path, **kwargs)
        self.assertGreater(seen['n'], 0)
        return seen['n']

    def _read_with_write(self, path, write, inject_after, **kwargs):
        state = {'n': 0, 'fired': False}
        real = metrics_reader.connect_database

        def wrapped(db_path, *, readonly=False, check_same_thread=True):
            conn = real(db_path, readonly=readonly, check_same_thread=check_same_thread)
            if not readonly:
                return conn

            def on_statement():
                state['n'] += 1
                if not state['fired'] and state['n'] == inject_after:
                    state['fired'] = True
                    write()

            return _HookedConnection(conn, on_statement)

        with patch.object(metrics_reader, 'connect_database', wrapped):
            rows = self._read(path, **kwargs)
        return rows, state['fired'], state['n']

    def _assert_one_snapshot(self, label, got, before, after, fired):
        self._assert_public_shape(got)
        got_fp = _fingerprint(got)
        before_fp = _fingerprint(before)
        after_fp = _fingerprint(after)
        if not fired:
            self.assertEqual(got_fp, before_fp, label)
            return
        self.assertIn(
            got_fp, (before_fp, after_fp),
            f'{label}: mixed snapshot keys={_keys(got)} '
            f'before={_keys(before)} after={_keys(after)}')

    def _run_scenario(self, db_name, layout, prepare, write_factory, **kwargs):
        config = self._config(db_name)
        store = MetricsStore(config, layout=layout)
        try:
            self.assertEqual(
                str(store.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
            prepare(store)
            path = config.storage.path
            before = self._read(path, **kwargs)
            statements = self._count_statements(path, **kwargs)
        finally:
            store.close()

        between = 0
        for inject_after in range(0, statements + 1):
            trial = f'{Path(db_name).stem}-{inject_after}.sqlite3'
            trial_store = {'store': None}

            def open_trial():
                trial_store['store'] = MetricsStore(self._config(trial), layout=layout)
                return trial_store['store']

            current = open_trial()
            try:
                prepare(current)
                trial_path = current.config.storage.path
                snap_before = self._read(trial_path, **kwargs)
                self.assertEqual(_fingerprint(snap_before), _fingerprint(before))

                def write():
                    write_factory(trial_store)

                got, fired, seen = self._read_with_write(
                    trial_path, write, inject_after, **kwargs)
                if fired and 0 < inject_after <= seen:
                    between += 1
                if not fired:
                    write()
                snap_after = self._read(trial_path, **kwargs)
                self.assertNotEqual(
                    _fingerprint(snap_before), _fingerprint(snap_after),
                    f'{trial}: concurrent write did not change public history')
                self._assert_one_snapshot(
                    f'{trial} inject_after={inject_after} statements={seen}',
                    got, snap_before, snap_after, fired)
            finally:
                if trial_store['store'] is not None:
                    trial_store['store'].close()

        # Injection after statement 0 happens before the first reader SELECT.
        # Later points land between completed statements when the reader issued
        # more than one. A single-statement reader still has to match a snapshot.
        self.assertGreaterEqual(between, 1)

    def test_compact_history_matches_one_snapshot_when_hot_page_seals(self):
        def prepare(store):
            self._fill_hot_tail(store)

        def seal(trial_store):
            value = float(HOT_SLOTS + HOT_SLOTS)
            trial_store['store'].insert_window(
                'cpu.utilization', 'host', (HOT_SLOTS + HOT_SLOTS - 1) * 10, 10,
                value, value, value, 1)

        queries = (
            {'target_id': 'host', 'start': 0, 'end': 10_000, 'limit': 1000},
            {'target_id': 'host', 'limit': 3, 'newest': True},
            {'target_id': 'host', 'after': (50, 10), 'limit': 10},
            {'limit': 1000},
        )
        for index, query in enumerate(queries):
            with self.subTest(query=query):
                self._run_scenario(
                    f'seal-{index}.sqlite3', 'compact', prepare, seal, **query)

    def test_compact_history_matches_one_snapshot_when_rollup_runs(self):
        def prepare(store):
            self._fill_rollup_source(store)

        def rollup(trial_store):
            published = trial_store['store'].rollup(1_000)
            self.assertGreater(published, 0)

        self._run_scenario(
            'rollup.sqlite3', 'compact', prepare, rollup,
            target_id='host', start=0, end=10_000, limit=1000)

    def test_compact_history_matches_one_snapshot_when_writer_restarts(self):
        config_name = 'restart.sqlite3'

        def prepare(store):
            self._fill_hot_tail(store)

        def restart_and_seal(trial_store):
            store = trial_store['store']
            config = store.config
            store.close()
            store = MetricsStore(config, layout='compact')
            trial_store['store'] = store
            value = float(HOT_SLOTS + HOT_SLOTS)
            store.insert_window(
                'cpu.utilization', 'host', (HOT_SLOTS + HOT_SLOTS - 1) * 10, 10,
                value, value, value, 1)

        self._run_scenario(
            config_name, 'compact', prepare, restart_and_seal,
            target_id='host', limit=1000, newest=True)

    def test_classic_history_matches_one_snapshot_when_a_window_is_inserted(self):
        def prepare(store):
            for index in range(5):
                value = float(index + 1)
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)

        def insert(trial_store):
            trial_store['store'].insert_window(
                'cpu.utilization', 'host', 50, 10, 6.0, 6.0, 6.0, 1)

        self._run_scenario(
            'classic.sqlite3', 'classic', prepare, insert,
            target_id='host', start=0, end=10_000, limit=1000)

    def test_readonly_wal_reader_sees_committed_writer_rows(self):
        store = self._open('baseline.sqlite3', 'compact')
        self._fill_hot_tail(store)
        path = store.config.storage.path
        conn = connect_database(path, readonly=True)
        self.addCleanup(conn.close)
        before = self._read(path, target_id='host')
        store.insert_window(
            'cpu.utilization', 'host', (HOT_SLOTS + HOT_SLOTS - 1) * 10, 10,
            16.0, 16.0, 16.0, 1)
        after = self._read(path, target_id='host')
        self.assertEqual(len(before), HOT_SLOTS + HOT_SLOTS - 1)
        self.assertEqual(len(after), HOT_SLOTS + HOT_SLOTS)
        self.assertEqual(
            int(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0]), 0)
        self.assertEqual(
            int(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0]), 2)
