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
MIB = 1024 ** 2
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
        fill_fast_metrics(store, slot, age, wave)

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

    fill_sensor_metrics(store, now)
    while store.rollup(now):
        pass


def fill_fast_metrics(store, slot, age, wave):
    observed = slot + 4
    store.commit_poll('cores', slot, 5, observed, [
        Observation('cpu.core.utilization', value, None, f'cpu:{index}', f'cpu{index}')
        for index, value in enumerate((94 if age in (55, 270) else 8 + wave * 2,
                                       16 + wave, 3 + wave / 2, 12 + (21 - wave) * 3))
    ])
    swapping = 100 <= age <= 215
    store.commit_poll('swap_activity', slot, 5, observed, [
        Observation('swap.in_bytes_per_second', wave * MIB / 16 if swapping else 0, None),
        Observation('swap.out_bytes_per_second', wave * MIB / 8 if swapping else 0, None),
    ])
    disk = 'nvme0n1-demo'
    burst = 40 <= age <= 85
    store.commit_poll('disk', slot, 5, observed, [
        Observation('disk.read_bytes_per_second', (1 + wave / 4) * MIB, None, f'disk:{disk}', disk),
        Observation('disk.write_bytes_per_second', (112 if burst else 2 + wave / 2) * MIB,
                    None, f'disk:{disk}', disk),
        Observation('disk.read_latency_seconds', (0.2 + wave / 30) / 1000, None, f'disk:{disk}', disk),
        Observation('disk.write_latency_seconds', (12.5 if burst else 0.8 + wave / 20) / 1000,
                    None, f'disk:{disk}', disk),
    ])
    if 95 <= age <= 135:
        return
    nic = 'eth-demo'
    store.commit_poll('network', slot, 5, observed, [
        Observation('net.rx_bytes_per_second', (1 + wave / 3) * MIB, None, f'nic:{nic}', nic),
        Observation('net.tx_bytes_per_second', (0.2 + wave / 15) * MIB, None, f'nic:{nic}', nic),
        Observation('net.rx_errors_per_second', 1.6 if age == 40 else 0, None, f'nic:{nic}', nic),
        Observation('net.tx_errors_per_second', 0, None, f'nic:{nic}', nic),
    ])


def fill_sensor_metrics(store, now):
    recent = now // 30 * 30
    for slot in range(recent - 90 * 60, recent, 30):
        age = (recent - slot) // 30
        store.commit_poll('temperature', slot, 30, slot + 29, [
            Observation('temperature.celsius', 82.5 if 8 <= age <= 12 else 42 + age % 12 / 2,
                        None, 'temp:demo-cpu:package', 'CPU package'),
            Observation('temperature.celsius', 32 + age % 9 / 3, None, 'temp:demo-nvme:sensor', 'NVMe sensor'),
        ])

    recent = now // 3600 * 3600
    for slot in range(recent - 30 * 3600, recent, 3600):
        age = (recent - slot) // 3600
        disk = '/dev/sda-demo'
        store.commit_poll('smart', slot, 3600, slot + 3599, [
            Observation('smart.passed', int(age > 3), None, f'smart:{disk}', disk),
            Observation('smart.reallocated', 2 if age > 3 else 7, None, f'smart:{disk}', disk),
            Observation('smart.pending', 0 if age > 3 else 3, None, f'smart:{disk}', disk),
        ])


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
