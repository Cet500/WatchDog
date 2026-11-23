"""Start and stop one transient unit and read it through the process collector.

This is not part of the local suite. It needs a real Linux host with systemd.
It does not install watch-dog-processes and does not change any other unit.
Exit 0 when the active run and the stopped unit are both observed, 1 when the
observation is wrong, 2 when this machine is not that host.
"""
import json
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from watch_dog.processes.linux import SystemctlServices

UNIT = 'watch-dog-processes-probe.service'


def _run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)


def main():
    if platform.system() != 'Linux' or not Path('/run/systemd/system').is_dir():
        print(json.dumps({
            'status': 'BLOCKED',
            'reason': 'a real Linux/systemd host is required; a plain container is not this probe',
        }, ensure_ascii=False))
        return 2
    started = _run([
        'systemd-run', '--unit', 'watch-dog-processes-probe', '--collect',
        '--service-type', 'exec', '/bin/sleep', '30'])
    if started.returncode != 0:
        print(json.dumps({
            'status': 'BLOCKED',
            'reason': 'cannot start a transient unit: ' + (started.stderr or started.stdout).strip(),
        }, ensure_ascii=False))
        return 2
    try:
        running = SystemctlServices().lookup((UNIT,), 10)
        start = running.starts_us.get(UNIT)
        if running.state != 'ok' or not isinstance(start, tuple) or not start[0]:
            print(json.dumps({'status': 'FAIL', 'running': running.state, 'start': start}, default=str))
            return 1
        stopped_call = _run(['systemctl', 'stop', UNIT])
        if stopped_call.returncode != 0:
            print(json.dumps({'status': 'FAIL', 'reason': 'stop failed'}))
            return 1
        stopped = SystemctlServices().lookup((UNIT,), 10)
        if stopped.state != 'ok' or stopped.starts_us.get(UNIT) is not None:
            print(json.dumps({
                'status': 'FAIL',
                'stopped_state': stopped.state,
                'start': stopped.starts_us.get(UNIT),
            }, default=str))
            return 1
        token, started_us = start
        print(json.dumps({
            'status': 'PASS',
            'unit': UNIT,
            'invocation_id': token,
            'active_enter_us': started_us,
            'after_stop': None,
        }))
        return 0
    finally:
        _run(['systemctl', 'stop', UNIT])
        _run(['systemctl', 'reset-failed', UNIT])


if __name__ == '__main__':
    raise SystemExit(main())
