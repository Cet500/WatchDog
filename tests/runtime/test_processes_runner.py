from contextlib import closing
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import DockerPoll
from watch_dog.processes.presence import KernelEvent, PresenceBook, reconcile
from watch_dog.processes.reader import read_gaps, read_sources
from watch_dog.processes.runner import SystemClock, _PresencePump, _tracked, run_processes, slot_to_sample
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


    def test_subscriber_tracked_does_not_walk_the_host_between_reconciles(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
interval_seconds = 1
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
[[rules]]
id = "nginx"
systemd_unit = "nginx.service"
''')
        calls = {'walk': 0, 'sample': 0}
        request = threading.Event()

        class Host:
            def list_processes(self, timeout):
                calls['walk'] += 1
                if calls['walk'] == 1:
                    request.set()
                return ProcessList('ok', (ProcessFact(
                    4, 40, 'nginx', '/usr/sbin/nginx', 1, unit='nginx.service',
                    memory_bytes=10, cpu_seconds=1.0),), True)

            def sample_processes(self, identities, timeout):
                calls['sample'] += 1
                self_pids = tuple(item.pid for item in identities)
                if self_pids != (4,):
                    raise AssertionError(self_pids)
                return ProcessList('ok', identities, True)

        class Services:
            def lookup(self, units, timeout):
                return ServiceReport('ok', {'nginx.service': ('inv', 40)})

            def collect(self, timeout, max_inflight):
                raise AssertionError('docker is disabled')

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        run_processes(
            config, threading.Event(), host=Host(), services=Services(), docker=Services(),
            clock=_Clock(), store=store, inline=True, reconcile_request=request,
            presence=_Feed())
        self.assertEqual(calls['walk'], 2)
        self.assertGreaterEqual(calls['sample'], 1)
        rows = store.conn.execute(
            "SELECT COUNT(*) AS n FROM process_enumerations WHERE source='tracked'").fetchone()
        self.assertEqual(rows['n'], 0)

    def test_mixed_mode_walks_again_on_its_interval_and_records_only_the_diff(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
mode = "mixed"
interval_seconds = 1
[docker]
enabled = false
''')
        calls = {'walk': 0}

        class Host:
            def list_processes(self, timeout):
                calls['walk'] += 1
                name = 'init' if calls['walk'] == 1 else 'init'
                return ProcessList('ok', (ProcessFact(1, 10, name),), True)

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        run_processes(
            config, threading.Event(), host=Host(), services=_Idle(), docker=_Idle(),
            clock=_Clock(), store=store, inline=True, presence=_Feed())
        self.assertGreaterEqual(calls['walk'], 2)
        from watch_dog.processes.reader import read_events
        events = read_events(store.config.storage.path)
        self.assertEqual([row['event_type'] for row in events], ['discovered'])

    def test_event_loss_requests_one_recovery_walk_and_records_the_gap(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
''')
        calls = {'walk': 0}

        class Host:
            def list_processes(self, timeout):
                calls['walk'] += 1
                return ProcessList('ok', (ProcessFact(1, 10, 'init'),), True)

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        run_processes(
            config, threading.Event(), host=Host(), services=_Idle(), docker=_Idle(),
            clock=_Clock(), store=store, inline=True, presence=_Lossy())
        self.assertEqual(calls['walk'], 2)
        gaps = read_gaps(store.config.storage.path)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['reason'], 'event_loss')
        self.assertIsNotNone(gaps[0]['ended_unix'])

    def test_a_partial_recovery_walk_leaves_the_gap_open(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
''')
        calls = {'walk': 0}

        class Host:
            def list_processes(self, timeout):
                calls['walk'] += 1
                if calls['walk'] == 1:
                    return ProcessList('ok', (ProcessFact(1, 10, 'init'),), True)
                return ProcessList('partial', (ProcessFact(1, 10, 'init'),), False, 'timeout')

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        run_processes(
            config, threading.Event(), host=Host(), services=_Idle(), docker=_Idle(),
            clock=_Clock(), store=store, inline=True, presence=_LateSource())
        self.assertEqual(calls['walk'], 2)
        gaps = read_gaps(store.config.storage.path)
        self.assertEqual([row['reason'] for row in gaps], ['event_source_unavailable'])
        self.assertIsNone(gaps[0]['ended_unix'])


    def test_restart_closes_only_the_process_that_died_and_records_the_gap(self):
        text = '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
