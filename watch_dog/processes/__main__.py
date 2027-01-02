import argparse
import faulthandler
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from .config import ProcessesConfigError, default_processes_config_path, load_processes_config
from .docker import EngineClient
from .runner import SystemClock, run_processes
from .sources import PsutilHost, require_psutil
from .storage import ProcessesStorageError, ProcessesStore


class _DockerAdapter:
    def __init__(self, client):
        self.client = client

    def collect(self, timeout, max_inflight):
        from .docker import collect_docker
        return collect_docker(self.client, timeout, max_inflight)


def _export(args):
    import json
    from ..export import perform
    result, code = perform('processes', args.database, args.output, args.generation, args.project, args.instance)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return code


def main(argv=None):
    from ..diagnostic_cli import (
        add_diagnostics_parser, add_version_parser, add_version_flag,
        emit_diagnostics, emit_version,
    )
    parser = argparse.ArgumentParser(prog='watch-dog-processes', description='Process and container collector')
    add_version_flag(parser, 'processes')
    commands = parser.add_subparsers(dest='command', required=True)
    add_version_parser(commands)
    add_diagnostics_parser(
        commands, config_help='TOML path (default: watch-dog-processes.toml in the current directory)')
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
        return emit_version('processes', args.json)
    if args.command == 'diagnostics':
        try:
            if args.database is not None:
                database = args.database
            else:
                path = args.config if args.config is not None else default_processes_config_path()
                database = load_processes_config(path).storage.path
        except ProcessesConfigError as exc:
            print(f'configuration/input error: {exc}', file=sys.stderr)
            return 2
        return emit_diagnostics(database, 'processes', args.json)
    if args.command == 'export':
        return _export(args)
    try:
        path = args.config if args.config is not None else default_processes_config_path()
        config = load_processes_config(path)
        require_psutil(config)
        services = _services(config)
        stop = threading.Event()
        reconcile_request = threading.Event()

        def request_stop(signum, _frame):
            stop.set()

        def request_reconcile(signum, _frame):
            reconcile_request.set()

        try:
            faulthandler.enable()
        except (OSError, RuntimeError, ValueError):
            pass
        for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, 'SIGBREAK', None)):
            if sig is None:
                continue
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass
        if hasattr(signal, 'SIGHUP'):
            try:
                signal.signal(signal.SIGHUP, request_reconcile)
            except (ValueError, OSError):
                pass
        with ProcessesStore(config) as store:
            run_processes(
                config, stop, host=PsutilHost(), services=services,
                docker=_DockerAdapter(EngineClient(timeout=config.docker.timeout_seconds)),
                clock=SystemClock(), store=store, reconcile_request=reconcile_request)
        return 0
    except ProcessesConfigError as exc:
        print(f'configuration/input error: {exc}', file=sys.stderr)
        return 2
    except (ProcessesStorageError, sqlite3.Error, OSError):
        print('storage error: processes database unavailable or another writer is active', file=sys.stderr)
        return 3


def _services(config):
    if config.platform == 'linux':
        from .linux import SystemctlServices
        return SystemctlServices()

    class _NoServices:
        def lookup(self, units, timeout):
            from .sources import ServiceReport
            return ServiceReport('ok', {}, None)

    return _NoServices()


if __name__ == '__main__':
    raise SystemExit(main())
