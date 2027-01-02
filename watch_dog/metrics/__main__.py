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


def _export(args, database):
    import json
    from ..export import perform
    result, code = perform(database, args.database, args.output, args.generation, args.project, args.instance)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return code


def main(argv=None):
    from ..diagnostic_cli import (
        add_diagnostics_parser, add_version_parser, add_version_flag,
        emit_diagnostics, emit_version,
    )
    parser = argparse.ArgumentParser(prog='watch-dog-metrics', description='Host metrics collector')
    add_version_flag(parser, 'metrics')
    commands = parser.add_subparsers(dest='command', required=True)
    add_version_parser(commands)
    add_diagnostics_parser(
        commands, config_help='TOML path (default: watch-dog-metrics.toml in the current directory)')
    run = commands.add_parser('run')
    run.add_argument('--config', type=Path)
    export = commands.add_parser('export')
    export.add_argument('--database', type=Path, required=True)
    export.add_argument('--output', type=Path, required=True)
    export.add_argument('--generation', required=True)
    export.add_argument('--project', required=True)
    export.add_argument('--instance', required=True)
    export.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.command == 'version':
        return emit_version('metrics', args.json)
    if args.command == 'diagnostics':
        try:
            if args.database is not None:
                database = args.database
            else:
                path = args.config if args.config is not None else default_metrics_config_path()
                database = load_metrics_config(path).storage.path
        except MetricsConfigError as exc:
            print(f'configuration/input error: {exc}', file=sys.stderr)
            return 2
        return emit_diagnostics(database, 'metrics', args.json)
    if args.command == 'export':
        return _export(args, 'metrics')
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
            run_metrics(
                config, stop, host=PsutilHost(), volumes=read_volumes,
                clock=SystemClock(), store=store, combine_fast=True)
        return 0
    except MetricsConfigError as exc:
        print(f'configuration/input error: {exc}', file=sys.stderr)
        return 2
    except (MetricsStorageError, sqlite3.Error, OSError):
        print('storage error: metrics database unavailable or another writer is active', file=sys.stderr)
        return 3


if __name__ == '__main__':
    raise SystemExit(main())
