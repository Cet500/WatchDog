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


def space(gigabytes, percent):
    return f'free_bytes={int(gigabytes * 1024 ** 3)}; free_pct={percent:.1f}'


def burst(rows, spec, status, reason, detail, start, step, durations):
    for index, duration in enumerate(durations):
        text = detail if isinstance(detail, str) else detail[index]
        rows.append(note(spec, status, reason, text, start + step * index, duration))


def build(config, now):
    """Several episodes per check, so the history header and the list both have something to show.

    Samples inside one episode stay within the gap and the same UTC day, so they collapse.
    A new day or a new reason opens another interval.
    """
    checks = {spec.id: spec for spec in config.checks}
    rows = []
    minute = timedelta(minutes=1)

    disk = checks['disk']
    burst(rows, disk, 'ok', 'space_ok', space(780, 64.0), now - timedelta(days=3), 5 * minute, (5, 8, 6))
    burst(rows, disk, 'warn', 'low_space', space(38, 3.1), now - timedelta(days=1), 5 * minute, (22, 40, 18, 31))
    burst(rows, disk, 'ok', 'space_ok', space(412, 41.2), now - timedelta(minutes=12), 3 * minute, (4, 9, 6, 15, 8))

    site = checks['site']
    total = 80
    for index in range(total):
        at = now - timedelta(seconds=(total - index) * 1000)
        if index % 11 == 0:
            rows.append(note(site, 'warn', 'slow_response', 'response slower than usual', at, 1700 + index * 30))
        elif index % 7 == 0:
            rows.append(note(site, 'fail', 'timeout', 'upstream did not answer', at, 5000))
        else:
            rows.append(note(site, 'ok', 'up', 'http 200', at, 80 + (index % 9) * 20))
    burst(
        rows, site, 'fail', 'timeout', 'upstream did not answer',
        now - timedelta(minutes=8), minute, (3900, 5100, 4600, 4800, 4400),
    )

    api = checks['api']
    burst(rows, api, 'ok', 'reachable', 'HTTP response accepted', now - timedelta(days=2), 4 * minute, (40, 55, 48, 70))
    burst(rows, api, 'warn', 'slow_response', 'health took too long', now - timedelta(days=1), 4 * minute, (700, 1100, 900))
    burst(rows, api, 'warn', 'slow_response', 'health took too long', now - timedelta(minutes=9), 2 * minute, (900, 1400, 1200, 1050))

    files = checks['files']
    rows.append(note(files, 'fail', 'file_missing', 'Expected file is missing', now - timedelta(days=1), 3))
    burst(rows, files, 'ok', 'file_present', 'config file is present', now - timedelta(minutes=6), minute, (2, 3, 2))

    beat = checks['heartbeat']
    burst(rows, beat, 'ok', 'heartbeat_fresh', 'age_seconds=20', now - timedelta(days=2), 4 * minute, (4, 5, 4))
    burst(rows, beat, 'fail', 'heartbeat_stale', 'age_seconds=20000', now - timedelta(days=1), 4 * minute, (6, 8))
    burst(rows, beat, 'fail', 'heartbeat_stale', 'age_seconds=7200', now - timedelta(minutes=8), 3 * minute, (5, 7, 6))

    mysql = checks['mysql']
    burst(
        rows, mysql, 'fail', 'auth_failed', 'MySQL authentication or permission denied',
        now - timedelta(days=4), 5 * minute, (25, 40),
    )
    burst(
        rows, mysql, 'fail', 'connection_error', 'MySQL connection unavailable',
        now - timedelta(days=2), 5 * minute, (20, 80, 40),
    )
    burst(
        rows, mysql, 'fail', 'connection_error', 'MySQL connection unavailable',
        now - timedelta(minutes=10), 2 * minute, (30, 120, 45, 70),
    )

    redis = checks['redis']
    burst(rows, redis, 'ok', 'reachable', 'PING accepted', now - timedelta(days=1, hours=2), 4 * minute, (3, 5, 4))
    burst(
        rows, redis, 'unknown', 'execution_error', 'adapter exited before a result',
        now - timedelta(minutes=7), 2 * minute, (80, 40),
    )

    backup = checks['backup']
    burst(rows, backup, 'ok', 'up', 'backup finished', now - timedelta(days=2), 5 * minute, (200, 350, 280))
    rows.append(note(backup, 'disabled', 'config_disabled', '', now - timedelta(minutes=2), None))

    mail = checks['mail']
    burst(rows, mail, 'ok', 'reachable', 'HTTP response accepted', now - timedelta(days=1, hours=3), 4 * minute, (60, 80, 70))
    burst(rows, mail, 'fail', 'auth_failed', 'HTTP 401', now - timedelta(minutes=8), 2 * minute, (100, 180, 140, 133))

    search = checks['search']
    burst(rows, search, 'ok', 'reachable', 'cluster=green; indexed=12000', now - timedelta(days=3), 5 * minute, (30, 45, 28))
    burst(rows, search, 'ok', 'reachable', 'cluster=yellow; indexed=14000', now - timedelta(days=1), 5 * minute, (40, 90, 55))
    burst(rows, search, 'ok', 'reachable', 'cluster=green; indexed=18432', now - timedelta(minutes=11), 3 * minute, (25, 60, 33, 41))

    queue = checks['queue']
    burst(rows, queue, 'fail', 'timeout', 'queue did not answer', now - timedelta(days=1), 4 * minute, (5000, 5000))
    burst(rows, queue, 'ok', 'up', 'queue reachable', now - timedelta(minutes=8), minute, (40, 55, 48, 70, 36))

    worker = checks['worker']
    burst(rows, worker, 'ok', 'up', 'worker finished the batch', now - timedelta(days=1, hours=4), 5 * minute, (15, 22, 18))
    burst(
        rows, worker, 'unknown', 'invalid_result', 'probe returned an unreadable result',
        now - timedelta(minutes=6), 2 * minute, (15, 40),
    )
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
