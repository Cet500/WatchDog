import argparse
import json
from pathlib import Path
import signal
import sqlite3
import sys
import threading
from .config import CONFIG_FILENAME, load_config, ConfigError
from .journal import JournalError
from .log import ObserverLog
from .reader import compact_snapshot, read_snapshot, read_history
from .model import parse_stamp


def default_config_path():
    directory = Path.cwd()
    pointer = directory / '.watch-dog-config'
    try:
        target = pointer.read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        config = directory / CONFIG_FILENAME
        if config.is_file():
            return config
        raise ConfigError(f'default configuration not found: {config}. Create it or pass --config PATH') from None
    except (OSError, UnicodeError):
        raise ConfigError(f'cannot read configuration path from {pointer}') from None
    if not target or len(target.splitlines()) != 1:
        raise ConfigError(f'{pointer} must contain one TOML path')
    config = directory / target
    if not config.is_file():
        raise ConfigError(f'configuration from {pointer} not found: {config}')
    return config


def module_config_path(module, explicit):
    if explicit is not None:
        if not explicit.is_file():
            raise ConfigError(
                f'configuration not found: {explicit}. Pass --config PATH to an existing file')
        return explicit
    if module == 'metrics':
        from .metrics.config import MetricsConfigError, default_metrics_config_path
        try:
            return default_metrics_config_path()
        except MetricsConfigError as exc:
            raise ConfigError(str(exc)) from None
    if module == 'processes':
        from .processes.config import ProcessesConfigError, default_processes_config_path
        try:
            return default_processes_config_path()
        except ProcessesConfigError as exc:
            raise ConfigError(str(exc)) from None
    return default_config_path()


def edit_command(module, explicit):
    path = module_config_path(module, explicit)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(f'config-edit: not a terminal: {path}', file=sys.stderr)
        return 2
    from .config_editor import ConfigEditError, run_config_edit
    try:
        return run_config_edit(path, module)
    except ConfigEditError as exc:
        print(f'configuration/input error: {exc}', file=sys.stderr)
        return 2


def check_collector_config(module, explicit):
    path = module_config_path(module, explicit)
    if module == 'metrics':
        from .metrics.config import load_metrics_config
        from .metrics.sources import require_psutil
        config = load_metrics_config(path)
    else:
        from .processes.config import load_processes_config
        from .processes.sources import require_psutil
        config = load_processes_config(path)
    require_psutil(config)
    return {'valid': True, 'module': module, 'storage_path': str(config.storage.path)}


