"""A missing disk keeps its chart, and the caption follows value plus status."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.screen import MetricsScreen
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore


BASE = 1_800_000_000
STEP = 60
FLAT = 8 * 1024 ** 3
NEAR = FLAT - 1024 ** 2
TARGET = 'fs:demo'
PATH = '/demo'
QUIET = ''.join(
    f'[{name}]\nenabled = false\n'
    for name in (
        'cpu', 'memory', 'swap', 'disk', 'swap_activity', 'network',
        'cores', 'temperature', 'smart', 'pressure'))


def stamp(offset):
    return datetime.fromtimestamp(BASE + offset, timezone.utc)


class VolumeCaptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self._open_store()

    def test_missing_disk_keeps_the_chart_and_names_the_past_level(self):
        self._poll(0, FLAT)
        self._poll(STEP, NEAR)
        self._poll(2 * STEP, FLAT)
        self._gone(3 * STEP)
        latest = self._latest_free()
        self.assertIsNone(latest['value'])
        self.assertEqual(latest['reason'], 'missing')
        self.assertEqual(latest['state'], 'unavailable')
        screen, header, caption = self._volume_view(4 * STEP)
        shown = '\n'.join(str(line) for line in header)
        self.assertIn('missing', shown)
        self.assertNotIn('8 GB', screen.rows[screen.selected]['value_text'])
        self.assertTrue(screen.history)
        self.assertTrue(all(row['max'] >= NEAR for row in screen.history))
        self.assertNotIn(0, [row['max'] for row in screen.history])
        self.assertIn('█', shown)
        self.assertIn('past 8 GB', caption)
        self.assertNotIn('flat 8 GB', caption)
        self.assertNotIn('0 B', caption)

    def test_recovery_returns_the_live_flat_caption(self):
        self._poll(0, FLAT)
        self._poll(STEP, FLAT)
        self._gone(2 * STEP)
        gone = self._volume_view(3 * STEP)[2]
        self.assertIn('past 8 GB', gone)
        self._poll(3 * STEP, FLAT)
        latest = self._latest_free()
        self.assertEqual(latest['value'], FLAT)
        self.assertIsNone(latest['reason'])
        self.assertEqual(latest['state'], 'ok')
        screen, header, caption = self._volume_view(4 * STEP)
        shown = '\n'.join(str(line) for line in header)
        self.assertIn('8 GB', screen.rows[screen.selected]['value_text'])
        self.assertNotIn('missing', screen.rows[screen.selected]['value_text'])
        self.assertIn('█', shown)
        self.assertIn('flat 8 GB', caption)
        self.assertNotIn('past 8 GB', caption)

    def test_a_real_zero_stays_zero_and_is_not_called_past(self):
        self._poll(0, 0)
        self._poll(STEP, 0)
        latest = self._latest_free()
        self.assertEqual(latest['value'], 0)
        self.assertIsNone(latest['reason'])
        self.assertEqual(latest['state'], 'ok')
        screen, header, caption = self._volume_view(2 * STEP)
        shown = '\n'.join(str(line) for line in header)
        self.assertIn('0 B', screen.rows[screen.selected]['value_text'])
        self.assertEqual([row['max'] for row in screen.history], [0, 0])
        bars = [str(line).split('|', 1)[1] for line in header if '|' in str(line)]
        self.assertTrue(bars)
        self.assertIn('_', bars[-1])
        self.assertNotIn('█', ''.join(bars))
        self.assertNotIn('past', caption)
        self.assertNotIn('missing', caption)
        self.assertIn('0 B', caption)

    def test_zero_after_a_flat_level_is_a_drop_not_a_missing_disk(self):
        self._poll(0, FLAT)
        self._poll(STEP, FLAT)
        self._poll(2 * STEP, 0)
        screen, header, caption = self._volume_view(3 * STEP)
        shown = '\n'.join(str(line) for line in header)
        self.assertEqual(self._latest_free()['value'], 0)
        self.assertIn('0 B', screen.rows[screen.selected]['value_text'])
        self.assertIn(0, [row['max'] for row in screen.history])
        self.assertIn('█', shown)
        self.assertIn('_', shown)
        self.assertIn('min 0 B', caption)
        self.assertIn('max 8 GB', caption)
        self.assertNotIn('past', caption)
        self.assertNotIn('missing', shown)

    def test_spread_history_stays_visible_without_a_false_zero(self):
        half = 4 * 1024 ** 3
        self._poll(0, FLAT)
        self._poll(STEP, half)
        self._gone(2 * STEP)
        screen, header, caption = self._volume_view(3 * STEP)
        shown = '\n'.join(str(line) for line in header)
        self.assertEqual(self._latest_free()['reason'], 'missing')
        self.assertIn('missing', shown)
        self.assertIn('█', shown)
        self.assertEqual(sorted(row['max'] for row in screen.history), [half, FLAT])
        self.assertIn('min 4 GB', caption)
        self.assertIn('max 8 GB', caption)
        self.assertNotIn('flat', caption)
        self.assertNotIn('0 B', caption)

    def _open_store(self):
        toml = self.root / 'watch-dog-metrics.toml'
        toml.write_text(
            '[storage]\npath = "metrics.sqlite3"\n'
            '[volumes]\nenabled = true\ninterval_seconds = 60\n' + QUIET,
            encoding='utf-8')
        store = MetricsStore(load_metrics_config(toml))
        store.close()
        return self.root / 'metrics.sqlite3'

    def _write(self, offset, observations):
        store = MetricsStore(load_metrics_config(self.root / 'watch-dog-metrics.toml'))
        try:
            store.commit_poll('volumes', BASE + offset, STEP, BASE + offset, observations)
        finally:
            store.close()

    def _poll(self, offset, free):
        self._write(offset, (
            Observation('volume.free', float(free), None, TARGET, PATH, (PATH,)),
            Observation('volume.available', 1.0, None, TARGET, PATH, (PATH,)),
        ))

    def _gone(self, offset):
        self._write(offset, (
            Observation('volume.free', None, 'missing', TARGET, PATH, (PATH,)),
            Observation('volume.available', 0.0, 'missing', TARGET, PATH, (PATH,)),
        ))

    def _latest_free(self):
        rows = [
            row for row in read_latest(self.path)
            if row['metric'] == 'volume.free' and row['target_id'] == TARGET]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _volume_view(self, offset):
        screen = MetricsScreen(self.path)
        screen.cols = 80
        screen.refresh(stamp(offset))
        screen.selected = next(
            index for index, row in enumerate(screen.rows)
            if not row['header'] and row.get('target_id') == TARGET)
        screen._load_history()
        header = screen.view(24, 80, 'demo')[0]
        caption = next(str(line) for line in header if 'shown' in str(line) or 'column' in str(line))
        return screen, header, caption
