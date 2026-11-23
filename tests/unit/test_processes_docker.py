import json
import unittest

from watch_dog.processes.docker import (
    ContainerObservation, DockerError, collect_docker, parse_container_list, parse_started_at, parse_stats,
)


class FakeDocker:
    def __init__(self, listed, started=None, stats=None, list_error=None, stats_error=None):
        self.listed = listed
        self.started = started or {}
        self.samples = stats or {}
        self.list_error = list_error
        self.stats_error = stats_error
        self.stats_calls = []

    def list_containers(self):
        if self.list_error:
            raise DockerError(self.list_error)
        return self.listed

    def started_at(self, container_id):
        return self.started.get(container_id)

    def stats(self, container_id):
        self.stats_calls.append(container_id)
        if self.stats_error:
            raise DockerError(self.stats_error)
        return self.samples[container_id]


class DockerFixtureTests(unittest.TestCase):
    def test_list_stop_delete_restart_and_replacement(self):
        listed = parse_container_list([
            {'Id': 'same', 'Names': ['/web'], 'State': 'running'},
            {'Id': 'other', 'Names': ['/db'], 'State': 'running'},
        ])
        self.assertEqual(listed[0][1], 'web')
        stopped = parse_container_list([
            {'Id': 'same', 'Names': ['/web'], 'State': 'exited'},
            {'Id': 'other', 'Names': ['/db'], 'State': 'running'},
        ])
        deleted = parse_container_list([{'Id': 'other', 'Names': ['/db'], 'State': 'running'}])
        replaced = parse_container_list([{'Id': 'brand-new', 'Names': ['/web'], 'State': 'running'}])
        self.assertEqual([row[0] for row in stopped], ['same', 'other'])
        self.assertFalse(stopped[0][2])
        self.assertEqual([row[0] for row in deleted], ['other'])
        self.assertEqual(replaced[0][0], 'brand-new')
        self.assertIsNone(parse_started_at({'State': {'StartedAt': '0001-01-01T00:00:00Z'}}))
        self.assertEqual(
            parse_started_at({'State': {'StartedAt': '2026-11-23T01:00:00.1Z'}}),
            '2026-11-23T01:00:00.1Z')

    def test_full_list_confirms_absence_and_api_failure_does_not(self):
        stats = (1.0, 10, 1, 2, 3, 4)
        client = FakeDocker(
            (('gone', 'gone', False), ('stay', 'stay', True)),
            {'stay': '2026-11-23T01:00:00Z'},
            {'stay': stats})
        poll = collect_docker(client, timeout=5, max_inflight=2)
        self.assertEqual(poll.state, 'ok')
        self.assertTrue(poll.list_complete)
        self.assertEqual({item.container_id for item in poll.containers}, {'gone', 'stay'})
        denied = collect_docker(FakeDocker((), list_error='access_denied'), 5, 1)
        self.assertEqual(denied.state, 'unavailable')
        self.assertEqual(denied.detail, 'access_denied')
        self.assertFalse(denied.list_complete)
        self.assertEqual(denied.containers, ())
        down = collect_docker(FakeDocker((), list_error='unreachable'), 5, 1)
        self.assertEqual(down.detail, 'unreachable')
        self.assertFalse(down.list_complete)

    def test_a_missing_stats_field_stays_absent_and_a_failed_stats_call_keeps_the_container(self):
        payload = {
            'cpu_stats': {'cpu_usage': {'total_usage': 2_000_000_000}},
            'memory_stats': {},
            'blkio_stats': {'io_service_bytes_recursive': [
                {'op': 'Read', 'value': 8}, {'op': 'Write', 'value': 0},
            ]},
        }
        cpu, memory, read_bytes, write_bytes, rx_bytes, tx_bytes = parse_stats(payload)
        self.assertEqual(cpu, 2.0)
        self.assertIsNone(memory)
        self.assertEqual(read_bytes, 8)
        self.assertEqual(write_bytes, 0)
        self.assertIsNone(rx_bytes)
        self.assertIsNone(tx_bytes)
        empty_net = parse_stats({'networks': {}, 'memory_stats': {'usage': 0}, 'cpu_stats': {'cpu_usage': {'total_usage': 0}}})
        self.assertEqual(empty_net[4], 0)
        self.assertEqual(empty_net[5], 0)
        client = FakeDocker(
            (('abc', 'web', True),),
            {'abc': '2026-11-23T01:00:00Z'},
            stats_error='unreachable')
        poll = collect_docker(client, timeout=5, max_inflight=1)
        self.assertTrue(poll.list_complete)
        self.assertEqual(poll.state, 'partial')
        self.assertEqual(poll.containers[0].container_id, 'abc')
        self.assertIsNone(poll.containers[0].cpu_seconds)
        self.assertIsInstance(poll.containers[0], ContainerObservation)

    def test_stats_json_sums_devices_and_rejects_a_bad_list(self):
        raw = json.loads('''
        {"networks": {"eth0": {"rx_bytes": 2, "tx_bytes": 3}, "eth1": {"rx_bytes": 5, "tx_bytes": 7}},
         "blkio_stats": {"io_service_bytes_recursive": [
            {"op": "Read", "value": 10}, {"op": "Read", "value": 1}, {"op": "Write", "value": 4}]}}
        ''')
        _, _, read_bytes, write_bytes, rx_bytes, tx_bytes = parse_stats(raw)
        self.assertEqual((read_bytes, write_bytes, rx_bytes, tx_bytes), (11, 4, 7, 10))
        one_direction = parse_stats({'networks': {'eth0': {'tx_bytes': 120}}})
        self.assertIsNone(one_direction[4])
        self.assertEqual(one_direction[5], 120)
        explicit = parse_stats({'networks': {'eth0': {'rx_bytes': 0, 'tx_bytes': 0}}})
        self.assertEqual((explicit[4], explicit[5]), (0, 0))
        absent = parse_stats({'cpu_stats': {'cpu_usage': {'total_usage': 0}}})
        self.assertIsNone(absent[4])
        self.assertIsNone(absent[5])
        write_only = parse_stats({'blkio_stats': {'io_service_bytes_recursive': [{'op': 'Write', 'value': 9}]}})
        self.assertIsNone(write_only[2])
        self.assertEqual(write_only[3], 9)
        disk_zero = parse_stats({'blkio_stats': {'io_service_bytes_recursive': [
            {'op': 'Read', 'value': 0}, {'op': 'Write', 'value': 0}]}})
        self.assertEqual((disk_zero[2], disk_zero[3]), (0, 0))
        damaged = parse_stats({'blkio_stats': {'io_service_bytes_recursive': [
            {'op': 'Read', 'value': 100},
            {'op': 'Write', 'value': 27},
            {'op': 'Read', 'value': 200},
            {'op': 'Write'},
        ]}})
        self.assertEqual(damaged[2], 300)
        self.assertIsNone(damaged[3])
        cgroup_v2 = parse_stats({'blkio_stats': {'io_service_bytes_recursive': [
            {'op': 'read', 'value': 483328},
            {'op': 'write', 'value': 401739776},
        ]}})
        self.assertEqual((cgroup_v2[2], cgroup_v2[3]), (483328, 401739776))
        mixed_case = parse_stats({'blkio_stats': {'io_service_bytes_recursive': [
            {'op': 'Read', 'value': 1},
            {'op': 'read', 'value': 2},
            {'op': 'WRITE', 'value': 4},
        ]}})
        self.assertEqual((mixed_case[2], mixed_case[3]), (3, 4))
        damaged_lower = parse_stats({'blkio_stats': {'io_service_bytes_recursive': [
            {'op': 'read', 'value': 483328},
            {'op': 'write'},
        ]}})
        self.assertEqual(damaged_lower[2], 483328)
        self.assertIsNone(damaged_lower[3])
        with self.assertRaises(DockerError):
            parse_container_list({'Id': 'abc'})


if __name__ == '__main__':
    unittest.main()
