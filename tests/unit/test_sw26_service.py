"""Processes path from systemctl and psutil through publication and the reader.

These checks cover a missing MainPID, a lost systemd generation, and a
member or series counted twice. The collector, store, and reader stay real;
systemctl and psutil are fixtures.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest

from watch_dog.processes.cgroup_io import DeviceCounters
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.linux import SystemctlServices
from watch_dog.processes.presence import PresenceBook, reconcile
from watch_dog.processes.reader import (
    read_cgroup_io, read_events, read_latest, read_samples, read_sources,
)
from watch_dog.processes.runner import _tracked
from watch_dog.processes.sources import ProcessFact, ProcessList, PsutilHost
from watch_dog.processes.storage import ProcessesStore


INVOCATION = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
NEXT_INVOCATION = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
UNIT = 'app.service'
CGROUP = '0::/system.slice/app.service'
CONTROL_GROUP = '/system.slice/app.service'


class _Times:
    def __init__(self, user, system):
        self.user = user
        self.system = system


class _Memory:
    def __init__(self, rss):
        self.rss = rss


class FakeProc:
    def __init__(self, pid, created, *, name='app', exe='/usr/bin/app', ppid=1,
                 rss=1000, write_bytes=10, read_bytes=4, cpu=1.0):
        self.pid = pid
        self._created = created
        self._name = name
        self._exe = exe
        self._ppid = ppid
        self._rss = rss
        self._write = write_bytes
        self._read = read_bytes
        self._cpu = cpu

    def create_time(self):
        return self._created

    def name(self):
        return self._name

    def exe(self):
        return self._exe

    def ppid(self):
        return self._ppid

    def num_threads(self):
        return 1

    def cpu_times(self):
        return _Times(self._cpu, 0.0)

    def memory_info(self):
        return _Memory(self._rss)

    def io_counters(self):
        return SimpleNamespace(read_bytes=self._read, write_bytes=self._write)


class _Quiet:
    def line(self, message):
        return None


class _CgroupIo:
    def __init__(self, wbytes):
        self.wbytes = wbytes
        self.seen = []

    def read(self, control_group):
        self.seen.append(control_group)
        return 'ok', None, 11, (DeviceCounters('8:0', 4, self.wbytes, 1, 2),)


def _iter_factory(procs, *, repeat=False):
    def process_iter():
        for proc in procs:
            yield proc
            if repeat:
                yield proc

    process_iter.cache_clear = lambda: None
    return process_iter


def _show(*, state='active', invocation=INVOCATION, main_pid='5',
          control_group=CONTROL_GROUP, stamp='Thu 2026-12-24 01:00:00 UTC'):
    lines = [f'ActiveState={state}']
    if invocation is not None:
        lines.append(f'InvocationID={invocation}')
    if stamp is not None:
        lines.append(f'ActiveEnterTimestamp={stamp}')
    if main_pid is not None:
        lines.append(f'MainPID={main_pid}')
    if control_group is not None:
        lines.append(f'ControlGroup={control_group}')
    return '\n'.join(lines) + '\n'


def _config(folder, *, mode='scanner', cgroup_io=False):
    path = folder / 'watch-dog-processes.toml'
    extra = '[cgroup_io]\nenabled = true\n' if cgroup_io else ''
    path.write_text(f'''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
interval_seconds = 60
[census]
mode = "{mode}"
[docker]
enabled = false
{extra}[[rules]]
id = "app"
systemd_unit = "app.service"
''', encoding='utf-8')
    return load_processes_config(path, platform='linux')


class ServicePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.show_text = _show()
        self.procs = (FakeProc(5, 10.0, rss=1000, write_bytes=10),)
        self.repeat_list = False
        self.cgroup_of = {5: (CGROUP, UNIT, True)}

    def open(self, *, mode='scanner', cgroup_io=False):
        config = _config(self.root, mode=mode, cgroup_io=cgroup_io)
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        return config, store

    def _completed(self, stdout):
        return SimpleNamespace(returncode=0, stdout=stdout)

    def _cgroup(self, pid):
        return self.cgroup_of.get(pid, (None, None, False))

    def _process(self, pid):
        for proc in self.procs:
            if proc.pid == pid:
                return proc
        raise OSError('no such process')

    def tick(self, config, store, slot, *, book=None, cgroup_io=None):
        def run(_args, **_kwargs):
            return self._completed(self.show_text)

        patches = (
            patch('watch_dog.processes.linux.subprocess.run', run),
            patch('psutil.process_iter', _iter_factory(self.procs, repeat=self.repeat_list)),
            patch('psutil.Process', side_effect=self._process),
            patch('watch_dog.processes.sources.sys.platform', 'linux'),
            patch('watch_dog.processes.sources._cgroup', side_effect=self._cgroup),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            _tracked(
                config, PsutilHost(), SystemctlServices(), store, slot, slot,
                config.tracked, _Quiet(), book, cgroup_io)

    def lookup(self):
        def run(_args, **_kwargs):
            return self._completed(self.show_text)

        with patch('watch_dog.processes.linux.subprocess.run', run):
            return SystemctlServices().lookup((UNIT,), 5)

    def latest_group(self, store):
        rows = [row for row in read_latest(store.config.storage.path) if row['subject_kind'] == 'group']
        self.assertEqual(len(rows), 1)
        return rows[0]

    def group_events(self, store):
        return [row['event_type'] for row in read_events(
            store.config.storage.path, subject_kind='group')]

    def group_samples(self, store):
        return read_samples(store.config.storage.path, subject_kind='group')

    def test_mainpid_zero_is_omitted_and_the_generation_stays_running(self):
        self.show_text = _show(main_pid='0')
        report = self.lookup()
        self.assertEqual(report.state, 'ok')
        self.assertEqual(report.starts_us[UNIT][0], INVOCATION)
        self.assertEqual(report.main_pids, {})
        config, store = self.open()
        self.tick(config, store, 60)
        latest = self.latest_group(store)
        self.assertEqual(latest['runtime_state'], 'running')
        self.assertIn(INVOCATION, latest['identity_key'])
        self.assertEqual(latest['pid'], 5)
        self.assertEqual(self.group_events(store), ['discovered'])
        sources = read_sources(store.config.storage.path, source='tracked')
        self.assertEqual(sources[0]['state'], 'ok')

    def test_missing_mainpid_field_keeps_the_same_generation(self):
        config, store = self.open()
        self.tick(config, store, 60)
        first = self.latest_group(store)
        self.show_text = _show(main_pid=None)
        report = self.lookup()
        self.assertEqual(report.main_pids, {})
        self.assertEqual(report.starts_us[UNIT][0], INVOCATION)
        self.tick(config, store, 120)
        latest = self.latest_group(store)
        self.assertEqual(latest['identity_key'], first['identity_key'])
        self.assertEqual(latest['runtime_state'], 'running')
        self.assertEqual(self.group_events(store), ['discovered'])
        self.assertEqual(len(self.group_samples(store)), 2)

    def test_subscriber_missing_mainpid_keeps_attributed_members(self):
        config, store = self.open(mode='subscriber')
        started = 10_000_000
        book = PresenceBook()
        book.replace(reconcile(
            (), ProcessList('ok', (ProcessFact(5, started, 'app', unit=UNIT, cgroup=CGROUP),), True),
            (), 60))
        self.show_text = _show(main_pid='0')
        self.tick(config, store, 60, book=book)
        latest = self.latest_group(store)
        self.assertEqual(latest['runtime_state'], 'running')
        self.assertIn(INVOCATION, latest['identity_key'])
        sample = self.group_samples(store)[0]
        self.assertEqual(sample['memory_bytes'], 1000)
        self.assertEqual(self.group_events(store), ['discovered'])

    def test_lost_invocation_id_does_not_close_the_running_generation(self):
        config, store = self.open()
        self.tick(config, store, 60)
        first = self.latest_group(store)
        self.show_text = _show(invocation='')
        report = self.lookup()
        self.assertEqual(report.state, 'unavailable')
        self.assertEqual(report.starts_us, {})
        self.tick(config, store, 120)
        latest = self.latest_group(store)
        self.assertEqual(latest['identity_key'], first['identity_key'])
        self.assertEqual(latest['runtime_state'], 'running')
        self.assertEqual(latest['observed'], 1)
        self.assertEqual(self.group_events(store), ['discovered'])
        sources = read_sources(store.config.storage.path, source='tracked')
        self.assertEqual(sources[-1]['state'], 'partial')

    def test_worker_pid_change_keeps_the_generation_on_the_reader_path(self):
        config, store = self.open()
        self.tick(config, store, 60)
        first = self.latest_group(store)
        self.procs = (FakeProc(8, 20.0, rss=1500, write_bytes=12),)
        self.cgroup_of = {8: (CGROUP, UNIT, True)}
        self.show_text = _show(main_pid='8')
        self.tick(config, store, 120)
        latest = self.latest_group(store)
        self.assertEqual(latest['identity_key'], first['identity_key'])
        self.assertEqual(latest['runtime_state'], 'running')
        self.assertEqual(latest['pid'], 8)
        self.assertEqual(self.group_events(store), ['discovered'])

    def test_new_invocation_closes_only_the_previous_generation(self):
        config, store = self.open()
        self.tick(config, store, 60)
        first = self.latest_group(store)
        self.procs = (FakeProc(8, 20.0, rss=1500, write_bytes=12),)
        self.cgroup_of = {8: (CGROUP, UNIT, True)}
        self.show_text = _show(invocation=NEXT_INVOCATION, main_pid='8')
        self.tick(config, store, 120)
        rows = {row['identity_key']: row for row in read_latest(store.config.storage.path)}
        self.assertEqual(rows[first['identity_key']]['runtime_state'], 'absent')
        current = [row for row in rows.values() if row['runtime_state'] == 'running']
        self.assertEqual(len(current), 1)
        self.assertIn(NEXT_INVOCATION, current[0]['identity_key'])
        self.assertEqual(self.group_events(store), ['discovered', 'discovered', 'absent'])

    def test_two_members_are_summed_once(self):
        config, store = self.open()
        self.procs = (
            FakeProc(5, 10.0, rss=1000, write_bytes=100),
            FakeProc(6, 11.0, ppid=5, rss=2000, write_bytes=200),
        )
        self.cgroup_of = {5: (CGROUP, UNIT, True), 6: (CGROUP, UNIT, True)}
        self.tick(config, store, 60)
        first = self.group_samples(store)[0]
        self.assertEqual(first['memory_bytes'], 3000)
        self.assertIsNone(first['write_bytes'])
        self.assertEqual(first['write_state'], 'gap')
        self.procs = (
            FakeProc(5, 10.0, rss=1100, write_bytes=150),
            FakeProc(6, 11.0, ppid=5, rss=2100, write_bytes=260),
        )
        self.tick(config, store, 120)
        second = self.group_samples(store)[1]
        self.assertEqual(second['memory_bytes'], 3200)
        self.assertEqual(second['write_bytes'], 110)
        self.assertEqual(second['write_state'], 'ok')
        latest = self.latest_group(store)
        self.assertEqual(latest['memory_bytes'], 3200)
        self.assertEqual(latest['write_bytes'], 110)

    def test_duplicate_process_identity_is_not_counted_twice(self):
        config, store = self.open()
        self.repeat_list = True
        self.tick(config, store, 60)
        samples = self.group_samples(store)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['memory_bytes'], 1000)
        latest = self.latest_group(store)
        self.assertEqual(latest['memory_bytes'], 1000)
        members = store.conn.execute(
            '''SELECT COUNT(*) AS n FROM members m
               JOIN groups g ON g.id = m.group_id
               WHERE g.identity_key = ?''',
            (latest['identity_key'],)).fetchone()
        self.assertEqual(members['n'], 1)

    def test_repeat_slot_does_not_publish_a_second_sample(self):
        config, store = self.open()
        self.tick(config, store, 60)
        self.procs = (FakeProc(5, 10.0, rss=1800, write_bytes=40),)
        self.tick(config, store, 60)
        samples = self.group_samples(store)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['memory_bytes'], 1000)
        sources = read_sources(store.config.storage.path, source='tracked')
        self.assertEqual(len(sources), 1)
        latest = self.latest_group(store)
        self.assertEqual(latest['memory_bytes'], 1000)

    def test_group_write_bytes_stay_the_pid_sum_beside_cgroup_wbytes(self):
        config, store = self.open(cgroup_io=True)
        source = _CgroupIo(7)
        self.procs = (
            FakeProc(5, 10.0, rss=1000, write_bytes=100),
            FakeProc(6, 11.0, ppid=5, rss=2000, write_bytes=200),
        )
        self.cgroup_of = {5: (CGROUP, UNIT, True), 6: (CGROUP, UNIT, True)}
        self.tick(config, store, 60, cgroup_io=source)
        source.wbytes = 14
        self.procs = (
            FakeProc(5, 10.0, rss=1000, write_bytes=150),
            FakeProc(6, 11.0, ppid=5, rss=2000, write_bytes=260),
        )
        self.tick(config, store, 120, cgroup_io=source)
        sample = self.group_samples(store)[1]
        self.assertEqual(sample['write_bytes'], 110)
        rows = read_cgroup_io(store.config.storage.path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]['wbytes'], 7)
        self.assertEqual(rows[1]['wbytes_state'], 'ok')
        self.assertNotEqual(sample['write_bytes'], 110 + 7)
        self.assertEqual(source.seen, [CONTROL_GROUP, CONTROL_GROUP])


if __name__ == '__main__':
    unittest.main()