'''
        config = self.config(text)
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        alive = ProcessFact(7, 70, 'sleep')
        gone = ProcessFact(8, 80, 'brief')
        opened = reconcile((), ProcessList('ok', (alive, gone), True), (), 1_000)
        store.publish_presence(1_000, opened.changes, state='ok', heartbeat=True)
        store.close()
        restarted = ProcessesStore(self.config(text))
        self.addCleanup(restarted.close)
        walks = {'n': 0}

        class Host:
            def list_processes(self, timeout):
                walks['n'] += 1
                if walks['n'] == 1:
                    return ProcessList('partial', (alive,), False, 'timeout')
                return ProcessList('ok', (alive,), True)

        run_processes(
            restarted.config, threading.Event(), host=Host(), services=_Idle(), docker=_Idle(),
            clock=_Clock(), store=restarted, inline=True, presence=_Feed())
        from watch_dog.processes.reader import read_events, read_gaps, read_presence
        path = restarted.config.storage.path
        present = {(row['pid'], row['name']) for row in read_presence(path)}
        self.assertEqual(present, {(7, 'sleep')})
        events = [
            (row['pid'], row['event_type'])
            for row in read_events(path, limit=100)
        ]
        self.assertEqual(events.count((7, 'discovered')), 1)
        self.assertNotIn((7, 'absent'), events)
        self.assertEqual(events.count((8, 'discovered')), 1)
        self.assertEqual(events.count((8, 'absent')), 1)
        gaps = read_gaps(path)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['reason'], 'restart')
        self.assertEqual(gaps[0]['started_unix'], 1_000)
        self.assertIsNotNone(gaps[0]['ended_unix'])
        absent = next(row for row in read_events(path, limit=100) if row['pid'] == 8 and row['event_type'] == 'absent')
        self.assertGreater(absent['observed_unix'], gaps[0]['started_unix'])
        self.assertLessEqual(absent['observed_unix'], gaps[0]['ended_unix'])

    def test_restart_with_the_same_processes_adds_no_presence_events(self):
        text = '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
'''
        config = self.config(text)
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        alive = ProcessFact(7, 70, 'sleep')
        opened = reconcile((), ProcessList('ok', (alive,), True), (), 1_000)
        store.publish_presence(1_000, opened.changes, state='ok', heartbeat=True)
        before = store.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        store.close()
        restarted = ProcessesStore(self.config(text))
        self.addCleanup(restarted.close)

        class Host:
            def list_processes(self, timeout):
                return ProcessList('ok', (alive,), True)

        run_processes(
            restarted.config, threading.Event(), host=Host(), services=_Idle(), docker=_Idle(),
            clock=_Clock(), store=restarted, inline=True, presence=_Feed())
        after = restarted.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        self.assertEqual(after, before)
        from watch_dog.processes.reader import read_gaps, read_presence
        self.assertEqual({row['pid'] for row in read_presence(restarted.config.storage.path)}, {7})
        gaps = read_gaps(restarted.config.storage.path)
        self.assertEqual([row['reason'] for row in gaps], ['restart'])
        self.assertIsNotNone(gaps[0]['ended_unix'])

    def test_an_unidentified_exit_keeps_the_new_pid_and_asks_for_a_walk(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
''')
        fresh = ProcessFact(111, 2_000_000, 'fresh')

        class Host:
            def list_processes(self, timeout):
                return ProcessList('ok', (fresh,), True)

        class Source:
            def __init__(self):
                self.polls = 0

            def start(self):
                return True

            def poll(self):
                self.polls += 1
                if self.polls == 2:
                    return [KernelEvent('exit', 111, at=5)]
                return []

            def close(self):
                pass

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        run_processes(
            config, threading.Event(), host=Host(), services=_Idle(), docker=_Idle(),
            clock=_Clock(), store=store, inline=True, presence=Source())
        from watch_dog.processes.reader import read_events, read_gaps, read_presence
        path = config.storage.path
        self.assertEqual({row['pid'] for row in read_presence(path)}, {111})
        events = [(row['pid'], row['event_type']) for row in read_events(path, limit=100)]
        self.assertEqual(events, [(111, 'discovered')])
        self.assertEqual([row['reason'] for row in read_gaps(path)], ['ambiguous_event'])

    def test_a_loss_during_reconcile_does_not_close_anyone_until_the_next_full_walk(self):
        config = self.config('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "loss-reconcile.sqlite3"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
''')
        kept = ProcessFact(1, 10, 'kept')
        gone = ProcessFact(2, 20, 'gone')
        host = _ScriptHost([(kept, gone), (kept,), (kept,)])
        source = _LossOnCall(3)
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        clock = _ManualClock()
        request = threading.Event()
        pump = _PresencePump(config, host, store, PresenceBook(), source, request, _Quiet())
        pump.turn(clock, threading.Event())
        request.set()
        clock.now = 101
        pump.turn(clock, threading.Event())
        self.assertEqual(sorted(item.pid for item in pump.book.snapshot().processes), [1, 2])
        from watch_dog.processes.reader import read_events, read_gaps, read_sources
        path = config.storage.path
        self.assertNotIn('absent', [row['event_type'] for row in read_events(path, limit=100)])
        gaps = read_gaps(path)
        self.assertEqual([row['reason'] for row in gaps], ['event_loss'])
        self.assertIsNone(gaps[0]['ended_unix'])
        self.assertNotEqual(read_sources(path)[-1]['state'], 'ok')
        clock.now = 102
        pump.turn(clock, threading.Event())
        self.assertEqual([item.pid for item in pump.book.snapshot().processes], [1])
        events = [(row['pid'], row['event_type']) for row in read_events(path, limit=100)]
        self.assertEqual(events.count((2, 'absent')), 1)
        self.assertNotIn((1, 'absent'), events)
        gaps = read_gaps(path)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['reason'], 'event_loss')
        self.assertEqual(gaps[0]['started_unix'], 101)
        self.assertEqual(gaps[0]['ended_unix'], 102)

    def test_a_blocked_presence_write_is_replayed_once_for_start_exit_and_a_gap(self):
        fact = ProcessFact(111, 1_000_000, 'worker')
        started = self._blocked_presence(fact, 'start')
        self._assert_recovered(started, fact, 'discovered')
        exited = self._blocked_presence(fact, 'exit')
        self._assert_recovered(exited, None, 'absent')
        gap = self._blocked_presence(fact, 'lost')
        from watch_dog.processes.reader import read_gaps
        reasons = {row['reason'] for row in read_gaps(gap.config.storage.path)}
        self.assertIn('event_loss', reasons)
        self.assertIn('storage_unavailable', reasons)
        _tracked(
            gap.config, gap.host, _Idle(), gap.store, 200, 200, gap.config.tracked,
            _Quiet(), gap.book)
        tracked = gap.store.conn.execute(
            "SELECT COUNT(*) AS n FROM polls WHERE source='tracked'").fetchone()
        self.assertEqual(tracked['n'], 1)

    def _blocked_presence(self, fact, kind):
        config = self.config(f'''
project_id = "demo"
host_id = "host-a"
[storage]
path = "{kind}.sqlite3"
[tracked]
enabled = true
interval_seconds = 60
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
''')
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        host = _HoldHost(() if kind == 'start' else (fact,))
        source = _HoldSource()
        clock = _ManualClock()
        pump = _PresencePump(config, host, store, PresenceBook(), source, threading.Event(), _Quiet())
        pump.turn(clock, threading.Event())
        if kind == 'start':
            host.current = (fact,)
            source.pending = [KernelEvent('start', fact.pid, fact.started_us, fact.pid, fact.name, at=101)]
        elif kind == 'exit':
            host.current = ()
            source.pending = [KernelEvent('exit', fact.pid, fact.started_us, fact.pid, at=101)]
        else:
            source.pending = [KernelEvent('lost', at=101)]
        clock.now = 101
        store.conn.execute('PRAGMA busy_timeout=0')
        with closing(sqlite3.connect(config.storage.path)) as second:
            second.execute('BEGIN IMMEDIATE')
            pump.turn(clock, threading.Event())
            self.assertEqual(
                [item.pid for item in pump.book.snapshot().processes],
                [] if kind == 'start' else [fact.pid])
            present = store.conn.execute(
                'SELECT pid FROM processes_presence_v1').fetchall()
            self.assertEqual([row['pid'] for row in present], [] if kind == 'start' else [fact.pid])
        clock.now = 102
        pump.turn(clock, threading.Event())
        pump.config = config
        pump.store = store
        pump.host = host
        return pump

    def _assert_recovered(self, pump, live, event_type):
        from watch_dog.processes.reader import read_events, read_gaps, read_sources
        path = pump.config.storage.path
        memory = [item.pid for item in pump.book.snapshot().processes]
        stored = [row['pid'] for row in pump.store.conn.execute('SELECT pid FROM processes_presence_v1')]
        expected = [] if live is None else [live.pid]
        self.assertEqual(memory, expected)
        self.assertEqual(stored, expected)
        events = [row['event_type'] for row in read_events(path, limit=100)]
        self.assertEqual(events.count(event_type), 1)
        self.assertIn('storage_unavailable', {row['detail'] for row in read_sources(path)})
        self.assertIn('storage_unavailable', {row['reason'] for row in read_gaps(path)})


