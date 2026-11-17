"""Explicit acceptance of a preinstalled TEST unit on a real Linux/systemd host.

Never installs a unit, changes OS settings, or touches a site's service.
The caller explicitly selects a watch-dog-acceptance-*.service fixture.
"""
import argparse
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import platform
import re
import signal
import sqlite3
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from watch_dog.config import load_config
from watch_dog.journal import READABLE_SCHEMAS
from watch_dog.reader import connect_readonly
from tools.live_stack import EnvironmentBlocked


def validate_target(unit,project_id,journal_path,expected_journal,cmdline,expected_config):
    if not re.fullmatch(r'watch-dog-acceptance-[a-zA-Z0-9_-]+\.service',unit):
        raise EnvironmentBlocked('only an explicitly named acceptance test unit is permitted')
    if not project_id.startswith('acceptance-'):
        raise EnvironmentBlocked('only an acceptance-* fixture project is permitted')
    if Path(journal_path).resolve()!=Path(expected_journal).resolve():
        raise EnvironmentBlocked('config and expected journal do not match')
    # Deliberately support only exact fixture forms, not argparse's aliases,
    # abbreviations, repeated flags or relative paths resolved from another cwd.
    is_module=len(cmdline)==6 and cmdline[1:5]==['-m','watch_dog','run','--config']
    is_entry=(len(cmdline)==4 and Path(cmdline[0]).name=='watch-dog' and cmdline[1:3]==['run','--config']) or (
        len(cmdline)==5 and Path(cmdline[1]).name=='watch-dog' and cmdline[2:4]==['run','--config'])
    if not (is_module or is_entry):
        raise EnvironmentBlocked('MainPID is not the expected WatchDog daemon')
    if not Path(cmdline[-1]).is_absolute() or Path(cmdline[-1]).resolve()!=Path(expected_config).resolve():
        raise EnvironmentBlocked('actual process must use the unique absolute test config path')


def wait_for_progress(pid,read_count,read_pid,is_active,timeout=45):
    baseline=read_count()
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if read_pid()!=pid:
            raise RuntimeError('replacement process changed again before recording observations')
        current=read_count()
        if current>baseline and is_active():
            return baseline,current
        time.sleep(.01 if timeout<1 else .25)
    raise RuntimeError('replacement process did not produce a later observation')


def smoke(unit,config_path,journal_path,timeout=45):
    if platform.system()!='Linux' or not Path('/run/systemd/system').is_dir():
        raise EnvironmentBlocked('a real Linux/systemd host is required; a plain Linux container is not this gate')
    if not unit or not config_path or not journal_path:
        raise EnvironmentBlocked('explicit --unit, --config and --journal are required')
    cfg=load_config(config_path,require_runtime=False)
    if cfg.interval_seconds>5:
        raise EnvironmentBlocked('acceptance fixture must use a <=5 second interval')
    if not hasattr(os,'pidfd_open') or not hasattr(signal,'pidfd_send_signal'):
        raise EnvironmentBlocked('pidfd support is required for identity-safe test signaling')
    def prop(name):
        proc=subprocess.run(['systemctl','show',unit,'--property='+name,'--value'],capture_output=True,text=True,timeout=10)
        if proc.returncode:
            raise EnvironmentBlocked('cannot inspect the requested test unit')
        return proc.stdout.strip()
    if prop('ActiveState')!='active' or prop('Restart') not in ('always','on-failure'):
        raise EnvironmentBlocked('fixture must already be active with restart enabled')
    if prop('KillMode')!='control-group':
        raise EnvironmentBlocked('fixture must use KillMode=control-group')
    pid=int(prop('MainPID') or 0)
    if pid<=1:
        raise EnvironmentBlocked('test unit has no eligible MainPID')
    cmdline=Path(f'/proc/{pid}/cmdline').read_bytes().decode().rstrip('\0').split('\0')
    validate_target(unit,cfg.project_id,cfg.journal_path,journal_path,cmdline,config_path)
    def count():
        conn=connect_readonly(cfg.journal_path)
        try:
            meta=dict(conn.execute('SELECT key,value FROM metadata'))
            if meta.get('project_id')!=cfg.project_id or meta.get('schema_version') not in READABLE_SCHEMAS:
                raise EnvironmentBlocked('test journal identity/schema does not match')
            return conn.execute('SELECT COALESCE(SUM(samples_count),0) FROM intervals').fetchone()[0]
        finally: conn.close()
    baseline=count()
    if baseline<1:
        raise EnvironmentBlocked('fixture has not recorded its initial observations')
    # pidfd binds the signal to this process instance even if the integer PID is reused.
    fd=os.pidfd_open(pid,0)
    try:
        if int(prop('MainPID') or 0)!=pid:
            raise EnvironmentBlocked('test unit restarted before the test signal')
        again=Path(f'/proc/{pid}/cmdline').read_bytes().decode().rstrip('\0').split('\0')
        validate_target(unit,cfg.project_id,cfg.journal_path,journal_path,again,config_path)
        signal.pidfd_send_signal(fd,signal.SIGKILL)
    finally: os.close(fd)
    try:
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            new_pid=int(prop('MainPID') or 0)
            if new_pid>1 and new_pid!=pid and prop('ActiveState')=='active':
                actual=Path(f'/proc/{new_pid}/cmdline').read_bytes().decode().rstrip('\0').split('\0')
                validate_target(unit,cfg.project_id,cfg.journal_path,journal_path,actual,config_path)
                new_baseline,after=wait_for_progress(new_pid,count,lambda:int(prop('MainPID') or 0),
                    lambda:prop('ActiveState')=='active',max(.1,deadline-time.monotonic()))
                return {'status':'PASS','unit':unit,'old_pid':pid,'new_pid':new_pid,
                    'samples_before':baseline,'replacement_baseline':new_baseline,'samples_after':after,
                    'scope':'Real systemd automatic restart and subsequent persisted observation; service lifecycle tested separately by live suite'}
            time.sleep(.25)
    except (EnvironmentBlocked,OSError,ValueError,sqlite3.Error) as exc:
        raise RuntimeError('restart test was attempted but observation failed: '+type(exc).__name__) from None
    raise RuntimeError('fixture did not restart and persist a new observation before the deadline')


def evidence(unit,config,journal,output):
    output=Path(output); output.mkdir(parents=True,exist_ok=True)
    report={'status':'BLOCKED','tests_run':0,'skipped':[],'platform':platform.platform(),
        'generated_at':datetime.now(timezone.utc).isoformat()}
    try:
        report.update(smoke(unit,config,journal))
        report['tests_run']=1
    except (EnvironmentBlocked,OSError,ValueError,sqlite3.Error) as exc:
        report['reason']=f'{type(exc).__name__}: {exc}'
    except Exception as exc:
        report.update(status='FAIL',reason=f'{type(exc).__name__}: {exc}')
    (output/'manifest.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report))
    return {'PASS':0,'FAIL':1,'BLOCKED':2}[report['status']]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--unit',required=True); parser.add_argument('--config',required=True)
    parser.add_argument('--journal',required=True); parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    return evidence(args.unit,args.config,args.journal,args.output)


if __name__=='__main__': raise SystemExit(main())
