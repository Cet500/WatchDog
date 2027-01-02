"""CLI presentation for this process build and a collector writer snapshot."""
from pathlib import Path
import argparse
import json
import sys

from .build_info import build_info
from .diagnostics import SOURCES, valid_version, _clean_commit, read_diagnostics
from .versions import COMPONENTS


def _plain(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text or any(ch in text for ch in '\r\n'):
        return None
    if '://' in text or '/' in text or '\\' in text:
        return None
    return text


def cli_build_info():
    info = build_info()
    version = info.get('version')
    commit = _clean_commit(info.get('git_commit'))
    source = info.get('source')
    dirty = info.get('dirty')
    if dirty is not None and type(dirty) is not bool:
        dirty = None
    return {
        'version': version if valid_version(version) else 'unknown',
        'git_commit': commit,
        'source': source if type(source) is str and source in SOURCES else None,
        'dirty': dirty,
    }


def version_line(info):
    version = info.get('version') or 'unknown'
    commit = info.get('git_commit')
    line = f'{version} {commit}' if commit else version
    return line + ' (dirty)' if info.get('dirty') is True else line


def _shown(value):
    if value is None:
        return 'none'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    text = _plain(value)
    return 'none' if text is None else text


def _seconds(value):
    if value is None:
        return 'none'
    return f'{float(value):.1f} s'


def _millis(value):
    if value is None:
        return 'none'
    return f'{float(value):.1f} ms'


def format_diagnostics_text(snapshot, cli_info):
    state = snapshot.get('state')
    collector = snapshot.get('collector')
    lines = [
        f'CLI: {version_line(cli_info)}',
        f"CLI component: {COMPONENTS[collector]['version']}",
        f"collector {_shown(collector)}: {_shown(state)}",
    ]
    writer = snapshot.get('writer')
    if state in ('missing', 'invalid') or not isinstance(writer, dict):
        lines.append('writer: none')
    else:
        writer_info = {
            'version': _plain(writer.get('version')) or 'unknown',
            'git_commit': _plain(writer.get('git_commit')),
        }
        lines.append(f'writer: {version_line(writer_info)}')
        lines.append(f"writer component: {writer.get('component_version') or 'unknown'}")
        lines.append(f"storage schema: {writer.get('storage_schema') or 'unknown'}")
        lines.append(f"reader contract: {writer.get('reader_contract') or 'unknown'}")
        lines.append(f"pid: {_shown(writer.get('pid'))}")
        lines.append(f"started_at: {_shown(writer.get('started_at'))}")
        if writer.get('dirty') is True:
            lines.append('writer dirty: true')
        elif writer.get('dirty') is False:
            lines.append('writer dirty: false')
    if state not in ('missing', 'invalid'):
        lines.append(f"updated_at: {_shown(snapshot.get('updated_at'))}")
        lines.append(f"uptime: {_seconds(snapshot.get('uptime_seconds'))}")
        lines.append(f"cycles: {_shown(snapshot.get('cycles'))}")
        lines.append(f"skipped_intervals: {_shown(snapshot.get('skipped_intervals'))}")
        lines.append(f"write_errors: {_shown(snapshot.get('write_errors'))}")
        duration = snapshot.get('duration_ms')
        if isinstance(duration, dict):
            lines.append(
                'duration: '
                f"last {_millis(duration.get('last'))}, "
                f"mean {_millis(duration.get('mean'))}, "
                f"max {_millis(duration.get('max'))}, "
                f"p95 {_millis(duration.get('p95'))}"
            )
        else:
            lines.append('duration: none')
    return '\n'.join(lines) + '\n'


def _version_table(client, info):
    build = info['git_commit'] or 'unknown'
    source = info['source'] or 'unknown'
    dirty = ' (dirty)' if info['dirty'] else ''
    lines = [
        f"WatchDog {info['version']}",
        f'Build: {build} ({source}){dirty}',
        f'Client: {client}',
        '',
        f"{'Component':<16}{'Version':<12}{'Storage':<10}Reader",
    ]
    for key, entry in COMPONENTS.items():
        name = key.replace('_', ' ').title()
        lines.append(f"{name:<16}{entry['version']:<12}"
                     f"{entry.get('storage_schema', '-'):<10}{entry.get('reader_contract', '-')}")
    return '\n'.join(lines)


def emit_version(client, as_json, *, short=False):
    try:
        info = cli_build_info()
    except Exception:
        print('CLI build information could not be read', file=sys.stderr)
        return 3
    if as_json:
        payload = {
            'version': info['version'],
            'git_commit': info['git_commit'],
            'source': info['source'],
            'dirty': info['dirty'],
            'client': client,
            'component_version': COMPONENTS[client]['version'],
            'components': COMPONENTS,
        }
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    elif short:
        print(version_line(info))
    else:
        print(_version_table(client, info))
    return 0


def emit_diagnostics(database, collector, as_json):
    try:
        snapshot = read_diagnostics(database, collector)
    except Exception:
        print('collector diagnostics could not be read', file=sys.stderr)
        return 3
    if as_json:
        print(json.dumps(snapshot, ensure_ascii=False, allow_nan=False))
        return 0
    try:
        info = cli_build_info()
    except Exception:
        print('CLI build information could not be read', file=sys.stderr)
        return 3
    print(format_diagnostics_text(snapshot, info), end='')
    return 0


def add_version_flag(parser, client):
    # Resolve the build only when requested. A version flag must never start a collector.
    class VersionAction(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            parser.exit(emit_version(client, as_json=False, short=True))

    parser.add_argument('--version', action=VersionAction, nargs=0, help='show this CLI build')


def add_version_parser(subs):
    parser = subs.add_parser('version', help='show this build, components and data contracts')
    parser.add_argument('--json', action='store_true')
    return parser


def add_diagnostics_parser(subs, *, config_help):
    parser = subs.add_parser(
        'diagnostics',
        help='show a read-only snapshot of the collector writer',
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--config', type=Path, help=config_help)
    source.add_argument(
        '--database', type=Path,
        help='SQLite path; configuration is not required')
    parser.add_argument('--json', action='store_true')
    return parser
