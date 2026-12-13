from pathlib import Path
import sqlite3
from .config import freshness_limit
from .journal import DURATION_COLUMNS, GAP_COLUMNS, READABLE_SCHEMAS
from .model import utc_now, parse_stamp, stamp
from .storage import connect_database


def present_interval(row):
    item = dict(row)
    for column in DURATION_COLUMNS + GAP_COLUMNS:
        item.setdefault(column, None)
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
    if not config.journal_path.is_file():
        result['journal_state']='missing'
    else:
        conn = None
        try:
            conn = connect_readonly(config.journal_path)
            meta = dict(conn.execute('SELECT key,value FROM metadata'))
            if meta.get('schema_version') not in READABLE_SCHEMAS:
                result['journal_state']='unsupported'
            elif meta.get('project_id')!=config.project_id:
                result['journal_state']='identity_mismatch'
            else:
                for spec in config.checks:
                    row = conn.execute('SELECT * FROM wd_latest_v1 WHERE check_id=? AND definition_id=?',(spec.id,spec.definition_id)).fetchone()
                    if row:
                        latest[spec.id] = present_interval(row)
        except (sqlite3.Error, ValueError):
            result['journal_state']='broken'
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
            except ValueError:
                state='clock_invalid'
        if row and row.get('status')=='disabled' and state=='fresh':
            state='disabled'
        result['checks'].append({'check_id':spec.id,'observation_state':state,'last_result':row})
    return result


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
