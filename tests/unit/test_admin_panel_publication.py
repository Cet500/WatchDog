"""Isolated compact publication: new config, journal states, hidden fields, age."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
import json
import unittest

from watch_dog.config import load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import compact_snapshot

NOW = datetime(2027, 1, 1, 4, 14, tzinfo=timezone.utc)
TOP = {'kind', 'version', 'project_id', 'generated_at', 'journal_state', 'checks'}
ITEM = {'check_id', 'definition_id', 'observation_state', 'status', 'last_checked_at'}
MARKERS = (
    'example-secret-token', 'WD_DEMO_PASSWORD', 'db.example.invalid',
    'http://example.invalid/health', 'example-disk-path', '"detail"', '"url"',
    '"password_env"', '"journal_path"', '"observed_at"', '"last_result"',
)


def publish_compact(data, target):
    target = Path(target)
    handle = NamedTemporaryFile('w', dir=target.parent, encoding='utf-8', delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            json.dump(data, handle, ensure_ascii=False, allow_nan=False)
        temp.chmod(0o640)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


class AdminPanelPublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / 'watch-dog.toml'
        self.cfg_path.write_text(
            'project_id="example-panel"\njournal_path="journal.sqlite3"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="example-disk-path"\nmin_free_pct=10\n'
            '[[checks]]\nid="site"\nkind="http"\nenabled=false\n'
            'url="http://example.invalid/health"\n'
            '[[checks]]\nid="db"\nkind="mysql"\nenabled=false\n'
            'host="db.example.invalid"\nuser="reader"\ndatabase="site"\n'
            'password_env="WD_DEMO_PASSWORD"\n',
            encoding='utf-8',
        )
        self.cfg = load_config(self.cfg_path, require_runtime=False)
        self.out = self.root / 'out'
        self.out.mkdir()
        self.target = self.out / 'watchdog.json'

    def compact_text(self, data):
        return json.dumps(data, ensure_ascii=False, allow_nan=False)

    def assert_compact_shape(self, data):
        self.assertEqual(set(data), TOP)
        self.assertEqual((data['kind'], data['version'], data['project_id']),
                         ('watch_dog.compact', 1, 'example-panel'))
        self.assertEqual([item['check_id'] for item in data['checks']], ['disk', 'site', 'db'])
        self.assertTrue(all(set(item) == ITEM for item in data['checks']))
        self.assertEqual(
            [item['definition_id'] for item in data['checks']],
            [spec.definition_id for spec in self.cfg.checks],
        )

    def assert_hidden(self, blob):
        for marker in MARKERS:
            self.assertNotIn(marker, blob)

    def test_new_config_missing_ready_and_closed_writer(self):
        missing = compact_snapshot(self.cfg, NOW)
        self.assert_compact_shape(missing)
        self.assertEqual(missing['journal_state'], 'missing')
        self.assertEqual(missing['generated_at'], stamp(NOW))
        self.assertFalse(self.cfg.journal_path.exists())
        self.assertTrue(all(
            item['observation_state'] == 'missing' and item['status'] is None
            and item['last_checked_at'] is None
            for item in missing['checks']
        ))
        self.assert_hidden(self.compact_text(missing))

        journal = Journal(self.cfg)
        try:
            journal.record(
                self.cfg.checks[0],
                ProbeResult('ok', 'disk_ok', 'example-secret-token free'),
                NOW, 4,
            )
            ready_open = compact_snapshot(self.cfg, NOW)
        finally:
            journal.close()

        ready = compact_snapshot(self.cfg, NOW)
        self.assertEqual(ready_open['journal_state'], 'ready')
        self.assert_compact_shape(ready)
        self.assertEqual(ready['journal_state'], 'ready')
        self.assertNotEqual(ready['journal_state'], 'closed')
        disk = ready['checks'][0]
        self.assertEqual((disk['observation_state'], disk['status']), ('fresh', 'ok'))
        self.assertEqual(disk['last_checked_at'], stamp(NOW))
        self.assertTrue(all(item['status'] is None for item in ready['checks'][1:]))
        blob = self.compact_text(ready)
        self.assert_hidden(blob)
        self.assertNotIn('example-secret-token', blob)

        publish_compact(ready, self.target)
        published = json.loads(self.target.read_text(encoding='utf-8'))
        self.assertEqual(published, ready)
        self.assert_hidden(self.target.read_text(encoding='utf-8'))
        self.assertEqual(list(self.out.glob('watchdog.json')), [self.target])

    def test_published_compact_ages_without_live_reread(self):
        with Journal(self.cfg) as journal:
            journal.record(
                self.cfg.checks[0],
                ProbeResult('ok', 'disk_ok', 'example-secret-token free'),
                NOW, 4,
            )
        fresh = compact_snapshot(self.cfg, NOW)
        publish_compact(fresh, self.target)
        published = json.loads(self.target.read_text(encoding='utf-8'))

        later = NOW + timedelta(seconds=121)
        live = compact_snapshot(self.cfg, later)
        self.assertEqual(published['generated_at'], stamp(NOW))
        self.assertEqual((published['checks'][0]['observation_state'], published['checks'][0]['status']),
                         ('fresh', 'ok'))
        self.assertEqual((live['generated_at'], live['checks'][0]['observation_state'],
                          live['checks'][0]['status']),
                         (stamp(later), 'stale', None))
        self.assertEqual(published['checks'][0]['last_checked_at'], stamp(NOW))
        self.assertNotIn('gap_seconds', published)
        self.assertNotIn('interval_seconds', published)
        self.assertTrue(all('max_age_seconds' not in item for item in published['checks']))
        age = (later - datetime.fromisoformat(published['generated_at'].replace('Z', '+00:00'))).total_seconds()
        self.assertGreater(age, 60)
        self.assert_hidden(self.compact_text(published) + self.compact_text(live))


if __name__ == '__main__':
    unittest.main()
