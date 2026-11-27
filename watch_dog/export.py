"""One-shot WatchDog export v1.

A generation is an explicit directory containing snapshot.sqlite and export.json.
The snapshot is taken with the SQLite backup API while the collector keeps
writing. Publication is a rename of a private building directory on the same
filesystem. An existing generation is never replaced. Nothing here deletes a
ready generation on a timer or invents a latest alias. Freshness of the copy
is unchecked until a consumer policy says otherwise.
"""
from datetime import timezone
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import uuid

from .model import utc_now
from .storage import connect_database


_GENERATION = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_PRODUCTS = {
    'metrics': 'watch-dog-metrics',
    'processes': 'watch-dog-processes',
}
_CONFIG_REASONS = {'generation_invalid', 'identity_invalid'}


class ExportError(Exception):
    def __init__(self, reason, detail, **facts):
        self.reason = reason
        self.detail = detail
        self.facts = facts
        super().__init__(detail)


def publish_export(source, root, generation, project_id, instance_id, *, database,
                    period_seconds=None, now=None, before_publish=None, before_copy=None,
                    deadline_seconds=120):
    started = now or utc_now()
    deadline = time.monotonic() + deadline_seconds
    generation = _generation(generation)
    project_id = _label(project_id, 'project_id')
    instance_id = _label(instance_id, 'instance_id')
    source = Path(source)
    root = Path(root)
    ready = root / generation
    # Each attempt owns its directory. Another attempt of the same name must not delete it.
    building = root / f'.building-{generation}-{uuid.uuid4().hex}'
    published = False
    try:
        if ready.exists() or ready.is_symlink():
            raise ExportError('generation_exists', 'generation already exists', ready_unchanged=True)
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir() or root.is_symlink():
            raise ExportError('publish_failed', 'export root is not a directory', ready_unchanged=True)
        _check_source(source, database, project_id)
        _make_building(building)
        snapshot = building / 'snapshot.sqlite'
        payload = _backup(source, snapshot, deadline=deadline, before_copy=before_copy)
        _private_mode(snapshot, 0o600)
        _fsync(snapshot)
        _quick_check(snapshot)
        completed = utc_now()
        if completed < started:
            completed = started
        manifest = {
            'kind': 'watchdog.export',
            'version': 1,
            'project_id': project_id,
            'instance_id': instance_id,
            'export_id': generation,
            'started_at': _stamp(started),
            'completed_at': _stamp(completed),
            'snapshot': {
                'filename': 'snapshot.sqlite',
                'bytes': len(payload),
                'sha256': hashlib.sha256(payload).hexdigest(),
            },
        }
        encoded = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8') + b'\n'
        if len(encoded) > 65536:
            raise ExportError('publish_failed', 'export manifest exceeds 65536 bytes', ready_unchanged=True)
        manifest_path = building / 'export.json'
        _write_private(manifest_path, encoded)
        _private_mode(manifest_path, 0o600)
        _fsync(manifest_path)
        _private_mode(building, 0o700)
        _fsync_dir(building)
        if before_publish is not None:
            before_publish()
        if time.monotonic() >= deadline:
            raise ExportError('snapshot_timeout', 'export deadline expired', ready_unchanged=True)
        try:
            _rename_exclusive(building, ready)
        except OSError as exc:
            # A directory rename onto the winner is EEXIST on Windows and ENOTEMPTY on Linux.
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            raise ExportError('generation_exists', 'generation already exists', ready_unchanged=True) from None
        published = True
        try:
            _fsync_dir(root)
        except OSError:
            pass
    except ExportError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise ExportError('publish_failed', 'export failed before publication', ready_unchanged=True) from exc
    finally:
        if not published:
            _discard(building)
    return _attempt(
        'complete', 'published', project_id=project_id, instance_id=instance_id,
        export_id=generation, database=database, path=str(ready),
        period_seconds=period_seconds, schedule='external',
    )


