"""Check index ownership and uniqueness across repeated starts."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.storage import ProcessesStorageError, ProcessesStore


def _config(folder):
    path = folder / 'watch-dog-processes.toml'
    path.write_text(
        'project_id = "demo"\nhost_id = "host-a"\n[storage]\npath = "processes.sqlite3"\n'
        'snapshot_retention_seconds = 600\nevent_retention_seconds = 900\n'
        'sample_retention_seconds = 720\n[docker]\nenabled = false\n'
        '[cgroup_io]\nenabled = true\n[[rules]]\nid = "app"\nsystemd_unit = "app.service"\n',
        encoding='utf-8')
    return load_processes_config(path, platform='linux')


def _indexes(conn):
    return {
        row['name']: row
        for row in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'")
    }


def _unique(conn, table, name):
    for row in conn.execute(f'PRAGMA index_list({table})'):
        if row['name'] == name:
            return int(row['unique'])
    return None


class CompactIndexControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self):
        store = ProcessesStore(_config(self.root))
        self.addCleanup(store.close)
        return store

    def test_restart_keeps_canonical_indexes(self):
        store = self.open()
        before = _indexes(store.conn)['instances_by_container']['sql']
        store.close()
        again = _indexes(self.open().conn)
        self.assertEqual(again['instances_by_container']['sql'], before)
        self.assertNotIn('samples_by_subject', again)
        self.assertNotIn('cgroup_io_samples_by_subject', again)

    def test_foreign_names_are_not_dropped(self):
        store = self.open()
        path = store.config.storage.path
        store.close()
        raw = sqlite3.connect(path)
        raw.execute('CREATE TABLE sidecar(id INTEGER PRIMARY KEY, note TEXT, container_id TEXT)')
        raw.execute('CREATE INDEX samples_by_subject ON sidecar(note)')
        raw.execute('CREATE INDEX cgroup_io_samples_by_subject ON sidecar(id)')
        raw.execute('DROP INDEX instances_by_container')
        raw.execute('CREATE INDEX instances_by_container ON sidecar(container_id)')
        raw.commit()
        raw.close()
        with self.assertRaises(ProcessesStorageError):
            ProcessesStore(_config(self.root))
        raw = sqlite3.connect(path)
        self.addCleanup(raw.close)
        names = {
            row[0]: row[1] for row in raw.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type='index'")
        }
        self.assertEqual(names['samples_by_subject'], 'sidecar')
        self.assertEqual(names['cgroup_io_samples_by_subject'], 'sidecar')
        self.assertEqual(names['instances_by_container'], 'sidecar')

    def test_unique_duplicate_name_on_samples_is_kept(self):
        store = self.open()
        store.conn.execute('CREATE UNIQUE INDEX samples_by_subject ON samples(id, slot_start)')
        store.conn.commit()
        store.close()
        again = self.open()
        self.assertEqual(_indexes(again.conn)['samples_by_subject']['tbl_name'], 'samples')
        self.assertEqual(_unique(again.conn, 'samples', 'samples_by_subject'), 1)

    def test_known_old_layout_migrates_once(self):
        store = self.open()
        store.conn.execute(
            'CREATE INDEX samples_by_subject ON samples(subject_kind, subject_id, slot_start)')
        store.conn.execute(
            'CREATE INDEX cgroup_io_samples_by_subject '
            'ON cgroup_io_samples(subject_kind, subject_id, slot_start)')
        store.conn.execute('DROP INDEX instances_by_container')
        store.conn.execute('CREATE INDEX instances_by_container ON instances(container_id)')
        store.conn.commit()
        store.close()
        again = self.open()
        names = _indexes(again.conn)
        self.assertNotIn('samples_by_subject', names)
        self.assertNotIn('cgroup_io_samples_by_subject', names)
        sql = names['instances_by_container']['sql']
        self.assertIn('WHERE container_id IS NOT NULL', sql)
        again.close()
        self.assertEqual(_indexes(self.open().conn)['instances_by_container']['sql'], sql)

    def test_wrong_container_index_is_rebuilt(self):
        store = self.open()
        store.conn.execute('DROP INDEX instances_by_container')
        store.conn.execute(
            'CREATE INDEX instances_by_container ON instances(kind) '
            'WHERE container_id IS NOT NULL')
        store.conn.commit()
        store.close()
        cols = [
            row['name'] for row in self.open().conn.execute(
                'PRAGMA index_info(instances_by_container)')
        ]
        self.assertEqual(cols, ['container_id'])

    def test_unique_container_index_is_not_dropped(self):
        store = self.open()
        path = store.config.storage.path
        store.conn.execute('DROP INDEX instances_by_container')
        store.conn.execute(
            'CREATE UNIQUE INDEX instances_by_container ON instances(container_id)')
        store.conn.commit()
        store.close()
        with self.assertRaises(ProcessesStorageError):
            ProcessesStore(_config(self.root))
        raw = sqlite3.connect(path)
        self.addCleanup(raw.close)
        sql = raw.execute(
            "SELECT sql FROM sqlite_master WHERE name='instances_by_container'").fetchone()[0]
        self.assertIn('UNIQUE', sql.upper())
        self.assertEqual(raw.execute('PRAGMA integrity_check').fetchone()[0], 'ok')


class IndexNameConflictTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_status_index_name_owned_by_another_table_is_rejected(self):
        store = ProcessesStore(_config(self.root))
        path = Path(store.config.storage.path)
        store.close()
        raw = sqlite3.connect(path)
        raw.execute('CREATE TABLE sidecar(slot_start INTEGER)')
        raw.execute('DROP INDEX cgroup_io_status_by_slot')
        raw.execute('CREATE INDEX cgroup_io_status_by_slot ON sidecar(slot_start)')
        raw.commit()
        raw.close()
        with self.assertRaises(ProcessesStorageError) as raised:
            ProcessesStore(_config(self.root))
        self.assertIn('another table', str(raised.exception))
        check = sqlite3.connect(path)
        self.addCleanup(check.close)
        owner = check.execute(
            "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?",
            ('cgroup_io_status_by_slot',)).fetchone()[0]
        self.assertEqual(owner, 'sidecar')
        self.assertEqual(check.execute('PRAGMA integrity_check').fetchone()[0], 'ok')


if __name__ == '__main__':
    unittest.main()
