from pathlib import Path
import sqlite3
from .config import freshness_limit
from .hours import (
    HOUR_SERIES_BUDGET_SECONDS,
    HOUR_STATUSES,
    MAX_HOUR_SERIES,
    MAX_HOUR_SERIES_ROWS,
    read_hour_counts,
    read_hour_series,
)
from .journal import ACTIVE_TRIGGER_NAME, DURATION_COLUMNS, GAP_COLUMNS, READABLE_SCHEMAS
from .model import utc_now, parse_stamp, stamp
from .storage import connect_database


def present_interval(row):
    item = dict(row)
    for column in DURATION_COLUMNS + GAP_COLUMNS + ('observed_at',):
        item.setdefault(column, None)
    if item['observed_at'] is not None:
        item['collected_at'] = item['last_checked_at']
    count, total = item.get('samples_count'), item.get('duration_sum_ms')
    if type(count) is int and count > 0 and type(total) is int:
        item['duration_avg_ms'] = total / count
    else:
        item['duration_avg_ms'] = None
    gap, period = item.get('max_gap_ms'), item.get('schedule_interval_seconds')
    if type(gap) is int and type(period) in (int, float) and period > 0:
        item['gap_deviation'] = (gap / 1000 - period) / period
    else:
        item['gap_deviation'] = None
    return item


def connect_readonly(path):
    return connect_database(path,readonly=True)


def read_snapshot(config, now=None):
    now = now or utc_now()
    result = {'kind':'watch_dog.snapshot','version':1,'project_id':config.project_id,'generated_at':stamp(now),'journal_state':'ready','checks':[]}
    latest = {}
    in_current_range = set()
    if not config.journal_path.is_file():
        result['journal_state']='missing'
    else:
        conn = None
        try:
            conn = connect_readonly(config.journal_path)
            # One deferred read transaction: metadata and every latest row share a snapshot.
            conn.isolation_level = None
            conn.execute('BEGIN')
            meta = dict(conn.execute('SELECT key,value FROM metadata'))
            if meta.get('schema_version') not in READABLE_SCHEMAS:
                result['journal_state']='unsupported'
            elif meta.get('project_id')!=config.project_id:
                result['journal_state']='identity_mismatch'
            else:
                published = _published_active_set(conn, 'active_registry' in meta)
                for spec in config.checks:
                    row = conn.execute('SELECT * FROM wd_latest_v1 WHERE check_id=? AND definition_id=?',(spec.id,spec.definition_id)).fetchone()
                    if row:
                        item = present_interval(row)
                        latest[spec.id] = item
                        if _interval_in_active_range(conn, published, spec, item):
                            in_current_range.add(spec.id)
            conn.execute('COMMIT')
        except (sqlite3.Error, ValueError):
            result['journal_state']='broken'
            latest.clear()
            in_current_range.clear()
        finally:
            if conn:
                conn.close()
    for spec in config.checks:
        row=latest.get(spec.id)
        state='missing'
        if row:
            try:
                age=(now-parse_stamp(row['last_checked_at'])).total_seconds()
                limit = freshness_limit(config, spec)
                state='clock_invalid' if age < -300 else ('fresh' if age <= limit else 'stale')
            except (AttributeError, TypeError, ValueError, OverflowError):
                state='clock_invalid'
        if row and row.get('status')=='disabled' and state=='fresh':
            state='disabled'
        if row and spec.id not in in_current_range and state in ('fresh', 'disabled'):
            state='stale'
        if row:
            state = _source_clock_state(spec, row, state, now)
        result['checks'].append({'check_id':spec.id,'observation_state':state,'last_result':row})
    return result


# Collector errors that a fresh re-check already confirmed. Source age must not
# hide them behind observation_state=stale.
def _source_clock_state(spec, row, state, now):
    """Apply opt-in command.max_age_seconds to a collector-fresh ok/warn row.

    last_checked_at is the acceptance time of the probe result, so it is the
    collected_at of this observation. Source age uses stored observed_at.
    """
    if state != 'fresh':
        return state
    if spec.kind != 'command' or 'max_age_seconds' not in spec.options:
        return state
    if row.get('status') not in ('ok', 'warn'):
        return state
    observed = row.get('observed_at')
    if not observed:
        # A recorded success without a source time cannot prove this limit.
        return 'stale'
    try:
        observed_at = parse_stamp(observed)
        collected_at = parse_stamp(row['last_checked_at'])
        source_age = (now - observed_at).total_seconds()
        collected_skew = (observed_at - collected_at).total_seconds()
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return 'clock_invalid'
    if source_age < 0 or collected_skew > 0:
        return 'clock_invalid'
    if source_age > spec.options['max_age_seconds']:
        return 'stale'
    return state


