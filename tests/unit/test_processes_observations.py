from datetime import datetime, timezone
from unittest.mock import patch
import unittest

from watch_dog.processes.config import RuleSpec
from watch_dog.processes.linux import SystemctlServices, parse_active_enter, parse_service_show, unit_from_cgroup
from watch_dog.processes.sources import (
    ENGINE_RULE, CounterSnapshot, ProcessFact, PsutilHost, fold_container, fold_members, plan_tracked,
    process_identity,
)


def fact(pid, started, ppid=1, exe='/usr/sbin/nginx', name='nginx', unit=None, cpu=None,
         memory=100, read_bytes=None, write_bytes=None, disk=False, threads=2):
    return ProcessFact(
        pid, started, name, exe, ppid, threads, cpu, memory, read_bytes, write_bytes, disk, None, unit)


class ObservationTests(unittest.TestCase):
    def test_pid_and_start_time_identify_a_process_inside_the_host(self):
        first = fact(14, 100)
        again = fact(14, 100)
        reused = fact(14, 200)
        self.assertEqual(process_identity('host-a', first), process_identity('host-a', again))
        self.assertNotEqual(process_identity('host-a', first), process_identity('host-a', reused))
        self.assertNotEqual(process_identity('host-a', first), process_identity('host-b', first))

    def test_two_launches_and_a_worker_change_keep_separate_group_histories(self):
        rule = RuleSpec('app', True, None, '/app/worker')
        first = (
            fact(10, 1, ppid=1, exe='/app/worker', name='worker'),
            fact(11, 2, ppid=10, exe='/app/worker', name='worker'),
            fact(20, 3, ppid=1, exe='/app/worker', name='worker'),
            fact(21, 4, ppid=20, exe='/usr/bin/python', name='python'),
        )
        groups, closed = plan_tracked(
            (rule,), first, {}, platform='win32', host_id='host-a', process_state='ok',
            service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ('app',))
        self.assertEqual(len(groups), 2)
        keys = {group.identity_key: group for group in groups}
        self.assertIn('group:host-a:app:root:10:1', keys)
        self.assertIn('group:host-a:app:root:20:3', keys)
        self.assertEqual(
            set(keys['group:host-a:app:root:10:1'].member_keys),
            {process_identity('host-a', first[0]), process_identity('host-a', first[1])})
        changed = (
            fact(10, 1, ppid=1, exe='/app/worker', name='worker'),
            fact(12, 5, ppid=10, exe='/app/worker', name='worker'),
            fact(20, 3, ppid=1, exe='/app/worker', name='worker'),
        )
        regrouped, _ = plan_tracked(
            (rule,), changed, {}, platform='win32', host_id='host-a', process_state='ok',
            service_state='ok', cgroup_complete=True, track_engine=False)
        same = {group.identity_key for group in regrouped}
        self.assertEqual(same, set(keys))
        root = next(group for group in regrouped if group.root_pid == 10)
        self.assertIn(process_identity('host-a', changed[1]), root.member_keys)
        self.assertNotIn(process_identity('host-a', first[1]), root.member_keys)

    def test_linux_service_restart_is_not_worker_churn_and_nginx_uses_the_same_rule(self):
        rule = RuleSpec('nginx', True, 'nginx.service', '/usr/sbin/nginx')
        workers = (
            fact(5, 10, unit='nginx.service', name='nginx'),
            fact(6, 11, ppid=5, unit='nginx.service', name='nginx'),
        )
        groups, closed = plan_tracked(
            (rule,), workers, {'nginx.service': 500}, platform='linux', host_id='host-a',
            process_state='ok', service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ('nginx',))
        self.assertEqual(groups[0].identity_key, 'group:host-a:nginx:systemd:nginx.service:500')
        self.assertEqual(len(groups[0].member_keys), 2)
        replaced, still = plan_tracked(
            (rule,), (fact(7, 12, unit='nginx.service'),), {'nginx.service': 500},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(still, ('nginx',))
        self.assertEqual(replaced[0].identity_key, groups[0].identity_key)
        restarted, _ = plan_tracked(
            (rule,), (fact(8, 13, unit='nginx.service'),), {'nginx.service': 900},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertNotEqual(restarted[0].identity_key, groups[0].identity_key)

    def test_partial_list_or_unreadable_cgroup_does_not_close_a_service(self):
        rule = RuleSpec('nginx', True, 'nginx.service', None)
        common = dict(platform='linux', host_id='host-a', service_state='ok', track_engine=False)
        _, partial = plan_tracked(
            (rule,), (fact(5, 10, unit='nginx.service'),), {'nginx.service': 500},
            process_state='partial', cgroup_complete=True, **common)
        _, unread = plan_tracked(
            (rule,), (fact(5, 10, unit='nginx.service'),), {'nginx.service': 500},
            process_state='ok', cgroup_complete=False, **common)
        _, down = plan_tracked(
            (rule,), (fact(5, 10, unit='nginx.service'),), {},
            process_state='ok', cgroup_complete=True, service_state='unavailable',
            platform='linux', host_id='host-a', track_engine=False)
        self.assertEqual(partial, ())
        self.assertEqual(unread, ())
        self.assertEqual(down, ())

    def test_unconfirmed_parent_does_not_become_its_own_windows_launch(self):
        rule = RuleSpec('app', True, None, '/app/worker')
        unknown = fact(30, 8, ppid=None, exe='/app/worker')
        groups, closed = plan_tracked(
            (rule,), (unknown,), {}, platform='win32', host_id='host-a', process_state='ok',
            service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(groups, ())
        self.assertEqual(closed, ())

    def test_engine_is_one_object_only_when_the_host_identifies_it(self):
        common = dict(rules=(), services={}, host_id='host-a', process_state='ok',
                      service_state='ok', cgroup_complete=True, track_engine=True)
        one, closed = plan_tracked(
            platform='linux', processes=(fact(4, 1, name='dockerd', exe='/usr/bin/dockerd'),), **common)
        self.assertEqual(closed, (ENGINE_RULE,))
        self.assertEqual(one[0].kind, 'engine')
        two, ambiguous = plan_tracked(
            platform='linux',
            processes=(fact(4, 1, name='dockerd'), fact(5, 2, name='dockerd')),
            **common)
        self.assertEqual(two, ())
        self.assertEqual(ambiguous, ())
        none, absent = plan_tracked(platform='linux', processes=(), **common)
        self.assertEqual(none, ())
        self.assertEqual(absent, (ENGINE_RULE,))
        service, _ = plan_tracked(
            platform='linux', processes=(fact(9, 3, name='dockerd', unit='docker.service'),),
            services={'docker.service': 42}, **{key: value for key, value in common.items() if key != 'services'})
        self.assertIn('systemd:docker.service:42', service[0].identity_key)
        windows, _ = plan_tracked(
            platform='win32', processes=(fact(4, 1, name='dockerd.exe'),), **common)
        self.assertEqual(windows[0].kind, 'engine')

    def test_cpu_and_disk_gaps_are_not_zeros_and_group_memory_is_a_sum(self):
        member = fact(1, 1, cpu=10.0, memory=100, read_bytes=50, write_bytes=20, disk=True)
        key = process_identity('host', member)
        first, counters = fold_members(
            [(key, member)], {}, 100, complete=True, require_disk=False, require_network=False)
        self.assertIsNone(first.cpu_percent)
        self.assertEqual(first.cpu_state, 'gap')
        self.assertEqual(first.memory_bytes, 100)
        self.assertEqual(first.memory_state, 'ok')
        self.assertIsNone(first.read_bytes)
        self.assertEqual(first.read_state, 'gap')
        self.assertEqual(first.rx_state, 'unavailable')
        self.assertIsNone(first.rx_bytes)
        self.assertEqual(first.coverage, 'complete')
        later = fact(1, 1, cpu=10.5, memory=80, read_bytes=50, write_bytes=25, disk=True)
        second, _ = fold_members(
            [(key, later)], counters, 105, complete=True, require_disk=False, require_network=False)
        self.assertAlmostEqual(second.cpu_percent, 10.0)
        self.assertEqual(second.read_bytes, 0)
        self.assertEqual(second.read_state, 'ok')
        self.assertEqual(second.write_bytes, 5)
        reset = fact(1, 1, cpu=1.0, memory=80, read_bytes=4, write_bytes=25, disk=True)
        third, _ = fold_members(
            [(key, reset)], {key: CounterSnapshot(10.5, 105, 50, 25, None, None, 105, 105)},
            110, complete=True, require_disk=False, require_network=False)
        self.assertEqual(third.cpu_state, 'gap')
        self.assertIsNone(third.cpu_percent)
        self.assertEqual(third.read_state, 'gap')
        windows = fact(1, 1, cpu=2.0, memory=10, read_bytes=999, write_bytes=999, disk=False)
        hidden, _ = fold_members(
            [(process_identity('host', windows), windows)], {}, 10,
            complete=True, require_disk=False, require_network=False)
        self.assertEqual(hidden.read_state, 'unavailable')
        self.assertIsNone(hidden.read_bytes)
        known = fact(1, 1, memory=40)
        unknown = fact(2, 2, ppid=1, memory=None)
        partial, _ = fold_members(
            [(process_identity('h', known), known), (process_identity('h', unknown), unknown)],
            {}, 10, complete=True, require_disk=False, require_network=False)
        self.assertEqual(partial.memory_bytes, 40)
        self.assertEqual(partial.memory_state, 'partial')
        self.assertEqual(partial.coverage, 'partial')

    def test_threads_do_not_add_a_second_member(self):
        threaded = fact(3, 9, threads=40)
        groups, _ = plan_tracked(
            (RuleSpec('app', True, None, '/usr/sbin/nginx'),), (threaded,), {},
            platform='win32', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(len(groups[0].member_keys), 1)

    def test_cgroup_unit_and_systemd_timestamp_parse(self):
        text = '0::/system.slice/nginx.service/worker\n'
        self.assertEqual(unit_from_cgroup(text), 'nginx.service')
        expected = datetime(2026, 11, 18, 5, 3, 24, tzinfo=timezone.utc)
        self.assertEqual(parse_active_enter('Wed 2026-11-18 05:03:24 UTC'), int(expected.timestamp() * 1_000_000))
        self.assertIsNone(parse_active_enter(''))
        self.assertIsNone(parse_active_enter('n/a'))

    def test_reused_parent_pid_does_not_adopt_an_older_worker(self):
        rule = RuleSpec('app', True, None, '/app/worker')
        new_root = fact(10, 500, ppid=1, exe='/app/worker')
        old_worker = fact(11, 100, ppid=10, exe='/app/worker')
        groups, closed = plan_tracked(
            (rule,), (new_root, old_worker), {}, platform='win32', host_id='host-a',
            process_state='ok', service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ())
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].root_pid, 10)
        self.assertEqual(groups[0].member_keys, (process_identity('host-a', new_root),))
        self.assertFalse(groups[0].complete)

    def test_stopped_unit_is_not_a_current_run_and_a_restart_is_a_new_one(self):
        historical = (
            'ActiveState=inactive\n'
            'InvocationID=\n'
            'ActiveEnterTimestamp=Wed 2026-11-18 05:03:24 UTC\n')
        self.assertEqual(parse_service_show(historical), ('down', None))
        self.assertEqual(parse_service_show(
            'ActiveState=failed\nInvocationID=\nActiveEnterTimestamp=Wed 2026-11-18 05:03:24 UTC\n'),
            ('down', None))
        same_second = 'ActiveEnterTimestamp=Wed 2026-11-18 05:03:24 UTC\n'
        first_id = '11111111-1111-1111-1111-111111111111'
        second_id = '22222222-2222-2222-2222-222222222222'
        first_text = f'ActiveState=active\nInvocationID={first_id}\n{same_second}'
        second_text = f'ActiveState=active\nInvocationID={second_id}\n{same_second}'
        blank = 'ActiveState=active\nInvocationID=\nActiveEnterTimestamp=\n'
        self.assertEqual(parse_service_show(blank), ('invalid', None))
        self.assertEqual(parse_service_show('unexpected output'), ('invalid', None))
        outputs = [first_text, second_text, historical, blank, 'unexpected output']

        class Completed:
            def __init__(self, stdout):
                self.stdout = stdout
                self.returncode = 0

        def run(_args, **_kwargs):
            return Completed(outputs.pop(0))

        with patch('watch_dog.processes.linux.subprocess.run', run):
            first = SystemctlServices().lookup(('nginx.service',), 5)
            second = SystemctlServices().lookup(('nginx.service',), 5)
            stopped = SystemctlServices().lookup(('nginx.service',), 5)
            missing_id = SystemctlServices().lookup(('fixture.service',), 5)
            garbage = SystemctlServices().lookup(('fixture.service',), 5)
        self.assertEqual(first.state, 'ok')
        self.assertNotEqual(first.starts_us['nginx.service'][0], second.starts_us['nginx.service'][0])
        self.assertEqual(first.starts_us['nginx.service'][1], second.starts_us['nginx.service'][1])
        self.assertIsNone(stopped.starts_us['nginx.service'])
        self.assertEqual(stopped.state, 'ok')
        self.assertEqual(missing_id.state, 'unavailable')
        self.assertEqual(missing_id.starts_us, {})
        self.assertEqual(garbage.state, 'unavailable')
        self.assertEqual(garbage.detail, 'service_lookup_invalid')
        rule = RuleSpec('nginx', True, 'nginx.service', None)
        common = dict(
            platform='linux', host_id='host-a', process_state='ok', cgroup_complete=True, track_engine=False)
        restarted, _ = plan_tracked(
            (rule,), (fact(8, 13, unit='nginx.service'),), second.starts_us,
            service_state=second.state, **common)
        earlier, _ = plan_tracked(
            (rule,), (fact(5, 10, unit='nginx.service'),), first.starts_us,
            service_state=first.state, **common)
        self.assertNotEqual(restarted[0].identity_key, earlier[0].identity_key)
        _, closed = plan_tracked(
            (rule,), (), stopped.starts_us, service_state=stopped.state, **common)
        self.assertEqual(closed, ('nginx',))
        _, not_closed = plan_tracked(
            (rule,), (fact(5, 10, unit='nginx.service'),), missing_id.starts_us,
            service_state=missing_id.state, **common)
        self.assertEqual(not_closed, ())

    def test_linux_cgroup_scan_is_complete_only_when_every_cgroup_is_read(self):
        listed = _host_list(linux=True, cgroup=('0::/system.slice/nginx.service', 'nginx.service', True))
        self.assertEqual(listed.state, 'ok')
        self.assertTrue(listed.cgroup_complete)
        self.assertEqual(listed.processes[0].unit, 'nginx.service')
        unread = _host_list(linux=True, cgroup=(None, None, False))
        self.assertEqual(unread.state, 'ok')
        self.assertFalse(unread.cgroup_complete)

    def test_adjacent_polls_drop_a_cached_process_identity(self):
        specs = {10: {'pid': 10, 'create': 1.0, 'name': 'old', 'exe': '/bin/old', 'ppid': 1}}
        cache = {}

        class Proc:
            def __init__(self, spec):
                self.pid = spec['pid']
                self._create = spec['create']
                self._name = spec['name']
                self._exe = spec['exe']
                self._ppid = spec['ppid']

            def create_time(self):
                return self._create

            def name(self):
                return self._name

            def exe(self):
                return self._exe

            def ppid(self):
                return self._ppid

            def num_threads(self):
                return 1

            def cpu_times(self):
                return type('Times', (), {'user': 0.0, 'system': 0.0})()

            def memory_info(self):
                return type('Memory', (), {'rss': 1})()

            def io_counters(self):
                raise OSError('unavailable')

        def process_iter():
            for spec in specs.values():
                proc = cache.get(spec['pid'])
                if proc is None:
                    proc = Proc(spec)
                    cache[spec['pid']] = proc
                yield proc

        def cache_clear():
            cache.clear()

        process_iter.cache_clear = cache_clear
        with patch('psutil.process_iter', process_iter):
            first = PsutilHost().list_processes(5)
            specs[10] = {'pid': 10, 'create': 9.0, 'name': 'new', 'exe': '/bin/new', 'ppid': 1}
            second = PsutilHost().list_processes(5)
        self.assertEqual(first.processes[0].name, 'old')
        self.assertEqual(first.processes[0].started_us, 1_000_000)
        self.assertEqual(second.processes[0].name, 'new')
        self.assertEqual(second.processes[0].started_us, 9_000_000)


def _host_list(*, linux, cgroup):
    class Proc:
        pid = 42

        def create_time(self):
            return 1.0

        def name(self):
            return 'nginx'

        def exe(self):
            return '/usr/sbin/nginx'

        def ppid(self):
            return 1

        def num_threads(self):
            return 1

        def cpu_times(self):
            return type('Times', (), {'user': 0.0, 'system': 0.0})()

        def memory_info(self):
            return type('Memory', (), {'rss': 10})()

        def io_counters(self):
            return type('IO', (), {'read_bytes': 1, 'write_bytes': 2})()

    def process_iter():
        yield Proc()

    process_iter.cache_clear = lambda: None
    with patch('psutil.process_iter', process_iter), \
            patch('watch_dog.processes.sources.sys.platform', 'linux' if linux else 'win32'), \
            patch('watch_dog.processes.sources._cgroup', return_value=cgroup):
        return PsutilHost().list_processes(5)


class _Container:
    def __init__(self, **kwargs):
        self.cpu_seconds = kwargs.get('cpu_seconds')
        self.memory_bytes = kwargs.get('memory_bytes')
        self.read_bytes = kwargs.get('read_bytes')
        self.write_bytes = kwargs.get('write_bytes')
        self.rx_bytes = kwargs.get('rx_bytes')
        self.tx_bytes = kwargs.get('tx_bytes')


class ContainerMetricTests(unittest.TestCase):
    def test_missing_stats_field_is_unavailable_and_a_later_delta_is_not_a_zero(self):
        first = fold_container(None, _Container(cpu_seconds=1.0, memory_bytes=10, read_bytes=5, write_bytes=5, rx_bytes=7, tx_bytes=8), 100)
        self.assertEqual(first.cpu_state, 'gap')
        self.assertEqual(first.memory_bytes, 10)
        self.assertEqual(first.rx_state, 'gap')
        second = fold_container(
            first.counters,
            _Container(cpu_seconds=1.5, memory_bytes=10, read_bytes=5, write_bytes=9, rx_bytes=7, tx_bytes=11),
            105)
        self.assertAlmostEqual(second.cpu_percent, 10.0)
        self.assertEqual(second.read_bytes, 0)
        self.assertEqual(second.write_bytes, 4)
        self.assertEqual(second.tx_bytes, 3)
        missing = fold_container(
            second.counters,
            _Container(cpu_seconds=2.0, memory_bytes=None, read_bytes=5, write_bytes=9, rx_bytes=None, tx_bytes=None),
            110)
        self.assertIsNone(missing.memory_bytes)
        self.assertEqual(missing.memory_state, 'unavailable')
        self.assertEqual(missing.rx_state, 'unavailable')
        self.assertIsNone(missing.rx_bytes)
        self.assertEqual(missing.cpu_state, 'ok')
        self.assertAlmostEqual(missing.cpu_percent, 10.0)


if __name__ == '__main__':
    unittest.main()
