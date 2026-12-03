"""Terminal editor for an existing WatchDog TOML file."""

from .document import ConfigEditError, EditSession
from .terminal import run_editor


def run_config_edit(path, module):
    session = EditSession.open(module, path)
    return run_editor(session)


__all__ = ['ConfigEditError', 'EditSession', 'run_config_edit', 'run_editor']
