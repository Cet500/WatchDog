"""Read-only consumer of a DataSaver health v1 document.

The file is the public JSON DataSaver publishes. This module does not import
DataSaver, open its database, or start a backup. A missing or damaged document
is an unknown observation, not a current success. Freshness stays unchecked
until the owner sets a threshold.
"""
import json
from datetime import timedelta
from pathlib import Path

from .model import ProbeResult, parse_stamp, utc_now


MAX_BYTES = 65536
MAX_DESTINATIONS = 16
KIND = 'datasaver.health'


class HealthError(Exception):
    def __init__(self, reason, detail):
        self.reason = reason
        self.detail = detail
        super().__init__(detail)


def assess_health(path, options, now=None):
    now = now or utc_now()
    try:
        document = read_health(path)
        if document['project_id'] != options['project_id'] or document['instance_id'] != options['instance_id']:
            raise HealthError('export_identity_mismatch', 'health identity does not match configuration')
        skew = options.get('clock_skew_seconds', 300)
        _clocks(document, now, skew)
        return _policies(document, options, now)
    except HealthError as exc:
        return ProbeResult('unknown', exc.reason, exc.detail)


def read_health(path):
    raw = _read_limited(Path(path))
    try:
        text = raw.decode('utf-8')
    except UnicodeError:
        raise HealthError('export_invalid', 'health document is not UTF-8') from None
    if text.startswith('\ufeff'):
        raise HealthError('export_invalid', 'health document must not start with a BOM')
    try:
        data = json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except ValueError:
        raise HealthError('export_invalid', 'health document is not a JSON object') from None
    if type(data) is not dict:
        raise HealthError('export_invalid', 'health document is not a JSON object')
    return _normalize(data)


def _read_limited(path):
    try:
        if path.is_symlink():
            target = path.resolve(strict=False)
            if not target.is_file():
                if not target.exists():
                    raise HealthError('export_missing', 'health document is missing')
                raise HealthError('export_invalid', 'health document is not a file')
        elif not path.exists():
            raise HealthError('export_missing', 'health document is missing')
        elif not path.is_file():
            raise HealthError('export_invalid', 'health document is not a file')
        with path.open('rb') as handle:
            raw = handle.read(MAX_BYTES + 1)
    except HealthError:
        raise
    except PermissionError:
        raise HealthError('export_access', 'health document is not readable') from None
    except OSError:
        raise HealthError('export_io', 'health document could not be read') from None
    if len(raw) > MAX_BYTES:
        raise HealthError('export_invalid', 'health document exceeds 65536 bytes')
    return raw


def _pairs(pairs):
    found = {}
    for key, value in pairs:
        if key in found:
            raise ValueError('duplicate key')
        found[key] = value
    return found


def _reject_constant(value):
    raise ValueError(value)


def _normalize(data):
    kind = data.get('kind', None)
    if 'kind' not in data or type(kind) is not str:
        raise HealthError('export_invalid', 'kind is missing')
    if kind != KIND:
        raise HealthError('export_unsupported', 'kind is not datasaver.health')
    version = data.get('version', None)
    if 'version' not in data or type(version) is not int:
        raise HealthError('export_invalid', 'version is not an integer')
    if version != 1:
        raise HealthError('export_unsupported', 'version is not 1')
    for key in (
        'project_id', 'instance_id', 'generated_at', 'last_attempt', 'last_usable',
        'last_complete', 'operation', 'destinations', 'integrity', 'restore_drill',
    ):
        if key not in data:
            raise HealthError('export_invalid', f'{key} is missing')
    destinations = data['destinations']
    if type(destinations) is not list:
        raise HealthError('export_invalid', 'destinations must be an array')
    if len(destinations) > MAX_DESTINATIONS:
        raise HealthError('export_invalid', 'destinations exceed 16')
    normalized = {
        'project_id': _identity(data['project_id'], 'project_id'),
        'instance_id': _identity(data['instance_id'], 'instance_id'),
        'generated_at': _time(data['generated_at'], 'generated_at'),
        'last_attempt': _attempt(data['last_attempt'], 'last_attempt'),
        'last_usable': _point(data['last_usable'], 'last_usable', complete_only=False),
        'last_complete': _point(data['last_complete'], 'last_complete', complete_only=True),
        'operation': _operation(data['operation']),
        'destinations': [_destination(item, index) for index, item in enumerate(destinations)],
        'integrity': _check(data['integrity'], 'integrity'),
        'restore_drill': _check(data['restore_drill'], 'restore_drill'),
    }
    ids = [item['id'] for item in normalized['destinations']]
    if len(ids) != len(set(ids)):
        raise HealthError('export_invalid', 'destination id is duplicated')
    if normalized['restore_drill']['status'] == 'passed' and not normalized['restore_drill']['scope']['run_id']:
        raise HealthError('export_invalid', 'restore_drill passed requires run_id')
    return normalized


