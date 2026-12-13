from datetime import datetime, timedelta, timezone
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from watch_dog.config import ConfigError, freshness_limit, load_config
from watch_dog.model import ProbeResult
from watch_dog.runner import SLOT_SECONDS, check_due, run_daemon, run_once

UTC = timezone.utc
BASE = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


def _spec(period, explicit=True, enabled=True, ident=None):
    from watch_dog.config import CheckSpec
    name = ident or str(period)
    return CheckSpec(name, 'http', enabled, 1, None, name, {}, float(period), explicit)


class SlotMathTests(unittest.TestCase):
    def test_boundaries_fire_each_due_check_once(self):
        periods = (5, 10, 30, 60, 300, 600, 1800, 3600)
        specs = tuple(_spec(period) for period in periods)

        def due(seconds):
            slot = seconds // SLOT_SECONDS
            return [spec.id for spec in specs if check_due(spec, slot)]

        self.assertEqual(due(0), [str(period) for period in periods])
        self.assertEqual(due(5), ['5'])
        self.assertEqual(due(10), ['5', '10'])
        self.assertEqual(due(30), ['5', '10', '30'])
        self.assertEqual(due(60), ['5', '10', '30', '60'])
        self.assertEqual(due(300), ['5', '10', '30', '60', '300'])
        self.assertEqual(due(3600), [str(period) for period in periods])
        for seconds in (0, 5, 10, 30, 60, 300, 3600):
            self.assertEqual(len(due(seconds)), len(set(due(seconds))))
        self.assertNotIn('10', due(5))
        self.assertNotIn('3600', due(1800))


class AutoClock:
    def __init__(self, limit):
        self.now = 0.0
        self.limit = limit

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        if stop.is_set():
            return 'stop'
        self.now += seconds
        if self.now > self.limit:
            stop.set()
            return 'stop'
        return 'due'


class ScriptClock:
    def __init__(self):
        self.now = 0.0
        self._waiting = threading.Event()
        self._release = threading.Event()
        self._consumed = threading.Event()

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        if stop.is_set():
            return 'stop'
        self._waiting.set()
        while not self._release.wait(0.02):
            if stop.is_set():
                self._waiting.clear()
                return 'stop'
        self._release.clear()
        self._waiting.clear()
        self._consumed.set()
        return 'stop' if stop.is_set() else 'due'

    def wait_until_blocked(self):
        if not self._waiting.wait(3):
            raise AssertionError('scheduler is not waiting')

    def advance_to(self, when):
        self.wait_until_blocked()
        self.now = when
        self._release.set()
        if not self._consumed.wait(3):
            raise AssertionError('scheduler did not take the tick')
        self._consumed.clear()


class ConfigScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def load(self, text, name='watch.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_config(path, require_runtime=False)

    def test_legacy_interval_stays_valid_until_an_override_appears(self):
        legacy = self.load('project_id="demo"\ninterval_seconds=7\ngap_seconds=14\n[[checks]]\nid="disk"\nkind="disk"\n')
        self.assertFalse(legacy.aligned_schedule)
        self.assertEqual(legacy.checks[0].interval_seconds, 7)
        self.assertFalse(legacy.checks[0].interval_explicit)
        odd = self.load(
            'project_id="demo"\ninterval_seconds=0.2\ngap_seconds=1\n[[checks]]\nid="disk"\nkind="disk"\n',
            'odd.toml',
        )
        self.assertFalse(odd.aligned_schedule)
        with self.assertRaises(ConfigError) as caught:
            self.load(
                'project_id="demo"\ninterval_seconds=60\ngap_seconds=120\n'
                '[[checks]]\nid="slow"\nkind="disk"\ninterval_seconds=15\n'
            )
        message = str(caught.exception)
        self.assertIn('checks.slow.interval_seconds', message)
        self.assertIn('check slow', message)
        self.assertIn('3600', message)
        for bad in (7, 15, 26, 123, 615):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    self.load(
                        'project_id="demo"\ninterval_seconds=60\ngap_seconds=120\n'
                        f'[[checks]]\nid="slow"\nkind="disk"\ninterval_seconds={bad}\n',
                        f'bad-{bad}.toml',
                    )
        with self.assertRaises(ConfigError) as root:
            self.load(
                'project_id="demo"\ninterval_seconds=15\ngap_seconds=30\n'
                '[[checks]]\nid="fast"\nkind="disk"\ninterval_seconds=60\n'
            )
        self.assertIn('interval_seconds:', str(root.exception))
        self.assertNotIn('check fast', str(root.exception))

    def test_body_limit_and_example_schedule(self):
        for index, bad in enumerate(('0', '-1', '1.5', 'true', '"lots"')):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError) as caught:
                    self.load(
                        'project_id="demo"\n[[checks]]\nid="web"\nkind="http"\n'
                        f'url="http://127.0.0.1/"\nmax_body_bytes={bad}\n',
                        f'body-{index}.toml',
                    )
                self.assertIn('max_body_bytes', str(caught.exception))
        auto = self.load(
            'project_id="demo"\n[[checks]]\nid="web"\nkind="http"\n'
            'url="http://127.0.0.1/"\nmax_body_bytes="auto"\n'
        )
        self.assertEqual(auto.checks[0].options['max_body_bytes'], 'auto')
        with self.assertRaises(ConfigError) as strict_auto:
            self.load(
                'project_id="demo"\n[[checks]]\nid="web"\nkind="http"\n'
                'url="http://127.0.0.1/"\nmax_body_bytes="auto"\nstrict_body_limit=true\n',
                'strict-auto.toml',
            )
        self.assertIn('strict_body_limit', str(strict_auto.exception))
        self.assertIn('auto', str(strict_auto.exception))
        only_strict = self.load(
            'project_id="demo"\n[[checks]]\nid="web"\nkind="http"\n'
            'url="http://127.0.0.1/"\nstrict_body_limit=true\n',
            'only-strict.toml',
        )
        self.assertTrue(only_strict.checks[0].options['strict_body_limit'])
        self.assertNotIn('max_body_bytes', only_strict.checks[0].options)
        example = load_config(ROOT / 'examples' / 'watch-dog-schedule.toml', require_runtime=False)
        self.assertTrue(example.aligned_schedule)
        self.assertEqual([item.id for item in example.checks], ['a-ping', 'a-https', 'b-ping', 'c-ping', 'd-http'])
        self.assertEqual([item.interval_seconds for item in example.checks], [60, 300, 10, 60, 3600])
        self.assertEqual([item.interval_explicit for item in example.checks], [False, True, True, False, True])
        self.assertFalse(example.checks[3].enabled)
        self.assertEqual(example.checks[4].options['max_body_bytes'], 'auto')
        self.assertEqual(freshness_limit(example, example.checks[0]), example.gap_seconds)
        self.assertEqual(freshness_limit(example, example.checks[4]), 7200)
        same = self.load('project_id="demo"\ninterval_seconds=300\ngap_seconds=600\n[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1/"\n')
        changed = self.load(
            'project_id="demo"\ninterval_seconds=300\ngap_seconds=600\n'
            '[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1/"\ninterval_seconds=60\n',
            'changed.toml',
        )
        self.assertNotEqual(same.checks[0].definition_id, changed.checks[0].definition_id)

    def test_sqlite_keeps_both_periods_freshness_and_a_later_interval(self):
        from watch_dog.journal import Journal
        from watch_dog.reader import read_history, read_snapshot
        path = self.root / 'watch.toml'
        path.write_text(
            'project_id="slots"\njournal_path="history.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="fast"\nkind="disk"\npath="."\ninterval_seconds=10\n'
            '[[checks]]\nid="slow"\nkind="disk"\npath="."\ninterval_seconds=3600\n',
            encoding='utf-8',
        )
        cfg = load_config(path)
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        fast, slow = cfg.checks
        journal.record(fast, ProbeResult('ok', 'up', ''), BASE, 4)
        journal.record(fast, ProbeResult('ok', 'up', ''), BASE + timedelta(seconds=10), 6)
        journal.record(slow, ProbeResult('ok', 'up', ''), BASE, 8)
        rows = journal.conn.execute('SELECT check_id,samples_count,schedule_interval_seconds FROM intervals ORDER BY id').fetchall()
        self.assertEqual([(row['check_id'], row['samples_count'], row['schedule_interval_seconds']) for row in rows], [
            ('fast', 2, 10), ('slow', 1, 3600),
        ])
        early = read_snapshot(cfg, BASE + timedelta(seconds=10))
        self.assertEqual([item['observation_state'] for item in early['checks']], ['fresh', 'fresh'])
        # Freshness is 20s and the last sample is at +10s, so +30s is still the boundary.
        late = read_snapshot(cfg, BASE + timedelta(seconds=31))
        self.assertEqual(late['checks'][0]['observation_state'], 'stale')
        self.assertEqual(late['checks'][1]['observation_state'], 'fresh')
        self.assertEqual(read_snapshot(cfg, BASE + timedelta(seconds=8000))['checks'][1]['observation_state'], 'stale')
        widened = self.root / 'wider.toml'
        widened.write_text(
            'project_id="slots"\njournal_path="history.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="fast"\nkind="disk"\npath="."\ninterval_seconds=60\n'
            '[[checks]]\nid="slow"\nkind="disk"\npath="."\ninterval_seconds=3600\n',
            encoding='utf-8',
        )
        cfg2 = load_config(widened)
        journal.record(cfg2.checks[0], ProbeResult('ok', 'up', ''), BASE + timedelta(seconds=40), 3)
        stored = journal.conn.execute(
            'SELECT schedule_interval_seconds,definition_id FROM intervals WHERE check_id=? ORDER BY id', ('fast',),
        ).fetchall()
        self.assertEqual([row['schedule_interval_seconds'] for row in stored], [10, 60])
        self.assertNotEqual(stored[0]['definition_id'], stored[1]['definition_id'])
        history = read_history(cfg.journal_path, check_id='fast')
        self.assertEqual(len(history['intervals']), 2)
        once = run_once(self.load(
            'project_id="once"\njournal_path="once.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\n'
            '[[checks]]\nid="off"\nkind="ping"\nhost="127.0.0.1"\nenabled=false\ninterval_seconds=3600\n',
            'once.toml',
        ))
        self.assertEqual([item['status'] for item in once], ['ok', 'disabled'])


class DaemonScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self._prior_threads = {item.ident for item in threading.enumerate()}

    def _our_workers(self):
        return [
            item for item in threading.enumerate()
            if item.is_alive() and item.ident not in self._prior_threads and item.name.startswith('watch-dog-')
        ]

    def config(self, checks):
        path = self.root / 'watch.toml'
        path.write_text(
            'project_id="slots"\njournal_path="history.sqlite3"\ninterval_seconds=5\ngap_seconds=10\n' + checks,
            encoding='utf-8',
        )
        return load_config(path)

    def test_fake_clock_hits_every_boundary_including_one_hour(self):
        periods = (5, 10, 30, 60, 300, 3600)
        checks = '\n'.join(
            f'[[checks]]\nid="{period}"\nkind="disk"\npath="."\ninterval_seconds={period}\n' for period in periods
        )
        cfg = self.config(checks)
        clock = AutoClock(3600)
        started = []
        stop = threading.Event()

        def execute(spec, _stop):
            return ProbeResult('ok', 'up', ''), 1

        # Inline keeps the slot clock exact. Thread scheduling is covered separately.
        run_daemon(
            cfg, stop, clock=clock, execute=execute, inline=True,
            on_start=lambda spec, when: started.append((when, spec.id)),
        )
        for period in periods:
            times = [when for when, ident in started if ident == str(period)]
            expected = list(range(0, 3601, period))
            self.assertEqual(times, expected, period)

    def test_wall_clock_jumps_do_not_move_the_schedule(self):
        cfg = self.config('[[checks]]\nid="5"\nkind="disk"\npath="."\ninterval_seconds=5\n')
        clock = AutoClock(10)
        started = []
        wall = [
            datetime(2026, 12, 11, 3, 0, tzinfo=UTC),
            datetime(2026, 12, 11, 5, 0, tzinfo=UTC),
            datetime(2026, 12, 11, 4, 30, tzinfo=UTC),
        ]
        cursor = {'n': 0}

        def jumped():
            item = wall[min(cursor['n'], len(wall) - 1)]
            cursor['n'] += 1
            return item

        stop = threading.Event()
        with mock.patch('watch_dog.runner.utc_now', jumped):
            run_daemon(
                cfg, stop, clock=clock, inline=True,
                execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                on_start=lambda spec, when: started.append(when),
            )
        self.assertEqual(started, [0.0, 5.0, 10.0])
        self.assertEqual(cursor['n'], 3)
        import sqlite3
        conn = sqlite3.connect(cfg.journal_path)
        try:
            rows = conn.execute(
                'SELECT first_checked_at, clock_reversed, samples_count FROM intervals ORDER BY id'
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual([row[0] for row in rows], [
            '2026-12-11T03:00:00.000000Z',
            '2026-12-11T05:00:00.000000Z',
            '2026-12-11T04:30:00.000000Z',
        ])
        self.assertEqual([row[1] for row in rows], [None, 0, 1])
        self.assertEqual([row[2] for row in rows], [1, 1, 1])

    def test_a_late_wake_does_not_replay_skipped_slots(self):
        cfg = self.config(
            '[[checks]]\nid="5"\nkind="disk"\npath="."\ninterval_seconds=5\n'
            '[[checks]]\nid="10"\nkind="disk"\npath="."\ninterval_seconds=10\n'
        )
        clock = ScriptClock()
        started = []
        stop = threading.Event()

        def execute(spec, _stop):
            return ProbeResult('ok', 'up', ''), 1

        thread = threading.Thread(
            target=run_daemon, args=(cfg, stop),
            kwargs={'clock': clock, 'execute': execute, 'on_start': lambda spec, when: started.append((when, spec.id))},
        )
        thread.start()
        self.addCleanup(lambda: stop.set())
        self.addCleanup(lambda: clock._release.set())
        clock.wait_until_blocked()
        self.assertEqual(sorted(ident for _when, ident in started), ['10', '5'])
        clock.advance_to(17)
        clock.wait_until_blocked()
        self.assertEqual(started, [(0, '5'), (0, '10'), (17, '5')])
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_a_slow_check_does_not_move_the_fast_one_or_run_twice(self):
        # Sequential execution would still be inside the slow check at t=5 and t=10.
        # Those slots would be late or skipped. The fast check must keep them.
        cfg = self.config(
            '[[checks]]\nid="slow"\nkind="http"\nurl="http://127.0.0.1/"\ninterval_seconds=5\n'
            '[[checks]]\nid="fast"\nkind="disk"\npath="."\ninterval_seconds=5\n'
        )
        clock = ScriptClock()
        started = []
        release = threading.Event()
        stop = threading.Event()

        def execute(spec, stop_flag):
            if spec.id == 'slow':
                release.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'reachable', ''), 1

        thread = threading.Thread(
            target=run_daemon, args=(cfg, stop),
            kwargs={'clock': clock, 'execute': execute, 'on_start': lambda spec, when: started.append((when, spec.id))},
        )
        thread.start()
        self.addCleanup(lambda: (release.set(), stop.set(), clock._release.set()))
        clock.advance_to(5)
        clock.advance_to(10)
        clock.wait_until_blocked()
        self.assertEqual([item for item in started if item[1] == 'fast'], [(0, 'fast'), (5, 'fast'), (10, 'fast')])
        self.assertEqual([item for item in started if item[1] == 'slow'], [(0, 'slow')])
        release.set()
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_full_capacity_skips_a_slot_and_shutdown_drops_an_interrupted_attempt(self):
        blocks = '\n'.join(
            f'[[checks]]\nid="b{index}"\nkind="disk"\npath="."\ninterval_seconds=3600\n' for index in range(4)
        )
        cfg = self.config(blocks + '[[checks]]\nid="later"\nkind="disk"\npath="."\ninterval_seconds=5\n')
        clock = ScriptClock()
        started = []
        release = threading.Event()
        stop = threading.Event()

        def execute(spec, stop_flag):
            if spec.id.startswith('b'):
                release.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        thread = threading.Thread(
            target=run_daemon, args=(cfg, stop),
            kwargs={'clock': clock, 'execute': execute, 'on_start': lambda spec, when: started.append((when, spec.id))},
        )
        thread.start()
        self.addCleanup(lambda: (release.set(), stop.set(), clock._release.set()))
        clock.advance_to(5)
        clock.advance_to(10)
        clock.wait_until_blocked()
        self.assertNotIn('later', [ident for _when, ident in started])
        release.set()
        self._let_workers_finish()
        clock.advance_to(15)
        clock.wait_until_blocked()
        self.assertEqual([when for when, ident in started if ident == 'later'], [15])
        self.assertEqual(len([ident for _when, ident in started if ident == 'b0']), 1)
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(self._our_workers())

    def _let_workers_finish(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if not self._our_workers():
                return
            time.sleep(0.01)
        self.fail('workers still running: ' + ', '.join(item.name for item in self._our_workers()))

    def test_rotation_does_not_starve_the_fifth_check(self):
        # Seats are filled from a cursor, then the cursor moves to the next check.
        # With five due checks and four seats, the skipped check is first on the
        # next slot. By t=5 every id has started once. Nothing skipped is queued.
        checks = '\n'.join(
            f'[[checks]]\nid="ping-{index}"\nkind="ping"\nhost="127.0.0.1"\ninterval_seconds=5\n'
            for index in range(1, 6)
        )
        cfg = self.config(checks)
        clock = ScriptClock()
        started = []
        stop = threading.Event()
        thread = threading.Thread(
            target=run_daemon, args=(cfg, stop),
            kwargs={
                'clock': clock,
                'execute': lambda spec, _stop: (ProbeResult('ok', 'reachable', ''), 1),
                'on_start': lambda spec, when: started.append((when, spec.id)),
            },
        )
        thread.start()
        self.addCleanup(lambda: (stop.set(), clock._release.set()))
        clock.wait_until_blocked()
        self._let_workers_finish()
        clock.advance_to(5)
        clock.wait_until_blocked()
        self._let_workers_finish()
        clock.advance_to(10)
        clock.wait_until_blocked()
        self.assertEqual(started, [
            (0.0, 'ping-1'), (0.0, 'ping-2'), (0.0, 'ping-3'), (0.0, 'ping-4'),
            (5.0, 'ping-5'), (5.0, 'ping-1'), (5.0, 'ping-2'), (5.0, 'ping-3'),
            (10.0, 'ping-4'), (10.0, 'ping-5'), (10.0, 'ping-1'), (10.0, 'ping-2'),
        ])
        self.assertEqual(len({ident for _when, ident in started}), 5)
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_a_rare_check_runs_on_its_next_own_slot(self):
        # Four frequent checks fill slot 0, so `rare` (period 30, last in the file)
        # misses t=0. Intermediate slots run only the frequent checks. `rare` is
        # still first in line, so it runs at t=30, its next own slot, and not later.
        # f4 loses t=30 and is not queued; it runs at its next slot, t=35.
        checks = '\n'.join(
            f'[[checks]]\nid="f{index}"\nkind="disk"\npath="."\ninterval_seconds=5\n' for index in range(1, 5)
        )
        checks += '\n[[checks]]\nid="rare"\nkind="disk"\npath="."\ninterval_seconds=30\n'
        cfg = self.config(checks)
        clock = ScriptClock()
        started = []
        stop = threading.Event()
        thread = threading.Thread(
            target=run_daemon, args=(cfg, stop),
            kwargs={
                'clock': clock,
                'execute': lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                'on_start': lambda spec, when: started.append((when, spec.id)),
            },
        )
        thread.start()
        self.addCleanup(lambda: (stop.set(), clock._release.set()))
        clock.wait_until_blocked()
        for moment in (5, 10, 15, 20, 25, 30, 35):
            self._let_workers_finish()
            clock.advance_to(moment)
            clock.wait_until_blocked()
        frequent = [(float(moment), f'f{index}') for moment in (0, 5, 10, 15, 20, 25) for index in range(1, 5)]
        self.assertEqual(started, frequent + [
            (30.0, 'rare'), (30.0, 'f1'), (30.0, 'f2'), (30.0, 'f3'),
            (35.0, 'f4'), (35.0, 'f1'), (35.0, 'f2'), (35.0, 'f3'),
        ])
        self.assertEqual([when for when, ident in started if ident == 'rare'], [30.0])
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_a_skipped_rare_check_keeps_priority_across_frequent_slots(self):
        # Six checks: four frequent, rare (300s), then one more frequent. rare is
        # owed after slot 0. Frequent-only slots must not cancel that debt, so
        # rare runs on its next own slot (t=300), not later. Bound with free seats:
        # at most one own-slot wait after a skip.
        order = (
            ('fast-a', 5), ('fast-b', 5), ('fast-c', 5), ('fast-d', 5),
            ('rare', 300), ('fast-e', 5),
        )
        checks = '\n'.join(
            f'[[checks]]\nid="{ident}"\nkind="disk"\npath="."\ninterval_seconds={period}\n'
            for ident, period in order
        )
        cfg = self.config(checks)
        clock = ScriptClock()
        started = []
        stop = threading.Event()
        thread = threading.Thread(
            target=run_daemon, args=(cfg, stop),
            kwargs={
                'clock': clock,
                'execute': lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                'on_start': lambda spec, when: started.append((when, spec.id)),
            },
        )
        thread.start()
        self.addCleanup(lambda: (stop.set(), clock._release.set()))
        clock.wait_until_blocked()
        for moment in range(5, 1801, 5):
            self._let_workers_finish()
            clock.advance_to(moment)
            clock.wait_until_blocked()
        self._let_workers_finish()
        shared = (0.0, 300.0, 600.0, 900.0, 1200.0, 1500.0, 1800.0)
        by_slot = {
            moment: [ident for when, ident in started if when == moment]
            for moment in shared
        }
        self.assertEqual(by_slot[0.0], ['fast-a', 'fast-b', 'fast-c', 'fast-d'])
        self.assertEqual(by_slot[300.0][0], 'rare')
        self.assertIn('rare', by_slot[300.0])
        rare_starts = [when for when, ident in started if ident == 'rare']
        self.assertEqual(rare_starts[0], 300.0)
        self.assertTrue(all(when % 300.0 == 0.0 for when in rare_starts))
        self.assertGreaterEqual(len(rare_starts), 1)
        ids = {ident for _when, ident in started}
        self.assertEqual(ids, {ident for ident, _period in order})
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
