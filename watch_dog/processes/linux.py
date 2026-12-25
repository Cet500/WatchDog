"""Linux cgroup helpers and systemd service generations.

A running generation is ActiveState active or reloading plus InvocationID.
That id separates two activations in the same second. ActiveEnterTimestamp
alone has one-second resolution and is not the generation. A stopped unit is
confirmed down. Active without an id, or output that is not a service record,
is an unavailable lookup and does not close a run.
"""
from datetime import datetime, timezone
import subprocess


def unit_from_cgroup(text):
    unit = None
    for line in (text or '').splitlines():
        payload = line.split(':', 2)[-1]
        for part in payload.split('/'):
            if part.endswith('.service'):
                unit = part
    return unit


_DOWN_STATES = frozenset({'inactive', 'failed', 'dead'})
_RUNNING_STATES = frozenset({'active', 'reloading'})


def parse_service_show(text):
    """Return ('running', invocation_id), ('down', None), or ('invalid', None)."""
    fields = {}
    for line in (text or '').splitlines():
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        fields[key.strip()] = value.strip()
    state = fields.get('ActiveState')
    if not state:
        return 'invalid', None
    if state in _DOWN_STATES:
        return 'down', None
    if state in _RUNNING_STATES and _invocation_id(fields.get('InvocationID', '')):
        return 'running', _invocation_id(fields.get('InvocationID', ''))
    return 'invalid', None


def _invocation_id(value):
    token = (value or '').strip()
    compact = token.replace('-', '')
    if len(compact) != 32 or any(character not in '0123456789abcdefABCDEF' for character in compact):
        return None
    if compact.strip('0') == '':
        return None
    return token.lower()


def parse_active_enter(text):
    """Parse an ActiveEnterTimestamp value under LC_ALL=C and TZ=UTC."""
    raw = (text or '').strip()
    if not raw or raw.lower() in {'n/a', '0'}:
        return None
    parts = raw.split()
    if len(parts) < 4 or parts[-1] != 'UTC':
        return None
    try:
        parsed = datetime.strptime(' '.join(parts[1:3]), '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None
    return int(parsed.replace(tzinfo=timezone.utc).timestamp() * 1_000_000)


class SystemctlServices:
    def lookup(self, units, timeout):
        from .sources import ServiceReport
        starts = {}
        main_pids = {}
        control_groups = {}
        invalid = False
        failed = False
        per_call = max(timeout, 1)
        for unit in units:
            try:
                completed = subprocess.run(
                    ['systemctl', 'show', unit, '-p', 'ActiveState', '-p', 'InvocationID',
                     '-p', 'ActiveEnterTimestamp', '-p', 'MainPID', '-p', 'ControlGroup'],
                    capture_output=True, text=True, timeout=per_call, check=False,
                    env=_utc_env())
            except (OSError, subprocess.TimeoutExpired):
                failed = True
                break
            if completed.returncode != 0 and not completed.stdout.strip():
                failed = True
                break
            kind, token = parse_service_show(completed.stdout)
            if kind == 'invalid':
                invalid = True
                continue
            if kind == 'down':
                starts[unit] = None
            else:
                starts[unit] = (token, parse_active_enter(_field(completed.stdout, 'ActiveEnterTimestamp')))
                pid = _field(completed.stdout, 'MainPID')
                if pid.isdecimal() and int(pid) > 0:
                    main_pids[unit] = int(pid)
                group = _field(completed.stdout, 'ControlGroup')
                if group:
                    control_groups[unit] = group
        if failed:
            # Keep units already confirmed. A later timeout is not a stop of those runs
            # and must not drop their ControlGroup before io.stat is read.
            # A lookup that confirmed no unit is unavailable and must not carry a
            # leftover start, MainPID, or ControlGroup from this or an earlier poll.
            if not starts:
                return ServiceReport(
                    'unavailable', {}, 'service_lookup_failed', {}, {})
            return ServiceReport(
                'partial', starts, 'service_lookup_failed', main_pids, control_groups)
        if invalid:
            if not starts:
                return ServiceReport(
                    'unavailable', {}, 'service_lookup_invalid', {}, {})
            return ServiceReport(
                'partial', starts, 'service_lookup_invalid', main_pids, control_groups)
        return ServiceReport('ok', starts, None, main_pids, control_groups)


def _field(text, name):
    for line in (text or '').splitlines():
        if line.startswith(name + '='):
            return line.split('=', 1)[1].strip()
    return ''


def _utc_env():
    import os
    env = os.environ.copy()
    env['LC_ALL'] = 'C'
    env['TZ'] = 'UTC'
    return env
