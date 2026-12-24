"""Independent Processes coverage for the psutil host adapter."""
from types import SimpleNamespace
from unittest.mock import mock_open, patch
import unittest

from watch_dog.processes.config import ProcessesConfigError
from watch_dog.processes.sources import (
    START_TOLERANCE_US, ProcessFact, PsutilHost, require_psutil, same_start,
)


class _Times:
    def __init__(self, user, system):
        self.user = user
        self.system = system


class _Memory:
    def __init__(self, rss):
        self.rss = rss


class FakeProc:
    def __init__(self, pid, created, *, name='svc', exe='/usr/bin/svc', ppid=1,
                 threads=2, user=0.25, system=0.05, rss=4096,
                 read_bytes=11, write_bytes=22, io_error=None, start_error=None,
                 name_error=None, io_value=None):
        self.pid = pid
        self._created = created
        self._name = name
        self._exe = exe
        self._ppid = ppid
        self._threads = threads
        self._user = user
        self._system = system
        self._rss = rss
        self._read = read_bytes
        self._write = write_bytes
        self._io_error = io_error
        self._start_error = start_error
        self._name_error = name_error
        self._io_value = io_value

    def create_time(self):
        if self._start_error is not None:
            raise self._start_error
        return self._created

    def name(self):
        if self._name_error is not None:
            raise self._name_error
        return self._name

    def exe(self):
        return self._exe

    def ppid(self):
        return self._ppid

    def num_threads(self):
        return self._threads

    def cpu_times(self):
        return _Times(self._user, self._system)

    def memory_info(self):
        return _Memory(self._rss)

    def io_counters(self):
        if self._io_error is not None:
            raise self._io_error
        if self._io_value is not None:
            return self._io_value
        return SimpleNamespace(read_bytes=self._read, write_bytes=self._write)


def _iter_factory(procs, cache=None):
    cache = {} if cache is None else cache

    def process_iter():
        for proc in procs:
            cached = cache.get(proc.pid)
            if cached is None:
                cache[proc.pid] = proc
                cached = proc
            yield cached

    def cache_clear():
        cache.clear()

    process_iter.cache_clear = cache_clear
    process_iter.cache = cache
    return process_iter


