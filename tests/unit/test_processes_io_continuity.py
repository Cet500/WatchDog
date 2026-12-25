"""PE: continuity of Processes cgroup io.stat collection.

Synthetic fixtures only. SysfsCgroupIo reads a temporary cgroup tree; the
runner and store persist status and per-device deltas. Unavailability, a
damaged line, or a rewound clock is not stored as zero and is not absence.
"""
from pathlib import Path
import tempfile
import unittest

from watch_dog.processes.cgroup_io import (
    CgroupIoReading, DeviceCounters, SysfsCgroupIo, collect_cgroup_io, parse_io_stat,
)
from watch_dog.processes.config import RuleSpec, load_processes_config
from watch_dog.processes.reader import read_cgroup_io, read_cgroup_io_status, read_latest
from watch_dog.processes.runner import _tracked, slot_to_sample
from watch_dog.processes.sources import (
    GroupDraft, ProcessFact, ProcessList, ServiceReport, plan_tracked, process_identity,
)
from watch_dog.processes.storage import ProcessesStore

INVOCATION = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
CORE_INVOCATION = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
APP_KEY = 'group:host-a:app:systemd:app.service:' + INVOCATION
CORE_KEY = 'group:host-a:core:systemd:core.service:' + CORE_INVOCATION
APP_PATH = '/system.slice/app.service'
CORE_PATH = '/system.slice/core.service'
APP_IO = '8:0 rbytes=10 wbytes=20 rios=1 wios=2\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n'


def fact(pid, started, unit='app.service', cgroup='0::/system.slice/app.service', name='app'):
    return ProcessFact(pid, started, name, '/usr/bin/' + name, 1, 1, 1.0, 10, 4, 8, True, cgroup, unit)

def draft_for(member, key=APP_KEY, rule='app'):
    return GroupDraft(rule, key, member.unit or rule, 1, member.pid, (process_identity('host-a', member),), True)

def reading(inode, wbytes, extra=None, state='ok', detail=None, rbytes=10):
    devices = ()
    if state == 'ok':
        devices = (DeviceCounters('8:0', rbytes, wbytes, 1, 2),) + ((extra,) if extra else ())
    return CgroupIoReading(APP_KEY, 'group', state, detail, inode, APP_PATH, devices)

def collect(source, member, control_groups=None, service_state='ok'):
    return collect_cgroup_io(
        (draft_for(member),), (member,), host_id='host-a', platform='linux', enabled=True,
        control_groups=control_groups or {'app.service': APP_PATH}, source=source,
        service_state=service_state)[0]

class Quiet:
    def line(self, message):
        return None

class Host:
    def __init__(self, listed):
        self.listed = listed
    def list_processes(self, timeout):
        return self.listed

class Services:
    def __init__(self, report):
        self.report = report
    def lookup(self, units, timeout):
        return self.report

def running_report(core=False):
    starts, pids, groups = {'app.service': (INVOCATION, 1)}, {'app.service': 5}, {'app.service': APP_PATH}
    if core:
        starts['core.service'] = (CORE_INVOCATION, 1)
        pids['core.service'] = 6
        groups['core.service'] = CORE_PATH
    return ServiceReport('ok', starts, None, pids, groups)

def open_store(root, extra_core=False):
    root.mkdir(parents=True, exist_ok=True)
    extra = '\n[[rules]]\nid = "core"\nsystemd_unit = "core.service"\n' if extra_core else ''
    path = root / 'watch-dog-processes.toml'
    path.write_text(
        'project_id = "demo"\nhost_id = "host-a"\n[storage]\npath = "processes.sqlite3"\n'
        '[tracked]\ninterval_seconds = 60\n[docker]\nenabled = false\n[cgroup_io]\nenabled = true\n'
        '[[rules]]\nid = "app"\nsystemd_unit = "app.service"\n' + extra, encoding='utf-8')
    return ProcessesStore(load_processes_config(path, platform='linux'))

def publish(store, slot, now, member, item):
    return store.publish_tracked(
        slot, now, 'ok', 'ok', (member,), (draft_for(member),), ('app',), ('app',), False, 60,
        cgroup_io=(item,))

def write_sysfs(root, text=APP_IO):
    (root / 'cgroup.controllers').write_text('cpu io memory\n', encoding='utf-8')
    unit = root / 'system.slice' / 'app.service'
    unit.mkdir(parents=True)
    (unit / 'io.stat').write_text(text, encoding='utf-8')
    return unit