def main(argv=None):
    from .diagnostic_cli import (
        add_diagnostics_parser, add_version_parser, cli_build_info,
        add_version_flag, emit_diagnostics, emit_version,
        format_diagnostics_text,
    )
    from .diagnostics import read_diagnostics
    parser=argparse.ArgumentParser(prog='watch-dog',description='Independent service observer')
    add_version_flag(parser, 'core')
    subs=parser.add_subparsers(dest='command',required=True)
    add_version_parser(subs)
    add_diagnostics_parser(
        subs, config_help='TOML path (default: .watch-dog-config or watch-dog.toml in the current directory)')
    subs.add_parser('config-catalog', help='list supported TOML settings as JSON')
    edit = subs.add_parser('config-edit', help='edit an existing TOML configuration in the terminal')
    edit.add_argument('module', nargs='?', choices=('core', 'metrics', 'processes'), default='core',
                      help='core, metrics, or processes (default: core)')
    edit.add_argument('--config', type=Path, help='existing TOML file')
    check = subs.add_parser('config-check', help='validate a TOML configuration without starting collection')
    check.add_argument('module', nargs='?', choices=('core', 'metrics', 'processes'), default='core',
                       help='core, metrics, or processes (default: core)')
    check.add_argument('--config', type=Path, help='TOML path (default depends on the module)')
    check.add_argument('--json', action='store_true')
    command_help = {
        'once': 'run each enabled check once',
        'run': 'run checks until stopped',
        'status': 'show the latest check snapshot',
        'history': 'show stored check intervals',
        'visual': 'browse saved observations in the terminal',
        'export': 'publish a consistent SQLite snapshot',
    }
    for name, description in command_help.items():
        p=subs.add_parser(name, help=description)
        p.add_argument('--config', type=Path, help='TOML path (default: .watch-dog-config or watch-dog.toml in the current directory)')
        p.add_argument('--json',action='store_true')
        if name=='once':
            p.add_argument('--timing', action='store_true',
                           help='split internal worker probe time from launch and IPC overhead')
        if name=='status':
            p.add_argument('--compact', action='store_true',
                           help='current checks as watch_dog.compact JSON without detail')
            p.add_argument('--diagnostics', action='store_true',
                           help='include collector writer diagnostics; JSON adds a diagnostics key')
        if name=='history':
            p.add_argument('--check'); p.add_argument('--since'); p.add_argument('--until')
            p.add_argument('--limit',type=int,default=1000); p.add_argument('--before-id',type=int)
        if name=='visual':
            p.add_argument('--metrics', type=Path, help='read-only metrics SQLite; open it with m')
            p.add_argument('--processes', type=Path, help='read-only processes SQLite; open it with p')
        if name=='export':
            p.add_argument('--generation', required=True)
            p.add_argument('--output', type=Path)
            p.add_argument('--instance')
    p=subs.add_parser('import-legacy', help='import a legacy journal')
    for field in ('source','target','project','source-id'):
        p.add_argument('--'+field,required=True)
    p.add_argument('--interval-seconds',type=float,default=300)
    p.add_argument('--gap-seconds',type=float,default=600)
    p.add_argument('--dry-run',action='store_true'); p.add_argument('--json',action='store_true')
    p=subs.add_parser('export-remove', help='remove a published export generation')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--generation', required=True)
    p.add_argument('--json', action='store_true')
    args=parser.parse_args(argv)
    if args.command == 'config-catalog':
        from .config_catalog import configuration_catalog
        print(json.dumps(configuration_catalog(), indent=2))
        return 0
    if args.command == 'config-edit':
        try:
            return edit_command(args.module, args.config)
        except ConfigError as exc:
            print(f'configuration/input error: {exc}', file=sys.stderr)
            return 2
    try:
        if args.command == 'version':
            return emit_version('core', args.json)
        if args.command == 'diagnostics':
            if args.database is not None:
                database = args.database
            else:
                config_path = args.config if args.config is not None else default_config_path()
                database = load_config(config_path, require_runtime=False).journal_path
            return emit_diagnostics(database, 'core', args.json)
        if args.command=='import-legacy':
            from .legacy import import_legacy
            out=import_legacy(args.source,args.target,project_id=args.project,source_id=args.source_id,
                              interval_seconds=args.interval_seconds,gap_seconds=args.gap_seconds,dry_run=args.dry_run)
            print(json.dumps(out,ensure_ascii=False,allow_nan=False,indent=None if args.json else 2))
            return 4 if out['rejected'] or out['conflicts'] else 0
        if args.command=='export-remove':
            from .export import perform_remove
            out, code = perform_remove(args.output, args.generation)
            print(json.dumps(out, ensure_ascii=False, allow_nan=False, indent=None if args.json else 2))
            return code
        if args.command == 'config-check' and args.module != 'core':
            out = check_collector_config(args.module, args.config)
            print(json.dumps(out, ensure_ascii=False, allow_nan=False, indent=None if args.json else 2))
            return 0
        config_path = args.config if args.config is not None else default_config_path()
        config=load_config(config_path,require_runtime=args.command not in ('status','history','visual','export'))
        log=ObserverLog(config.log_path if args.command in ('once','run') else None)
        exitcode=0
        if args.command=='config-check':
            out={'valid':True,'project_id':config.project_id,'checks':len(config.checks)}
        elif args.command=='status':
            if args.compact and args.diagnostics:
                raise ConfigError('--compact and --diagnostics cannot be combined')
            out=compact_snapshot(config) if args.compact else read_snapshot(config)
            diagnostics = None
            if args.diagnostics:
                try:
                    diagnostics = read_diagnostics(config.journal_path, 'core')
                except Exception:
                    print('collector diagnostics could not be read', file=sys.stderr)
                    return 3
                if args.json:
                    out = dict(out)
                    out['diagnostics'] = diagnostics
            if out['journal_state']!='ready': exitcode=3
        elif args.command=='history':
            out=read_history(config.journal_path,args.check,parse_stamp(args.since) if args.since else None,parse_stamp(args.until) if args.until else None,args.limit,args.before_id)
            if out.get('project_id',config.project_id)!=config.project_id:
                raise JournalError('project identity mismatch')
            if out['journal_state']!='ready': exitcode=3
        elif args.command=='visual':
            from .visual import run_visual
            return run_visual(config, metrics_path=args.metrics, processes_path=args.processes)
        elif args.command=='once':
            from .runner import run_once
            out={'kind':'watch_dog.run','version':1,'results':run_once(config, timing=args.timing)}
        elif args.command=='export':
            from .export import perform
            spec=config.export
            instance=args.instance or (spec.instance_id if spec else None)
            root=args.output or (spec.root if spec else None)
            if not instance or root is None:
                raise ConfigError('export requires instance_id and root, in [export] or on the command')
            out, exitcode = perform(
                'checks', config.journal_path, root, args.generation, config.project_id, instance,
                period_seconds=spec.period_seconds if spec else None)
        else:
            from .runner import run_daemon
            stop=threading.Event()
            for sig in (signal.SIGINT,signal.SIGTERM):
                signal.signal(sig,lambda *_:stop.set())
            run_daemon(config,stop)
            return 0
        if args.json or (args.command=='status' and args.compact):
            print(json.dumps(out,ensure_ascii=False,allow_nan=False))
        elif args.command=='status':
            print(f"{out['project_id']}: journal={out['journal_state']}")
            for item in out['checks']:
                r=item['last_result']
                print(f"{item['check_id']}: {item['observation_state']}"+(f" / {r['status']} / {r['reason_code']} / {r['detail']}" if r else ''))
            if diagnostics is not None:
                try:
                    cli_info = cli_build_info()
                except Exception:
                    print('CLI build information could not be read', file=sys.stderr)
                    return 3
                print(format_diagnostics_text(diagnostics, cli_info), end='')
        else:
            print(json.dumps(out,ensure_ascii=False,indent=2,allow_nan=False))
        return exitcode
    except (ConfigError,ValueError) as exc:
        print(f'configuration/input error: {exc}',file=sys.stderr); return 2
    except (JournalError,sqlite3.Error,OSError):
        message='storage/execution error: journal unavailable or another writer is active'
        print(message,file=sys.stderr)
        logger=locals().get('log')
        if logger is not None and logger.path is not None:
            try:
                logger.note(message+'\n')
            except OSError:
                pass
        return 3


if __name__=='__main__': sys.exit(main())
