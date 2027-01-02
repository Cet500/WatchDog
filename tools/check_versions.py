"""Check release numbers and flag components for review. Never changes versions."""
import argparse
import ast
from dataclasses import dataclass
from importlib.util import resolve_name
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = 'watch_dog/versions.py'
COLLECTORS = {'core', 'metrics', 'processes'}
ENTRY_POINTS = {
    'core': ('__main__', 'worker', 'policies'),
    'metrics': ('metrics.__main__', 'metrics.reader'),
    'processes': ('processes.__main__', 'processes.reader'),
    'visual': ('visual',),
    'config_editor': ('config_editor',),
}


def _imports(path, package):
    """Include lazy imports as well. Limit resolution to the local module graph."""
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = resolve_name('.' * node.level + (node.module or ''), package)
            yield name
            yield from (name + '.' + item.name for item in node.names)


def dependents(root):
    paths = {}
    graph = {}
    for path in (root / 'watch_dog').rglob('*.py'):
        rel = path.relative_to(root)
        package = '.'.join(rel.parent.parts)
        name = package if path.stem == '__init__' else package + '.' + path.stem
        paths[name] = rel.as_posix()
        graph[name] = set(_imports(path, package))
    # These subcommands launch independent front ends from the shared CLI.
    graph['watch_dog.cli'].difference_update({'watch_dog.visual', 'watch_dog.config_editor'})
    owners = {'main.py': {'core'}}
    for component, entries in ENTRY_POINTS.items():
        pending = ['watch_dog.' + entry for entry in entries]
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen or name not in graph:
                continue
            seen.add(name)
            owners.setdefault(paths[name], set()).add(component)
            # Importing a submodule also executes its parent package.
            pending.append(name.rpartition('.')[0])
            pending.extend(graph[name] - seen)
    return owners


@dataclass
class Manifest:
    version: str
    components: dict | None
    # Content excluding just the version declarations. A routine bump in the
    # lock file should not be reported as a change of runtime dependencies.
    remaining: dict


def _literal(text, name):
    tree = ast.parse(text)
    assignments = [node for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)]
    if len(assignments) != 1:
        raise ValueError(f'expected one literal {name}')
    node, = assignments
    tree.body.remove(node)
    return ast.literal_eval(node.value), ast.dump(tree)


def _number(value):
    if not (isinstance(value, str) and len(value) <= 128
            and re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}', value)):
        raise ValueError(f'expected X.Y.Z, got {value!r}')
    return tuple(map(int, value.split('.')))


def read_manifest(read, *, legacy=False):
    project = tomllib.loads(read('pyproject.toml'))
    lock = tomllib.loads(read('uv.lock'))
    version = project['project'].pop('version')
    _number(version)
    locked = [pkg.pop('version') for pkg in lock['package'] if pkg['name'] == project['project']['name']]
    init = 'watch_dog/__init__.py'
    runtime, code = _literal(read(init), '__version__')
    if version != runtime or locked != [version]:
        raise ValueError('versions in pyproject.toml, uv.lock and watch_dog/__init__.py must match')
    remaining = {'pyproject.toml': project, 'uv.lock': lock, init: code}
    text = read(REGISTRY)
    if text is None and legacy:
        return Manifest(version, None, remaining)
    if text is None:
        raise ValueError(f'missing {REGISTRY}')
    components, remaining[REGISTRY] = _literal(text, 'COMPONENTS')
    if not isinstance(components, dict) or components.keys() != ENTRY_POINTS.keys():
        raise ValueError('unexpected component list')
    for name, entry in components.items():
        _number(entry['version'])
        if name in COLLECTORS:
            if not (re.fullmatch(r'[0-9]{1,16}', entry['storage_schema'])
                    and re.fullmatch(r'v[0-9]{1,16}', entry['reader_contract'])):
                raise ValueError(f'invalid schema or reader version for {name}')
    return Manifest(version, components, remaining)


