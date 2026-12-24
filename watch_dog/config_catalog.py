"""List accepted TOML keys using the configuration loaders' field sets."""

from . import config as core
from .metrics import config as metrics
from .processes import config as processes


def configuration_catalog():
    return {
        'version': 1,
        'modules': {
            'core': {
                'default_file': core.CONFIG_FILENAME,
                'root_fields': sorted(core.CONFIG_FIELDS),
                'tables': {
                    'checks': sorted(core.CHECK_FIELDS),
                    'export': sorted(core.EXPORT_FIELDS),
                },
                'check_kinds': {kind: sorted(core.KINDS[kind]) for kind in sorted(core.KINDS)},
            },
            'metrics': {
                'default_file': metrics.CONFIG_FILENAME,
                'root_fields': sorted(metrics.CONFIG_FIELDS),
                'tables': {
                    'storage': sorted(metrics.STORAGE_FIELDS),
                    'storage.stages': sorted(metrics.STAGE_FIELDS),
                    **{group: sorted(fields) for group, fields in metrics.GROUP_FIELDS.items()},
                },
            },
            'processes': {
                'default_file': processes.CONFIG_FILENAME,
                'root_fields': sorted(processes.CONFIG_FIELDS),
                'tables': {
                    'storage': sorted(processes.STORAGE_FIELDS),
                    'tracked': sorted(processes.SCHEDULE_FIELDS),
                    'census': sorted(processes.CENSUS_FIELDS),
                    'docker': sorted(processes.DOCKER_FIELDS),
                    'cgroup_io': sorted(processes.CGROUP_IO_FIELDS),
                    'rules': sorted(processes.RULE_FIELDS),
                },
            },
        },
    }
