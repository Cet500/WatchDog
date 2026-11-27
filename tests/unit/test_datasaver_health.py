import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest

from watch_dog.datasaver import assess_health


NOW = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def point(quality='complete', capture=None):
    return {
        'run_id': 'run-1',
        'capture_finished_at': stamp(capture or (NOW - timedelta(minutes=4))),
        'quality': quality,
        'core_usable': True,
    }


def attempt(outcome='complete', finished=True):
    return {
        'run_id': 'run-1',
        'started_at': stamp(NOW - timedelta(minutes=5)),
        'finished_at': stamp(NOW - timedelta(minutes=4)) if finished and outcome != 'running' else None,
        'outcome': outcome,
        'reason_code': None,
    }


def document(**overrides):
    body = {
        'kind': 'datasaver.health',
        'version': 1,
        'project_id': 'site',
        'instance_id': 'backup',
        'generated_at': stamp(NOW),
        'last_attempt': attempt(),
        'last_usable': point(),
        'last_complete': point(),
        'operation': None,
        'destinations': [],
        'integrity': {'status': 'unknown', 'checked_at': None, 'scope': None},
        'restore_drill': {'status': 'unknown', 'checked_at': None, 'scope': None},
    }
    body.update(overrides)
    return body


def policy(**extra):
    body = {'project_id': 'site', 'instance_id': 'backup', 'clock_skew_seconds': 300}
    body.update(extra)
    return body


class HealthConsumerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, payload):
        path = self.root / 'health.json'
        if isinstance(payload, str):
            path.write_text(payload, encoding='utf-8')
        else:
            path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def assess(self, payload, **options):
        return assess_health(self.write(payload), policy(**options), NOW)

    def test_valid_document_without_policy_is_readable_and_freshness_stays_unchecked(self):
        result = self.assess(document(last_attempt=attempt('failed')))
        self.assertEqual((result.status, result.reason_code), ('ok', 'health_readable'))
        self.assertIn('freshness=unchecked', result.detail)
        self.assertIn('backup_freshness=unchecked', result.detail)
        self.assertIn('attempt=failed', result.detail)
        self.assertIn('operation=absent', result.detail)
        self.assertNotIn('freshness=fresh', result.detail)

    def test_invalid_document_is_not_a_current_success(self):
        cases = {
            'missing': (None, 'export_missing'),
            'oversize': ('x' * 65537, 'export_invalid'),
            'duplicate': ('{"kind":"datasaver.health","kind":"datasaver.health"}', 'export_invalid'),
            'version-bool': (document(version=True), 'export_invalid'),
            'version-next': (document(version=2), 'export_unsupported'),
            'kind': (document(kind='other'), 'export_unsupported'),
            'identity': (document(project_id='other'), 'export_identity_mismatch'),
            'future': (document(generated_at=stamp(NOW + timedelta(hours=2))), 'export_clock_invalid'),
            'reversed': (document(last_attempt=dict(attempt(), finished_at=stamp(NOW - timedelta(hours=2)))), 'export_clock_invalid'),
            'too-many': (document(destinations=[self.destination(str(i)) for i in range(17)]), 'export_invalid'),
        }
        for name, (payload, reason) in cases.items():
            with self.subTest(name=name):
                if name == 'missing':
                    result = assess_health(self.root / 'absent.json', policy(), NOW)
                else:
                    result = self.assess(payload)
                self.assertEqual(result.status, 'unknown', result.detail)
                self.assertEqual(result.reason_code, reason)
                self.assertNotIn('secret-value', result.detail)

    def test_extra_fields_are_ignored_and_not_copied_into_the_result(self):
        payload = document()
        payload['password'] = 'secret-value'
        result = self.assess(payload)
        self.assertEqual(result.status, 'ok')
        self.assertNotIn('secret-value', result.detail)

    def test_access_and_io_are_unknown(self):
        path = self.write(document())
        with patch.object(Path, 'open', side_effect=PermissionError):
            denied = assess_health(path, policy(), NOW)
        with patch.object(Path, 'open', side_effect=OSError):
            failed = assess_health(path, policy(), NOW)
        self.assertEqual((denied.status, denied.reason_code), ('unknown', 'export_access'))
        self.assertEqual((failed.status, failed.reason_code), ('unknown', 'export_io'))

    def test_pause_is_not_a_heartbeat_failure(self):
        paused = document(generated_at=stamp(NOW - timedelta(minutes=30)), operation=None)
        self.assertEqual(self.assess(paused, stale_export_seconds=7200).status, 'ok')
        stale = self.assess(paused, stale_export_seconds=600)
        self.assertEqual((stale.status, stale.reason_code), ('fail', 'stale_export'))

    def test_partial_attempt_does_not_prove_a_usable_backup(self):
        payload = document(last_attempt=attempt('partial'), last_usable=None, last_complete=None)
        self.assertEqual(self.assess(payload, require_usable=True).reason_code, 'backup_unusable')
        partial = document(last_attempt=attempt('partial'), last_usable=point('partial'), last_complete=None)
        usable = self.assess(partial, require_usable=True)
        self.assertEqual((usable.status, usable.reason_code), ('ok', 'health_accepted'))
        self.assertIn('attempt=partial', usable.detail)
        self.assertEqual(self.assess(partial, require_complete=True).reason_code, 'backup_incomplete')

    def test_failed_attempt_stays_distinct_from_a_previous_usable_point(self):
        payload = document(last_attempt=attempt('failed'))
        result = self.assess(payload, require_usable=True)
        self.assertEqual(result.status, 'ok')
        self.assertIn('attempt=failed', result.detail)
        self.assertIn('usable=complete', result.detail)

    def test_late_delivery_does_not_refresh_an_old_capture(self):
        old = NOW - timedelta(days=2)
        destination = self.destination('offsite', confirmed=old, confirmed_at=NOW)
        payload = document(destinations=[destination])
        stale = self.assess(payload, destinations=['offsite'], stale_backup_seconds=3600)
        self.assertEqual(stale.reason_code, 'stale_backup')
        fresh_capture = self.destination('offsite', confirmed=NOW - timedelta(seconds=10), confirmed_at=NOW - timedelta(seconds=10))
        accepted = self.assess(
            document(destinations=[fresh_capture]), destinations=['offsite'], stale_backup_seconds=3600)
        self.assertEqual(accepted.status, 'ok')
        self.assertIn('backup_freshness=fresh', accepted.detail)

    def test_repository_change_does_not_inherit_confirmation(self):
        first = self.destination('offsite', repository='repo-a', confirmed=NOW - timedelta(minutes=1))
        self.assertEqual(self.assess(document(destinations=[first]), destinations=['offsite']).status, 'ok')
        second = self.destination('offsite', repository='repo-b')
        changed = self.assess(document(destinations=[second]), destinations=['offsite'])
        self.assertEqual((changed.status, changed.reason_code), ('fail', 'destination_unconfirmed'))

    def test_remote_failure_is_visible_while_the_confirmed_point_remains(self):
        destination = self.destination(
            'offsite', confirmed=NOW - timedelta(minutes=1), delivery=attempt('failed'))
        result = self.assess(document(destinations=[destination]), destinations=['offsite'])
        self.assertEqual(result.status, 'ok')
        self.assertIn('delivery=failed', result.detail)
        self.assertIn('repository=repo-a', result.detail)

    def test_integrity_and_restore_policies_do_not_treat_unknown_as_passed(self):
        unknown = self.assess(document(), integrity_methods=['restic'])
        self.assertEqual(unknown.reason_code, 'integrity_unverified')
        failed = document(integrity={
            'status': 'failed',
            'checked_at': stamp(NOW),
            'scope': {'type': 'restic', 'run_id': 'run-1', 'destination_id': None, 'destination_instance_id': None},
        })
        self.assertEqual(self.assess(failed, integrity_methods=['restic']).reason_code, 'integrity_failed')
        other = document(integrity={
            'status': 'passed',
            'checked_at': stamp(NOW),
            'scope': {'type': 'metadata', 'run_id': 'run-1', 'destination_id': None, 'destination_instance_id': None},
        })
        self.assertEqual(self.assess(other, integrity_methods=['restic']).reason_code, 'integrity_method')
        accepted = self.assess(other, integrity_methods=['metadata'])
        self.assertEqual(accepted.status, 'ok')
        ignored = self.assess(failed)
        self.assertEqual(ignored.reason_code, 'health_readable')
        self.assertIn('integrity=failed', ignored.detail)
        restore = document(restore_drill={
            'status': 'unknown', 'checked_at': None, 'scope': None,
        })
        self.assertEqual(self.assess(restore, restore_methods=['restic-restore']).reason_code, 'restore_unverified')

    def test_disabled_check_does_not_invent_an_incident_and_a_bad_read_closes_green(self):
        from watch_dog.config import load_config
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult
        from watch_dog.runner import run_once
        path = self.root / 'watch-dog.toml'
        path.write_text(
            'project_id="site"\njournal_path="journal.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="backup"\nkind="datasaver"\nenabled=false\n'
            'path="health.json"\nproject_id="site"\ninstance_id="backup"\n',
            encoding='utf-8')
        disabled = run_once(load_config(path))
        self.assertEqual(disabled[0]['status'], 'disabled')
        self.assertEqual(disabled[0]['reason_code'], 'config_disabled')
        path.write_text(
            'project_id="site"\njournal_path="journal-current.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="backup"\nkind="datasaver"\n'
            'path="health.json"\nproject_id="site"\ninstance_id="backup"\n',
            encoding='utf-8')
        config = load_config(path)
        at = datetime(2026, 11, 26, 2, tzinfo=timezone.utc)
        with Journal(config) as journal:
            journal.record(config.checks[0], ProbeResult('ok', 'health_accepted', 'previous'), at, 1)
        current = run_once(config)
        self.assertEqual((current[0]['status'], current[0]['reason_code']), ('unknown', 'export_missing'))
        from watch_dog.reader import read_history
        history = read_history(config.journal_path, 'backup', None, None, 10, None)
        statuses = [row['status'] for row in history['intervals']]
        self.assertEqual(statuses, ['unknown', 'ok'])
        self.assertNotEqual(history['intervals'][0]['status'], 'ok')

    def test_configuration_accepts_policy_and_export_place(self):
        from watch_dog.config import ConfigError, load_config
        path = self.root / 'watch-dog.toml'
        path.write_text(
            'project_id="site"\njournal_path="journal.sqlite3"\n'
            '[export]\ninstance_id="backup"\nroot="exports"\nperiod_seconds=86400\n'
            '[[checks]]\nid="backup"\nkind="datasaver"\npath="health.json"\n'
            'project_id="site"\ninstance_id="backup"\n'
            'stale_export_seconds=0\nstale_backup_seconds=3600\n'
            'destinations=["offsite"]\nintegrity_methods=["restic"]\n'
            'require_usable=true\nrequire_complete=false\n',
            encoding='utf-8')
        loaded = load_config(path, require_runtime=False)
        self.assertEqual(loaded.export.root, (self.root / 'exports').resolve())
        self.assertEqual(loaded.export.period_seconds, 86400)
        self.assertEqual(loaded.checks[0].options['destinations'], ['offsite'])
        self.assertEqual(loaded.checks[0].options['stale_export_seconds'], 0)
        path.write_text('project_id="site"\njournal_path="journal.sqlite3"\n[export]\nlatest=true\n', encoding='utf-8')
        with self.assertRaises(ConfigError):
            load_config(path, require_runtime=False)

    def test_enabled_backup_freshness_fails_when_there_is_no_point(self):
        empty = document(last_attempt=None, last_usable=None, last_complete=None)
        missing = self.assess(empty, stale_backup_seconds=3600)
        self.assertEqual((missing.status, missing.reason_code), ('fail', 'backup_missing'))
        unchecked = self.assess(empty)
        self.assertEqual(unchecked.reason_code, 'health_readable')
        self.assertIn('backup_freshness=unchecked', unchecked.detail)
        fresh = self.assess(document(last_complete=None), stale_backup_seconds=3600)
        self.assertEqual(fresh.status, 'ok')
        self.assertIn('backup_freshness=fresh', fresh.detail)
        stale_point = point(capture=NOW - timedelta(days=2))
        stale = self.assess(document(last_usable=stale_point, last_complete=None), stale_backup_seconds=3600)
        self.assertEqual(stale.reason_code, 'stale_backup')

    def test_destination_freshness_uses_that_destinations_capture(self):
        fresh = self.destination('offsite', confirmed=NOW - timedelta(seconds=10))
        accepted = self.assess(
            document(last_usable=None, last_complete=None, destinations=[fresh]),
            destinations=['offsite'], stale_backup_seconds=3600)
        self.assertEqual(accepted.status, 'ok')
        self.assertIn('backup_freshness=fresh', accepted.detail)
        old = self.destination('offsite', confirmed=NOW - timedelta(days=2))
        stale = self.assess(
            document(last_usable=None, last_complete=None, destinations=[old]),
            destinations=['offsite'], stale_backup_seconds=3600)
        self.assertEqual(stale.reason_code, 'stale_backup')
        absent = self.destination('offsite')
        unconfirmed = self.assess(
            document(last_usable=None, last_complete=None, destinations=[absent]),
            destinations=['offsite'], stale_backup_seconds=3600)
        self.assertEqual(unconfirmed.reason_code, 'destination_unconfirmed')

    def test_passed_check_must_match_the_current_run_and_repository(self):
        destination = self.destination('offsite', repository='repo-a', confirmed=NOW - timedelta(minutes=1))
        wrong_run = self.passed('restore-app', 'obsolete-run', 'old-repo')
        result = self.assess(
            document(destinations=[destination], restore_drill=wrong_run),
            restore_methods=['restore-app'], require_usable=True)
        self.assertEqual((result.status, result.reason_code), ('fail', 'restore_run'))
        wrong_repo = self.passed('restore-app', 'run-1', 'old-repo')
        result = self.assess(
            document(destinations=[destination], restore_drill=wrong_repo),
            restore_methods=['restore-app'], require_usable=True)
        self.assertEqual(result.reason_code, 'restore_scope')
        matched = self.passed('restore-app', 'run-1', 'repo-a')
        result = self.assess(
            document(destinations=[destination], restore_drill=matched),
            restore_methods=['restore-app'], require_usable=True)
        self.assertEqual(result.status, 'ok')
        result = self.assess(
            document(destinations=[destination], integrity=self.passed('restic', 'obsolete-run', 'repo-a')),
            integrity_methods=['restic'], require_usable=True)
        self.assertEqual(result.reason_code, 'integrity_run')
        result = self.assess(
            document(destinations=[destination], integrity=self.passed('restic', None, 'old-repo')),
            integrity_methods=['restic'], require_usable=True)
        self.assertEqual(result.reason_code, 'integrity_scope')
        result = self.assess(
            document(destinations=[destination], integrity=self.passed('restic', None, 'repo-a')),
            integrity_methods=['restic'], require_usable=True)
        self.assertEqual(result.status, 'ok')

    def test_remote_scope_uses_the_destinations_confirmed_run(self):
        destination = self.destination('offsite', repository='repo-current', confirmed=NOW - timedelta(minutes=1))
        destination['last_confirmed']['run_id'] = 'run-2'
        present = self.assess(document(destinations=[destination]), destinations=['offsite'])
        self.assertEqual(present.status, 'ok')
        self.assertIn('destination=offsite;repository=repo-current', present.detail)
        local_on_remote = self.passed('restore-app', 'run-1', 'repo-current')
        result = self.assess(
            document(destinations=[destination], restore_drill=local_on_remote),
            destinations=['offsite'], restore_methods=['restore-app'], require_usable=True)
        self.assertEqual((result.status, result.reason_code), ('fail', 'restore_run'))
        confirmed = self.passed('restore-app', 'run-2', 'repo-current')
        result = self.assess(
            document(destinations=[destination], restore_drill=confirmed),
            destinations=['offsite'], restore_methods=['restore-app'], require_usable=True)
        self.assertEqual(result.status, 'ok')
        local_scope = {
            'status': 'passed',
            'checked_at': stamp(NOW),
            'scope': {
                'type': 'restore-app',
                'run_id': 'run-1',
                'destination_id': None,
                'destination_instance_id': None,
            },
        }
        result = self.assess(
            document(destinations=[destination], restore_drill=local_scope),
            destinations=['offsite'], restore_methods=['restore-app'], require_usable=True)
        self.assertEqual(result.status, 'ok')
        local_scope['scope']['run_id'] = 'run-2'
        result = self.assess(
            document(destinations=[destination], restore_drill=local_scope),
            destinations=['offsite'], restore_methods=['restore-app'], require_usable=True)
        self.assertEqual(result.reason_code, 'restore_run')
        result = self.assess(
            document(destinations=[destination], integrity=self.passed('restic', 'run-1', 'repo-current')),
            destinations=['offsite'], integrity_methods=['restic'])
        self.assertEqual(result.reason_code, 'integrity_run')
        result = self.assess(
            document(destinations=[destination], integrity=self.passed('restic', 'run-2', 'repo-current')),
            destinations=['offsite'], integrity_methods=['restic'])
        self.assertEqual(result.status, 'ok')
        result = self.assess(
            document(destinations=[destination], integrity=self.passed('restic', None, 'repo-current')),
            destinations=['offsite'], integrity_methods=['restic'])
        self.assertEqual(result.status, 'ok')

    def passed(self, method, run_id, repository):
        return {
            'status': 'passed',
            'checked_at': stamp(NOW),
            'scope': {
                'type': method,
                'run_id': run_id,
                'destination_id': 'offsite',
                'destination_instance_id': repository,
            },
        }

    def destination(self, name, repository='repo-a', confirmed=None, confirmed_at=None, delivery=None):
        body = {
            'id': name,
            'destination_instance_id': repository,
            'latest_attempt': delivery,
            'last_confirmed': None,
        }
        if confirmed is not None:
            body['last_confirmed'] = point(capture=confirmed)
            body['last_confirmed']['confirmed_at'] = stamp(confirmed_at or confirmed)
        return body


if __name__ == '__main__':
    unittest.main()