class _Quiet:
    def line(self, message):
        return None


class _ManualClock:
    def __init__(self):
        self.now = 100

    def wall(self):
        return self.now

    def monotonic(self):
        return self.now


class _ScriptHost:
    def __init__(self, walks):
        self.walks = list(walks)

    def list_processes(self, timeout):
        current = self.walks.pop(0)
        return ProcessList('ok', current, True)


class _LossOnCall:
    def __init__(self, call):
        self.call = call
        self.calls = 0

    def start(self):
        return True

    def poll(self):
        self.calls += 1
        if self.calls == self.call:
            return [KernelEvent('lost', at=101)]
        return []

    def close(self):
        return None


class _HoldHost:
    def __init__(self, current):
        self.current = current

    def list_processes(self, timeout):
        return ProcessList('ok', self.current, True)


class _HoldSource:
    def __init__(self):
        self.pending = []

    def start(self):
        return True

    def poll(self):
        events = self.pending
        self.pending = []
        return events

    def close(self):
        return None


class _Feed:
    def start(self):
        return True

    def poll(self):
        return []

    def close(self):
        pass


class _Lossy:
    def __init__(self):
        self.polls = 0

    def start(self):
        return True

    def poll(self):
        self.polls += 1
        if self.polls == 2:
            return [KernelEvent('lost', at=5)]
        return []

    def close(self):
        pass


class _LateSource:
    def __init__(self):
        self.starts = 0
        self.detail = 'event_source_unavailable'

    def start(self):
        self.starts += 1
        if self.starts == 1:
            return False
        self.detail = None
        return True

    def poll(self):
        return []

    def close(self):
        pass


class _Idle:
    def lookup(self, units, timeout):
        raise AssertionError('no services are configured')

    def collect(self, timeout, max_inflight):
        raise AssertionError('docker is disabled')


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
