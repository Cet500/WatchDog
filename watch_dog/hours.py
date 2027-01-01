"""UTC-hour sample counts from stored intervals. Read-only, no schema changes."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import time

from .journal import READABLE_SCHEMAS
from .model import parse_stamp, stamp

HOUR_STATUSES = ('ok', 'warn', 'fail', 'disabled', 'unknown')
MAX_HOUR_SERIES = 337
MAX_HOUR_SERIES_ROWS = 100000
HOUR_SERIES_BUDGET_SECONDS = 5.0
_STAMP_GLOB = (
    '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T'
    '[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
)
_BUSY_TIMEOUT_MS = 2000


def _connect_readonly(path):
    # reader imports this module; resolve connect_readonly at call time.
    from .reader import connect_readonly
    return connect_readonly(path)


def _aligned(value, label):
    if isinstance(value, str):
        value = parse_stamp(value)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f'{label} must be a timezone-aware datetime or UTC stamp')
    aligned = value.astimezone(timezone.utc)
    if aligned.minute or aligned.second or aligned.microsecond:
        raise ValueError(f'{label} must be aligned to a UTC hour')
    return aligned


def _hour_floor(moment):
    return moment.replace(minute=0, second=0, microsecond=0)


def _window(since, until):
    start = _aligned(since, 'since')
    end = _aligned(until, 'until')
    if end <= start:
        raise ValueError('until must be after since')
    hours = int((end - start).total_seconds() // 3600)
    if hours < 1 or hours > MAX_HOUR_SERIES:
        raise ValueError(f'hour series window must be 1..{MAX_HOUR_SERIES} UTC hours')
    return start, end, hours


def _canonical(column):
    return f"length({column})=27 AND {column} GLOB '{_STAMP_GLOB}'"


def _clock_text(column):
    # Canonical stamps keep date and clock in fixed ASCII positions.
    return f"(substr({column},1,10)||' '||substr({column},12,8))"


def _trusted_stamp(column):
    # Only canonical UTC labels are comparable as text. Cut microseconds here so
    # 23:59:59.999999Z stays in the same clock second. datetime() rolls impossible
    # days forward, so require a '+0 seconds' round-trip; reject NULL and year 0000.
    clock = _clock_text(column)
    return (
        f"({_canonical(column)}) AND {clock} IS NOT NULL AND "
        f"substr({column},1,4)<>'0000' AND "
        f"datetime({clock}, '+0 seconds') IS {clock}"
    )


def _trusted_interval():
    # GLOB length alone still accepts impossible clocks, reverse bounds and zero dates.
    first_ok = _trusted_stamp('first_checked_at')
    last_ok = _trusted_stamp('last_checked_at')
    return (
        f'({first_ok}) AND ({last_ok}) AND last_checked_at >= first_checked_at'
    )


def _overlap_clause():
    # Parentheses keep check_id/definition_id filters applied to damaged stamps.
    # Text bounds are safe only for trusted ordered UTC intervals.
    trusted = _trusted_interval()
    return (
        f'((({trusted}) AND last_checked_at >= ? AND first_checked_at < ?) OR NOT ({trusted}))'
    )


def _counts_payload(*, journal_state, hour_start, hour_end, precision, reason, groups, project_id=None):
    result = {
        'kind': 'watch_dog.hour_counts',
        'version': 1,
        'journal_state': journal_state,
        'hour_start': stamp(hour_start),
        'hour_end': stamp(hour_end),
        'precision': precision,
        'reason': reason,
        'groups': groups,
    }
    if project_id is not None:
        result['project_id'] = project_id
    return result


def _series_payload(*, journal_state, since, until, precision, reason, hours, project_id=None):
    result = {
        'kind': 'watch_dog.hour_series',
        'version': 1,
        'journal_state': journal_state,
        'since': stamp(since),
        'until': stamp(until),
        'precision': precision,
        'reason': reason,
        'hours': hours,
    }
    if project_id is not None:
        result['project_id'] = project_id
    return result


def _mark_hour(unknown, hour, key, reason):
    slot = unknown.setdefault(hour, {})
    if key not in slot:
        slot[key] = reason


def _hour_index(moment, start):
    return int((_hour_floor(moment) - start).total_seconds() // 3600)


def _limit_payload(start, end, stored_project, reason):
    return _series_payload(
        journal_state='ready', since=start, until=end,
        precision='unknown', reason=reason, hours=None, project_id=stored_project,
    )


def read_hour_series(path, since, until, check_id=None, definition_id=None, project_id=None):
    """Sum stored samples_count by UTC hour for a bounded half-open window."""
    start, end, hour_count = _window(since, until)
    if not Path(path).is_file():
        return _series_payload(
            journal_state='missing', since=start, until=end,
            precision='unknown', reason='journal_missing', hours=None,
        )
    hours = [start + timedelta(hours=index) for index in range(hour_count)]
    conn = None
    previous = None
    deadline = time.monotonic() + HOUR_SERIES_BUDGET_SECONDS

    def _over_budget():
        return 1 if time.monotonic() > deadline else 0

    try:
        conn = _connect_readonly(path)
        previous = conn.isolation_level
        conn.isolation_level = None
        conn.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
        conn.set_progress_handler(_over_budget, 1000)
        conn.execute('BEGIN')
        try:
            meta = dict(conn.execute('SELECT key,value FROM metadata'))
            if meta.get('schema_version') not in READABLE_SCHEMAS:
                raise ValueError('unsupported schema')
            stored_project = meta.get('project_id')
            if project_id is not None and stored_project != project_id:
                conn.execute('COMMIT')
                return _series_payload(
                    journal_state='identity_mismatch', since=start, until=end,
                    precision='unknown', reason='identity_mismatch', hours=None,
                    project_id=stored_project,
                )
            where, params = [], []
            if check_id is not None:
                where.append('check_id = ?')
                params.append(check_id)
            if definition_id is not None:
                where.append('definition_id = ?')
                params.append(definition_id)
            # Text bounds alone can hide a damaged stamp such as 'not-a-stamp'.
            # Keep canonical overlap plus rows whose stamps are not canonical.
            where.append(_overlap_clause())
            params.extend([stamp(start), stamp(end)])
            sql = (
                'SELECT check_id, definition_id, status, first_checked_at, last_checked_at, samples_count '
                'FROM wd_intervals_v1 WHERE ' + ' AND '.join(where)
            )
            tallies = {}
            hour_unknown = {}
            window_unknown = {}
            spans = {}
            scanned = 0
            try:
                for row in conn.execute(sql, params):
                    scanned += 1
                    if scanned > MAX_HOUR_SERIES_ROWS or time.monotonic() > deadline:
                        conn.execute('COMMIT')
                        return _limit_payload(
                            start, end, stored_project,
                            'scan_limit' if scanned > MAX_HOUR_SERIES_ROWS else 'read_timeout',
                        )
                    if check_id is not None and row['check_id'] != check_id:
                        continue
                    if definition_id is not None and row['definition_id'] != definition_id:
                        continue
                    key = (row['check_id'], row['definition_id'])
                    try:
                        first = parse_stamp(row['first_checked_at'])
                        last = parse_stamp(row['last_checked_at'])
                    except (TypeError, ValueError, AttributeError, OverflowError):
                        window_unknown.setdefault(key, 'unreadable_timestamp')
                        continue
                    if last < first:
                        window_unknown.setdefault(key, 'unreadable_timestamp')
                        continue
                    if last < start or first >= end:
                        continue
                    first_hour = _hour_floor(first)
                    last_hour = _hour_floor(last)
                    if first_hour != last_hour:
                        first_idx = _hour_index(first, start)
                        last_idx = _hour_index(last, start)
                        if first_idx < 0:
                            first_idx = 0
                        if last_idx >= hour_count:
                            last_idx = hour_count - 1
                        if first_idx <= last_idx:
                            spans.setdefault(key, []).append((first_idx, last_idx))
                        continue
                    if first_hour < start or first_hour >= end:
                        continue
                    if key in window_unknown:
                        continue
                    status, count = row['status'], row['samples_count']
                    if status not in HOUR_STATUSES or type(count) is not int or count < 0:
                        _mark_hour(hour_unknown, first_hour, key, 'unreadable_interval')
                        continue
                    if key in hour_unknown.get(first_hour, {}):
                        continue
                    bucket = tallies.setdefault(first_hour, {}).setdefault(
                        key, {status_name: 0 for status_name in HOUR_STATUSES},
                    )
                    bucket[status] += count
            except sqlite3.OperationalError:
                if time.monotonic() > deadline:
                    try:
                        conn.execute('COMMIT')
                    except sqlite3.Error:
                        pass
                    return _limit_payload(start, end, stored_project, 'read_timeout')
                raise
            for key, ranges in spans.items():
                if key in window_unknown:
                    continue
                for first_idx, last_idx in ranges:
                    for index in range(first_idx, last_idx + 1):
                        _mark_hour(hour_unknown, hours[index], key, 'interval_spans_utc_hour')
            projected = 0
            hour_keys = []
            for hour in hours:
                keys = set(tallies.get(hour, {})) | set(hour_unknown.get(hour, {})) | set(window_unknown)
                projected += len(keys)
                if projected > MAX_HOUR_SERIES_ROWS:
                    conn.execute('COMMIT')
                    return _limit_payload(start, end, stored_project, 'scan_limit')
                hour_keys.append(keys)
            series = []
            series_reason = None
            series_unknown = False
            for hour, keys in zip(hours, hour_keys):
                groups = []
                hour_reason = None
                for key in sorted(keys):
                    check, definition = key
                    reason = window_unknown.get(key) or hour_unknown.get(hour, {}).get(key)
                    if reason is not None:
                        groups.append({
                            'check_id': check,
                            'definition_id': definition,
                            'precision': 'unknown',
                            'reason': reason,
                            'counts': None,
                            'samples_count': None,
                        })
                        if hour_reason is None:
                            hour_reason = reason
                    else:
                        counts = tallies[hour][key]
                        groups.append({
                            'check_id': check,
                            'definition_id': definition,
                            'precision': 'exact',
                            'reason': None,
                            'counts': counts,
                            'samples_count': sum(counts.values()),
                        })
                precision = 'unknown' if hour_reason is not None else 'exact'
                series.append({
                    'hour_start': stamp(hour),
                    'hour_end': stamp(hour + timedelta(hours=1)),
                    'precision': precision,
                    'reason': hour_reason,
                    'groups': groups,
                })
                if precision != 'exact':
                    series_unknown = True
                    if series_reason is None:
                        series_reason = hour_reason
                    elif series_reason != hour_reason:
                        series_reason = 'partial_unknown'
            conn.execute('COMMIT')
            return _series_payload(
                journal_state='ready', since=start, until=end,
                precision='unknown' if series_unknown else 'exact',
                reason=None if not series_unknown else series_reason,
                hours=series, project_id=stored_project,
            )
        except BaseException:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            raise
    finally:
        if conn is not None:
            try:
                conn.set_progress_handler(None, 0)
            except sqlite3.Error:
                pass
            if previous is not None:
                conn.isolation_level = previous
            conn.close()


def read_hour_counts(path, hour, check_id=None, definition_id=None, project_id=None):
    """One-hour adapter over read_hour_series. Unknown hours keep groups=None."""
    start = _aligned(hour, 'hour')
    end = start + timedelta(hours=1)
    series = read_hour_series(
        path, start, end, check_id=check_id, definition_id=definition_id, project_id=project_id,
    )
    stored_project = series.get('project_id')
    if series['journal_state'] != 'ready' or not series.get('hours'):
        return _counts_payload(
            journal_state=series['journal_state'], hour_start=start, hour_end=end,
            precision='unknown', reason=series['reason'], groups=None,
            project_id=stored_project,
        )
    bucket = series['hours'][0]
    if bucket['precision'] != 'exact':
        return _counts_payload(
            journal_state='ready', hour_start=start, hour_end=end,
            precision='unknown', reason=bucket['reason'], groups=None,
            project_id=stored_project,
        )
    groups = [
        {
            'check_id': item['check_id'],
            'definition_id': item['definition_id'],
            'counts': item['counts'],
            'samples_count': item['samples_count'],
        }
        for item in bucket['groups']
    ]
    return _counts_payload(
        journal_state='ready', hour_start=start, hour_end=end,
        precision='exact', reason=None, groups=groups, project_id=stored_project,
    )
