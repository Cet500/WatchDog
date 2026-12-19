from dataclasses import asdict, replace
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
    ping_duration=None
    if spec.kind in ('disk','file','heartbeat','ping','filesystem'):
        # Ping stays in-process: one ICMP gate serializes echoes across threads,
        # and a worker process would only add startup noise around the RTT.
        from . import checks as checks_mod
        result=safe_probe(spec.kind,spec.options,spec.timeout_seconds,stop=stop)
        if spec.kind=='ping':
            # Take this attempt's RTT before another in-process ping overwrites it.
            ping_duration=checks_mod.take_measured()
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
    if spec.kind=='ping':
        # Queue wait and resolve are not the echo RTT. None means no echo measured.
        duration=ping_duration
    if result.status=='ok' and spec.warn_after_ms is not None and duration is not None and duration>=spec.warn_after_ms:
        result=ProbeResult('warn','slow_response',result.detail)
    return result,duration


def _pass(config,journal,stop):
    results=[]
    for spec in config.checks:
        if stop.is_set(): break
        if spec.enabled:
            result,duration=run_check(_with_baseline(journal, spec),stop)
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


# One owner computes slots and writes SQLite. Checks run beside that owner.
# A sequential pass would hold every later check until the slowest one returned;
# tests/unit/test_schedule.py measures that those slots stay on time instead.
MAX_INFLIGHT = 4
SLOT_SECONDS = 5


class SystemClock:
    def monotonic(self):
        return time.monotonic()

    def wait(self, seconds, stop, done=None):
        deadline = time.monotonic() + max(0, seconds)
        while True:
            if stop.is_set():
                return 'stop'
            left = deadline - time.monotonic()
            if left <= 0:
                return 'due'
            if done is not None and done.is_set():
                return 'done'
            stop.wait(min(0.05, left))


def check_due(spec, slot):
    period = spec.interval_seconds
    if period is None:
        return False
    steps = int(period) // SLOT_SECONDS
    return steps >= 1 and slot % steps == 0


def _reap(inflight, journal, done):
    wrote = False
    for cid, (spec, thread, box) in list(inflight.items()):
        # A worker sets done in finally while the thread may still look alive.
        # Treat a finished box as complete so a seat is freed before the next wait.
        if not box.get('finished'):
            continue
        thread.join()
        del inflight[cid]
        result = box.get('result')
        if result is None or result.reason_code == 'interrupted':
            continue
        journal.record(spec, result, box.get('at') or utc_now(), box.get('duration'))
        wrote = True
    if done is not None:
        done.clear()
        if any(item[2].get('finished') for item in inflight.values()):
            done.set()
    return wrote


def _with_baseline(journal, spec):
    """Pass the previous detail into a filesystem check without changing its definition."""
    if journal is None or spec.kind != 'filesystem':
        return spec
    detail = journal.last_detail(spec.id)
    if not detail:
        return spec
    options = dict(spec.options)
    options['_baseline'] = detail
    return replace(spec, options=options)


def _spawn(spec, inflight, stop, execute, done, clock, on_start, journal=None, inline=False):
    spec = _with_baseline(journal, spec)
    if inline:
        if on_start is not None:
            on_start(spec, clock.monotonic())
        try:
            result, duration = execute(spec, stop)
            observed = utc_now()
        except Exception:
            result = ProbeResult('unknown', 'probe_error', 'Probe failed; check configuration and service')
            duration = None
            observed = utc_now()
        if result.reason_code != 'interrupted' and journal is not None:
            journal.record(spec, result, observed, duration)
        return
    box = {}

    def work():
        try:
            result, duration = execute(spec, stop)
            box['result'] = result
            box['duration'] = duration
            box['at'] = utc_now()
        except Exception:
            box['result'] = ProbeResult('unknown', 'probe_error', 'Probe failed; check configuration and service')
            box['duration'] = None
            box['at'] = utc_now()
        finally:
            box['finished'] = True
            if done is not None:
                done.set()

    if on_start is not None:
        on_start(spec, clock.monotonic())
    thread = threading.Thread(target=work, name=f'watch-dog-{spec.id}', daemon=True)
    thread.start()
    inflight[spec.id] = (spec, thread, box)


def _enqueue_wait(queue, queued, index):
    """Keep at most one pending attempt per check."""
    if index in queued:
        return
    queue.append(index)
    queued.add(index)


def _rotate_ready(ready, cursor, count):
    if not ready or count == 0:
        return ready
    start_at = 0
    for offset, (index, _spec) in enumerate(ready):
        if index >= cursor % count:
            start_at = offset
            break
    return ready[start_at:] + ready[:start_at]


