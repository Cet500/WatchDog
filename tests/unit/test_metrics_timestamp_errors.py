"""Check invalid clocks, invalid microseconds and partially upgraded stores."""

import math
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest, read_latest_precise
from watch_dog.metrics.runner import _poll_extended, _poll_host, _start_volumes
from watch_dog.metrics.sources import (
    HostReading,
    Observation,
    PsutilHost,
    VolumeCensus,
    VolumeInfo,
)
from watch_dog.metrics.storage import MetricsStore, unix_microseconds

WALL, WALL_US = 1_700_000_000, 1_700_000_000 * 1_000_000 + 123_456
OFF = ''.join(
    f'[{n}]\nenabled = false\n'
    for n in (
        'swap',
        'volumes',
        'disk',
        'swap_activity',
        'network',
        'cores',
        'temperature',
        'smart',
        'pressure',
    )
)
CPU = (
    '[storage]\npath = "metrics.sqlite3"\n[cpu]\nenabled = true\ninterval_seconds = 10\n[memory]\nenabled = false\n'
    + OFF
)
DISK = (
    '[storage]\npath = "metrics.sqlite3"\n[cpu]\nenabled = false\n[memory]\nenabled = false\n'
    '[disk]\nenabled = true\ninterval_seconds = 5\ninclude = ["sda"]\n'
    + ''.join(
        f'[{n}]\nenabled = false\n'
        for n in (
            'swap',
            'volumes',
            'swap_activity',
            'network',
            'cores',
            'temperature',
            'smart',
            'pressure',
        )
    )
)
VOL = (
    '[storage]\npath = "metrics.sqlite3"\n[cpu]\nenabled = false\n[memory]\nenabled = false\n'
    '[volumes]\nenabled = true\ninterval_seconds = 10\n'
    + ''.join(
        f'[{n}]\nenabled = false\n'
        for n in (
            'swap',
            'disk',
            'swap_activity',
            'network',
            'cores',
            'temperature',
            'smart',
            'pressure',
        )
    )
)


class Log:
    def line(self, _text):
        return None


class Immediate:
    def start(self, target):
        target()
        return True


class TimestampFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.original_psutil = sys.modules.get('psutil')
        self.addCleanup(self._restore_psutil)

    def _restore_psutil(self):
        if self.original_psutil is None:
            sys.modules.pop('psutil', None)
        else:
            sys.modules['psutil'] = self.original_psutil

    def open(self, name, text=CPU):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(text, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store

    def write_cpu(self, store, slot, value, observed_at_us=None):
        store.commit_poll(
            'cpu',
            slot,
            10,
            slot,
            (Observation('cpu.utilization', value, None),),
            observed_at_us=observed_at_us,
        )

    def precise_cpu(self, path):
        return [item for item in read_latest_precise(path) if item['metric'] == 'cpu.utilization'][
            0
        ]

    def test_unix_microseconds_rejects_bad_values_and_clamps_fraction(self):
        for bad in (True, 'nope', object(), float('inf'), 10**400, 1e30, -0.5):
            self.assertIsNone(unix_microseconds(bad))
        self.assertEqual(unix_microseconds(WALL + 0.1), WALL * 1_000_000 + 100_000)
        for whole in (0, 1, WALL, 2**31, 2**40):
            wall = math.nextafter(float(whole) + 1.0, 0.0)
            seconds, stamp = int(wall), unix_microseconds(wall)
            self.assertEqual(stamp // 1_000_000, seconds)
            self.assertTrue(0 <= stamp % 1_000_000 <= 999_999)

    def test_commit_poll_drops_invalid_or_mismatched_microseconds(self):
        store = self.open('bad-us')
        for index, bad in enumerate((True, 1.5, '7', 2**63, WALL_US + 1_000_000, -(2**63) - 1)):
            slot = WALL + index * 10
            self.write_cpu(store, slot, 1.0 + index, observed_at_us=bad)
            row = store.conn.execute(
                'SELECT observed_at, observed_at_us, value FROM latest WHERE metric=? AND target_id=?',
                ('cpu.utilization', 'host'),
            ).fetchone()
            self.assertEqual(
                (row['observed_at'], row['value'], row['observed_at_us']), (slot, 1.0 + index, None)
            )
        precise = self.precise_cpu(store.config.storage.path)
        self.assertEqual(
            (precise['observed_at'], precise['observed_at_us']), ('2023-11-14T22:14:10Z', None)
        )

    def test_precise_read_keeps_fraction_when_view_is_missing(self):
        store = self.open('partial')
        path = store.config.storage.path
        self.write_cpu(store, WALL, 6.5, observed_at_us=WALL_US)
        store.close()
        conn = sqlite3.connect(path)
        conn.execute('DROP VIEW IF EXISTS metrics_latest_precise_v1')
        conn.commit()

        def views(db):
            return {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='view'")
            }

        before, columns = views(conn), {row[1] for row in conn.execute('PRAGMA table_info(latest)')}
        conn.close()
        precise = self.precise_cpu(path)
        conn = sqlite3.connect(path)
        after = views(conn)
        conn.close()
        self.assertIn('observed_at_us', columns)
        self.assertNotIn('metrics_latest_precise_v1', before)
        self.assertEqual(before, after)
        self.assertEqual(
            (precise['value'], precise['observed_at'], precise['observed_at_us']),
            (6.5, '2023-11-14T22:13:20.123456Z', WALL_US),
        )
        self.assertEqual(
            [item for item in read_latest(path) if item['metric'] == 'cpu.utilization'][0][
                'observed_at'
            ],
            '2023-11-14T22:13:20Z',
        )

    def test_bad_source_clock_keeps_caller_or_fallback_stamp(self):
        raise_clock = Mock()
        raise_clock.wall.side_effect = OSError('clock')
        nan_clock = Mock()
        nan_clock.wall.return_value = float('nan')
        sys.modules['psutil'] = SimpleNamespace(
            virtual_memory=lambda: SimpleNamespace(total=1000, available=400)
        )
        for clock in (raise_clock, nan_clock):
            reading = PsutilHost(clock).read_due(('memory',))
            self.assertEqual((reading.memory_sampled_wall, reading.sampled_wall), (None, None))
        store = self.open('bad-clock')
        host = SimpleNamespace(
            read=lambda: HostReading(
                cpu_percent=12.5, cpu_ready=True, memory_total=1000, memory_available=400
            )
        )
        _poll_host(
            store,
            tuple(g for g in store.config.groups if g.enabled),
            host,
            WALL + 0.25,
            Log(),
            clock=raise_clock,
        )
        row = store.conn.execute(
            'SELECT observed_at, observed_at_us FROM latest WHERE metric=?', ('cpu.utilization',)
        ).fetchone()
        self.assertEqual(
            (row['observed_at'], row['observed_at_us']), (WALL, unix_microseconds(WALL + 0.25))
        )

    def test_poll_error_uses_end_of_attempt(self):
        disk = self.open('disk-fail', DISK)
        boom = Mock(spec=['read_counters', 'read'])
        boom.read.side_effect = boom.read_counters.side_effect = RuntimeError('disk')
        _poll_extended(
            disk,
            disk.config.group('disk'),
            boom,
            disk.config,
            WALL + 5.10,
            Log(),
            clock=SimpleNamespace(wall=lambda: WALL + 5.25),
        )
        failed = disk.conn.execute(
            'SELECT observed_at, observed_at_us, reason FROM latest WHERE metric=?',
            ('disk.in_flight',),
        ).fetchone()
        self.assertEqual(
            (failed['reason'], failed['observed_at'], failed['observed_at_us']),
            ('source_error', WALL + 5, unix_microseconds(WALL + 5.25)),
        )

    def test_volume_census_keeps_caller_time_without_a_clock(self):
        volumes = self.open('vol-noclock', VOL)

        def census(_include):
            return VolumeCensus(True, None, (VolumeInfo('vol-1', '/', ('/',), 50, None, True),))

        self.assertTrue(
            _start_volumes(Immediate(), volumes, volumes.config, WALL, WALL + 0.40, census, Log())
        )
        vol = volumes.conn.execute(
            'SELECT observed_at, observed_at_us FROM latest WHERE metric=?', ('volume.available',)
        ).fetchone()
        self.assertEqual(
            (vol['observed_at'], vol['observed_at_us']), (WALL, unix_microseconds(WALL + 0.40))
        )
