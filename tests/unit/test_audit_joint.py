"""Joint audit: Core slot rotation with Metrics batch writes.

These cases lock gaps that the separate Core and Metrics audits do not pin:
rotation on a shared fast/slow boundary, inline ignoring the seat limit,
cross-metric rollup batching, and host polls with different group periods.
Temporary SQLite files only. No network and no subprocesses.
"""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from watch_dog.config import load_config
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.runner import _commit_polls, _host_polls
from watch_dog.metrics.sources import HostReading, Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.model import ProbeResult
from watch_dog.runner import MAX_INFLIGHT, check_due, run_daemon


class AutoClock:
    def __init__(self, limit):
        self.now = 0.0
        self.limit = limit

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        if stop.is_set():
            return 'stop'
        self.now += seconds
        if self.now > self.limit:
            stop.set()
            return 'stop'
        return 'due'


class JumpClock:
    """First wait lands on a late monotonic time; the next wait stops the daemon."""

    def __init__(self, late):
        self.now = 0.0
        self.late = late
        self.waits = 0

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        if stop.is_set():
            return 'stop'
        self.waits += 1
        if self.waits == 1:
            self.now = self.late
            return 'due'
        stop.set()
        return 'stop'


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


CPU_MEMORY = '''
[storage]
path = "metrics.sqlite3"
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
interval_seconds = 10
[swap]
enabled = false
[volumes]
enabled = false
'''