def remove_generation(root, generation):
    """Remove one published generation the owner named. No other directory is touched."""
    generation = _generation(generation)
    root = Path(root)
    ready = root / generation
    if ready.is_symlink() or not ready.is_dir():
        raise ExportError('not_ready', 'generation is not a published directory')
    if ready.parent.resolve() != root.resolve() or ready.name != generation:
        raise ExportError('not_ready', 'generation is outside the export root')
    names = sorted(item.name for item in ready.iterdir())
    if names != ['export.json', 'snapshot.sqlite']:
        raise ExportError('not_ready', 'generation contains more than the two export files')
    manifest_path = ready / 'export.json'
    snapshot = ready / 'snapshot.sqlite'
    if manifest_path.is_symlink() or snapshot.is_symlink() or not manifest_path.is_file() or not snapshot.is_file():
        raise ExportError('not_ready', 'export files must be regular files')
    try:
        raw = manifest_path.read_bytes()
        if len(raw) > 65536:
            raise ValueError
        text = raw.decode('utf-8')
        data = json.loads(text)
    except (OSError, UnicodeError, ValueError):
        raise ExportError('not_ready', 'export.json is not a readable manifest') from None
    if type(data) is not dict or data.get('kind') != 'watchdog.export' or data.get('version') != 1:
        raise ExportError('not_ready', 'export.json is not export v1')
    if data.get('export_id') != generation:
        raise ExportError('not_ready', 'export_id does not match the directory')
    private = root / f'.removing-{generation}-{uuid.uuid4().hex}'
    try:
        os.rename(ready, private)
    except OSError:
        raise ExportError('remove_failed', 'generation could not be unpublished', ready_unchanged=True) from None
    try:
        (private / 'export.json').unlink()
        (private / 'snapshot.sqlite').unlink()
        private.rmdir()
    except OSError:
        raise ExportError(
            'removal_incomplete',
            'generation left the published path but could not be deleted',
            ready_unchanged=False,
            path=str(private),
        ) from None
    return _attempt('removed', 'removed', export_id=generation, path=str(ready))


def perform_remove(root, generation):
    try:
        return remove_generation(root, generation), 0
    except ExportError as exc:
        export_id = None if exc.reason == 'generation_invalid' else generation
        return _failure(exc, export_id=export_id), _code(exc)


def perform(database, source, root, generation, project_id, instance_id, *, period_seconds=None):
    try:
        result = publish_export(
            source, root, generation, project_id, instance_id,
            database=database, period_seconds=period_seconds,
        )
        return result, 0
    except ExportError as exc:
        return _failure(exc, database=database, project_id=project_id, instance_id=instance_id, export_id=generation), _code(exc)


def _failure(exc, **known):
    facts = {key: value for key, value in {**known, **exc.facts}.items() if value is not None}
    facts.setdefault('ready_unchanged', True)
    return _attempt('failed', exc.reason, detail=exc.detail, **facts)


def _code(exc):
    return 2 if exc.reason in _CONFIG_REASONS else 3


def _attempt(outcome, reason, **facts):
    body = {
        'kind': 'watchdog.export.attempt',
        'version': 1,
        'outcome': outcome,
        'reason_code': reason,
        'freshness': 'unchecked',
    }
    body.update(facts)
    return body


def _generation(value):
    if type(value) is not str or value == 'latest' or _GENERATION.fullmatch(value) is None:
        raise ExportError('generation_invalid', 'generation must be one explicit directory name')
    return value


def _label(value, field):
    if type(value) is not str or not value.strip() or value != value.strip() or len(value) > 200:
        raise ExportError('identity_invalid', f'{field} must be a nonempty string')
    if any(ord(char) < 32 or char in '/\\' for char in value):
        raise ExportError('identity_invalid', f'{field} must be a single identity label')
    return value