def _identity(value, field):
    if type(value) is not str or not value.strip() or len(value) > 200 or '\x00' in value:
        raise HealthError('export_invalid', f'{field} must be a nonempty string')
    return value


def _time(value, field):
    if type(value) is not str or len(value) > 40 or 'T' not in value:
        raise HealthError('export_invalid', f'{field} must be a UTC timestamp')
    if not (value.endswith('Z') or value.endswith('+00:00')):
        raise HealthError('export_invalid', f'{field} must be a UTC timestamp')
    try:
        return parse_stamp(value)
    except ValueError:
        raise HealthError('export_invalid', f'{field} must be a UTC timestamp') from None


def _attempt(value, field):
    if value is None:
        return None
    _keys(value, field, ('run_id', 'started_at', 'finished_at', 'outcome', 'reason_code'))
    outcome = value['outcome']
    if outcome not in ('running', 'complete', 'partial', 'failed'):
        raise HealthError('export_invalid', f'{field}.outcome is invalid')
    finished = value['finished_at']
    if outcome == 'running':
        if finished is not None:
            raise HealthError('export_invalid', f'{field} running requires a null finish')
        finished_at = None
    else:
        if finished is None:
            raise HealthError('export_invalid', f'{field} requires a finish time')
        finished_at = _time(finished, f'{field}.finished_at')
    reason = value['reason_code']
    if reason is not None and (type(reason) is not str or not reason.strip() or len(reason) > 100):
        raise HealthError('export_invalid', f'{field}.reason_code is invalid')
    return {
        'run_id': _identity(value['run_id'], f'{field}.run_id'),
        'started_at': _time(value['started_at'], f'{field}.started_at'),
        'finished_at': finished_at,
        'outcome': outcome,
        'reason_code': reason,
    }


def _point(value, field, *, complete_only):
    if value is None:
        return None
    _keys(value, field, ('run_id', 'capture_finished_at', 'quality', 'core_usable'))
    allowed = ('complete',) if complete_only else ('complete', 'partial')
    if value['quality'] not in allowed or value['core_usable'] is not True:
        raise HealthError('export_invalid', f'{field} is not a usable point')
    return {
        'run_id': _identity(value['run_id'], f'{field}.run_id'),
        'capture_finished_at': _time(value['capture_finished_at'], f'{field}.capture_finished_at'),
        'quality': value['quality'],
        'core_usable': True,
    }


def _operation(value):
    if value is None:
        return None
    _keys(value, 'operation', ('kind', 'started_at', 'progress_at'))
    if type(value['kind']) is not str or not value['kind'].strip() or len(value['kind']) > 100:
        raise HealthError('export_invalid', 'operation.kind is invalid')
    progress = value['progress_at']
    return {
        'kind': value['kind'],
        'started_at': _time(value['started_at'], 'operation.started_at'),
        'progress_at': None if progress is None else _time(progress, 'operation.progress_at'),
    }


def _destination(value, index):
    field = f'destinations[{index}]'
    _keys(value, field, ('id', 'destination_instance_id', 'latest_attempt', 'last_confirmed'))
    confirmed = value['last_confirmed']
    if confirmed is not None:
        _keys(confirmed, f'{field}.last_confirmed', (
            'run_id', 'capture_finished_at', 'quality', 'core_usable', 'confirmed_at',
        ))
    point = _point(confirmed, f'{field}.last_confirmed', complete_only=False) if confirmed is not None else None
    if point is not None:
        point = dict(point)
        point['confirmed_at'] = _time(confirmed['confirmed_at'], f'{field}.last_confirmed.confirmed_at')
    return {
        'id': _identity(value['id'], f'{field}.id'),
        'destination_instance_id': _identity(value['destination_instance_id'], f'{field}.destination_instance_id'),
        'latest_attempt': _attempt(value['latest_attempt'], f'{field}.latest_attempt'),
        'last_confirmed': point,
    }


