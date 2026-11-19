"""The metrics screen reads the public contract and draws windows, not rows."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.screen import (
    column_chart, group_rows, history_gaps, MetricsScreen,
)
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.visual import display_width, run_visual
from tests.unit.test_visual import ScriptedScreen, spec, write_rows


BASE = 1_800_000_000
NOW = datetime.fromtimestamp(BASE + 80, timezone.utc)


def window(start, seconds, value):
    return {
        'bucket_start': start, 'bucket_end': start + seconds, 'bucket_seconds': seconds,
        'max': value,
    }


def sample(metric, target, path, unit, value, reason=None):
    return {
        'metric': metric, 'target_id': target, 'display_path': path, 'unit': unit,
        'interval_seconds': 5, 'value': value, 'reason': reason, 'state': 'ok',
        'observed_at': '2027-01-15T00:00:08Z',
    }


class PlotTests(unittest.TestCase):
    def test_bars_keep_height_width_and_a_visible_gap(self):
        rows = [window(0, 5, 10), window(5, 5, 100), window(20, 60, 20)]
        self.assertEqual(history_gaps(rows), [(10, 20)])
        lines, caption = column_chart(rows, 40, 8, 'percent')
        plot = [line for line in lines if '|' in line]
        self.assertGreaterEqual(len(plot), 4)
        self.assertIn('100%', plot[0])
        self.assertIn('0%', plot[-1])
        self.assertIn('█', plot[0])
        self.assertGreater(plot[-1].count('█'), plot[0].count('█'))
        self.assertIn('█  █', plot[-1].split('|', 1)[1])
        self.assertTrue(plot[-1].split('|', 1)[1].rstrip().endswith('█'))
        self.assertTrue(lines[-1].rstrip().endswith('00:01:20'))
        self.assertIn('windows 5s, 1m', caption)
        self.assertIn('shown', caption)
        self.assertIn('gap 10s', caption)
        self.assertIn('red', [token for _start, _end, token in plot[0].spans])
        zero_lines, zero_caption = column_chart([window(0, 5, 0), window(5, 5, 0)], 40, 4, 'percent')
        zero_plot = [line for line in zero_lines if '|' in line]
        self.assertNotIn('█', ''.join(zero_plot))
        self.assertIn('_', zero_plot[-1])
        self.assertNotIn('gap', zero_caption)
        self.assertEqual(column_chart(rows, 8, 8, 'percent'), ([], ''))
        self.assertEqual(column_chart([], 40, 8, 'percent')[1], 'no history')
        full, _caption = column_chart([window(0, 60, 10)], 40, 8, 'bytes', scale=100)
        full_plot = [line for line in full if '|' in line]
        self.assertIn('100', full_plot[0])
        self.assertNotIn('█', full_plot[0])
        self.assertIn('█', full_plot[-1])

    def test_right_edge_follows_the_clock(self):
        rows = [window(0, 5, 40), window(5, 5, 80)]
        early, _caption = column_chart(rows, 40, 6, 'percent', now=20)
        later, _caption = column_chart(rows, 40, 6, 'percent', now=40)
        self.assertTrue(early[-1].rstrip().endswith('00:00:20'))
        self.assertTrue(later[-1].rstrip().endswith('00:00:40'))
        early_plot = [line for line in early if '|' in line][-1].split('|', 1)[1]
        later_plot = [line for line in later if '|' in line][-1].split('|', 1)[1]
        self.assertIn('█', early_plot)
        self.assertGreater(len(later_plot) - len(later_plot.rstrip(' ')), len(early_plot) - len(early_plot.rstrip(' ')))
        _lines, spread = column_chart([{
            'bucket_start': 0, 'bucket_end': 10, 'bucket_seconds': 10, 'max': 97, 'min': 12,
        }], 40, 6, 'percent', now=10)
        self.assertIn('min 12%', spread)
        self.assertIn('max 97%', spread)
        zero_bytes, _zero_caption = column_chart([window(0, 5, 0)], 40, 4, 'bytes', now=5)
        baseline = [line for line in zero_bytes if '|' in line][-1]
        self.assertIn('_', baseline)
        self.assertNotIn('█', baseline)
        empty, empty_caption = column_chart([], 40, 4, 'percent', now=100, column_seconds=5)
        self.assertIn('nothing in this range', empty_caption)
        self.assertTrue(empty[-1].rstrip().endswith('00:01:40'))
        _lines, long_caption = column_chart(
            [window(0, 5, 10)], 40, 4, 'percent', now=6486, column_seconds=210)
        self.assertIn('1h 48m shown', long_caption)
        _lines, minute_caption = column_chart(
            [window(0, 5, 10)], 40, 4, 'percent', now=90, column_seconds=5)
        self.assertIn('1m 30s shown', minute_caption)

    def test_host_and_volumes_are_separate_rows(self):
        rows = group_rows([
            sample('cpu.utilization', 'host', 'host', 'percent', 46),
            sample('memory.used', 'host', 'host', 'bytes', 2_000_000_000),
            sample('memory.available', 'host', 'host', 'bytes', 1_000_000_000),
            sample('volume.free', 'fs:root', '/', 'bytes', 71_000_000_000),
            sample('volume.available', 'fs:root', '/', 'count', 1),
            sample('volume.free', 'fs:data', '/srv/demo-data', 'bytes', None, 'unreadable'),
            sample('volume.available', 'fs:data', '/srv/demo-data', 'count', None, 'unreadable'),
        ])
        titles = [row['title'] if row['header'] else row['name'] for row in rows]
        self.assertEqual(titles, ['host', 'cpu', 'memory', 'volumes', '/', '/srv/demo-data'])
        memory = rows[2]
        self.assertIn('used', memory['value_text'])
        self.assertIn('free', memory['value_text'])
        self.assertEqual(memory['scale'], 3_000_000_000)
        self.assertEqual(memory['metric'], 'memory.used')
        root = rows[4]
        self.assertIn('GB', root['value_text'])
        self.assertIn('up', root['value_text'])
        self.assertEqual(root['value_color'], 'green')
        self.assertEqual(rows[5]['value_text'], 'unreadable')
        self.assertEqual(rows[5]['value_color'], 'yellow')
        self.assertEqual(rows[1]['value_color'], 'green')


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_empty_missing_and_foreign_databases_stay_on_screen(self):
        empty = self.database(enabled=False)
        screen = MetricsScreen(empty)
        screen.refresh(NOW)
        self.assertIn('No series.', screen.view(24, 80, 'demo')[0])
        missing = MetricsScreen(self.root / 'absent.sqlite3')
        missing.refresh(NOW)
        text = '\n'.join(missing.view(24, 80, 'demo')[0])
        self.assertIn('Metrics unavailable.', text)
        journal = write_rows(self.root / 'journal.sqlite3', [('ok', 'ready', 'up')], (spec(),))
        foreign = MetricsScreen(journal.journal_path)
        foreign.refresh(NOW)
        self.assertIn('not a metrics database', '\n'.join(foreign.view(24, 80, 'demo')[0]))
        unset = MetricsScreen(None)
        unset.refresh(NOW)
        self.assertIn('not set', '\n'.join(unset.view(24, 80, 'demo')[0]))

    def test_latest_time_units_gaps_and_a_later_sample(self):
        path = self.database()
        screen = MetricsScreen(path)
        screen.cols = 80
        screen.refresh(NOW)
        header, items, _scroll, _hint = screen.view(24, 80, 'demo')
        shown = '\n'.join(header + items)
        when = datetime.fromtimestamp(BASE + 8, timezone.utc).strftime('%H:%M:%S UTC')
        self.assertIn('12.5%', shown)
        self.assertIn(f'last {when}', shown)
        self.assertIn('percent', shown)
        self.assertTrue(any(':' in str(line) for line in header))
        self.assertFalse(any('UTC' in str(line) for line in items))
        self.assertIn('1 GB', shown)
        self.assertIn('gap 10s', shown)
        self.assertIn('1 column = 5s', shown)
        self.assertIn('shown', shown)
        summary_at = next(index for index, line in enumerate(header) if 'last' in str(line))
        self.assertNotIn('last', str(header[summary_at - 1]))
        self.assertIn('shown', str(header[summary_at + 1]))
        self.assertEqual(str(header[summary_at + 2]), '')
        bar_at = next(index for index, line in enumerate(header) if '█' in str(line))
        self.assertGreater(bar_at, summary_at + 2)
        for line in header:
            self.assertLessEqual(display_width(line), 79)
        self.assertIn('host', shown)
        self.assertIn('█', shown)
        self.assertNotIn('source_error', shown)
        store = self.reopen()
        try:
            store.commit_poll(
                'cpu', BASE + 10, 5, BASE + 14, (Observation('cpu.utilization', 40, None),))
        finally:
            store.close()
        screen.refresh(NOW)
        again = '\n'.join(str(line) for line in screen.view(24, 80, 'demo')[1])
        self.assertIn('40%', again)
        self.assertNotIn('12.5%', again)
        opened = datetime.fromtimestamp(BASE + 80, timezone.utc).strftime('%H:%M:%S')
        self.assertTrue(any(str(line).rstrip().endswith(opened) for line in header))
        moved = datetime.fromtimestamp(BASE + 110, timezone.utc)
        screen.refresh(moved)
        shifted = screen.view(24, 80, 'demo')[0]
        self.assertTrue(any(str(line).rstrip().endswith(moved.strftime('%H:%M:%S')) for line in shifted))
        self.assertFalse(any(str(line).rstrip().endswith(opened) for line in shifted))

    def test_source_error_is_not_drawn_as_zero(self):
        path = self.database(points=False)
        store = self.reopen()
        try:
            store.commit_poll(
                'cpu', BASE, 5, BASE + 8, (Observation('cpu.utilization', None, 'source_error'),))
        finally:
            store.close()
        screen = MetricsScreen(path)
        screen.refresh(NOW)
        shown = '\n'.join(screen.view(24, 40, 'demo')[0])
        self.assertIn('source_error', shown)
        self.assertNotIn('0%', shown)
        self.assertIn('no history', shown)

    def test_visual_opens_metrics_and_returns_without_writing(self):
        path = self.database()
        before = path.stat().st_size
        journal = write_rows(self.root / 'journal.sqlite3', [('ok', 'ready', 'up')], (spec(),))
        journal_size = Path(journal.journal_path).stat().st_size
        screen = ScriptedScreen(['metrics', 'down', 'back', 'quit'], rows=24, cols=80)
        with patch('watch_dog.visual.utc_now', return_value=NOW), \
                patch('watch_dog.runner.run_check', side_effect=AssertionError('visual must not probe')):
            self.assertEqual(run_visual(journal, screen, metrics_path=path), 0)
        text = '\n'.join(screen.text(index) for index in range(len(screen.frames)))
        self.assertIn('12.5%', text)
        self.assertIn('1 GB', text)
        self.assertIn('gap 10s', text)
        self.assertIn('host', text)
        self.assertIn(journal.checks[0].id, screen.text(-1))
        self.assertNotIn('1 col', screen.text(-1))
        self.assertEqual(path.stat().st_size, before)
        self.assertEqual(Path(journal.journal_path).stat().st_size, journal_size)

    def test_narrow_terminal_and_resize_redraw_the_same_series(self):
        path = self.database()
        journal = write_rows(self.root / 'journal.sqlite3', [('ok', 'ready', 'up')], (spec(),))
        sizes = [(24, 80), (24, 30)]

        def apply(screen):
            if sizes:
                screen.rows, screen.cols = sizes.pop(0)

        wide = ScriptedScreen(['metrics', 'resize', 'quit'], rows=16, cols=100, on_key=apply)
        with patch('watch_dog.visual.utc_now', return_value=NOW):
            self.assertEqual(run_visual(journal, wide, metrics_path=path), 0)
        first, second = wide.frames[1], wide.frames[2]
        self.assertIn('█', '\n'.join(first))
        self.assertIn('█', '\n'.join(second))
        self.assertGreater(max(display_width(line) for line in first), max(display_width(line) for line in second))
        for line in second:
            self.assertLessEqual(display_width(line), 30)
        tiny = ScriptedScreen(['metrics', 'quit'], rows=6, cols=10)
        with patch('watch_dog.visual.utc_now', return_value=NOW):
            self.assertEqual(run_visual(journal, tiny, metrics_path=path), 0)
        for line in tiny.frames[-1]:
            self.assertLessEqual(display_width(line), 10)
        self.assertTrue(tiny.frames[-1])

    def test_pan_and_zoom_move_the_range(self):
        path = self.database()
        store = self.reopen()
        try:
            store.insert_window(
                'cpu.utilization', 'host', BASE - 200000, 5, 12, 97, 97, 1)
        finally:
            store.close()
        screen = MetricsScreen(path)
        screen.refresh(NOW)
        screen.view(24, 80, 'demo')
        self.assertFalse(any(row.get('max') == 97 for row in screen.history))
        self.assertEqual(screen._column({'interval_seconds': 60}), 60)
        screen.handle('zoom-out')
        self.assertEqual(screen._column(screen.rows[screen.selected]), 10)
        self.assertEqual(screen._column({'interval_seconds': 60}), 120)
        screen.handle('zoom-in')
        self.assertEqual(screen.zoom_shift, 0)
        for _step in range(12):
            screen.handle('zoom-out')
        self.assertTrue(any(row.get('max') == 97 for row in screen.history))
        self.assertIn('min 12%', '\n'.join(str(line) for line in screen.view(24, 80, 'demo')[0]))
        clock = datetime.fromtimestamp(BASE + 80, timezone.utc).strftime('%H:%M:%S')
        while screen.zoom_shift:
            screen.handle('zoom-in')
        live = screen.view(24, 80, 'demo')[0]
        self.assertTrue(any(str(line).rstrip().endswith(clock) for line in live))
        screen.handle('left')
        held_lines = screen.view(24, 80, 'demo')[0]
        self.assertIn('held', '\n'.join(str(line) for line in held_lines))
        self.assertFalse(any(str(line).rstrip().endswith(clock) for line in held_lines))
        screen.handle('right')
        returned = screen.view(24, 80, 'demo')[0]
        self.assertTrue(any(str(line).rstrip().endswith(clock) for line in returned))
        self.assertNotIn('held', '\n'.join(str(line) for line in returned))

    def test_wide_scale_keeps_a_peak_past_the_newest_page(self):
        path = self.database(points=False)
        store = self.reopen()
        try:
            store.commit_poll(
                'cpu', BASE, 5, BASE + 4, (Observation('cpu.utilization', 30, None),))
            rows = []
            for index in range(1, 10001):
                start = BASE - index * 5
                rows.append(('cpu.utilization', 'host', start, 5, 30, 30, 30, 1))
            rows.append(('cpu.utilization', 'host', BASE - 20 * 86400, 5, 12, 97, 97, 1))
            store.insert_windows(rows)
        finally:
            store.close()
        screen = MetricsScreen(path)
        screen.cols = 79
        screen.zoom_shift = 13
        screen.refresh(NOW)
        shown = '\n'.join(str(line) for line in screen.view(24, 80, 'demo')[0])
        self.assertIn('max 97%', shown)
        self.assertNotIn('older clipped', shown)

    def database(self, enabled=True, points=True):
        groups = ''
        if enabled:
            groups = '[cpu]\ninterval_seconds = 5\n[memory]\ninterval_seconds = 5\n[swap]\nenabled = false\n[volumes]\nenabled = false\n'
        else:
            groups = '[cpu]\nenabled = false\n[memory]\nenabled = false\n[swap]\nenabled = false\n[volumes]\nenabled = false\n'
        toml = self.root / 'watch-dog-metrics.toml'
        toml.write_text(f'[storage]\npath = "metrics.sqlite3"\n{groups}', encoding='utf-8')
        store = MetricsStore(load_metrics_config(toml))
        try:
            if enabled and points:
                end = BASE + 80
                store.commit_poll(
                    'cpu', end - 80, 5, BASE + 8, (Observation('cpu.utilization', 12.5, None),))
                store.commit_poll('memory', end - 80, 5, BASE + 8, (
                    Observation('memory.available', 1073741824, None),
                    Observation('memory.used', 2147483648, None),
                ))
                store.insert_window('cpu.utilization', 'host', end - 75, 5, 100, 100, 100, 1)
                store.insert_window('cpu.utilization', 'host', end - 60, 60, 20, 20, 20, 1)
        finally:
            store.close()
        return self.root / 'metrics.sqlite3'

    def reopen(self):
        store = MetricsStore(load_metrics_config(self.root / 'watch-dog-metrics.toml'))
        self.addCleanup(store.close)
        return store
