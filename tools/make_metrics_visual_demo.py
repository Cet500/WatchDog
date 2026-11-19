"""Create an isolated service journal and metrics database for Visual."""

import argparse
from pathlib import Path
from tempfile import mkdtemp

from watch_dog.config import load_config
from watch_dog.journal import Journal
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.model import utc_now

from .make_visual_demo import CONFIG, ROOT, build


GIB = 1024 ** 3
METRICS_CONFIG = '''\
[storage]
path = "metrics.sqlite3"

[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 5

[[storage.stages]]
start_age_seconds = 120
bucket_seconds = 10

[[storage.stages]]
start_age_seconds = 240
bucket_seconds = 30

[[storage.stages]]
start_age_seconds = 480
bucket_seconds = 60

[[storage.stages]]
start_age_seconds = 720
bucket_seconds = 120
'''


def fill_metrics(store, now):
    recent = now // 5 * 5
    for slot in range(recent - 45 * 60, recent, 5):
        age = recent - slot
        wave = abs((age // 5) % 42 - 21)
        if not 145 <= age <= 185:
            cpu = 98 if age in (55, 270) else 12 + wave * 1.7
            store.commit_poll('cpu', slot, 5, slot + 4, [Observation('cpu.utilization', cpu, None)])
        used = (6 + wave / 12) * GIB
        store.commit_poll('memory', slot, 5, slot + 4, [
            Observation('memory.used', int(used), None),
            Observation('memory.available', int(16 * GIB - used), None),
        ])
        swap = 0 if age < 100 else (wave % 6) * GIB // 24
        store.commit_poll('swap', slot, 5, slot + 4, [Observation('swap.used', swap, None)])

    recent = now // 60 * 60
    for slot in range(recent - 100 * 60, recent, 60):
        minutes = (recent - slot) // 60
        system = [
            Observation('volume.available', 1, None, 'fs:demo-system', '/'),
            Observation('volume.free', (70 + minutes % 30) * GIB, None, 'fs:demo-system', '/'),
        ]
        demo_path = '/srv/demo-data'
        if minutes == 1:
            archive = [Observation(metric, None, 'unreadable', 'fs:demo-data', demo_path)
                       for metric in ('volume.available', 'volume.free')]
        elif minutes in (5, 6):
            archive = []
        else:
            archive = [
                Observation('volume.available', 1, None, 'fs:demo-data', demo_path),
                Observation('volume.free', (30 + minutes % 12) * GIB, None, 'fs:demo-data', demo_path),
            ]
        store.commit_poll('volumes', slot, 60, slot + 59, [*system, *archive])

    while store.rollup(now):
        pass


def create_demo():
    output = ROOT / 'data' / 'metrics-visual-demo'
    output.mkdir(parents=True, exist_ok=True)
    run = Path(mkdtemp(prefix='run-', dir=output))
    journal_config = run / 'visual.toml'
    journal_config.write_text(
        CONFIG.read_text(encoding='utf-8').replace('../data/visual-demo.sqlite3', 'journal.sqlite3'),
        encoding='utf-8',
    )
    metrics_config = run / 'metrics.toml'
    metrics_config.write_text(METRICS_CONFIG, encoding='utf-8')

    now = utc_now()
    config = load_config(journal_config, require_runtime=False)
    if config.journal_path != run / 'journal.sqlite3':
        raise RuntimeError('The demo journal path must point inside the new demo directory')
    with Journal(config) as journal:
        for spec, outcome, at, duration in build(config, now):
            journal.record(spec, outcome, at, duration)
    metrics = load_metrics_config(metrics_config)
    with MetricsStore(metrics) as store:
        fill_metrics(store, int(now.timestamp()))
    return journal_config, metrics.storage.path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--view', action='store_true', help='open Visual on the freshly generated data')
    args = parser.parse_args()
    journal, metrics = create_demo()
    print('Open Visual and press m to see metrics:', flush=True)
    print(f'uv run --extra visual -m watch_dog visual --config "{journal}" --metrics "{metrics}"', flush=True)
    if args.view:
        from watch_dog.cli import main as watch_dog_main

        return watch_dog_main(['visual', '--config', str(journal), '--metrics', str(metrics)])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