CPU5_MEMORY10 = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 5
[memory]
interval_seconds = 10
[swap]
enabled = false
[volumes]
enabled = false
'''


class AuditJointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def core_config(self, checks, name='watch.toml'):
        path = self.root / name
        path.write_text(
            'project_id="audit-joint"\njournal_path="history.sqlite3"\n'
            'interval_seconds=5\ngap_seconds=10\n' + checks,
            encoding='utf-8',
        )
        return load_config(path)

    def disk_checks(self, items):
        return '\n'.join(
            f'[[checks]]\nid="{ident}"\nkind="disk"\npath="."\ninterval_seconds={period}\n'
            for ident, period in items
        )

    def run_inline(self, cfg, clock):
        started = []
        stop = threading.Event()
        run_daemon(
            cfg, stop, clock=clock, inline=True,
            execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            on_start=lambda spec, when: started.append((when, spec.id)),
        )
        return started

    def metrics_config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open_metrics(self, text=CPU_MEMORY, name='watch-dog-metrics.toml'):
        store = MetricsStore(self.metrics_config(text, name))
        self.addCleanup(store.close)
        return store

    def test_slot_contract_marks_fast_every_tick_and_slow_on_even_slots(self):
        cfg = self.core_config(self.disk_checks((('fast', 5), ('slow', 10))))
        fast, slow = cfg.checks
        self.assertTrue(check_due(fast, 0) and check_due(slow, 0))
        self.assertTrue(check_due(fast, 1) and not check_due(slow, 1))
        self.assertTrue(check_due(fast, 2) and check_due(slow, 2))
        self.assertTrue(check_due(fast, 3) and not check_due(slow, 3))

    def test_inline_fast_then_slow_rotates_on_the_shared_tick(self):
        # cursor starts at 0. t=0 starts fast then slow, cursor wraps to 0.
        # t=5 starts only fast, cursor becomes 1. t=10 therefore starts at slow.
        cfg = self.core_config(self.disk_checks((('fast', 5), ('slow', 10))))
        started = self.run_inline(cfg, AutoClock(15))
        self.assertEqual(
            started,
            [
                (0.0, 'fast'), (0.0, 'slow'),
                (5.0, 'fast'),
                (10.0, 'slow'), (10.0, 'fast'),
                (15.0, 'fast'),
            ],
        )

    def test_inline_slow_then_fast_keeps_index_order_when_cursor_wraps(self):
        cfg = self.core_config(
            self.disk_checks((('slow', 10), ('fast', 5))),
            'slow-first.toml',
        )
        started = self.run_inline(cfg, AutoClock(15))
        self.assertEqual(
            started,
            [
                (0.0, 'slow'), (0.0, 'fast'),
                (5.0, 'fast'),
                (10.0, 'slow'), (10.0, 'fast'),
                (15.0, 'fast'),
            ],
        )

    def test_inline_partial_slot_rotates_the_next_shared_boundary(self):
        cfg = self.core_config(
            self.disk_checks((('a', 5), ('b', 5), ('c', 10))),
            'three.toml',
        )
        started = self.run_inline(cfg, AutoClock(15))
        self.assertEqual(
            started,
            [
                (0.0, 'a'), (0.0, 'b'), (0.0, 'c'),
                (5.0, 'a'), (5.0, 'b'),
                (10.0, 'c'), (10.0, 'a'), (10.0, 'b'),
                (15.0, 'a'), (15.0, 'b'),
            ],
        )

    def test_inline_late_wake_runs_only_the_current_slot(self):
        cfg = self.core_config(self.disk_checks((('fast', 5), ('slow', 10))))
        started = self.run_inline(cfg, JumpClock(17))
        self.assertEqual(started, [(0.0, 'fast'), (0.0, 'slow'), (17.0, 'fast')])

    def test_inline_starts_more_checks_than_the_seat_limit_in_one_slot(self):
        items = tuple((f'c{index}', 5) for index in range(MAX_INFLIGHT + 1))
        cfg = self.core_config(self.disk_checks(items), 'five.toml')
        started = self.run_inline(cfg, AutoClock(0))
        self.assertEqual([ident for _when, ident in started], [ident for ident, _period in items])
        self.assertEqual(len(started), MAX_INFLIGHT + 1)

    def test_host_polls_omit_a_group_whose_slot_is_already_stored(self):
        store = self.open_metrics(CPU5_MEMORY10, 'split.toml')
        log = _Log()
        host = SimpleNamespace(read=lambda: HostReading(
            cpu_percent=11, cpu_ready=True, memory_total=10, memory_available=4,
            swap_total=0, swap_used=0))
        groups = (store.config.group('cpu'), store.config.group('memory'))
        first = _host_polls(store, groups, host, 1000, log)
        self.assertEqual([poll[0] for poll in first], ['cpu', 'memory'])
        _commit_polls(store, first, log)
        later = _host_polls(store, groups, host, 1005, log)
        self.assertEqual([poll[0] for poll in later], ['cpu'])
        _commit_polls(store, later, log)
        self.assertEqual(store.cursor('cpu'), 1005)
        self.assertEqual(store.cursor('memory'), 1000)
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest['cpu.utilization', 'host']['value'], 11)
        self.assertEqual(latest['memory.used', 'host']['value'], 6)

    def test_successful_host_batch_stores_cpu_and_memory_without_fallback_logs(self):
        store = self.open_metrics()
        log = _Log()
        polls = (
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),), {}),
            ('memory', 1000, 10, 1000, (
                Observation('memory.available', 4, None),
                Observation('memory.used', 6, None),
            ), {}),
        )
        _commit_polls(store, polls, log)
        self.assertEqual(store.cursor('cpu'), 1000)
        self.assertEqual(store.cursor('memory'), 1000)
        self.assertEqual(log.lines, [])
        self.assertEqual(len(store.windows()), 3)

    def test_rollup_batch_limit_is_shared_across_metrics(self):
        store = self.open_metrics()
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        store.insert_window('memory.used', 'host', 0, 10, 3, 3, 3, 1)
        store.insert_window('memory.used', 'host', 10, 10, 4, 4, 4, 1)
        published = store.rollup(120, batch_limit=1)
        self.assertEqual(published, 1)
        parents = [row for row in store.windows() if row['bucket_seconds'] == 20]
        self.assertEqual([row['metric'] for row in parents], ['cpu.utilization'])
        leftover = [
            row for row in store.windows()
            if row['metric'] == 'memory.used' and row['bucket_seconds'] == 10
        ]
        self.assertEqual(len(leftover), 2)
        self.assertEqual(store.rollup(120, batch_limit=1), 1)
        parents = [row for row in store.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(sorted(row['metric'] for row in parents), ['cpu.utilization', 'memory.used'])

    def test_newer_slot_updates_latest_even_when_the_value_is_unchanged(self):
        store = self.open_metrics()
        point = Observation('cpu.utilization', 11, None)
        store.commit_poll('cpu', 1000, 10, 1000, (point,))
        store.commit_poll('cpu', 1010, 10, 1010, (point,))
        latest = {
            (row['metric'], row['target_id']): row
            for row in read_latest(store.config.storage.path)
        }['cpu.utilization', 'host']
        self.assertEqual(latest['value'], 11)
        self.assertEqual(latest['observed_at'], '1970-01-01T00:16:50Z')
        self.assertEqual(store.cursor('cpu'), 1010)

    def test_core_journal_and_metrics_store_stay_on_separate_files(self):
        cfg = self.core_config(self.disk_checks((('fast', 5), ('slow', 10))), 'joint-core.toml')
        started = self.run_inline(cfg, AutoClock(0))
        self.assertEqual([ident for _when, ident in started], ['fast', 'slow'])
        store = self.open_metrics(CPU_MEMORY, 'joint-metrics.toml')
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 4, None),))
        self.assertTrue(Path(cfg.journal_path).is_file())
        self.assertTrue(Path(store.config.storage.path).is_file())
        self.assertNotEqual(Path(cfg.journal_path).resolve(), Path(store.config.storage.path).resolve())
        self.assertEqual(store.cursor('cpu'), 1000)


if __name__ == '__main__':
    unittest.main()
