"""Visual regression: Core, compact Metrics, Processes with Docker and cgroup_io."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from watch_dog.config import CheckSpec
from watch_dog.journal import Journal
from watch_dog.metrics.compact import detect_layout
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.model import ProbeResult, utc_now
from watch_dog.processes.cgroup_io import CgroupIoReading, DeviceCounters
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import ContainerObservation, DockerPoll
from watch_dog.processes.reader import read_cgroup_io, read_cgroup_io_status
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore
from watch_dog.storage import connect_database
from watch_dog.visual import Board, clip, display_width, run_visual
from tests.unit.test_visual import ScriptedScreen, config_for, spec, write_rows


BASE = 1_800_000_000
NOW = datetime.fromtimestamp(BASE + 80, timezone.utc)
CORE_KEY = 'group:host-a:watchdog:systemd:watch-dog.service:inv1'
APP_KEY = 'group:host-a:app:systemd:app.service:inv1'


def _quiet_metrics():
    return ''.join(
        f'[{name}]\nenabled = false\n'
        for name in ('swap', 'volumes', 'disk', 'swap_activity', 'network',
                     'temperature', 'smart', 'pressure'))


def _frame_text(lines):
    return '\n'.join(str(line) for line in lines)


def _assert_fits(test, lines, rows, cols):
    test.assertEqual(len(lines), rows)
    room = max(0, cols - 1)
    for line in lines:
        test.assertLessEqual(display_width(line), room)
        test.assertEqual(str(clip(line, room)), str(line))
        test.assertNotIn('\x1b', str(line))
        test.assertNotIn('\n', str(line))


class Ui25VisualTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def journal(self):
        path = self.root / 'journal.sqlite3'
        checks = (
            spec('web'),
            CheckSpec('root-disk', 'disk', True, 60, None, 'disk-def', {}),
            CheckSpec('root-fs', 'filesystem', True, 60, None, 'fs-def', {}),
        )
        cfg = config_for(path, checks)
        journal = Journal(cfg)
        try:
            start = utc_now() - timedelta(seconds=8)
            journal.record(checks[0], ProbeResult('ok', 'reachable', 'HTTP response accepted'), start, 12)
            journal.record(
                checks[1], ProbeResult('ok', 'space_ok', 'free_bytes=442381631488; free_pct=41.2'),
                start + timedelta(seconds=1), 4)
            journal.record(
                checks[2],
                ProbeResult('ok', 'mounted', 'path=/;volume=fs:demo;mode=rw;free_inodes=1200'),
                start + timedelta(seconds=2), 6)
        finally:
            journal.close()
        return cfg

    def compact_metrics(self):
        toml = self.root / 'watch-dog-metrics.toml'
        toml.write_text(
            '[storage]\npath = "metrics.sqlite3"\n'
            '[cpu]\ninterval_seconds = 5\n'
            '[memory]\ninterval_seconds = 5\n'
            '[cores]\nenabled = true\ninterval_seconds = 5\n'
            + _quiet_metrics(),
            encoding='utf-8')
        path = self.root / 'metrics.sqlite3'
        store = MetricsStore(load_metrics_config(toml), layout='compact')
        try:
            store.commit_poll(
                'cpu', BASE, 5, BASE + 8, (Observation('cpu.utilization', 12.5, None),))
            store.commit_poll('memory', BASE, 5, BASE + 8, (
                Observation('memory.used', 2147483648, None),
                Observation('memory.available', 1073741824, None),
            ))
            store.commit_poll(
                'cores', BASE, 5, BASE + 8,
                (Observation('cpu.core.utilization', 33, None, 'cpu:0', 'cpu0'),))
            store.insert_window('cpu.utilization', 'host', BASE + 5, 5, 12.5, 12.5, 12.5, 1)
            store.insert_window('cpu.utilization', 'host', BASE + 20, 60, 20, 20, 20, 1)
            store.insert_window('cpu.core.utilization', 'cpu:0', BASE + 5, 5, 33, 33, 33, 1)
        finally:
            store.close()
        conn = connect_database(path, readonly=True)
        try:
            self.assertEqual(detect_layout(conn), 'compact')
        finally:
            conn.close()
        return path

    def processes_db(self):
        toml = self.root / 'watch-dog-processes.toml'
        toml.write_text('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[docker]
enabled = true
[cgroup_io]
enabled = true
[[rules]]
id = "watchdog"
systemd_unit = "watch-dog.service"
[[rules]]
id = "app"
systemd_unit = "app.service"
''', encoding='utf-8')
        cfg = load_processes_config(toml, platform='linux')
        store = ProcessesStore(cfg)
        try:
            core = ProcessFact(
                40, 1, 'watch-dog', '/usr/bin/watch-dog', 1, 1, 1.0, 20, 8, 4, True,
                '0::/system.slice/watch-dog.service', 'watch-dog.service')
            app = ProcessFact(
                50, 2, 'app', '/usr/bin/app', 1, 1, 2.0, 30, 10, 6, True,
                '0::/system.slice/app.service', 'app.service')
            core_draft = GroupDraft(
                'watchdog', CORE_KEY, 'watch-dog', 1, 40,
                (process_identity('host-a', core),), True)
            app_draft = GroupDraft(
                'app', APP_KEY, 'app', 2, 50,
                (process_identity('host-a', app),), True)
            first_core = CgroupIoReading(
                CORE_KEY, 'group', 'ok', None, 11, '/system.slice/watch-dog.service',
                (DeviceCounters('8:0', 100, 200, 3, 4),))
            first_app = CgroupIoReading(
                APP_KEY, 'group', 'ok', None, 12, '/system.slice/app.service',
                (DeviceCounters('8:0', 10, 20, 1, 2),))
            store.publish_tracked(
                60, 60, 'ok', 'ok', (core, app), (core_draft, app_draft),
                ('watchdog', 'app'), ('watchdog', 'app'), False, 60,
                cgroup_io=(first_core, first_app))
            later_core = ProcessFact(
                40, 1, 'watch-dog', '/usr/bin/watch-dog', 1, 1, 2.0, 24, 16, 12, True,
                '0::/system.slice/watch-dog.service', 'watch-dog.service')
            later_app = ProcessFact(
                50, 2, 'app', '/usr/bin/app', 1, 1, 3.0, 36, 18, 14, True,
                '0::/system.slice/app.service', 'app.service')
            second_core = CgroupIoReading(
                CORE_KEY, 'group', 'ok', None, 11, '/system.slice/watch-dog.service',
                (DeviceCounters('8:0', 140, 260, 5, 7),))
            second_app = CgroupIoReading(
                APP_KEY, 'group', 'permission_denied', 'permission_denied', None, None, ())
            store.publish_tracked(
                120, 120, 'ok', 'ok', (later_core, later_app), (core_draft, app_draft),
                ('watchdog', 'app'), ('watchdog', 'app'), False, 60,
                cgroup_io=(second_core, second_app))
            store.publish_census(600, 600, 'ok', (later_core, later_app))
            started = '2026-11-23T01:00:00.000000000Z'
            container = ContainerObservation('abc', 'web', started, True, 1.0, 4096, 10, 10, None, None)
            store.publish_docker(90, 90, DockerPoll('ok', (container,), None, True), 30)
            store.publish_docker(120, 120, DockerPoll('unavailable', (), 'access_denied', False), 30)
        finally:
            store.close()
        path = self.root / 'processes.sqlite3'
        rows = read_cgroup_io(path, subject_kind='group')
        self.assertTrue(rows)
        self.assertTrue(any(row['device'] == '8:0' and row['wbytes'] == 60 for row in rows))
        status = read_cgroup_io_status(path, subject_kind='group')
        self.assertTrue(any(row['state'] == 'permission_denied' for row in status))
        return path

    def test_core_list_and_detail_keep_the_cursor_column_free(self):
        cfg = self.journal()
        board = Board(cfg)
        board.refresh()
        listed = board.lines(24, 80)
        text = _frame_text(listed)
        _assert_fits(self, listed, 24, 80)
        self.assertIn('> web', text)
        self.assertIn('root-disk', text)
        self.assertIn('root-fs', text)
        self.assertIn('m metrics', text)
        self.assertIn('p processes', text)
        header = next(line for line in listed if 'reason' in str(line) and 'check' in str(line))
        self.assertFalse(str(header).endswith('…'))
        board.handle('down')
        board.handle('enter')
        detail = board.lines(24, 80)
        opened = _frame_text(detail)
        _assert_fits(self, detail, 24, 80)
        self.assertIn('412 GB free, 41.2%', opened)
        self.assertNotIn('free_bytes', opened)
        board.handle('back')
        board.handle('down')
        board.handle('enter')
        filesystem = _frame_text(board.lines(24, 80))
        self.assertIn('root-fs', filesystem)
        self.assertIn('path=/;volume=fs:demo;mode=rw;free_inodes=1200', filesystem)

    def test_narrow_core_metrics_and_processes_stay_inside_the_terminal(self):
        cfg = self.journal()
        metrics = self.compact_metrics()
        processes = self.processes_db()
        board = Board(cfg, metrics_path=metrics, processes_path=processes)
        board.refresh()
        for rows, cols in ((24, 80), (24, 40), (16, 30), (8, 24), (6, 12), (4, 10), (1, 8)):
            listed = board.lines(rows, cols)
            _assert_fits(self, listed, rows, cols)
            self.assertTrue(listed[-1])
        board.handle('enter')
        for rows, cols in ((24, 40), (8, 24), (6, 12)):
            _assert_fits(self, board.lines(rows, cols), rows, cols)
        board.handle('back')
        board.lines(24, 80)
        board.handle('metrics')
        with patch('watch_dog.visual.utc_now', return_value=NOW):
            board.metrics.refresh(NOW)
            for rows, cols in ((24, 80), (16, 30), (8, 24), (6, 10)):
                shown = board.lines(rows, cols)
                _assert_fits(self, shown, rows, cols)
                self.assertIn('WatchDog', _frame_text(shown))
        board.handle('back')
        board.handle('processes')
        for rows, cols in ((24, 80), (8, 24), (6, 12)):
            shown = board.lines(rows, cols)
            _assert_fits(self, shown, rows, cols)
            self.assertIn('WatchDog', _frame_text(shown))

    def test_compact_metrics_show_cpu_memory_and_a_core(self):
        cfg = self.journal()
        path = self.compact_metrics()
        before = path.stat().st_size
        board = Board(cfg, metrics_path=path)
        board.refresh()
        with patch('watch_dog.visual.utc_now', return_value=NOW):
            board.handle('metrics')
            board.metrics.refresh(NOW)
            shown = board.lines(24, 80)
        text = _frame_text(shown)
        _assert_fits(self, shown, 24, 80)
        self.assertIn('metrics', text)
        self.assertIn('12.5%', text)
        self.assertIn('CPU total', text)
        self.assertIn('memory', text)
        self.assertIn('cpu0', text)
        self.assertIn('+ - scale', text)
        self.assertEqual(board.metrics.cols, 79)
        board.metrics.handle('down')
        board.metrics.handle('zoom-out')
        zoomed = _frame_text(board.lines(24, 80))
        self.assertIn('metrics', zoomed)
        self.assertEqual(path.stat().st_size, before)

    def test_processes_show_docker_core_group_and_keep_cgroup_io_readable(self):
        cfg = self.journal()
        path = self.processes_db()
        before = path.read_bytes()
        board = Board(cfg, processes_path=path)
        board.refresh()
        board.handle('processes')
        listed = board.lines(24, 120)
        text = _frame_text(listed)
        _assert_fits(self, listed, 24, 120)
        self.assertIn('processes', text)
        self.assertIn('docker', text)
        self.assertIn('web  container', text)
        self.assertIn('watch-dog  group', text)
        self.assertIn('app  group', text)
        self.assertIn('docker unavailable access_denied', text)
        self.assertIn('f find', text)
        board.handle('enter')
        opened = _frame_text(board.lines(24, 120))
        self.assertTrue('container' in opened or 'group' in opened or 'cpu' in opened)
        board.handle('back')
        board.handle('find')
        self.assertEqual(board.key_mode(), 'find')
        board.handle(('text', 'q'))
        board.handle(('text', 'm'))
        self.assertEqual(board.processes.draft, 'qm')
        board.handle('enter')
        self.assertIsNone(board.key_mode())
        self.assertEqual(path.read_bytes(), before)
        reader = connect_database(path, readonly=True)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("INSERT INTO metadata(key, value) VALUES('x', 'y')")
        finally:
            reader.close()

    def test_modes_and_keys_switch_core_metrics_and_processes(self):
        cfg = self.journal()
        metrics = self.compact_metrics()
        processes = self.processes_db()
        screen = ScriptedScreen(
            ['metrics', 'down', 'processes', 'find', ('text', 'w'), 'enter', 'back', 'back', 'quit'],
            rows=24, cols=80)
        with patch('watch_dog.visual.utc_now', return_value=NOW):
            self.assertEqual(
                run_visual(cfg, screen, metrics_path=metrics, processes_path=processes, refresh=60),
                0)
        frames = [_frame_text(frame) for frame in screen.frames]
        self.assertIn('> web', frames[0])
        self.assertIn('metrics', frames[1])
        self.assertIn('12.5%', frames[1])
        self.assertTrue(any('processes' in frame and 'docker' in frame for frame in frames))
        self.assertTrue(any('Find:' in frame for frame in frames))
        self.assertIn('> web', frames[-1])
        self.assertTrue(screen.closed)
        for frame, rows, cols in ((screen.frames[0], 24, 80), (screen.frames[1], 24, 80)):
            _assert_fits(self, frame, rows, cols)

    def test_narrow_list_still_pans_to_min_and_max(self):
        path = self.root / 'journal.sqlite3'
        name = 'observer-config-file'
        cfg = write_rows(path, [('ok', 'up', ''), ('ok', 'up', '')], checks=(spec(name),))
        board = Board(cfg)
        board.refresh()
        narrow = board.lines(24, 40)
        _assert_fits(self, narrow, 24, 40)
        text = _frame_text(narrow)
        self.assertIn(name, text)
        shown = text
        for _ in range(8):
            board.handle('right')
            shown = _frame_text(board.lines(24, 40))
            if 'ms' in shown and name not in shown:
                break
        else:
            self.fail(shown)
        _assert_fits(self, board.lines(24, 40), 24, 40)
        for _ in range(8):
            board.handle('left')
            shown = _frame_text(board.lines(24, 40))
            if name in shown:
                break
        else:
            self.fail(shown)

    def test_metrics_refresh_uses_the_same_width_as_the_chart(self):
        cfg = self.journal()
        path = self.compact_metrics()
        board = Board(cfg, metrics_path=path)
        board.screen_cols = 80
        with patch('watch_dog.visual.utc_now', return_value=NOW):
            board.handle('metrics')
            board.lines(24, 80)
            loads = []
            real = board.metrics._load_history

            def counted():
                loads.append(board.metrics.cols)
                return real()

            board.metrics._load_history = counted
            board.refresh(NOW)
            board.lines(24, 80)
        self.assertEqual(board.metrics.cols, 79)
        self.assertTrue(loads)
        self.assertTrue(all(width == 79 for width in loads))
