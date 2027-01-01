"""Compact Metrics snapshot/screen: lagging series, future, disabled, cores, old DB."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3, tempfile, unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest, read_latest_snapshot
from watch_dog.metrics.screen import MetricsScreen
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore

BASE, UTC = 1_800_000_000, timezone.utc
VOL, VPATH, CORE0, CORE1, DISK = 'fs:demo', '/demo', 'cpu:0', 'cpu:1', 'disk:demo'
OFF = ''.join(f'[{n}]\nenabled = false\n' for n in (
    'memory', 'swap', 'swap_activity', 'network', 'temperature', 'pressure', 'smart'))


def stamp(offset):
    return datetime.fromtimestamp(BASE + offset, UTC)


class SeriesFreshnessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db, self.toml = self.root / 'metrics.sqlite3', self.root / 'watch-dog-metrics.toml'

    def store(self, name='metrics.sqlite3', disk=True):
        self.db = self.root / name
        flag = 'true' if disk else 'false'
        self.toml.write_text(
            f'[storage]\npath = "{name}"\n[cpu]\nenabled = true\ninterval_seconds = 5\n'
            '[volumes]\nenabled = true\ninterval_seconds = 60\n'
            '[cores]\nenabled = true\ninterval_seconds = 5\n'
            f'[disk]\nenabled = {flag}\ninterval_seconds = 5\n' + OFF, encoding='utf-8')
        handle = MetricsStore(load_metrics_config(self.toml)); self.addCleanup(handle.close)
        return handle

    def snap(self, now):
        return {(r['metric'], r['target_id']): r for r in read_latest_snapshot(self.db, now)}

    def screen(self, now, **want):
        view = MetricsScreen(self.db); view.refresh(now)
        if want:
            view.selected = next(
                i for i, r in enumerate(view.rows) if all(r.get(k) == v for k, v in want.items()))
        header, items, *_ = view.view(24, 80, 'demo')
        return view, '\n'.join(str(line) for line in header + items)

    def cpu(self, store, offset, value=12.5, observed=None):
        slot = BASE + offset
        store.commit_poll('cpu', slot, 5, BASE + (offset if observed is None else observed),
                          (Observation('cpu.utilization', value, None),))

    def test_lagging_volume_is_stale_while_cpu_stays_fresh(self):
        store = self.store(); self.cpu(store, 0, 11.0)
        store.commit_poll('volumes', BASE, 60, BASE, (
            Observation('volume.free', float(8 * 1024 ** 3), None, VOL, VPATH, (VPATH,)),
            Observation('volume.available', 1.0, None, VOL, VPATH, (VPATH,))))
        mid = self.snap(stamp(100))
        self.assertEqual(mid['cpu.utilization', 'host']['observation_state'], 'stale')
        self.assertEqual(mid['volume.free', VOL]['observation_state'], 'fresh')
        self.assertEqual(mid['cpu.utilization', 'host']['freshness_limit_seconds'], 15)
        self.assertEqual(mid['volume.free', VOL]['freshness_limit_seconds'], 180)
        self.cpu(store, 400, 22.0); store.close()
        stored = next(r for r in read_latest(self.db) if r['metric'] == 'volume.free')
        self.assertEqual(stored['state'], 'ok'); self.assertNotIn('observation_state', stored)
        snap = self.snap(stamp(400))
        self.assertEqual(snap['cpu.utilization', 'host']['observation_state'], 'fresh')
        volume = snap['volume.free', VOL]
        self.assertEqual((volume['state'], volume['observation_state']), ('ok', 'stale'))
        self.assertGreater(volume['age_seconds'], volume['freshness_limit_seconds'])
        view, shown = self.screen(stamp(400), target_id=VOL)
        row = next(item for item in view.rows if item.get('target_id') == VOL)
        cpu = next(item for item in view.rows if item.get('metric') == 'cpu.utilization')
        self.assertEqual(row['observation_state'], 'stale'); self.assertIn('stale', row['value_text'])
        self.assertNotEqual(row['value_color'], 'green')
        self.assertEqual(cpu['observation_state'], 'fresh'); self.assertNotIn('stale', cpu['value_text'])
        self.assertIn('stale', shown)

    def test_future_clock_is_not_shown_as_current(self):
        far = self.store('future.sqlite3'); self.cpu(far, 0, observed=400); far.close()
        row = self.snap(stamp(0))['cpu.utilization', 'host']
        self.assertEqual((row['state'], row['observation_state']), ('ok', 'clock_invalid'))
        self.assertLess(row['age_seconds'], -300)
        view, shown = self.screen(stamp(0), metric='cpu.utilization')
        shown_row = next(item for item in view.rows if item.get('metric') == 'cpu.utilization')
        self.assertIn('clock_invalid', shown_row['value_text']); self.assertIn('clock_invalid', shown)
        self.assertNotEqual(shown_row['value_color'], 'green')
        near = self.store('near.sqlite3'); self.cpu(near, 0, observed=30); near.close()
        slight = self.snap(stamp(0))['cpu.utilization', 'host']
        self.assertEqual(slight['observation_state'], 'fresh')
        self.assertGreaterEqual(slight['age_seconds'], -300)

    def test_disabled_disk_is_hidden_and_later_stale(self):
        store = self.store(disk=True)
        store.commit_poll('disk', BASE, 5, BASE, (
            Observation('disk.read_bytes_per_second', 2048.0, None, DISK, 'demo'),))
        store.close(); self.store(disk=False).close()
        snap = self.snap(stamp(0))['disk.read_bytes_per_second', DISK]
        self.assertEqual((snap['reason'], snap['observation_state']), ('excluded', 'disabled'))
        view, shown = self.screen(stamp(0))
        self.assertFalse(any(row.get('target_id') == DISK for row in view.rows))
        self.assertNotIn('2 KB/s', shown)
        self.assertEqual(
            self.snap(stamp(60))['disk.read_bytes_per_second', DISK]['observation_state'], 'stale')

    def test_stopped_core_does_not_age_sibling_or_cpu(self):
        store = self.store(); self.cpu(store, 0, 10.0)
        store.commit_poll('cores', BASE, 5, BASE, (
            Observation('cpu.core.utilization', 11.0, None, CORE0, 'cpu0'),
            Observation('cpu.core.utilization', 22.0, None, CORE1, 'cpu1')))
        self.cpu(store, 20, 15.0)
        store.commit_poll('cores', BASE + 20, 5, BASE + 20, (
            Observation('cpu.core.utilization', 16.0, None, CORE0, 'cpu0'),))
        store.close(); snap = self.snap(stamp(20))
        self.assertEqual(snap['cpu.utilization', 'host']['observation_state'], 'fresh')
        self.assertEqual(snap['cpu.core.utilization', CORE0]['observation_state'], 'fresh')
        stopped = snap['cpu.core.utilization', CORE1]
        self.assertEqual((stopped['state'], stopped['value'], stopped['observation_state']),
                         ('ok', 22.0, 'stale'))
        view, shown = self.screen(stamp(20), target_id=CORE1)
        core1 = next(row for row in view.rows if row.get('target_id') == CORE1)
        core0 = next(row for row in view.rows if row.get('target_id') == CORE0)
        self.assertIn('stale', core1['value_text']); self.assertNotEqual(core1['value_color'], 'green')
        self.assertEqual(core0['observation_state'], 'fresh'); self.assertIn('stale', shown)

    def test_legacy_database_without_details_view_still_snapshots(self):
        store = self.store(); self.cpu(store, 0, 12.5); store.close()
        conn = sqlite3.connect(self.db)
        conn.execute('DROP VIEW IF EXISTS metrics_latest_details_v1'); conn.commit(); conn.close()
        latest = next(row for row in read_latest(self.db) if row['metric'] == 'cpu.utilization')
        self.assertEqual(latest['state'], 'ok'); self.assertNotIn('observation_state', latest)
        current = self.snap(stamp(5))['cpu.utilization', 'host']
        self.assertEqual(current['observation_state'], 'fresh'); self.assertIsNone(current.get('metadata'))
        old = self.snap(stamp(80))['cpu.utilization', 'host']
        self.assertEqual((old['state'], old['observation_state']), ('ok', 'stale'))
        view, shown = self.screen(stamp(80), metric='cpu.utilization')
        row = next(item for item in view.rows if item.get('metric') == 'cpu.utilization')
        self.assertIn('12.5%', row['value_text']); self.assertIn('stale', row['value_text'])
        self.assertNotEqual(row['value_color'], 'green'); self.assertIn('stale', shown)

    def test_stale_source_error_keeps_reason_on_screen(self):
        store = self.store()
        store.commit_poll('cpu', BASE, 5, BASE + 8, (Observation('cpu.utilization', None, 'source_error'),))
        store.close()
        view, shown = self.screen(stamp(80), metric='cpu.utilization')
        row = next(item for item in view.rows if item.get('metric') == 'cpu.utilization')
        self.assertEqual((row['observation_state'], row['value_text']), ('stale', 'source_error'))
        self.assertIn('stale', shown); self.assertNotIn('source_error  stale', shown)


if __name__ == '__main__':
    unittest.main()
