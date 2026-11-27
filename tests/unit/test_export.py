from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from unittest.mock import patch
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.export import ExportError, perform_remove, publish_export, remove_generation
from watch_dog.journal import Journal
from watch_dog.lock import WriterLock
from watch_dog.model import ProbeResult


AT = datetime(2026, 11, 26, 1, tzinfo=timezone.utc)


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spec = CheckSpec('disk', 'disk', True, 5, None, 'one', {})
        self.config = Config('site', self.root / 'journal.sqlite3', 60, 120, (self.spec,))
        self.journal = Journal(self.config)
        self.addCleanup(self.journal.close)
        self.journal.record(self.spec, ProbeResult('ok', 'up', 'first'), AT, 10)

    def export(self, generation, **kwargs):
        return publish_export(
            self.config.journal_path, self.root / 'exports', generation, 'site', 'checks',
            database='checks', period_seconds=86400, **kwargs)

    def manifest(self, generation):
        return json.loads((self.root / 'exports' / generation / 'export.json').read_text(encoding='utf-8'))

    def test_generations_are_explicit_autonomous_and_do_not_replace_each_other(self):
        first = self.export('gen-a')
        self.assertEqual(first['outcome'], 'complete')
        self.assertEqual(first['freshness'], 'unchecked')
        self.assertEqual(first['schedule'], 'external')
        self.assertEqual(first['period_seconds'], 86400)
        ready = self.root / 'exports' / 'gen-a'
        self.assertEqual(sorted(path.name for path in ready.iterdir()), ['export.json', 'snapshot.sqlite'])
        self.assertEqual(ready.stat().st_dev, (self.root / 'exports').stat().st_dev)
        body = self.manifest('gen-a')
        self.assertEqual(set(body), {
            'kind', 'version', 'project_id', 'instance_id', 'export_id',
            'started_at', 'completed_at', 'snapshot',
        })
        snapshot = ready / 'snapshot.sqlite'
        payload = snapshot.read_bytes()
        self.assertEqual(body['snapshot']['filename'], 'snapshot.sqlite')
        self.assertEqual(body['snapshot']['bytes'], len(payload))
        self.assertEqual(body['snapshot']['sha256'], hashlib.sha256(payload).hexdigest())
        self.assertEqual(body['kind'], 'watchdog.export')
        self.assertEqual(body['version'], 1)
        self.assertEqual(body['export_id'], 'gen-a')
        alone = self.root / 'alone' / 'snapshot.sqlite'
        alone.parent.mkdir()
        alone.write_bytes(payload)
        alone_conn = sqlite3.connect(alone)
        try:
            self.assertEqual(alone_conn.execute('PRAGMA quick_check').fetchone()[0], 'ok')
            self.assertEqual(alone_conn.execute('SELECT detail FROM intervals').fetchone()[0], 'first')
        finally:
            alone_conn.close()
        self.assertFalse((self.root / 'alone' / 'snapshot.sqlite-wal').exists())
        before = payload
        with self.assertRaises(ExportError) as blocked:
            self.export('gen-a')
        self.assertEqual(blocked.exception.reason, 'generation_exists')
        self.assertEqual((ready / 'snapshot.sqlite').read_bytes(), before)
        self.journal.record(self.spec, ProbeResult('ok', 'up', 'second'), AT + timedelta(seconds=10), 12)
        second = self.export('gen-b')
        self.assertEqual(second['export_id'], 'gen-b')
        self.assertEqual((ready / 'snapshot.sqlite').read_bytes(), before)
        self.assertEqual(self._cell(self.root / 'exports' / 'gen-a' / 'snapshot.sqlite'), (1, 'first'))
        self.assertEqual(self._cell(self.root / 'exports' / 'gen-b' / 'snapshot.sqlite'), (2, 'second'))
        self.assertEqual(self._cell(self.config.journal_path), (2, 'second'))
        self.assertEqual(self.schema(self.config.journal_path), self.schema(self.root / 'exports' / 'gen-b' / 'snapshot.sqlite'))

    def test_writer_lock_stays_with_the_observer(self):
        with WriterLock(self.config.journal_path):
            result = self.export('while-locked')
        self.assertEqual(result['outcome'], 'complete')
        self.journal.record(self.spec, ProbeResult('fail', 'down', 'after'), AT + timedelta(seconds=30), 4)
        self.assertEqual(self._count(self.config.journal_path), 2)

    def test_interruption_before_publish_keeps_the_previous_generation(self):
        self.export('gen-a')
        digest = self.manifest('gen-a')['snapshot']['sha256']

        def stop():
            raise OSError('disk full')

        with self.assertRaises(ExportError) as failed:
            self.export('gen-b', before_publish=stop)
        self.assertEqual(failed.exception.reason, 'publish_failed')
        self.assertFalse((self.root / 'exports' / 'gen-b').exists())
        self.assertFalse(list((self.root / 'exports').glob('.building-gen-b-*')))
        self.assertEqual(self.manifest('gen-a')['snapshot']['sha256'], digest)

    def test_manual_removal_names_one_generation(self):
        self.export('gen-a')
        self.export('gen-b')
        digest = hashlib.sha256((self.root / 'exports' / 'gen-a' / 'snapshot.sqlite').read_bytes()).hexdigest()
        removed = remove_generation(self.root / 'exports', 'gen-b')
        self.assertEqual(removed['outcome'], 'removed')
        self.assertFalse((self.root / 'exports' / 'gen-b').exists())
        self.assertEqual(
            hashlib.sha256((self.root / 'exports' / 'gen-a' / 'snapshot.sqlite').read_bytes()).hexdigest(), digest)
        for name in ('latest', '../gen-a', '.building-gen-a'):
            with self.subTest(name=name):
                with self.assertRaises(ExportError):
                    remove_generation(self.root / 'exports', name)
        ready = self.root / 'exports' / 'gen-a'
        (ready / 'notes.txt').write_text('keep', encoding='utf-8')
        with self.assertRaises(ExportError):
            remove_generation(self.root / 'exports', 'gen-a')
        self.assertTrue((ready / 'snapshot.sqlite').is_file())

    def test_wrong_database_is_not_published(self):
        metrics = self.root / 'metrics.sqlite3'
        self._write_metadata(metrics, ('product_id', 'watch-dog-metrics'))
        with self.assertRaises(ExportError) as refused:
            publish_export(metrics, self.root / 'exports', 'gen-m', 'site', 'checks', database='checks')
        self.assertEqual(refused.exception.reason, 'source_mismatch')
        self.assertFalse((self.root / 'exports' / 'gen-m').exists())
        published = publish_export(
            metrics, self.root / 'metrics-exports', 'gen-m', 'site', 'metrics', database='metrics')
        self.assertEqual(published['database'], 'metrics')
        processes = self.root / 'processes.sqlite3'
        self._write_metadata(
            processes,
            ('product_id', 'watch-dog-processes'),
            ('project_id', 'site'))
        mismatch = None
        try:
            publish_export(processes, self.root / 'process-exports', 'gen-p', 'other', 'processes', database='processes')
        except ExportError as exc:
            mismatch = exc
        self.assertEqual(mismatch.reason, 'identity_mismatch')
        self.assertFalse((self.root / 'process-exports' / 'gen-p').exists())

    def test_commands_publish_each_database_separately(self):
        from watch_dog.cli import main
        from watch_dog.metrics.__main__ import main as metrics_main
        from watch_dog.processes.__main__ import main as processes_main
        config = self.root / 'watch-dog.toml'
        config.write_text(
            'project_id="site"\njournal_path="journal.sqlite3"\n'
            '[export]\ninstance_id="checks"\nroot="exports"\nperiod_seconds=86400\n',
            encoding='utf-8')
        self.assertEqual(main(['export', '--config', str(config), '--generation', 'gen-a', '--json']), 0)
        metrics = self.root / 'metrics.sqlite3'
        self._write_metadata(metrics, ('product_id', 'watch-dog-metrics'))
        metrics_conn = sqlite3.connect(metrics)
        try:
            metrics_conn.execute('CREATE TABLE series(id INTEGER PRIMARY KEY, name TEXT)')
            metrics_conn.execute("INSERT INTO series(name) VALUES ('cpu')")
            metrics_conn.commit()
        finally:
            metrics_conn.close()
        self.assertEqual(metrics_main([
            'export', '--database', str(metrics), '--output', str(self.root / 'metrics-exports'),
            '--generation', 'gen-m', '--project', 'site', '--instance', 'metrics', '--json']), 0)
        processes = self.root / 'processes.sqlite3'
        self._write_metadata(
            processes,
            ('product_id', 'watch-dog-processes'),
            ('project_id', 'site'))
        self.assertEqual(processes_main([
            'export', '--database', str(processes), '--output', str(self.root / 'process-exports'),
            '--generation', 'gen-p', '--project', 'site', '--instance', 'processes', '--json']), 0)
        self.assertEqual(main(['export-remove', '--output', str(self.root / 'exports'), '--generation', 'latest']), 2)
        self.assertTrue((self.root / 'exports' / 'gen-a' / 'snapshot.sqlite').is_file())
        series = sqlite3.connect(self.root / 'metrics-exports' / 'gen-m' / 'snapshot.sqlite')
        try:
            self.assertEqual(series.execute('SELECT name FROM series').fetchone()[0], 'cpu')
        finally:
            series.close()

    def test_one_attempt_cannot_delete_anothers_building_directory(self):
        def second_attempt():
            def stop():
                raise RuntimeError('second publish cancelled')
            try:
                self.export('race', before_publish=stop)
            except RuntimeError as exc:
                self.assertEqual(str(exc), 'second publish cancelled')
            else:
                self.fail('the second attempt published')
            buildings = list((self.root / 'exports').glob('.building-race-*'))
            self.assertEqual(len(buildings), 1)
            self.assertEqual(
                sorted(path.name for path in buildings[0].iterdir()),
                ['export.json', 'snapshot.sqlite'])
        published = self.export('race', before_publish=second_attempt)
        self.assert_generation(Path(published['path']))

    def test_concurrent_publish_keeps_one_complete_generation(self):
        barrier = threading.Barrier(2)
        results = []

        def attempt():
            def wait():
                barrier.wait(5)
            try:
                results.append(self.export('race', before_publish=wait))
            except ExportError as exc:
                results.append(exc)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        published = [item for item in results if isinstance(item, dict)]
        collided = [item for item in results if isinstance(item, ExportError)]
        self.assertEqual(len(published), 1)
        self.assertEqual(len(collided), 1)
        self.assertEqual(collided[0].reason, 'generation_exists')
        ready = Path(published[0]['path'])
        payload = self.assert_generation(ready)
        with self.assertRaises(ExportError) as blocked:
            self.export('race')
        self.assertEqual(blocked.exception.reason, 'generation_exists')
        self.assertEqual((ready / 'snapshot.sqlite').read_bytes(), payload)

    def test_open_umask_does_not_publish_a_world_readable_snapshot(self):
        if os.name == 'nt':
            published = self.export('windows-publish')
            self.assert_generation(Path(published['path']))
            return
        previous = os.umask(0o022)
        try:
            seen = {}

            def capture():
                building = next((self.root / 'exports').glob('.building-private-*'))
                seen['directory'] = building.stat().st_mode & 0o777
                for child in building.iterdir():
                    seen[child.name] = child.stat().st_mode & 0o777

            published = self.export('private', before_publish=capture)
        finally:
            os.umask(previous)
        self.assertEqual(seen['directory'], 0o700)
        self.assertEqual(seen['snapshot.sqlite'], 0o600)
        self.assertEqual(seen['export.json'], 0o600)
        ready = Path(published['path'])
        self.assertEqual(ready.stat().st_mode & 0o777, 0o700)
        self.assertEqual((ready / 'snapshot.sqlite').stat().st_mode & 0o777, 0o600)
        self.assertEqual((ready / 'export.json').stat().st_mode & 0o777, 0o600)

    def test_empty_directory_created_before_rename_keeps_its_identity(self):
        ready = self.root / 'exports' / 'empty-collision'
        seen = {}

        def plant():
            ready.mkdir()
            stat = ready.stat()
            seen['identity'] = (stat.st_dev, stat.st_ino)

        with self.assertRaises(ExportError) as blocked:
            self.export('empty-collision', before_publish=plant)
        self.assertEqual(blocked.exception.reason, 'generation_exists')
        self.assertTrue(blocked.exception.facts['ready_unchanged'])
        self.assertEqual(list(ready.iterdir()), [])
        stat = ready.stat()
        self.assertEqual((stat.st_dev, stat.st_ino), seen['identity'])
        self.assertFalse(list((self.root / 'exports').glob('.building-empty-collision-*')))

    def test_overlapping_exports_do_not_change_the_process_umask(self):
        if os.name == 'nt':
            self.export('a-mode')
            self.export('b-mode')
            self.assert_generation(self.root / 'exports' / 'a-mode')
            self.assert_generation(self.root / 'exports' / 'b-mode')
            return
        previous = os.umask(0o022)
        try:
            self.overlap('a-mode', 'b-mode', first='a-mode')
            self.assertEqual(self.current_umask(), 0o022)
            self.overlap('c-mode', 'd-mode', first='d-mode')
            self.assertEqual(self.current_umask(), 0o022)
        finally:
            os.umask(previous)
        for name in ('a-mode', 'b-mode', 'c-mode', 'd-mode'):
            ready = self.root / 'exports' / name
            self.assertEqual(ready.stat().st_mode & 0o777, 0o700)
            self.assertEqual((ready / 'snapshot.sqlite').stat().st_mode & 0o777, 0o600)
            self.assertEqual((ready / 'export.json').stat().st_mode & 0o777, 0o600)

    def overlap(self, left, right, *, first):
        entered = {left: threading.Event(), right: threading.Event()}
        finished = {left: threading.Event(), right: threading.Event()}
        errors = []

        def run(name):
            other = right if name == left else left

            def gate():
                entered[name].set()
                self.assertTrue(entered[other].wait(5))
                if name != first:
                    self.assertTrue(finished[first].wait(5))

            try:
                self.export(name, before_publish=gate)
            except Exception as exc:
                errors.append(exc)
            finally:
                finished[name].set()

        threads = [threading.Thread(target=run, args=(name,)) for name in (left, right)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])

    def current_umask(self):
        current = os.umask(0o022)
        os.umask(current)
        return current

    def test_deadline_blocks_publication_after_preparation(self):
        self.export('gen-a')
        digest = self.manifest('gen-a')['snapshot']['sha256']
        with self.assertRaises(ExportError) as failed:
            self.export('gen-b', deadline_seconds=0.5, before_publish=lambda: time.sleep(0.8))
        self.assertEqual(failed.exception.reason, 'snapshot_timeout')
        self.assertTrue(failed.exception.facts['ready_unchanged'])
        self.assertFalse((self.root / 'exports' / 'gen-b').exists())
        self.assertFalse(list((self.root / 'exports').glob('.building-gen-b-*')))
        self.assertEqual(self.manifest('gen-a')['snapshot']['sha256'], digest)

    def test_short_manifest_write_is_finished_or_not_published(self):
        self.export('gen-a')
        previous = self.root / 'exports' / 'gen-a'
        old_manifest = (previous / 'export.json').read_bytes()
        old_snapshot = (previous / 'snapshot.sqlite').read_bytes()
        original = os.write

        def short_then_rest(fd, payload):
            short_then_rest.calls += 1
            if short_then_rest.calls == 1:
                return original(fd, payload[:len(payload) // 2])
            return original(fd, payload)

        short_then_rest.calls = 0
        with patch('watch_dog.export.os.write', short_then_rest):
            published = self.export('gen-b')
        ready = Path(published['path'])
        manifest = json.loads((ready / 'export.json').read_text(encoding='utf-8'))
        payload = (ready / 'snapshot.sqlite').read_bytes()
        self.assertEqual(manifest['snapshot']['bytes'], len(payload))
        self.assertEqual(manifest['snapshot']['sha256'], hashlib.sha256(payload).hexdigest())
        self.assertGreater(short_then_rest.calls, 1)
        finished = (ready / 'export.json').read_bytes()

        def short_then_full_disk(fd, payload):
            if not short_then_full_disk.started:
                short_then_full_disk.started = True
                return original(fd, payload[:len(payload) // 2])
            raise OSError(errno.ENOSPC, 'No space left on device')

        short_then_full_disk.started = False
        with patch('watch_dog.export.os.write', short_then_full_disk):
            with self.assertRaises(ExportError) as failed:
                self.export('gen-c')
        self.assertEqual(failed.exception.reason, 'publish_failed')
        self.assertTrue(failed.exception.facts['ready_unchanged'])
        self.assertFalse((self.root / 'exports' / 'gen-c').exists())
        self.assertFalse(list((self.root / 'exports').glob('.building-gen-c-*')))
        self.assertEqual(hashlib.sha256((previous / 'export.json').read_bytes()).hexdigest(), hashlib.sha256(old_manifest).hexdigest())
        self.assertEqual(hashlib.sha256((previous / 'snapshot.sqlite').read_bytes()).hexdigest(), hashlib.sha256(old_snapshot).hexdigest())
        self.assertEqual((ready / 'export.json').read_bytes(), finished)
        self.assertEqual((ready / 'snapshot.sqlite').read_bytes(), payload)

        def no_progress(fd, payload):
            no_progress.calls += 1
            if no_progress.calls > 3:
                raise AssertionError('manifest write did not stop')
            return 0

        no_progress.calls = 0
        with patch('watch_dog.export.os.write', no_progress):
            with self.assertRaises(ExportError) as stalled:
                self.export('gen-d')
        self.assertEqual(stalled.exception.reason, 'publish_failed')
        self.assertFalse((self.root / 'exports' / 'gen-d').exists())
        self.assertEqual((previous / 'export.json').read_bytes(), old_manifest)
        self.assertEqual((previous / 'snapshot.sqlite').read_bytes(), old_snapshot)

    def test_unpublish_failure_keeps_both_files(self):
        self.export('gen-a')
        self.export('gone')
        digest = self.manifest('gen-a')['snapshot']['sha256']
        with patch('watch_dog.export.os.rename', side_effect=PermissionError):
            result, code = perform_remove(self.root / 'exports', 'gone')
        self.assertEqual(code, 3)
        self.assertEqual(result['reason_code'], 'remove_failed')
        self.assertTrue(result['ready_unchanged'])
        gone = self.root / 'exports' / 'gone'
        self.assertTrue((gone / 'export.json').is_file())
        self.assertTrue((gone / 'snapshot.sqlite').is_file())
        self.assertEqual(self.manifest('gen-a')['snapshot']['sha256'], digest)

    def test_cleanup_failure_is_not_reported_as_an_unchanged_generation(self):
        self.export('gen-a')
        self.export('gone')
        digest = self.manifest('gen-a')['snapshot']['sha256']
        original = Path.unlink

        def locked(path, *args, **kwargs):
            if path.name == 'snapshot.sqlite':
                raise PermissionError('locked by another reader')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'unlink', locked):
            result, code = perform_remove(self.root / 'exports', 'gone')
        self.assertEqual(code, 3)
        self.assertEqual(result['reason_code'], 'removal_incomplete')
        self.assertFalse(result['ready_unchanged'])
        self.assertFalse((self.root / 'exports' / 'gone').exists())
        leftovers = list((self.root / 'exports').glob('.removing-gone-*'))
        self.assertEqual(len(leftovers), 1)
        self.assertTrue((leftovers[0] / 'snapshot.sqlite').is_file())
        self.assertEqual(self.manifest('gen-a')['snapshot']['sha256'], digest)

    def test_backup_deadline_releases_a_locked_source(self):
        self.journal.close()
        setup = sqlite3.connect(self.config.journal_path)
        try:
            self.assertEqual(setup.execute('PRAGMA journal_mode=DELETE').fetchone()[0], 'delete')
        finally:
            setup.close()
        self.export('gen-a')
        digest = self.manifest('gen-a')['snapshot']['sha256']
        holder = {}

        def lock_after_open():
            locked = sqlite3.connect(self.config.journal_path, timeout=1)
            locked.execute('BEGIN EXCLUSIVE')
            holder['locked'] = locked

        started = time.monotonic()
        try:
            with self.assertRaises(ExportError) as failed:
                self.export('gen-b', before_copy=lock_after_open, deadline_seconds=1)
        finally:
            if 'locked' in holder:
                holder['locked'].close()
        self.assertEqual(failed.exception.reason, 'snapshot_timeout')
        self.assertLess(time.monotonic() - started, 4)
        self.assertFalse((self.root / 'exports' / 'gen-b').exists())
        self.assertFalse(list((self.root / 'exports').glob('.building-gen-b-*')))
        self.assertEqual(self.manifest('gen-a')['snapshot']['sha256'], digest)

    def assert_generation(self, ready):
        self.assertEqual(sorted(path.name for path in ready.iterdir()), ['export.json', 'snapshot.sqlite'])
        payload = (ready / 'snapshot.sqlite').read_bytes()
        manifest = json.loads((ready / 'export.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['snapshot']['bytes'], len(payload))
        self.assertEqual(manifest['snapshot']['sha256'], hashlib.sha256(payload).hexdigest())
        return payload

    def schema(self, path):
        uri = Path(path).resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True)
        try:
            return conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY 1, 2"
            ).fetchall()
        finally:
            conn.close()

    def _cell(self, path):
        conn = sqlite3.connect(path)
        try:
            return conn.execute('SELECT samples_count, detail FROM intervals').fetchone()
        finally:
            conn.close()

    def _count(self, path):
        conn = sqlite3.connect(path)
        try:
            return conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0]
        finally:
            conn.close()

    def _write_metadata(self, path, *rows):
        conn = sqlite3.connect(path)
        try:
            conn.execute('CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            conn.executemany('INSERT OR REPLACE INTO metadata VALUES (?, ?)', rows)
            conn.commit()
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()
