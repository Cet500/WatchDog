from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from .bounded import run_bounded
from .checks import safe_probe
from .diagnostics import WriterDiagnostics
from .journal import Journal
from .lock import WriterLock
from .log import ObserverLog
from .model import ProbeResult, stamp, utc_now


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


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Aware RFC 3339: date, T, HH<=23, MM/SS<=59, optional fraction, Z or ±HH:MM.
_OBSERVED_RFC3339 = re.compile(
    r'\A\d{4}-\d{2}-\d{2}[Tt](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?'
    r'(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)\Z'
)


def _observed_moment(value):
    """Parse adapter observed_at. Unix seconds or an aware RFC 3339 stamp."""
    if isinstance(value, bool) or value is None:
        raise ValueError('observed_at is not a time')
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError('observed_at is not a finite number')
        try:
            # timedelta keeps pre-epoch seconds portable; fromtimestamp is not.
            return _UNIX_EPOCH + timedelta(seconds=value)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError('observed_at is out of range') from exc
    if not isinstance(value, str) or _OBSERVED_RFC3339.fullmatch(value) is None:
        raise ValueError('observed_at is not an aware RFC 3339 stamp')
    text = value[:-1] + '+00:00' if value[-1] in 'Zz' else value
    if text[10] == 't':
        text = text[:10] + 'T' + text[11:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError('observed_at is not a usable time') from exc
    if parsed.tzinfo is None:
        raise ValueError('observed_at must be timezone-aware')
    return parsed.astimezone(timezone.utc)


def apply_command_freshness(result, data, max_age_seconds, now=None):
    """Keep a command result only when observed_at is present, parsable, and fresh.

    observed_at is the external observation time. It is not the probe start, the
    journal last_checked_at, or duration_ms.
    """
    if 'observed_at' not in data:
        # A missing or unreadable source has no observation to date. Keep
        # that failure instead of overwriting its cause or inventing a time.
        if result.status in ('fail', 'unknown'):
            return result
        return ProbeResult('unknown', 'observed_at_missing', 'Adapter omitted observed_at')
    try:
        observed = _observed_moment(data['observed_at'])
        observed_at = stamp(observed)
        # Age is judged at check exit, after the adapter returned.
        age = ((now or utc_now()) - observed).total_seconds()
    except (TypeError, ValueError, OverflowError, OSError):
        return ProbeResult('unknown', 'observed_at_invalid', 'Adapter observed_at is not a usable time')
    if age < 0:
        return ProbeResult(
            'unknown', 'observed_at_future', 'Adapter observed_at is in the future',
            observed_at=observed_at,
        )
    if age > max_age_seconds:
        return ProbeResult('fail', 'result_stale', f'age_seconds={int(age)}', observed_at=observed_at)
    return replace(result, observed_at=observed_at)


def run_check(spec,stop=None,timing=None):
    start=time.monotonic()
    ping_duration=None
    internal=None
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
                payload={'kind':spec.kind,'options':spec.options,'timeout_seconds':spec.timeout_seconds}
                if timing is not None:
                    payload['timing']=True
                stdin=json.dumps(payload,allow_nan=False).encode()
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
                if timing is not None and spec.kind!='command':
                    internal=data
                if spec.kind=='command' and 'max_age_seconds' in spec.options:
                    result=apply_command_freshness(result, data, spec.options['max_age_seconds'])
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
    result=ProbeResult(result.status,reason,detail[:2000],observed_at=result.observed_at)
    duration=int((time.monotonic()-start)*1000)
    if spec.kind=='ping':
        # Queue wait and resolve are not the echo RTT. None means no echo measured.
        duration=ping_duration
    if result.status=='ok' and spec.warn_after_ms is not None and duration is not None and duration>=spec.warn_after_ms:
        result=replace(result, status='warn', reason_code='slow_response')
    if timing is not None:
        raw=None if internal is None else internal.get('probe_ms')
        probe=raw if type(raw) is int and duration is not None and 0<=raw<=duration else None
        timing['probe_ms']=probe
        timing['overhead_ms']=None if probe is None else duration-probe
    return result,duration


def _pass(config,journal,stop,timing=False,*,diagnostics=None):
    results=[]
    for spec in config.checks:
        if stop.is_set(): break
        if diagnostics is not None and results:
            # A sequential pass can make steady progress for several minutes.
            diagnostics.heartbeat()
        clock={} if timing and spec.enabled else None
        if spec.enabled:
            active = _with_baseline(journal, spec)
            if timing:
                result,duration=run_check(active,stop,timing=clock)
            else:
                result,duration=run_check(active,stop)
        else:
            result,duration=ProbeResult('disabled','config_disabled',''),None
        if stop.is_set(): break  # Planned shutdown is not a service failure.
        at=utc_now()
        journal.record(spec,result,at,duration)
        item={'check_id':spec.id,**asdict(result),'duration_ms':duration}
        if result.observed_at is None:
            item.pop('observed_at', None)
        else:
            item['collected_at'] = stamp(at)
        if timing:
            item['probe_ms']=None if clock is None else clock.get('probe_ms')
            item['overhead_ms']=None if clock is None else clock.get('overhead_ms')
        results.append(item)
    return results


def run_once(config, timing=False):
    log=ObserverLog(config.log_path)
    log.line(f'watch-dog: start project={config.project_id} command=once checks={len(config.checks)}')
    with WriterLock(config.journal_path), Journal(config) as journal:
        results=_pass(config,journal,threading.Event(),timing)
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


# Stay below the 180s diagnostics freshness window without extra probes.
_LEGACY_HEARTBEAT_WAIT = 60.0


class _CountedJournal:
    """Count Journal.record failures and re-raise; probe errors stay elsewhere."""

    def __init__(self, journal, diagnostics):
        self._journal = journal
        self._diagnostics = diagnostics

    def record(self, spec, result, at, duration_ms, *, commit=True):
        try:
            return self._journal.record(spec, result, at, duration_ms, commit=commit)
        except Exception:
            self._diagnostics.write_error()
            raise

    def __getattr__(self, name):
        return getattr(self._journal, name)


def _missed_intervals(elapsed, interval):
    """Fully skipped whole periods. A late start inside the next period is not a skip."""
    if interval <= 0 or elapsed < interval:
        return 0
    return max(0, int(elapsed // interval) - 1)


def _wait_legacy(stop, seconds, diagnostics):
    if diagnostics is None:
        stop.wait(seconds)
        return
    deadline = time.monotonic() + max(0.0, seconds)
    while not stop.is_set():
        left = deadline - time.monotonic()
        if left <= 0:
            return
        stop.wait(min(left, _LEGACY_HEARTBEAT_WAIT))
        diagnostics.heartbeat()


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


def _run_slots(config, journal, stop, log, clock, execute, on_start=None, inline=False, diagnostics=None):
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
        skipped = 0
        if actual > slot:
            skipped = actual - slot
            slot = actual
        # Tick work is reaping and launch. Sleep and in-flight probes stay outside.
        work_started = time.monotonic()
        _reap(inflight, journal, done)
        cursor_box[0] = _start_slot(
            config, slot, inflight, stop, journal, execute, done, clock, on_start, inline,
            cursor_box[0], queue, queued,
        )
        if diagnostics is not None:
            diagnostics.cycle(time.monotonic() - work_started, skipped=skipped)
        slot += 1
    queue.clear()
    queued.clear()
    _shutdown_slots(inflight, journal, stop, done)


def _run_legacy(config, journal, stop, log, diagnostics=None):
    while not stop.is_set():
        start = time.monotonic()
        results = _pass(config, journal, stop, diagnostics=diagnostics)
        log.line('watch-dog: pass ' + _summary(results))
        elapsed = time.monotonic() - start
        if diagnostics is not None:
            diagnostics.cycle(elapsed, skipped=_missed_intervals(elapsed, config.interval_seconds))
        # No catch-up burst after a slow pass.
        wait = max(config.interval_seconds - elapsed, .05)
        _wait_legacy(stop, wait, diagnostics)


def run_daemon(config, stop, *, clock=None, execute=None, on_start=None, inline=False, on_ready=None):
    log=ObserverLog(config.log_path)
    log.line(f'watch-dog: start project={config.project_id} command=run checks={len(config.checks)}')
    with WriterLock(config.journal_path), Journal(config) as journal:
        with WriterDiagnostics(config.journal_path, 'core') as diagnostics:
            if diagnostics is not None:
                journal = _CountedJournal(journal, diagnostics)
            if on_ready is not None:
                on_ready()
            if getattr(config, 'aligned_schedule', False):
                _run_slots(
                    config, journal, stop, log, clock or SystemClock(), execute or run_check,
                    on_start, inline, diagnostics,
                )
            else:
                _run_legacy(config, journal, stop, log, diagnostics)
