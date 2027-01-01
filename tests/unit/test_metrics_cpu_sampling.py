"""Compact host-CPU regressions on _host_polls, _poll_host and run_metrics."""
from collections import namedtuple
from pathlib import Path
import sys, tempfile, threading, unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.runner import _host_polls, _poll_host, run_metrics
from watch_dog.metrics.sources import HostReading, PsutilHost
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

Times = namedtuple('Times', 'user nice system idle iowait irq softirq steal guest guest_nice')
WALL0, TAIL = 1_000_000, ((19.0, 0.0), (20.0, 50.0))
GAP = ((10.0, 2.5), (20.0, 90.0), (30.0, 2.5))
OFF = ''.join(f'[{n}]\nenabled = false\n' for n in (
    'volumes', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'smart', 'pressure'))
def linux(user=0.0, idle=0.0, iowait=0.0, guest=0.0):
    return Times(user, 0.0, 0.0, idle, iowait, 0.0, 0.0, 0.0, guest, 0.0)
class Fake:
    def __init__(self, samples=None, spans=None):
        self.samples = None if samples is None else list(samples)
        self.spans, self.now, self.cpu_calls = spans or (), 0.0, 0
        self.cpu_error = self.memory_error = self.swap_error = None
    def cpu_times(self, percpu=False):
        self.cpu_calls += 1
        if self.cpu_error is not None:
            raise self.cpu_error
        if self.samples is not None:
            item = self.samples.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        busy = prev = 0.0
        for until, rate in self.spans:
            if self.now <= prev:
                break
            piece = min(self.now, until) - prev
            busy += (rate / 100.0) * piece if piece > 0 else 0.0
            prev = until
            if self.now <= until:
                break
        if self.now > prev:
            busy += 0.025 * (self.now - prev)
        return linux(busy, max(self.now - busy, 0.0))
    def virtual_memory(self):
        if self.memory_error is not None: raise self.memory_error
        return type('M', (), {'total': 1000, 'available': 400})()
    def swap_memory(self):
        if self.swap_error is not None: raise self.swap_error
        return type('S', (), {'total': 50, 'used': 10})()

class Log:
    def line(self, _text):
        return None
class Fail:
    def __init__(self, inner, group, slot):
        self._inner, self._group, self._slot, self.config = inner, group, slot, inner.config
    def __getattr__(self, name):
        return getattr(self._inner, name)
    def commit_poll(self, group, slot, interval, observed_at, observations, **options):
        if group == self._group and slot == self._slot:
            raise MetricsStorageError('not stored')
        return self._inner.commit_poll(group, slot, interval, observed_at, observations, **options)
    def commit_polls(self, polls):
        if any(poll[0] == self._group and poll[1] == self._slot for poll in polls):
            raise MetricsStorageError('not stored')
        return self._inner.commit_polls(polls)

class Clock:
    def __init__(self, fake, stop_at):
        self.fake, self.stop_at = fake, stop_at
    def monotonic(self):
        return self.fake.now
    def wall(self):
        return WALL0 + self.fake.now
    def sleep(self, seconds, stop):
        self.fake.now += seconds
        if self.fake.now + 1e-12 >= self.stop_at: stop.set()

class Idle:
    def bind_clock(self, _clock):
        return None
    def read(self, group, _config, _at):
        raise AssertionError(group)
def toml(cpu=10, memory=0, swap=0):
    def block(name, interval):
        return (f'[{name}]\nenabled = true\ninterval_seconds = {interval}\n' if interval
                else f'[{name}]\nenabled = false\n')
    return '[storage]\npath = "metrics.sqlite3"\n' + block('cpu', cpu) + block(
        'memory', memory) + block('swap', swap) + OFF

def rows(store, metric):
    return [row for row in store.windows() if row['metric'] == metric]
def starts(store, metric):
    return [row['bucket_start'] for row in rows(store, metric)]
class CpuSamplingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.original = Path(tmp.name), sys.modules.get('psutil')
        self.addCleanup(self._restore)
    def _restore(self):
        if self.original is None:
            sys.modules.pop('psutil', None)
        else:
            sys.modules['psutil'] = self.original
    def store(self, name, **intervals):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(toml(**intervals), encoding='utf-8')
        opened = MetricsStore(load_metrics_config(path))
        self.addCleanup(opened.close)
        return opened
    def host(self, fake):
        sys.modules['psutil'] = fake
        return PsutilHost()
    def groups(self, store):
        return tuple(g for g in store.config.groups if g.enabled and g.name in ('cpu', 'memory', 'swap'))
    def poll(self, store, host, fake, moment, groups=None):
        if fake is not None and fake.spans:
            fake.now = float(moment)
        _poll_host(store, self.groups(store) if groups is None else groups, host, WALL0 + moment, Log())
    def cpu(self, store):
        return rows(store, 'cpu.utilization')

    def test_tail_window_stays_2_5_on_memory_swap_and_run_metrics(self):
        for side, intervals in (('memory', {'cpu': 20, 'memory': 1}), ('swap', {'cpu': 20, 'swap': 1})):
            fake, store = Fake(spans=TAIL), self.store(side, **intervals)
            host, cpu, other = self.host(fake), store.config.group('cpu'), store.config.group(side)
            self.poll(store, host, fake, 0, (cpu, other))
            self.poll(store, host, fake, 19, (other,))
            self.poll(store, host, fake, 20, (cpu, other))
            self.assertAlmostEqual(self.cpu(store)[0]['value_max'], 2.5)
            self.assertEqual(fake.cpu_calls, 2)
        fake, store = Fake(spans=TAIL), self.store('loop', cpu=20, memory=1)
        run_metrics(store.config, threading.Event(), host=self.host(fake), volumes=_no_volumes,
                    clock=Clock(fake, 20.05), store=store, log=Log(), extended=Idle())
        self.assertAlmostEqual(self.cpu(store)[0]['value_max'], 2.5)
        self.assertNotAlmostEqual(self.cpu(store)[0]['value_max'], 50.0)
    def test_separate_instances_keep_their_own_windows(self):
        fake = Fake(spans=TAIL)
        store_a, store_b = self.store('ia', cpu=20), self.store('ib', cpu=20)
        first, second = self.host(fake), PsutilHost()
        self.poll(store_a, first, fake, 0)
        self.poll(store_b, second, fake, 19)
        self.poll(store_a, first, fake, 20)
        self.poll(store_b, second, fake, 20)
        self.assertAlmostEqual(self.cpu(store_a)[0]['value_max'], 2.5)
        self.assertAlmostEqual(self.cpu(store_b)[0]['value_max'], 50.0)
    def test_skipped_slot_and_clock_rollback_do_not_sample_cpu(self):
        fake, store = Fake(samples=[linux(0, 100), linux(20, 180)]), self.store('skip', cpu=10, memory=5)
        host = self.host(fake)
        self.poll(store, host, fake, 0)
        groups = self.groups(store)
        self.assertEqual(_host_polls(store, groups, host, WALL0 + 4, Log()), [])
        self.assertEqual(_host_polls(store, groups, host, WALL0 - 10, Log()), [])
        self.assertEqual(fake.cpu_calls, 1)
        self.poll(store, host, fake, 10)
        self.assertEqual(starts(store, 'cpu.utilization'), [WALL0 + 10])
        self.assertAlmostEqual(self.cpu(store)[0]['value_max'], 20.0)
    def test_failed_cpu_or_memory_write_keeps_the_other_part(self):
        fake, store = Fake(spans=GAP), self.store('cf', cpu=10, memory=10)
        host = self.host(fake)
        for moment in (0, 10, 20, 30):
            self.poll(Fail(store, 'cpu', WALL0 + 20), host, fake, moment)
        self.assertEqual(starts(store, 'memory.available'), [WALL0, WALL0 + 10, WALL0 + 20, WALL0 + 30])
        self.assertEqual(starts(store, 'cpu.utilization'), [WALL0 + 10, WALL0 + 30])
        self.assertAlmostEqual(self.cpu(store)[-1]['value_max'], 46.25)
        fake, store = Fake(spans=GAP), self.store('mf', cpu=10, memory=10)
        host = self.host(fake)
        for moment in (0, 10, 20, 30):
            self.poll(Fail(store, 'memory', WALL0 + 20), host, fake, moment)
        self.assertEqual(starts(store, 'cpu.utilization'), [WALL0 + 10, WALL0 + 20, WALL0 + 30])
        self.assertAlmostEqual(self.cpu(store)[1]['value_max'], 90.0)
        self.assertAlmostEqual(self.cpu(store)[2]['value_max'], 2.5)
    def test_read_error_keeps_gap_and_neighbor_groups(self):
        fake, store = Fake(spans=GAP), self.store('rd', cpu=10, memory=10, swap=10)
        host = self.host(fake)
        self.poll(store, host, fake, 0)
        self.poll(store, host, fake, 10)
        fake.cpu_error, fake.memory_error = RuntimeError('cpu'), OSError('mem')
        self.poll(store, host, fake, 20)
        fake.cpu_error = fake.memory_error = None
        self.poll(store, host, fake, 30)
        self.assertEqual(starts(store, 'swap.used'), [WALL0, WALL0 + 10, WALL0 + 20, WALL0 + 30])
        self.assertEqual(starts(store, 'memory.available'), [WALL0, WALL0 + 10, WALL0 + 30])
        self.assertAlmostEqual(self.cpu(store)[-1]['value_max'], 46.25)
    def test_warmup_failed_primer_is_not_a_measurement(self):
        fake, store = Fake(spans=((1000.0, 2.5),)), self.store('warm', cpu=10)
        host = self.host(fake)
        self.poll(Fail(store, 'cpu', WALL0), host, fake, 0)
        self.poll(store, host, fake, 10)
        self.assertEqual(self.cpu(store), [])
        self.poll(store, host, fake, 20)
        self.assertAlmostEqual(self.cpu(store)[0]['value_max'], 2.5)
    def test_iowait_guest_and_counter_reset(self):
        fake = Fake(samples=[
            linux(10, 80, 10, 4), linux(20, 80, 20, 8), linux(20, 80, 20, 8),
            linux(5, 40), linux(25, 120)])
        store, host = self.store('mix', cpu=10), self.host(fake)
        for moment in (0, 10, 20, 30, 40):
            self.poll(store, host, fake, moment)
        self.assertAlmostEqual(self.cpu(store)[0]['value_max'], 50.0)
        self.assertAlmostEqual(self.cpu(store)[-1]['value_max'], 20.0)
        self.assertEqual(len(self.cpu(store)), 2)
    def test_plain_host_read_publishes_after_failed_store_and_skips_saved_slot(self):
        class Plain:
            def read(self):
                return HostReading(12.5, True, None, 1000, 400, None, 0, 0, None)
        store, plain = self.store('plain', cpu=10), Plain()
        cpu = (store.config.group('cpu'),)
        _poll_host(Fail(store, 'cpu', WALL0), cpu, plain, WALL0, Log())
        self.assertEqual(self.cpu(store), [])
        self.assertEqual(_host_polls(store, cpu, plain, WALL0, Log())[0][0], 'cpu')
        _poll_host(store, cpu, plain, WALL0 + 10, Log())
        self.assertAlmostEqual(self.cpu(store)[0]['value_max'], 12.5)
        self.assertEqual(_host_polls(store, cpu, plain, WALL0 + 10, Log()), [])
def _no_volumes(_include):
    raise AssertionError('volumes')