def _dispatch_waiting(config, queue, queued, inflight, stop, execute, done, clock, on_start, journal):
    """Start queued checks as soon as a seat is free, without waiting for a tick."""
    started = []
    while queue and not stop.is_set() and len(inflight) < MAX_INFLIGHT:
        index = queue.pop(0)
        queued.discard(index)
        spec = config.checks[index]
        if not spec.enabled or spec.id in inflight:
            continue
        _spawn(spec, inflight, stop, execute, done, clock, on_start, journal, False)
        started.append(index)
    return started


def _advance_cursor(cursor, started, count):
    if not started or count == 0:
        return cursor
    return (started[-1] + 1) % count


def _start_slot(config, slot, inflight, stop, journal, execute, done, clock, on_start, inline=False, cursor=0, queue=None, queued=None):
    """Start waiters, then due checks rotated from `cursor`.

    File order is not a priority. When more checks are due than free seats, the
    rest wait in a fair queue with one entry per check. A later due slot does
    not add a second wait and does not replay missed slots. Waiters keep their
    place across frequent ticks and start when capacity returns, including
    between ticks. The next deadline stays on the original slot grid.
    """
    if queue is None:
        queue = []
    if queued is None:
        queued = set()
    count = len(config.checks)
    for spec in config.checks:
        if stop.is_set() or not check_due(spec, slot) or spec.enabled:
            continue
        if spec.id not in inflight:
            journal.record(spec, ProbeResult('disabled', 'config_disabled', ''), utc_now(), None)
    started = []
    if not inline:
        started.extend(_dispatch_waiting(
            config, queue, queued, inflight, stop, execute, done, clock, on_start, journal,
        ))
    ready = []
    for index, spec in enumerate(config.checks):
        if stop.is_set() or not check_due(spec, slot) or not spec.enabled:
            continue
        if spec.id in inflight or index in queued:
            continue
        ready.append((index, spec))
    for index, spec in _rotate_ready(ready, cursor, count):
        if stop.is_set():
            break
        if inline or len(inflight) < MAX_INFLIGHT:
            _spawn(spec, inflight, stop, execute, done, clock, on_start, journal, inline)
            started.append(index)
            continue
        _enqueue_wait(queue, queued, index)
    return _advance_cursor(cursor, started, count)


def _wait_until(clock, due_at, stop, inflight, journal, done, config, queue, queued, execute, on_start, cursor_box):
    while not stop.is_set():
        now = clock.monotonic()
        if now >= due_at:
            return False
        kind = clock.wait(due_at - now, stop, done)
        if kind == 'stop' or stop.is_set():
            _reap(inflight, journal, done)
            return True
        if kind == 'done' or clock.monotonic() < due_at:
            _reap(inflight, journal, done)
            if not stop.is_set():
                started = _dispatch_waiting(
                    config, queue, queued, inflight, stop, execute, done, clock, on_start, journal,
                )
                cursor_box[0] = _advance_cursor(cursor_box[0], started, len(config.checks))
            continue
        return False
    return True


def _shutdown_slots(inflight, journal, stop, done):
    stop.set()
    for _spec, thread, _box in list(inflight.values()):
        thread.join(timeout=2)
    _reap(inflight, journal, done)


def _run_slots(config, journal, stop, log, clock, execute, on_start=None, inline=False):
    origin = clock.monotonic()
    slot = 0
    cursor_box = [0]
    queue = []
    queued = set()
    inflight = {}
    done = threading.Event()
    while not stop.is_set():
        due_at = origin + slot * SLOT_SECONDS
        if _wait_until(
            clock, due_at, stop, inflight, journal, done, config, queue, queued,
            execute, on_start, cursor_box,
        ):
            break
        if stop.is_set():
            break
        now = clock.monotonic()
        actual = int((now - origin) // SLOT_SECONDS)
        if actual > slot:
            slot = actual
        _reap(inflight, journal, done)
        cursor_box[0] = _start_slot(
            config, slot, inflight, stop, journal, execute, done, clock, on_start, inline,
            cursor_box[0], queue, queued,
        )
        slot += 1
    queue.clear()
    queued.clear()
    _shutdown_slots(inflight, journal, stop, done)


def _run_legacy(config, journal, stop, log):
    while not stop.is_set():
        start = time.monotonic()
        results = _pass(config, journal, stop)
        log.line('watch-dog: pass ' + _summary(results))
        # No catch-up burst after a slow pass.
        wait = max(config.interval_seconds - (time.monotonic() - start), .05)
        stop.wait(wait)


def run_daemon(config, stop, *, clock=None, execute=None, on_start=None, inline=False):
    log=ObserverLog(config.log_path)
    log.line(f'watch-dog: start project={config.project_id} command=run checks={len(config.checks)}')
    with WriterLock(config.journal_path), Journal(config) as journal:
        if getattr(config, 'aligned_schedule', False):
            _run_slots(config, journal, stop, log, clock or SystemClock(), execute or run_check, on_start, inline)
        else:
            _run_legacy(config, journal, stop, log)