def _published_active_set(conn, marked):
    # None means pre-publication. An empty dict is a real empty set, or a
    # published registry that cannot safely attest to its latest results.
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE (type='table' AND name='active_checks') "
        "OR (type='trigger' AND name=?)", (ACTIVE_TRIGGER_NAME,),
    )}
    if 'active_checks' not in names:
        return {} if marked else None
    published = {}
    for row in conn.execute('SELECT check_id, definition_id, after_id FROM active_checks'):
        published[row['check_id']] = {
            'definition_id': row['definition_id'],
            'after_id': int(row['after_id']),
        }
    # Empty table without the marker is still unpublished: import_legacy and the
    # DDL-before-publish window create objects and leave the collector set unset.
    # A published empty collector keeps active_registry and must hide old rows.
    if not published and not marked:
        return None
    return published if ACTIVE_TRIGGER_NAME in names else {}


def _latest_before_publication(conn, check_id, after_id):
    """Check for a later non-imported definition without scanning unrelated ids."""
    if conn.execute("SELECT 1 FROM intervals WHERE id>? LIMIT 1", (after_id,)).fetchone() is None:
        return True
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='check_definition'").fetchone():
        # One index seek per definition, not per interval. Limit seeks on
        # unusual journals with frequent definition changes, then use rowids.
        previous = None
        for _ in range(64):
            predicate = '' if previous is None else 'AND definition_id>? '
            params = (check_id,) if previous is None else (check_id, previous)
            row = conn.execute(
                'SELECT definition_id FROM intervals WHERE check_id=? '
                + predicate + 'ORDER BY definition_id LIMIT 1', params,
            ).fetchone()
            if row is None:
                return True
            previous = row[0]
            if not isinstance(previous, str):
                return False
            if not previous.startswith('legacy:') and conn.execute(
                'SELECT 1 FROM intervals WHERE check_id=? AND definition_id=? AND id>? LIMIT 1',
                (check_id, previous, after_id),
            ).fetchone():
                return False
    return conn.execute(
        "SELECT 1 FROM intervals NOT INDEXED WHERE id>? AND check_id=? "
        "AND definition_id NOT GLOB 'legacy:*' LIMIT 1", (after_id, check_id),
    ).fetchone() is None


def _interval_in_active_range(conn, published, spec, item):
    if published is None:
        return _latest_before_publication(conn, spec.id, item['id'])
    info = published.get(spec.id)
    if info is None or info['definition_id'] != spec.definition_id:
        return False
    return item['id'] > info['after_id']


COMPACT_STATUSES = frozenset({'ok', 'warn', 'fail', 'disabled', 'unknown'})


def _valid_stamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parse_stamp(value)
    except (ValueError, OverflowError, OSError):
        return None
    return value


def compact_snapshot(config, now=None):
    """Current checks as a short versioned JSON for an operator panel."""
    snapshot = read_snapshot(config, now)
    by_id = {item['check_id']: item for item in snapshot['checks']}
    checks = []
    for spec in config.checks:
        item = by_id[spec.id]
        last = item['last_result']
        state = item['observation_state']
        status = None
        checked_at = None
        if last is not None:
            checked_at = _valid_stamp(last.get('last_checked_at'))
            if state in ('fresh', 'disabled') and last.get('status') in COMPACT_STATUSES:
                status = last['status']
        checks.append({
            'check_id': spec.id,
            'definition_id': spec.definition_id,
            'observation_state': state,
            'status': status,
            'last_checked_at': checked_at,
        })
    return {
        'kind': 'watch_dog.compact',
        'version': 1,
        'project_id': config.project_id,
        'generated_at': snapshot['generated_at'],
        'journal_state': snapshot['journal_state'],
        'checks': checks,
    }


def read_history(path, check_id=None, since=None, until=None, limit=1000, before_id=None):
    if not isinstance(limit,int) or not 1 <= limit <= 10000:
        raise ValueError('history limit must be 1..10000')
    if not Path(path).is_file():
        return {'kind':'watch_dog.history','version':1,'journal_state':'missing','intervals':[]}
    conn=connect_readonly(path)
    try:
        meta=dict(conn.execute('SELECT key,value FROM metadata'))
        if meta.get('schema_version') not in READABLE_SCHEMAS:
            raise ValueError('unsupported schema')
        where, params=[], []
        for column, op, value in [('check_id','=',check_id),('last_checked_at','>=',stamp(since) if since else None),('first_checked_at','<',stamp(until) if until else None),('id','<',before_id)]:
            if value is not None:
                where.append(f'{column} {op} ?'); params.append(value)
        sql='SELECT * FROM wd_intervals_v1' + (' WHERE '+' AND '.join(where) if where else '') + ' ORDER BY id DESC LIMIT ?'
        rows=[present_interval(r) for r in conn.execute(sql,params+[limit])]
        return {'kind':'watch_dog.history','version':1,'project_id':meta['project_id'],'journal_state':'ready','intervals':rows,'next_before_id':rows[-1]['id'] if len(rows)==limit else None}
    finally:
        conn.close()
