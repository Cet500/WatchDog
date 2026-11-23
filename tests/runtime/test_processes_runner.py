import tempfile
import threading
import time
import unittest
from pathlib import Path

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import DockerPoll
from watch_dog.processes.reader import read_sources
from watch_dog.processes.runner import SystemClock, run_processes, slot_to_sample
from watch_dog.processes.sources import ProcessFact, ProcessList, ServiceReport
from watch_dog.processes.storage import ProcessesStore


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text):
        path = self.root / 'watch-dog-processes.toml'
        path.write_text(text, encoding='utf-8')
        return load_processes_config(path, platform='linux')

    def test_skipped_slots_are_not_filled_after_a_restart(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
interval_seconds = 600
[docker]
enabled = false
''')
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        store.publish_census(999_600, 999_600, 'ok', (ProcessFact(1, 1, 'init'),))
        self.assertIsNone(slot_to_sample(1_000_000, 600, store.last_slot('census')))
        self.assertEqual(slot_to_sample(1_000_800, 600, store.last_slot('census')), 1_000_800)
        store.close()
        restarted = ProcessesStore(config)
        self.addCleanup(restarted.close)
        self.assertIsNone(slot_to_sample(999_600, 600, restarted.last_slot('census')))
        self.assertEqual(slot_to_sample(1_000_800, 600, restarted.last_slot('census')), 1_000_800)

    def test_a_hung_docker_poll_and_a_hung_service_lookup_do_not_stop_the_host(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
interval_seconds = 1
timeout_seconds = 5
[census]
interval_seconds = 1
timeout_seconds = 5
[docker]
interval_seconds = 1
timeout_seconds = 5
[[rules]]
id = "nginx"
systemd_unit = "nginx.service"
''')
        entered = {'docker': threading.Event(), 'service': threading.Event()}
        release = threading.Event()
        calls = {'census': 0, 'tracked': 0}

        class Host:
            def list_processes(self, timeout):
                calls['census'] += 1
                return ProcessList('ok', (ProcessFact(1, 1, 'init', memory_bytes=1, cpu_seconds=0.1),), True)

        class Services:
            def lookup(self, units, timeout):
                calls['tracked'] += 1
                entered['service'].set()
                release.wait(5)
                return ServiceReport('ok', {'nginx.service': None, 'docker.service': None})

        class Docker:
            def collect(self, timeout, max_inflight):
                entered['docker'].set()
                release.wait(5)
                return DockerPoll('unavailable', (), 'timeout', False)

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        stop = threading.Event()
        thread = threading.Thread(
            target=run_processes,
            kwargs={'config': config, 'stop': stop, 'host': Host(), 'services': Services(),
                    'docker': Docker(), 'clock': SystemClock(), 'store': store},
            daemon=True)
        thread.start()
        self.assertTrue(entered['docker'].wait(3), 'docker poll did not start')
        self.assertTrue(entered['service'].wait(3), 'service lookup did not start')
        deadline = time.monotonic() + 4
        while calls['census'] < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(calls['census'], 3)
        release.set()
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        states = [row['state'] for row in read_sources(store.config.storage.path, source='census')]
        self.assertGreaterEqual(len(states), 1)
        self.assertIn('ok', states)

    def test_inline_clock_records_only_the_current_slot(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
interval_seconds = 1
[docker]
enabled = false
''')
        seen = {'n': 0}

        class Host:
            def list_processes(self, timeout):
                seen['n'] += 1
                return ProcessList('ok', (ProcessFact(7, 50, 'sleep', cpu_seconds=float(seen['n']), memory_bytes=4),), True)

        class Idle:
            def lookup(self, units, timeout):
                raise AssertionError('no services are configured')

            def collect(self, timeout, max_inflight):
                raise AssertionError('docker is disabled')

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        run_processes(
            config, threading.Event(), host=Host(), services=Idle(), docker=Idle(),
            clock=_Clock(), store=store, inline=True)
        slots = [row['slot_start'] for row in read_sources(store.config.storage.path, source='census')]
        self.assertEqual(slots, sorted(set(slots)))
        self.assertGreaterEqual(len(slots), 2)
        self.assertLess(len(slots), 20)
        self.assertEqual(slots, list(range(slots[0], slots[0] + len(slots))))


class _Clock:
    def __init__(self):
        self.mono = 0.0
        self.now = 1_000_000.0

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        self.mono += max(seconds, 0.2)
        self.now += max(seconds, 0.2)
        if self.mono > 3:
            stop.set()


if __name__ == '__main__':
    unittest.main()
