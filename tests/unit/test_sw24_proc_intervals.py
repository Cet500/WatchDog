"""Independent Processes coverage for measured intervals versus schedule slots."""
from pathlib import Path
import tempfile
import unittest

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import ContainerObservation, DockerPoll
from watch_dog.processes.reader import read_samples
from watch_dog.processes.runner import slot_to_sample
from watch_dog.processes.sources import (
    CounterSnapshot, ProcessFact, fold_container, fold_members, process_identity,
)
from watch_dog.processes.storage import ProcessesStore


def _member(pid, started, cpu, read_bytes, write_bytes):
    return ProcessFact(
        pid, started, 'app', '/usr/bin/app', 1, 1, cpu, 12, read_bytes, write_bytes, True)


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


class MeasuredIntervalTests(unittest.TestCase):
    def test_cpu_and_disk_use_the_actual_gap_not_a_nominal_period(self):
        first = _member(4, 40, 2.0, 10, 10)
        key = process_identity('host-a', first)
        _, counters = fold_members(
            [(key, first)], {}, 1000, complete=True, require_disk=False, require_network=False)
        later = _member(4, 40, 3.5, 40, 16)
        sample, _ = fold_members(
            [(key, later)], counters, 1120, complete=True, require_disk=False, require_network=False)
        self.assertAlmostEqual(sample.cpu_percent, 1.5 / 120 * 100)
        self.assertEqual((sample.cpu_from, sample.cpu_to), (1000, 1120))
        self.assertEqual(sample.read_bytes, 30)
        self.assertEqual((sample.read_from, sample.read_to), (1000, 1120))
        self.assertEqual((sample.disk_from, sample.disk_to), (1000, 1120))
        self.assertNotEqual(sample.cpu_to - sample.cpu_from, 60)

    def test_skipped_direction_keeps_its_own_clock(self):
        key = 'process:host-a:4:40'
        previous = {key: CounterSnapshot(2.0, 1000, 10, 10, None, None, 1000, 1000)}
        hole = ProcessFact(4, 40, 'app', '/usr/bin/app', 1, 1, 2.4, 12, None, 18, True)
        skipped, kept = fold_members(
            [(key, hole)], previous, 1060, complete=True, require_disk=False, require_network=False)
        self.assertEqual(skipped.read_state, 'unavailable')
        self.assertIsNone(skipped.read_from)
        self.assertEqual(skipped.write_bytes, 8)
        self.assertEqual((skipped.write_from, skipped.write_to), (1000, 1060))
        self.assertIsNone(skipped.disk_from)
        recovered = _member(4, 40, 3.0, 25, 21)
        later, _ = fold_members(
            [(key, recovered)], kept, 1120, complete=True, require_disk=False, require_network=False)
        self.assertEqual(later.read_bytes, 15)
        self.assertEqual((later.read_from, later.read_to), (1000, 1120))
        self.assertEqual(later.write_bytes, 3)
        self.assertEqual((later.write_from, later.write_to), (1060, 1120))
        self.assertIsNone(later.disk_from)
        self.assertIsNone(later.disk_to)

    def test_group_members_on_different_windows_are_a_gap(self):
        left = _member(4, 40, 4.0, 20, 8)
        right = _member(5, 50, 7.0, 30, 9)
        previous = {
            process_identity('host-a', left): CounterSnapshot(2.0, 1000, 10, 4, None, None, 1000, 1000),
            process_identity('host-a', right): CounterSnapshot(3.0, 1060, 12, 5, None, None, 1060, 1060),
        }
        sample, _ = fold_members(
            [(process_identity('host-a', left), left), (process_identity('host-a', right), right)],
            previous, 1120, complete=True, require_disk=False, require_network=False)
        self.assertEqual(sample.cpu_state, 'gap')
        self.assertIsNone(sample.cpu_percent)
        self.assertIsNone(sample.cpu_from)
        self.assertEqual(sample.read_state, 'gap')
        self.assertIsNone(sample.read_from)
        self.assertEqual(sample.memory_bytes, 24)
        self.assertEqual(sample.memory_state, 'ok')

    def test_container_skip_widens_the_next_measured_window(self):
        first = fold_container(
            None,
            SimpleStats(1.0, 10, 10, 5, 7, 8),
            12000)
        skipped_baseline = first.counters
        second = fold_container(skipped_baseline, SimpleStats(1.5, 10, 1210, 5, 7, 11), 12120)
        self.assertEqual(second.read_bytes, 1200)
        self.assertEqual((second.disk_from, second.disk_to), (12000, 12120))
        self.assertEqual((second.cpu_from, second.cpu_to), (12000, 12120))
        self.assertAlmostEqual(second.cpu_percent, 0.5 / 120 * 100)
        third = fold_container(second.counters, SimpleStats(2.0, 10, 1210, 9, 8, 11), 12150)
        self.assertEqual((third.disk_from, third.disk_to), (12120, 12150))
        self.assertEqual(third.disk_to - third.disk_from, 30)


