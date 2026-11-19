import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from watch_dog.log import ObserverLog
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.rates import RateBook, disk_observations
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.runner import SystemClock, log_profile, run_metrics, slot_to_sample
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

    def test_disk_rates_start_on_the_second_snapshot(self):
        config = self.config(self._only('disk'))
        extended = _DiskSource()

        class Host:
            def read(self):
                raise AssertionError('disk sampling must stay off the host reader')

        store = MetricsStore(config)
        self.addCleanup(store.close)
        run_metrics(
            config, threading.Event(), host=Host(), volumes=self._unused_volumes,
            clock=_Clock(), store=store, extended=extended)
        windows = [row for row in store.windows() if row['metric'] == 'disk.read_bytes_per_second']
        self.assertGreaterEqual(extended.reads, 2)
        self.assertGreaterEqual(len(windows), 1)
        self.assertGreater(windows[0]['value_max'], 0)

    def test_a_failed_disk_sample_is_stored_and_the_loop_continues(self):
        config = self.config(self._only('disk'))

        class Extended:
            def read(self, group, config, at):
                raise RuntimeError('sensor down')

        store = MetricsStore(config)
        self.addCleanup(store.close)
        run_metrics(
            config, threading.Event(), host=HostReading, volumes=self._unused_volumes,
            clock=_Clock(), store=store, extended=Extended())
        latest = {
            (row['metric'], row['target_id']): row
            for row in read_latest(store.config.storage.path)
        }
        failed = latest['disk.read_bytes_per_second', 'host']
        self.assertIsNone(failed['value'])
        self.assertEqual(failed['reason'], 'source_error')
        self.assertGreaterEqual(store.cursor('disk'), 1_000_000)

    def test_slow_smart_poll_does_not_stop_cpu_samples(self):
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
interval_seconds = 1
''')
        entered = threading.Event()
        release = threading.Event()
        calls = {'smart': 0, 'cpu': 0}

        class Host:
            def read(self):
                calls['cpu'] += 1
                return HostReading(cpu_percent=10, cpu_ready=True)

        class Extended:
            def read(self, group, config, at):
                if group != 'smart':
                    return ()
                calls['smart'] += 1
                entered.set()
                release.wait(5)
                return ()

        store = MetricsStore(config)
        self.addCleanup(store.close)
        stop = threading.Event()
        thread = threading.Thread(
            target=run_metrics,
            kwargs={'config': config, 'stop': stop, 'host': Host(), 'volumes': self._unused_volumes,
                    'clock': SystemClock(), 'store': store, 'extended': Extended()},
            daemon=True)
        thread.start()
        self.assertTrue(entered.wait(3), 'smart poll did not start')
        deadline = time.monotonic() + 4
        while calls['cpu'] < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(calls['cpu'], 3)
        self.assertEqual(calls['smart'], 1)
        release.set()
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    @staticmethod
    def _only(name):
        groups = (
            'cpu', 'memory', 'swap', 'volumes', 'disk', 'swap_activity',
            'network', 'cores', 'temperature', 'smart')
        lines = ['[storage]', 'path = "metrics.sqlite3"']
        for group in groups:
            if group == name:
                continue
            lines.append(f'[{group}]')
            lines.append('enabled = false')
        return '\n'.join(lines) + '\n'

    @staticmethod
    def _unused_volumes(_include):
        raise AssertionError('volumes are disabled')


class _Clock:
    def __init__(self):
        self.mono = 0.0
        self.now = 1_000_000.0

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        self.mono += seconds
        self.now += seconds
        if self.mono > 11:
            stop.set()


class _DiskSource:
    def __init__(self):
        self.book = RateBook()
        self.reads = 0

    def read(self, group, config, at):
        self.reads += 1
        devices = [('sda', {
            'read_bytes': 1000 * self.reads,
            'write_bytes': 0,
            'read_time': 0,
            'write_time': 0,
            'read_count': self.reads,
            'write_count': 0,
        })]
        return disk_observations(self.book, devices, at)


if __name__ == '__main__':
    unittest.main()
