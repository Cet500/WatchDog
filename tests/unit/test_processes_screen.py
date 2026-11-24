"""The processes screen reads the public views and does not write them."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from watch_dog.config import CheckSpec, Config
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import ContainerObservation, DockerPoll
from watch_dog.processes.reader import open_reader
from watch_dog.processes.screen import ProcessesScreen, _metric_table, _sample_table
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore
from watch_dog.visual import Board, run_visual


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

    def draw(self, lines):
        self.frames.append(list(lines))

    def get_key(self, _timeout):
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


def _yellow(line):
    return _colored(line, 'yellow')


def _colored(line, color):
    return [line[start:end] for start, end, color_name in getattr(line, 'spans', ()) if color_name == color]


if __name__ == '__main__':
    unittest.main()
