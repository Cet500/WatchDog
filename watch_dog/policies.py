"""Small pure rules that project-owned adapters can reuse."""
import math
from .model import ProbeResult


def count(value):
    if type(value) is not int or value<0:
        raise ValueError('nonnegative integer required')
    return value


def evaluate_search(indexed,expected,min_ratio=.5):
    count(indexed); count(expected)
    if isinstance(min_ratio,bool) or not isinstance(min_ratio,(int,float)) or not math.isfinite(min_ratio) or not 0<=min_ratio<=1:
        raise ValueError('min_ratio must be 0..1')
    if expected>0 and indexed==0:
        return ProbeResult('fail','index_empty',f'indexed={indexed}; expected={expected}')
    if indexed<expected*min_ratio:
        return ProbeResult('warn','index_underfilled',f'indexed={indexed}; expected={expected}')
    return ProbeResult('ok','index_ready',f'indexed={indexed}; expected={expected}')


def evaluate_queue(active,pending,warn_threshold):
    count(active); count(pending); count(warn_threshold)
    warn=pending>=warn_threshold
    return ProbeResult('warn' if warn else 'ok','queue_backlog' if warn else 'queue_ready',f'active={active}; pending={pending}')


def evaluate_mail(failed,stale_pending):
    count(failed); count(stale_pending)
    fail=bool(failed or stale_pending)
    return ProbeResult('fail' if fail else 'ok','mail_backlog' if fail else 'mail_ready',f'failed={failed}; stale_pending={stale_pending}')


def evaluate_heartbeat(age_seconds,stale_after):
    if not isinstance(stale_after,(int,float)) or isinstance(stale_after,bool) or not math.isfinite(stale_after) or stale_after<=0:
        raise ValueError('positive heartbeat limit required')
    if age_seconds is None:
        return ProbeResult('fail','heartbeat_missing','No successful-cycle heartbeat')
    if isinstance(age_seconds,bool) or not isinstance(age_seconds,(int,float)) or not math.isfinite(age_seconds):
        raise ValueError('invalid heartbeat age')
    if age_seconds < -300:
        return ProbeResult('fail','clock_invalid','Heartbeat is in the future')
    stale=age_seconds>stale_after
    return ProbeResult('fail' if stale else 'ok','heartbeat_stale' if stale else 'heartbeat_fresh',f'age_seconds={int(age_seconds)}')
