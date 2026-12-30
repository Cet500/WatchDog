"""UI25 regression: catalog, roundtrip, validation, and current module fields."""

from pathlib import Path
import tempfile
import tomllib
import unittest

from watch_dog.config import CHECK_FIELDS, CONFIG_FIELDS, EXPORT_FIELDS, KINDS, load_config
from watch_dog.config_catalog import configuration_catalog
from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.model import EditorModel
from watch_dog.config_editor.view import add_rows, overview_rows, section_rows
from watch_dog.metrics.config import (
    GROUP_FIELDS, GROUPS, STAGE_FIELDS, STORAGE_FIELDS, load_metrics_config,
)
from watch_dog.processes.config import (
    CENSUS_FIELDS, CGROUP_IO_FIELDS, CONFIG_FIELDS as PROCESS_FIELDS, DOCKER_FIELDS,
    RULE_FIELDS, SCHEDULE_FIELDS, STORAGE_FIELDS as PROCESS_STORAGE, load_processes_config,
)


ROOT = Path(__file__).resolve().parents[2]


CORE_MIN = (
    'project_id = "ui25"\n'
    'journal_path = "journal.sqlite3"\n'
    'interval_seconds = 60\n'
    'gap_seconds = 120\n'
    'timeout_seconds = 5\n'
)

PROCESS_MIN = (
    'project_id = "ui25"\n'
    'host_id = "host-a"\n'
    '[tracked]\n'
    'enabled = true\n'
    'interval_seconds = 60\n'
    'timeout_seconds = 20\n'
    '[census]\n'
    'enabled = true\n'
    'mode = "scanner"\n'
    'interval_seconds = 600\n'
    'timeout_seconds = 30\n'
    '[docker]\n'
    'enabled = false\n'
    'interval_seconds = 30\n'
    'timeout_seconds = 10\n'
    'max_inflight = 4\n'
)

METRICS_MIN = (
    '[storage]\n'
    'path = "metrics.sqlite3"\n'
    'retention_seconds = 3600\n'
    '[[storage.stages]]\n'
    'start_age_seconds = 0\n'
    'bucket_seconds = 5\n'
    '[[storage.stages]]\n'
    'start_age_seconds = 60\n'
    'bucket_seconds = 10\n'
    '[cpu]\n'
    'enabled = true\n'
    'interval_seconds = 5\n'
    '[smart]\n'
    'enabled = true\n'
    'interval_seconds = 3600\n'
    '[pressure]\n'
    'enabled = false\n'
    'interval_seconds = 5\n'
)


def _write(folder, name, text, newline='\n'):
    path = Path(folder) / name
    payload = text.replace('\n', newline).encode('utf-8')
    path.write_bytes(payload)
    return path, payload


def _select(model, label):
    for _ in range(len(model.frame.rows) + 1):
        row = model.frame.rows[model.frame.cursor]
        if label in row.label:
            return row
        model.handle('down')
    raise AssertionError(label)


class CatalogMatchesLoadersTests(unittest.TestCase):
    def test_catalog_lists_current_core_metrics_and_processes_fields(self):
        catalog = configuration_catalog()
        self.assertEqual(catalog['version'], 1)
        modules = catalog['modules']

        core = modules['core']
        self.assertEqual(core['default_file'], 'watch-dog.toml')
        self.assertEqual(core['root_fields'], sorted(CONFIG_FIELDS))
        self.assertEqual(core['tables']['checks'], sorted(CHECK_FIELDS))
        self.assertEqual(core['tables']['export'], sorted(EXPORT_FIELDS))
        self.assertEqual(set(core['check_kinds']), set(KINDS))
        self.assertEqual(core['check_kinds']['ping'], ['host'])
        self.assertIn('interval_seconds', core['tables']['checks'])

        metrics = modules['metrics']
        self.assertEqual(metrics['default_file'], 'watch-dog-metrics.toml')
        self.assertEqual(metrics['root_fields'], sorted({'storage', *GROUPS}))
        self.assertEqual(metrics['tables']['storage'], sorted(STORAGE_FIELDS))
        self.assertEqual(metrics['tables']['storage.stages'], sorted(STAGE_FIELDS))
        self.assertIn('smart', GROUPS)
        self.assertIn('pressure', GROUPS)
        self.assertEqual(metrics['tables']['smart'], sorted(GROUP_FIELDS['smart']))
        self.assertEqual(metrics['tables']['pressure'], sorted(GROUP_FIELDS['pressure']))
        for name in GROUPS:
            self.assertEqual(metrics['tables'][name], sorted(GROUP_FIELDS[name]))

        processes = modules['processes']
        self.assertEqual(processes['default_file'], 'watch-dog-processes.toml')
        self.assertEqual(processes['root_fields'], sorted(PROCESS_FIELDS))
        self.assertEqual(processes['tables']['storage'], sorted(PROCESS_STORAGE))
        self.assertEqual(processes['tables']['tracked'], sorted(SCHEDULE_FIELDS))
        self.assertEqual(processes['tables']['census'], sorted(CENSUS_FIELDS))
        self.assertEqual(processes['tables']['docker'], sorted(DOCKER_FIELDS))
        self.assertEqual(processes['tables']['cgroup_io'], sorted(CGROUP_IO_FIELDS))
        self.assertEqual(processes['tables']['rules'], sorted(RULE_FIELDS))
        self.assertEqual(processes['tables']['cgroup_io'], ['enabled'])


