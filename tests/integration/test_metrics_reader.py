import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import HISTORY_RANGE_SQL, read_history, read_latest, read_series
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore
from watch_dog.storage import connect_database


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text('''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 5
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''', encoding='utf-8')
        self.config = load_metrics_config(path)
        self.store = MetricsStore(self.config)
        self.addCleanup(self.store.close)

    def test_views_distinguish_a_value_a_failure_and_a_gap(self):
        self.assertEqual(read_history(self.config.storage.path, 'cpu.utilization'), [])
        self.store.commit_poll('cpu', 1_000, 5, 1_000, (Observation('cpu.utilization', 4, None),))
        self.store.commit_poll('cpu', 1_020, 5, 1_020, (Observation('cpu.utilization', None, 'source_error'),))
        latest = read_latest(self.config.storage.path)
        self.assertEqual(latest[0]['state'], 'unavailable')
        self.assertIsNone(latest[0]['value'])
        self.assertEqual(latest[0]['reason'], 'source_error')
        history = read_history(self.config.storage.path, 'cpu.utilization', 'host', 900, 1_100, limit=10)
        self.assertEqual([row['bucket_start'] for row in history], [1000])
        self.assertEqual(history[0]['average'], 4)
        self.assertEqual(history[0]['bucket_end'], 1005)
        series = read_series(self.config.storage.path)
        self.assertEqual(series[0]['unit'], 'percent')
        missing = self.root / 'absent.sqlite3'
        with self.assertRaises(MetricsStorageError):
            read_latest(missing)

    def test_reader_cannot_write_and_sees_committed_rows(self):
        self.store.commit_poll('cpu', 1_000, 5, 1_000, (Observation('cpu.utilization', 1, None),))
        conn = connect_database(self.config.storage.path, readonly=True)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.Error):
            conn.execute("INSERT INTO windows VALUES ('cpu.utilization','host',0,5,1,1,1,1)")
        seen = []

        def write_more():
            for index in range(2, 6):
                self.store.commit_poll('cpu', 1000 + index * 5, 5, 1000 + index * 5,
                                       (Observation('cpu.utilization', index, None),))

        thread = threading.Thread(target=write_more)
        thread.start()
        thread.join()
        rows = read_history(self.config.storage.path, 'cpu.utilization', start=0, end=2_000_000_000)
        seen.extend(row['max'] for row in rows)
        self.assertEqual(seen, [1, 2, 3, 4, 5])

    def test_empty_and_reversed_ranges_return_no_window(self):
        self.store.commit_poll('cpu', 1000, 5, 1000, (Observation('cpu.utilization', 4, None),))
        self.assertEqual(read_history(self.config.storage.path, 'cpu.utilization', 'host', 1001, 1001), [])
        self.assertEqual(read_history(self.config.storage.path, 'cpu.utilization', 'host', 1004, 1001), [])
        self.assertEqual(
            [row['bucket_start'] for row in read_history(
                self.config.storage.path, 'cpu.utilization', 'host', 1001, 1004)],
            [1000])
        conn = connect_database(self.config.storage.path, readonly=True)
        self.addCleanup(conn.close)

        def query(start, end):
            return conn.execute(HISTORY_RANGE_SQL, {
                'metric': 'cpu.utilization', 'target_id': 'host', 'start': start, 'end': end, 'limit': 10,
            }).fetchall()

        self.assertEqual(query(1001, 1001), [])
        self.assertEqual(query(1004, 1001), [])
        self.assertEqual([row['bucket_start'] for row in query(1000, 1005)], [1000])

    def test_pressure_public_history_keeps_zero_gap_decrease_and_old_cpu(self):
        from watch_dog.metrics.config import SERIES_BY_GROUP
        from watch_dog.metrics.pressure import parse_pressure

        database = self.root / 'pressure.sqlite3'
        legacy = self.root / 'pressure-legacy.toml'
        legacy.write_text(self._pressure_reader_text(database, 'omit'), encoding='utf-8')
        store = MetricsStore(load_metrics_config(legacy))
        self.addCleanup(store.close)
        path = store.config.storage.path
        store.commit_poll('cpu', 1000, 5, 1000, (Observation('cpu.utilization', 3, None),))
        self.assertFalse(any(row['metric'].startswith('pressure.') for row in read_series(path)))
        store.close()

        enabled = self.root / 'pressure-on.toml'
        enabled.write_text(self._pressure_reader_text(database, 'on'), encoding='utf-8')
        store = MetricsStore(load_metrics_config(enabled))
        self.addCleanup(store.close)
        metric = 'pressure.cpu.some.total_seconds'
        store.commit_poll('pressure', 1000, 5, 1000, self._pressure_reader_points(parse_pressure, 0))
        latest = [row for row in read_latest(path) if row['metric'].startswith('pressure.')]
        self.assertEqual(len(latest), 20)
        self.assertEqual(sum(row['unit'] == 'percent' for row in latest), 15)
        self.assertEqual(sum(row['unit'] == 'seconds' for row in latest), 5)
        self.assertTrue(all(row['target_id'] == 'host' and row['value'] == 0 and row['state'] == 'ok' for row in latest))
        self.assertEqual(sorted(row['metric'] for row in latest), sorted(SERIES_BY_GROUP['pressure']))
        store.commit_poll('pressure', 1005, 5, 1005, self._pressure_reader_points(parse_pressure, 4_000_000))
        store.commit_poll('pressure', 1010, 5, 1010, self._pressure_reader_points(parse_pressure, 1_000_000))
        store.commit_poll(
            'pressure', 1015, 5, 1015,
            tuple(Observation(name, None, 'source_error') for name in SERIES_BY_GROUP['pressure']))
        history = read_history(path, metric, 'host')
        self.assertEqual([row['bucket_start'] for row in history], [1000, 1005, 1010])
        self.assertEqual([row['max'] for row in history], [0, 4, 1])
        failed = next(row for row in read_latest(path) if row['metric'] == metric)
        self.assertIsNone(failed['value'])
        self.assertEqual(failed['reason'], 'source_error')
        self.assertFalse(any(
            row['metric'].startswith('pressure.') and row['metric'].endswith('_per_second')
            for row in read_series(path)))
        self.assertGreaterEqual(store.rollup(1040), 20)
        rolled = read_history(path, metric, 'host')
        parent = next(row for row in rolled if row['bucket_seconds'] == 10)
        self.assertEqual((parent['min'], parent['max'], parent['sum'], parent['count']), (0, 4, 4, 2))
        self.assertEqual(next(row['max'] for row in rolled if row['bucket_start'] == 1010), 1)
        self.assertTrue(all(row['bucket_start'] != 1015 for row in rolled))
        self.assertEqual([row['max'] for row in read_history(path, 'cpu.utilization', 'host')], [3])
        store.close()

        restarted = MetricsStore(load_metrics_config(enabled))
        self.addCleanup(restarted.close)
        self.assertEqual([row['max'] for row in read_history(path, metric, 'host')], [4, 1])
        restarted.close()
        changed = self.root / 'pressure-interval.toml'
        changed.write_text(self._pressure_reader_text(database, 'interval'), encoding='utf-8')
        with self.assertRaises(MetricsStorageError):
            MetricsStore(load_metrics_config(changed))
        disabled = self.root / 'pressure-off.toml'
        disabled.write_text(self._pressure_reader_text(database, 'off'), encoding='utf-8')
        quiet = MetricsStore(load_metrics_config(disabled))
        self.addCleanup(quiet.close)
        self.assertEqual([row['max'] for row in read_history(path, 'cpu.utilization', 'host')], [3])
        self.assertEqual([row['max'] for row in read_history(path, metric, 'host')], [4, 1])
        self.assertIn(metric, {row['metric'] for row in read_series(path)})

    def _pressure_reader_text(self, database, mode):
        lines = [
            '[storage]', f'path = "{database.name}"', 'retention_seconds = 100000',
            '[[storage.stages]]', 'start_age_seconds = 0', 'bucket_seconds = 5',
            '[[storage.stages]]', 'start_age_seconds = 30', 'bucket_seconds = 10',
            '[cpu]', 'interval_seconds = 5',
        ]
        for name in (
                'memory', 'swap', 'volumes', 'disk', 'swap_activity',
                'network', 'cores', 'temperature', 'smart'):
            lines.extend((f'[{name}]', 'enabled = false'))
        if mode == 'on':
            lines.extend(('[pressure]', 'enabled = true', 'interval_seconds = 5'))
        elif mode == 'off':
            lines.extend(('[pressure]', 'enabled = false', 'interval_seconds = 5'))
        elif mode == 'interval':
            lines.extend(('[pressure]', 'enabled = true', 'interval_seconds = 20'))
        elif mode != 'omit':
            raise AssertionError(mode)
        return '\n'.join(lines) + '\n'

    @staticmethod
    def _pressure_reader_points(parse_pressure, total):
        some = f'some avg10=0 avg60=0 avg300=0 total={total}\n'
        both = some + f'full avg10=0 avg60=0 avg300=0 total={total}\n'
        return (
            *parse_pressure('cpu', some + 'full avg10=0 avg60=0 avg300=0 total=0\n'),
            *parse_pressure('memory', both),
            *parse_pressure('io', both))


if __name__ == '__main__':
    unittest.main()
