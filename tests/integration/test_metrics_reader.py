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


if __name__ == '__main__':
    unittest.main()