class PublicExampleRoundtripTests(unittest.TestCase):
    def test_open_without_edits_keeps_example_bytes(self):
        cases = (
            ('core', ROOT / 'examples' / 'watch-dog.toml'),
            ('core', ROOT / 'examples' / 'watch-dog-schedule.toml'),
            ('metrics', ROOT / 'examples' / 'watch-dog-metrics.toml'),
            ('processes', ROOT / 'examples' / 'watch-dog-processes.toml'),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for module, source in cases:
                with self.subTest(module=module, name=source.name):
                    raw = source.read_bytes()
                    path = Path(tmp) / source.name
                    path.write_bytes(raw)
                    session = EditSession.open(module, path)
                    self.assertFalse(session.changed)
                    self.assertEqual(session.rendered_bytes(), raw)
                    self.assertEqual(session.save().status, 'unchanged')
                    self.assertEqual(path.read_bytes(), raw)

    def test_metrics_example_keeps_smart_pressure_and_compact_stages(self):
        raw = (ROOT / 'examples' / 'watch-dog-metrics.toml').read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog-metrics.toml'
            path.write_bytes(raw)
            session = EditSession.open('metrics', path)
            loaded = session.validate()
            self.assertEqual(loaded.group('smart').interval_seconds, 3600)
            self.assertFalse(loaded.group('pressure').enabled)
            self.assertEqual(loaded.group('pressure').interval_seconds, 5)
            self.assertEqual(
                [(stage.start_age_seconds, stage.bucket_seconds) for stage in loaded.storage.stages],
                [(0, 5), (14400, 10), (43200, 30), (86400, 60), (1296000, 300), (2592000, 1800)],
            )
            labels = [row.label for row in overview_rows(session)]
            self.assertTrue(any(label.startswith('smart') for label in labels))
            self.assertTrue(any(label.startswith('pressure') for label in labels))
            self.assertTrue(any(label.startswith('stage 1') for label in labels))
            self.assertEqual(session.rendered_bytes(), raw)

    def test_core_example_keeps_icmp_intervals(self):
        raw = (ROOT / 'examples' / 'watch-dog.toml').read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            loaded = session.validate()
            ping = {check.id: check for check in loaded.checks if check.kind == 'ping'}
            self.assertEqual(ping['ping-ya'].interval_seconds, 30)
            self.assertEqual(ping['ping-google'].interval_seconds, 60)
            self.assertTrue(ping['ping-ya'].interval_explicit)
            labels = [row.label for row in overview_rows(session)]
            self.assertIn('[ping]  ping-ya  off', labels)
            self.assertEqual(session.rendered_bytes(), raw)

    def test_processes_example_without_cgroup_io_stays_disabled(self):
        raw = (ROOT / 'examples' / 'watch-dog-processes.toml').read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog-processes.toml'
            path.write_bytes(raw)
            session = EditSession.open('processes', path)
            self.assertFalse(session.validate().cgroup_io.enabled)
            self.assertNotIn('cgroup_io', session.doc)
            self.assertEqual(session.rendered_bytes(), raw)
            loaded = load_processes_config(path)
            self.assertFalse(loaded.cgroup_io.enabled)


class ProcessesCgroupIoEditorTests(unittest.TestCase):
    def test_existing_cgroup_io_is_visible_and_roundtrips(self):
        text = PROCESS_MIN + '[cgroup_io]\nenabled = true\n# keep-cgroup-comment\n'
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'watch-dog-processes.toml', text, newline='\r\n')
            session = EditSession.open('processes', path)
            self.assertTrue(session.validate().cgroup_io.enabled)
            labels = [row.label for row in overview_rows(session)]
            self.assertIn('cgroup_io', labels)
            self.assertIn('Cgroup I/O', labels)
            fields = section_rows(session, ('cgroup_io',))
            self.assertEqual([row.pointer[-1] for row in fields], ['enabled'])
            self.assertEqual(fields[0].value_kind, 'bool')
            self.assertEqual(session.rendered_bytes(), raw)

            model = EditorModel(session)
            shown = '\n'.join(str(line) for line in model.lines(40, 80))
            self.assertIn('cgroup_io', shown)
            _select(model, 'cgroup_io')
            model.handle('enter')
            enabled = _select(model, 'enabled')
            self.assertIn('yes', enabled.label)
            model.handle('enter')
            self.assertEqual(model.mode, 'toggle')
            model.handle('enter')
            self.assertFalse(session.validate().cgroup_io.enabled)
            self.assertEqual(session.save().status, 'saved')
            saved = path.read_bytes()
            self.assertNotIn(b'\n', saved.replace(b'\r\n', b''))
            self.assertIn(b'keep-cgroup-comment', saved)
            self.assertTrue(tomllib.loads(saved.decode('utf-8').replace('\r\n', '\n'))['tracked']['enabled'])
            reloaded = load_processes_config(path)
            self.assertFalse(reloaded.cgroup_io.enabled)

    def test_missing_cgroup_io_can_be_added_without_enabling_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'watch-dog-processes.toml', PROCESS_MIN)
            session = EditSession.open('processes', path)
            self.assertFalse(session.validate().cgroup_io.enabled)
            self.assertNotIn('cgroup_io', [row.label for row in overview_rows(session)])
            add_labels = [row.label for row in add_rows(session)]
            self.assertIn('Add cgroup_io', add_labels)
            self.assertNotIn('Open cgroup_io', add_labels)

            model = EditorModel(session)
            model.handle('add')
            _select(model, 'Add cgroup_io')
            model.handle('enter')
            self.assertEqual(model.mode, 'list')
            self.assertIn('cgroup_io', session.doc)
            self.assertFalse(session.validate().cgroup_io.enabled)
            self.assertEqual([row.pointer[-1] for row in model.frame.rows], ['enabled'])
            self.assertEqual(session.save().status, 'saved')
            saved = path.read_text(encoding='utf-8')
            self.assertIn('[cgroup_io]', saved)
            self.assertIn('enabled = false', saved)
            self.assertFalse(load_processes_config(path).cgroup_io.enabled)
            self.assertNotEqual(path.read_bytes(), raw)

            opened = EditSession.open('processes', path)
            self.assertIn('Open cgroup_io', [row.label for row in add_rows(opened)])
            self.assertIn('cgroup_io  off', [row.label for row in overview_rows(opened)])

    def test_cgroup_io_rejects_unknown_fields_and_non_boolean_enabled(self):
        samples = (
            PROCESS_MIN + '[cgroup_io]\nenabled = "yes"\n',
            PROCESS_MIN + '[cgroup_io]\ninterval_seconds = 5\n',
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, text in enumerate(samples):
                with self.subTest(text=text):
                    path, raw = _write(tmp, f'bad-{index}.toml', text)
                    with self.assertRaises(ConfigEditError):
                        EditSession.open('processes', path)
                    self.assertEqual(path.read_bytes(), raw)

            path, _raw = _write(tmp, 'ok.toml', PROCESS_MIN + '[cgroup_io]\nenabled = false\n')
            session = EditSession.open('processes', path)
            with self.assertRaises(ConfigEditError) as bad:
                session.set_value(('field', 'cgroup_io', 'enabled'), 'yes')
            self.assertIn('boolean', str(bad.exception).lower())
            self.assertFalse(session.changed)
            self.assertFalse(session.doc['cgroup_io']['enabled'])

    def test_unrelated_processes_edit_keeps_cgroup_io_section(self):
        text = PROCESS_MIN + '[cgroup_io]\nenabled = true\n'
        with tempfile.TemporaryDirectory() as tmp:
            path, _raw = _write(tmp, 'watch-dog-processes.toml', text)
            session = EditSession.open('processes', path)
            session.set_value(('field', 'tracked', 'interval_seconds'), 30)
            self.assertEqual(session.save().status, 'saved')
            loaded = load_processes_config(path)
            self.assertEqual(loaded.tracked.interval_seconds, 30)
            self.assertTrue(loaded.cgroup_io.enabled)
            parsed = tomllib.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(parsed['cgroup_io'], {'enabled': True})


class MetricsCompactSmartPressureTests(unittest.TestCase):
    def test_compact_stage_edit_roundtrip_and_invalid_width_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'watch-dog-metrics.toml', METRICS_MIN)
            session = EditSession.open('metrics', path)
            session.set_value(('field', 'storage', 'stages', 1, 'bucket_seconds'), 15)
            with self.assertRaises(ConfigEditError) as bad:
                session.set_value(('field', 'storage', 'stages', 1, 'bucket_seconds'), 7)
            self.assertIn('bucket', str(bad.exception).lower())
            self.assertEqual(session.doc['storage']['stages'][1]['bucket_seconds'], 15)
            self.assertEqual(session.save().status, 'saved')
            loaded = load_metrics_config(path)
            self.assertEqual(loaded.storage.stages[1].bucket_seconds, 15)
            self.assertEqual(loaded.group('smart').interval_seconds, 3600)
            self.assertFalse(loaded.group('pressure').enabled)
            self.assertNotEqual(path.read_bytes(), raw)

    def test_smart_and_pressure_can_be_edited_and_invalid_interval_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _raw = _write(tmp, 'watch-dog-metrics.toml', METRICS_MIN)
            session = EditSession.open('metrics', path)
            session.set_value(('field', 'smart', 'interval_seconds'), 1800)
            session.set_value(('field', 'pressure', 'enabled'), True)
            with self.assertRaises(ConfigEditError):
                session.set_value(('field', 'pressure', 'interval_seconds'), 0)
            self.assertEqual(session.doc['pressure']['interval_seconds'], 5)
            self.assertEqual(session.save().status, 'saved')
            loaded = load_metrics_config(path)
            self.assertEqual(loaded.group('smart').interval_seconds, 1800)
            self.assertTrue(loaded.group('pressure').enabled)
            self.assertEqual(loaded.group('pressure').interval_seconds, 5)

            model = EditorModel(EditSession.open('metrics', path))
            labels = [row.label for row in model.frame.rows]
            self.assertTrue(any(label.startswith('smart') for label in labels))
            self.assertTrue(any(label.startswith('pressure') for label in labels))
            _select(model, 'pressure')
            model.handle('enter')
            enabled = _select(model, 'enabled')
            self.assertEqual(enabled.value_kind, 'bool')
            self.assertIn('yes', enabled.label)

    def test_metrics_add_list_offers_missing_smart_and_pressure(self):
        text = (
            '[storage]\npath = "metrics.sqlite3"\n'
            '[cpu]\nenabled = true\ninterval_seconds = 5\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path, _raw = _write(tmp, 'watch-dog-metrics.toml', text)
            session = EditSession.open('metrics', path)
            labels = [row.label for row in add_rows(session)]
            self.assertIn('Add smart', labels)
            self.assertIn('Add pressure', labels)
            session.add_group('pressure')
            loaded = session.validate()
            self.assertFalse(loaded.group('pressure').enabled)
            session.add_group('smart')
            loaded = session.validate()
            self.assertTrue(loaded.group('smart').enabled)
            self.assertEqual(loaded.group('smart').interval_seconds, 3600)


class SourceOverviewTests(unittest.TestCase):
    def test_core_export_does_not_inherit_collector_defaults(self):
        text = CORE_MIN + '[export]\nroot="exports"\n[[checks]]\nid="ready"\nkind="file"\npath="ok"\n'
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'watch-dog.toml', text)
            session = EditSession.open('core', path)
            fields = section_rows(session, ('export',))
            self.assertTrue(any('exports' in row.label for row in fields))
            self.assertFalse(any('(default)' in row.label for row in fields))
            self.assertEqual(raw, path.read_bytes())

    def test_omitted_storage_uses_runtime_defaults_before_and_after_add(self):
        for module, text in (('metrics', '[cpu]\ninterval_seconds = 30\n'), ('processes', PROCESS_MIN)):
            with self.subTest(module), tempfile.TemporaryDirectory() as tmp:
                path, raw = _write(tmp, 'profile.toml', '# Keep this comment\n' + text)
                session = EditSession.open(module, path)
                expected = session.validate().storage
                model = EditorModel(session)
                row = _select(model, 'storage  data/')
                self.assertIn(expected.path.name, row.label)
                self.assertIn('(default)', row.label)
                self.assertFalse(session.changed)
                if module == 'processes':
                    self.assertIn(str(expected.event_retention_seconds), model._guide())
                    model.handle('lang')
                    self.assertIn('события', model._guide())
                    model.handle('lang')
                model.handle('enter')
                self.assertEqual(model.frame.rows[model.frame.cursor].label, 'Add storage')
                model.handle('enter')
                _select(model, 'path')
                self.assertIn('SQLite', model._guide())
                model.handle('lang')
                self.assertIn('папки', model._guide())
                self.assertEqual(expected, session.validate().storage)
                self.assertEqual(raw, path.read_bytes())
                self.assertEqual(session.save().status, 'saved')
                self.assertIn('# Keep this comment', path.read_text(encoding='utf-8'))
                self.assertEqual(expected, EditSession.open(module, path).validate().storage)

    def test_implicit_and_empty_rollup_schedules_are_distinguishable(self):
        for stages, key in (('', 'stages:default'), ('stages = []\n', 'stages:empty')):
            with self.subTest(key), tempfile.TemporaryDirectory() as tmp:
                path, raw = _write(tmp, 'metrics.toml', '[storage]\n' + stages)
                session = EditSession.open('metrics', path)
                model = EditorModel(session)
                self.assertIn(key, {r.key for r in model.frame.rows})
                self.assertFalse(session.changed)
                model.handle('add')
                _select(model, 'Storage stage')
                self.assertEqual('replaces' in model._guide(), not stages)
                model.handle('enter')
                self.assertEqual('replaces' in model.notice, not stages)
                self.assertEqual(1, len(session.doc['storage']['stages']))
                self.assertEqual(raw, path.read_bytes())
                session.save()
                self.assertEqual(1, len(load_metrics_config(path).storage.stages))

    def test_append_inline_tables_preserves_comments_and_opens_again(self):
        examples = (
            ('metrics', 'storage = {path="m.sqlite3"}', 'storage', 'stages'),
            ('core', 'project_id="demo"\nchecks=[{id="c",kind="file",path="."}]', None, 'checks'),
            ('processes', 'project_id="demo"\nrules=[]', None, 'rules'),
        )
        for module, text, table, key in examples:
            with self.subTest(module), tempfile.TemporaryDirectory() as tmp:
                path, _raw = _write(tmp, 'profile.toml', text + ' # original\n')
                session = EditSession.open(module, path)
                if module == 'metrics':
                    session.add_stage()
                elif module == 'core':
                    session.add_check('command', 'new')
                else:
                    session.add_rule('new')
                session.save()
                doc = EditSession.open(module, path).doc
                items = doc[table][key] if table else doc[key]
                self.assertEqual(len(items), 2 if module == 'core' else 1)
                self.assertIn('# original', path.read_text(encoding='utf-8'))

    def test_metrics_show_effective_defaults_and_disabled_groups_without_adding_sections(self):
        text = '[cpu]\ninterval_seconds = 2\n[disk]\nenabled = false\n[network]\nenabled = false\ninterval_seconds = 7\n'
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'metrics.toml', text)
            session = EditSession.open('metrics', path)
            model = EditorModel(session)
            labels = {row.key: row.label for row in model.frame.rows}
            self.assertEqual(labels['group:cpu'], 'cpu  2s')
            self.assertEqual(labels['group:disk'], 'disk  off')
            self.assertEqual(labels['group:network'], 'network  off')
            self.assertEqual(labels['group:smart'], 'smart  3600s (default)')
            self.assertEqual(labels['group:pressure'], 'pressure  off (default)')
            _select(model, 'smart')
            model.handle('enter')
            self.assertEqual(model.frame.rows[model.frame.cursor].label, 'Add smart')
            model.handle('back')
            self.assertFalse(session.changed)
            self.assertEqual(session.rendered_bytes(), raw)
            self.assertNotIn('smart', session.doc)

    def test_process_sources_match_loader_and_make_adding_an_override_explicit(self):
        text = (
            'project_id = "demo"\n[tracked]\nenabled = false\n[census]\ninterval_seconds = 70\n'
            '[[rules]]\nid = "inactive"\nenabled = false\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'processes.toml', text)
            session = EditSession.open('processes', path)
            model = EditorModel(session)
            labels = {row.key: row.label for row in model.frame.rows}
            self.assertEqual(labels['schedule:tracked'], 'tracked  off')
            self.assertEqual(labels['schedule:census'], 'census  70s')
            self.assertEqual(labels['docker'], 'docker  30s (default)')
            self.assertEqual(labels['rule:0:inactive'], 'inactive  off')
            _select(model, 'docker')
            model.handle('enter')
            self.assertEqual(model.frame.rows[model.frame.cursor].label, 'Add docker')
            model.handle('enter')
            self.assertTrue(session.changed)
            self.assertEqual(path.read_bytes(), raw)
            model.handle('enter')
            model.handle('enter')
            self.assertFalse(session.validate().docker.enabled)
            model.handle('back')
            model.handle('back')
            self.assertIn('docker  off', [row.label for row in model.frame.rows])
            self.assertEqual(session.save().status, 'saved')
            self.assertFalse(load_processes_config(path).docker.enabled)

    def test_editor_uses_source_intervals_instead_of_check_overrides(self):
        for module, name, text in (
                ('metrics', 'cpu', '[cpu]\ninterval_seconds = 1\n'),
                ('processes', 'tracked', 'project_id = "demo"\n[tracked]\ninterval_seconds = 60\n')):
            with self.subTest(module), tempfile.TemporaryDirectory() as tmp:
                path, _raw = _write(tmp, 'profile.toml', text)
                session = EditSession.open(module, path)
                model = EditorModel(session)
                _select(model, name)
                model.handle('enter')
                self.assertIn('yes (default)', _select(model, 'enabled').label)
                model.handle('enter')
                self.assertFalse(model.toggle_value)
                model.handle('back')
                _select(model, 'interval_seconds')
                self.assertIn('poll', model._guide())
                self.assertEqual('new database' in model._guide(), module == 'metrics')
                model.handle('lang')
                model.handle('enter')
                self.assertIn('опрос', model._guide())
                self.assertEqual('новая база' in model._guide(), module == 'metrics')
                self.assertNotIn('наследует', model._guide())


class CoreIcmpIntervalTests(unittest.TestCase):
    def test_ping_interval_choice_roundtrip_and_aligned_validation(self):
        text = (
            CORE_MIN
            + '[[checks]]\nid = "edge"\nkind = "ping"\nhost = "127.0.0.1"\n'
            + '[[checks]]\nid = "web"\nkind = "http"\nurl = "http://127.0.0.1/"\n'
            + 'interval_seconds = 30\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'watch-dog.toml', text)
            session = EditSession.open('core', path)
            loaded = session.validate()
            ping = next(check for check in loaded.checks if check.id == 'edge')
            self.assertFalse(ping.interval_explicit)
            self.assertEqual(ping.interval_seconds, 60)

            model = EditorModel(session)
            _select(model, '[ping]  edge')
            model.handle('enter')
            inherit = _select(model, 'interval_seconds')
            self.assertIn('inherits 60', inherit.label)
            self.assertEqual(inherit.value_kind, 'choice')
            model.handle('enter')
            self.assertEqual(model.mode, 'choice')
            shown = '\n'.join(str(line) for line in model.lines(24, 80))
            self.assertIn('10', shown)
            self.assertIn('3600', shown)
            while model._choices()[model.choice_index] != 10:
                model.handle('down')
            model.handle('enter')
            self.assertEqual(session.validate().checks[0].interval_seconds, 10)
            self.assertTrue(session.validate().aligned_schedule)
            self.assertEqual(session.save().status, 'saved')
            saved = load_config(path, require_runtime=False)
            self.assertEqual(saved.checks[0].kind, 'ping')
            self.assertEqual(saved.checks[0].interval_seconds, 10)
            self.assertNotEqual(path.read_bytes(), raw)

            session = EditSession.open('core', path)
            with self.assertRaises(ConfigEditError) as bad:
                session.set_value(('field', 'checks', 0, 'interval_seconds'), 7)
            self.assertIn('allowed values', str(bad.exception))
            self.assertEqual(session.validate().checks[0].interval_seconds, 10)

    def test_invalid_icmp_interval_in_file_is_not_opened(self):
        text = (
            CORE_MIN
            + '[[checks]]\nid = "edge"\nkind = "ping"\nhost = "127.0.0.1"\n'
            + 'interval_seconds = 7\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = _write(tmp, 'watch-dog.toml', text)
            with self.assertRaises(ConfigEditError) as bad:
                EditSession.open('core', path)
            self.assertIn('edge', str(bad.exception))
            self.assertEqual(path.read_bytes(), raw)


if __name__ == '__main__':
    unittest.main()
