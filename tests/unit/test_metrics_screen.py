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
    def test_process_cpu_can_exceed_one_core_and_normal_scale_is_preserved(self):
        for value, top in ((50, '100%'), (100, '100%'), (250, '250%')):
            with self.subTest(value=value):
                plot, caption = column_chart([window(BASE, 5, value)], 60, 6, 'percent')
                self.assertIn(top, plot[0])
                self.assertIn(f'max {value}%', caption)

    def test_axis_dates_follow_visible_range_and_time_zone(self):
        from datetime import timedelta
        zone = timezone(timedelta(hours=10))
        end = datetime(2026, 12, 27, 0, 1, tzinfo=zone)
        rows = [window(int(end.timestamp()) - 10, 5, 25)]
        chart, _ = column_chart(rows, 80, 5, now=end.timestamp(), zone=zone, today=end)
        self.assertIn('2026-12-26 23:', chart[-1])
        self.assertIn('2026-12-27 00:01:00', chart[-1])
        narrow, _ = column_chart(rows, 24, 5, now=end.timestamp(), zone=zone, today=end)
        self.assertTrue(narrow[-1].endswith('12-27 00:01'))
        utc, _ = column_chart(rows, 80, 5, now=end.timestamp(), today=end)
        self.assertTrue(utc[-1].endswith('14:01:00'))
        self.assertNotIn('2026-', utc[-1])
        held, _ = column_chart(rows, 80, 5, now=end.timestamp(), today=end + timedelta(days=1))
        self.assertIn('2026-12-26 14:01:00', held[-1])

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

    def test_rate_labels_share_one_axis_and_the_plot_starts_after_them(self):
        # 831.4 KiB/s does not fit in the old 8-column gutter.
        lines, _caption = column_chart([window(0, 5, 851354)], 70, 6, 'bytes_per_second', now=10)
        plot = [line for line in lines if '|' in line]
        stops = [line.index('|') for line in plot]
        self.assertGreater(stops[0], 8)
        self.assertEqual(len(set(stops)), 1)
        self.assertTrue(plot[0].startswith('831.4 KB/s|') or plot[0].split('|', 1)[0].endswith('831.4 KB/s'))
        self.assertTrue(plot[-1].split('|', 1)[0].endswith('0 B/s'))
        self.assertTrue(lines[-1].startswith(' ' * (stops[0] + 1)))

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
        self.assertEqual(titles, ['host', 'CPU total', 'memory', 'volumes', '/', '/srv/demo-data'])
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

    def test_extended_series_keep_their_own_groups(self):
        rows = group_rows([
            sample('cpu.utilization', 'host', 'host', 'percent', 10),
            sample('swap.in_bytes_per_second', 'host', 'host', 'bytes_per_second', 0),
            sample('disk.read_bytes_per_second', 'disk:sda', 'sda', 'bytes_per_second', 2048),
            sample('net.rx_bytes_per_second', 'nic:eth0', 'eth0', 'bytes_per_second', 50),
            sample('cpu.core.utilization', 'cpu:0', 'cpu0', 'percent', 12),
            sample('temperature.celsius', 'temp:coretemp:Package', 'coretemp Package', 'celsius', 42),
            sample('smart.passed', 'smart:/dev/sda', '/dev/sda', 'count', 1),
        ])
        titles = [row['title'] if row['header'] else row['name'] for row in rows]
        self.assertEqual(titles, [
            'host', 'CPU total', 'swap in',
            'disks', 'sda read',
            'network', 'eth0 in',
            'cores', 'cpu0',
            'temperature', 'coretemp Package',
            'smart', '/dev/sda health',
        ])
        self.assertEqual(rows[4]['value_text'], '2 KB/s')
        self.assertEqual(rows[10]['value_text'], '42°C')

    def test_summary_order_and_natural_names_leave_excluded_devices_out(self):
        points = [
            sample('disk.read_bytes_per_second', 'disk:sda10', 'sda10', 'bytes_per_second', 10),
            sample('disk.read_bytes_per_second', 'disk:sda2', 'sda2', 'bytes_per_second', 2),
            sample('disk.read_bytes_per_second', 'disk:loop0', 'loop0', 'bytes_per_second', None, 'excluded'),
            sample('net.rx_bytes_per_second', 'nic:eth0', 'eth0', 'bytes_per_second', None, 'missing'),
            {**sample('net.group.rx_bytes_per_second', 'net-group:external', 'External', 'bytes_per_second',
                      None, 'partial'), 'metadata': {'available': 1, 'total': 2}},
            sample('cpu.core.utilization', 'cpu:10', 'cpu10', 'percent', 10),
            sample('cpu.core.utilization', 'cpu:2', 'cpu2', 'percent', 2),
            sample('temperature.celsius', 'temp:chip:Core 10', 'chip Core 10', 'celsius', 40),
            sample('temperature.celsius', 'temp:chip:Core 2', 'chip Core 2', 'celsius', 50),
            {**sample('temperature.max_celsius', 'host', 'Maximum temperature', 'celsius', 50),
             'metadata': {'available': 2, 'total': 3, 'sensor': 'chip Core 2'}},
        ]
        rows = {row['name']: row['value_text'] for row in group_rows(points) if not row['header']}
        self.assertEqual(list(rows), [
            'sda2 read', 'sda10 read', 'External RX', 'eth0 in', 'cpu2', 'cpu10',
            'Maximum temperature', 'chip Core 2', 'chip Core 10'])
        self.assertIn('1/2', rows['External RX'])
        self.assertIn('2/3', rows['Maximum temperature'])
        self.assertIn('chip Core 2', rows['Maximum temperature'])
        self.assertEqual(rows['eth0 in'], 'missing')
        hidden = group_rows([
            sample('temperature.celsius', 'temp:nouveau:0', 'nouveau 0', 'celsius', None, 'excluded'),
            sample('temperature.celsius', 'temp:coretemp:Package', 'coretemp Package', 'celsius', None, 'missing'),
            {**sample('temperature.max_celsius', 'host', 'Maximum temperature', 'celsius', 36),
             'metadata': {'available': 1, 'total': 1, 'sensor': 'coretemp Package'}},
        ])
        names = {row['name']: row['value_text'] for row in hidden if not row['header']}
        self.assertNotIn('nouveau 0', names)
        self.assertEqual(names['coretemp Package'], 'missing')
        health = group_rows([
            sample('smart.passed', 'smart:/dev/a', '/dev/a', 'count', None, 'permission_denied'),
            sample('smart.passed', 'smart:/dev/b', '/dev/b', 'count', 0),
            sample('smart.passed', 'smart:/dev/c', '/dev/c', 'count', 1),
        ])
        self.assertEqual([(row['value_text'], row['value_color']) for row in health[1:]],
                         [('permission denied', 'yellow'), ('failed', 'red'), ('passed', 'green')])

    def test_nvme_media_errors_are_not_labeled_reallocated(self):
        rows = group_rows([
            sample('smart.reallocated', 'smart:/dev/sda', '/dev/sda', 'count', 3),
            sample('smart.media_errors', 'smart:/dev/nvme0', '/dev/nvme0', 'count', 4),
        ])
        names = [row['name'] for row in rows if not row['header']]
        self.assertEqual(names, ['/dev/nvme0 media errors', '/dev/sda reallocated'])

    def test_a_long_name_keeps_a_gap_before_the_value(self):
        from watch_dog.metrics.screen import _list_line
        line = _list_line(False, {
            'header': False, 'name': '/dev/sda-demo reallocated',
            'value_text': '7', 'value_color': 'green',
        })
        self.assertIn('reallocated    7', line)
        waited = _list_line(False, {
            'header': False, 'name': 'nvme0n1-demo write wait',
            'value_text': '1.8 ms', 'value_color': 'green',
        })
        self.assertIn('write wait ', waited)
        self.assertNotIn('wait1.8', waited)

    def test_a_wide_terminal_aligns_names_to_the_longest(self):
        from watch_dog.metrics.screen import _list_line, _name_column
        short = {'header': False, 'name': 'Ethernet in', 'value_text': '5.6 KB/s', 'value_color': 'green'}
        long = {
            'header': False, 'name': 'VMware Network Adapter VMnet1 in',
            'value_text': '0 B/s', 'value_color': 'green',
        }
        rows = [short, long]
        width = _name_column(rows, 100)
        self.assertEqual(width, len(long['name']))
        first = _list_line(False, short, width, 0)
        second = _list_line(False, long, width, 0)
        self.assertEqual(first.index('5.6 KB/s'), second.index('0 B/s'))
        self.assertIn(long['name'], second)

    def test_a_narrow_terminal_scrolls_a_name_that_does_not_fit(self):
        from watch_dog.metrics.screen import _fit_name, _list_line, _name_column
        name = 'VMware Network Adapter VMnet8 out errors'
        row = {'header': False, 'name': name, 'value_text': '0 B/s', 'value_color': 'green'}
        width = _name_column([row], 40)
        self.assertLess(width, len(name))
        head = _fit_name(name, width, 0)
        shifted = _fit_name(name, width, 3)
        self.assertEqual(len(head), width)
        self.assertTrue(name.startswith(head.strip()))
        self.assertNotEqual(head, shifted)
        self.assertTrue(shifted.startswith(name[3:3 + width]) or name[3] == shifted[0])
        line = _list_line(False, row, width, 0)
        self.assertTrue(line.rstrip().endswith('0 B/s'))
        self.assertLess(line.index('0 B/s'), 40)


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
        self.assertIn('metrics (UTC)', header[0])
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
        self.assertIn('no history', screen.view(16, 56, 'demo')[0])
        empty_header = screen.view(24, 80, 'demo')[0]
        filled = MetricsScreen(self.database())
        filled.refresh(NOW)
        filled_header = filled.view(24, 80, 'demo')[0]
        filled_plot = [line for line in filled_header if '|' in str(line)]
        empty_plot = [line for line in empty_header if '|' in str(line)]
        self.assertEqual(len(empty_header), len(filled_header))
        self.assertEqual(len(empty_plot), len(filled_plot))
        self.assertNotIn('█', '\n'.join(str(line) for line in empty_plot))
        holder = next(line for line in empty_plot if 'source_error' in str(line))
        body = str(holder).split('|', 1)[1]
        left = body.index('source_error')
        right = len(body) - left - len('source_error')
        self.assertLessEqual(abs(left - right), 1)
        self.assertEqual(empty_plot.index(holder), len(empty_plot) // 2)

    def test_a_series_with_no_sources_keeps_a_chart_and_centers_the_reason(self):
        toml = self.root / 'watch-dog-metrics.toml'
        quiet = ''.join(
            f'[{name}]\nenabled = false\n'
            for name in ('memory', 'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores', 'smart'))
        toml.write_text(
            '[storage]\npath = "metrics.sqlite3"\n'
            '[cpu]\ninterval_seconds = 5\n'
            '[temperature]\ninterval_seconds = 5\n' + quiet,
            encoding='utf-8')
        store = MetricsStore(load_metrics_config(toml))
        try:
            store.commit_poll('cpu', BASE, 5, BASE + 8, (Observation('cpu.utilization', 12.5, None),))
            store.commit_poll('temperature', BASE, 5, BASE + 8, ())
        finally:
            store.close()
        screen = MetricsScreen(self.root / 'metrics.sqlite3')
        screen.refresh(NOW)
        cpu = screen.view(24, 80, 'demo')[0]
        phrase = 'no sources configured or detected'
        screen.selected = next(
            index for index, row in enumerate(screen.rows) if row.get('value_text') == phrase)
        screen._load_history()
        blank = screen.view(24, 80, 'demo')[0]
        self.assertEqual(len(blank), len(cpu))
        plot = [line for line in blank if '|' in str(line)]
        self.assertEqual(len(plot), len([line for line in cpu if '|' in str(line)]))
        holder = next(line for line in plot if phrase in str(line))
        body = str(holder).split('|', 1)[1]
        left = body.index(phrase)
        right = len(body) - left - len(phrase)
        self.assertLessEqual(abs(left - right), 1)
        self.assertEqual(plot.index(holder), len(plot) // 2)
        self.assertIn('gray', [token for _start, _end, token in holder.spans])
        self.assertNotIn('█', '\n'.join(str(line) for line in plot))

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

    def test_short_chart_keeps_resize_hint_when_narrowing_excludes_history(self):
        screen = MetricsScreen(self.database())
        screen.refresh(datetime.fromtimestamp(BASE + 350, timezone.utc))
        # The sample is visible at 98 columns, but outside a 56-column viewport.
        self.assertIn('█', '\n'.join(screen.view(27, 98, 'demo')[0]))
        self.assertIn('Chart needs 19 rows', screen.view(16, 56, 'demo')[0])
        tall = '\n'.join(screen.view(19, 56, 'demo')[0])
        self.assertIn('nothing in this range', tall)
        self.assertNotIn('█', tall)
        self.assertIn('█', '\n'.join(screen.view(28, 112, 'demo')[0]))

    def test_narrow_terminal_and_resize_redraw_the_same_series(self):
        path = self.database()
        journal = write_rows(self.root / 'journal.sqlite3', [('ok', 'ready', 'up')], (spec(),))
        screen = MetricsScreen(path)
        screen.refresh(NOW)
        short = '\n'.join(screen.view(16, 56, 'demo')[0])
        self.assertIn('Chart needs 19 rows', short)
        self.assertIn('12.5%', short)
        self.assertIn('█', '\n'.join(screen.view(19, 56, 'demo')[0]))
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

    def test_live_clock_between_poll_boundaries_keeps_a_peak_zero_and_gap(self):
        path = self.database(points=False)
        store = self.reopen()
        try:
            for offset, value in ((0, 10), (5, 0), (10, 98), (20, 42), (25, 30)):
                store.commit_poll('cpu', BASE + offset, 5, BASE + offset + 1,
                                  (Observation('cpu.utilization', value, None),))
        finally:
            store.close()
        screen = MetricsScreen(path)
        for elapsed in range(30, 35):
            with self.subTest(elapsed=elapsed):
                screen.refresh(datetime.fromtimestamp(BASE + elapsed, timezone.utc))
                header = screen.view(24, 80, 'demo')[0]
                self.assertIn('gap 5s', '\n'.join(header))
                self.assertEqual([row['max'] for row in screen.history], [10, 0, 98, 42, 30])
                bars = [str(line).split('|', 1)[1] for line in header if '|' in str(line)]
                self.assertEqual(bars[0].count('█'), 1)
                self.assertIn('█_█ ██', bars[-1])

    def test_metric_grid_keeps_the_live_clock_and_excludes_expired_peaks(self):
        path = self.database(points=False)
        store = self.reopen()
        try:
            for offset, value in ((0, 99), (5, 98), (10, 17), (155, 77), (160, 88), (165, 99)):
                store.commit_poll('cpu', BASE + offset, 5, BASE + offset,
                                  (Observation('cpu.utilization', value, None),))
        finally:
            store.close()
        for elapsed in range(160, 166):
            with self.subTest(elapsed=elapsed):
                screen = MetricsScreen(path)
                screen.cols = 40  # 31 columns after the y axis.
                moment = datetime.fromtimestamp(BASE + elapsed, timezone.utc)
                screen.refresh(moment)
                header = screen.view(24, 41, 'demo')[0]
                expected = [(5, 98), (10, 17), (155, 77)] if elapsed == 160 else [
                    (10, 17), (155, 77), (160, 88)]
                self.assertEqual([(r['bucket_start'] - BASE, r['max']) for r in screen.history], expected)
                text = '\n'.join(header)
                self.assertIn(moment.strftime('%H:%M:%S'), text)
                self.assertIn('1 column = 5s', text)
                screen.handle('left')
                self.assertFalse(screen.follow)
                screen.handle('right')
                self.assertTrue(screen.follow)

    def test_process_intervals_keep_their_own_left_edge(self):
        # A Processes series can start at any second, independently of the
        # regular Metrics polling grid. Its first visible bar overlaps by 4s.
        lines, caption = column_chart([window(BASE - 155, 5, 77)], 40, 6, 'bytes',
                                      now=BASE + 1, column_seconds=5)
        self.assertIn('77 B', caption)
        self.assertIn('█', '\n'.join(lines))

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
        quiet = ''.join(
            f'[{name}]\nenabled = false\n'
            for name in ('swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'smart'))
        if enabled:
            groups = '[cpu]\ninterval_seconds = 5\n[memory]\ninterval_seconds = 5\n' + quiet
        else:
            groups = '[cpu]\nenabled = false\n[memory]\nenabled = false\n' + quiet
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
