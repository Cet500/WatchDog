"""Metrics SQLITE_FULL and sqlite write faults: keep confirmed history.

Temporary SQLite files only. SQLITE_FULL comes from PRAGMA max_page_count.
READONLY comes from PRAGMA query_only. CORRUPT and IOERR are synthetic
exceptions raised before a write. These checks do not fill a host disk and
do not claim survival of a physical power cut.

The collector currently lets sqlite3.Error leave run_metrics. The CLI maps
that to exit 3. Catching every sqlite3.Error inside the poll commit would
hide CORRUPT, READONLY and IOERR and would skip a systemd restart.
"""
from datetime import datetime, timezone
from io import StringIO
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest
from watch_dog.metrics.runner import run_metrics
from watch_dog.metrics.screen import MetricsScreen
from watch_dog.metrics.sources import HostReading, Observation, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

_NOW = datetime.fromtimestamp(1_800_000_100, timezone.utc)
_START = 1_800_000_000
_RESET_PAGES = 1073741823
_GROW = 80
_FILL_STEPS = 400
_INSERT_STEPS = 80
_OFF = '''
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[disk]
enabled = false
[swap_activity]
enabled = false
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
[pressure]
enabled = false
'''
_CPU = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[cpu]
interval_seconds = 10
''' + _OFF
_CPU_MEMORY = _CPU.replace('[memory]\nenabled = false\n', '[memory]\ninterval_seconds = 10\n')
_DISK = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[cpu]
enabled = false
[disk]
enabled = true
interval_seconds = 10
''' + _OFF.replace('[disk]\nenabled = false\n', '')
_VOLUMES = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[cpu]
enabled = false
[volumes]
enabled = true
interval_seconds = 10
''' + _OFF.replace('[volumes]\nenabled = false\n', '')
_SMART = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[cpu]
enabled = false
[smart]
enabled = true
interval_seconds = 10
''' + _OFF.replace('[smart]\nenabled = false\n', '')
_CPU_ROLLUP = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 10
''' + _OFF


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, message):
        self.lines.append(message)


class _Clock:
    def __init__(self, stop, start=_START, step=10, stop_after=1):
        self.stop = stop
        self.now = float(start)
        self.mono = 0.0
        self.step = step
        self.sleeps = 0
        self.stop_after = stop_after

    def wall(self):
        return self.now

    def monotonic(self):
        return self.mono

    def sleep(self, seconds, stop):
        self.sleeps += 1
        self.now += self.step
        self.mono += self.step
        if self.sleeps >= self.stop_after:
            stop.set()
            self.stop.set()


class _CpuHost:
    def read(self):
        return HostReading(12.5, True, None, 1000, 400, None, 100, 10, None)


class _IdleExtended:
    def bind_clock(self, clock):
        return None

    def read(self, group, config, at):
        return ()


class _DiskExtended(_IdleExtended):
    def read(self, group, config, at):
        if group == 'disk':
            return (Observation('disk.in_flight', 2.0, None, 'disk:sda', 'sda'),)
        return ()


class _SmartExtended(_IdleExtended):
    def read(self, group, config, at):
        if group == 'smart':
            return (Observation('smart.passed', 1.0, None, 'host', 'smartctl'),)
        return ()

    def read_smart(self):
        observations = self.read('smart', None, 0)

        class _Poll:
            pass

        poll = _Poll()
        poll.observations = observations
        poll.targets = frozenset({'host'})
        return poll


class _FaultStore:
    """Delegate a MetricsStore and raise one synthetic sqlite error on write."""

    def __init__(self, store, error):
        self._store = store
        self._error = error

    def __getattr__(self, name):
        return getattr(self._store, name)

    def __enter__(self):
        self._store.__enter__()
        return self

    def __exit__(self, *args):
        return self._store.__exit__(*args)

    def commit_poll(self, *args, **kwargs):
        raise self._error

    def commit_polls(self, polls):
        raise self._error


class _BoundaryStore:
    """Record sqlite errors from the real store, then re-raise the same exception."""

    def __init__(self, store):
        self._store = store
        self.sqlite_errors = []

    def __getattr__(self, name):
        return getattr(self._store, name)

    def commit_poll(self, *args, **kwargs):
        try:
            return self._store.commit_poll(*args, **kwargs)
        except sqlite3.Error as exc:
            self.sqlite_errors.append(exc)
            raise

    def commit_polls(self, polls):
        try:
            return self._store.commit_polls(polls)
        except sqlite3.Error as exc:
            self.sqlite_errors.append(exc)
            raise


def _windows(rows):
    return [
        (row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
         float(row['value_min']), float(row['value_max']), float(row['value_sum']),
         int(row['sample_count']))
        for row in rows]


def _latest_value(path, metric, target_id='host'):
    rows = [row for row in read_latest(path) if row['metric'] == metric and row['target_id'] == target_id]
    return None if not rows else (rows[0]['observed_at'], rows[0]['value'], rows[0]['state'])


def _sqlite_error(cls, code, message):
    exc = cls(message)
    try:
        exc.sqlite_errorcode = code
        exc.sqlite_errorname = {
            sqlite3.SQLITE_CORRUPT: 'SQLITE_CORRUPT',
            sqlite3.SQLITE_READONLY: 'SQLITE_READONLY',
            sqlite3.SQLITE_IOERR: 'SQLITE_IOERR',
            sqlite3.SQLITE_FULL: 'SQLITE_FULL',
        }.get(code, 'SQLITE_ERROR')
    except (AttributeError, TypeError):
        pass
    return exc


def _volume_census():
    volume = VolumeInfo('vol-a', 'vol-a', ('/mnt/a',), 4096, None, True)
    return VolumeCensus(True, None, (volume,))


class FullStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def metrics_config(self, body, db_name):
        path = self.root / f'{Path(db_name).stem}-metrics.toml'
        path.write_text(body.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open_metrics(self, db_name, body=_CPU, layout='classic'):
        store = MetricsStore(self.metrics_config(body, db_name), layout=layout)
        self.addCleanup(store.close)
        return store

    def integrity(self, conn):
        conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
        self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')

    def cap_pages(self, conn):
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        pages = int(conn.execute('PRAGMA page_count').fetchone()[0])
        self.assertEqual(int(conn.execute(f'PRAGMA max_page_count={pages}').fetchone()[0]), pages)
        return pages

    def snapshot(self, store, group='cpu'):
        path = store.config.storage.path
        metric = {
            'cpu': 'cpu.utilization',
            'memory': 'memory.used',
            'disk': 'disk.in_flight',
            'volumes': 'volume.available',
            'smart': 'smart.passed',
        }[group]
        target = {'disk': 'disk:sda', 'volumes': 'vol-a'}.get(group, 'host')
        history = []
        if metric == 'cpu.utilization':
            history = read_history(path, metric, target_id=target, limit=500)
        return (
            _windows(store.windows()),
            store.cursor(group),
            _latest_value(path, metric, target),
            history,
        )

    def assert_kept(self, store, kept, group='cpu'):
        self.assertEqual(self.snapshot(store, group), kept)
        self.assertFalse(store.conn.in_transaction)
        self.assertEqual(store._tx_depth, 0)

    def grow_pages(self, store, metric='cpu.utilization'):
        for step in range(_INSERT_STEPS):
            base = step * _GROW
            rows = [
                (metric, f't{base + index}', _START, 10, 1.0, float(index + 1), float(index + 1), 1)
                for index in range(_GROW)]
            kept = _windows(store.windows())
            try:
                store.insert_windows(rows)
            except sqlite3.Error as exc:
                self.assertEqual(getattr(exc, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
                self.assertEqual(_windows(store.windows()), kept)
                self.assertFalse(store.conn.in_transaction)
                return
        self.fail('PRAGMA max_page_count did not raise SQLITE_FULL while growing windows')

    def fill_poll(self, store, group, interval, observation, slot):
        for _ in range(_FILL_STEPS):
            kept = self.snapshot(store, group)
            try:
                store.commit_poll(group, slot, interval, slot, (observation,))
            except sqlite3.Error as exc:
                self.assertEqual(getattr(exc, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
                self.assert_kept(store, kept, group)
                return slot
            slot += interval
        self.fail('PRAGMA max_page_count did not raise SQLITE_FULL on commit_poll')

    def prepare_full(self, store, group, interval, observation, slot):
        store.commit_poll(group, slot, interval, slot, (observation,))
        self.cap_pages(store.conn)
        metric = observation.metric
        self.grow_pages(store, metric if metric != 'cpu.utilization' else 'cpu.utilization')
        return self.fill_poll(store, group, interval, observation, slot + interval)

    def reopen(self, cfg, layout='classic'):
        store = MetricsStore(cfg, layout=layout)
        self.addCleanup(store.close)
        return store

    def run_cpu(self, store, start, log=None, extended=None, volumes=None):
        stop = threading.Event()
        run_metrics(
            store.config, stop, host=_CpuHost(),
            volumes=volumes or (lambda include: VolumeCensus(True, None, ())),
            clock=_Clock(stop, start=start), store=store, log=log or _Log(),
            extended=extended or _IdleExtended(), combine_fast=True,
            rollup_pause=lambda: None)

    def test_store_full_keeps_cursor_windows_latest_after_reopen(self):
        store = self.open_metrics('store-full.sqlite3')
        observation = Observation('cpu.utilization', 4.5, None)
        failed = self.prepare_full(store, 'cpu', 10, observation, _START)
        path, cfg = store.config.storage.path, store.config
        kept = self.snapshot(store)
        self.assertEqual(store.cursor('cpu'), failed - 10)
        self.integrity(store.conn)
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(self.snapshot(again), kept)
        self.assertEqual(again.cursor('cpu'), failed - 10)
        self.integrity(again.conn)
        latest = _latest_value(path, 'cpu.utilization')
        self.assertEqual(latest[1], 4.5)
        again.conn.execute(f'PRAGMA max_page_count={_RESET_PAGES}')
        again.commit_poll('cpu', failed, 10, failed, (Observation('cpu.utilization', 7.0, None),))
        self.assertEqual(again.cursor('cpu'), failed)
        self.assertEqual(_latest_value(path, 'cpu.utilization')[1], 7.0)

    def test_compact_full_reopen_keeps_confirmed_windows(self):
        store = self.open_metrics('compact-full.sqlite3', layout='compact')
        observation = Observation('cpu.utilization', 4.5, None)
        failed = self.prepare_full(store, 'cpu', 10, observation, _START)
        cfg = store.config
        kept = self.snapshot(store)
        store.close()
        again = self.reopen(cfg, layout='compact')
        self.assertEqual(self.snapshot(again), kept)
        self.assertEqual(again.cursor('cpu'), failed - 10)
        self.integrity(again.conn)

    def test_cpu_memory_full_keeps_both_cursors_after_reopen(self):
        store = self.open_metrics('pair-full.sqlite3', body=_CPU_MEMORY)
        store.commit_polls((
            ('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),), {}),
            ('memory', _START, 10, _START, (Observation('memory.used', 11.0, None),), {})))
        self.cap_pages(store.conn)
        self.grow_pages(store)
        failed = None
        slot = _START + 10
        for _ in range(_FILL_STEPS):
            kept_windows = _windows(store.windows())
            before = (store.cursor('cpu'), store.cursor('memory'))
            try:
                store.commit_polls((
                    ('cpu', slot, 10, slot, (Observation('cpu.utilization', 9.0, None),), {}),
                    ('memory', slot, 10, slot, (Observation('memory.used', 12.0, None),), {})))
            except sqlite3.Error as exc:
                self.assertEqual(getattr(exc, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
                self.assertEqual((store.cursor('cpu'), store.cursor('memory')), before)
                self.assertEqual(_windows(store.windows()), kept_windows)
                self.assertFalse(store.conn.in_transaction)
                failed = slot
                break
            slot += 10
        self.assertIsNotNone(failed)
        cfg = store.config
        store.close()
        again = self.reopen(cfg)
        self.assertEqual((again.cursor('cpu'), again.cursor('memory')), (failed - 10, failed - 10))
        self.integrity(again.conn)

    def test_run_metrics_cpu_full_raises_and_keeps_last_sample(self):
        store = self.open_metrics('cpu-run-full.sqlite3')
        observation = Observation('cpu.utilization', 9.0, None)
        failed = self.prepare_full(store, 'cpu', 10, observation, _START)
        path = store.config.storage.path
        kept = self.snapshot(store)
        log = _Log()
        with self.assertRaises(sqlite3.Error) as raised:
            self.run_cpu(store, failed)
        self.assertEqual(getattr(raised.exception, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
        self.assert_kept(store, kept)
        self.assertEqual(store.cursor('cpu'), failed - 10)
        self.assertEqual(_latest_value(path, 'cpu.utilization')[1], 9.0)
        self.assertNotIn('cpu sample was not stored', log.lines)
        self.integrity(store.conn)
        screen = MetricsScreen(path)
        screen.refresh(_NOW)
        self.assertEqual(screen.state, 'ready')
        shown = '\n'.join(screen.view(24, 80, 'demo')[0] + screen.view(24, 80, 'demo')[1])
        self.assertIn('9%', shown)
        self.assertNotIn('12.5%', shown)
        self.assertNotIn('Metrics unavailable.', shown)
        self.assertNotIn('SQLITE_FULL', shown)

    def test_cpu_full_reopen_after_close_then_retry(self):
        store = self.open_metrics('cpu-reopen-full.sqlite3')
        observation = Observation('cpu.utilization', 9.0, None)
        failed = self.prepare_full(store, 'cpu', 10, observation, _START)
        path, cfg = store.config.storage.path, store.config
        kept = self.snapshot(store)
        with self.assertRaises(sqlite3.Error):
            self.run_cpu(store, failed)
        self.assert_kept(store, kept)
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(self.snapshot(again), kept)
        self.integrity(again.conn)
        self.assertEqual(read_history(path, 'cpu.utilization', target_id='host', limit=500), kept[3])
        again.conn.execute(f'PRAGMA max_page_count={_RESET_PAGES}')
        again.commit_poll('cpu', failed, 10, failed, (Observation('cpu.utilization', 12.5, None),))
        self.assertEqual(again.cursor('cpu'), failed)
        self.assertEqual(_latest_value(path, 'cpu.utilization')[1], 12.5)

    def test_main_cpu_full_returns_3_and_reopen_keeps_history(self):
        from watch_dog.metrics.__main__ import main

        cfg = self.metrics_config(_CPU, 'cli-full.sqlite3')
        store = MetricsStore(cfg, layout='classic')
        observation = Observation('cpu.utilization', 9.0, None)
        failed = self.prepare_full(store, 'cpu', 10, observation, _START)
        pages = int(store.conn.execute('PRAGMA max_page_count').fetchone()[0])
        path = cfg.storage.path
        kept_latest = read_latest(path)
        kept_history = read_history(path, 'cpu.utilization', target_id='host', limit=500)
        kept_cursor = store.cursor('cpu')
        store.close()

        opened = []

        def factory(config):
            item = MetricsStore(config)
            item.conn.execute(f'PRAGMA max_page_count={pages}')
            opened.append(item)
            return item

        clock = _Clock(threading.Event(), start=failed)
        err = StringIO()
        with patch('watch_dog.metrics.__main__.require_psutil'), \
                patch('watch_dog.metrics.__main__.MetricsStore', side_effect=factory), \
                patch('watch_dog.metrics.__main__.PsutilHost', _CpuHost), \
                patch('watch_dog.metrics.__main__.read_volumes', lambda include: VolumeCensus(True, None, ())), \
                patch('watch_dog.metrics.__main__.SystemClock', return_value=clock), \
                patch('watch_dog.metrics.__main__.signal.signal'), \
                patch('sys.stderr', err):
            code = main(['run', '--config', str(cfg.path)])
        self.assertEqual(code, 3)
        text = err.getvalue()
        self.assertIn('storage error: metrics database unavailable or another writer is active', text)
        self.assertNotIn('SQLITE_FULL', text)
        self.assertNotIn('database or disk is full', text)
        self.assertTrue(opened)
        again = self.reopen(cfg)
        self.assertEqual(again.cursor('cpu'), kept_cursor)
        self.assertEqual(read_latest(path), kept_latest)
        self.assertEqual(read_history(path, 'cpu.utilization', target_id='host', limit=500), kept_history)
        self.integrity(again.conn)
        screen = MetricsScreen(path)
        screen.refresh(_NOW)
        self.assertEqual(screen.state, 'ready')

    def test_disk_full_on_main_thread_raises_and_keeps_cursor(self):
        store = self.open_metrics('disk-full.sqlite3', body=_DISK)
        observation = Observation('disk.in_flight', 1.0, None, 'disk:sda', 'sda')
        failed = self.prepare_full(store, 'disk', 10, observation, _START)
        kept = self.snapshot(store, 'disk')
        log = _Log()
        with self.assertRaises(sqlite3.Error) as raised:
            self.run_cpu(store, failed, log=log, extended=_DiskExtended())
        self.assertEqual(getattr(raised.exception, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
        self.assert_kept(store, kept, 'disk')
        self.assertEqual(store.cursor('disk'), failed - 10)
        self.assertNotIn('disk sample was not stored', log.lines)
        cfg = store.config
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(again.cursor('disk'), failed - 10)
        self.integrity(again.conn)

    def test_volumes_full_on_background_thread_does_not_stop_collector(self):
        store = self.open_metrics('volumes-full.sqlite3', body=_VOLUMES)
        observation = Observation('volume.available', 1.0, None, 'vol-a', 'vol-a')
        failed = self.prepare_full(store, 'volumes', 10, observation, _START)
        kept = self.snapshot(store, 'volumes')
        log = _Log()
        errors = []
        previous = threading.excepthook
        boundary = _BoundaryStore(store)

        def capture(args):
            errors.append(args.exc_value)

        threading.excepthook = capture
        try:
            self.run_cpu(
                boundary, failed, log=log,
                volumes=lambda include: _volume_census())
        finally:
            threading.excepthook = previous
        self.assert_kept(store, kept, 'volumes')
        self.assertEqual(store.cursor('volumes'), failed - 10)
        self.assertEqual(errors, [])
        self.assertEqual(len(boundary.sqlite_errors), 1)
        raised = boundary.sqlite_errors[0]
        self.assertIsInstance(raised, sqlite3.Error)
        self.assertEqual(getattr(raised, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
        self.assertEqual(log.lines.count('watch-dog-metrics: volume sample was not stored'), 1)
        self.assertNotIn('SQLITE_FULL', '\n'.join(log.lines))
        cfg = store.config
        path = cfg.storage.path
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(again.cursor('volumes'), failed - 10)
        self.assertEqual(_latest_value(path, 'volume.available', 'vol-a')[1], 1.0)
        self.integrity(again.conn)
        screen = MetricsScreen(path)
        screen.refresh(_NOW)
        self.assertEqual(screen.state, 'ready')
        again.conn.execute(f'PRAGMA max_page_count={_RESET_PAGES}')
        recovered = []
        previous = threading.excepthook

        def capture_recovered(args):
            recovered.append(args.exc_value)

        threading.excepthook = capture_recovered
        retry_log = _Log()
        try:
            self.run_cpu(
                again, failed, log=retry_log,
                volumes=lambda include: _volume_census())
        finally:
            threading.excepthook = previous
        self.assertEqual(recovered, [])
        self.assertEqual(again.cursor('volumes'), failed)
        self.assertEqual(_latest_value(path, 'volume.available', 'vol-a')[1], 1.0)
        self.assertEqual(_latest_value(path, 'volume.free', 'vol-a')[1], 4096.0)
        self.assertEqual(retry_log.lines.count('watch-dog-metrics: volume sample was not stored'), 0)
        self.integrity(again.conn)

    def test_smart_full_on_background_thread_keeps_confirmed_row(self):
        store = self.open_metrics('smart-full.sqlite3', body=_SMART)
        observation = Observation('smart.passed', 1.0, None, 'host', 'smartctl')
        failed = self.prepare_full(store, 'smart', 10, observation, _START)
        kept = self.snapshot(store, 'smart')
        log = _Log()
        errors = []
        previous = threading.excepthook
        boundary = _BoundaryStore(store)

        def capture(args):
            errors.append(args.exc_value)

        threading.excepthook = capture
        try:
            self.run_cpu(boundary, failed, log=log, extended=_SmartExtended())
        finally:
            threading.excepthook = previous
        self.assert_kept(store, kept, 'smart')
        self.assertEqual(store.cursor('smart'), failed - 10)
        self.assertEqual(errors, [])
        self.assertEqual(len(boundary.sqlite_errors), 1)
        raised = boundary.sqlite_errors[0]
        self.assertIsInstance(raised, sqlite3.Error)
        self.assertEqual(getattr(raised, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
        self.assertEqual(log.lines.count('watch-dog-metrics: smart sample was not stored'), 1)
        self.assertNotIn('SQLITE_FULL', '\n'.join(log.lines))
        cfg = store.config
        path = cfg.storage.path
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(again.cursor('smart'), failed - 10)
        self.assertEqual(_latest_value(path, 'smart.passed')[1], 1.0)
        self.integrity(again.conn)
        again.conn.execute(f'PRAGMA max_page_count={_RESET_PAGES}')
        recovered = []
        previous = threading.excepthook

        def capture_recovered(args):
            recovered.append(args.exc_value)

        threading.excepthook = capture_recovered
        retry_log = _Log()
        try:
            self.run_cpu(again, failed, log=retry_log, extended=_SmartExtended())
        finally:
            threading.excepthook = previous
        self.assertEqual(recovered, [])
        self.assertEqual(again.cursor('smart'), failed)
        self.assertEqual(_latest_value(path, 'smart.passed')[1], 1.0)
        self.assertEqual(retry_log.lines.count('watch-dog-metrics: smart sample was not stored'), 0)
        self.integrity(again.conn)

    def test_rollup_full_is_logged_and_keeps_child_windows(self):
        store = self.open_metrics('rollup-full.sqlite3', body=_CPU_ROLLUP)
        store.commit_poll('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),))
        store.commit_poll('cpu', _START + 10, 10, _START + 10, (Observation('cpu.utilization', 6.0, None),))
        self.cap_pages(store.conn)
        self.grow_pages(store)
        observation = Observation('cpu.utilization', 9.0, None)
        failed = self.fill_poll(store, 'cpu', 10, observation, _START + 20)
        kept_windows = _windows(store.windows())
        children = [row for row in store.windows() if row['bucket_seconds'] == 10]
        self.assertTrue(children)
        log = _Log()
        stop = threading.Event()
        run_metrics(
            store.config, stop, host=_CpuHost(),
            volumes=lambda include: VolumeCensus(True, None, ()),
            clock=_Clock(stop, start=failed - 10), store=store, log=log,
            extended=_IdleExtended(), combine_fast=True, rollup_pause=lambda: None)
        self.assertIn('watch-dog-metrics: rollup failed', log.lines)
        self.assertEqual(_windows(store.windows()), kept_windows)
        self.assertEqual(store.cursor('cpu'), failed - 10)
        self.assertFalse(any(row['bucket_seconds'] == 20 for row in store.windows()))
        cfg = store.config
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(_windows(again.windows()), kept_windows)
        self.integrity(again.conn)

    def test_metrics_storage_error_is_logged_and_collector_continues(self):
        store = self.open_metrics('storage-error.sqlite3')
        store.commit_poll('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),))
        path = store.config.storage.path
        kept = self.snapshot(store)
        log = _Log()

        class _RejectStore(_FaultStore):
            def commit_poll(self, *args, **kwargs):
                raise MetricsStorageError('slot is not aligned to the collection period')

            def commit_polls(self, polls):
                raise MetricsStorageError('slot is not aligned to the collection period')

        self.run_cpu(_RejectStore(store, None), _START + 10, log=log)
        self.assert_kept(store, kept)
        self.assertIn('watch-dog-metrics: cpu sample was not stored', log.lines)
        self.assertEqual(_latest_value(path, 'cpu.utilization')[1], 4.5)

    def test_query_only_readonly_raises_from_collector_and_keeps_history(self):
        store = self.open_metrics('readonly.sqlite3')
        store.commit_poll('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),))
        path, cfg = store.config.storage.path, store.config
        kept = self.snapshot(store)
        store.conn.execute('PRAGMA query_only=ON')
        with self.assertRaises(sqlite3.Error) as raised:
            self.run_cpu(store, _START + 10)
        code = getattr(raised.exception, 'sqlite_errorcode', None)
        if code is not None:
            self.assertEqual(code, sqlite3.SQLITE_READONLY)
        store.conn.execute('PRAGMA query_only=OFF')
        self.assert_kept(store, kept)
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(self.snapshot(again), kept)
        self.integrity(again.conn)
        self.assertEqual(_latest_value(path, 'cpu.utilization')[1], 4.5)

    def test_synthetic_corrupt_propagates_without_changing_history(self):
        store = self.open_metrics('corrupt.sqlite3')
        store.commit_poll('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),))
        cfg = store.config
        kept = self.snapshot(store)
        error = _sqlite_error(sqlite3.DatabaseError, sqlite3.SQLITE_CORRUPT, 'database disk image is malformed')
        log = _Log()
        with self.assertRaises(sqlite3.DatabaseError):
            self.run_cpu(_FaultStore(store, error), _START + 10, log=log)
        self.assert_kept(store, kept)
        self.assertNotIn('cpu sample was not stored', log.lines)
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(self.snapshot(again), kept)
        self.integrity(again.conn)

    def test_synthetic_ioerr_propagates_without_changing_history(self):
        store = self.open_metrics('ioerr.sqlite3')
        store.commit_poll('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),))
        cfg = store.config
        kept = self.snapshot(store)
        error = _sqlite_error(sqlite3.OperationalError, sqlite3.SQLITE_IOERR, 'disk I/O error')
        log = _Log()
        with self.assertRaises(sqlite3.OperationalError):
            self.run_cpu(_FaultStore(store, error), _START + 10, log=log)
        self.assert_kept(store, kept)
        self.assertNotIn('cpu sample was not stored', log.lines)
        store.close()
        again = self.reopen(cfg)
        self.assertEqual(self.snapshot(again), kept)
        self.integrity(again.conn)

    def test_main_synthetic_corrupt_returns_3(self):
        from watch_dog.metrics.__main__ import main

        cfg = self.metrics_config(_CPU, 'cli-corrupt.sqlite3')
        store = MetricsStore(cfg, layout='classic')
        store.commit_poll('cpu', _START, 10, _START, (Observation('cpu.utilization', 4.5, None),))
        path = cfg.storage.path
        kept_latest = read_latest(path)
        store.close()
        error = _sqlite_error(sqlite3.DatabaseError, sqlite3.SQLITE_CORRUPT, 'database disk image is malformed')

        def factory(config):
            return _FaultStore(MetricsStore(config), error)

        clock = _Clock(threading.Event(), start=_START + 10)
        err = StringIO()
        with patch('watch_dog.metrics.__main__.require_psutil'), \
                patch('watch_dog.metrics.__main__.MetricsStore', side_effect=factory), \
                patch('watch_dog.metrics.__main__.PsutilHost', _CpuHost), \
                patch('watch_dog.metrics.__main__.read_volumes', lambda include: VolumeCensus(True, None, ())), \
                patch('watch_dog.metrics.__main__.SystemClock', return_value=clock), \
                patch('watch_dog.metrics.__main__.signal.signal'), \
                patch('sys.stderr', err):
            code = main(['run', '--config', str(cfg.path)])
        self.assertEqual(code, 3)
        self.assertIn('storage error: metrics database unavailable or another writer is active', err.getvalue())
        again = self.reopen(cfg)
        self.assertEqual(read_latest(path), kept_latest)
        self.assertEqual(again.cursor('cpu'), _START)
        self.integrity(again.conn)

    def test_readers_still_see_confirmed_sample_while_writer_is_full(self):
        store = self.open_metrics('reader-full.sqlite3')
        observation = Observation('cpu.utilization', 9.0, None)
        failed = self.prepare_full(store, 'cpu', 10, observation, _START)
        path = store.config.storage.path
        with self.assertRaises(sqlite3.Error):
            store.commit_poll('cpu', failed, 10, failed, (Observation('cpu.utilization', 12.5, None),))
        latest = _latest_value(path, 'cpu.utilization')
        self.assertEqual(latest[1], 9.0)
        history = read_history(path, 'cpu.utilization', target_id='host', limit=500)
        self.assertTrue(history)
        self.assertEqual(history[-1]['max'], 9.0)
        screen = MetricsScreen(path)
        screen.refresh(_NOW)
        self.assertEqual(screen.state, 'ready')
        shown = '\n'.join(screen.view(24, 80, 'demo')[0])
        self.assertIn('9%', shown)
        self.integrity(store.conn)


if __name__ == '__main__':
    unittest.main()