def io_rows(store, slot=None):
    rows = read_cgroup_io(store.config.storage.path)
    return [row for row in rows if slot is None or row['slot_start'] == slot]

def status_map(store):
    return {row['slot_start']: row for row in read_cgroup_io_status(store.config.storage.path)}

def counter(store, device='8:0'):
    return store.conn.execute(
        'SELECT inode, wbytes, wbytes_at FROM cgroup_io_counters WHERE device=?', (device,)).fetchone()


class RealSysfsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.unit = write_sysfs(self.root)
        self.store = open_store(self.root / 'db')
        self.addCleanup(self.store.close)
        self.source = SysfsCgroupIo(self.root)
        self.member = fact(5, 10)
        self.host = Host(ProcessList('ok', (self.member,), True))

    def poll(self, slot, now):
        _tracked(self.store.config, self.host, Services(running_report()), self.store, slot, now,
                 self.store.config.tracked, Quiet(), None, self.source)

    def test_reopening_keeps_the_confirmed_device_baseline(self):
        self.poll(60, 100)
        self.store.close()
        self.store = open_store(self.root / 'db')
        self.addCleanup(self.store.close)
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=28 rios=1 wios=3\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n',
            encoding='utf-8')
        self.poll(120, 160)
        rows = {row['device']: row for row in io_rows(self.store, 120)}
        self.assertEqual((rows['8:0']['wbytes'], rows['8:0']['wbytes_state']), (8, 'ok'))
        self.assertEqual((rows['8:0']['wbytes_from'], rows['8:0']['wbytes_to']), (100, 160))
        self.assertEqual(rows['8:1']['wbytes'], 0)

    def test_runner_reads_sysfs_and_stores_separate_device_deltas(self):
        status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual((status, detail, {item.device for item in devices}), ('ok', None, {'8:0', '8:1'}))
        self.assertIsNotNone(inode)
        self.poll(60, 100)
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=28 rios=1 wios=3\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n', encoding='utf-8')
        self.poll(120, 160)
        rows = {row['device']: row for row in io_rows(self.store, 120)}
        self.assertEqual((rows['8:0']['wbytes'], rows['8:0']['wbytes_state'], rows['8:1']['wbytes']), (8, 'ok', 0))
        self.assertEqual((rows['8:0']['wbytes_from'], rows['8:0']['wbytes_to']), (100, 160))
        self.assertEqual(status_map(self.store)[120]['inode'], inode)
        sample = self.store.conn.execute("SELECT write_bytes FROM samples WHERE subject_kind='group'").fetchall()[-1]
        self.assertNotEqual(sample['write_bytes'], rows['8:0']['wbytes'])

    def test_damaged_io_stat_is_source_error_and_keeps_the_baseline(self):
        self.poll(60, 100)
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=28 rios=1 wios=3\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n', encoding='utf-8')
        self.poll(120, 160)
        (self.unit / 'io.stat').write_text('8:0 rbytes=10 wbytes=\n', encoding='utf-8')
        self.poll(180, 220)
        kept = counter(self.store)
        self.assertEqual((kept['wbytes'], kept['wbytes_at']), (28, 160))
        self.assertEqual(io_rows(self.store, 180), [])
        self.assertEqual((status_map(self.store)[180]['state'], status_map(self.store)[180]['detail']),
                         ('source_error', 'io_stat_invalid'))
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=40 rios=1 wios=4\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n', encoding='utf-8')
        self.poll(240, 280)
        later = {row['device']: row for row in io_rows(self.store, 240)}
        self.assertEqual((later['8:0']['wbytes'], later['8:0']['wbytes_from'], later['8:0']['wbytes_to']), (12, 160, 280))

    def test_missing_io_stat_is_unavailable_while_empty_success_writes_no_devices(self):
        self.poll(60, 100)
        (self.unit / 'io.stat').unlink()
        self.assertEqual(self.source.read(APP_PATH)[:2], ('unavailable', 'io_stat_missing'))
        self.poll(120, 160)
        self.assertEqual((status_map(self.store)[120]['detail'], io_rows(self.store, 120)), ('io_stat_missing', []))
        (self.unit / 'io.stat').write_text('\n', encoding='utf-8')
        self.assertEqual(self.source.read(APP_PATH)[0], 'ok')
        self.poll(180, 220)
        self.assertEqual((status_map(self.store)[180]['state'], io_rows(self.store, 180)), ('ok', []))
        kept = counter(self.store)
        self.assertEqual((kept['wbytes'], kept['wbytes_at']), (20, 100))
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=29 rios=1 wios=3\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n', encoding='utf-8')
        self.poll(240, 280)
        later = {row['device']: row for row in io_rows(self.store, 240)}
        self.assertEqual((later['8:0']['wbytes'], later['8:0']['wbytes_from'], later['8:0']['wbytes_to']), (9, 100, 280))

    def test_missing_wbytes_is_unavailable_and_explicit_zero_is_measured(self):
        parsed, detail = parse_io_stat('8:0 rbytes=10 rios=1 wios=2\n')
        self.assertEqual((detail, parsed[0].wbytes), (None, None))
        for slot, now, text in (
                (60, 100, '8:0 rbytes=10 rios=1 wios=2\n'),
                (120, 160, '8:0 rbytes=10 wbytes=20 rios=1 wios=2\n'),
                (180, 220, '8:0 rbytes=12 rios=2 wios=2\n')):
            (self.unit / 'io.stat').write_text(text, encoding='utf-8')
            publish(self.store, slot, now, self.member, collect(self.source, self.member))
        skipped = io_rows(self.store, 180)[0]
        self.assertEqual((skipped['rbytes'], skipped['rbytes_state'], skipped['wbytes_state'], skipped['wbytes']),
                         (2, 'ok', 'unavailable', None))
        kept = counter(self.store)
        self.assertEqual((kept['wbytes'], kept['wbytes_at']), (20, 160))
        (self.unit / 'io.stat').write_text('8:0 rbytes=12 wbytes=20 rios=2 wios=2\n', encoding='utf-8')
        publish(self.store, 240, 280, self.member, collect(self.source, self.member))
        zero = io_rows(self.store, 240)[0]
        self.assertEqual((zero['wbytes'], zero['wbytes_state'], zero['wbytes_from'], zero['wbytes_to']), (0, 'ok', 160, 280))


class ClockGapAndInvalidTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.unit = write_sysfs(self.root)
        self.store = open_store(self.root / 'db')
        self.addCleanup(self.store.close)
        self.member = fact(5, 10)
        self.source = SysfsCgroupIo(self.root)

    def test_rewound_and_equal_clock_keep_baseline_then_resume_without_overlap(self):
        publish(self.store, 60, 100, self.member, reading(7, 20))
        publish(self.store, 120, 160, self.member, reading(7, 28))
        publish(self.store, 180, 90, self.member, reading(7, 40))
        publish(self.store, 240, 160, self.member, reading(7, 41))
        kept = counter(self.store)
        self.assertEqual((kept['wbytes'], kept['wbytes_at']), (28, 160))
        rows = {row['slot_start']: row for row in io_rows(self.store)}
        self.assertEqual((rows[180]['wbytes_state'], rows[180]['wbytes'], rows[240]['wbytes_state']), ('gap', None, 'gap'))
        publish(self.store, 300, 220, self.member, reading(7, 48))
        later = {row['slot_start']: row for row in io_rows(self.store)}
        self.assertEqual((later[300]['wbytes'], later[300]['wbytes_from'], later[300]['wbytes_to']), (20, 160, 220))
        self.assertGreaterEqual(later[300]['wbytes_from'], later[120]['wbytes_to'])
        self.assertIsNone(slot_to_sample(90, 60, 120))

    def test_rewound_clock_does_not_advance_a_lagging_device_or_open_a_new_inode(self):
        publish(self.store, 60, 100, self.member, reading(7, 20, DeviceCounters('8:1', 1, 4, 1, 1)))
        publish(self.store, 120, 160, self.member, reading(7, 28))
        publish(self.store, 180, 120, self.member, reading(99, 40, DeviceCounters('8:1', 1, 9, 1, 2)))
        kept = {row['device']: (row['inode'], row['wbytes'], row['wbytes_at'])
                for row in self.store.conn.execute('SELECT device, inode, wbytes, wbytes_at FROM cgroup_io_counters')}
        self.assertEqual(kept, {'8:0': (7, 28, 160), '8:1': (7, 4, 100)})
        self.assertEqual({row['device']: row['wbytes_state'] for row in io_rows(self.store, 180)},
                         {'8:0': 'gap', '8:1': 'gap'})
        publish(self.store, 240, 220, self.member, reading(7, 48, DeviceCounters('8:1', 1, 11, 1, 2)))
        later = {row['device']: row for row in io_rows(self.store, 240)}
        self.assertEqual((later['8:0']['wbytes'], later['8:0']['wbytes_from'], later['8:1']['wbytes'],
                          later['8:1']['wbytes_from']), (20, 160, 7, 100))

    def test_forward_jump_reset_and_inode_change_keep_gap_distinct_from_zero(self):
        publish(self.store, 60, 100, self.member, reading(7, 20, DeviceCounters('8:1', 1, 4, 1, 1)))
        publish(self.store, 120, 160, self.member, reading(7, 28, DeviceCounters('8:1', 1, 4, 1, 1)))
        publish(self.store, 960, 1000, self.member, reading(7, 3, DeviceCounters('8:1', 1, 9, 1, 2)))
        jumped = {row['device']: row for row in io_rows(self.store, 960)}
        self.assertEqual((jumped['8:0']['wbytes_state'], jumped['8:0']['wbytes']), ('gap', None))
        self.assertEqual((jumped['8:1']['wbytes'], jumped['8:1']['wbytes_from'], jumped['8:1']['wbytes_to']), (5, 160, 1000))
        publish(self.store, 1020, 1060, self.member, reading(42, 11))
        moved = io_rows(self.store, 1020)
        self.assertEqual((len(moved), moved[0]['wbytes_state'], moved[0]['wbytes']), (1, 'gap', None))
        self.assertEqual(self.store.conn.execute(
            "SELECT COUNT(*) AS n FROM cgroup_io_counters WHERE device='8:1'").fetchone()['n'], 0)

    def test_duplicate_overflow_undecodable_and_unsafe_path_are_rejected(self):
        parsed, reason = parse_io_stat('8:0 rbytes=1 wbytes=1 rios=1 wios=1\n08:00 rbytes=2 wbytes=2 rios=2 wios=2\n')
        self.assertEqual((parsed, reason), (None, 'io_stat_duplicate_device'))
        huge, overflow = parse_io_stat('8:0 rbytes=9223372036854775808 wbytes=1 rios=1 wios=1\n')
        self.assertEqual((huge, overflow), (None, 'io_stat_invalid'))
        self.assertEqual(self.source.read('/system.slice/../etc')[1], 'cgroup_path_invalid')
        (self.unit / 'io.stat').write_bytes(b'8:0 rbytes=10 wbytes=20 rios=1 wios=2\n\xff\xfe')
        status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual((status, detail, devices), ('source_error', 'io_stat_invalid', ()))
        self.assertIsNotNone(inode)
        seen = []

        class Recorder:
            def read(self, control_group):
                seen.append(control_group)
                return 'ok', None, 7, (DeviceCounters('8:0', 10, 20, 1, 2),)

        rejected = collect(Recorder(), self.member, {'app.service': '/system.slice/../etc'})
        self.assertEqual((rejected.detail, seen), ('cgroup_unconfirmed', []))
        (self.root / 'cgroup.controllers').write_bytes(b'\xff\xfe')
        self.assertEqual(self.source.read(APP_PATH)[0], 'unavailable')


class UnavailabilityIsNotAbsenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        write_sysfs(self.root)
        core = self.root / 'system.slice' / 'core.service'
        core.mkdir(parents=True)
        (core / 'io.stat').write_text('8:0 rbytes=3 wbytes=9 rios=1 wios=1\n', encoding='utf-8')

    def test_partial_lookup_keeps_unseen_unit_running_and_does_not_read_its_path(self):
        store = open_store(self.root / 'partial', extra_core=True)
        self.addCleanup(store.close)
        app, core = fact(5, 10), fact(6, 11, 'core.service', '0::/system.slice/core.service', 'core')
        host, source = Host(ProcessList('ok', (app, core), True)), SysfsCgroupIo(self.root)
        _tracked(store.config, host, Services(running_report(True)), store, 60, 100,
                 store.config.tracked, Quiet(), None, source)
        partial = ServiceReport('partial', {'app.service': (INVOCATION, 1)}, 'service_lookup_failed',
                                {'app.service': 5}, {'app.service': APP_PATH})
        (self.root / 'system.slice' / 'app.service' / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=33 rios=1 wios=3\n8:1 rbytes=1 wbytes=4 rios=1 wios=1\n', encoding='utf-8')
        _tracked(store.config, host, Services(partial), store, 120, 160, store.config.tracked, Quiet(), None, source)
        latest = {row['name']: row for row in read_latest(store.config.storage.path) if row['subject_kind'] == 'group'}
        self.assertEqual((latest['app.service']['runtime_state'], latest['core.service']['runtime_state'],
                          latest['core.service']['identity_key']), ('running', 'running', CORE_KEY))
        status = {(row['slot_start'], row['name']): row['state'] for row in read_cgroup_io_status(store.config.storage.path)}
        self.assertEqual(status[(120, 'app.service')], 'ok')
        self.assertNotIn((120, 'core.service'), status)
        self.assertEqual({row['device']: row['wbytes'] for row in io_rows(store, 120)
                          if row['name'] == 'app.service'}['8:0'], 13)

    def test_unavailable_lookup_does_not_close_the_unit_or_read_a_leftover_path(self):
        member = fact(5, 10)
        groups, closed = plan_tracked(
            (RuleSpec('app', True, 'app.service', None),), (member,), {'app.service': (INVOCATION, 800)},
            platform='linux', host_id='host-a', process_state='ok', service_state='unavailable',
            cgroup_complete=True, track_engine=False)
        self.assertEqual((groups, closed), ((), ()))
        seen = []

        class Recorder:
            def read(self, control_group):
                seen.append(control_group)
                return 'ok', None, 7, (DeviceCounters('8:0', 10, 20, 1, 2),)

        leftover = collect(Recorder(), member, service_state='unavailable')
        self.assertEqual((leftover.detail, seen), ('cgroup_unconfirmed', []))
        store = open_store(self.root / 'down')
        self.addCleanup(store.close)
        publish(store, 60, 100, member, reading(7, 20))
        store.publish_tracked(120, 160, 'ok', 'partial', (member,), (), (), ('app',), False, 60, cgroup_io=())
        latest = [row for row in read_latest(store.config.storage.path) if row['name'] == 'app.service']
        self.assertEqual((latest[0]['runtime_state'], counter(store)['wbytes']), ('running', 20))
        self.assertEqual([row['slot_start'] for row in read_cgroup_io_status(store.config.storage.path)], [60])

    def test_permission_denied_and_unavailable_process_list_are_not_zero_or_absence(self):
        store = open_store(self.root / 'denied')
        self.addCleanup(store.close)
        member = fact(5, 10)
        publish(store, 60, 100, member, reading(7, 20))

        class Denied:
            def read(self, control_group):
                return 'permission_denied', None, 11, ()

        publish(store, 120, 160, member, collect(Denied(), member))
        self.assertEqual((status_map(store)[120]['state'], io_rows(store, 120)), ('permission_denied', []))
        store.publish_tracked(180, 220, 'unavailable', 'unavailable', (), (), (), ('app',), False, 60,
                              cgroup_io=(reading(7, 80),))
        self.assertEqual([row['slot_start'] for row in read_cgroup_io_status(store.config.storage.path)], [60, 120])
        latest = [row for row in read_latest(store.config.storage.path) if row['name'] == 'app.service']
        self.assertEqual(latest[0]['runtime_state'], 'running')
        publish(store, 240, 280, member, reading(7, 29))
        rows = {row['slot_start']: row for row in io_rows(store)}
        self.assertEqual((rows[240]['wbytes'], rows[240]['wbytes_from'], rows[240]['wbytes_to']), (9, 100, 280))

    def test_stopped_unit_is_confirmed_absence_and_does_not_collect_leftover_io(self):
        store = open_store(self.root / 'stop')
        self.addCleanup(store.close)
        source = SysfsCgroupIo(self.root)
        _tracked(store.config, Host(ProcessList('ok', (fact(5, 10),), True)), Services(running_report()),
                 store, 60, 100, store.config.tracked, Quiet(), None, source)
        _tracked(store.config, Host(ProcessList('ok', (), True)),
                 Services(ServiceReport('ok', {'app.service': None}, None, {}, {})),
                 store, 120, 160, store.config.tracked, Quiet(), None, source)
        latest = [row for row in read_latest(store.config.storage.path) if row['name'] == 'app.service']
        self.assertEqual((latest[0]['runtime_state'],
                          [row['slot_start'] for row in read_cgroup_io_status(store.config.storage.path)]),
                         ('absent', [60]))
        self.assertEqual(source.read('/system.slice/missing.service'),
                         ('unavailable', 'cgroup_missing', None, ()))
