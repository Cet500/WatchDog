import sqlite3
import tempfile
import unittest
from pathlib import Path

import threading
import time

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.sources import Observation, VolumeCensus, VolumeInfo, plan_volume_observations
from watch_dog.metrics.storage import WINDOW_CHILD_MIN_SQL, MetricsStorageError, MetricsStore


NOW = 1_800_000_000


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text):
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text=None):
        text = text or '''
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
        store = MetricsStore(self.config(text))
        self.addCleanup(store.close)
        return store

    def test_open_reopen_and_reject_foreign_or_service_databases(self):
        store = self.open()
        self.assertEqual(store.retention_seconds(), 100000)
        store.close()
        again = self.open()
        self.assertEqual(again.retention_seconds(), 100000)
        service = self.root / 'service.sqlite3'
        conn = sqlite3.connect(service)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute('CREATE TABLE intervals(id INTEGER PRIMARY KEY)')
        conn.execute("INSERT INTO metadata VALUES ('project_id', 'test')")
        conn.commit()
        conn.close()
        foreign = self.root / 'foreign.sqlite3'
        conn = sqlite3.connect(foreign)
        conn.execute('CREATE TABLE notes(id INTEGER)')
        conn.commit()
        conn.close()
        for name in ('service.sqlite3', 'foreign.sqlite3'):
            with self.subTest(name=name):
                text = f'[storage]\npath={name!r}\n[cpu]\nenabled=false\n[memory]\nenabled=false\n[swap]\nenabled=false\n[volumes]\nenabled=false\n'
                with self.assertRaises(MetricsStorageError):
                    MetricsStore(self.config(text))
                self.assertFalse(Path(str(self.root / name) + '.lock').exists())

    def test_old_database_keeps_excluded_windows_and_reactivated_target(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.reader import read_latest
        from watch_dog.metrics.runner import _poll_extended
        from watch_dog.metrics.screen import MetricsScreen

        path = self.root / 'metrics.sqlite3'
        legacy = self.open('[storage]\npath="metrics.sqlite3"\n')
        metric = 'disk.read_bytes_per_second'
        legacy.commit_poll('disk', 10, 5, 10, (Observation(metric, 2, None, 'disk:disk0', 'disk0'),))
        # Recreate the latest table as it was before summaries had metadata.
        if 'details' in [row['name'] for row in legacy.conn.execute('PRAGMA table_info(latest)')]:
            legacy.conn.execute('DROP VIEW IF EXISTS metrics_latest_details_v1')
            legacy.conn.execute('ALTER TABLE latest DROP COLUMN details')
        legacy.conn.execute(
            "DELETE FROM series WHERE metric='temperature.max_celsius' OR metric GLOB 'net.group.*'")
        legacy.conn.commit()
        legacy.close()
        opts = '[storage]\npath="metrics.sqlite3"\n[disk]\ninclude = {}\n'
        config = self.config(opts.format('[]'))
        log = SimpleNamespace(line=lambda text: None)
        raw = [('disk0', dict(read_bytes=10, write_bytes=0, read_time=0, write_time=0,
                              read_count=0, write_count=0))]
        with patch('watch_dog.metrics.extended._disk_devices', return_value=raw):
            with MetricsStore(config) as store:
                _poll_extended(store, config.group('disk'), ExtendedSources(), config, 15, log)
            latest, = [row for row in read_latest(path) if row['metric'] == metric]
            self.assertEqual((latest['value'], latest['reason']), (None, 'excluded'))
            screen = MetricsScreen(path)
            screen.refresh()
            self.assertFalse(any(row.get('target_id') == 'disk:disk0' for row in screen.rows))
            self.assertEqual([row['max'] for row in read_history(path, metric, 'disk:disk0')], [2])
            config = self.config(opts.format('["disk0"]'))
            with MetricsStore(config) as store:
                sources = ExtendedSources()
                _poll_extended(store, config.group('disk'), sources, config, 20, log)
                latest, = [row for row in read_latest(path) if row['metric'] == metric]
                self.assertEqual((latest['value'], latest['reason']), (None, 'unavailable'))
                raw[0][1]['read_bytes'] = 30
                _poll_extended(store, config.group('disk'), sources, config, 25, log)
            self.assertEqual([row['max'] for row in read_history(path, metric, 'disk:disk0')], [2, 4])
            disabled = self.config('[storage]\npath="metrics.sqlite3"\n[disk]\nenabled=false\n')
            with MetricsStore(disabled):
                latest, = [row for row in read_latest(path) if row['metric'] == metric]
                self.assertEqual((latest['value'], latest['reason']), (None, 'excluded'))
            with MetricsStore(config) as store:
                _poll_extended(store, config.group('disk'), ExtendedSources(), config, 30, log)
                latest, = [row for row in read_latest(path) if row['metric'] == metric]
                self.assertEqual((latest['value'], latest['reason']), (None, 'unavailable'))

    def test_absent_loopback_becomes_excluded_after_removal_from_include(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.reader import read_latest
        from watch_dog.metrics.runner import _poll_extended

        opts = '[storage]\npath="metrics.sqlite3"\n[network]\n'
        metric = 'net.rx_bytes_per_second'
        target = 'nic:lo'
        first = self.config(opts + 'include=["lo"]\n')
        with MetricsStore(first) as store:
            store.commit_poll('network', 10, 5, 10, (Observation(metric, 10, None, target, 'lo'),))
        config = self.config(opts)
        with MetricsStore(config) as store, patch('watch_dog.metrics.extended._network_devices', return_value=[]):
            log = SimpleNamespace(line=lambda text: None)
            _poll_extended(store, config.group('network'), ExtendedSources(), config, 15, log)
            row, = [row for row in read_latest(config.storage.path) if row['target_id'] == target]
            self.assertEqual(row['reason'], 'excluded')
            self.assertEqual(read_history(config.storage.path, metric, target)[0]['max'], 10)

    def test_temperature_max_uses_current_valid_sensors_and_keeps_coverage(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.reader import read_latest_details
        from watch_dog.metrics.runner import _poll_extended

        readings = [{'chip': [{'label': 'A', 'current': 90}, {'label': 'B', 'current': 25}]},
                    {'chip': [{'label': 'B', 'current': 30}]}]
        with self.open() as store, patch('watch_dog.metrics.extended._temperatures', side_effect=readings):
            config = store.config
            sources = ExtendedSources()
            log = SimpleNamespace(line=lambda text: None)
            for slot in (30, 60):
                _poll_extended(store, config.group('temperature'), sources, config, slot, log)
            path = config.storage.path
            latest, = [row for row in read_latest_details(path) if row['metric'] == 'temperature.max_celsius']
            self.assertEqual(latest['value'], 30)
            self.assertEqual(latest['metadata'],
                             {'available': 1, 'total': 2, 'sensor': 'chip B', 'sensor_id': 'temp:chip:B'})
            self.assertEqual([row['max'] for row in read_history(path, 'temperature.max_celsius', 'host')], [90, 30])

    def _temperature_text(self, exclude=None):
        line = '' if exclude is None else f'exclude = {exclude!r}\n'
        return f'''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[temperature]
