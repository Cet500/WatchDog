"""Narrow-width UI: data age, raw/cgroup, missing warnings, unknown is not 0."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from watch_dog.config_editor.document import EditSession
from watch_dog.config_editor.model import EditorModel
from watch_dog.config_editor.view import overview_rows, section_rows, value_style
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.screen import MetricsScreen, _age_text, value_text
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.processes.cgroup_io import CgroupIoReading, DeviceCounters
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.screen import ProcessesScreen, _measure
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore
from watch_dog.visual import content_width, display_width, paint
ROOT = Path(__file__).resolve().parents[2]
BASE, FRESH, STALE = 1_800_000_000, datetime.fromtimestamp(1_800_000_010, timezone.utc), datetime.fromtimestamp(1_800_000_080, timezone.utc)
QUIET = ''.join(f'[{n}]\nenabled = false\n' for n in (
    'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'smart', 'pressure'))

def shown(lines):
    return '\n'.join(str(line) for line in lines)

def painted(screen, rows, cols):
    header, items, scroll, hint = screen.view(rows, cols, 'demo')
    return paint(header, items, scroll, hint, rows, cols)

def open_group(screen):
    while 'group' not in str(screen.rows[screen.selected].get('line', '')):
        screen.handle('down')
    screen.handle('enter')

class NarrowUiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.n = Path(tmp.name), 0

    def uniq(self, name):
        self.n += 1
        return self.root / f'{self.n}-{name}'

    def metrics_db(self, cpu_value, cpu_reason=None, memory=True):
        toml = self.uniq('metrics.toml')
        db = toml.with_suffix('.sqlite3')
        toml.write_text(f'[storage]\npath = "{db.name}"\n[cpu]\ninterval_seconds = 5\n[memory]\ninterval_seconds = 5\n' + QUIET, encoding='utf-8')
        store = MetricsStore(load_metrics_config(toml))
        try:
            store.commit_poll('cpu', BASE, 5, BASE + 8, (Observation('cpu.utilization', cpu_value, cpu_reason),))
            if memory:
                store.commit_poll('memory', BASE, 5, BASE + 8, (
                    Observation('memory.used', None, 'missing'), Observation('memory.available', None, 'missing')))
        finally:
            store.close()
        return db

    def processes_db(self, last_disk=True, last_rbytes=20):
        toml = self.uniq('processes.toml')
        db = toml.with_suffix('.sqlite3')
        toml.write_text(
            f'project_id="demo"\nhost_id="host-a"\n[storage]\npath="{db.name}"\n[docker]\nenabled=false\n'
            '[cgroup_io]\nenabled=true\n[[rules]]\nid="app"\nsystemd_unit="app.service"\n', encoding='utf-8')
        config = load_processes_config(toml, platform='linux')
        key = 'group:host-a:app:systemd:app.service:inv1'
        with ProcessesStore(config) as store:
            for i, (slot, observed, rbytes, disk) in enumerate(((60, 61, 0, True), (120, 123, 20, True), (180, 181, last_rbytes, last_disk))):
                proc = ProcessFact(10, 1, 'app', '/bin/app', 1, 1, 1.0 + i, 4096, 50 + 10 * i, 10, disk)
                draft = GroupDraft('app', key, 'app.service', 1, 10, (process_identity('host-a', proc),), True)
                reading = CgroupIoReading(key, 'group', 'ok', None, 7, '/system.slice/app.service', (DeviceCounters('8:0', rbytes, 4 * i, i, i),))
                store.publish_tracked(slot, observed, 'ok', 'ok', (proc,), (draft,), ('app',), ('app',), False, 60, cgroup_io=(reading,))
        return db

    def editor(self, module, name, text):
        path = self.uniq(name)
        path.write_text(text, encoding='utf-8')
        return EditSession.open(module, path)

    def test_metrics_age_and_missing_stay_visible_or_clip(self):
        self.assertEqual((value_text(None, 'percent', 'missing'), value_text(0, 'percent'), _age_text(None)), ('missing', '0%', ''))
        screen = MetricsScreen(self.metrics_db(12.5))
        screen.refresh(STALE)
        wide = shown(painted(screen, 24, 80))
        self.assertIn('stale', wide); self.assertIn('1m 12s', wide); self.assertIn('12.5%', wide); self.assertIn('missing', wide)
        self.assertNotIn('CPU total  0%', wide)
        narrow = painted(screen, 12, 28)
        self.assertTrue(all(display_width(line) <= content_width(28) for line in narrow))
        self.assertIn('stale', shown(narrow))
        screen.refresh(FRESH)
        self.assertNotIn('stale', shown(painted(screen, 24, 80)))
        zero = MetricsScreen(self.metrics_db(0, memory=False)); zero.refresh(FRESH)
        self.assertIn('0%', shown(painted(zero, 24, 40)))
        missing = MetricsScreen(self.metrics_db(None, 'missing', memory=False)); missing.refresh(FRESH)
        miss = shown(painted(missing, 24, 40))
        self.assertIn('missing', miss); self.assertNotIn('0%', miss)

    def test_processes_raw_cgroup_and_gap_are_not_zero(self):
        self.assertEqual((_measure(None, 'unavailable', 'bytes'), _measure(None, 'gap', 'bytes'), _measure(None, None, 'bytes'), _measure(0, 'ok', 'bytes')),
                         ('unavailable', 'gap', '-', '0 B'))
        screen = ProcessesScreen(self.processes_db())
        screen.refresh(datetime.fromtimestamp(190, timezone.utc))
        listing = shown(painted(screen, 24, 80))
        self.assertIn('cpu', listing); self.assertIn('read', listing)
        open_group(screen)
        labels = [item['label'] for item in screen._charts]
        self.assertEqual(labels[:2], ['cpu', 'mem'])
        self.assertTrue({'read', 'cgroup 8:0 read', 'cgroup 8:0 write'} <= set(labels))
        wide = shown(painted(screen, 24, 90))
        self.assertIn('cgroup 8:0 read', wide); self.assertIn('cgroup 8:0 write', wide)
        screen.metric = 'cgroup 8:0 read'
        narrow = painted(screen, 16, 28)
        self.assertTrue(all(display_width(line) <= content_width(28) for line in narrow))
        self.assertIn('cgroup', shown(narrow))
        gap = ProcessesScreen(self.processes_db(last_rbytes=1))
        gap.refresh(datetime.fromtimestamp(190, timezone.utc)); open_group(gap); gap.metric = 'cgroup 8:0 read'
        detail = shown(painted(gap, 24, 90))
        self.assertIn('gap', detail); self.assertNotRegex(detail, r'cgroup 8:0 read\s+0 B')
        lost = ProcessesScreen(self.processes_db(last_disk=False, last_rbytes=30))
        lost.refresh(datetime.fromtimestamp(190, timezone.utc))
        lost_text = shown(painted(lost, 24, 120))
        self.assertIn('unavailable', lost_text); self.assertNotRegex(lost_text, r'read 0 B')

    def test_editor_missing_and_cgroup_rows_clip_without_zero(self):
        self.assertEqual(value_style('log_path', '(not set)'), 'missing')
        core = self.editor('core', 'watch-dog.toml', 'project_id="demo"\njournal_path="j.sqlite3"\ninterval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=10\n')
        labels = [row.label for row in overview_rows(core)]
        self.assertIn('log_path  (not set)', labels); self.assertNotIn('log_path  0', labels)
        self.assertIn('(not set)', shown(EditorModel(core).lines(24, 80)))
        narrow = EditorModel(core).lines(24, 24)
        self.assertTrue(all(len(str(line)) <= 24 for line in narrow))
        self.assertTrue('(not set)' in shown(narrow) or 'log_path' in shown(narrow))
        proc = self.editor('processes', 'watch-dog-processes.toml', 'project_id="demo"\nhost_id="host-a"\n[storage]\npath="p.sqlite3"\n')
        self.assertIn('Cgroup I/O  off (default)', [row.label for row in overview_rows(proc)])
        linux = (ROOT / 'examples' / 'watch-dog-self-linux.toml').read_text(encoding='utf-8').replace('../data/watch-dog-self-linux.sqlite3', 'p.sqlite3')
        for unit, exe in (('watch-dog.service', 'watch-dog.exe'), ('watch-dog-metrics.service', 'metrics.exe'), ('watch-dog-processes.service', 'processes.exe')):
            linux = linux.replace(f'systemd_unit = "{unit}"', f'systemd_unit = "{unit}"\nexecutable = "{(ROOT / exe).resolve().as_posix()}"')
        enabled = self.editor('processes', 'linux-processes.toml', linux)
        self.assertIn('cgroup_io', [row.label for row in overview_rows(enabled)])
        self.assertTrue(any(row.label.startswith('enabled') for row in section_rows(enabled, ('cgroup_io',))))
        clipped = EditorModel(proc).lines(24, 22)
        self.assertTrue(all(len(str(line)) <= 22 for line in clipped))
        self.assertIn('Cgroup', shown(clipped)); self.assertIn('off', shown(clipped)); self.assertNotIn('cgroup_io  0', shown(clipped))
        short = EditorModel(proc)
        for _ in range(24):
            short.handle('down')
        short_lines = short.lines(12, 22)
        self.assertTrue(all(len(str(line)) <= 22 for line in short_lines))
        self.assertTrue('Cgroup' in shown(short_lines) or 'off' in shown(short_lines), shown(short_lines))
