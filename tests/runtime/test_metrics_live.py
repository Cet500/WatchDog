"""Compare one real collection with the operating system on this machine."""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.runner import SystemClock, run_metrics
from watch_dog.metrics.sources import PsutilHost, read_volumes
from watch_dog.metrics.storage import MetricsStore


class LiveHostTests(unittest.TestCase):
    def test_short_run_matches_cpu_memory_swap_and_local_free_space(self):
        import psutil
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        path = root / 'watch-dog-metrics.toml'
        path.write_text('''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 1
[memory]
interval_seconds = 1
[swap]
interval_seconds = 1
[volumes]
interval_seconds = 1
[smart]
enabled = false
''', encoding='utf-8')
        config = load_metrics_config(path)
        stop = threading.Event()
        timer = threading.Timer(3.2, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with MetricsStore(config) as store:
            run_metrics(config, stop, host=PsutilHost(), volumes=read_volumes, clock=SystemClock(), store=store)
        latest = { (row['metric'], row['target_id']): row for row in read_latest(config.storage.path) }
        cpu = latest['cpu.utilization', 'host']
        self.assertGreaterEqual(cpu['value'], 0)
        self.assertLessEqual(cpu['value'], 100)
        memory = psutil.virtual_memory()
        stored_available = latest['memory.available', 'host']['value']
        stored_used = latest['memory.used', 'host']['value']
        self.assertAlmostEqual(stored_used, memory.total - stored_available, delta=1)
        self.assertLess(abs(stored_available - memory.available), max(memory.total * 0.05, 256 * 1024 * 1024))
        swap = psutil.swap_memory()
        self.assertLess(abs(latest['swap.used', 'host']['value'] - swap.used), max(swap.total * 0.05, 256 * 1024 * 1024) or 1)
        volumes = [row for row in latest.values() if row['metric'] == 'volume.free' and row['value'] is not None]
        self.assertTrue(volumes, 'no local volume was readable')
        import shutil
        compared = False
        for row in volumes:
            try:
                free = shutil.disk_usage(row['display_path']).free
            except OSError:
                continue
            self.assertLess(abs(row['value'] - free), max(free * 0.02, 512 * 1024 * 1024))
            compared = True
        self.assertTrue(compared)
        print('METRICS_LIVE', {
            'cpu': cpu['value'],
            'memory_available': stored_available,
            'swap_used': latest['swap.used', 'host']['value'],
            'volumes': [(row['display_path'], row['value']) for row in volumes],
        })


if __name__ == '__main__':
    unittest.main()