interval_seconds = 30
{line}'''

    def _poll_temperature(self, store, readings, wall):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.runner import _poll_extended

        chips = []
        for reading in readings:
            chips.append({chip: [{'label': label, 'current': current}]
                          for chip, label, current in reading})
        with patch('watch_dog.metrics.extended._temperatures', side_effect=chips):
            sources = ExtendedSources()
            log = SimpleNamespace(line=lambda text: None)
            for moment in wall:
                _poll_extended(store, store.config.group('temperature'), sources, store.config, moment, log)

    def test_temperature_exclude_drops_the_sensor_from_the_maximum_and_keeps_its_history(self):
        from watch_dog.metrics.reader import read_latest_details

        gpu = ('nouveau', '0', 70)
        cpu = ('coretemp', 'Package', 36)
        store = self.open(self._temperature_text())
        self._poll_temperature(store, [(gpu, cpu)], (30,))
        path = store.config.storage.path
        store.close()

        again = self.open(self._temperature_text(['temp:nouveau:0']))
        self._poll_temperature(again, [(('nouveau', '0', 70), ('coretemp', 'Package', 38))], (60,))
        details = {row['target_id']: row for row in read_latest_details(path)
                   if row['metric'] == 'temperature.celsius'}
        summary, = [row for row in read_latest_details(path) if row['metric'] == 'temperature.max_celsius']
        self.assertIsNone(details['temp:nouveau:0']['value'])
        self.assertEqual(details['temp:nouveau:0']['reason'], 'excluded')
        self.assertEqual(details['temp:coretemp:Package']['value'], 38)
        self.assertEqual(summary['value'], 38)
        self.assertEqual(summary['metadata'],
                         {'available': 1, 'total': 1, 'sensor': 'coretemp Package',
                          'sensor_id': 'temp:coretemp:Package'})
        self.assertEqual([row['max'] for row in read_history(path, 'temperature.celsius', 'temp:nouveau:0')], [70])

        self._poll_temperature(again, [(('coretemp', 'Package', 37),)], (90,))
        details = {row['target_id']: row for row in read_latest_details(path)
                   if row['metric'] == 'temperature.celsius'}
        summary, = [row for row in read_latest_details(path) if row['metric'] == 'temperature.max_celsius']
        self.assertEqual(details['temp:nouveau:0']['reason'], 'excluded')
        self.assertEqual(summary['metadata']['available'], 1)
        self.assertEqual(summary['metadata']['total'], 1)
        again.close()

        cleared = self.open(self._temperature_text([]))
        self._poll_temperature(cleared, [(('coretemp', 'Package', 36),)], (120,))
        details = {row['target_id']: row for row in read_latest_details(path)
                   if row['metric'] == 'temperature.celsius'}
        summary, = [row for row in read_latest_details(path) if row['metric'] == 'temperature.max_celsius']
        self.assertEqual(details['temp:nouveau:0']['reason'], 'missing')
        self.assertEqual(summary['value'], 36)
        self.assertEqual(summary['metadata'],
                         {'available': 1, 'total': 2, 'sensor': 'coretemp Package',
                          'sensor_id': 'temp:coretemp:Package'})
        self.assertEqual([row['max'] for row in read_history(path, 'temperature.celsius', 'temp:nouveau:0')], [70])
        cleared.close()

        restored = self.open(self._temperature_text())
        self._poll_temperature(
            restored, [(('nouveau', '0', 42), ('coretemp', 'Package', 36))], (150,))
        details = {row['target_id']: row for row in read_latest_details(path)
                   if row['metric'] == 'temperature.celsius'}
        summary, = [row for row in read_latest_details(path) if row['metric'] == 'temperature.max_celsius']
        self.assertEqual(details['temp:nouveau:0']['value'], 42)
        self.assertIsNone(details['temp:nouveau:0']['reason'])
        self.assertEqual(summary['value'], 42)
        self.assertEqual(summary['metadata']['available'], 2)
        self.assertEqual(summary['metadata']['total'], 2)
        self.assertEqual(
            [row['max'] for row in read_history(path, 'temperature.celsius', 'temp:nouveau:0')], [70, 42])

    def test_temperature_exclude_of_every_known_sensor_leaves_coverage_empty(self):
        from watch_dog.metrics.reader import read_latest_details

        store = self.open(self._temperature_text(['temp:nouveau:0', 'temp:coretemp:Package']))
        self._poll_temperature(store, [(('nouveau', '0', 70), ('coretemp', 'Package', 36))], (30,))
        path = store.config.storage.path
        summary, = [row for row in read_latest_details(path) if row['metric'] == 'temperature.max_celsius']
        self.assertIsNone(summary['value'])
        self.assertEqual(summary['reason'], 'no_sources')
        self.assertEqual(summary['metadata'], {'available': 0, 'total': 0})
        self.assertEqual(read_history(path, 'temperature.celsius', 'temp:nouveau:0'), [])
        self.assertEqual(read_history(path, 'temperature.max_celsius', 'host'), [])

    def test_smart_scan_reconciles_old_health_and_optional_diagnostics(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.reader import read_latest
        from watch_dog.metrics.runner import _Job, _start_smart

        replies = iter((
            json.dumps({'devices': [{'name': '/dev/a'}, {'name': '/dev/b'}]}),
            json.dumps({'smart_status': {'passed': True}, 'ata_smart_attributes': {
                'table': [{'id': 5, 'raw': {'value': 1}}]}}),
            json.dumps({'smart_status': {'passed': True}}),
            json.dumps({'devices': [{'name': '/dev/a'}]}),
            json.dumps({'smart_status': {'passed': False}}),
            FileNotFoundError('smartctl'),
        ))

        def reply(_args):
            item = next(replies)
            if isinstance(item, Exception):
                raise item
            return item

        with self.open() as store, patch('watch_dog.metrics.extended._smartctl', side_effect=reply):
            path = store.config.storage.path
            sources = ExtendedSources()
            log = SimpleNamespace(line=lambda text: None)

            def poll(slot):
                job = _Job()
                self.assertTrue(_start_smart(job, store, store.config, slot, slot, sources, log))
                job.join(2)
                return {(row['target_id'], row['metric']): (row['value'], row['reason'])
                        for row in read_latest(path)}

            health = 'smart.passed'
            realloc = 'smart.reallocated'
            self.assertEqual(poll(3600)['smart:/dev/a', health], (1, None))
            second = poll(7200)
            self.assertEqual(second['smart:/dev/b', health], (None, 'missing'))
            self.assertEqual(second['smart:/dev/a', health], (0, None))
            self.assertEqual(second['smart:/dev/a', realloc], (None, 'unavailable'))
            third = poll(10800)
            self.assertEqual(third['smart:/dev/a', health], (None, 'source_error'))
            self.assertEqual(third['smart:/dev/a', realloc], (None, 'source_error'))
            self.assertEqual(third['smart:/dev/b', health], (None, 'source_error'))
            self.assertEqual([row['max'] for row in read_history(path, health, 'smart:/dev/a')], [1, 0])

    def test_second_writer_is_rejected(self):
        first = self.open()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(first.config)

    def test_rollup_preserves_peaks_zero_and_recovers_a_torn_parent(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)
        store.insert_window('cpu.utilization', 'host', 40, 10, 0, 0, 0, 1)
        self.assertEqual(store.rollup(120), 1)
        rows = store.windows()
        parent = next(row for row in rows if row['bucket_start'] == 0)
        self.assertEqual(parent['bucket_seconds'], 20)
        self.assertEqual((parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']), (2, 20, 30, 3))
        self.assertEqual(parent['value_sum'] / parent['sample_count'], 10)
        self.assertFalse(any(row['bucket_start'] in (0, 10) and row['bucket_seconds'] == 10 for row in rows))
        zero = next(row for row in rows if row['bucket_start'] == 40)
        self.assertEqual(zero['value_min'], 0)
        self.assertEqual(store.rollup(120), 0)
        self.assertEqual(store.windows(), rows)
        store.insert_window('cpu.utilization', 'host', 200, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 210, 10, 4, 4, 4, 1)

        def interrupt(_conn):
            raise RuntimeError('interrupted')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(320)
        store.after_parent_insert = None
        self.assertFalse(any(row['bucket_seconds'] == 20 and row['bucket_start'] == 200 for row in store.windows()))
        self.assertEqual(len([row for row in store.windows() if row['bucket_start'] in (200, 210)]), 2)
        store.insert_window('cpu.utilization', 'host', 200, 20, 1, 4, 5, 2)
        store.rollup(320)
        healed = [row for row in store.windows() if row['bucket_start'] == 200]
        self.assertEqual([(row['bucket_seconds'], row['value_sum'], row['sample_count']) for row in healed], [(20, 5, 2)])

    def test_exact_boundary_empty_gap_and_deletion_survive_restart(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 1, 1, 1, 1)
        published = store.rollup(120)
        self.assertEqual(published, 1)
        self.assertEqual(store.windows()[0]['bucket_seconds'], 20)
        later = self.config('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 70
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
        store.close()
        reopened = MetricsStore(later)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.retention_seconds(), 70)
        reopened.insert_window('cpu.utilization', 'host', 40, 20, 0, 9, 9, 1)
        reopened.rollup(120)
        starts = {(row['bucket_start'], row['bucket_seconds']) for row in reopened.windows()}
        self.assertNotIn((0, 20), starts)
        self.assertIn((40, 20), starts)
        snapshot = reopened.windows()
        reopened.close()
        checked = MetricsStore(later)
        self.addCleanup(checked.close)
        self.assertEqual(checked.rollup(120), 0)
        self.assertEqual(checked.windows(), snapshot)

    def test_minute_series_skips_finer_stages_and_geometry_changes_do_not_write(self):
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 4000000
[volumes]
interval_seconds = 60
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
''', encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        old = NOW - 1_296_600
        old -= old % 60
        store.insert_window('volume.free', 'fs:disk', old, 60, 5, 5, 5, 1)
        recent = NOW - 60
        store.insert_window('volume.free', 'fs:disk', recent, 60, 8, 8, 8, 1)
        while store.rollup(NOW):
            pass
        widths = {row['bucket_seconds'] for row in store.windows()}
        self.assertIn(300, widths)
        self.assertNotIn(10, widths)
        self.assertTrue(any(row['bucket_seconds'] == 60 and row['bucket_start'] == recent for row in store.windows()))
        before = store.windows()
        store.close()
        path.write_text('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 10
[volumes]
interval_seconds = 30
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
''', encoding='utf-8')
        with self.assertRaises(MetricsStorageError):
            MetricsStore(load_metrics_config(path))
        path.write_text('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 4000000
[volumes]
interval_seconds = 60
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
''', encoding='utf-8')
        restored = MetricsStore(load_metrics_config(path))
        self.addCleanup(restored.close)
        self.assertEqual(restored.windows(), before)
        restored.commit_poll('volumes', recent + 60, 60, recent + 60, (
            Observation('volume.free', 9, None, 'fs:disk', '/'),))
        self.assertTrue(any(row['value_max'] == 9 for row in restored.windows()))

    def test_enabling_a_group_and_changing_retention_keeps_history(self):
        store = self.open()
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 3, None),))
        store.commit_poll('cpu', 1000, 10, 1001, (Observation('cpu.utilization', 9, None),))
        self.assertEqual(store.windows()[0]['value_max'], 3)
        store.close()
        changed = self.config('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 10
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 10
[memory]
enabled = true
interval_seconds = 10
[swap]
enabled = false
[volumes]
enabled = false
''')
        reopened = MetricsStore(changed)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.retention_seconds(), 10)
        self.assertEqual(reopened.windows()[0]['value_max'], 3)

    def test_closed_range_rejects_a_late_raw_sample(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 20, 1, 4, 5, 2)
        store.commit_poll('cpu', 0, 10, 50, (Observation('cpu.utilization', 99, None),))
        self.assertEqual(store.windows()[0]['value_max'], 4)

    def test_one_day_matches_aligned_bands_and_keeps_the_peak(self):
        import time
        from collections import Counter
        store = self.open('''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 5
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''')
        now = 1_800_000_000
        start = now - 86400
        rows = []
        slot = start
        while slot < now:
            value = 20 if slot == start else 1
            rows.append(('cpu.utilization', 'host', slot, 5, value, value, value, 1))
            slot += 5
        store.insert_windows(rows)
        started = time.perf_counter()
        passes = 0
        while True:
            published = store.rollup(now)
            passes += 1
            if published == 0:
                break
        elapsed = time.perf_counter() - started
        counts = Counter(row['bucket_seconds'] for row in store.windows())
        self.assertEqual(dict(counts), {5: 2880, 10: 2880, 30: 1440})
        self.assertTrue(any(row['value_max'] == 20 and row['bucket_seconds'] == 30 for row in store.windows()))
        store.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        pages, page_size = store.conn.execute('PRAGMA page_count').fetchone()[0], store.conn.execute('PRAGMA page_size').fetchone()[0]
        database = store.config.storage.path
        wal = Path(str(database) + '-wal').stat().st_size if Path(str(database) + '-wal').exists() else 0
        print(f'METRICS_MEASURE rows={sum(counts.values())} passes={passes} seconds={elapsed:.3f} '
              f'sqlite_bytes={pages * page_size} wal_bytes={wal}')

    def test_rollup_includes_a_child_committed_before_publish_and_rejects_one_after(self):
        store = self.open('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 2
[cpu]
interval_seconds = 1
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''')
        store.commit_poll('cpu', 0, 1, 0, (Observation('cpu.utilization', 2, None),))

        def plant(conn):
            conn.execute(
                '''INSERT INTO windows(
                       metric, target_id, bucket_start, bucket_seconds,
                       value_min, value_max, value_sum, sample_count)
                   VALUES ('cpu.utilization', 'host', 1, 1, 20, 20, 20, 1)''')

        store.before_aggregate = plant
        self.assertEqual(store.rollup(2), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 2)
        self.assertEqual(
            (parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (2, 20, 22, 2))
        store.commit_poll('cpu', 1, 1, 1, (Observation('cpu.utilization', 99, None),))
        self.assertEqual(store.windows(), [parent])

    def test_selected_mount_stays_on_its_volume_and_a_removed_series_ends(self):
        store = self.open('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 30
stages = []
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 10
include = ["/selected"]
''')
        present = VolumeInfo('fs:a', '/short', ('/selected', '/short'), 10, None, True)
        store.commit_poll('volumes', 0, 10, 0, plan_volume_observations(
            ('/selected',), VolumeCensus(True, None, (present,), ()), ()))
        remembered = store.volume_memory()
        self.assertEqual(remembered[0].target_id, 'fs:a')
        self.assertIn('/selected', remembered[0].mount_paths)
        store.close()
        reopened = MetricsStore(store.config)
        self.addCleanup(reopened.close)
        gone = plan_volume_observations(('/selected',), VolumeCensus(True, None, (), ()), reopened.volume_memory())
        self.assertEqual({item.target_id for item in gone}, {'fs:a'})
        self.assertTrue(all(item.reason == 'missing' for item in gone))
        reopened.commit_poll('volumes', 10, 10, 10, gone)
        self.assertEqual(
            plan_volume_observations(('/selected',), VolumeCensus(True, None, (), ()), reopened.volume_memory()),
            ())
        self.assertEqual(reopened.rollup(100), 0)
        self.assertEqual(reopened.volume_memory(), ())

    def test_enumeration_failure_does_not_append_another_removal(self):
        store = self.open('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
stages = []
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 10
include = ["/data"]
''')
        present = VolumeInfo('fs:a', '/data', ('/data',), 10, None, True)
        store.commit_poll('volumes', 0, 10, 0, plan_volume_observations(
            ('/data',), VolumeCensus(True, None, (present,), ()), ()))
        gone = plan_volume_observations(('/data',), VolumeCensus(True, None, (), ()), store.volume_memory())
        store.commit_poll('volumes', 10, 10, 10, gone)
        removals = [row for row in store.windows() if row['metric'] == 'volume.available' and row['value_min'] == 0]
        self.assertEqual(len(removals), 1)
        failed = plan_volume_observations(
            ('/data',), VolumeCensus(False, 'enumeration_failed', ()), store.volume_memory())
        self.assertEqual(failed, ())
        store.commit_poll('volumes', 20, 10, 20, failed, census_ok=False)
        self.assertEqual(store.volume_memory()[0].reason, 'missing')
        self.assertEqual(store.volume_memory()[0].available, 0)
        still = plan_volume_observations(('/data',), VolumeCensus(True, None, (), ()), store.volume_memory())
        self.assertEqual(still, ())
        store.commit_poll('volumes', 30, 10, 30, still)
        removals = [row for row in store.windows() if row['metric'] == 'volume.available' and row['value_min'] == 0]
        self.assertEqual(len(removals), 1)

    def test_closed_rollup_is_indexed_and_a_poll_waits_for_the_batch(self):
        store = self.open('''
[storage]
path = "metrics.sqlite3"
retention_seconds = 1000000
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
        rows = [
            ('cpu.utilization', 'host', start, 10, 1, 3, 2, 1)
            for start in range(0, 8000, 10)]
        store.insert_windows(rows)
        plan = ' '.join(
            str(tuple(row)) for row in store.conn.execute(
                'EXPLAIN QUERY PLAN ' + WINDOW_CHILD_MIN_SQL,
                ('cpu.utilization', 'host', 0, 5000, 10)))
        compact = plan.replace(' ', '').upper()
        self.assertIn('SEARCH', compact)
        self.assertNotIn('SCAN', compact)
        self.assertTrue(
            'SQLITE_AUTOINDEX_WINDOWS_1' in compact or 'PRIMARY KEY' in plan, plan)
        self.assertNotIn('windows_by_metric_width', plan)
        self.assertNotIn('windows_by_start', plan)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def hold(_conn):
            started.set()
            release.wait(5)

        store.before_aggregate = hold
        worker = threading.Thread(target=lambda: store.rollup(20_000))
        worker.start()
        self.assertTrue(started.wait(3))

        def poll():
            store.commit_poll('cpu', 9000, 10, 9000, (Observation('cpu.utilization', 7, None),))
            finished.set()

        poller = threading.Thread(target=poll)
        poller.start()
        time.sleep(0.2)
        self.assertFalse(finished.is_set())
        release.set()
        worker.join(5)
        poller.join(5)
        self.assertFalse(worker.is_alive())
        self.assertTrue(finished.is_set())
        self.assertTrue(any(row['bucket_start'] == 9000 for row in store.windows()))
        self.assertLessEqual(sum(row['bucket_seconds'] == 20 for row in store.windows()), 256)
        quiet = time.perf_counter()
        self.assertEqual(store.rollup(500), 0)
        self.assertLess(time.perf_counter() - quiet, 1)
        errors = []
        stop = threading.Event()

        def follow():
            while not stop.is_set():
                try:
                    read_history(store.config.storage.path, 'cpu.utilization', start=0, end=20_000)
                except Exception as exc:
                    errors.append(exc)
                    return

        reader = threading.Thread(target=follow)
        reader.start()
        self.assertGreater(store.rollup(20_000), 0)
        stop.set()
        reader.join(3)
        self.assertEqual(errors, [])
        store.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        wal = Path(str(store.config.storage.path) + '-wal')
        self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)

    def test_pressure_history_keeps_old_rows_zero_gap_decrease_and_rollup(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.config import SERIES_BY_GROUP
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.pressure import parse_pressure
        from watch_dog.metrics.reader import read_history, read_latest, read_series
        from watch_dog.metrics.runner import _poll_extended
        from watch_dog.metrics.screen import MetricsScreen

        legacy = MetricsStore(self.config(self._pressure_text('omit')))
        self.addCleanup(legacy.close)
        legacy.commit_poll('cpu', 1_000_000, 10, 1_000_000, (Observation('cpu.utilization', 3, None),))
        self.assertEqual(list(legacy.conn.execute(
            "SELECT metric FROM series WHERE metric LIKE 'pressure.%'")), [])
        legacy.close()

        store = MetricsStore(self.config(self._pressure_text('on')))
        self.addCleanup(store.close)
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, 'cpu.utilization', 'host')], [3])
        log = SimpleNamespace(line=lambda text: None)
        commits = []
        original = store.commit_poll

        def wrapped(*args, **kwargs):
            commits.append(args[0])
            return original(*args, **kwargs)

        store.commit_poll = wrapped
        group = store.config.group('pressure')
        sources = ExtendedSources()

        def poll(total, wall):
            with patch('watch_dog.metrics.extended.read_pressure', return_value=self._pressure_points(total)):
                _poll_extended(store, group, sources, store.config, wall, log)

        poll(0, 1_000_000)
        rows = list(store.conn.execute(
            '''SELECT metric, target_id, value, unit, reason, state
               FROM metrics_latest_v1
               WHERE metric LIKE 'pressure.%' AND target_id = 'host'
               ORDER BY metric'''))
        self.assertEqual(len(rows), 20)
        self.assertEqual([row['metric'] for row in rows], sorted(SERIES_BY_GROUP['pressure']))
        self.assertEqual(sum(row['unit'] == 'percent' for row in rows), 15)
        self.assertEqual(sum(row['unit'] == 'seconds' for row in rows), 5)
        self.assertTrue(all(
            row['value'] == 0 and row['reason'] is None and row['state'] == 'ok' for row in rows))
        poll(5_000_000, 1_000_010)
        poll(1_000_000, 1_000_020)
        metric = 'pressure.cpu.some.total_seconds'
        before = read_history(store.config.storage.path, metric, 'host')
        failed = tuple(Observation(name, None, 'source_error') for name in SERIES_BY_GROUP['pressure'])
        with patch('watch_dog.metrics.extended.read_pressure', return_value=failed):
            _poll_extended(store, group, sources, store.config, 1_000_030, log)
        after = read_history(store.config.storage.path, metric, 'host')
        self.assertEqual(before, after)
        self.assertEqual([row['bucket_start'] for row in after], [1_000_000, 1_000_010, 1_000_020])
        self.assertEqual([row['max'] for row in after], [0, 5, 1])
        self.assertEqual(commits, ['pressure', 'pressure', 'pressure', 'pressure'])
        latest = {
            row['metric']: row for row in read_latest(store.config.storage.path)
            if row['metric'].startswith('pressure.')}
        self.assertEqual(len(latest), 20)
        self.assertTrue(all(row['value'] is None and row['reason'] == 'source_error' for row in latest.values()))
        self.assertGreaterEqual(store.rollup(1_000_120), 20)
        rolled = read_history(store.config.storage.path, metric, 'host')
        parent = next(row for row in rolled if row['bucket_seconds'] == 20)
        self.assertEqual((parent['min'], parent['max'], parent['sum'], parent['count']), (0, 5, 5, 2))
        raw = next(row for row in rolled if row['bucket_start'] == 1_000_020)
        self.assertEqual((raw['bucket_seconds'], raw['max']), (10, 1))
        self.assertTrue(all(row['bucket_start'] != 1_000_030 for row in rolled))
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, 'cpu.utilization', 'host')], [3])
        store.close()

        restarted = MetricsStore(self.config(self._pressure_text('on')))
        self.addCleanup(restarted.close)
        self.assertEqual(
            [row['max'] for row in read_history(restarted.config.storage.path, metric, 'host')], [5, 1])
        with patch(
                'watch_dog.metrics.extended.read_pressure',
                return_value=self._pressure_points(2_000_000)):
            _poll_extended(
                restarted, restarted.config.group('pressure'), ExtendedSources(),
                restarted.config, 1_000_040, log)
        self.assertEqual(
            [row['max'] for row in read_history(restarted.config.storage.path, metric, 'host')], [5, 1, 2])
        restarted.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(self._pressure_text('interval')))

        quiet = MetricsStore(self.config(self._pressure_text('off')))
        self.addCleanup(quiet.close)
        path = quiet.config.storage.path
        self.assertEqual([row['max'] for row in read_history(path, 'cpu.utilization', 'host')], [3])
        self.assertEqual([row['max'] for row in read_history(path, metric, 'host')], [5, 1, 2])
        self.assertIn(metric, {row['metric'] for row in read_series(path)})
        screen = MetricsScreen(path)
        screen.refresh()
        self.assertTrue(any(row.get('metric') == 'cpu.utilization' for row in screen.rows))
        self.assertFalse(any(row.get('title') == 'pressure' for row in screen.rows))

    def _pressure_text(self, mode):
        lines = [
            '[storage]', 'path = "metrics.sqlite3"', 'retention_seconds = 100000',
            '[[storage.stages]]', 'start_age_seconds = 0', 'bucket_seconds = 10',
            '[[storage.stages]]', 'start_age_seconds = 100', 'bucket_seconds = 20',
            '[cpu]', 'interval_seconds = 10',
        ]
        for name in (
                'memory', 'swap', 'volumes', 'disk', 'swap_activity',
                'network', 'cores', 'temperature', 'smart'):
            lines.extend((f'[{name}]', 'enabled = false'))
        if mode == 'on':
            lines.extend(('[pressure]', 'enabled = true', 'interval_seconds = 10'))
        elif mode == 'off':
            lines.extend(('[pressure]', 'enabled = false', 'interval_seconds = 10'))
        elif mode == 'interval':
            lines.extend(('[pressure]', 'enabled = true', 'interval_seconds = 20'))
        elif mode != 'omit':
            raise AssertionError(mode)
        return '\n'.join(lines) + '\n'

    @staticmethod
    def _pressure_points(total):
        from watch_dog.metrics.pressure import parse_pressure
        some = f'some avg10=0 avg60=0 avg300=0 total={total}\n'
        both = some + f'full avg10=0 avg60=0 avg300=0 total={total}\n'
        return (
            *parse_pressure('cpu', some + 'full avg10=0 avg60=0 avg300=0 total=0\n'),
            *parse_pressure('memory', both),
            *parse_pressure('io', both))

    def test_combined_polls_match_separate_commits_and_roll_back_together(self):
        from watch_dog.metrics.reader import read_latest

        text = '''
[storage]
path = "{name}"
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
        separate = self.open(text.format(name='separate.sqlite3'))
        combined = self.open(text.format(name='combined.sqlite3'))
        cpu = (Observation('cpu.utilization', 11, None),)
        memory = (
            Observation('memory.available', 4, None),
            Observation('memory.used', 6, None),
        )
        separate.commit_poll('cpu', 1000, 10, 1000, cpu)
        separate.commit_poll('memory', 1000, 10, 1000, memory)
        combined.commit_polls((
            ('cpu', 1000, 10, 1000, cpu, {}),
            ('memory', 1000, 10, 1000, memory, {}),
        ))
        self.assertEqual(combined.windows(), separate.windows())
        self.assertEqual(
            [(row['metric'], row['target_id'], row['value'], row['observed_at'])
             for row in read_latest(combined.config.storage.path)],
            [(row['metric'], row['target_id'], row['value'], row['observed_at'])
             for row in read_latest(separate.config.storage.path)])
        before = combined.windows()
        with self.assertRaises(MetricsStorageError):
            combined.commit_polls((
                ('cpu', 1010, 10, 1010, (Observation('cpu.utilization', 12, None),), {}),
                ('memory', 1011, 10, 1011, memory, {}),
            ))
        self.assertEqual(combined.windows(), before)
        self.assertEqual(combined.cursor('cpu'), 1000)
        latest = {row['metric']: row for row in read_latest(combined.config.storage.path)}
        self.assertEqual(latest['cpu.utilization']['value'], 11)
        combined.commit_poll('cpu', 1010, 10, 1020, (Observation('cpu.utilization', 11, None),))
        latest = {row['metric']: row for row in read_latest(combined.config.storage.path)}
        self.assertEqual(latest['cpu.utilization']['observed_at'], '1970-01-01T00:17:00Z')
        self.assertEqual(latest['cpu.utilization']['value'], 11)

    def test_batched_rollup_matches_history_and_writes_fewer_wal_bytes(self):
        text = '''
[storage]
path = "{name}"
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
        batched = self.open(text.format(name='batched.sqlite3'))
        staged = self.open(text.format(name='staged.sqlite3'))
        rows = []
        for start in range(0, 400, 10):
            rows.append(('cpu.utilization', 'host', start, 10, start, start + 1, start, 1))
            rows.append(('memory.used', 'host', start, 10, 2, 2, 2, 1))
        batched.insert_windows(rows)
        staged.insert_windows(rows)
        self._checkpoint(batched)
        self._checkpoint(staged)
        published = batched.rollup(520)
        self.assertGreater(published, 0)
        self._stage_rollup(staged, 520)
        self.assertEqual(batched.windows(), staged.windows())
        history = read_history(batched.config.storage.path, 'cpu.utilization', 'host')
        self.assertTrue(any(row['bucket_seconds'] == 20 and row['max'] == 11 for row in history))
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['min'], row['max'], row['sum'], row['count'])
             for row in history],
            [(row['bucket_start'], row['bucket_seconds'], row['min'], row['max'], row['sum'], row['count'])
             for row in read_history(staged.config.storage.path, 'cpu.utilization', 'host')])
        self.assertLess(self._wal_bytes(batched.config.storage.path), self._wal_bytes(staged.config.storage.path))
        self.assertNotEqual(batched.conn.execute('PRAGMA synchronous').fetchone()[0], 0)
        self.assertEqual(batched.conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')

        def interrupt(_conn):
            raise RuntimeError('interrupted')

        batched.insert_window('cpu.utilization', 'host', 800, 10, 1, 1, 1, 1)
        batched.insert_window('cpu.utilization', 'host', 810, 10, 4, 4, 4, 1)
        snapshot = batched.windows()
        batched.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            batched.rollup(920)
        batched.after_parent_insert = None
        self.assertEqual(batched.windows(), snapshot)

    def test_rowid_windows_from_an_old_database_still_roll_up_and_read(self):
        from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION
        from watch_dog.metrics.reader import read_history, read_latest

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
                value REAL, reason TEXT, display_path TEXT, details TEXT,
                PRIMARY KEY(metric, target_id));
            CREATE TABLE cursors(group_name TEXT PRIMARY KEY, last_slot_start INTEGER NOT NULL);
            CREATE INDEX windows_by_metric_width ON windows(metric, bucket_seconds, bucket_start);
            CREATE INDEX windows_by_start ON windows(bucket_start);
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
            "INSERT INTO latest VALUES ('cpu.utilization', 'host', 10, 20, NULL, 'host', NULL)")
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
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual((parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
                         (2, 20, 30, 3))
        store.commit_poll('cpu', 20, 10, 20, (Observation('cpu.utilization', 7, None),))
        self.assertEqual([row['max'] for row in read_history(path, 'cpu.utilization', 'host')], [20, 7])
        latest, = [row for row in read_latest(path) if row['metric'] == 'cpu.utilization']
        self.assertEqual(latest['value'], 7)
        kept = store.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        self.assertNotIn('WITHOUT ROWID', kept.upper())

    def _checkpoint(self, store):
        store.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def _wal_bytes(self, path):
        wal = Path(str(path) + '-wal')
        return wal.stat().st_size if wal.exists() else 0

    def _stage_rollup(self, store, now, batch_limit=256):
        published = 0
        retention = store.retention_seconds()
        series = list(store.conn.execute('SELECT metric, profile FROM series ORDER BY metric'))
        from watch_dog.metrics.storage import _profile
        for row in series:
            profile = _profile(row['profile'])
            for index in range(1, len(profile)):
                if published >= batch_limit:
                    store._delete_expired(now, retention, batch_limit)
                    return published
                parent, child = profile[index], profile[index - 1]
                remaining = batch_limit - published

                def work(metric=row['metric'], child=child, parent=parent, remaining=remaining):
                    nonlocal published
                    published += store._rollup_stage(metric, child, parent, now, remaining)

                store._tx(work)
        store._delete_expired(now, retention, batch_limit)
        return published


if __name__ == '__main__':
    unittest.main()
