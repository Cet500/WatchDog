"""Audit checks for metrics storage writes, latest, identity, rollup and retention."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_device_links, read_history, read_latest, read_latest_details
from watch_dog.metrics.runner import _commit_polls, _host_polls, _poll_extended
from watch_dog.metrics.sources import HostReading, Observation
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore


SSD_A = 'naa.5000cca0aaaa1111'
SSD_B = 'naa.5000cca0bbbb2222'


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

CPU_ONLY = '''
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
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''

CORES = '''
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
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[cores]
interval_seconds = 10
[disk]
enabled = false
[swap_activity]
enabled = false
[network]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''

DISK_VOLUMES = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 5
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 5
[disk]
interval_seconds = 5
[swap_activity]
enabled = false
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''

RETENTION_RAW = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 30
stages = []
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


class AuditMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text=CPU_ONLY):
        store = MetricsStore(self.config(text))
        self.addCleanup(store.close)
        return store

    def latest_map(self, store):
        return {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}

    def test_combined_host_polls_store_cpu_and_memory_together(self):
        store = self.open(CPU_MEMORY)
        log = _Log()
        host = SimpleNamespace(read=lambda: HostReading(
            cpu_percent=11, cpu_ready=True, memory_total=10, memory_available=4, swap_total=0, swap_used=0))
        groups = (store.config.group('cpu'), store.config.group('memory'))
        polls = _host_polls(store, groups, host, 1000, log)
        self.assertEqual([poll[0] for poll in polls], ['cpu', 'memory'])
        _commit_polls(store, polls, log)
        latest = self.latest_map(store)
        self.assertEqual(latest['cpu.utilization', 'host']['value'], 11)
        self.assertEqual(latest['memory.available', 'host']['value'], 4)
        self.assertEqual(latest['memory.used', 'host']['value'], 6)
        self.assertEqual(store.cursor('cpu'), 1000)
        self.assertEqual(store.cursor('memory'), 1000)
        self.assertEqual(log.lines, [])

    def test_combined_commit_rolls_back_every_group_when_one_slot_is_invalid(self):
        store = self.open(CPU_MEMORY)
        store.commit_polls((
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),), {}),
            ('memory', 1000, 10, 1000, (
                Observation('memory.available', 4, None),
                Observation('memory.used', 6, None),
            ), {}),
        ))
        before_windows = store.windows()
        before_latest = self.latest_map(store)
        with self.assertRaises(MetricsStorageError):
            store.commit_polls((
                ('cpu', 1010, 10, 1010, (Observation('cpu.utilization', 12, None),), {}),
                ('memory', 1011, 10, 1011, (
                    Observation('memory.available', 3, None),
                    Observation('memory.used', 7, None),
                ), {}),
            ))
        self.assertEqual(store.windows(), before_windows)
        self.assertEqual(self.latest_map(store), before_latest)
        self.assertEqual(store.cursor('cpu'), 1000)
        self.assertEqual(store.cursor('memory'), 1000)

    def test_runner_fallback_keeps_the_valid_group_when_the_sibling_poll_fails(self):
        store = self.open(CPU_MEMORY)
        log = _Log()
        polls = (
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),), {}),
            ('memory', 1001, 10, 1001, (
                Observation('memory.available', 4, None),
                Observation('memory.used', 6, None),
            ), {}),
        )
        _commit_polls(store, polls, log)
        latest = self.latest_map(store)
        self.assertEqual(latest['cpu.utilization', 'host']['value'], 11)
        self.assertNotIn(('memory.available', 'host'), latest)
        self.assertEqual(store.cursor('cpu'), 1000)
        self.assertIsNone(store.cursor('memory'))
        self.assertTrue(any('memory sample was not stored' in line for line in log.lines))

    def test_host_read_failure_records_source_error_without_zero_windows(self):
        store = self.open(CPU_MEMORY)
        log = _Log()

        class Host:
            def read(self):
                raise OSError('counters unavailable')

        groups = (store.config.group('cpu'), store.config.group('memory'))
        polls = _host_polls(store, groups, Host(), 1000, log)
        _commit_polls(store, polls, log)
        latest = self.latest_map(store)
        self.assertIsNone(latest['cpu.utilization', 'host']['value'])
        self.assertEqual(latest['cpu.utilization', 'host']['reason'], 'source_error')
        self.assertIsNone(latest['memory.used', 'host']['value'])
        self.assertEqual(latest['memory.used', 'host']['reason'], 'source_error')
        self.assertEqual(store.windows(), [])
        self.assertIn('watch-dog-metrics: host sample failed', log.lines)

    def test_latest_keeps_newer_observation_and_replaces_a_stale_success(self):
        store = self.open()
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),))
        store.commit_poll('cpu', 1010, 10, 1010, (Observation('cpu.utilization', 11, None),))
        latest = self.latest_map(store)['cpu.utilization', 'host']
        self.assertEqual(latest['value'], 11)
        self.assertEqual(latest['observed_at'], '1970-01-01T00:16:50Z')
        store.commit_poll('cpu', 1020, 10, 1005, (Observation('cpu.utilization', 99, None),))
        latest = self.latest_map(store)['cpu.utilization', 'host']
        self.assertEqual(latest['value'], 11)
        self.assertEqual(latest['observed_at'], '1970-01-01T00:16:50Z')
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, 'cpu.utilization', 'host')],
            [11, 11, 99])
        store.commit_poll(
            'cpu', 1030, 10, 1030, (Observation('cpu.utilization', None, 'source_error'),))
        latest = self.latest_map(store)['cpu.utilization', 'host']
        self.assertIsNone(latest['value'])
        self.assertEqual(latest['reason'], 'source_error')
        self.assertEqual(latest['state'], 'unavailable')
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, 'cpu.utilization', 'host')],
            [11, 11, 99])

    def test_same_slot_repeat_does_not_rewrite_the_stored_sample(self):
        store = self.open()
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),))
        store.commit_poll('cpu', 1000, 10, 1001, (Observation('cpu.utilization', 44, None),))
        self.assertEqual(store.windows()[0]['value_max'], 11)
        latest = self.latest_map(store)['cpu.utilization', 'host']
        self.assertEqual(latest['value'], 11)
        self.assertEqual(store.cursor('cpu'), 1000)

    def test_zero_is_kept_and_details_survive_an_identical_rewrite_skip(self):
        store = self.open()
        point = Observation('cpu.utilization', 0, None, metadata={'sensor': 'pkg'})
        store.commit_poll('cpu', 1000, 10, 1000, (point,))
        store.commit_poll('cpu', 1010, 10, 1010, (point,))
        latest = self.latest_map(store)['cpu.utilization', 'host']
        self.assertEqual(latest['value'], 0)
        self.assertEqual(latest['state'], 'ok')
        details = {
            (row['metric'], row['target_id']): row
            for row in read_latest_details(store.config.storage.path)
        }
        self.assertEqual(details['cpu.utilization', 'host']['metadata'], {'sensor': 'pkg'})
        self.assertEqual(store.windows()[0]['value_min'], 0)

    def test_closed_range_rejects_raw_history_without_inventing_a_parent_gap(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 20, 1, 4, 5, 2)
        store.commit_poll('cpu', 0, 10, 50, (Observation('cpu.utilization', 99, None),))
        rows = store.windows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['value_max'], 4)
        self.assertEqual(store.cursor('cpu'), 0)

    def test_unaligned_slot_and_disabled_series_leave_the_database_unchanged(self):
        store = self.open()
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 3, None),))
        before = store.windows()
        with self.assertRaises(MetricsStorageError):
            store.commit_poll('cpu', 1005, 10, 1005, (Observation('cpu.utilization', 4, None),))
        with self.assertRaises(MetricsStorageError):
            store.commit_poll('cpu', 1010, 10, 1010, (Observation('memory.used', 4, None),))
        self.assertEqual(store.windows(), before)
        self.assertEqual(store.cursor('cpu'), 1000)

    def test_insert_windows_rolls_back_the_whole_batch_on_conflict(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        before = store.windows()
        with self.assertRaises(sqlite3.IntegrityError):
            store.insert_windows((
                ('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1),
                ('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1),
            ))
        self.assertEqual(store.windows(), before)
        with self.assertRaises(MetricsStorageError):
            store.insert_window('cpu.utilization', 'host', 20, 10, 1, 1, 1, 0)

    def test_rollup_interrupt_restores_children_of_every_metric(self):
        store = self.open(CPU_MEMORY)
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)
        store.insert_window('memory.used', 'host', 0, 10, 4, 4, 4, 1)
        store.insert_window('memory.used', 'host', 10, 10, 6, 6, 6, 1)
        snapshot = store.windows()

        def interrupt(_conn):
            parents = [
                row for row in store.windows()
                if row['metric'] == 'memory.used' and row['bucket_seconds'] == 20]
            if parents:
                raise RuntimeError('interrupted')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assertEqual(store.windows(), snapshot)
        self.assertEqual(store.rollup(120), 2)
        parents = [row for row in store.windows() if row['bucket_seconds'] == 20]
        cpu = next(row for row in parents if row['metric'] == 'cpu.utilization')
        self.assertEqual(
            (cpu['value_min'], cpu['value_max'], cpu['value_sum'], cpu['sample_count']),
            (2, 20, 30, 3))

    def test_rollup_batch_limit_finishes_remaining_targets_on_the_next_pass(self):
        store = self.open(CORES)
        for target, peak in (('cpu:0', 10), ('cpu:1', 40), ('cpu:2', 7)):
            store.insert_window('cpu.core.utilization', target, 0, 10, 1, peak, peak, 1)
            store.insert_window('cpu.core.utilization', target, 10, 10, 2, 2, 2, 1)
        first = store.rollup(120, batch_limit=2)
        self.assertEqual(first, 2)
        parents = [row for row in store.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(len(parents), 2)
        leftover = [
            row for row in store.windows()
            if row['bucket_seconds'] == 10]
        self.assertTrue(leftover)
        second = store.rollup(120, batch_limit=2)
        self.assertEqual(second, 1)
        parents = [row for row in store.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(sorted(row['target_id'] for row in parents), ['cpu:0', 'cpu:1', 'cpu:2'])
        peaks = {row['target_id']: row['value_max'] for row in parents}
        self.assertEqual(peaks, {'cpu:0': 10, 'cpu:1': 40, 'cpu:2': 7})
        self.assertFalse(any(row['bucket_seconds'] == 10 for row in store.windows()))
        self.assertEqual(store.rollup(120, batch_limit=2), 0)

    def test_retention_limit_and_parent_cover_do_not_drop_live_windows(self):
        store = self.open(RETENTION_RAW)
        for start in (0, 10, 20, 40):
            store.insert_window('cpu.utilization', 'host', start, 10, start, start, start, 1)
        published = store.rollup(60, batch_limit=2)
        self.assertEqual(published, 0)
        starts = sorted(row['bucket_start'] for row in store.windows())
        self.assertEqual(starts, [20, 40])
        store.rollup(60, batch_limit=2)
        self.assertEqual([row['bucket_start'] for row in store.windows()], [40])

        covered = self.open('''
[storage]
path = "covered.sqlite3"
retention_seconds = 110
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''')
        covered.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        covered.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        covered.rollup(120)
        starts = {(row['bucket_start'], row['bucket_seconds']) for row in covered.windows()}
        self.assertIn((0, 20), starts)
        self.assertNotIn((0, 10), starts)

    def test_old_database_without_details_indexes_or_identity_tables_still_writes(self):
        path = self.root / 'legacy.sqlite3'
        conn = sqlite3.connect(path)
        conn.executescript('''
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE series(
                metric TEXT PRIMARY KEY, unit TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL, profile TEXT NOT NULL);
            CREATE TABLE windows(
                metric TEXT NOT NULL, target_id TEXT NOT NULL,
                bucket_start INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
                value_min REAL NOT NULL, value_max REAL NOT NULL, value_sum REAL NOT NULL,
                sample_count INTEGER NOT NULL CHECK(sample_count > 0),
                PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds));
            CREATE TABLE latest(
                metric TEXT NOT NULL, target_id TEXT NOT NULL, observed_at INTEGER,
                value REAL, reason TEXT, display_path TEXT,
                PRIMARY KEY(metric, target_id));
            CREATE TABLE cursors(group_name TEXT PRIMARY KEY, last_slot_start INTEGER NOT NULL);
        ''')
        conn.execute("INSERT INTO metadata VALUES ('product_id', ?)", (PRODUCT_ID,))
        conn.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        conn.execute("INSERT INTO metadata VALUES ('retention_seconds', '100000')")
        conn.execute(
            "INSERT INTO series VALUES ('cpu.utilization', 'percent', 10, ?)",
            ('[[0, 10], [100, 20]]',))
        conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)")
        conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)")
        conn.execute(
            "INSERT INTO latest VALUES ('cpu.utilization', 'host', 10, 20, NULL, 'host')")
        conn.execute("INSERT INTO cursors VALUES ('cpu', 10)")
        conn.commit()
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        conn.close()
        self.assertNotIn('WITHOUT ROWID', sql.upper())
        store = self.open('''
[storage]
path = "legacy.sqlite3"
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
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''')
        columns = {row['name'] for row in store.conn.execute('PRAGMA table_info(latest)')}
        self.assertIn('details', columns)
        self.assertEqual(store.rollup(120), 1)
        store.commit_poll('cpu', 20, 10, 20, (Observation('cpu.utilization', 7, None),))
        self.assertEqual(
            [row['max'] for row in read_history(path, 'cpu.utilization', 'host')], [20, 7])
        latest = self.latest_map(store)['cpu.utilization', 'host']
        self.assertEqual(latest['value'], 7)
        kept = store.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        self.assertNotIn('WITHOUT ROWID', kept.upper())
        self.assertEqual(store.conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
        self.assertNotEqual(store.conn.execute('PRAGMA synchronous').fetchone()[0], 0)

    def test_replaced_disk_closes_the_old_binding_and_keeps_history_on_the_old_key(self):
        store = self.open(DISK_VOLUMES)
        metric = 'disk.read_bytes_per_second'
        store.commit_poll(
            'disk', 10, 5, 10,
            (Observation(metric, 8, None, 'disk:sda', 'sda'),),
            device_sightings=(('sda', SSD_A, '0:0:0:0', None),))
        store.commit_poll(
            'disk', 15, 5, 15,
            (Observation(metric, 9, None, 'disk:sda', 'sda'),),
            device_sightings=(('sda', SSD_A, '0:0:0:0', None),))
        links = [row for row in read_device_links(store.config.storage.path) if row['kind'] == 'disk']
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]['confirmed_at'], 15)
        self.assertIsNone(links[0]['seen_until'])
        store.commit_poll('disk', 20, 5, 20, (), device_sightings=())
        closed = [row for row in read_device_links(store.config.storage.path) if row['kind'] == 'disk']
        self.assertEqual(closed[0]['seen_until'], 15)
        store.commit_poll(
            'disk', 25, 5, 25,
            (Observation(metric, 3, None, 'disk:sda', 'sda'),),
            device_sightings=(('sda', SSD_B, '0:0:0:0', None),))
        links = [row for row in read_device_links(store.config.storage.path) if row['kind'] == 'disk']
        open_rows = [row for row in links if row['seen_until'] is None]
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(open_rows[0]['system_name'], 'sda')
        self.assertEqual(open_rows[0]['boundary'], 1)
        self.assertNotEqual(open_rows[0]['device_key'], closed[0]['device_key'])
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, metric, 'disk:sda')],
            [8, 9, 3])
        store.close()
        again = self.open(DISK_VOLUMES)
        self.assertEqual(read_device_links(again.config.storage.path), links)

    def test_failed_disk_census_does_not_close_identity_or_drop_the_open_span(self):
        store = self.open(DISK_VOLUMES)
        store.commit_poll(
            'disk', 10, 5, 10, (),
            device_sightings=(('sda', SSD_A, '0:0:0:0', None),))
        store.commit_poll(
            'disk', 15, 5, 15,
            (Observation('disk.read_bytes_per_second', None, 'source_error', 'disk:sda', 'sda'),))
        row = [item for item in read_device_links(store.config.storage.path) if item['kind'] == 'disk'][0]
        self.assertIsNone(row['seen_until'])
        self.assertEqual(row['confirmed_at'], 10)

    def test_duplicate_volume_links_are_rewritten_instead_of_left_stale(self):
        store = self.open(DISK_VOLUMES)
        store.commit_poll(
            'disk', 10, 5, 10, (),
            device_sightings=(('sda', SSD_A, '0:0:0:0', None),))
        store.commit_poll(
            'volumes', 10, 5, 10,
            (Observation('volume.free', 100, None, 'fs:old', '/data', ('/data',)),),
            volume_placements=(('fs:old', ('/data',), 'sda'),))
        store.conn.execute(
            '''INSERT INTO device_volumes(
                   volume_id, mount_path, device_key, source, system_name, connection,
                   seen_from, confirmed_at, seen_until, reliable, boundary, span_id, series_target)
               SELECT volume_id, mount_path, device_key, source, system_name, connection,
                      seen_from, confirmed_at, seen_until, reliable, boundary, span_id, series_target
               FROM device_volumes''')
        store.conn.commit()
        store.commit_poll(
            'volumes', 15, 5, 15,
            (Observation('volume.free', 90, None, 'fs:old', '/data', ('/data',)),),
            volume_placements=(('fs:old', ('/data',), 'sda'),))
        volumes = [row for row in read_device_links(store.config.storage.path) if row['kind'] == 'volume']
        open_rows = [row for row in volumes if row['seen_until'] is None]
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(open_rows[0]['mount_path'], '/data')
        self.assertEqual(open_rows[0]['confirmed_at'], 15)
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, 'volume.free', 'fs:old')],
            [100, 90])

    def test_changed_mount_paths_replace_the_remembered_selection(self):
        store = self.open(DISK_VOLUMES)
        store.commit_poll(
            'volumes', 10, 5, 10,
            (
                Observation('volume.free', 100, None, 'fs:old', '/data', ('/data', '/mnt/data')),
                Observation('volume.available', 1, None, 'fs:old', '/data', ('/data', '/mnt/data')),
            ),
            volume_placements=(('fs:old', ('/data', '/mnt/data'), None),))
        remembered = store.volume_memory()
        self.assertEqual(sorted(remembered[0].mount_paths), ['/data', '/mnt/data'])
        store.commit_poll(
            'volumes', 15, 5, 15,
            (
                Observation('volume.free', 90, None, 'fs:old', '/data', ('/data', '/other')),
                Observation('volume.available', 1, None, 'fs:old', '/data', ('/data', '/other')),
            ),
            volume_placements=(('fs:old', ('/data', '/other'), None),))
        remembered = store.volume_memory()
        self.assertEqual(sorted(remembered[0].mount_paths), ['/data', '/other'])
        self.assertNotIn('/mnt/data', remembered[0].mount_paths)

    def test_geometry_change_with_stored_windows_is_refused(self):
        store = self.open()
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 3, None),))
        store.close()
        changed = self.config('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 40
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''')
        with self.assertRaises(MetricsStorageError):
            MetricsStore(changed)
        kept = self.open()
        self.assertEqual(kept.windows()[0]['value_max'], 3)

    def test_extended_failure_is_stored_and_does_not_block_a_later_success(self):
        store = self.open('''
[storage]
path = "metrics.sqlite3"
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[disk]
interval_seconds = 5
[swap_activity]
enabled = false
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
''')
        log = _Log()

        class Extended:
            def __init__(self):
                self.calls = 0

            def read(self, group, config, at):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError('disk down')
                return (Observation('disk.read_bytes_per_second', 8, None, 'disk:sda', 'sda'),)

        extended = Extended()
        group = store.config.group('disk')
        _poll_extended(store, group, extended, store.config, 1000, log)
        latest = self.latest_map(store)['disk.read_bytes_per_second', 'host']
        self.assertIsNone(latest['value'])
        self.assertEqual(latest['reason'], 'source_error')
        _poll_extended(store, group, extended, store.config, 1005, log)
        self.assertEqual(
            [row['max'] for row in read_history(
                store.config.storage.path, 'disk.read_bytes_per_second', 'disk:sda')],
            [8])

    def test_second_writer_cannot_open_the_same_database(self):
        first = self.open()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(first.config)


if __name__ == '__main__':
    unittest.main()
