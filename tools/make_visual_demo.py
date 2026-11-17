"""Fill examples/visual-demo.toml with a synthetic journal. Safe to run again."""
from datetime import timedelta
from pathlib import Path

from watch_dog.config import load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, utc_now


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'examples' / 'visual-demo.toml'


def wipe(path):
    for suffix in ('', '-wal', '-shm', '.lock'):
        sidecar = Path(str(path) + suffix) if suffix else path
        if sidecar.exists():
            sidecar.unlink()


def note(spec, status, reason, detail, at, duration):
    return spec, ProbeResult(status, reason, detail), at, duration


def build(config, now):
    checks = {spec.id: spec for spec in config.checks}
    rows = []
    rows.append(note(checks['disk'], 'ok', 'free', 'enough free space', now - timedelta(seconds=40), 12))
    rows.append(note(checks['disk'], 'ok', 'free', 'enough free space', now - timedelta(seconds=8), 9))

    site = checks['site']
    total = 48
    for index in range(total):
        at = now - timedelta(seconds=(total - index) * 1000)
        if index % 11 == 0:
            rows.append(note(site, 'warn', 'slow_response', 'response slower than usual', at, 1700 + index))
        elif index % 7 == 0:
            rows.append(note(site, 'fail', 'timeout', 'upstream did not answer', at, 5000))
        else:
            rows.append(note(site, 'ok', 'up', 'http 200', at, 80 + (index % 9) * 20))
    rows.append(note(site, 'fail', 'timeout', 'upstream did not answer', now - timedelta(seconds=50), 4200))
    rows.append(note(site, 'fail', 'timeout', 'upstream did not answer', now - timedelta(seconds=12), 4600))

    api = checks['api']
    for age, duration in ((900, 600), (400, 900), (20, 1100)):
        rows.append(note(api, 'warn', 'slow_response', 'health took too long', now - timedelta(seconds=age), duration))

    rows.append(note(checks['files'], 'ok', 'file_present', 'config file is present', now - timedelta(seconds=15), 2))

    beat = checks['heartbeat']
    rows.append(note(beat, 'ok', 'heartbeat_fresh', 'age_seconds=40', now - timedelta(hours=6), 4))
    rows.append(note(beat, 'fail', 'heartbeat_stale', 'age_seconds=9000', now - timedelta(hours=3), 5))

    mysql = checks['mysql']
    for hours, reason in ((30, 'auth_failed'), (12, 'connection_error'), (5, 'connection_error')):
        detail = 'MySQL authentication or permission denied' if reason == 'auth_failed' else 'MySQL connection unavailable'
        rows.append(note(mysql, 'fail', reason, detail, now - timedelta(hours=hours), 30))

    rows.append(note(
        checks['redis'], 'unknown', 'execution_error', 'adapter exited before a result', now - timedelta(seconds=25), 80))

    rows.append(note(checks['backup'], 'disabled', 'config_disabled', '', now - timedelta(minutes=2), None))

    rows.append(note(checks['mail'], 'fail', 'auth_failed', 'HTTP 401', now - timedelta(seconds=70), 140))
    rows.append(note(checks['mail'], 'fail', 'auth_failed', 'HTTP 401', now - timedelta(seconds=18), 133))

    queue = checks['queue']
    for index, duration in enumerate((40, 55, 48)):
        rows.append(note(queue, 'ok', 'up', 'queue reachable', now - timedelta(seconds=90 - index * 20), duration))

    rows.append(note(
        checks['worker'], 'unknown', 'invalid_result', 'probe returned an unreadable result', now - timedelta(seconds=33), 15))
    return rows


def main():
    config = load_config(CONFIG, require_runtime=False)
    wipe(config.journal_path)
    journal = Journal(config)
    try:
        for spec, result, at, duration in build(config, utc_now()):
            journal.record(spec, result, at, duration)
        count = journal.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0]
    finally:
        journal.close()
    print(f'visual demo: {count} intervals in {config.journal_path}')


if __name__ == '__main__':
    main()
