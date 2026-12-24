"""Independent Processes coverage for gaps, skips, and incomplete polls."""
from pathlib import Path
import tempfile
import unittest

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import ContainerObservation, DockerPoll
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.reader import read_census, read_events, read_gaps, read_samples, read_sources
from watch_dog.processes.sources import (
    CounterSnapshot, ProcessFact, ProcessList, fold_container, fold_members, process_identity,
)
from watch_dog.processes.storage import ProcessesStore


def _fact(pid, started, *, cpu=1.0, memory=20, read_bytes=10, write_bytes=4, disk=True, name='app'):
    return ProcessFact(
        pid, started, name, '/usr/bin/app', 1, 1, cpu, memory, read_bytes, write_bytes, disk)


def _config(folder):
    path = folder / 'watch-dog-processes.toml'
    path.write_text('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[docker]
enabled = false
''', encoding='utf-8')
    return load_processes_config(path, platform='linux')


class CounterGapTests(unittest.TestCase):
    def test_first_reading_is_a_gap_and_equal_counters_are_a_measured_zero(self):
        member = _fact(3, 30, cpu=4.0, read_bytes=80, write_bytes=15)
        key = process_identity('host-a', member)
        first, counters = fold_members(
            [(key, member)], {}, 50, complete=True, require_disk=False, require_network=False)
        self.assertEqual(first.cpu_state, 'gap')
        self.assertIsNone(first.cpu_percent)
        self.assertEqual(first.read_state, 'gap')
        self.assertIsNone(first.read_bytes)
        self.assertEqual(first.write_state, 'gap')
        self.assertEqual(first.memory_state, 'ok')
        self.assertEqual(first.rx_state, 'unavailable')
        self.assertIsNone(first.rx_bytes)
        later = _fact(3, 30, cpu=4.0, read_bytes=80, write_bytes=15)
        second, _ = fold_members(
            [(key, later)], counters, 70, complete=True, require_disk=False, require_network=False)
        self.assertEqual(second.cpu_state, 'ok')
        self.assertEqual(second.cpu_percent, 0.0)
        self.assertEqual(second.read_bytes, 0)
        self.assertEqual(second.read_state, 'ok')
        self.assertEqual(second.write_bytes, 0)
        self.assertEqual(second.write_state, 'ok')

    def test_missing_disk_reading_keeps_the_previous_baseline(self):
        key = 'process:host-a:3:30'
        previous = {key: CounterSnapshot(4.0, 50, 80, 15, None, None, 50, 50)}
        missing = _fact(3, 30, cpu=5.0, read_bytes=None, write_bytes=None, disk=False)
        skipped, kept = fold_members(
            [(key, missing)], previous, 80, complete=True, require_disk=False, require_network=False)
        self.assertEqual(skipped.read_state, 'unavailable')
        self.assertIsNone(skipped.read_bytes)
        self.assertEqual(kept[key].read_bytes, 80)
        self.assertEqual(kept[key].read_at, 50)
        recovered = _fact(3, 30, cpu=6.0, read_bytes=100, write_bytes=19, disk=True)
        later, _ = fold_members(
            [(key, recovered)], kept, 110, complete=True, require_disk=False, require_network=False)
        self.assertEqual(later.read_bytes, 20)
        self.assertEqual(later.read_state, 'ok')
        self.assertEqual((later.read_from, later.read_to), (50, 110))
        self.assertEqual(later.write_bytes, 4)
        self.assertEqual((later.write_from, later.write_to), (50, 110))

    def test_decreased_counter_and_replaced_instance_are_gaps(self):
        key = 'process:host-a:3:30'
        previous = {key: CounterSnapshot(9.0, 40, 200, 70, None, None, 40, 40)}
        reset = _fact(3, 30, cpu=1.0, read_bytes=5, write_bytes=70)
        sample, snapshot = fold_members(
            [(key, reset)], previous, 55, complete=True, require_disk=False, require_network=False)
        self.assertEqual(sample.cpu_state, 'gap')
        self.assertEqual(sample.read_state, 'gap')
        self.assertIsNone(sample.read_bytes)
        self.assertEqual(snapshot[key].read_bytes, 5)
        newborn = _fact(3, 90, cpu=0.2, read_bytes=1, write_bytes=1)
        fresh, _ = fold_members(
            [(process_identity('host-a', newborn), newborn)], snapshot, 70,
            complete=True, require_disk=False, require_network=False)
        self.assertEqual(fresh.cpu_state, 'gap')
        self.assertEqual(fresh.write_state, 'gap')

    def test_windows_host_process_keeps_disk_unavailable(self):
        member = _fact(3, 30, read_bytes=500, write_bytes=700, disk=False)
        sample, _ = fold_members(
            [(process_identity('host-a', member), member)], {}, 10,
            complete=True, require_disk=False, require_network=False)
        self.assertEqual(sample.read_state, 'unavailable')
        self.assertEqual(sample.write_state, 'unavailable')
        self.assertIsNone(sample.write_bytes)
        self.assertEqual(sample.coverage, 'complete')

    def test_incomplete_membership_sums_known_memory_and_marks_partial(self):
        known = _fact(1, 1, memory=30)
        unknown = ProcessFact(2, 2, 'app', '/usr/bin/app', 1, 1, 1.0, None, 1, 1, True)
        sample, _ = fold_members(
            [(process_identity('h', known), known), (process_identity('h', unknown), unknown)],
            {}, 12, complete=False, require_disk=False, require_network=False)
        self.assertEqual(sample.memory_bytes, 30)
        self.assertEqual(sample.memory_state, 'partial')
        self.assertEqual(sample.coverage, 'partial')

    def test_container_missing_network_does_not_become_zero(self):
        first = fold_container(
            None,
            SimpleObservation(cpu_seconds=1.0, memory_bytes=8, read_bytes=3, write_bytes=3, rx_bytes=4, tx_bytes=4),
            20)
        self.assertEqual(first.rx_state, 'gap')
        missing = fold_container(
            first.counters,
            SimpleObservation(cpu_seconds=1.2, memory_bytes=8, read_bytes=3, write_bytes=5, rx_bytes=None, tx_bytes=None),
            40)
        self.assertEqual(missing.write_bytes, 2)
        self.assertEqual(missing.rx_state, 'unavailable')
        self.assertIsNone(missing.rx_bytes)
        self.assertEqual(missing.coverage, 'complete')


class SimpleObservation:
    def __init__(self, **kwargs):
        self.cpu_seconds = kwargs.get('cpu_seconds')
        self.memory_bytes = kwargs.get('memory_bytes')
        self.read_bytes = kwargs.get('read_bytes')
        self.write_bytes = kwargs.get('write_bytes')
        self.rx_bytes = kwargs.get('rx_bytes')
        self.tx_bytes = kwargs.get('tx_bytes')


class PresenceGapTests(unittest.TestCase):
    def test_partial_or_unavailable_walk_does_not_confirm_absence(self):
        alive = ProcessFact(1, 10, 'a')
        other = ProcessFact(2, 20, 'b')
        partial = reconcile(
            (alive, other), ProcessList('partial', (alive,), False, 'timeout'), (), 30)
        self.assertFalse(partial.complete)
        self.assertEqual({item.pid for item in partial.facts}, {1, 2})
        self.assertEqual(partial.changes, ())
        lost = reconcile(
            (alive, other), ProcessList('unavailable', (), False, 'source_error'), (), 40)
        self.assertEqual({item.pid for item in lost.facts}, {1, 2})
        self.assertEqual(lost.changes, ())

    def test_event_loss_keeps_the_previous_set(self):
        alive = ProcessFact(8, 80, 'keep')
        result = reconcile((alive,), None, (KernelEvent('lost', at=9),), 10)
        self.assertEqual(result.facts, (alive,))
        self.assertEqual(result.changes, ())
        self.assertFalse(result.complete)
        self.assertEqual(result.detail, 'event_loss')

    def test_complete_walk_confirms_absence_only_after_success(self):
        gone = ProcessFact(4, 40, 'gone')
        stay = ProcessFact(5, 50, 'stay')
        result = reconcile((gone, stay), ProcessList('ok', (stay,), True), (), 60)
        self.assertTrue(result.complete)
        self.assertEqual([item.pid for item in result.facts], [5])
        self.assertEqual([(item.action, item.fact.pid) for item in result.changes], [('absent', 4)])


class StorageSkipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ProcessesStore(_config(self.root))
        self.addCleanup(self.store.close)

    def test_partial_census_does_not_close_missing_processes(self):
        first, second = _fact(1, 10, disk=False), _fact(2, 20, disk=False)
        self.store.publish_census(600, 600, 'ok', (first, second))
        self.store.publish_census(1200, 1200, 'partial', (first,))
        live = self.store.conn.execute(
            "SELECT COUNT(*) AS n FROM instances WHERE kind='process' AND observed=1").fetchone()['n']
        self.assertEqual(live, 2)
        self.assertFalse(any(row['event_type'] == 'absent' for row in read_events(self.store.config.storage.path)))
        self.store.publish_census(1800, 1800, 'unavailable', ())
        sources = read_sources(self.store.config.storage.path, source='census')
        self.assertEqual([row['state'] for row in sources], ['ok', 'partial', 'unavailable'])
        self.assertEqual(read_census(self.store.config.storage.path, start=1800, end=1801), [])

    def test_skipped_slot_stays_empty_and_republish_is_ignored(self):
        seen = (_fact(1, 10, disk=False),)
        self.assertTrue(self.store.publish_census(600, 600, 'ok', seen))
        self.assertFalse(self.store.publish_census(600, 601, 'ok', seen))
        self.assertTrue(self.store.publish_census(1800, 1800, 'ok', seen))
        slots = [row['slot_start'] for row in read_census(self.store.config.storage.path)]
        self.assertEqual(slots, [600, 1800])
        self.assertNotIn(1200, slots)

    def test_unavailable_docker_poll_does_not_invent_container_absence(self):
        started = '2026-12-01T00:00:00Z'
        running = ContainerObservation('cid', 'web', started, True, 1.0, 10, 4, 5, 1, 1)
        self.store.publish_docker(30, 30, DockerPoll('ok', (running,), None, True), 30)
        self.store.publish_docker(60, 60, DockerPoll('unavailable', (), 'access_denied', False), 30)
        latest = self.store.conn.execute(
            "SELECT runtime_state FROM instances WHERE kind='container'").fetchone()
        self.assertEqual(latest['runtime_state'], 'running')
        denial = read_sources(self.store.config.storage.path, source='docker')[-1]
        self.assertEqual((denial['state'], denial['detail']), ('unavailable', 'access_denied'))
        samples = read_samples(self.store.config.storage.path, subject_kind='container')
        self.assertEqual(len(samples), 1)

    def test_presence_gap_stays_open_until_a_complete_walk(self):
        self.store.publish_presence(
            100, (), state='partial', detail='restart', gap=(100, None, 'restart'), heartbeat=True)
        opened = read_gaps(self.store.config.storage.path)
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]['reason'], 'restart')
        self.assertIsNone(opened[0]['ended_unix'])
        self.store.publish_presence(
            140, (), state='ok', gap=(100, 140, 'restart'), heartbeat=True)
        closed = read_gaps(self.store.config.storage.path)
        self.assertEqual(closed[0]['ended_unix'], 140)
        self.assertEqual(closed[0]['reason'], 'restart')


if __name__ == '__main__':
    unittest.main()
