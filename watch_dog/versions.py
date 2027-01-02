"""Shipped component versions and contracts, with no collector or driver imports."""

# Keep these versions independent of the Python distribution version. The
# storage schema is the writer's format, not a probe of a particular database.
COMPONENTS = {
    'core': {'version': '0.2.0', 'storage_schema': '5', 'reader_contract': 'v1'},
    'metrics': {'version': '0.2.0', 'storage_schema': '1', 'reader_contract': 'v1'},
    'processes': {'version': '0.2.0', 'storage_schema': '1', 'reader_contract': 'v1'},
    'visual': {'version': '0.1.0'},
    'config_editor': {'version': '0.1.0'},
}


def collector_versions(collector):
    entry = COMPONENTS[collector]
    return {
        'component_version': entry['version'],
        'storage_schema': entry['storage_schema'],
        'reader_contract': entry['reader_contract'],
    }
