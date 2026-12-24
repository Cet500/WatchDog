"""Packed-page integrity: layout detection, copy cursor, slots, ordinals, restore.

A compact file that cannot rebuild a classic ``windows`` table is refused.
The classic table stays the source of truth until the last swap transaction.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    COPY_BATCH, LAYOUT_NAME, MIGRATE_NAME, CompactError, _assert_packed_integrity,
    abort_migration, begin_migration, classic_pending, copy_classic_batch,
    detect_layout, finish_migration, restore_classic,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore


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


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


class CompactIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, body, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(body.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, body, db_name, layout='compact'):
        kwargs = {} if layout is None else {'layout': layout}
        store = MetricsStore(self.config(body, db_name), **kwargs)
        self.addCleanup(store.close)
        return store

    def raw(self, path):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        return conn

    def fill_classic(self, db_name, rows):
        store = self.open(_CPU, db_name, layout='classic')
        store.insert_windows(rows)
        path = store.config.storage.path
        kept = _windows(store.windows())
        store.close()
        return path, kept

    def test_detect_layout_classic_migrating_and_compact(self):
        classic = self.open(_CPU, 'detect-classic.sqlite3', layout='classic')
        self.assertEqual(detect_layout(classic.conn), 'classic')
        classic.close()
        packed = self.open(_CPU, 'detect-compact.sqlite3')
        self.assertEqual(detect_layout(packed.conn), 'compact')
        path = packed.config.storage.path
        packed.close()
        path, _kept = self.fill_classic(
            'detect-migrating.sqlite3',
            (('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1),))
        raw = self.raw(path)
        begin_migration(raw)
        self.assertEqual(detect_layout(raw), 'migrating')

    def test_token_none_with_packed_tables_is_unsupported(self):
        store = self.open(_CPU, 'token-none.sqlite3')
        path = store.config.storage.path
        store.close()
        raw = self.raw(path)
        raw.execute("DELETE FROM metadata WHERE key='layout'")
        raw.commit()
        with self.assertRaises(CompactError) as raised:
            detect_layout(raw)
        self.assertEqual(str(raised.exception), 'unsupported metrics layout')

    def test_migrating_without_classic_windows_is_unsupported(self):
        path, _kept = self.fill_classic(
            'migrate-nowindows.sqlite3',
            (('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1),))
        raw = self.raw(path)
        begin_migration(raw)
        raw.execute('DROP TABLE windows')
        raw.commit()
        with self.assertRaises(CompactError):
            detect_layout(raw)

    def test_copy_cursor_missing_zero_and_corrupt_values(self):
        path, _kept = self.fill_classic(
            'cursor.sqlite3',
            (('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1),
             ('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)))
        raw = self.raw(path)
        begin_migration(raw)
        raw.execute("DELETE FROM metadata WHERE key='layout_copy'")
        self.assertEqual(copy_classic_batch(raw, 1), 1)
        raw.execute("UPDATE metadata SET value='nope' WHERE key='layout_copy'")
        with self.assertRaises(CompactError) as raised:
            copy_classic_batch(raw, 1)
        self.assertEqual(str(raised.exception), 'compact copy cursor is corrupt')
        raw.execute("UPDATE metadata SET value='-3' WHERE key='layout_copy'")
        with self.assertRaises(CompactError):
            copy_classic_batch(raw, 1)

    def test_copy_skips_already_packed_rows_and_stops_at_the_batch_limit(self):
        rows = tuple(
            ('cpu.utilization', 'host', index * 10, 10, 1.0, float(index), float(index), 1)
            for index in range(COPY_BATCH + 1))
        path, kept = self.fill_classic('batch-copy.sqlite3', rows)
        raw = self.raw(path)
        begin_migration(raw)
        first = copy_classic_batch(raw, COPY_BATCH)
        self.assertEqual(first, COPY_BATCH)
        self.assertGreater(classic_pending(raw), 0)
        second = copy_classic_batch(raw, COPY_BATCH)
        self.assertEqual(second, 1)
        self.assertEqual(classic_pending(raw), 0)
        self.assertEqual(copy_classic_batch(raw, COPY_BATCH), 0)
        raw.execute("UPDATE metadata SET value='0' WHERE key='layout_copy'")
        self.assertEqual(copy_classic_batch(raw, COPY_BATCH), 0)
        self.assertEqual(classic_pending(raw), 0)
        finish_migration(raw)
        raw.commit()
        self.assertEqual(detect_layout(raw), 'compact')
        raw.close()
        store = self.open(_CPU, 'batch-copy.sqlite3', layout=None)
        self.assertEqual(_windows(store.windows()), kept)

    def test_copy_rejects_a_non_finite_classic_window(self):
        path, _kept = self.fill_classic(
            'classic-inf.sqlite3',
            (('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1),))
        raw = self.raw(path)
        raw.execute(
            "UPDATE windows SET value_max=? WHERE bucket_start=0", (float('inf'),))
        raw.commit()
        begin_migration(raw)
        with self.assertRaises(CompactError) as raised:
            copy_classic_batch(raw, 10)
        self.assertEqual(str(raised.exception), 'classic window is corrupt')

    def test_finish_migration_refuses_remaining_classic_windows(self):
        path, kept = self.fill_classic(
            'pending.sqlite3',
            (('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1),
             ('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)))
        raw = self.raw(path)
        begin_migration(raw)
        self.assertEqual(copy_classic_batch(raw, 1), 1)
        with self.assertRaises(CompactError) as raised:
            finish_migration(raw)
        self.assertEqual(str(raised.exception), 'classic windows remain after compact copy')
        abort_migration(raw)
        raw.commit()
        raw.close()
        stayed = self.open(_CPU, 'pending.sqlite3', layout='classic')
        self.assertEqual(_windows(stayed.windows()), kept)

    def test_healthy_packed_pages_pass_integrity(self):
        store = self.open(_CPU, 'healthy.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 2)
        store.insert_window('cpu.utilization', 'host', 5, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
        _assert_packed_integrity(store.conn)

    def _corrupt(self, db_name, mutate):
        store = self.open(_CPU, db_name)
        for index in range(8):
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10,
                float(index + 1), float(index + 1), float(index + 1), 1)
        store.insert_window('cpu.utilization', 'host', 5, 10, 9, 9, 9, 1)
        path = store.config.storage.path
        store.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        mutate(raw)
        raw.commit()
        raw.close()
        return path

    def test_integrity_refuses_missing_tables_orphan_pages_and_bad_metadata(self):
        def drop_hot(raw):
            raw.execute('DROP TABLE window_hot')

        path = self._corrupt('miss-hot.sqlite3', drop_hot)
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        with self.assertRaises(CompactError) as raised:
            _assert_packed_integrity(raw)
        self.assertEqual(str(raised.exception), 'packed metrics pages are missing')
        raw.close()

        def orphan(raw):
            raw.execute('DELETE FROM series_keys')

        path = self._corrupt('orphan.sqlite3', orphan)
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        with self.assertRaises(CompactError) as raised:
            _assert_packed_integrity(raw)
        self.assertEqual(str(raised.exception), 'packed page has no series')
        raw.close()

        cases = (
            ('present0.sqlite3', "UPDATE window_cold SET present=0 WHERE present=255",
             'packed page metadata is corrupt'),
            ('present256.sqlite3', "UPDATE window_cold SET present=256 WHERE present=255",
             'packed page metadata is corrupt'),
            ('stride.sqlite3',
             "UPDATE window_cold SET stride=11 WHERE bucket_seconds=10 AND present=255",
             'packed page metadata is corrupt'),
            ('width.sqlite3', "UPDATE window_cold SET bucket_seconds=0 WHERE present=255",
             'packed page metadata is corrupt'),
            ('hotgrid.sqlite3',
             "UPDATE window_cold SET base_start=10 WHERE present=255 AND base_start=0",
             'packed page grid is corrupt'),
            ('coldgrid.sqlite3', "UPDATE window_cold SET present=3 WHERE base_start=5",
             'packed page grid is corrupt'),
        )
        for db_name, sql, message in cases:
            path = self._corrupt(db_name, lambda raw, statement=sql: raw.execute(statement))
            raw = sqlite3.connect(path)
            raw.row_factory = sqlite3.Row
            with self.assertRaises(CompactError) as raised:
                _assert_packed_integrity(raw)
            self.assertEqual(str(raised.exception), message, db_name)
            raw.close()

    def test_integrity_refuses_corrupt_slots_duplicates_and_ordinals(self):
        cases = (
            ('nullslot.sqlite3', "UPDATE window_cold SET min0=NULL WHERE present=255",
             'packed window slot is corrupt'),
            ('count0.sqlite3', "UPDATE window_cold SET cnt0=0 WHERE present=255",
             'packed window slot is corrupt'),
            ('ord0.sqlite3', "UPDATE window_cold SET ord0=0 WHERE present=255",
             'packed window slot is corrupt'),
            ('infslot.sqlite3', "UPDATE window_cold SET max0=1e309 WHERE present=255",
             'packed window slot is corrupt'),
            ('dupord.sqlite3', "UPDATE window_cold SET ord1=ord0 WHERE present=255",
             'packed window ordinal is corrupt'),
        )
        for db_name, sql, message in cases:
            path = self._corrupt(db_name, lambda raw, statement=sql: raw.execute(statement))
            raw = sqlite3.connect(path)
            raw.row_factory = sqlite3.Row
            with self.assertRaises(CompactError) as raised:
                _assert_packed_integrity(raw)
            self.assertEqual(str(raised.exception), message, db_name)
            raw.close()

        def duplicate_window(raw):
            row = raw.execute(
                'SELECT series_id FROM series_keys WHERE metric=? AND target_id=?',
                ('cpu.utilization', 'host')).fetchone()
            raw.execute(
                '''INSERT INTO window_hot(
                       series_id, bucket_seconds, base_start, stride, present,
                       min0, max0, sum0, cnt0, ord0)
                   VALUES(?, 10, 0, 10, 1, 1, 1, 1, 1, 99)''',
                (int(row['series_id']),))

        path = self._corrupt('dupwin.sqlite3', duplicate_window)
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        with self.assertRaises(CompactError) as raised:
            _assert_packed_integrity(raw)
        self.assertEqual(str(raised.exception), 'packed windows contain a duplicate')
        raw.close()

    def test_restore_classic_refuses_a_classic_file_and_a_corrupt_compact_file(self):
        classic = self.open(_CPU, 'restore-classic.sqlite3', layout='classic')
        with self.assertRaises(CompactError) as raised:
            restore_classic(classic.conn)
        self.assertEqual(str(raised.exception), 'metrics layout is not compact')
        path = self._corrupt(
            'restore-bad.sqlite3',
            lambda raw: raw.execute("UPDATE window_cold SET cnt0=0 WHERE present=255"))
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(_CPU, 'restore-bad.sqlite3'), layout='classic')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertEqual(
            raw.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(
            raw.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'view')
        raw.close()
        stayed = self.open(_CPU, 'restore-bad.sqlite3', layout='compact')
        self.assertEqual(stayed._layout, 'compact')

    def test_restore_rebuilds_classic_rows_in_ordinal_order(self):
        packed = self.open(_CPU, 'restore-ok.sqlite3')
        packed.insert_window('cpu.utilization', 'host', 0, 20, 1, 40, 8, 2)
        packed.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 4, 2)
        packed.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
        kept = _windows(packed.windows())
        path = packed.config
        packed.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        self.assertEqual(_windows(restored.windows()), kept)
        rowids = [
            int(row[0]) for row in restored.conn.execute(
                '''SELECT rowid FROM windows
                   WHERE metric='cpu.utilization' AND target_id='host' AND bucket_start=0
                   ORDER BY rowid''')]
        widths = [
            int(row[0]) for row in restored.conn.execute(
                '''SELECT bucket_seconds FROM windows
                   WHERE metric='cpu.utilization' AND target_id='host' AND bucket_start=0
                   ORDER BY rowid''')]
        self.assertEqual(widths, [20, 10])
        self.assertEqual(rowids, sorted(rowids))
        self.assertIsNone(restored.conn.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone())


if __name__ == '__main__':
    unittest.main()
