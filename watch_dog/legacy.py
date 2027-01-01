"""Explicit, repeatable migration. Never modifies the legacy source."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from .config import Config, CheckSpec, number, text
from .journal import Journal
from .lock import WriterLock
from .model import ProbeResult
from .reader import connect_readonly


def import_legacy(source,target,*,project_id,source_id,interval_seconds=300,gap_seconds=600,dry_run=False):
    source,target=Path(source).resolve(),Path(target).resolve()
    text(project_id,'project_id'); text(source_id,'source_id')
    number(interval_seconds,'interval_seconds'); number(gap_seconds,'gap_seconds')
    if gap_seconds<interval_seconds: raise ValueError('gap must be >= interval')
    if source==target or (target.exists() and source.exists() and source.samefile(target)):
        raise ValueError('source and target must be different files')
    conn=connect_readonly(source)
    lock=None; journal=None
    report={'read':0,'valid':0,'imported':0,'skipped':0,'rejected':0,'conflicts':0,'issues':[],'dry_run':dry_run}
    def issue(row_id,reason):
        if len(report['issues'])<100:
            report['issues'].append({'row_id':row_id,'reason':reason})
    try:
        conn.execute('BEGIN')
        cols={row['name'] for row in conn.execute('PRAGMA table_info(service_checks)')}
        base={'id','service_id','ok','detail','checked_at'}
        if not base <= cols or bool('status' in cols)!=bool('latency_ms' in cols):
            raise ValueError('unsupported legacy schema')
        extended='status' in cols
        fields=['id','service_id','ok','detail','checked_at']+(['status','latency_ms'] if extended else [])
        if not dry_run:
            lock=WriterLock(target); lock.__enter__()
            journal=Journal(Config(project_id,target,interval_seconds,gap_seconds,()), publish_active=False)
        for row in conn.execute('SELECT '+','.join(fields)+' FROM service_checks ORDER BY id'):
            report['read']+=1
            raw=dict(row); rid=raw['id']
            try:
                if type(rid) is not int or type(raw['ok']) is not int or raw['ok'] not in (0,1):
                    raise ValueError('invalid id/ok')
                text(raw['service_id'],'service_id')
                if not isinstance(raw['detail'],str) or not isinstance(raw['checked_at'],str):
                    raise ValueError('invalid detail/date')
                at=datetime.fromisoformat(raw['checked_at'].replace('Z','+00:00'))
                if at.tzinfo is None: at=at.replace(tzinfo=timezone.utc)
                status=raw['status'] if extended else ('ok' if raw['ok'] else 'fail')
                if status not in ('ok','warn','fail') or bool(raw['ok'])!=(status!='fail'):
                    raise ValueError('inconsistent status')
                latency=raw.get('latency_ms')
                if latency is not None and (type(latency) is not int or latency<0):
                    raise ValueError('invalid latency')
                raw_json=json.dumps(raw,ensure_ascii=False,sort_keys=True,allow_nan=False)
                digest=hashlib.sha256(raw_json.encode()).hexdigest()
            except (ValueError,TypeError,OverflowError):
                report['rejected']+=1; issue(rid,'invalid_legacy_row'); continue
            report['valid']+=1
            if dry_run: continue
            old=journal.conn.execute('SELECT digest FROM imports WHERE source_id=? AND row_id=?',(source_id,rid)).fetchone()
            if old:
                if old['digest']==digest: report['skipped']+=1
                else: report['conflicts']+=1; issue(rid,'source_row_changed')
                continue
            definition='legacy:'+hashlib.sha256(json.dumps([source_id,interval_seconds,gap_seconds]).encode()).hexdigest()
            spec=CheckSpec(raw['service_id'],'legacy',True,5,None,definition,{})
            reason='legacy_'+hashlib.sha256(raw['detail'].encode()).hexdigest()[:24]
            try:
                journal.record(spec,ProbeResult(status,reason,raw['detail'][:2000]),at,latency,commit=False)
                journal.conn.execute('INSERT INTO imports VALUES(?,?,?,?)',(source_id,rid,digest,raw_json))
                journal.conn.commit(); report['imported']+=1
            except BaseException:
                journal.conn.rollback(); raise
        return report
    finally:
        conn.close()
        if journal: journal.close()
        if lock: lock.__exit__(None,None,None)
