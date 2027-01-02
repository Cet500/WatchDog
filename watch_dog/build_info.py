"""Release identity for the running WatchDog package. No git on import."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from importlib import metadata
from pathlib import Path

from watch_dog import __version__

_SHA = re.compile(r'^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$')
_DIST_NAME = 'watch-dog-core'
_GIT_TIMEOUT = 2
# Expanded by git archive for a commit or tag. In a checkout this is not a SHA.
_ARCHIVE_COMMIT = '$Format:%H$'
_IO_LIMIT = 65536
_DIRTY_PATHS = ('watch_dog', 'pyproject.toml')
_cached = None


def build_info():
    """Return version, commit, source and dirty flag for this package."""
    global _cached
    if _cached is None:
        try:
            _cached = _collect()
        except Exception:
            _cached = _result(_safe_version(), None, 'package', None)
    return dict(_cached)


def _collect():
    version = _safe_version()
    root = _checkout_root()
    if root is not None:
        commit, dirty = _git_identity(root)
        if commit is not None:
            return _result(version, commit, 'git', dirty)
        return _result(version, None, 'package', None)
    archive_commit = _full_sha(_ARCHIVE_COMMIT)
    if archive_commit is not None:
        return _result(version, archive_commit, 'archive', None)
    env_commit = _env_commit()
    if env_commit is not None:
        return _result(version, env_commit, 'build_sha', None)
    direct = _direct_url_commit()
    if direct is not None:
        return _result(version, direct, 'direct_url', None)
    return _result(version, None, 'package', None)


def _result(version, git_commit, source, dirty):
    return {
        'version': version,
        'git_commit': git_commit,
        'source': source,
        'dirty': dirty,
    }


def _safe_version():
    return __version__ if isinstance(__version__, str) else str(__version__)


def _full_sha(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _SHA.fullmatch(text) is None:
        return None
    return text.lower()


def _env_commit():
    return _full_sha(os.environ.get('WATCH_DOG_BUILD_SHA'))


def _package_dir():
    return Path(__file__).resolve().parent


def _same_path(left, right):
    try:
        return Path(left).resolve() == Path(right).resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def _checkout_root():
    package_dir = _package_dir()
    if package_dir.name != 'watch_dog':
        return None
    root = package_dir.parent
    marker = root / '.git'
    try:
        if not (marker.is_dir() or marker.is_file()):
            return None
    except OSError:
        return None
    if not _watchdog_pyproject(root):
        return None
    return root


def _watchdog_pyproject(root):
    path = root / 'pyproject.toml'
    try:
        with path.open('rb') as stream:
            raw = stream.read(_IO_LIMIT + 1)
    except OSError:
        return False
    if len(raw) > _IO_LIMIT:
        return False
    try:
        data = tomllib.loads(raw.decode('utf-8'))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return False
    project = data.get('project')
    return isinstance(project, dict) and project.get('name') == _DIST_NAME


def _git_env():
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'
    return env


def _run_git(root, args):
    command = [
        'git', '--no-pager', '--no-optional-locks',
        '-c', 'core.fsmonitor=false',
        '-c', 'core.hooksPath=' + os.devnull,
        '-C', str(root),
        *args,
    ]
    flags = {'stdin': subprocess.DEVNULL}
    if os.name == 'nt':
        flags['creationflags'] = subprocess.CREATE_NO_WINDOW
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            env=_git_env(),
            **flags,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if completed.returncode != 0:
        return None
    stdout = completed.stdout or b''
    if len(stdout) > _IO_LIMIT:
        return None
    try:
        return stdout.decode('utf-8')
    except UnicodeError:
        return None


def _git_identity(root):
    raw = _run_git(root, ['rev-parse', '--show-toplevel', '--verify', 'HEAD'])
    if raw is None:
        return None, None
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) != 2 or not _same_path(lines[0], root):
        return None, None
    commit = _full_sha(lines[1])
    if commit is None:
        return None, None
    status = _run_git(root, [
        'status', '--porcelain=v1', '--untracked-files=normal', '--', *_DIRTY_PATHS,
    ])
    if status is None:
        return commit, None
    return commit, bool(status.strip())


def _normalize_dist_name(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def _owning_distribution():
    try:
        dist = metadata.distribution(_DIST_NAME)
        name = dist.metadata['Name'] if dist.metadata is not None else None
        if not isinstance(name, str) or _normalize_dist_name(name) != _DIST_NAME:
            return None
        claimed = Path(dist.locate_file('watch_dog/__init__.py')).resolve()
        loaded = (_package_dir() / '__init__.py').resolve()
    except Exception:
        return None
    if claimed != loaded:
        return None
    return dist


def _direct_url_commit():
    dist = _owning_distribution()
    if dist is None:
        return None
    try:
        raw = dist.read_text('direct_url.json')
    except Exception:
        return None
    if not isinstance(raw, str) or not raw or len(raw) > _IO_LIMIT:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    vcs_info = payload.get('vcs_info')
    if not isinstance(vcs_info, dict) or vcs_info.get('vcs') != 'git':
        return None
    return _full_sha(vcs_info.get('commit_id'))
