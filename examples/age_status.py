"""Trusted local JSON {status, observed_at} to adapter v1. Core checks age."""
import json
from pathlib import Path
import stat
import sys

LIMIT = 8192
STATUSES = frozenset(('ok', 'warn', 'fail', 'unknown'))


def emit(status, reason, detail='', observed_at=None):
    body = {'kind': 'watch_dog.probe', 'version': 1, 'status': status,
            'reason_code': reason, 'detail': detail}
    if observed_at is not None:
        body['observed_at'] = observed_at
    sys.stdout.write(json.dumps(body, ensure_ascii=True, allow_nan=False) + '\n')


def identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('not a regular file')
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def read_limited(path):
    before = identity(path)
    with path.open('rb') as handle:
        raw = handle.read(LIMIT + 1)
    if identity(path) != before:
        raise RuntimeError('hot')
    if len(raw) > LIMIT:
        raise ValueError('too large')
    return raw


def main(argv):
    if len(argv) != 2:
        emit('unknown', 'path_missing', 'need status file path')
        return 0
    path = Path(argv[1])
    try:
        data = json.loads(read_limited(path))
        if type(data) is not dict or data.get('status') not in STATUSES or 'observed_at' not in data:
            emit('fail', 'source_invalid', 'status JSON is incomplete')
            return 0
        emit(data['status'], 'source_ready', 'trusted status file', data['observed_at'])
    except FileNotFoundError:
        emit('fail', 'source_missing', 'status file is missing')
    except RuntimeError:
        emit('unknown', 'source_hot', 'status file changed during read')
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        emit('fail', 'source_invalid', 'status file is unreadable or damaged')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
