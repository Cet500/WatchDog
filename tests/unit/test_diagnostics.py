"""Synthetic checks for sidecar collector diagnostics."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import types
import unittest

import watch_dog
from watch_dog.diagnostics import Diagnostics, read_diagnostics, snapshot_path
from watch_dog import diagnostics as diag


UTC = timezone.utc
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
STAMP = '2026-12-31T12:00:00.000000Z'
SHA1 = 'a' * 40
SHA256 = 'b' * 64
SOURCES = ('git', 'package', 'build_sha', 'direct_url')
COLLECTORS = ('core', 'metrics', 'processes')
MISSING = object()
MAX_SNAPSHOT_BYTES = 8192


class Clock:
    def __init__(self, now=NOW, mono=1000.0):
        self.now = now
        self.mono = mono

    def utc(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)
        self.mono += seconds


def _writer(**overrides):
    data = {
        'version': '9.9.9',
        'git_commit': SHA1,
        'source': 'package',
        'dirty': False,
        'pid': 7,
        'started_at': STAMP,
    }
    data.update(overrides)
    return data


def _snapshot(**overrides):
    data = {
        'schema': 'watch_dog.diagnostics.v1',
        'collector': 'core',
        'status': 'running',
        'writer': _writer(),
        'updated_at': STAMP,
        'uptime_seconds': 1.0,
        'cycles': 0,
        'skipped_intervals': 0,
        'write_errors': 0,
        'duration_ms': {'last': None, 'mean': None, 'max': None, 'p95': None},
    }
    data.update(overrides)
    return data


def _build_state():
    return (
        sys.modules.get('watch_dog.build_info', MISSING),
        getattr(watch_dog, 'build_info', MISSING),
    )


def _restore_build_state(state):
    module, attr = state
    if module is MISSING:
        sys.modules.pop('watch_dog.build_info', None)
    else:
        sys.modules['watch_dog.build_info'] = module
    if attr is MISSING:
        if hasattr(watch_dog, 'build_info'):
            delattr(watch_dog, 'build_info')
    else:
        watch_dog.build_info = attr


class DiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'journal.db'
        conn = sqlite3.connect(self.db)
        try:
            conn.execute('CREATE TABLE t(x INTEGER)')
            conn.commit()
        finally:
            conn.close()
        self.clock = Clock()
        self.utc_patch = patch.object(diag, 'utc_now', self.clock.utc)
        self.mono_patch = patch.object(diag.time, 'monotonic', self.clock.monotonic)
        self.utc_patch.start()
        self.mono_patch.start()
        self.addCleanup(self.utc_patch.stop)
        self.addCleanup(self.mono_patch.stop)
        self.build_state = _build_state()
        self.addCleanup(_restore_build_state, self.build_state)
        self.install_build_info({
            'version': watch_dog.__version__,
            'git_commit': SHA1,
            'source': 'package',
            'dirty': False,
        })

    def install_build_info(self, info):
        module = types.ModuleType('watch_dog.build_info')
        if info is None:
            sys.modules['watch_dog.build_info'] = None
            if hasattr(watch_dog, 'build_info'):
                delattr(watch_dog, 'build_info')
            return
        module.build_info = lambda: dict(info)
        sys.modules['watch_dog.build_info'] = module
        watch_dog.build_info = module

    def sidecar(self, database=None):
        path = self.db if database is None else database
        return Path(str(path) + '.diagnostics.json')

    def load_file(self, database=None):
        return json.loads(self.sidecar(database).read_text(encoding='utf-8'))

    def write_raw(self, payload, database=None):
        path = self.sidecar(database)
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        elif isinstance(payload, str):
            path.write_text(payload, encoding='utf-8')
        else:
            path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def assert_invalid(self, database=None, collector='core'):
        target = self.db if database is None else database
        result = read_diagnostics(target, collector)
        self.assertEqual(result['state'], 'invalid')
        self.assertIsNone(result['writer'])
        self.assertIsNone(result['cycles'])
        self.assertIsNone(result['duration_ms'])
        self.assertIsNone(result['uptime_seconds'])
        return result

    def call_quickly(self, func, timeout=2.0):
        box = []
        error = []

        def run():
            try:
                box.append(func())
            except Exception as exc:
                error.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout)
        self.assertFalse(thread.is_alive(), 'call hung')
        if error:
            raise error[0]
        self.assertEqual(len(box), 1)
        return box[0]

    def publish_after_wait(self, item):
        self.clock.advance(60)
        item.heartbeat()
        return read_diagnostics(self.db, item.collector)

    def test_publishes_beside_sqlite_and_reports_states(self):
        before = self.db.read_bytes()
        self.assertEqual(snapshot_path(self.db), self.sidecar())
        self.assertEqual(snapshot_path(str(self.db)), self.sidecar())
        self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'missing')
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.012, skipped=2)
            item.write_error()
            item.heartbeat()
            payload = self.publish_after_wait(item)
            self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
            self.assertEqual(payload['collector'], 'core')
            self.assertEqual(payload['state'], 'fresh')
            self.assertEqual(payload['cycles'], 1)
            self.assertEqual(payload['skipped_intervals'], 2)
            self.assertEqual(payload['write_errors'], 1)
            self.assertEqual(payload['duration_ms']['last'], 12.0)
            self.assertEqual(payload['writer']['version'], watch_dog.__version__)
            self.assertEqual(payload['writer']['pid'], os.getpid())
            self.assertIsNotNone(payload['writer'])
            self.clock.advance(180)
            self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'fresh')
            self.clock.advance(1)
            stale = read_diagnostics(self.db, 'core')
            self.assertEqual(stale['state'], 'stale')
            self.assertEqual(stale['cycles'], 1)
        stopped = read_diagnostics(str(self.db), 'core')
        self.assertEqual(stopped['state'], 'stopped')
        self.assertEqual(self.db.read_bytes(), before)
        names = sorted(path.name for path in self.root.iterdir())
        self.assertEqual(names, ['journal.db', 'journal.db.diagnostics.json'])
        self.assertTrue(self.sidecar().is_file())

    def test_enter_first_cycle_and_sixty_second_throttle(self):
        with Diagnostics(self.db, 'metrics') as item:
            self.assertEqual(self.load_file()['cycles'], 0)
            item.cycle(0.01)
            self.assertEqual(self.load_file()['cycles'], 1)
            item.cycle(0.02)
            item.write_error()
            item.heartbeat()
            self.assertEqual(self.load_file()['cycles'], 1)
            self.clock.advance(59)
            item.cycle(0.03)
            self.assertEqual(self.load_file()['cycles'], 1)
            self.clock.advance(1)
            item.cycle(0.04)
            published = self.load_file()
            self.assertEqual(published['cycles'], 4)
            self.assertEqual(published['write_errors'], 1)
        self.assertEqual(self.load_file()['status'], 'stopped')
        self.assertEqual(self.load_file()['cycles'], 4)

    def test_future_stamp_is_clock_invalid(self):
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
        self.clock.now = NOW - timedelta(seconds=5)
        self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'clock_invalid')

    def test_updated_at_null_is_invalid_without_raise(self):
        self.write_raw(_snapshot(updated_at=None))
        self.assert_invalid()
        started = self.sidecar().read_bytes()
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
        self.assertEqual(self.sidecar().read_bytes(), started)
        self.write_raw(_snapshot(writer=_writer(started_at=None)))
        self.assert_invalid()

    def test_deeply_nested_json_is_invalid_without_raise(self):
        nested = ('{"a":' * 1200) + '1' + ('}' * 1200)
        self.assertLessEqual(len(nested.encode('utf-8')), MAX_SNAPSHOT_BYTES)
        self.write_raw(nested)
        self.assert_invalid()
        started = self.sidecar().read_bytes()
        with Diagnostics(self.db, 'metrics'):
            pass
        self.assertEqual(self.sidecar().read_bytes(), started)

    def test_huge_numbers_do_not_raise(self):
        huge_int = _snapshot(cycles=0)
        text = json.dumps(huge_int).replace('"cycles": 0', '"cycles": ' + ('9' * 5000))
        self.write_raw(text)
        result = read_diagnostics(self.db, 'core')
        self.assertIn(
            result['state'],
            ('fresh', 'stale', 'invalid', 'stopped', 'error', 'clock_invalid'),
        )
        payload = json.dumps(_snapshot())
        self.write_raw(payload.replace('"uptime_seconds": 1.0', '"uptime_seconds": 1e99999'))
        self.assert_invalid()
        started = self.sidecar().read_bytes()
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.02)
        self.assertEqual(self.sidecar().read_bytes(), started)

    def test_access_errors_are_invalid_without_raise(self):
        self.write_raw(_snapshot())
        with patch.object(diag.os, 'lstat', side_effect=PermissionError('denied')):
            self.assert_invalid()
        with patch.object(diag.os, 'open', side_effect=PermissionError('denied')):
            self.assert_invalid()
        with patch.object(diag.os, 'read', side_effect=OSError('io')):
            self.assert_invalid()
        started = self.sidecar().read_bytes()
        with patch.object(diag.tempfile, 'mkstemp', side_effect=OSError('disk')):
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.01)
        self.assertEqual(self.sidecar().read_bytes(), started)

    def test_foreign_file_is_never_overwritten(self):
        path = self.write_raw(_snapshot(updated_at=None, collector='core'))
        foreign = path.read_text(encoding='utf-8')
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
            item.write_error()
            item.heartbeat()
        self.assertEqual(path.read_text(encoding='utf-8'), foreign)
        self.assert_invalid()
        other = self.root / 'other.db'
        other.write_bytes(b'synthetic')
        alien = self.sidecar(other)
        alien.write_text('{"owner":"other"}', encoding='utf-8')
        with Diagnostics(other, 'metrics') as item:
            item.cycle(0.01)
        self.assertEqual(alien.read_text(encoding='utf-8'), '{"owner":"other"}')
        self.assertEqual(read_diagnostics(other, 'metrics')['state'], 'invalid')

    def test_control_characters_and_identity_rules(self):
        cases = [
            _snapshot(writer=_writer(version='9.9.9\n')),
            _snapshot(writer=_writer(version='9.9.9\x00')),
            _snapshot(writer=_writer(source='git\t')),
            _snapshot(writer=_writer(source='test')),
            _snapshot(writer=_writer(git_commit='g' * 40)),
            _snapshot(writer=_writer(git_commit='a' * 39)),
            _snapshot(writer=_writer(git_commit='a' * 41)),
            _snapshot(writer=_writer(git_commit='a' * 63)),
            _snapshot(writer=_writer(git_commit='a' * 65)),
            _snapshot(writer=_writer(git_commit='A' * 40 + '\n')),
        ]
        for payload in cases:
            with self.subTest(payload=payload['writer']):
                self.write_raw(payload)
                self.assert_invalid()
        for source in SOURCES:
            with self.subTest(source=source):
                self.write_raw(_snapshot(writer=_writer(source=source, git_commit=SHA256)))
                parsed = read_diagnostics(self.db, 'core')
                self.assertEqual(parsed['state'], 'fresh')
                self.assertEqual(parsed['writer']['source'], source)
                self.assertEqual(parsed['writer']['git_commit'], SHA256)
        self.write_raw(_snapshot(writer=_writer(git_commit=SHA1)))
        self.assertEqual(read_diagnostics(self.db, 'core')['writer']['git_commit'], SHA1)
        self.write_raw(_snapshot(writer=_writer(git_commit='A' * 40)))
        self.assertEqual(read_diagnostics(self.db, 'core')['writer']['git_commit'], SHA1)

    def test_valid_status_without_writer_is_forbidden(self):
        for status in ('running', 'stopped', 'error'):
            with self.subTest(status=status):
                self.write_raw(_snapshot(status=status, writer=None))
                self.assert_invalid()

    def test_clock_backwards_utc_and_monotonic(self):
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
            self.clock.now = NOW - timedelta(seconds=5)
            self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'clock_invalid')
            self.clock.now = NOW
            self.clock.advance(60)
            item.heartbeat()
            self.clock.mono -= 10
            item.heartbeat()
            item.cycle(0.02)
            payload = self.publish_after_wait(item)
            self.assertEqual(payload['state'], 'fresh')
            self.assertEqual(payload['cycles'], 2)
            self.assertGreaterEqual(payload['uptime_seconds'], 0.0)
            self.clock.now = NOW - timedelta(seconds=5)
            item.cycle(0.03)
        published = self.load_file()
        self.assertIsNotNone(published['writer'])
        started = published['writer']['started_at']
        self.assertLessEqual(started, published['updated_at'])

    def test_thousand_identical_cycles_keep_mean_within_max(self):
        duration = 1.0 / 3.0
        with Diagnostics(self.db, 'core') as item:
            for _ in range(1000):
                item.cycle(duration)
            payload = self.publish_after_wait(item)
            self.assertEqual(payload['state'], 'fresh')
            self.assertEqual(payload['cycles'], 1000)
            stats = payload['duration_ms']
            self.assertLessEqual(stats['mean'], stats['max'])
            self.assertGreaterEqual(stats['mean'], 0.0)
            self.assertLessEqual(stats['last'], stats['max'])
            self.assertLessEqual(stats['p95'], stats['max'])

    def test_late_calls_after_exit_are_ignored(self):
        item = Diagnostics(self.db, 'core')
        item.__enter__()
        item.cycle(0.01)
        item.__exit__(None, None, None)
        before = self.sidecar().read_bytes()
        item.cycle(0.5, skipped=9)
        item.write_error()
        item.heartbeat()
        self.assertEqual(self.sidecar().read_bytes(), before)
        payload = read_diagnostics(self.db, 'core')
        self.assertEqual(payload['state'], 'stopped')
        self.assertEqual(payload['cycles'], 1)
        self.assertEqual(payload['write_errors'], 0)

    def test_original_exception_is_not_hidden(self):
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            with Diagnostics(self.db, 'processes') as item:
                item.cycle(0.01)
                raise RuntimeError('boom')
        payload = read_diagnostics(self.db, 'processes')
        self.assertEqual(payload['state'], 'error')
        self.assertEqual(payload['cycles'], 1)
        item = Diagnostics(self.db, 'core')
        item.__enter__()
        with patch.object(diag.tempfile, 'mkstemp', side_effect=RuntimeError('publish-failed')):
            with self.assertRaisesRegex(ValueError, 'keep'):
                try:
                    raise ValueError('keep')
                except ValueError:
                    item.__exit__(*sys.exc_info())
                    raise
        other = Diagnostics(self.db, 'metrics')
        other.__enter__()
        with patch.object(diag.tempfile, 'mkstemp', side_effect=OSError('disk')):
            with self.assertRaisesRegex(ValueError, 'keep-os'):
                try:
                    raise ValueError('keep-os')
                except ValueError:
                    other.__exit__(*sys.exc_info())
                    raise

    def test_p95_uses_last_256_cycles(self):
        with Diagnostics(self.db, 'core') as item:
            for index in range(1, 257):
                item.cycle(index / 1000.0)
            payload = self.publish_after_wait(item)
            self.assertEqual(payload['duration_ms']['p95'], 244.0)
            self.assertEqual(payload['duration_ms']['max'], 256.0)
            self.assertEqual(payload['duration_ms']['last'], 256.0)
            for _ in range(256):
                item.cycle(1.0)
            later = self.publish_after_wait(item)
            self.assertEqual(later['duration_ms']['p95'], 1000.0)
            self.assertEqual(later['duration_ms']['max'], 1000.0)
            expected_mean = (sum(range(1, 257)) + 256000) / 512.0
            self.assertAlmostEqual(later['duration_ms']['mean'], expected_mean)

    def test_publish_rate_limited_even_on_errors(self):
        attempts = []

        def boom(*args, **kwargs):
            attempts.append('attempt')
            raise OSError('disk')

        with patch.object(diag.tempfile, 'mkstemp', boom):
            with Diagnostics(self.db, 'core') as item:
                self.assertEqual(len(attempts), 1)
                item.cycle(0.01)
                self.assertEqual(len(attempts), 2)
                for _ in range(200):
                    item.cycle(0.01)
                    item.write_error()
                    item.heartbeat()
                self.assertEqual(len(attempts), 2)
                self.clock.advance(60)
                item.heartbeat()
                self.assertEqual(len(attempts), 3)

    def test_publish_does_not_fsync_or_touch_database(self):
        before = self.db.read_bytes()
        with patch.object(os, 'fsync', side_effect=AssertionError('fsync')):
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.01)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'stopped')

    def test_directory_and_oversize_are_invalid(self):
        path = self.sidecar()
        path.mkdir()
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
        self.assertTrue(path.is_dir())
        self.assert_invalid()
        path.rmdir()
        path.write_bytes(b'{"schema":"watch_dog.diagnostics.v1"}' + b' ' * 9000)
        self.assert_invalid()

    def test_symlink_is_invalid_and_not_followed(self):
        target = self.root / 'secret.json'
        target.write_text('{"secret":true}', encoding='utf-8')
        link = self.sidecar()
        created = False
        try:
            os.symlink(target, link)
            created = link.is_symlink()
        except (OSError, NotImplementedError, AttributeError):
            created = False
        if created:
            result = self.call_quickly(lambda: read_diagnostics(self.db, 'core'))
            self.assertEqual(result['state'], 'invalid')
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.01)
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(encoding='utf-8'), '{"secret":true}')
            return
        info = os.stat_result((
            stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0,
        ))
        with patch.object(diag.os, 'lstat', return_value=info):
            result = self.call_quickly(lambda: read_diagnostics(self.db, 'core'))
            self.assertEqual(result['state'], 'invalid')
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.01)
        self.assertEqual(target.read_text(encoding='utf-8'), '{"secret":true}')
        self.assertFalse(link.exists())

    def test_fifo_does_not_hang_and_is_not_replaced(self):
        fifo = self.sidecar()
        if hasattr(os, 'mkfifo'):
            os.mkfifo(fifo)
            result = self.call_quickly(lambda: read_diagnostics(self.db, 'core'))
            self.assertEqual(result['state'], 'invalid')
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.01)
            info = os.lstat(fifo)
            self.assertTrue(stat.S_ISFIFO(info.st_mode))
            real_lstat = os.lstat

            def pretend_regular(path):
                current = real_lstat(path)
                if Path(path) == fifo:
                    return os.stat_result((
                        stat.S_IFREG | 0o644, current.st_ino, current.st_dev, 1,
                        current.st_uid, current.st_gid, 0, current.st_atime,
                        current.st_mtime, current.st_ctime,
                    ))
                return current

            with patch.object(diag.os, 'lstat', side_effect=pretend_regular):
                raced = self.call_quickly(lambda: read_diagnostics(self.db, 'core'))
            self.assertEqual(raced['state'], 'invalid')
            self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))
            return
        info = os.stat_result((
            stat.S_IFIFO | 0o644, 0, 0, 1, 0, 0, 0, 0, 0, 0,
        ))

        def blocked_open(path, flags, *args, **kwargs):
            raise AssertionError('FIFO must not be opened without a regular-file check')

        with patch.object(diag.os, 'lstat', return_value=info):
            with patch.object(diag.os, 'open', side_effect=blocked_open):
                result = self.call_quickly(lambda: read_diagnostics(self.db, 'core'))
                self.assertEqual(result['state'], 'invalid')
                with Diagnostics(self.db, 'core') as item:
                    item.cycle(0.01)
        self.assertFalse(fifo.exists())

    def test_build_info_sanitizes_untrusted_identity(self):
        self.install_build_info({
            'version': '9.9.9\n',
            'git_commit': 'z' * 40,
            'source': 'test',
            'dirty': False,
        })
        with Diagnostics(self.db, 'core'):
            writer = read_diagnostics(self.db, 'core')['writer']
        self.assertNotIn('\n', writer['version'])
        self.assertEqual(writer['version'], watch_dog.__version__)
        self.assertIsNone(writer['git_commit'])
        self.assertIn(writer['source'], SOURCES)
        other = self.root / 'other.db'
        other.write_bytes(b'')
        self.install_build_info({
            'version': '9.9.9',
            'git_commit': SHA256,
            'source': 'direct_url',
            'dirty': True,
        })
        with Diagnostics(other, 'metrics'):
            writer = read_diagnostics(other, 'metrics')['writer']
        self.assertEqual(writer['version'], '9.9.9')
        self.assertEqual(writer['git_commit'], SHA256)
        self.assertEqual(writer['source'], 'direct_url')
        self.assertIs(writer['dirty'], True)

    def test_build_info_lazy_fallback_and_use(self):
        self.install_build_info(None)
        with Diagnostics(self.db, 'core'):
            writer = read_diagnostics(self.db, 'core')['writer']
        self.assertEqual(writer['version'], watch_dog.__version__)
        self.assertIsNone(writer['git_commit'])
        other = self.root / 'other.db'
        other.write_bytes(b'')
        self.install_build_info({
            'version': '9.9.9',
            'git_commit': SHA1,
            'source': 'package',
            'dirty': False,
        })
        with Diagnostics(other, 'metrics'):
            writer = read_diagnostics(other, 'metrics')['writer']
        self.assertEqual(writer['version'], '9.9.9')
        self.assertEqual(writer['git_commit'], SHA1)
        self.assertEqual(writer['source'], 'package')
        self.assertIs(writer['dirty'], False)

    def test_collector_and_duration_validation(self):
        with self.assertRaises(ValueError):
            Diagnostics(self.db, 'other')
        with self.assertRaises(ValueError):
            read_diagnostics(self.db, 'other')
        with Diagnostics(self.db, 'core') as item:
            with self.assertRaises(ValueError):
                item.cycle(True)
            with self.assertRaises(ValueError):
                item.cycle(-1)
            with self.assertRaises(ValueError):
                item.cycle(0.1, skipped=True)
            with self.assertRaises(ValueError):
                item.cycle(float('nan'))
            with self.assertRaises(ValueError):
                item.cycle(0.1, skipped=-1)

    def test_thread_races_keep_counters(self):
        with Diagnostics(self.db, 'core') as item:
            def worker():
                for _ in range(50):
                    item.cycle(0.001, skipped=1)
                    item.write_error()

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            payload = self.publish_after_wait(item)
            self.assertEqual(payload['cycles'], 400)
            self.assertEqual(payload['skipped_intervals'], 400)
            self.assertEqual(payload['write_errors'], 400)
        payload = read_diagnostics(self.db, 'core')
        self.assertEqual(payload['cycles'], 400)
        self.assertEqual(payload['skipped_intervals'], 400)
        self.assertEqual(payload['write_errors'], 400)
        self.assertEqual(payload['state'], 'stopped')

    def test_write_failure_does_not_stop_collection(self):
        failing = {'on': True}
        real_mkstemp = tempfile.mkstemp

        def maybe_fail(*args, **kwargs):
            if failing['on']:
                raise OSError('disk')
            return real_mkstemp(*args, **kwargs)

        with patch.object(diag.tempfile, 'mkstemp', maybe_fail):
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.02)
                item.write_error()
                item.heartbeat()
                self.assertFalse(self.sidecar().exists())
                failing['on'] = False
                payload = self.publish_after_wait(item)
                self.assertEqual(payload['cycles'], 1)
                self.assertEqual(payload['write_errors'], 1)
        with self.assertRaisesRegex(ValueError, 'keep'):
            with patch.object(diag.tempfile, 'mkstemp', side_effect=OSError('disk')):
                with Diagnostics(self.db, 'core'):
                    raise ValueError('keep')

    def test_heartbeat_rate_and_ten_thousand_without_disk_retry(self):
        attempts = []

        def boom(*args, **kwargs):
            attempts.append('attempt')
            raise OSError('disk')

        with patch.object(diag.tempfile, 'mkstemp', boom):
            with Diagnostics(self.db, 'core') as item:
                self.assertEqual(len(attempts), 1)
                for _ in range(10000):
                    item.heartbeat()
                self.assertEqual(len(attempts), 1)
                self.clock.advance(0.05)
                item.heartbeat()
                self.assertEqual(len(attempts), 1)
                self.clock.advance(60)
                item.heartbeat()
                self.assertEqual(len(attempts), 2)

    def test_heartbeat_is_safe_when_called_rapidly(self):
        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
            before = self.sidecar().read_bytes()
            item.heartbeat()
            item.heartbeat()
            self.clock.advance(0.049)
            item.heartbeat()
            self.assertEqual(self.sidecar().read_bytes(), before)
            self.clock.advance(0.05)
            item.heartbeat()
            self.assertEqual(self.sidecar().read_bytes(), before)
            payload = self.publish_after_wait(item)
            self.assertEqual(payload['cycles'], 1)
            self.assertNotEqual(self.sidecar().read_bytes(), before)

    def test_bounded_read_and_field_adequacy(self):
        huge = self.sidecar()
        huge.write_bytes(b'{"schema":"watch_dog.diagnostics.v1"}' + b' ' * 9000)
        self.assert_invalid()
        huge.write_text(json.dumps({
            'schema': 'watch_dog.diagnostics.v1',
            'collector': 'metrics',
            'status': 'running',
            'writer': None,
            'updated_at': STAMP,
            'uptime_seconds': 1,
            'cycles': 0,
            'skipped_intervals': 0,
            'write_errors': 0,
            'duration_ms': {'last': None, 'mean': None, 'max': None, 'p95': None},
        }), encoding='utf-8')
        self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'invalid')
        with Diagnostics(self.db, 'core'):
            pass
        data = self.load_file()
        data['cycles'] = -1
        self.sidecar().write_text(json.dumps(data), encoding='utf-8')
        self.assert_invalid()

    def test_broken_json_is_invalid(self):
        self.sidecar().write_text('{', encoding='utf-8')
        self.assert_invalid()

    def test_each_collector_writes_its_own_snapshot(self):
        for collector in COLLECTORS:
            with self.subTest(collector=collector):
                database = self.root / (collector + '.db')
                conn = sqlite3.connect(database)
                try:
                    conn.execute('CREATE TABLE t(x INTEGER)')
                    conn.commit()
                finally:
                    conn.close()
                with Diagnostics(database, collector) as item:
                    item.cycle(0.01)
                payload = read_diagnostics(database, collector)
                self.assertEqual(payload['collector'], collector)
                self.assertEqual(payload['state'], 'stopped')
                self.assertEqual(payload['cycles'], 1)
                self.assertEqual(payload['writer']['version'], watch_dog.__version__)

    def test_malformed_payloads_are_invalid(self):
        cases = [
            b'',
            b'\xff\xfe{"schema":"watch_dog.diagnostics.v1"}',
            b'\xef\xbb\xbf' + json.dumps(_snapshot()).encode('utf-8'),
            json.dumps(_snapshot()).replace('"cycles": 0', '"cycles": 0, "cycles": 1'),
            json.dumps(_snapshot()).replace('"uptime_seconds": 1.0', '"uptime_seconds": NaN'),
            json.dumps(_snapshot(collector='metrics')),
            json.dumps(_snapshot(status='paused')),
            json.dumps(_snapshot(writer=_writer(pid=0))),
            json.dumps(_snapshot(writer=_writer(pid=True))),
            json.dumps(_snapshot(writer=_writer(dirty='yes'))),
            json.dumps(_snapshot(writer=_writer(started_at='2026-12-31T12:00:01.000000Z'))),
            json.dumps(_snapshot(cycles=1, duration_ms={
                'last': 1.0, 'mean': 5.0, 'max': 2.0, 'p95': 1.0,
            })),
            json.dumps(_snapshot(cycles=0, duration_ms={
                'last': 1.0, 'mean': None, 'max': None, 'p95': None,
            })),
        ]
        for payload in cases:
            with self.subTest(payload=payload[:80] if isinstance(payload, (bytes, str)) else payload):
                self.write_raw(payload)
                self.assert_invalid()

    def test_concurrent_readers_see_consistent_snapshots(self):
        errors = []
        seen = []

        def reader():
            try:
                for _ in range(30):
                    payload = read_diagnostics(self.db, 'core')
                    seen.append(payload['state'])
                    if payload['state'] not in (
                        'missing', 'fresh', 'stale', 'stopped', 'invalid',
                        'error', 'clock_invalid',
                    ):
                        errors.append(payload['state'])
            except Exception as exc:
                errors.append(exc)

        with Diagnostics(self.db, 'core') as item:
            item.cycle(0.01)
            threads = [threading.Thread(target=reader) for _ in range(4)]
            for thread in threads:
                thread.start()
            for _ in range(20):
                item.cycle(0.002)
                item.heartbeat()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(seen), 120)
        self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'stopped')

    def test_build_info_stub_does_not_leak_module_state(self):
        before = _build_state()
        self.install_build_info({
            'version': '9.9.9',
            'git_commit': SHA1,
            'source': 'git',
            'dirty': False,
        })
        with Diagnostics(self.db, 'core'):
            writer = read_diagnostics(self.db, 'core')['writer']
        self.assertEqual(writer['source'], 'git')
        _restore_build_state(before)
        after = _build_state()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[1], before[1])
        self.install_build_info({
            'version': watch_dog.__version__,
            'git_commit': SHA1,
            'source': 'package',
            'dirty': False,
        })
