import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from watch_dog.log import ObserverLog
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.runner import log_profile, run_metrics, slot_to_sample
from watch_dog.metrics.sources import HostReading, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStore


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text):
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def test_startup_log_shows_the_effective_profile(self):
        config = self.config('# defaults\n')
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            log_profile(config, ObserverLog(None))
        text = buffer.getvalue()
        self.assertIn('cpu.utilization: age=0s step=5s', text)
        self.assertIn('volume.free: age=0s step=60s', text)
        self.assertIn('age=1296000s step=300s', text)
        self.assertNotIn('volume.free: age=0s step=5s', text)

    def test_skipped_slots_and_clock_rollback_survive_restart(self):
        config = self.config('''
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
''')
        store = MetricsStore(config)
        self.addCleanup(store.close)
        from watch_dog.metrics.sources import Observation
        store.commit_poll('cpu', 1000, 5, 1000, (Observation('cpu.utilization', 1, None),))
        self.assertIsNone(slot_to_sample(900, 5, store.cursor('cpu')))
        self.assertEqual(slot_to_sample(1100, 5, store.cursor('cpu')), 1100)
        store.commit_poll('cpu', 1100, 5, 1100, (Observation('cpu.utilization', 2, None),))
        self.assertEqual(sorted(row['bucket_start'] for row in store.windows()), [1000, 1100])
        store.close()
        restarted = MetricsStore(config)
        self.addCleanup(restarted.close)
        self.assertIsNone(slot_to_sample(1000, 5, restarted.cursor('cpu')))
        self.assertEqual(slot_to_sample(1105, 5, restarted.cursor('cpu')), 1105)

    def test_slow_volume_poll_and_rollup_do_not_stop_cpu_samples(self):
        config = self.config('''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 1
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 1
''')
        entered = threading.Event()
        release = threading.Event()
        calls = {'volumes': 0, 'cpu': 0}

        class Host:
            def read(self):
                calls['cpu'] += 1
                return HostReading(cpu_percent=10, cpu_ready=True, memory_total=1, memory_available=1, swap_total=0, swap_used=0)

        def volumes(_include):
            calls['volumes'] += 1
            entered.set()
            release.wait(5)
            return VolumeCensus(True, None, (VolumeInfo('fs:disk', '/', ('/',), 10, None, True),), ())

        paused = threading.Event()

        def pause():
            paused.set()
            time.sleep(1.5)

        store = MetricsStore(config)
        self.addCleanup(store.close)
        stop = threading.Event()
        thread = threading.Thread(
            target=run_metrics,
            kwargs={'config': config, 'stop': stop, 'host': Host(), 'volumes': volumes,
                    'clock': __import__('watch_dog.metrics.runner', fromlist=['SystemClock']).SystemClock(),
                    'store': store, 'rollup_pause': pause},
            daemon=True)
        thread.start()
        self.assertTrue(entered.wait(3), 'volume poll did not start')
        self.assertTrue(paused.wait(3), 'rollup did not start')
        deadline = time.monotonic() + 4
        while calls['cpu'] < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(calls['cpu'], 3)
        self.assertEqual(calls['volumes'], 1)
        release.set()
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