def _bump(before, after):
    """Negative for a downgrade, 0/1/2/3 for unchanged/patch/minor/major."""
    for level, (old, new) in enumerate(zip(_number(before), _number(after))):
        if old != new:
            return 3 - level if new > old else -1
    return 0


def compare(old, current, paths, owners):
    affected = {}
    review = []
    for path in sorted(set(paths)):
        if path in current.remaining:
            if old.remaining.get(path) == current.remaining[path]:
                continue
        elif not (path.startswith('watch_dog/') or path == 'main.py'):
            continue
        # A renamed, removed or unrecognised dependency needs human review.
        for name in sorted(owners.get(path, ENTRY_POINTS)):
            affected.setdefault(name, []).append(path)
    required = 1 if affected else 0
    if old.components is not None:
        for name, row in current.components.items():
            earlier = old.components[name]
            if any(row.get(key) != earlier.get(key) for key in ('storage_schema', 'reader_contract')):
                affected.setdefault(name, []).append('data contract')
            bump = _bump(earlier['version'], row['version'])
            if bump < 0 or (bump == 0 and name in affected):
                review.append(name)
            required = max(required, bump, int(name in affected))
    if _bump(old.version, current.version) < required:
        review.append('package')
    return {
        'previous_version': old.version, 'previous_components': old.components,
        'affected': affected, 'review': review,
    }


def _git(*args):
    result = subprocess.run(
        ['git', '--no-optional-locks', *args], cwd=ROOT, capture_output=True, timeout=20)
    if result.returncode:
        raise ValueError(f'git {args[0]} failed. Check the checkout and base revision.')
    return result.stdout.decode('utf-8')


def check_versions(base=None):
    current = read_manifest(lambda path: (ROOT / path).read_text(encoding='utf-8'))
    report = {'version': current.version, 'components': current.components, 'review': []}
    if base is None:
        return report
    if not base.strip():
        raise ValueError('--base requires a non-empty local tag or commit')
    if Path(_git('rev-parse', '--show-toplevel').strip()).resolve() != ROOT:
        raise ValueError('--base requires the repository root')
    commit = _git('rev-parse', '--verify', '--end-of-options', base + '^{commit}').strip()
    has_registry = _git('ls-tree', '--name-only', commit, '--', REGISTRY).strip()

    def previous(path):
        if path == REGISTRY and not has_registry:
            return None
        return _git('cat-file', 'blob', f'{commit}:{path}')

    old = read_manifest(previous, legacy=True)
    scope = ('--', 'watch_dog/', 'main.py', 'pyproject.toml', 'uv.lock')
    changed = _git('diff', '--name-only', '-z', '--no-renames', commit, *scope)
    added = _git('ls-files', '--others', '--exclude-standard', '-z', *scope)
    paths = (changed + added).split('\0')
    report['base_commit'] = commit
    report.update(compare(old, current, paths, dependents(ROOT)))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='compare the working tree with this local tag or commit')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        report = check_versions(args.base)
    except (OSError, ValueError, SyntaxError, KeyError, TypeError, ImportError, subprocess.SubprocessError) as exc:
        if args.json:
            print(json.dumps({'status': 'error', 'error': str(exc)}))
        else:
            print(f'Version check failed: {exc}', file=sys.stderr)
        return 2
    report['status'] = 'review' if report['review'] else 'ok'
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print('WatchDog', report['version'])
        if args.base:
            print('Base:', report['previous_version'], report['base_commit'])
            if report['previous_components'] is None:
                print('No component versions in base. Establishing initial versions.')
        for name, item in report['components'].items():
            earlier = (report.get('previous_components') or {}).get(name)
            before = f"{earlier['version']} -> " if earlier else ''
            print(f"{name:<14} {before}{item['version']}")
            paths = report.get('affected', {}).get(name)
            if paths:
                print('  ' + ', '.join(paths))
        if report['review']:
            print('Review version changes:', ', '.join(report['review']))
        else:
            print('Version check passed.')
    return int(bool(report['review']))


if __name__ == '__main__':
    raise SystemExit(main())
