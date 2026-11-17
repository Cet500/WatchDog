from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import threading
import time
from .bounded import run_bounded
from .checks import safe_probe
from .journal import Journal
from .lock import WriterLock
from .log import ObserverLog
from .model import ProbeResult, utc_now


def _summary(results):
    counts={}
    for item in results:
        counts[item['status']]=counts.get(item['status'],0)+1
    return ' '.join(f'{name}={counts[name]}' for name in sorted(counts)) or 'recorded=0'


def child_env(spec):
    keys={'PATH','SYSTEMROOT','WINDIR','TEMP','TMP','LANG','LC_ALL','HOME','USERPROFILE'}
    keys.update(spec.options.get('env',[]))
    if spec.options.get('password_env'): keys.add(spec.options['password_env'])
    env={k:v for k,v in os.environ.items() if k in keys}
    env['PYTHONUTF8']='1'
    return env


def run_check(spec,stop=None):
    start=time.monotonic()
    if spec.kind in ('disk','file','heartbeat'):
        result=safe_probe(spec.kind,spec.options,spec.timeout_seconds)
    else:
        try:
            if spec.kind=='command':
                argv=spec.options['argv']; cwd=spec.options['cwd']; stdin=b''
            else:
                argv=[sys.executable,'-m','watch_dog.worker']
                cwd=str(Path(__file__).resolve().parent.parent)
                stdin=json.dumps({'kind':spec.kind,'options':spec.options,'timeout_seconds':spec.timeout_seconds},allow_nan=False).encode()
                if len(stdin)>65536: raise ValueError('oversize configuration')
            # A built-in worker uses timeout_seconds for the service call. The process
            # may take a moment to report that completed timeout; a command adapter's
            # deadline is the configured timeout itself.
            deadline=spec.timeout_seconds if spec.kind=='command' else spec.timeout_seconds+1
            out=run_bounded(argv,stdin=stdin,env=child_env(spec),cwd=cwd,timeout_seconds=deadline,stop=stop)
            if out.stopped:
                result=ProbeResult('unknown','interrupted','Probe interrupted before a result')
            elif out.output_limited:
                result=ProbeResult('unknown','output_limit','Probe output limit exceeded')
            elif out.timed_out:
                result=ProbeResult('unknown','adapter_timeout','Adapter deadline exceeded before a result')
            elif out.returncode:
                result=ProbeResult('unknown','execution_error','Probe process failed')
            else:
                data=json.loads(out.stdout)
                if not isinstance(data,dict) or data.get('kind')!='watch_dog.probe' or type(data.get('version')) is not int or data['version']!=1:
                    raise ValueError('unsupported probe result')
                if data.get('status') not in ('ok','warn','fail','unknown'):
                    raise ValueError('unsupported probe status')
                result=ProbeResult(data['status'],data['reason_code'],data.get('detail',''))
        except (ValueError,KeyError,TypeError,UnicodeError):
            result=ProbeResult('unknown','invalid_result','Invalid or unsupported probe result')
        except OSError:
            result=ProbeResult('unknown','execution_error','Unable to execute probe')
    # Command adapters may inadvertently echo selected secret environment values.
    detail=result.detail
    reason=result.reason_code
    for name in set(spec.options.get('env',[])) | {spec.options.get('password_env','')}:
        secret=os.environ.get(name,'')
        if secret:
            detail=detail.replace(secret,'[REDACTED]')
            if secret in reason: reason='redacted_reason'
    result=ProbeResult(result.status,reason,detail[:2000])
    duration=int((time.monotonic()-start)*1000)
    if result.status=='ok' and spec.warn_after_ms is not None and duration>=spec.warn_after_ms:
        result=ProbeResult('warn','slow_response',result.detail)
    return result,duration


def _pass(config,journal,stop):
    results=[]
    for spec in config.checks:
        if stop.is_set(): break
        if spec.enabled:
            result,duration=run_check(spec,stop)
        else:
            result,duration=ProbeResult('disabled','config_disabled',''),None
        if stop.is_set(): break  # Planned shutdown is not a service failure.
        at=utc_now()
        journal.record(spec,result,at,duration)
        results.append({'check_id':spec.id,**asdict(result),'duration_ms':duration})
    return results


def run_once(config):
    log=ObserverLog(config.log_path)
    log.line(f'watch-dog: start project={config.project_id} command=once checks={len(config.checks)}')
    with WriterLock(config.journal_path), Journal(config) as journal:
        results=_pass(config,journal,threading.Event())
    log.line('watch-dog: pass '+_summary(results))
    return results


def run_daemon(config,stop):
    log=ObserverLog(config.log_path)
    log.line(f'watch-dog: start project={config.project_id} command=run checks={len(config.checks)}')
    with WriterLock(config.journal_path), Journal(config) as journal:
        while not stop.is_set():
            start=time.monotonic()
            results=_pass(config,journal,stop)
            log.line('watch-dog: pass '+_summary(results))
            # No catch-up burst after a slow pass.
            wait=max(config.interval_seconds-(time.monotonic()-start),.05)
            stop.wait(wait)