def _check(value, field):
    _keys(value, field, ('status', 'checked_at', 'scope'))
    status = value['status']
    if status not in ('unknown', 'passed', 'failed'):
        raise HealthError('export_invalid', f'{field}.status is invalid')
    if status == 'unknown':
        if value['checked_at'] is not None or value['scope'] is not None:
            raise HealthError('export_invalid', f'{field} unknown requires null time and scope')
        return {'status': 'unknown', 'checked_at': None, 'scope': None}
    if value['checked_at'] is None or value['scope'] is None:
        raise HealthError('export_invalid', f'{field} requires time and scope')
    scope = value['scope']
    _keys(scope, f'{field}.scope', ('type', 'run_id', 'destination_id', 'destination_instance_id'))
    if type(scope['type']) is not str or not scope['type'].strip() or len(scope['type']) > 100:
        raise HealthError('export_invalid', f'{field}.scope.type is invalid')
    run_id = scope['run_id']
    if run_id is not None:
        run_id = _identity(run_id, f'{field}.scope.run_id')
    destination_id = scope['destination_id']
    repository = scope['destination_instance_id']
    if (destination_id is None) != (repository is None):
        raise HealthError('export_invalid', f'{field}.scope destination is incomplete')
    if destination_id is not None:
        destination_id = _identity(destination_id, f'{field}.scope.destination_id')
        repository = _identity(repository, f'{field}.scope.destination_instance_id')
    return {
        'status': status,
        'checked_at': _time(value['checked_at'], f'{field}.checked_at'),
        'scope': {
            'type': scope['type'],
            'run_id': run_id,
            'destination_id': destination_id,
            'destination_instance_id': repository,
        },
    }


def _keys(value, field, names):
    if type(value) is not dict:
        raise HealthError('export_invalid', f'{field} must be an object')
    missing = [name for name in names if name not in value]
    if missing:
        raise HealthError('export_invalid', f'{field} is missing {missing[0]}')


def _clocks(document, now, skew):
    if isinstance(skew, bool) or not isinstance(skew, (int, float)) or skew < 0:
        raise HealthError('export_invalid', 'clock skew is invalid')
    limit = timedelta(seconds=skew)
    stamps = [document['generated_at']]
    for attempt in _attempts(document):
        stamps.append(attempt['started_at'])
        if attempt['finished_at'] is not None:
            stamps.append(attempt['finished_at'])
            if attempt['finished_at'] + limit < attempt['started_at']:
                raise HealthError('export_clock_invalid', 'attempt finish is before its start')
    for point in _points(document):
        stamps.append(point['capture_finished_at'])
    for item in document['destinations']:
        confirmed = item['last_confirmed']
        if confirmed is not None:
            stamps.append(confirmed['confirmed_at'])
            if confirmed['confirmed_at'] + limit < confirmed['capture_finished_at']:
                raise HealthError('export_clock_invalid', 'confirmation is before its capture')
    operation = document['operation']
    if operation is not None:
        stamps.append(operation['started_at'])
        if operation['progress_at'] is not None:
            stamps.append(operation['progress_at'])
    for name in ('integrity', 'restore_drill'):
        checked = document[name]['checked_at']
        if checked is not None:
            stamps.append(checked)
    horizon = now + limit
    if any(item > horizon for item in stamps):
        raise HealthError('export_clock_invalid', 'timestamp is in the future')


def _attempts(document):
    found = []
    if document['last_attempt'] is not None:
        found.append(document['last_attempt'])
    for item in document['destinations']:
        if item['latest_attempt'] is not None:
            found.append(item['latest_attempt'])
    return found


def _points(document):
    found = [document['last_usable'], document['last_complete']]
    for item in document['destinations']:
        found.append(item['last_confirmed'])
    return [item for item in found if item is not None]


