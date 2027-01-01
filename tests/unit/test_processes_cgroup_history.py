"""Cgroup history on the processes screen keeps whole slots inside the row cap."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from watch_dog.processes.cgroup_io import CgroupIoReading, DeviceCounters
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.screen import (
    HISTORY_PAGE, HISTORY_PAGES, ProcessesScreen, _aligned_cgroup_rows, _cgroup_history,
)
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore


KEY = 'group:host-a:app:systemd:app.service:inv1'


def _worker(cpu, read_bytes):
    return ProcessFact(10, 1, 'worker', '/bin/worker', 1, 1, cpu, 30, read_bytes, 10, True)


def _config(folder):
    path = folder / 'watch-dog-processes.toml'
    path.write_text('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[docker]
enabled = false
[cgroup_io]
enabled = true
[[rules]]
id = "app"
systemd_unit = "app.service"
''', encoding='utf-8')
    return load_processes_config(path, platform='linux')


def _open_group(screen):
    screen.refresh(datetime.fromtimestamp(400, timezone.utc))
    for _ in screen.rows:
        if screen.rows[screen.selected]['kind'] == 'group':
            break
        screen.handle('down')
    screen.handle('enter')
    return screen


def _chart_map(screen):
    charts = {}
    labels = [item['label'] for item in screen._charts]
    for _ in labels:
        chosen = screen._chosen()
        charts[chosen['label']] = chosen
        screen.handle('down')
    return charts


def _cgroup_write_rows(header):
    return [
        str(line) for line in header
        if 'cgroup ' in str(line) and ' write' in str(line) and 'bytes per interval' not in str(line)
    ]


class CgroupSlotTailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = _config(self.root)

    def _publish(self, polls):
        draft = GroupDraft('app', KEY, 'app.service', 1, 10, (process_identity('host-a', _worker(1.0, 50)),), True)
        with ProcessesStore(self.config) as store:
            for index, devices in enumerate(polls):
                proc = _worker(1.0 + index, 50 + index)
                reading = CgroupIoReading(
                    KEY, 'group', 'ok', None, 7, '/system.slice/app.service', devices)
                store.publish_tracked(
                    (index + 1) * 60, (index + 1) * 60 + 1, 'ok', 'ok', (proc,), (draft,),
                    ('app',), ('app',), False, 60, cgroup_io=(reading,))
        return self.config.storage.path

    def test_history_page_stays_two_hundred_slots(self):
        self.assertEqual(HISTORY_PAGE, 200)
        self.assertEqual(HISTORY_PAGE * HISTORY_PAGES, 1000)

    def test_split_slot_does_not_give_disks_different_peaks(self):
        path = self._publish((
            (DeviceCounters('8:0', 0, 0, 0, 0), DeviceCounters('8:16', 0, 0, 0, 0),
             DeviceCounters('259:0', 0, 0, 0, 0)),
            (DeviceCounters('8:0', 10, 20, 1, 1), DeviceCounters('8:16', 10, 9000, 1, 1),
             DeviceCounters('259:0', 10, 30, 1, 1)),
            (DeviceCounters('8:0', 20, 21, 2, 2), DeviceCounters('8:16', 20, 9001, 2, 2),
             DeviceCounters('259:0', 20, 31, 2, 2)),
        ))
        screen = _open_group(ProcessesScreen(path))
        with patch('watch_dog.processes.screen.HISTORY_PAGE', 2), \
                patch('watch_dog.processes.screen.HISTORY_PAGES', 2):
            screen.refresh(datetime.fromtimestamp(400, timezone.utc))
            charts = _chart_map(screen)
            writes = {
                label: max(window['max'] for window in chart['windows'])
                for label, chart in charts.items() if label.endswith(' write') and label.startswith('cgroup ')
            }
            self.assertEqual(set(writes), {
                'cgroup 8:0 write', 'cgroup 8:16 write', 'cgroup 259:0 write'})
            self.assertEqual(set(writes.values()), {1})
            self.assertTrue(screen.clipped)
            self.assertFalse(screen.cgroup_overflow)
            header = screen.view(40, 160, 'demo')[0]
            text = '\n'.join(str(line) for line in header)
            self.assertIn('older history clipped', text)
            write_rows = _cgroup_write_rows(header)
            self.assertEqual(len(write_rows), 3)
            for line in write_rows:
                self.assertTrue(line.rstrip().endswith('1 B'), line)
            self.assertNotIn('8.8 KB', '\n'.join(str(line) for line in header))
            starts = {
                label: tuple(window['bucket_start'] for window in chart['windows'])
                for label, chart in charts.items() if label.startswith('cgroup ')
            }
            self.assertEqual(len(set(starts.values())), 1)

    def test_incomplete_group_keeps_a_real_missing_device(self):
        path = self._publish((
            (DeviceCounters('8:0', 0, 0, 0, 0), DeviceCounters('8:16', 0, 0, 0, 0)),
            (DeviceCounters('8:0', 5, 50, 1, 1), DeviceCounters('8:16', 5, 70, 1, 1)),
            (DeviceCounters('8:0', 8, 53, 2, 2),),
        ))
        screen = _open_group(ProcessesScreen(path))
        charts = _chart_map(screen)
        self.assertEqual([window['max'] for window in charts['cgroup 8:0 write']['windows']], [50, 3])
        self.assertEqual([window['max'] for window in charts['cgroup 8:16 write']['windows']], [70])
        self.assertFalse(screen.clipped)
        header = '\n'.join(str(line) for line in screen.view(40, 160, 'demo')[0])
        self.assertNotIn('older history clipped', header)
        self.assertNotIn('cgroup slot wider than history limit', header)

    def test_one_slot_wider_than_the_row_cap_is_not_drawn(self):
        path = self._publish((
            (DeviceCounters('8:0', 0, 0, 0, 0), DeviceCounters('8:16', 0, 0, 0, 0),
             DeviceCounters('259:0', 0, 0, 0, 0)),
            (DeviceCounters('8:0', 4, 40, 1, 1), DeviceCounters('8:16', 4, 50, 1, 1),
             DeviceCounters('259:0', 4, 60, 1, 1)),
        ))
        screen = _open_group(ProcessesScreen(path))
        with patch('watch_dog.processes.screen.HISTORY_PAGE', 1), \
                patch('watch_dog.processes.screen.HISTORY_PAGES', 2):
            screen.refresh(datetime.fromtimestamp(400, timezone.utc))
            self.assertTrue(screen.cgroup_overflow)
            self.assertTrue(screen.clipped)
            self.assertTrue(all(not item['label'].startswith('cgroup ') for item in screen._charts))
            self.assertTrue(any(item['label'] == 'cpu' for item in screen._charts))
            header = '\n'.join(str(line) for line in screen.view(40, 160, 'demo')[0])
            self.assertIn('older history clipped', header)
            self.assertIn('cgroup slot wider than history limit', header)
            self.assertNotIn('cgroup 8:0', header)

    def test_aligned_tail_and_row_budget_stay_bounded(self):
        rows = [
            {'slot_start': 180, 'device': '8:16'},
            {'slot_start': 180, 'device': '8:0'},
            {'slot_start': 120, 'device': '8:16'},
            {'slot_start': 120, 'device': '8:0'},
            {'slot_start': 120, 'device': '8:16'},
        ]
        kept, clipped, overflow = _aligned_cgroup_rows(rows, 3)
        self.assertEqual([row['slot_start'] for row in kept], [180, 180])
        self.assertTrue(clipped)
        self.assertFalse(overflow)
        wide = [{'slot_start': 60, 'device': f'8:{index}'} for index in range(5)]
        kept, clipped, overflow = _aligned_cgroup_rows(wide, 4)
        self.assertEqual(kept, [])
        self.assertTrue(clipped)
        self.assertTrue(overflow)
        path = self._publish((
            (DeviceCounters('8:0', 0, 0, 0, 0), DeviceCounters('8:16', 0, 0, 0, 0)),
            (DeviceCounters('8:0', 1, 1, 1, 1), DeviceCounters('8:16', 1, 2, 1, 1)),
        ))
        screen = ProcessesScreen(path)
        screen.refresh()
        subject = next(row['subject_id'] for row in screen.rows if row.get('kind') == 'group')
        fetched = _cgroup_history(path, 'group', subject, 2)
        self.assertEqual(len(fetched), 3)
        self.assertEqual(
            [(row['slot_start'], row['device']) for row in fetched],
            sorted(((row['slot_start'], row['device']) for row in fetched), reverse=True))

    def test_many_device_rows_keep_the_selected_metric_on_screen(self):
        devices = tuple(DeviceCounters(f'8:{index}', 0, 0, 0, 0) for index in range(12))
        later = tuple(DeviceCounters(f'8:{index}', 3, 4 + index, 1, 1) for index in range(12))
        path = self._publish((devices, later))
        screen = _open_group(ProcessesScreen(path))
        labels = [item['label'] for item in screen._charts if item['label'].startswith('cgroup ')]
        self.assertEqual(len(labels), 24)
        for _ in screen._charts:
            if screen.metric == labels[-1]:
                break
            screen.handle('down')
        self.assertEqual(screen.metric, labels[-1])
        header = screen.view(16, 80, 'demo')[0]
        selected = [str(line) for line in header if str(line).startswith('> ')]
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0].startswith(f'> {labels[-1]}'))
        self.assertLessEqual(len(header), 16)


if __name__ == '__main__':
    unittest.main()
