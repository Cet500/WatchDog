import argparse
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from .config import MetricsConfigError, default_metrics_config_path, load_metrics_config
from .runner import SystemClock, run_metrics
from .sources import PsutilHost, read_volumes, require_psutil
from .storage import MetricsStorageError, MetricsStore


def main(argv=None):
    parser = argparse.ArgumentParser(prog='watch-dog-metrics', description='Host metrics collector')
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run')
    run.add_argument('--config', type=Path)
    args = parser.parse_args(argv)
    try:
        path = args.config if args.config is not None else default_metrics_config_path()
        config = load_metrics_config(path)
        require_psutil(config)
        stop = threading.Event()

        def request_stop(signum, _frame):
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass
        with MetricsStore(config) as store:
            run_metrics(config, stop, host=PsutilHost(), volumes=read_volumes, clock=SystemClock(), store=store)
        return 0
    except MetricsConfigError as exc:
        print(f'configuration/input error: {exc}', file=sys.stderr)
        return 2
    except (MetricsStorageError, sqlite3.Error, OSError):
        print('storage error: metrics database unavailable or another writer is active', file=sys.stderr)
        return 3


if __name__ == '__main__':
    raise SystemExit(main())