class PsutilHostListTests(unittest.TestCase):
    def test_linux_walk_records_disk_and_cgroup_from_the_live_process(self):
        proc = FakeProc(41, 1_700_000_000.25, name='metrics', write_bytes=48)
        iterator = _iter_factory((proc,))
        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup',
                      return_value=('0::/system.slice/watch-dog-metrics.service',
                                    'watch-dog-metrics.service', True)):
            listed = PsutilHost().list_processes(5)
        self.assertEqual(listed.state, 'ok')
        self.assertTrue(listed.cgroup_complete)
        fact = listed.processes[0]
        self.assertEqual(fact.pid, 41)
        self.assertEqual(fact.started_us, 1_700_000_000_250_000)
        self.assertEqual(fact.cpu_seconds, 0.30)
        self.assertEqual(fact.memory_bytes, 4096)
        self.assertEqual((fact.read_bytes, fact.write_bytes), (11, 48))
        self.assertTrue(fact.disk_confirmed)
        self.assertEqual(fact.unit, 'watch-dog-metrics.service')

    def test_windows_walk_does_not_treat_io_counters_as_disk(self):
        proc = FakeProc(7, 10.0, io_error=AssertionError('disk must stay unread'))
        iterator = _iter_factory((proc,))
        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'win32'):
            listed = PsutilHost().list_processes(5)
        fact = listed.processes[0]
        self.assertEqual(listed.state, 'ok')
        self.assertTrue(listed.cgroup_complete)
        self.assertIsNone(fact.read_bytes)
        self.assertIsNone(fact.write_bytes)
        self.assertFalse(fact.disk_confirmed)
        self.assertIsNone(fact.unit)

    def test_missing_start_time_is_a_hole_and_not_an_absence(self):
        broken = FakeProc(3, 1.0, start_error=OSError('gone'))
        negative = FakeProc(4, -1.0)
        kept = FakeProc(5, 2.0)
        iterator = _iter_factory((broken, negative, kept))
        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'win32'):
            listed = PsutilHost().list_processes(5)
        self.assertEqual(listed.state, 'partial')
        self.assertEqual([item.pid for item in listed.processes], [5])

    def test_unreadable_optional_fields_keep_the_instance(self):
        proc = FakeProc(9, 3.5, name_error=PermissionError('denied'))
        iterator = _iter_factory((proc,))
        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup', return_value=(None, None, False)):
            listed = PsutilHost().list_processes(5)
        self.assertEqual(listed.state, 'ok')
        self.assertFalse(listed.cgroup_complete)
        self.assertEqual(listed.processes[0].name, '')
        self.assertEqual(listed.processes[0].pid, 9)

    def test_non_integer_linux_disk_counters_are_unconfirmed(self):
        proc = FakeProc(8, 4.0, io_value=SimpleNamespace(read_bytes=1.5, write_bytes=2))
        iterator = _iter_factory((proc,))
        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup',
                      return_value=('0::/system.slice/a.service', 'a.service', True)):
            listed = PsutilHost().list_processes(5)
        fact = listed.processes[0]
        self.assertFalse(fact.disk_confirmed)
        self.assertIsNone(fact.write_bytes)

    def test_timeout_returns_the_prefix_and_marks_cgroup_incomplete(self):
        procs = (FakeProc(1, 1.0), FakeProc(2, 2.0), FakeProc(3, 3.0))
        iterator = _iter_factory(procs)
        ticks = iter((100.0, 100.0, 100.05, 100.20))

        def monotonic():
            return next(ticks)

        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup',
                      return_value=('0::/system.slice/a.service', 'a.service', True)), \
                patch('watch_dog.processes.sources.time.monotonic', monotonic):
            listed = PsutilHost().list_processes(0.1)
        self.assertEqual(listed.state, 'partial')
        self.assertEqual(listed.detail, 'timeout')
        self.assertFalse(listed.cgroup_complete)
        self.assertEqual([item.pid for item in listed.processes], [1, 2])

    def test_iterator_failure_is_unavailable_not_an_empty_host(self):
        def process_iter():
            raise RuntimeError('psutil failed')

        with patch('psutil.process_iter', process_iter):
            listed = PsutilHost().list_processes(5)
        self.assertEqual(listed.state, 'unavailable')
        self.assertEqual(listed.processes, ())
        self.assertEqual(listed.detail, 'source_error')
        self.assertFalse(listed.cgroup_complete)

    def test_linux_partial_walk_cannot_claim_complete_cgroups(self):
        procs = (FakeProc(1, 1.0, start_error=OSError('gone')), FakeProc(2, 2.0))
        iterator = _iter_factory(procs)
        with patch('psutil.process_iter', iterator), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup',
                      return_value=('0::/system.slice/a.service', 'a.service', True)):
            listed = PsutilHost().list_processes(5)
        self.assertEqual(listed.state, 'partial')
        self.assertFalse(listed.cgroup_complete)
        self.assertEqual([item.pid for item in listed.processes], [2])

    def test_cache_clear_drops_a_reused_pid_before_the_next_walk(self):
        first = FakeProc(10, 1.0, name='old')
        cache = {}
        specs = {'current': first}

        def process_iter():
            proc = cache.get(10)
            if proc is None:
                proc = specs['current']
                cache[10] = proc
            yield proc

        process_iter.cache_clear = cache.clear
        with patch('psutil.process_iter', process_iter), \
                patch('watch_dog.processes.sources.sys.platform', 'win32'):
            before = PsutilHost().list_processes(5)
            specs['current'] = FakeProc(10, 9.0, name='new')
            after = PsutilHost().list_processes(5)
        self.assertEqual(before.processes[0].name, 'old')
        self.assertEqual(after.processes[0].name, 'new')
        self.assertEqual(after.processes[0].started_us, 9_000_000)

    def test_cgroup_file_keeps_the_last_service_segment(self):
        text = (
            '12:pids:/user.slice\n'
            '0::/system.slice/system-serial\\x2dgetty.slice/serial-getty@ttyS0.service\n'
        )
        with patch('builtins.open', mock_open(read_data=text)):
            from watch_dog.processes.sources import _cgroup
            cgroup, unit, ok = _cgroup(55)
        self.assertTrue(ok)
        self.assertEqual(unit, 'serial-getty@ttyS0.service')
        self.assertIn('serial-getty@ttyS0.service', cgroup)

    def test_unreadable_cgroup_file_is_incomplete(self):
        with patch('builtins.open', side_effect=OSError('missing')):
            from watch_dog.processes.sources import _cgroup
            self.assertEqual(_cgroup(1), (None, None, False))


