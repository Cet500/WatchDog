"""Acceptance tests for remaining Core runner branches and the rotation contract."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from watch_dog.bounded import Outcome
from watch_dog.config import CheckSpec, load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, utc_now
from watch_dog.runner import (
    SystemClock,
    _advance_cursor,
    _dispatch_waiting,
    _enqueue_wait,
    _pass,
    _reap,
    _rotate_ready,
    _run_slots,
    _spawn,
    _start_slot,
    _wait_until,
    run_check,
)


class ImmediateClock:
    def __init__(self, now=0.0):
        self.now = now

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        raise AssertionError('clock.wait is not expected')


class DueClock:
    def __init__(self, due_at):
        self.now = 0.0
        self.due_at = due_at

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        self.now = self.due_at
        return 'due'


class DoneClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        return 'done'


class AcceptCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, checks):
        path = self.root / 'watch.toml'
        path.write_text(
            'project_id="accept-core"\njournal_path="history.sqlite3"\n'
            'interval_seconds=5\ngap_seconds=10\n' + checks,
            encoding='utf-8',
        )
        return load_config(path)

    def disk_checks(self, items):
        return '\n'.join(
            f'[[checks]]\nid="{ident}"\nkind="disk"\npath="."\ninterval_seconds={period}\n'
            + ('' if enabled else 'enabled=false\n')
            for ident, period, enabled in items
        )

    def journal_ids(self, cfg):
        conn = sqlite3.connect(cfg.journal_path)
        try:
            return [row[0] for row in conn.execute('SELECT check_id FROM intervals ORDER BY id')]
        finally:
            conn.close()

    def spec(self, ident, period=5, enabled=True, kind='disk'):
        return CheckSpec(ident, kind, enabled, 1, None, ident, {'path': '.'}, float(period), True)

    def test_rotate_ready_fast_five_slow_ten_starts_from_cursor(self):
        fast = self.spec('fast', 5)
        slow = self.spec('slow', 10)
        ready = [(0, fast), (1, slow)]
        self.assertEqual([index for index, _spec in _rotate_ready(ready, 0, 2)], [0, 1])
        self.assertEqual([index for index, _spec in _rotate_ready(ready, 1, 2)], [1, 0])
        self.assertEqual(_rotate_ready([], 0, 2), [])
        self.assertEqual(_advance_cursor(0, [1], 2), 0)
        self.assertEqual(_advance_cursor(1, [0], 2), 1)

        cfg = self.config(self.disk_checks((('fast', 5, True), ('slow', 10, True))))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        stop = threading.Event()
        clock = ImmediateClock()
        started = []
        cursor = 0
        for slot, expected in (
            (0, ['fast', 'slow']),
            (1, ['fast']),
            (2, ['slow', 'fast']),
            (3, ['fast']),
        ):
            started.clear()
            cursor = _start_slot(
                cfg, slot, {}, stop, journal,
                lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                None, clock, lambda spec, _when: started.append(spec.id),
                True, cursor,
            )
            self.assertEqual(started, expected, slot)

    def test_waiters_start_before_newly_due_and_busy_id_is_skipped(self):
        cfg = self.config(self.disk_checks((
            ('hold-a', 3600, True), ('hold-b', 3600, True), ('hold-c', 3600, True),
            ('waiter', 3600, True), ('late', 5, True),
        )))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        stop = threading.Event()
        clock = ImmediateClock()
        started = []
        inflight = {}
        dummy = threading.Thread(target=lambda: None)
        dummy.start()
        dummy.join()
        for spec in cfg.checks[:3]:
            inflight[spec.id] = (spec, dummy, {'finished': False})
        queue = [3]
        queued = {3}
        cursor = _start_slot(
            cfg, 0, inflight, stop, journal,
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, clock, lambda spec, _when: started.append(spec.id),
            False, 0, queue, queued,
        )
        self.assertEqual(started, ['waiter'])
        self.assertEqual(queue, [4])
        self.assertEqual(queued, {4})
        self.assertEqual(cursor, 4)
        self.assertIn('waiter', inflight)
        inflight['waiter'][1].join(3)

        started.clear()
        busy = cfg.checks[4]
        inflight[busy.id] = (busy, dummy, {'finished': False})
        queue[:] = []
        queued.clear()
        _start_slot(
            cfg, 1, inflight, stop, journal,
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, clock, lambda spec, _when: started.append(spec.id),
            False, cursor, queue, queued,
        )
        self.assertEqual(started, [])
        self.assertEqual(queue, [])

    def test_stop_breaks_rotated_starts_and_clears_the_slot_loop(self):
        cfg = self.config(self.disk_checks((('fast', 5, True), ('slow', 10, True))))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        stop = threading.Event()
        started = []

        def on_start(spec, _when):
            started.append(spec.id)
            stop.set()

        _start_slot(
            cfg, 0, {}, stop, journal,
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, ImmediateClock(), on_start, True, 0,
        )
        self.assertEqual(started, ['fast'])

        stop_loop = threading.Event()
        stop_loop.set()
        calls = []
        _run_slots(
            cfg, journal, stop_loop, _NullLog(), ImmediateClock(),
            lambda spec, _stop: calls.append(spec.id) or (ProbeResult('ok', 'up', ''), 1),
            inline=True,
        )
        self.assertEqual(calls, [])

        stop_after = threading.Event()
        ran = []

        def mark_last(spec, _when):
            ran.append(spec.id)
            if spec.id == 'slow':
                stop_after.set()

        _run_slots(
            cfg, journal, stop_after, _NullLog(), ImmediateClock(),
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            mark_last, True,
        )
        self.assertEqual(ran, ['fast', 'slow'])

        stop_gap = threading.Event()

        def wait_then_stop(*_args, **_kwargs):
            stop_gap.set()
            return False

        with mock.patch('watch_dog.runner._wait_until', wait_then_stop):
            _run_slots(
                cfg, journal, stop_gap, _NullLog(), ImmediateClock(),
                lambda spec, _stop: (_ for _ in ()).throw(AssertionError('started after stop')),
                inline=True,
            )

    def test_run_check_rejects_unsupported_status_without_a_process(self):
        spec = CheckSpec(
            'web', 'http', True, 2, None, 'def',
            {'url': 'http://127.0.0.1/', 'timeout_seconds': 2}, 60, True,
        )
        payload = json.dumps({
            'kind': 'watch_dog.probe', 'version': 1, 'status': 'disabled', 'reason_code': 'off',
        }).encode()
        with mock.patch('watch_dog.runner.run_bounded', return_value=Outcome(0, payload)) as bounded:
            result, duration = run_check(spec)
        self.assertEqual((result.status, result.reason_code), ('unknown', 'invalid_result'))
        self.assertIsInstance(duration, int)
        self.assertEqual(bounded.call_count, 1)

    def test_pass_keeps_the_first_record_when_stop_arrives_before_the_second(self):
        cfg = self.config(self.disk_checks((('first', 5, True), ('second', 5, True))))
        stop = threading.Event()
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        seen = []

        def probe(spec, _flag):
            seen.append(spec.id)
            if spec.id == 'first':
                return ProbeResult('ok', 'up', ''), 1
            stop.set()
            return ProbeResult('ok', 'up', ''), 1

        with mock.patch('watch_dog.runner.run_check', side_effect=probe):
            results = _pass(cfg, journal, stop)
        self.assertEqual(seen, ['first', 'second'])
        self.assertEqual([item['check_id'] for item in results], ['first'])
        self.assertEqual(self.journal_ids(cfg), ['first'])

    def test_system_clock_monotonic_and_wait_poll_without_real_sleep(self):
        clock = SystemClock()
        before = clock.monotonic()
        self.assertIsInstance(before, float)
        stop = threading.Event()
        ticks = {'n': 0}

        def fake_monotonic():
            ticks['n'] += 1
            return 0.0 if ticks['n'] <= 2 else 1.0

        waits = []

        def fake_wait(timeout):
            waits.append(timeout)
            return False

        with mock.patch('watch_dog.runner.time.monotonic', fake_monotonic), mock.patch.object(
            stop, 'wait', fake_wait,
        ):
            self.assertEqual(clock.wait(0.2, stop), 'due')
        self.assertTrue(waits)
        self.assertTrue(all(0 < item <= 0.05 for item in waits))

    def test_reap_without_done_event_still_writes_a_finished_result(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        spec = cfg.checks[0]
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        inflight = {
            spec.id: (spec, thread, {
                'finished': True,
                'result': ProbeResult('ok', 'up', ''),
                'duration': 2,
                'at': utc_now(),
            }),
        }
        self.assertTrue(_reap(inflight, journal, None))
        self.assertEqual(inflight, {})
        self.assertEqual(self.journal_ids(cfg), ['disk'])

    def test_inline_interrupted_or_missing_journal_skips_the_record(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        spec = cfg.checks[0]
        stop = threading.Event()
        clock = ImmediateClock()
        _spawn(
            spec, {}, stop,
            lambda _spec, _stop: (ProbeResult('unknown', 'interrupted', ''), None),
            None, clock, None, journal, True,
        )
        self.assertEqual(self.journal_ids(cfg), [])
        _spawn(
            spec, {}, stop,
            lambda _spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, clock, None, None, True,
        )
        self.assertEqual(self.journal_ids(cfg), [])

    def test_spawn_without_done_or_on_start_still_finishes_the_worker(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        spec = cfg.checks[0]
        inflight = {}
        _spawn(
            spec, inflight, threading.Event(),
            lambda _spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, ImmediateClock(), None, journal, False,
        )
        thread = inflight[spec.id][1]
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(inflight[spec.id][2].get('finished'))
        self.assertTrue(_reap(inflight, journal, None))
        self.assertEqual(self.journal_ids(cfg), ['disk'])

    def test_enqueue_wait_keeps_one_entry_and_dispatch_skips_disabled_or_busy(self):
        queue = []
        queued = set()
        _enqueue_wait(queue, queued, 1)
        _enqueue_wait(queue, queued, 1)
        self.assertEqual(queue, [1])
        self.assertEqual(queued, {1})

        cfg = self.config(self.disk_checks((
            ('off', 5, False), ('busy', 5, True), ('ready', 5, True),
        )))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        dummy = threading.Thread(target=lambda: None)
        dummy.start()
        dummy.join()
        inflight = {cfg.checks[1].id: (cfg.checks[1], dummy, {'finished': False})}
        started = _dispatch_waiting(
            cfg, [0, 1, 2], {0, 1, 2}, inflight, threading.Event(),
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, ImmediateClock(), None, journal,
        )
        self.assertEqual(started, [2])
        inflight['ready'][1].join(3)
        self.assertIn('ready', inflight)

    def test_start_slot_creates_default_queue_and_skips_disabled_inflight_id(self):
        cfg = self.config(self.disk_checks((
            ('hold-a', 5, True), ('hold-b', 5, True), ('hold-c', 5, True),
            ('hold-d', 5, True), ('later', 5, True), ('off', 5, False),
        )))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        dummy = threading.Thread(target=lambda: None)
        dummy.start()
        dummy.join()
        inflight = {
            spec.id: (spec, dummy, {'finished': False})
            for spec in cfg.checks[:4]
        }
        inflight['off'] = (cfg.checks[5], dummy, {'finished': False})
        started = []
        _start_slot(
            cfg, 0, inflight, threading.Event(), journal,
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, ImmediateClock(), lambda spec, _when: started.append(spec.id),
            False, 0,
        )
        self.assertEqual(started, [])
        self.assertEqual(self.journal_ids(cfg), [])

        recorded = []
        original = journal.record

        def wrapped(spec, result, at, duration_ms, *, commit=True):
            recorded.append(spec.id)
            return original(spec, result, at, duration_ms, commit=commit)

        journal.record = wrapped
        _start_slot(
            cfg, 0, {}, threading.Event(), journal,
            lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, ImmediateClock(), None, True, 0,
        )
        self.assertEqual(recorded[0], 'off')
        self.assertEqual(recorded.count('off'), 1)
        self.assertIn('off', self.journal_ids(cfg))

    def test_wait_until_returns_due_and_stop_after_done_skips_dispatch(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        stop = threading.Event()
        cursor = [0]
        self.assertFalse(_wait_until(
            DueClock(5.0), 5.0, stop, {}, journal, threading.Event(),
            cfg, [], set(), lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            None, cursor,
        ))

        stop_done = threading.Event()

        def reap_and_stop(inflight, journal_obj, done):
            stop_done.set()
            return False

        with mock.patch('watch_dog.runner._reap', reap_and_stop), mock.patch(
            'watch_dog.runner._dispatch_waiting',
            side_effect=AssertionError('dispatch after stop'),
        ):
            self.assertTrue(_wait_until(
                DoneClock(), 5.0, stop_done, {}, journal, threading.Event(),
                cfg, [0], {0}, lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                None, [0],
            ))


class _NullLog:
    def line(self, _text):
        return None


if __name__ == '__main__':
    unittest.main()
