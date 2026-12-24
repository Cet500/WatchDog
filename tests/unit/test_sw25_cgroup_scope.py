"""Targeted cgroup io.stat collection when membership is incomplete."""
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from watch_dog.processes.cgroup_io import DeviceCounters, collect_cgroup_io
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.linux import SystemctlServices
from watch_dog.processes.presence import PresenceBook, reconcile
from watch_dog.processes.reader import read_cgroup_io, read_cgroup_io_status
from watch_dog.processes.runner import _tracked
from watch_dog.processes.sources import GroupDraft, ProcessFact, ProcessList, ServiceReport, process_identity
from watch_dog.processes.storage import ProcessesStore


INVOCATION = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'


def fact(pid, started, unit='app.service', cgroup='0::/system.slice/app.service', name='app'):
    return ProcessFact(
        pid, started, name, '/usr/bin/' + name, 1, 1, 1.0, 10, 4, 8, True, cgroup, unit)


def draft_for(member, key='group:host-a:app:systemd:app.service:inv1', rule='app'):
    return GroupDraft(
        rule, key, member.unit or rule, 1, member.pid,
        (process_identity('host-a', member),), True)


class Recorder:
    def __init__(self):
        self.seen = []

    def read(self, control_group):
        self.seen.append(control_group)
        return 'ok', None, 11, (DeviceCounters('8:0', 4, 8, 1, 2),)