def _check_source(path, database, project_id):
    if database not in ('checks', 'metrics', 'processes'):
        raise ExportError('source_mismatch', 'unknown WatchDog database')
    conn = None
    try:
        if not path.is_file():
            raise ExportError('source_unreadable', 'source database cannot be read')
        conn = connect_database(path, readonly=True)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'metadata' not in tables:
            raise ExportError('source_mismatch', 'source is not a WatchDog database')
        meta = dict(conn.execute('SELECT key, value FROM metadata'))
    except ExportError:
        raise
    except (OSError, sqlite3.Error):
        raise ExportError('source_unreadable', 'source database cannot be read') from None
    finally:
        if conn is not None:
            conn.close()
    if database == 'checks':
        if 'intervals' not in tables:
            raise ExportError('source_mismatch', 'source is not the service journal')
        if meta.get('project_id') != project_id:
            raise ExportError('identity_mismatch', 'project identity mismatch')
        return
    product = _PRODUCTS[database]
    if meta.get('product_id') != product:
        raise ExportError('source_mismatch', f'source is not the {database} database')
    if database == 'processes' and meta.get('project_id') != project_id:
        raise ExportError('identity_mismatch', 'project identity mismatch')


def _make_building(building):
    if building.exists() or building.is_symlink():
        raise ExportError('publish_failed', 'building path already exists', ready_unchanged=True)
    os.mkdir(building, 0o700)


def _rename_exclusive(source, destination):
    """Publish only when the destination path is absent, including an empty directory."""
    if os.name == 'nt':
        os.rename(source, destination)
        return
    # POSIX rename replaces an empty directory. renameat2(RENAME_NOREPLACE) does not.
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if result != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(source), None, str(destination))


def _write_private(path, payload):
    """Create the manifest exclusively and write every byte before fsync."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        view = memoryview(payload)
        while len(view):
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, 'manifest write made no progress')
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup(source, snapshot, *, deadline, before_copy=None):
    if time.monotonic() >= deadline:
        raise ExportError('snapshot_timeout', 'export deadline expired', ready_unchanged=True)
    src = connect_database(source, readonly=True)
    dst = None
    try:
        src.rollback()
        src.execute('PRAGMA busy_timeout=200')
        if before_copy is not None:
            before_copy()
        if time.monotonic() >= deadline:
            raise ExportError('snapshot_timeout', 'export deadline expired', ready_unchanged=True)
        _create_private(snapshot)
        dst = sqlite3.connect(snapshot)
        def progress(status, remaining, total):
            if time.monotonic() >= deadline:
                raise TimeoutError
        try:
            src.backup(dst, pages=1, progress=progress, sleep=0)
            dst.execute('PRAGMA journal_mode=DELETE').fetchone()
            dst.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        except TimeoutError:
            raise ExportError('snapshot_timeout', 'export deadline expired', ready_unchanged=True) from None
        finally:
            dst.close()
            dst = None
    except ExportError:
        raise
    except sqlite3.Error:
        raise ExportError('snapshot_failed', 'snapshot could not be completed', ready_unchanged=True) from None
    finally:
        if dst is not None:
            dst.close()
        src.close()
    for suffix in ('-wal', '-shm'):
        extra = Path(str(snapshot) + suffix)
        if extra.exists():
            extra.unlink()
    if any(Path(str(snapshot) + suffix).exists() for suffix in ('-wal', '-shm')):
        raise ExportError('snapshot_failed', 'snapshot still has a sidecar', ready_unchanged=True)
    return snapshot.read_bytes()


def _quick_check(snapshot):
    conn = connect_database(snapshot, readonly=True)
    try:
        row = conn.execute('PRAGMA quick_check').fetchone()
    finally:
        conn.close()
    if row is None or row[0] != 'ok':
        raise ExportError('snapshot_failed', 'snapshot failed quick_check', ready_unchanged=True)


def _discard(building):
    if building.is_symlink() or not building.exists():
        return
    if building.is_dir():
        shutil.rmtree(building, ignore_errors=True)


def _private_mode(path, mode):
    if os.name == 'nt':
        return
    os.chmod(path, mode)


def _create_private(path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)


def _fsync(path):
    # A read-only handle cannot be flushed on Windows.
    with path.open('r+b') as handle:
        os.fsync(handle.fileno())


def _fsync_dir(path):
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _stamp(value):
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
