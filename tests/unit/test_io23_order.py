"""Compact history ties and transaction rollback keep classic order and data."""
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore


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


class CompactOrderRollbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def test_history_limit_one_keeps_insertion_tie_across_compact_and_restore(self):
        cfg = self.config('order.sqlite3')
        with MetricsStore(cfg) as store:
            store.commit_poll('cpu', 100, 10, 101, tuple(
                Observation('cpu.utilization', 20.0, None, target, target)
                for target in ('cpu:1', 'cpu:0')))
        seen = []
        for layout in ('classic', 'compact', 'classic'):
            with MetricsStore(cfg, layout=layout):
                rows = read_history(cfg.storage.path, 'cpu.utilization', limit=1)
                seen.append(rows[0]['target_id'])
                newest = read_history(
                    cfg.storage.path, 'cpu.utilization', limit=1, newest=True)
                self.assertEqual(newest[0]['target_id'], 'cpu:0')
        self.assertEqual(seen, ['cpu:1', 'cpu:1', 'cpu:1'])

    def test_rollback_restores_old_window_and_drops_the_new_one(self):
        store = MetricsStore(self.config('rollback-both.sqlite3'), layout='compact')
        self.addCleanup(store.close)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)

        def boom():
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=0")
            store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        rows = [
            (int(row['bucket_start']), float(row['value_max']))
            for row in store.windows()]
        self.assertEqual(rows, [(0, 1.0)])
        store.insert_window('cpu.utilization', 'host', 10, 10, 4, 4, 4, 1)
        self.assertEqual(
            [(int(row['bucket_start']), float(row['value_max'])) for row in store.windows()],
            [(0, 1.0), (10, 4.0)])


if __name__ == '__main__':
    unittest.main()