def _policies(document, options, now):
    export_limit = _limit(options.get('stale_export_seconds'))
    backup_limit = _limit(options.get('stale_backup_seconds'))
    required = tuple(options.get('destinations') or ())
    usable = options.get('require_usable', False)
    complete = options.get('require_complete', False)
    integrity_methods = options.get('integrity_methods')
    restore_methods = options.get('restore_methods')
    configured = any((
        export_limit is not None, backup_limit is not None, required, usable, complete,
        integrity_methods, restore_methods,
    ))
    if export_limit is not None and (now - document['generated_at']).total_seconds() > export_limit:
        return ProbeResult('fail', 'stale_export', 'generated_at is older than the export threshold')
    if usable and document['last_usable'] is None:
        return ProbeResult('fail', 'backup_unusable', 'no usable backup point')
    if complete and document['last_complete'] is None:
        return ProbeResult('fail', 'backup_incomplete', 'no complete backup point')
    judged = []
    if backup_limit is not None:
        if document['last_usable'] is not None:
            judged.append(document['last_usable']['capture_finished_at'])
        if document['last_complete'] is not None:
            judged.append(document['last_complete']['capture_finished_at'])
    by_id = {item['id']: item for item in document['destinations']}
    selected = []
    for destination_id in required:
        item = by_id.get(destination_id)
        if item is None:
            return ProbeResult('fail', 'destination_missing', f'destination {destination_id} is absent')
        if item['last_confirmed'] is None:
            return ProbeResult('fail', 'destination_unconfirmed', f'destination {destination_id} has no confirmed point')
        selected.append(item)
        if backup_limit is not None:
            judged.append(item['last_confirmed']['capture_finished_at'])
    if backup_limit is not None and not judged:
        return ProbeResult('fail', 'backup_missing', 'no capture to judge')
    if backup_limit is not None and any((now - item).total_seconds() > backup_limit for item in judged):
        return ProbeResult('fail', 'stale_backup', 'capture_finished_at is older than the backup threshold')
    failed = _scope_result(document, options, 'integrity', integrity_methods)
    if failed is not None:
        return failed
    failed = _scope_result(document, options, 'restore', restore_methods)
    if failed is not None:
        return failed
    return ProbeResult(
        'ok',
        'health_accepted' if configured else 'health_readable',
        _detail(document, selected, export_limit, backup_limit, judged),
    )


def _limit(value):
    if value is None or value == 0:
        return None
    return value


def _scope_result(document, options, prefix, methods):
    if not methods:
        return None
    check = document['integrity' if prefix == 'integrity' else 'restore_drill']
    status = check['status']
    if status == 'failed':
        return ProbeResult('fail', f'{prefix}_failed', f'{prefix}=failed')
    if status == 'unknown':
        return ProbeResult('fail', f'{prefix}_unverified', f'{prefix}=unknown')
    scope = check['scope']
    if scope['type'] not in methods:
        return ProbeResult('fail', f'{prefix}_method', f'{prefix} method is not accepted')
    destination_id = scope['destination_id']
    current = None
    if destination_id is not None:
        current = next((item for item in document['destinations'] if item['id'] == destination_id), None)
        confirmed = None if current is None else current['last_confirmed']
        expected = None if confirmed is None else confirmed['run_id']
        mismatched = scope['run_id'] != expected
    else:
        runs = []
        if options.get('require_usable') and document['last_usable'] is not None:
            runs.append(document['last_usable']['run_id'])
        if options.get('require_complete') and document['last_complete'] is not None:
            runs.append(document['last_complete']['run_id'])
        if not runs:
            point = document['last_usable'] or document['last_complete']
            if point is not None:
                runs.append(point['run_id'])
        # A local restore must name the current local point. Remote runs are not local points.
        mismatched = not runs or any(run != scope['run_id'] for run in runs)
    # A null integrity run is repository-wide. A restore must name the point that applies to its scope.
    if prefix == 'restore' and mismatched:
        detail = 'restore run does not match the confirmed point' if destination_id is not None else 'restore run does not match the current point'
        return ProbeResult('fail', 'restore_run', detail)
    if prefix == 'integrity' and scope['run_id'] is not None and mismatched:
        detail = 'integrity run does not match the confirmed point' if destination_id is not None else 'integrity run does not match the current point'
        return ProbeResult('fail', 'integrity_run', detail)
    if destination_id is not None and (current is None or current['destination_instance_id'] != scope['destination_instance_id']):
        return ProbeResult('fail', f'{prefix}_scope', f'{prefix} scope does not match the current repository')
    return None


def _detail(document, selected, export_limit, backup_limit, judged):
    attempt = document['last_attempt']
    usable = document['last_usable']
    parts = [
        'freshness=' + ('unchecked' if export_limit is None else 'fresh'),
        'backup_freshness=' + ('unchecked' if backup_limit is None or not judged else 'fresh'),
        'attempt=' + (attempt['outcome'] if attempt is not None else 'absent'),
        'usable=' + (usable['quality'] if usable is not None else 'absent'),
        'operation=' + ('present' if document['operation'] is not None else 'absent'),
        f"integrity={document['integrity']['status']}",
        f"restore={document['restore_drill']['status']}",
    ]
    for item in selected:
        delivery = item['latest_attempt']
        parts.append(
            f"destination={item['id']};repository={item['destination_instance_id']};"
            f"delivery={delivery['outcome'] if delivery is not None else 'absent'}"
        )
    return '; '.join(parts)