class CollectScopeTests(unittest.TestCase):
    def test_confirmed_control_group_survives_a_foreign_unread_cgroup(self):
        member = fact(5, 10)
        foreign = fact(99, 20, unit=None, cgroup=None, name='other')
        source = Recorder()
        readings = collect_cgroup_io(
            (draft_for(member),), (member, foreign), host_id='host-a', platform='linux',
            enabled=True, control_groups={'app.service': '/system.slice/app.service'},
            source=source, cgroup_complete=False)
        self.assertEqual(source.seen, ['/system.slice/app.service'])
        self.assertEqual(readings[0].state, 'ok')
        self.assertEqual(readings[0].devices[0].wbytes, 8)

    def test_one_unconfirmed_group_does_not_hide_another_confirmed_path(self):
        app = fact(5, 10)
        core = fact(6, 11, 'core.service', '0::/system.slice/core.service', 'core')
        source = Recorder()
        readings = collect_cgroup_io(
            (draft_for(app), draft_for(core, 'group:host-a:core:systemd:core.service:inv1', 'core')),
            (app, core), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'},
            source=source, cgroup_complete=False)
        by_key = {item.identity_key: item for item in readings}
        self.assertEqual(by_key['group:host-a:app:systemd:app.service:inv1'].state, 'ok')
        self.assertEqual(by_key['group:host-a:core:systemd:core.service:inv1'].detail, 'membership_unconfirmed')
        self.assertEqual(source.seen, ['/system.slice/app.service'])

    def test_partial_service_lookup_still_uses_this_unit_control_group(self):
        member = fact(5, 10)
        source = Recorder()
        readings = collect_cgroup_io(
            (draft_for(member),), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'},
            source=source, service_state='partial')
        self.assertEqual(readings[0].state, 'ok')
        unread = collect_cgroup_io(
            (draft_for(member),), (member,), host_id='host-a', platform='linux', enabled=True,
            source=source, service_state='partial')
        self.assertEqual(unread[0].detail, 'membership_unconfirmed')

    def test_shared_duplicate_and_unconfirmed_paths_stay_unavailable(self):
        member = fact(5, 10)
        first = draft_for(member)
        second = draft_for(member, 'group:host-a:other:systemd:app.service:inv1', 'other')
        source = Recorder()
        shared = collect_cgroup_io(
            (first, second), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'},
            source=source, cgroup_complete=False)
        self.assertEqual({item.detail for item in shared}, {'cgroup_shared'})
        self.assertEqual(source.seen, [])
        duplicate = collect_cgroup_io(
            (first, draft_for(
                fact(6, 11, 'core.service', '0::/system.slice/core.service', 'core'),
                'group:host-a:core:systemd:core.service:inv1', 'core')),
            (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={
                'app.service': '/system.slice/app.service',
                'core.service': '/system.slice/app.service',
            },
            source=source)
        self.assertEqual({item.detail for item in duplicate}, {'cgroup_shared'})
        unsafe = collect_cgroup_io(
            (first,), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/../etc'}, source=source)
        self.assertEqual(unsafe[0].detail, 'cgroup_unconfirmed')
        missing = collect_cgroup_io(
            (first,), (member,), host_id='host-a', platform='linux', enabled=True,
            source=source, cgroup_complete=True)
        self.assertEqual(missing[0].state, 'ok')
        disagreed = collect_cgroup_io(
            (draft_for(member),),
            (fact(5, 10, cgroup='0::/user.slice/user-1000.slice/session-1.scope'),),
            host_id='host-a', platform='linux', enabled=True, source=source)
        self.assertEqual(disagreed[0].detail, 'cgroup_unconfirmed')


class LinuxLookupTests(unittest.TestCase):
    def test_partial_lookup_keeps_control_group_of_the_confirmed_unit(self):
        outputs = [
            'ActiveState=active\nInvocationID=%s\nMainPID=5\nControlGroup=/system.slice/app.service\n'
            % INVOCATION,
            'ActiveState=active\nInvocationID=\n',
        ]

        class Completed:
            def __init__(self, stdout):
                self.stdout = stdout
                self.returncode = 0

        def run(_args, **_kwargs):
            return Completed(outputs.pop(0))

        with patch('watch_dog.processes.linux.subprocess.run', run):
            report = SystemctlServices().lookup(('app.service', 'broken.service'), 5)
        self.assertEqual(report.state, 'partial')
        self.assertEqual(report.control_groups, {'app.service': '/system.slice/app.service'})
        self.assertEqual(report.main_pids, {'app.service': 5})
        self.assertIn('app.service', report.starts_us)
        self.assertNotIn('broken.service', report.starts_us)


class _Quiet:
    def line(self, message):
        return None


class _Host:
    def __init__(self, listed, sampled=None):
        self.listed = listed
        self.sampled = sampled

    def list_processes(self, timeout):
        return self.listed

    def sample_processes(self, identities, timeout):
        if self.sampled is None:
            return ProcessList('ok', tuple(identities), True)
        return self.sampled


class _Services:
    def __init__(self, report):
        self.report = report

    def lookup(self, units, timeout):
        return self.report


class RunnerScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self, mode='scanner'):
        path = self.root / 'watch-dog-processes.toml'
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
[cgroup_io]
enabled = true
[[rules]]
id = "app"
systemd_unit = "app.service"
[[rules]]
id = "core"
systemd_unit = "core.service"
''', encoding='utf-8')
        config = load_processes_config(path, platform='linux')
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        return config, store

    def report(self, *, app_group=True, core_group=False, main_pid=5, state='ok'):
        groups = {}
        if app_group:
            groups['app.service'] = '/system.slice/app.service'
        if core_group:
            groups['core.service'] = '/system.slice/core.service'
        starts = {
            'app.service': (INVOCATION, 1),
            'core.service': ('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 1),
        }
        return ServiceReport(state, starts, None, {'app.service': main_pid}, groups)

    def test_scanner_foreign_unread_cgroup_does_not_disable_confirmed_group(self):
        config, store = self.open()
        member = fact(5, 10)
        foreign = fact(99, 20, unit=None, cgroup=None, name='other')
        host = _Host(ProcessList('ok', (member, foreign), False))
        source = Recorder()
        _tracked(config, host, _Services(self.report()), store, 60, 60, config.tracked, _Quiet(), None, source)
        status = {row['name']: row for row in read_cgroup_io_status(store.config.storage.path)}
        self.assertEqual(status['app.service']['state'], 'ok')
        self.assertEqual(status['app.service']['control_group'], '/system.slice/app.service')
        self.assertEqual(status['core.service']['state'], 'unavailable')
        self.assertEqual(status['core.service']['detail'], 'membership_unconfirmed')
        rows = read_cgroup_io(store.config.storage.path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['wbytes_state'], 'gap')

    def test_unconfirmed_mainpid_keeps_confirmed_control_group(self):
        config, store = self.open('subscriber')
        member = fact(5, 10)
        book = PresenceBook()
        book.replace(reconcile((), ProcessList('ok', (member,), True), (), 60))
        host = _Host(
            ProcessList('ok', (member,), True),
            ProcessList('partial', (), False, 'source_error'))
        source = Recorder()
        _tracked(
            config, host, _Services(self.report()), store, 60, 60, config.tracked,
            _Quiet(), book, source)
        status = {row['name']: row for row in read_cgroup_io_status(store.config.storage.path)}
        self.assertEqual(status['app.service']['state'], 'ok')
        self.assertEqual(status['app.service']['control_group'], '/system.slice/app.service')
        self.assertEqual(status['core.service']['detail'], 'membership_unconfirmed')
        poll = store.conn.execute(
            "SELECT state, detail FROM polls WHERE source='tracked'").fetchone()
        self.assertEqual(poll['state'], 'partial')

    def test_shared_control_group_is_still_rejected_after_incomplete_scan(self):
        config, store = self.open()
        member = fact(5, 10)
        host = _Host(ProcessList('ok', (member,), False))
        source = Recorder()
        report = self.report(core_group=True)
        report = ServiceReport(
            report.state, report.starts_us, report.detail, report.main_pids,
            {'app.service': '/system.slice/app.service', 'core.service': '/system.slice/app.service'})
        _tracked(config, host, _Services(report), store, 60, 60, config.tracked, _Quiet(), None, source)
        status = read_cgroup_io_status(store.config.storage.path)
        self.assertEqual({row['detail'] for row in status}, {'cgroup_shared'})
        self.assertEqual(read_cgroup_io(store.config.storage.path), [])
        self.assertEqual(source.seen, [])


if __name__ == '__main__':
    unittest.main()