class PsutilHostSampleTests(unittest.TestCase):
    def test_sample_keeps_the_stored_start_when_clocks_round(self):
        wanted = ProcessFact(21, 5_000_000, 'old')
        live = FakeProc(21, 5.000010, name='live', write_bytes=90)
        with patch('psutil.Process', return_value=live), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup',
                      return_value=('0::/system.slice/a.service', 'a.service', True)):
            sampled = PsutilHost().sample_processes((wanted,), 5)
        self.assertEqual(sampled.state, 'ok')
        self.assertEqual(sampled.processes[0].started_us, 5_000_000)
        self.assertEqual(sampled.processes[0].name, 'live')
        self.assertEqual(sampled.processes[0].write_bytes, 90)
        self.assertTrue(same_start(5_000_010, 5_000_000))
        self.assertLessEqual(abs(5_000_010 - 5_000_000), START_TOLERANCE_US)

    def test_reused_pid_does_not_inherit_the_previous_counters(self):
        wanted = ProcessFact(21, 5_000_000, 'old')
        live = FakeProc(21, 8.0, name='replacement', write_bytes=999)
        with patch('psutil.Process', return_value=live), \
                patch('watch_dog.processes.sources.sys.platform', 'linux'), \
                patch('watch_dog.processes.sources._cgroup',
                      return_value=('0::/system.slice/a.service', 'a.service', True)):
            sampled = PsutilHost().sample_processes((wanted,), 5)
        self.assertEqual(sampled.state, 'partial')
        self.assertEqual(sampled.processes, ())

    def test_missing_sample_target_is_partial(self):
        wanted = ProcessFact(4, 40, 'gone')

        def boom(_pid):
            raise OSError('no such process')

        with patch('psutil.Process', side_effect=boom):
            sampled = PsutilHost().sample_processes((wanted,), 5)
        self.assertEqual(sampled.state, 'partial')
        self.assertEqual(sampled.processes, ())

    def test_sample_timeout_stops_before_later_identities(self):
        first = ProcessFact(1, 1_000_000, 'a')
        second = ProcessFact(2, 2_000_000, 'b')
        live = {1: FakeProc(1, 1.0), 2: FakeProc(2, 2.0)}
        ticks = iter((10.0, 10.0, 10.20))

        with patch('psutil.Process', side_effect=lambda pid: live[pid]), \
                patch('watch_dog.processes.sources.sys.platform', 'win32'), \
                patch('watch_dog.processes.sources.time.monotonic', lambda: next(ticks)):
            sampled = PsutilHost().sample_processes((first, second), 0.1)
        self.assertEqual(sampled.state, 'partial')
        self.assertEqual(sampled.detail, 'timeout')
        self.assertEqual([item.pid for item in sampled.processes], [1])


class RequirePsutilTests(unittest.TestCase):
    def test_enabled_collector_requires_psutil(self):
        config = SimpleNamespace(
            tracked=SimpleNamespace(enabled=True),
            census=SimpleNamespace(enabled=False),
            docker=SimpleNamespace(enabled=False),
        )

        def importer(name):
            raise ImportError(name)

        with self.assertRaises(ProcessesConfigError) as raised:
            require_psutil(config, importer=importer)
        self.assertIn('psutil is required', str(raised.exception))

    def test_disabled_collectors_do_not_import_psutil(self):
        config = SimpleNamespace(
            tracked=SimpleNamespace(enabled=False),
            census=SimpleNamespace(enabled=False),
            docker=SimpleNamespace(enabled=False),
        )
        calls = []

        def importer(name):
            calls.append(name)
            raise ImportError(name)

        require_psutil(config, importer=importer)
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