class SimpleStats:
    def __init__(self, cpu_seconds, memory_bytes, read_bytes, write_bytes, rx_bytes, tx_bytes):
        self.cpu_seconds = cpu_seconds
        self.memory_bytes = memory_bytes
        self.read_bytes = read_bytes
        self.write_bytes = write_bytes
        self.rx_bytes = rx_bytes
        self.tx_bytes = tx_bytes


class SlotAndStorageIntervalTests(unittest.TestCase):
    def test_slot_helper_refuses_a_repeated_or_older_slot(self):
        self.assertEqual(slot_to_sample(125, 60, None), 120)
        self.assertIsNone(slot_to_sample(125, 60, 120))
        self.assertIsNone(slot_to_sample(119, 60, 120))
        self.assertEqual(slot_to_sample(180, 60, 120), 180)

    def test_published_sample_keeps_slot_and_measured_bounds_apart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ProcessesStore(_config(Path(tmp.name)))
        self.addCleanup(store.close)
        started = '2026-12-01T00:00:00Z'
        first = ContainerObservation('abc', 'web', started, True, 1.0, 10, 10, 5, 7, 8)
        store.publish_docker(12000, 12000, DockerPoll('ok', (first,), None, True), 60)
        store.publish_docker(12060, 12060, DockerPoll('unavailable', (), 'unreachable', False), 60)
        second = ContainerObservation('abc', 'web', started, True, 1.5, 10, 1210, 5, 7, 11)
        store.publish_docker(12120, 12120, DockerPoll('ok', (second,), None, True), 60)
        row = read_samples(store.config.storage.path, subject_kind='container')[-1]
        self.assertEqual((row['slot_start'], row['slot_end']), (12120, 12180))
        self.assertEqual((row['disk_from'], row['disk_to']), (12000, 12120))
        self.assertEqual((row['cpu_from'], row['cpu_to']), (12000, 12120))
        self.assertNotEqual((row['slot_start'], row['slot_end']), (row['disk_from'], row['disk_to']))
        self.assertEqual(row['read_bytes'], 1200)
        overlapping = read_samples(store.config.storage.path, subject_kind='container', start=12170, end=12190)
        self.assertEqual(len(overlapping), 1)
        outside = read_samples(store.config.storage.path, subject_kind='container', start=12180, end=12200)
        self.assertEqual(outside, [])

    def test_direction_gap_in_storage_leaves_shared_disk_bounds_empty(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ProcessesStore(_config(Path(tmp.name)))
        self.addCleanup(store.close)
        started = '2026-12-01T00:00:00Z'
        store.publish_docker(200, 200, DockerPoll('ok', (
            ContainerObservation('one', 'web', started, True, 1.0, 10, 100, 100, 1, 1),
        ), None, True), 30)
        store.publish_docker(230, 230, DockerPoll('ok', (
            ContainerObservation('one', 'web', started, True, 1.2, 10, None, 120, 1, 1),
        ), None, True), 30)
        store.publish_docker(260, 260, DockerPoll('ok', (
            ContainerObservation('one', 'web', started, True, 1.4, 10, 170, 140, 1, 1),
        ), None, True), 30)
        row = read_samples(store.config.storage.path, subject_kind='container')[-1]
        self.assertEqual((row['read_from'], row['read_to']), (200, 260))
        self.assertEqual((row['write_from'], row['write_to']), (230, 260))
        self.assertEqual(row['read_bytes'], 70)
        self.assertEqual(row['write_bytes'], 20)
        self.assertIsNone(row['disk_from'])
        self.assertIsNone(row['disk_to'])


if __name__ == '__main__':
    unittest.main()
