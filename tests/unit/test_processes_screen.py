"""The processes screen reads the public views and does not write them."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from watch_dog.config import CheckSpec, Config
from watch_dog.processes.cgroup_io import CgroupIoReading, DeviceCounters
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import ContainerObservation, DockerPoll
from watch_dog.processes.reader import open_reader
from watch_dog.processes.screen import ProcessesScreen, _metric_table, _sample_table
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore
from watch_dog.visual import Board, CursesScreen, display_width, run_visual


def _worker(pid, started, cpu, read_bytes=50):
    return ProcessFact(pid, started, 'worker', '/bin/worker', 1 if pid == 10 else 10, 1, cpu, 30, read_bytes, 10, True)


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


def _dump(path):
    conn = open_reader(path)
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return [
            (name, [tuple(row) for row in conn.execute(f'SELECT * FROM {name} ORDER BY rowid')])
            for name in tables]
    finally:
        conn.close()


class ScriptedScreen:
    def __init__(self, keys, rows=24, cols=120):
        self.keys = list(keys)
        self.rows = rows
        self.cols = cols
        self.frames = []

    def size(self):
        return self.rows, self.cols

    def draw(self, lines, caret=None):
        self.frames.append(list(lines))

    def get_key(self, _timeout, mode=None):
        if not self.keys:
            return 'quit'
        return self.keys.pop(0)

    def close(self):
        pass

    def text(self):
        return '\n'.join('\n'.join(frame) for frame in self.frames)


class ProcessesScreenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_device_charts_keep_byte_deltas_and_actual_intervals_separate(self):
        _config(self.root)
        path = self.root / 'watch-dog-processes.toml'
        with path.open('a', encoding='utf-8') as out:
            out.write('[cgroup_io]\nenabled = true\n[[rules]]\nid="app"\nsystemd_unit="app.service"\n')
        config = load_processes_config(path, platform='linux')
        key = 'group:host-a:app:systemd:app.service:inv1'
        with ProcessesStore(config) as store:
            for i, observed in enumerate((61, 123, 181)):
                proc = _worker(10, 1, 1.0 + i, 50 + 10 * i)
                draft = GroupDraft('app', key, 'app.service', 1, 10, (process_identity('host-a', proc),), True)
                devices = (DeviceCounters('259:12', 37 * i, 42 * i, i, i),
                           DeviceCounters('8:0', 0, (500, 700, 10)[i], i, i))
                reading = CgroupIoReading(key, 'group', 'ok', None, 7, '/system.slice/app.service', devices)
                store.publish_tracked((i + 1) * 60, observed, 'ok', 'ok', (proc,), (draft,),
                                      ('app',), ('app',), False, 60, cgroup_io=(reading,))
        screen = ProcessesScreen(config.storage.path)
        screen.refresh(datetime.fromtimestamp(190, timezone.utc))
        screen.handle('enter')
        with patch('watch_dog.processes.screen.open_reader', side_effect=AssertionError('unexpected query')):
            charts = {}
            for _ in range(12):
                selected = screen._chosen()
                charts[screen.metric] = selected['windows']
                screen.handle('down')
            self.assertEqual(list(charts)[-4:], [
                'cgroup 8:0 read', 'cgroup 8:0 write', 'cgroup 259:12 read', 'cgroup 259:12 write'])
            self.assertEqual([w['max'] for w in charts['read']], [10, 10])
            self.assertEqual([w['max'] for w in charts['cgroup 8:0 read']], [0, 0])
            # Counter reset on the last poll is a gap, not a second zero.
            self.assertEqual(charts['cgroup 8:0 write'], [
                {'bucket_start': 61, 'bucket_end': 123, 'bucket_seconds': 62, 'min': 200, 'max': 200}])
            self.assertEqual([w['max'] for w in charts['cgroup 259:12 write']], [42, 42])
            lines = screen.view(19, 84, 'demo')[0]
            self.assertIn('> cgroup 259:12 write', '\n'.join(map(str, lines[:18])))
        with patch('watch_dog.processes.screen.HISTORY_PAGE', 1), patch('watch_dog.processes.screen.HISTORY_PAGES', 2):
            screen.refresh(datetime.fromtimestamp(190, timezone.utc))
            self.assertTrue(screen.clipped)
            self.assertEqual([w['bucket_start'] for w in screen._chosen()['windows']], [123])
        with patch('watch_dog.processes.screen._bounded', side_effect=sqlite3.OperationalError('busy')):
            screen.refresh(datetime.fromtimestamp(190, timezone.utc))
            self.assertIn('busy', screen.detail_error)
            self.assertIsNone(screen._chosen())
        conn = sqlite3.connect(config.storage.path)
        try:
            conn.execute('DROP VIEW processes_cgroup_io_v1')
        finally:
            conn.close()
        screen.refresh(datetime.fromtimestamp(190, timezone.utc))
        self.assertFalse(screen.detail_error)
        self.assertEqual(screen.metric, 'cpu')
        self.assertTrue(all(not c['label'].startswith('cgroup') for c in screen._charts))

    def fill(self):
        store = ProcessesStore(_config(self.root))
        try:
            first = (_worker(10, 1, 1.0), _worker(11, 2, 2.0, 20))
            second = (_worker(10, 1, 1.5), _worker(11, 2, 2.5, 20))
            members = tuple(process_identity('host-a', item) for item in first)
            draft = GroupDraft('app', 'group:host-a:app:root:10:1', 'worker', 1, 10, members, False)
            store.publish_tracked(60, 60, 'ok', 'ok', first, (draft,), ('app',), ('app',), False, 60)
            store.publish_tracked(120, 120, 'ok', 'ok', second, (draft,), ('app',), ('app',), False, 60)
            store.publish_census(600, 600, 'ok', second)
            started = '2026-11-23T01:00:00.000000000Z'
            container = ContainerObservation('abc', 'web', started, True, 1.0, 4096, 10, 10, None, None)
            store.publish_docker(30, 30, DockerPoll('ok', (container,), None, True), 30)
            store.publish_docker(90, 90, DockerPoll('unavailable', (), 'access_denied', False), 30)
        finally:
            store.close()
        return self.root / 'processes.sqlite3'

    def test_chart_uses_the_same_local_clock_as_the_process_table(self):
        from watch_dog.processes.screen import _clock, _one_chart
        now = datetime.fromisoformat('2026-12-27T09:10:00+00:00')
        edge = int(now.timestamp())
        series = {'unit': 'percent', 'windows': [
            {'bucket_start': edge - 60, 'bucket_end': edge, 'bucket_seconds': 60, 'max': 250}]}
        lines, _ = _one_chart(series, 96, edge, 60, now)
        self.assertIn('250%', lines[0])
        self.assertTrue(lines[-1].endswith(_clock(edge, now)))

    def test_model_shows_two_workers_a_group_a_container_and_a_closed_docker(self):
        path = self.fill()
        screen = ProcessesScreen(path)
        screen.refresh()
        _header, items, _scroll, hint = screen.view(24, 160, 'demo')
        text = '\n'.join(items)
        self.assertIn('pid 10', text)
        self.assertIn('pid 11', text)
        self.assertEqual(sum(1 for line in items if 'worker  group' in str(line)), 1)
        self.assertIn('web  container', text)
        shown = screen.view(24, 160, 'demo')
        self.assertIn('processes (local)', shown[0][0])
        self.assertIn('docker unavailable access_denied', '\n'.join(shown[0]))
        self.assertNotRegex('\n'.join(shown[0]) + '\n' + text, r'\d{4}-\d{2}-\d{2}T')
        self.assertRegex('\n'.join(shown[0]), r'\d{2}:\d{2}:\d{2}')
        process_at = next(index for index, line in enumerate(items) if str(line) == 'processes')
        docker_at = next(index for index, line in enumerate(items) if str(line) == 'docker')
        tracked_at = next(index for index, line in enumerate(items) if str(line) == 'tracked')
        census_at = next(index for index, line in enumerate(items) if str(line) == 'census')
        self.assertLess(docker_at, process_at)
        self.assertEqual(_colored(items[process_at], 'gray'), ['processes'])
        self.assertEqual(_colored(items[docker_at], 'gray'), ['docker'])
        self.assertEqual(_colored(items[tracked_at], 'gray'), ['tracked'])
        self.assertEqual(_colored(items[census_at], 'gray'), ['census'])
        self.assertLess(process_at, tracked_at)
        self.assertLess(tracked_at, next(index for index, line in enumerate(items) if 'worker  group' in str(line)))
        self.assertLess(docker_at, next(index for index, line in enumerate(items) if 'web  container' in str(line)))
        self.assertLess(
            next(index for index, line in enumerate(items) if 'web  container' in str(line)), process_at)
        self.assertTrue(str(next(line for line in items if 'worker  group' in str(line))).startswith(('  ', '>')))
        web = next(line for line in items if 'web  container' in str(line))
        group = next(line for line in items if 'worker  group' in str(line))
        self.assertIn('gap', str(web))
        self.assertIn('0 B', str(group))
        self.assertNotIn('gap', str(group))
        self.assertIn('partial', str(group))
        self.assertIn('gap', _yellow(web))
        self.assertIn('partial', _yellow(group))
        self.assertNotIn('0 B', _yellow(group))
        self.assertIn('Enter', hint)
        self.assertIn('Esc', hint)
        while 'web  container' not in str(screen.rows[screen.selected]['line']):
            screen.handle('down')
        screen.handle('enter')
        header, items, _scroll, _hint = screen.view(30, 160, 'demo')
        detail = '\n'.join(items)
        head = '\n'.join(str(line) for line in header)
        self.assertIn('discovered', detail)
        self.assertIn('gap', detail)
        self.assertIn('█', head)
        self.assertIn('> mem', head)
        self.assertEqual(sum(1 for line in header if '|' in str(line)), 5)
        self.assertNotIn('no sample', detail)

    def test_metric_columns_stay_aligned_when_a_name_is_longer(self):
        def window(value, end):
            return {'bucket_start': end - 1, 'bucket_end': end, 'bucket_seconds': 1, 'max': value}
        lines = [str(line) for line in _metric_table((
            {'label': 'cpu', 'unit': 'percent', 'windows': [window(0.2, 1), window(1.8, 2), window(0.7, 3)]},
            {'label': 'mem', 'unit': 'bytes', 'windows': [window(1_397_000_000, 3)]},
            {'label': 'write', 'unit': 'bytes', 'windows': [window(28 * 1024, 1), window(0, 3)]},
            {'label': 'rx', 'unit': 'bytes', 'windows': [window(74 * 1024, 1), window(0, 3)]},
        ), 'cpu', None, None)]
        now_end = lines[0].index('now') + len('now')
        min_end = lines[0].index('min') + len('min')
        max_end = lines[0].index('max') + len('max')
        cpu = next(line for line in lines if line.startswith('> cpu'))
        write = next(line for line in lines if 'write' in line)
        mem = next(line for line in lines if 'mem' in line)
        rx = next(line for line in lines if ' rx' in line or line.endswith('rx') or 'rx ' in line)
        self.assertEqual(cpu.index('0.7%') + len('0.7%'), now_end)
        self.assertEqual(mem.index('1.3 GB') + len('1.3 GB'), now_end)
        self.assertEqual(write.index('0 B') + len('0 B'), now_end)
        self.assertEqual(rx.index('0 B') + len('0 B'), now_end)
        self.assertEqual(cpu.index('0.2%') + len('0.2%'), min_end)
        self.assertEqual(write.rindex('28 KB') + len('28 KB'), max_end)
        self.assertEqual(rx.rindex('74 KB') + len('74 KB'), max_end)

    def test_sample_rows_share_one_set_of_columns(self):
        def row(stamp, **values):
            sample = {'slot_start_utc': stamp, 'coverage': values.pop('coverage', '')}
            for label, value, state in (
                    ('cpu', 'cpu_percent', 'cpu_state'),
                    ('mem', 'memory_bytes', 'memory_state'),
                    ('read', 'read_bytes', 'read_state'),
                    ('write', 'write_bytes', 'write_state'),
                    ('rx', 'rx_bytes', 'rx_state'),
                    ('tx', 'tx_bytes', 'tx_state')):
                sample[value] = values[label][0]
                sample[state] = values[label][1]
                sample[f'{label}_from'] = 1_763_892_914
                sample[f'{label}_to'] = 1_763_892_924
            return sample
        lines = _sample_table((
            row('2026-11-23T10:15:24Z', cpu=(0.7, 'ok'), mem=(1024, 'ok'), read=(0, 'ok'),
                write=(3, 'ok'), rx=(5, 'ok'), tx=(None, 'unavailable')),
            row('2026-11-23T10:15:14Z', cpu=(12.5, 'ok'), mem=(1_397_000_000, 'ok'), read=(74 * 1024, 'ok'),
                write=(28 * 1024, 'ok'), rx=(0, 'ok'), tx=(None, 'gap'), coverage='partial'),
        ), None)
        header, first, second = (str(line) for line in lines)
        def end(text, token):
            return text.index(token) + len(token)
        self.assertEqual(end(header, 'cpu'), end(first, '0.7%'))
        self.assertEqual(end(header, 'cpu'), end(second, '12.5%'))
        self.assertEqual(end(header, 'mem'), end(first, '1 KB'))
        self.assertEqual(end(header, 'mem'), end(second, '1.3 GB'))
        self.assertEqual(end(header, 'write'), end(first, '3 B'))
        self.assertEqual(end(header, 'write'), end(second, '28 KB'))
        self.assertEqual(end(header, 'tx'), end(first, 'unavailable'))
        self.assertEqual(end(header, 'tx'), end(second, 'gap'))
        self.assertEqual(end(header, 'coverage'), end(second, 'partial'))
        self.assertNotRegex(header + first + second, r'\d:\d{2}-\d')
        self.assertTrue(any(color == 'yellow' for _start, _end, color in lines[1].spans))
        self.assertTrue(any(color == 'yellow' for _start, _end, color in lines[2].spans))

    def test_capital_and_lowercase_names_share_one_alphabet(self):
        store = ProcessesStore(_config(self.root))
        try:
            store.publish_census(10, 10, 'ok', (
                ProcessFact(1, 1, 'zeta.exe', '/bin/z', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(2, 2, 'alpha', '/bin/a', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(3, 3, 'Beta.exe', '/bin/b', 1, 1, 1.0, 1, None, None, False),
            ))
        finally:
            store.close()
        screen = ProcessesScreen(self.root / 'processes.sqlite3')
        screen.refresh()
        names = [row['name'] for row in screen.rows if not row['header']]
        self.assertEqual(names, ['alpha', 'Beta.exe', 'zeta.exe'])

    def test_selection_survives_refresh_when_a_new_group_appears(self):
        path = self.fill()
        screen = ProcessesScreen(path)
        screen.refresh()
        while screen.rows[screen.selected]['name'] != 'web':
            screen.handle('down')
        chosen = screen.selected_key
        store = ProcessesStore(_config(self.root))
        try:
            extra = ProcessFact(4, 4, 'aaa', '/bin/aaa', 1, 1, 1.0, 10, None, None, False)
            draft = GroupDraft('aaa', 'group:host-a:aaa:root:4:4', 'aaa', 4, 4, (process_identity('host-a', extra),), True)
            store.publish_tracked(180, 180, 'ok', 'ok', (extra,), (draft,), ('aaa',), ('aaa',), False, 60)
        finally:
            store.close()
        screen.refresh()
        self.assertEqual(screen.selected_key, chosen)
        self.assertEqual(screen.rows[screen.selected]['name'], 'web')

    def test_history_stops_after_the_page_cap(self):
        path = self.fill()
        store = ProcessesStore(_config(self.root))
        try:
            started = '2026-11-23T01:00:00.000000000Z'
            for index in range(6):
                current = ContainerObservation('abc', 'web', started, True, 1.0 + index, 4096, 10 + index, 10, 0, 0)
                store.publish_docker(300 + index * 30, 300 + index * 30, DockerPoll('ok', (current,), None, True), 30)
        finally:
            store.close()
        screen = ProcessesScreen(path)
        with patch('watch_dog.processes.screen.HISTORY_PAGE', 2), \
                patch('watch_dog.processes.screen.HISTORY_PAGES', 1):
            screen.refresh()
            while screen.rows[screen.selected]['name'] != 'web':
                screen.handle('down')
            screen.handle('enter')
            header, items, _scroll, _hint = screen.view(40, 160, 'demo')
        body = '\n'.join(str(line) for line in items)
        head = '\n'.join(str(line) for line in header)
        self.assertIn('older history clipped', head)
        sample_rows = [line for line in body.splitlines() if '%' in line]
        self.assertEqual(len(sample_rows), 2)
        self.assertIn('cpu', body)
        self.assertIn('█', head)
        self.assertIn('> cpu', head)
        self.assertEqual(sum(1 for line in header if '|' in str(line)), 5)
        screen.handle('down')
        switched = '\n'.join(str(line) for line in screen.view(40, 160, 'demo')[0])
        self.assertIn('> mem', switched)
        self.assertNotIn('> cpu', switched)

    def test_short_terminal_does_not_hide_the_active_metric_or_history_row(self):
        from watch_dog.visual import paint
        screen = ProcessesScreen(self.fill())
        screen.refresh(datetime.fromtimestamp(180, timezone.utc))
        for _ in screen.rows:
            if screen.rows[screen.selected]['kind'] == 'group':
                break
            screen.handle('down')
        screen.handle('enter')
        screen.handle('down')
        chosen = screen.metric
        self.assertTrue(screen.events and screen.samples)
        for focus in ('metrics', 'events', 'samples'):
            self.assertEqual(screen.focus, focus)
            for rows in (6, 10, 12, 16, 18, 19, 24, 40):
                with self.subTest(focus=focus, rows=rows):
                    view = screen.view(rows, 40, 'demo')
                    frame = paint(*view, rows, 40)
                    selected = [str(line) for line in frame if str(line).startswith('> ')]
                    self.assertEqual(len(selected), 1, '\n'.join(frame))
                    if focus == 'metrics':
                        self.assertTrue(selected[0].startswith(f'> {chosen}'))
                    else:
                        self.assertIn(focus, '\n'.join(frame))
                    self.assertEqual(screen.metric, chosen)
            screen.handle('tab')

    def test_scale_pan_tab_and_the_period_table(self):
        path = self.fill()
        store = ProcessesStore(_config(self.root))
        try:
            started = '2026-11-23T01:00:00.000000000Z'
            for index in range(4):
                current = ContainerObservation('abc', 'web', started, True, 1.0 + index, 4096, 10 + index, 10, 0, 0)
                store.publish_docker(300 + index * 30, 300 + index * 30, DockerPoll('ok', (current,), None, True), 30)
        finally:
            store.close()
        screen = ProcessesScreen(path)
        screen.refresh(datetime.fromtimestamp(600, timezone.utc))
        while screen.rows[screen.selected]['name'] != 'web':
            screen.handle('down')
        screen.handle('enter')
        header, _items, _scroll, hint = screen.view(40, 160, 'demo')
        head = '\n'.join(str(line) for line in header)
        identity = next(str(line) for line in header if 'container' in str(line))
        self.assertIn('tracked', identity)
        self.assertNotIn('cpu', identity)
        self.assertIn('min', head)
        self.assertIn('max', head)
        self.assertIn('1 column = 30s', head)
        self.assertIn('left right', hint)
        screen.handle('tab')
        away = screen.view(40, 160, 'demo')[0]
        blocks = [
            (line, index)
            for line in away
            for index, char in enumerate(str(line))
            if char == '█']
        self.assertTrue(blocks)
        for line, index in blocks:
            self.assertTrue(any(
                start <= index < end and token == 'gray'
                for start, end, token in getattr(line, 'spans', ())))
        resting = next(line for line in away if str(line)[2:].startswith(screen.metric))
        self.assertTrue(str(resting).startswith('  '))
        self.assertFalse(resting.marked)
        screen.handle('tab')
        screen.handle('tab')
        self.assertEqual(screen.focus, 'metrics')
        screen.handle('left')
        moved = '\n'.join(str(line) for line in screen.view(40, 160, 'demo')[0])
        self.assertFalse(screen.follow)
        self.assertIn('held', moved)
        screen.handle('zoom-out')
        wider = '\n'.join(str(line) for line in screen.view(40, 160, 'demo')[0])
        self.assertIn('1 column = 1m', wider)
        chosen = screen.metric
        screen.handle('tab')
        events_header, event_rows, event_scroll, events_hint = screen.view(40, 160, 'demo')
        chart = '\n'.join(str(line) for line in events_header)
        self.assertEqual(sum(1 for line in events_header if '|' in str(line)), 5)
        metric_line = next(line for line in events_header if str(line)[2:].startswith(chosen))
        self.assertTrue(str(metric_line).startswith('  '))
        self.assertFalse(metric_line.marked)
        events_text = '\n'.join(str(line) for line in event_rows)
        self.assertLess(events_text.index('events'), events_text.index('samples'))
        self.assertNotIn('> events', events_text)
        event_column = next(
            line for line in event_rows
            if str(line).rstrip().endswith('event') and str(line).strip() != 'events')
        self.assertFalse(getattr(event_column, 'marked', False))
        marked_event = next(line for line in event_rows if getattr(line, 'marked', False))
        event_name = str(marked_event).split()[-1]
        self.assertEqual(str(event_column).index('event') + len('event'), str(marked_event).index(event_name) + len(event_name))
        self.assertTrue(any('discovered' in str(line) for line in event_rows))
        self.assertEqual(event_scroll, 0)
        self.assertIn('up down events', events_hint)
        screen.handle('tab')
        for _ in range(20):
            screen.handle('down')
        self.assertEqual(screen.metric, chosen)
        preview = screen.view(40, 160, 'demo')
        preview_text = '\n'.join(str(line) for line in preview[1])
        self.assertLess(preview_text.index('events'), preview_text.index('samples'))
        header, items, scroll, hint = screen.view(len(preview[0]) + 5, 160, 'demo')
        head = '\n'.join(str(line) for line in header)
        self.assertNotIn('events', head)
        self.assertNotIn('events', '\n'.join(str(line) for line in items))
        self.assertIn('samples', head)
        self.assertNotIn('> samples', head)
        metric_line = next(line for line in header if str(line)[2:].startswith(chosen))
        self.assertTrue(str(metric_line).startswith('  '))
        self.assertFalse(metric_line.marked)
        column_header = next(line for line in header if 'cpu' in str(line) and 'write' in str(line))
        self.assertFalse(getattr(column_header, 'marked', False))
        self.assertEqual(screen.sample_at, len(items) - 1)
        self.assertTrue(items[screen.sample_at].marked)
        self.assertTrue(str(items[screen.sample_at]).startswith('> '))
        self.assertFalse(any(getattr(line, 'marked', False) for index, line in enumerate(items) if index != screen.sample_at))
        self.assertNotIn('cpu', '\n'.join(str(line) for line in items))
        self.assertIn('up down samples', hint)
        self.assertGreater(scroll, 0)
        self.assertLessEqual(scroll, screen.sample_at)
        self.assertLess(screen.sample_at, scroll + 3)

    def test_empty_missing_old_and_foreign_databases_stay_readable(self):
        unset = ProcessesScreen(None)
        unset.refresh()
        text = '\n'.join(unset.view(24, 80, 'demo')[0])
        self.assertIn('not set', text)
        self.assertIn('--processes', text)
        missing = ProcessesScreen(self.root / 'missing.sqlite3')
        missing.refresh()
        self.assertEqual(missing.state, 'unavailable')
        self.assertIn('cannot open', missing.message)
        empty_store = ProcessesStore(_config(self.root))
        empty_store.close()
        empty = ProcessesScreen(self.root / 'processes.sqlite3')
        empty.refresh()
        self.assertIn('No observations.', '\n'.join(empty.view(24, 80, 'demo')[0]))
        conn = sqlite3.connect(self.root / 'processes.sqlite3')
        conn.execute("UPDATE metadata SET value='0' WHERE key='schema_version'")
        conn.commit()
        conn.close()
        old = ProcessesScreen(self.root / 'processes.sqlite3')
        old.refresh()
        self.assertIn('unsupported', old.message)
        foreign_path = self.root / 'foreign.sqlite3'
        foreign = sqlite3.connect(foreign_path)
        foreign.execute('CREATE TABLE notes(id INTEGER)')
        foreign.commit()
        foreign.close()
        screen = ProcessesScreen(foreign_path)
        screen.refresh()
        self.assertEqual(screen.state, 'unavailable')
        self.assertIn('not a processes database', screen.message)

    def test_refresh_and_navigation_do_not_write(self):
        path = self.fill()
        before = _dump(path)
        screen = ProcessesScreen(path)
        screen.refresh()
        screen.handle('down')
        screen.handle('enter')
        screen.view(24, 120, 'demo')
        screen.handle('down')
        screen.close_detail()
        screen.refresh()
        self.assertEqual(_dump(path), before)
        reader = open_reader(path)
        self.addCleanup(reader.close)
        with self.assertRaises(sqlite3.OperationalError):
            reader.execute("INSERT INTO metadata(key, value) VALUES('x', 'y')")

    def test_resize_keeps_the_selection_and_the_metrics_key_still_opens_metrics(self):
        path = self.fill()
        journal = self.root / 'journal.sqlite3'
        config = Config('demo', journal, 300, 600, (CheckSpec('web', 'http', True, 5, None, 'web', {}),))
        board = Board(config, processes_path=path)
        board.refresh()
        board.handle('processes')
        wide = '\n'.join(board.lines(24, 140))
        narrow_lines = board.lines(8, 24)
        narrow = '\n'.join(narrow_lines)
        self.assertIn('worker', wide)
        self.assertIn('web', wide)
        self.assertIn('Esc  q', wide)
        self.assertEqual(len(narrow_lines), 8)
        self.assertTrue(all(len(line) <= 24 for line in narrow_lines))
        self.assertIn('WatchDog', narrow)
        board.handle('metrics')
        metrics = '\n'.join(board.lines(24, 80))
        self.assertIn('not set', metrics)
        self.assertIn('--metrics', metrics)
        board.handle('processes')
        board.processes.handle('down')
        chosen = board.processes.selected_key
        board.processes.refresh()
        self.assertEqual(board.processes.selected_key, chosen)
        script = ScriptedScreen(['processes', 'enter', 'back', 'back', 'quit'])
        self.assertEqual(run_visual(config, script, processes_path=path, refresh=60), 0)
        self.assertIn('gap', script.text())
        self.assertFalse(journal.exists())

    def test_find_matches_the_start_of_a_name(self):
        screen = ProcessesScreen(self._search_db())
        screen.refresh()
        _header, items, _scroll, hint = screen.view(24, 160, 'demo')
        self.assertIn('f find', hint)
        self.assertIn('nginx', _names(screen))
        self.assertIn('my-daemon', _names(screen))
        screen.handle('find')
        screen.handle(('text', 'd'))
        self.assertEqual(_names(screen), [
            'docker-proxy', 'daemon-tools', 'Daemon-Tools', 'database', 'dbus', 'docker'])
        self.assertNotIn('my-daemon', _names(screen))
        self.assertNotIn('nginx', _names(screen))
        self.assertNotIn('web', _names(screen))
        screen.handle(('text', 'a'))
        self.assertEqual(_names(screen), ['daemon-tools', 'Daemon-Tools', 'database'])
        self.assertNotIn('docker', _headers(screen))
        self.assertNotIn('dbus', _names(screen))
        self.assertEqual(_headers(screen), ['processes', 'tracked', 'census'])
        screen.handle('backspace')
        self.assertEqual(screen.draft, 'd')
        self.assertIn('dbus', _names(screen))
        self.assertIn('docker', _headers(screen))
        screen.handle(('text', 'A'))
        self.assertIn('Daemon-Tools', _names(screen))
        self.assertNotIn('my-daemon', _names(screen))
        screen.handle('backspace')
        screen.handle('backspace')
        self.assertEqual(screen.draft, '')
        self.assertIn('nginx', _names(screen))
        self.assertIn('web', _names(screen))
        self.assertIn('docker', _headers(screen))
        self.assertIn('processes', _headers(screen))
        screen.handle(('text', 'd'))
        screen.handle(('text', 'b'))
        self.assertEqual(_names(screen), ['dbus'])
        self.assertEqual(_headers(screen), ['processes', 'census'])
        screen.handle('backspace')
        screen.handle('backspace')
        for char in 'zzz':
            screen.handle(('text', char))
        _header, items, _scroll, hint = screen.view(24, 160, 'demo')
        self.assertEqual(items, ['No matches'])
        self.assertIn('sources', '\n'.join(str(line) for line in _header))
        self.assertNotIn('processes', '\n'.join(str(line) for line in items))
        screen.handle('enter')
        self.assertFalse(screen.finding)
        self.assertFalse(screen.opened)
        screen.handle('enter')
        self.assertFalse(screen.opened)
        screen.handle('find')
        self.assertEqual(screen.draft, 'zzz')
        self.assertEqual(screen.caret, 3)
        for _ in range(3):
            screen.handle('backspace')
        screen.handle(('text', '7'))
        self.assertEqual(items_text(screen), ['No matches'])
        broken = ProcessesScreen(self.root / 'missing.sqlite3')
        broken.refresh()
        self.assertIn('cannot open', broken.message)
        shown = '\n'.join(broken.view(24, 80, 'demo')[0])
        self.assertIn('Processes unavailable.', shown)
        self.assertIn(broken.message, shown)

    def test_find_follows_identity_through_refresh_cancel_and_the_card(self):
        path = self._search_db()
        screen = ProcessesScreen(path)
        screen.refresh()
        self._type(screen, 'da')
        screen.handle('enter')
        while screen.rows[screen.selected]['name'] != 'database':
            screen.handle('down')
        chosen = screen.selected_key
        self._add_group('daemon')
        screen.refresh()
        self.assertTrue(screen.query == 'da')
        self.assertEqual(screen.selected_key, chosen)
        self.assertEqual(screen.rows[screen.selected]['name'], 'database')
        self.assertIn('daemon', _names(screen))
        screen.handle('enter')
        header, _items, _scroll, _hint = screen.view(30, 160, 'demo')
        self.assertTrue(screen.opened)
        self.assertIn('database', '\n'.join(str(line) for line in header))
        self.assertTrue(screen.close_detail())
        self.assertFalse(screen.opened)
        self.assertEqual(screen.query, 'da')
        self.assertEqual(screen.rows[screen.selected]['name'], 'database')
        journal = self.root / 'journal.sqlite3'
        config = Config('demo', journal, 300, 600, (CheckSpec('web', 'http', True, 5, None, 'web', {}),))
        board = Board(config, processes_path=path)
        board.refresh()
        board.handle('processes')
        board.processes.handle('find')
        board.processes.handle(('text', 'd'))
        board.handle('back')
        self.assertEqual(board.mode, 'processes')
        self.assertFalse(board.processes.finding)
        self.assertEqual(board.processes.query, '')
        self.assertIn('nginx', _names(board.processes))
        board.processes.handle('find')
        board.processes.handle(('text', 'd'))
        board.processes.handle('enter')
        board.processes.handle('find')
        board.processes.handle(('text', 'a'))
        board.handle('back')
        self.assertEqual(board.mode, 'processes')
        self.assertEqual(board.processes.query, 'd')
        self.assertIn('dbus', _names(board.processes))
        self.assertNotIn('nginx', _names(board.processes))
        while board.processes.rows[board.processes.selected]['name'] != 'database':
            board.processes.handle('down')
        board.processes.handle('enter')
        board.handle('back')
        self.assertFalse(board.processes.opened)
        self.assertEqual(board.processes.query, 'd')
        self.assertEqual(board.processes.rows[board.processes.selected]['name'], 'database')
        board.handle('back')
        self.assertEqual(board.processes.query, '')
        self.assertEqual(board.mode, 'processes')
        board.handle('back')
        self.assertEqual(board.mode, 'checks')
        self._replace_census('dbus', 'nginx', 'docker')
        screen.refresh()
        self.assertNotIn('database', _names(screen))
        self.assertEqual(screen.rows[screen.selected]['name'], _names(screen)[0])
        self.assertFalse(screen.opened)
        screen.handle('enter')
        self.assertTrue(screen.opened)
        screen.close_detail()

    def test_find_filters_hundreds_of_rows_without_another_read(self):
        store = ProcessesStore(_config(self.root))
        try:
            facts = [
                ProcessFact(index + 1, index + 1, f'proc-{index:03d}', '/bin/p', 1, 1, 1.0, 1, None, None, False)
                for index in range(300)]
            facts.append(ProcessFact(900, 900, 'daemon-tools', '/bin/daemon-tools', 1, 1, 1.0, 1, None, None, False))
            facts.append(ProcessFact(901, 901, 'Daemon-Tools', '/bin/Daemon-Tools', 1, 1, 1.0, 1, None, None, False))
            store.publish_census(10, 10, 'ok', facts)
        finally:
            store.close()
        screen = ProcessesScreen(self.root / 'processes.sqlite3')
        screen.refresh()
        self.assertGreaterEqual(len(_names(screen)), 300)
        with patch('watch_dog.processes.screen.open_reader') as screen_open, \
                patch('watch_dog.processes.reader.open_reader') as reader_open:
            screen.handle('find')
            screen.handle(('text', 'd'))
            screen.handle(('text', 'a'))
            screen.handle('backspace')
            screen_open.assert_not_called()
            reader_open.assert_not_called()
        self.assertEqual(_names(screen), ['daemon-tools', 'Daemon-Tools'])
        screen.handle(('text', 'a'))
        self.assertEqual(_names(screen), ['daemon-tools', 'Daemon-Tools'])

    def test_find_keeps_the_caret_inside_a_narrow_field(self):
        path = self._search_db()
        journal = self.root / 'journal.sqlite3'
        config = Config('demo', journal, 300, 600, (CheckSpec('web', 'http', True, 5, None, 'web', {}),))
        board = Board(config, processes_path=path)
        board.refresh()
        board.handle('processes')
        board.processes.handle('find')
        for char in 'dab':
            board.processes.handle(('text', char))
        board.processes.handle('left')
        board.processes.handle('delete')
        self.assertEqual(board.processes.draft, 'da')
        board.processes.handle('home')
        board.processes.handle(('text', 'x'))
        board.processes.handle('end')
        board.processes.handle(('text', 'z'))
        self.assertEqual(board.processes.draft, 'xdaz')
        board.processes.draft = 'daemon-tools-extra'
        board.processes.caret = 8
        wide = board.lines(24, 80)
        self.assertEqual(wide[-1], 'Find: daemon-tools-extra')
        self.assertEqual(board.caret, (len(wide) - 1, len('Find: ') + 8))
        narrow = board.lines(12, 16)
        self.assertEqual(board.processes.draft, 'daemon-tools-extra')
        self.assertEqual(board.processes.caret, 8)
        self.assertLessEqual(display_width(narrow[-1]), 15)
        y, x = board.caret
        self.assertEqual(y, len(narrow) - 1)
        self.assertLess(x, 16)
        self.assertGreaterEqual(x, len('Find: '))
        self.assertEqual(narrow[-1][x], 'o')
        board.processes.caret = len(board.processes.draft)
        squeezed = board.lines(8, 12)
        self.assertEqual(board.processes.draft, 'daemon-tools-extra')
        self.assertLess(board.caret[1], 12)
        self.assertLessEqual(display_width(squeezed[-1]), 11)
        self.assertIn(board.processes.draft[-1], squeezed[-1])

    def test_find_allows_exact_fill_with_cursor_in_reserved_column(self):
        screen = ProcessesScreen(None)
        screen.draft = 'f' + 'x' * 72
        screen.caret = len(screen.draft)
        self.assertEqual(screen._find_hint(79), 'Find: ' + screen.draft)
        self.assertEqual(screen.find_column, 79)
        screen.caret -= 1
        self.assertEqual(screen._find_hint(79), 'Find: ' + screen.draft)
        self.assertEqual(screen.find_column, 78)

    def test_find_reads_wide_characters_and_leaves_special_keys_as_controls(self):
        path = self._search_db()
        self._replace_census('Обработчик', 'Почта')
        screen = ProcessesScreen(path)
        screen.refresh()
        screen.handle('find')
        curses = _find_curses()
        # U+0103 has the numeric value of KEY_UP. U+00E0 is also a Windows scan prefix.
        events = iter(['о', 'Б', 'р', 'ă', 'à', curses.KEY_LEFT, '\x7f', '\r'])

        class WideWindow(_KeyWindow):
            def get_wch(self):
                try:
                    return next(events)
                except StopIteration:
                    raise curses.error('timeout')

        terminal = CursesScreen(WideWindow([]), curses)
        for _ in range(3):
            screen.handle(terminal.get_key(0, 'find'))
        self.assertEqual(screen.draft, 'оБр')
        self.assertEqual(_names(screen), ['Обработчик'])
        for expected in [('text', 'ă'), ('text', 'à'), 'left', 'backspace', 'enter', None]:
            self.assertEqual(terminal.get_key(0, 'find'), expected)

    def test_find_keys_reach_the_query_through_visual(self):
        path = self._search_db()
        journal = self.root / 'journal.sqlite3'
        config = Config('demo', journal, 300, 600, (CheckSpec('web', 'http', True, 5, None, 'web', {}),))
        reads = []
        from watch_dog.processes import screen as screen_module
        screen_open = screen_module.open_reader

        def count_screen(target):
            reads.append('screen')
            return screen_open(target)

        def count_reader(target):
            reads.append('reader')
            return open_reader(target)

        curses = _find_curses()
        raw = [ord('p'), ord('F'), ord('q'), ord('m'), ord('p'), ord('f'), 'idle', 27, ord('q')]
        relay = _RelayScreen(raw, curses, on_idle=lambda: self._add_group('delta'), counter=lambda: len(reads))
        with patch('watch_dog.processes.screen.open_reader', count_screen), \
                patch('watch_dog.processes.reader.open_reader', count_reader):
            self.assertEqual(run_visual(config, relay, processes_path=path, refresh=60), 0)
        find_line = 'Find: qmpf'
        found = next(index for index, frame in enumerate(relay.frames) if any(line == find_line for line in frame))
        self.assertIsNotNone(relay.carets[found])
        y, x = relay.carets[found]
        self.assertEqual(relay.frames[found][y][x - 1], 'f')
        self.assertTrue(any(line == find_line for line in relay.frames[found + 1]))
        restored = relay.frames[relay.keys.index('back') + 1]
        self.assertIn('nginx', '\n'.join(restored))
        self.assertFalse(any(line.startswith('Find:') for line in restored))
        typed = [count for key, count in zip(relay.keys, relay.reads) if isinstance(key, tuple)]
        self.assertEqual(typed, [typed[0]] * 4)
        idle_at = relay.keys.index(None)
        self.assertEqual(relay.modes[idle_at], 'find')
        self.assertGreater(relay.reads[idle_at + 1], relay.reads[idle_at])
        self.assertTrue(any(line == find_line for line in relay.frames[idle_at + 1]))

    def _search_db(self):
        store = ProcessesStore(_config(self.root))
        try:
            daemon = ProcessFact(10, 1, 'daemon-tools', '/bin/daemon-tools', 1, 1, 1.0, 10, 1, 1, True)
            draft = GroupDraft(
                'daemon-tools', 'group:host-a:daemon-tools:root:10:1', 'daemon-tools',
                1, 10, (process_identity('host-a', daemon),), False)
            store.publish_tracked(
                60, 60, 'ok', 'ok', (daemon,), (draft,), ('daemon-tools',), ('daemon-tools',), False, 60)
            store.publish_census(600, 600, 'ok', (
                ProcessFact(1, 1, 'database', '/bin/database', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(2, 2, 'dbus', '/bin/dbus', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(3, 3, 'docker', '/bin/docker', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(5, 5, 'my-daemon', '/bin/my-daemon', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(6, 6, 'Daemon-Tools', '/bin/Daemon-Tools', 1, 1, 1.0, 1, None, None, False),
                ProcessFact(7, 7, 'nginx', '/bin/nginx', 1, 1, 1.0, 1, None, None, False),
            ))
            started = '2026-11-23T01:00:00.000000000Z'
            store.publish_docker(30, 30, DockerPoll('ok', (
                ContainerObservation('c1', 'web', started, True, 1.0, 4096, 10, 10, None, None),
                ContainerObservation('c2', 'docker-proxy', started, True, 1.0, 4096, 10, 10, None, None),
            ), None, True), 30)
        finally:
            store.close()
        return self.root / 'processes.sqlite3'

    def _add_group(self, name):
        store = ProcessesStore(_config(self.root))
        try:
            fact = ProcessFact(40, 40, name, '/bin/' + name, 1, 1, 1.0, 10, None, None, False)
            draft = GroupDraft(
                name, f'group:host-a:{name}:root:40:40', name, 40, 40,
                (process_identity('host-a', fact),), True)
            store.publish_tracked(
                180, 180, 'ok', 'ok', (fact,), (draft,), (name,), ('daemon-tools', name), False, 60)
        finally:
            store.close()

    def _replace_census(self, *names):
        store = ProcessesStore(_config(self.root))
        try:
            facts = tuple(
                ProcessFact(index + 1, index + 1, name, '/bin/' + name, 1, 1, 1.0, 1, None, None, False)
                for index, name in enumerate(names))
            store.publish_census(900, 900, 'ok', facts)
        finally:
            store.close()

    def test_subscription_list_updates_without_a_census_snapshot(self):
        folder = self.root if hasattr(self, 'root') else None
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name)
        path = folder / 'watch-dog-processes.toml'
        path.write_text('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[census]
mode = "subscriber"
[docker]
enabled = false
''', encoding='utf-8')
        from watch_dog.processes.presence import reconcile
        from watch_dog.processes.sources import ProcessList
        store = ProcessesStore(load_processes_config(path, platform='linux'))
        self.addCleanup(store.close)
        first, second = ProcessFact(3, 30, 'alpha'), ProcessFact(4, 40, 'beta')
        opened = reconcile((), ProcessList('ok', (first, second), True), (), 10)
        store.publish_presence(10, opened.changes, state='ok', heartbeat=True)
        screen = ProcessesScreen(store.config.storage.path)
        screen.refresh()
        self.assertEqual(_names(screen), ['alpha', 'beta'])
        self.assertIn('census', _headers(screen))
        self.assertNotIn('census  partial', _headers(screen))
        closed = reconcile((first, second), ProcessList('ok', (second,), True), (), 20)
        store.publish_presence(20, closed.changes, state='partial', detail='event_loss', heartbeat=True)
        screen.refresh()
        self.assertEqual(_names(screen), ['beta'])
        self.assertIn('census  partial', _headers(screen))

    def _type(self, screen, text):
        screen.handle('find')
        for char in text:
            screen.handle(('text', char))


def _names(screen):
    return [row['name'] for row in screen.rows if not row['header']]


def _headers(screen):
    return [row['line'] for row in screen.rows if row['header']]


def items_text(screen):
    _header, items, _scroll, _hint = screen.view(24, 160, 'demo')
    return [str(line) for line in items]


class _RelayScreen:
    def __init__(self, raw, curses, on_idle=None, counter=None):
        self.inner = CursesScreen(_KeyWindow(raw), curses)
        self.frames = []
        self.carets = []
        self.modes = []
        self.keys = []
        self.reads = []
        self.on_idle = on_idle
        self.counter = counter or (lambda: 0)
        self.rows = 24
        self.cols = 120

    def size(self):
        return self.rows, self.cols

    def draw(self, lines, caret=None):
        self.frames.append([str(line) for line in lines])
        self.carets.append(caret)

    def get_key(self, timeout, mode=None):
        self.modes.append(mode)
        self.reads.append(self.counter())
        pending = self.inner.window.pending
        if pending and pending[0] == 'idle':
            pending.pop(0)
            self.keys.append(None)
            if self.on_idle is not None:
                hook = self.on_idle
                self.on_idle = None
                hook()
            return None
        # A lone Esc waits for a sequence. Hide the following key until that wait ends.
        if pending and pending[0] == 27:
            rest = pending[1:]
            del pending[1:]
            key = self.inner.get_key(timeout, mode)
            pending.extend(rest)
            self.keys.append(key)
            return key
        key = self.inner.get_key(timeout, mode)
        self.keys.append(key)
        return key

    def close(self):
        self.inner.close()


class _KeyWindow:
    def __init__(self, pending):
        self.pending = list(pending)

    def timeout(self, _ms):
        return None

    def getch(self):
        if not self.pending:
            return -1
        return self.pending.pop(0)

    def keypad(self, _on):
        return None


def _find_curses():
    class Curses:
        KEY_UP = 259
        KEY_DOWN = 258
        KEY_LEFT = 260
        KEY_RIGHT = 261
        KEY_ENTER = 343
        KEY_BACKSPACE = 263
        KEY_PPAGE = 339
        KEY_NPAGE = 338
        KEY_RESIZE = 410
        KEY_A2 = 450
        KEY_C2 = 456
        KEY_B1 = 452
        KEY_B3 = 454
        KEY_A3 = 451
        KEY_C3 = 457
        KEY_HOME = 262
        KEY_END = 360
        KEY_DC = 330
        error = Exception

        def curs_set(self, _value):
            return 0

        def has_colors(self):
            return False

    return Curses()


def _yellow(line):
    return _colored(line, 'yellow')


def _colored(line, color):
    return [line[start:end] for start, end, color_name in getattr(line, 'spans', ()) if color_name == color]


if __name__ == '__main__':
    unittest.main()
