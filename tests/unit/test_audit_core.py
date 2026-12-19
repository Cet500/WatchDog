"""Independent Core runner audit: slots, queue, stop races, journal writes."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from watch_dog.bounded import Outcome
from watch_dog.config import CheckSpec, load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult
from watch_dog.runner import (
    MAX_INFLIGHT,
    SLOT_SECONDS,
    SystemClock,
    check_due,
    child_env,
    run_check,
    run_daemon,
)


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


class AuditClock:
    """Monotonic script clock. Wait ends on stop, completion, due time, or a tick."""

    def __init__(self):
        self.now = 0.0
        self._cond = threading.Condition()
        self._waiting = threading.Event()
        self._consumed = threading.Event()
        self._release = False
        self._epoch = 0
        self._in_wait = False

    def monotonic(self):
        return self.now

    @property
    def epoch(self):
        with self._cond:
            return self._epoch

    def notify(self):
        with self._cond:
            self._cond.notify_all()

    def wait(self, seconds, stop, done=None):
        deadline = self.now + max(0.0, seconds)
        if stop.is_set():
            return 'stop'
        with self._cond:
            self._epoch += 1
            self._in_wait = True
            self._waiting.set()
            self._cond.notify_all()
        try:
            while True:
                if stop.is_set():
                    return 'stop'
                if self.now >= deadline:
                    return 'due'
                if done is not None and done.is_set():
                    return 'done'
                with self._cond:
                    if self._release:
                        self._release = False
                        self._consumed.set()
                        if stop.is_set():
                            return 'stop'
                        if self.now >= deadline:
                            return 'due'
                        if done is not None and done.is_set():
                            return 'done'
                        return 'due'
                    self._cond.wait(0.05)
        finally:
            with self._cond:
                self._in_wait = False
                self._waiting.clear()
                self._cond.notify_all()

    def wait_until_blocked(self):
        if not self._waiting.wait(3):
            raise AssertionError('scheduler is not waiting')

    def wait_until_idle_after(self, epoch):
        with self._cond:
            if not self._cond.wait_for(lambda: self._epoch > epoch and self._in_wait, timeout=3):
                raise AssertionError('scheduler did not service completions')

    def advance_to(self, when):
        self.wait_until_blocked()
        with self._cond:
            start_epoch = self._epoch
            self.now = when
            self._release = True
            self._cond.notify_all()
            if not self._cond.wait_for(lambda: self._epoch > start_epoch and self._in_wait, timeout=3):
                raise AssertionError('scheduler did not take the tick')


class AuditCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self._prior_threads = {item.ident for item in threading.enumerate()}

    def config(self, checks, extra=''):
        path = self.root / 'watch.toml'
        path.write_text(
            'project_id="audit-core"\njournal_path="history.sqlite3"\n'
            'interval_seconds=5\ngap_seconds=10\n' + extra + checks,
            encoding='utf-8',
        )
        return load_config(path)

    def disk_checks(self, items):
        return '\n'.join(
            f'[[checks]]\nid="{ident}"\nkind="disk"\npath="."\ninterval_seconds={period}\n'
            + ('' if enabled else 'enabled=false\n')
            for ident, period, enabled in items
        )

    def journal_rows(self, cfg, check_id=None):
        conn = sqlite3.connect(cfg.journal_path)
        conn.row_factory = sqlite3.Row
        try:
            if check_id is None:
                rows = conn.execute(
                    'SELECT check_id,status,reason_code,detail,samples_count,duration_ms '
                    'FROM intervals ORDER BY id'
                ).fetchall()
            else:
                rows = conn.execute(
                    'SELECT check_id,status,reason_code,detail,samples_count,duration_ms '
                    'FROM intervals WHERE check_id=? ORDER BY id',
                    (check_id,),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def our_workers(self):
        return [
            item for item in threading.enumerate()
            if item.is_alive() and item.ident not in self._prior_threads and item.name.startswith('watch-dog-')
        ]

    def launch(self, cfg, stop, clock, execute, started, holds=None, on_start=None, inline=False):
        def started_at(spec, when):
            started.append((when, spec.id))
            if on_start is not None:
                on_start(spec, when)

        thread = threading.Thread(
            target=run_daemon,
            args=(cfg, stop),
            kwargs={
                'clock': clock,
                'execute': execute,
                'on_start': started_at,
                'inline': inline,
            },
        )

        def cleanup():
            stop.set()
            clock.notify()
            self._release_holds(holds)
            with clock._cond:
                clock._release = True
                clock._cond.notify_all()
            thread.join(3)

        self.addCleanup(cleanup)
        thread.start()
        return thread

    def _release_holds(self, holds):
        if holds is None:
            return
        if isinstance(holds, dict):
            for item in holds.values():
                item.set()
        elif isinstance(holds, (list, tuple, set)):
            for item in holds:
                item.set()
        else:
            holds.set()

    def wait_workers(self):
        for item in list(self.our_workers()):
            item.join(3)
        leftover = self.our_workers()
        if leftover:
            self.fail('workers still running: ' + ', '.join(item.name for item in leftover))

    def drain(self, clock):
        epoch = clock.epoch
        seen = bool(self.our_workers())
        self.wait_workers()
        if seen:
            clock.wait_until_idle_after(epoch)
        else:
            clock.wait_until_blocked()

    def stop_daemon(self, thread, stop, clock, holds=None):
        stop.set()
        clock.notify()
        self._release_holds(holds)
        with clock._cond:
            clock._release = True
            clock._cond.notify_all()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.our_workers())

    def hold_execute(self, holds):
        def execute(spec, stop_flag):
            gate = holds.get(spec.id) if isinstance(holds, dict) else holds
            if gate is not None:
                gate.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1
        return execute

    def test_check_due_requires_a_period_and_fires_slot_zero(self):
        missing = CheckSpec('none', 'disk', True, 1, None, 'def', {}, None, False)
        five = CheckSpec('five', 'disk', True, 1, None, 'def', {}, 5.0, True)
        hour = CheckSpec('hour', 'disk', True, 1, None, 'def', {}, 3600.0, True)
        self.assertFalse(check_due(missing, 0))
        self.assertTrue(check_due(five, 0))
        self.assertTrue(check_due(hour, 0))
        self.assertTrue(check_due(five, 1))
        self.assertFalse(check_due(hour, 1))
        self.assertEqual(SLOT_SECONDS, 5)
        self.assertEqual(MAX_INFLIGHT, 4)

    def test_system_clock_returns_stop_done_and_due_without_sleeping_past_deadline(self):
        clock = SystemClock()
        stop = threading.Event()
        done = threading.Event()
        stop.set()
        self.assertEqual(clock.wait(1, stop, done), 'stop')
        stop.clear()
        done.set()
        self.assertEqual(clock.wait(1, stop, done), 'done')
        done.clear()
        self.assertEqual(clock.wait(0, stop, done), 'due')

    def test_inline_strict_rotation_and_journal_counts(self):
        cfg = self.config(self.disk_checks((('fast', 5, True), ('slow', 10, True))))
        clock = AutoClock(17)
        started = []
        stop = threading.Event()
        run_daemon(
            cfg, stop, clock=clock, inline=True,
            execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            on_start=lambda spec, when: started.append((when, spec.id)),
        )
        self.assertEqual(
            started,
            [(0.0, 'fast'), (0.0, 'slow'), (5.0, 'fast'), (10.0, 'slow'), (10.0, 'fast'), (15.0, 'fast')],
        )
        rows = {row['check_id']: row for row in self.journal_rows(cfg)}
        self.assertEqual(rows['fast']['samples_count'], 4)
        self.assertEqual(rows['slow']['samples_count'], 2)

    def test_same_id_is_not_started_again_while_the_previous_attempt_runs(self):
        cfg = self.config(self.disk_checks((('slow', 5, True), ('fast', 5, True))))
        clock = AuditClock()
        started = []
        hold = threading.Event()
        stop = threading.Event()

        def execute(spec, stop_flag):
            if spec.id == 'slow':
                hold.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        thread = self.launch(cfg, stop, clock, execute, started, hold)
        clock.wait_until_blocked()
        clock.advance_to(5)
        clock.advance_to(10)
        self.assertEqual([ident for _when, ident in started if ident == 'slow'], ['slow'])
        self.assertEqual([when for when, ident in started if ident == 'fast'], [0.0, 5.0, 10.0])
        hold.set()
        self.drain(clock)
        self.stop_daemon(thread, stop, clock, hold)
        self.assertEqual(self.journal_rows(cfg, 'slow')[0]['samples_count'], 1)

    def test_overload_keeps_one_wait_fifo_and_starts_between_ticks(self):
        items = tuple((f'hold-{index}', 3600, True) for index in range(4)) + (
            ('rare', 3600, True), ('minute', 60, True), ('fast', 5, True),
        )
        cfg = self.config(self.disk_checks(items))
        clock = AuditClock()
        started = []
        holds = {ident: threading.Event() for ident, _period, _enabled in items}
        stop = threading.Event()
        live = {'now': 0, 'max': 0}
        lock = threading.Lock()
        began = {ident: threading.Event() for ident, _period, _enabled in items}

        def execute(spec, stop_flag):
            with lock:
                live['now'] += 1
                live['max'] = max(live['max'], live['now'])
            try:
                holds[spec.id].wait(3)
                if stop_flag.is_set():
                    return ProbeResult('unknown', 'interrupted', ''), None
                return ProbeResult('ok', 'up', ''), 1
            finally:
                with lock:
                    live['now'] -= 1

        thread = self.launch(
            cfg, stop, clock, execute, started, holds,
            on_start=lambda spec, _when: began[spec.id].set(),
        )
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started], [f'hold-{index}' for index in range(4)])
        for moment in (5, 10, 15):
            clock.advance_to(moment)
        self.assertEqual([ident for _when, ident in started], [f'hold-{index}' for index in range(4)])
        self.assertLessEqual(live['max'], 4)
        holds['hold-0'].set()
        self.assertTrue(began['rare'].wait(3))
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started][-1], 'rare')
        self.assertFalse(began['minute'].is_set())
        self.assertEqual(live['now'], 4)
        holds['hold-1'].set()
        self.assertTrue(began['minute'].wait(3))
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started][-1], 'minute')
        self.assertFalse(began['fast'].is_set())
        holds['hold-2'].set()
        self.assertTrue(began['fast'].wait(3))
        clock.wait_until_blocked()
        self.assertEqual(
            [ident for _when, ident in started],
            ['hold-0', 'hold-1', 'hold-2', 'hold-3', 'rare', 'minute', 'fast'],
        )
        self.assertEqual([when for when, ident in started if ident == 'fast'], [15.0])
        self.assertEqual(len([ident for _when, ident in started if ident == 'fast']), 1)
        self.assertLessEqual(live['max'], 4)
        for gate in holds.values():
            gate.set()
        self.drain(clock)
        clock.advance_to(20)
        self.drain(clock)
        self.assertEqual([when for when, ident in started if ident == 'fast'], [15.0, 20.0])
        self.assertEqual([when for when, ident in started if ident == 'minute'], [15.0])
        self.assertEqual([when for when, ident in started if ident == 'rare'], [15.0])
        self.stop_daemon(thread, stop, clock, holds)
        recorded = {row['check_id'] for row in self.journal_rows(cfg)}
        self.assertEqual(recorded, {ident for ident, _period, _enabled in items})

    def test_older_waiter_starts_before_a_check_that_became_due_later(self):
        items = (
            ('h1', 3600, True), ('h2', 3600, True), ('h3', 3600, True),
            ('fast', 5, True), ('rare', 3600, True), ('late', 3600, True),
        )
        cfg = self.config(self.disk_checks(items))
        clock = AuditClock()
        started = []
        holds = {ident: threading.Event() for ident in ('h1', 'h2', 'h3', 'rare', 'late', 'fast')}
        stop = threading.Event()
        began = {ident: threading.Event() for ident, _period, _enabled in items}
        fast_again = threading.Event()
        fast_starts = {'n': 0}

        def mark_start(spec, _when):
            began[spec.id].set()
            if spec.id == 'fast':
                fast_starts['n'] += 1
                if fast_starts['n'] >= 2:
                    fast_again.set()

        thread = self.launch(
            cfg, stop, clock, self.hold_execute(holds), started, holds,
            on_start=mark_start,
        )
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started], ['h1', 'h2', 'h3', 'fast'])
        self.assertFalse(began['rare'].is_set())
        holds['fast'].set()
        self.assertTrue(began['rare'].wait(3))
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started], ['h1', 'h2', 'h3', 'fast', 'rare'])
        self.assertFalse(began['late'].is_set())
        clock.advance_to(5)
        self.assertFalse(began['late'].is_set())
        self.assertEqual(len([ident for _when, ident in started if ident == 'fast']), 1)
        holds['h1'].set()
        self.assertTrue(began['late'].wait(3))
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started][-1], 'late')
        self.assertEqual(len([ident for _when, ident in started if ident == 'fast']), 1)
        holds['h2'].set()
        self.assertTrue(fast_again.wait(3))
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started][-2:], ['late', 'fast'])
        self.assertEqual([when for when, ident in started if ident == 'fast'], [0.0, 5.0])
        for gate in holds.values():
            gate.set()
        self.drain(clock)
        self.stop_daemon(thread, stop, clock, holds)

    def test_free_seat_at_tick_starts_waiter_before_newly_due_check(self):
        items = (
            ('h1', 3600, True), ('h2', 3600, True), ('h3', 3600, True),
            ('fast', 5, True), ('rare', 3600, True), ('late', 3600, True),
        )
        cfg = self.config(self.disk_checks(items))
        clock = AuditClock()
        started = []
        holds = {ident: threading.Event() for ident in ('h1', 'h2', 'h3', 'rare', 'late', 'fast')}
        stop = threading.Event()
        began = {ident: threading.Event() for ident, _period, _enabled in items}
        fast_again = threading.Event()
        fast_starts = {'n': 0}

        def mark_start(spec, _when):
            began[spec.id].set()
            if spec.id == 'fast':
                fast_starts['n'] += 1
                if fast_starts['n'] >= 2:
                    fast_again.set()

        thread = self.launch(
            cfg, stop, clock, self.hold_execute(holds), started, holds,
            on_start=mark_start,
        )
        clock.wait_until_blocked()
        holds['fast'].set()
        self.assertTrue(began['rare'].wait(3))
        clock.wait_until_blocked()
        self.assertFalse(began['late'].is_set())
        holds['h1'].set()
        self.assertTrue(began['late'].wait(3))
        clock.wait_until_blocked()
        self.assertEqual([ident for _when, ident in started][-1], 'late')
        self.assertEqual(len([ident for _when, ident in started if ident == 'fast']), 1)
        clock.advance_to(5)
        self.assertEqual(len([ident for _when, ident in started if ident == 'fast']), 1)
        holds['h2'].set()
        self.assertTrue(fast_again.wait(3))
        clock.wait_until_blocked()
        self.assertEqual([when for when, ident in started if ident == 'fast'], [0.0, 5.0])
        self.assertEqual([ident for _when, ident in started][-2:], ['late', 'fast'])
        for gate in holds.values():
            gate.set()
        self.drain(clock)
        self.stop_daemon(thread, stop, clock, holds)

    def test_stop_drops_waiters_and_does_not_record_them(self):
        items = tuple((f'hold-{index}', 3600, True) for index in range(4)) + (
            ('minute', 60, True), ('hour', 3600, True),
        )
        cfg = self.config(self.disk_checks(items))
        clock = AuditClock()
        started = []
        holds = threading.Event()
        stop = threading.Event()

        def execute(spec, stop_flag):
            if spec.id.startswith('hold-'):
                holds.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        thread = self.launch(cfg, stop, clock, execute, started, holds)
        clock.wait_until_blocked()
        self.assertEqual(sorted(ident for _when, ident in started), [f'hold-{index}' for index in range(4)])
        self.stop_daemon(thread, stop, clock, holds)
        self.assertNotIn('minute', [ident for _when, ident in started])
        self.assertNotIn('hour', [ident for _when, ident in started])
        recorded = {row['check_id'] for row in self.journal_rows(cfg)}
        self.assertNotIn('minute', recorded)
        self.assertNotIn('hour', recorded)
        self.assertFalse(any(row['reason_code'] == 'interrupted' for row in self.journal_rows(cfg)))

    def test_completed_ok_is_kept_when_stop_arrives_after_the_probe(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        clock = AuditClock()
        started = []
        finished = threading.Event()
        stop = threading.Event()

        def execute(spec, _stop):
            finished.set()
            return ProbeResult('ok', 'up', 'kept'), 7

        thread = self.launch(cfg, stop, clock, execute, started)
        self.assertTrue(finished.wait(3))
        clock.wait_until_blocked()
        self.drain(clock)
        self.stop_daemon(thread, stop, clock)
        rows = self.journal_rows(cfg, 'disk')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'ok')
        self.assertEqual(rows[0]['reason_code'], 'up')
        self.assertEqual(rows[0]['duration_ms'], 7)

    def test_interrupted_inflight_attempt_is_omitted_from_the_journal(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        clock = AuditClock()
        started = []
        entered = threading.Event()
        hold = threading.Event()
        stop = threading.Event()

        def execute(spec, stop_flag):
            entered.set()
            hold.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        thread = self.launch(cfg, stop, clock, execute, started, hold)
        self.assertTrue(entered.wait(3))
        self.stop_daemon(thread, stop, clock, hold)
        self.assertEqual(self.journal_rows(cfg, 'disk'), [])

    def test_worker_exception_is_unknown_probe_error_without_exception_text(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        clock = AuditClock()
        started = []
        stop = threading.Event()

        def execute(spec, _stop):
            raise RuntimeError('CANARY_AUDIT_CORE_FAILURE')

        thread = self.launch(cfg, stop, clock, execute, started)
        clock.wait_until_blocked()
        self.drain(clock)
        self.stop_daemon(thread, stop, clock)
        rows = self.journal_rows(cfg, 'disk')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'unknown')
        self.assertEqual(rows[0]['reason_code'], 'probe_error')
        self.assertNotIn('CANARY_AUDIT_CORE_FAILURE', rows[0]['detail'])

    def test_inline_exception_is_recorded_as_probe_error(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        clock = AutoClock(0)
        stop = threading.Event()
        run_daemon(
            cfg, stop, clock=clock, inline=True,
            execute=lambda spec, _stop: (_ for _ in ()).throw(RuntimeError('CANARY_INLINE')),
        )
        rows = self.journal_rows(cfg, 'disk')
        self.assertEqual(rows[0]['reason_code'], 'probe_error')
        self.assertNotIn('CANARY_INLINE', rows[0]['detail'])

    def test_disabled_check_is_journaled_while_all_seats_are_busy(self):
        items = tuple((f'hold-{index}', 3600, True) for index in range(4)) + (('off', 5, False),)
        cfg = self.config(self.disk_checks(items))
        clock = AuditClock()
        started = []
        holds = threading.Event()
        stop = threading.Event()

        def execute(spec, stop_flag):
            holds.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        thread = self.launch(cfg, stop, clock, execute, started, holds)
        clock.wait_until_blocked()
        self.assertEqual(sorted(ident for _when, ident in started), [f'hold-{index}' for index in range(4)])
        rows = self.journal_rows(cfg, 'off')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'disabled')
        self.assertEqual(rows[0]['reason_code'], 'config_disabled')
        self.assertEqual(rows[0]['samples_count'], 0)
        self.assertIsNone(rows[0]['duration_ms'])
        self.stop_daemon(thread, stop, clock, holds)

    def test_journal_writes_stay_on_the_scheduler_thread(self):
        cfg = self.config(self.disk_checks((('a', 5, True), ('b', 5, True))))
        clock = AuditClock()
        started = []
        stop = threading.Event()
        writer_idents = []
        worker_idents = []
        original = Journal.record

        def wrapped(journal, spec, result, at, duration_ms, *, commit=True):
            writer_idents.append(threading.get_ident())
            return original(journal, spec, result, at, duration_ms, commit=commit)

        def execute(spec, _stop):
            worker_idents.append(threading.get_ident())
            return ProbeResult('ok', 'up', ''), 1

        with mock.patch.object(Journal, 'record', wrapped):
            thread = self.launch(cfg, stop, clock, execute, started)
            clock.wait_until_blocked()
            self.drain(clock)
            self.stop_daemon(thread, stop, clock)
        self.assertTrue(writer_idents)
        self.assertTrue(worker_idents)
        self.assertEqual(set(writer_idents), {thread.ident})
        self.assertTrue(set(worker_idents).isdisjoint(set(writer_idents)))

    def test_filesystem_baseline_comes_from_the_previous_journal_detail(self):
        cfg = self.config(
            '[[checks]]\nid="fs"\nkind="filesystem"\npath="/data"\nmin_free_inodes=1\ninterval_seconds=5\n'
        )
        clock = AuditClock()
        started = []
        seen = []
        stop = threading.Event()

        def execute(spec, _stop):
            seen.append(spec.options.get('_baseline'))
            return ProbeResult('ok', 'ext4_baseline', 'base-one'), 1

        thread = self.launch(cfg, stop, clock, execute, started)
        clock.wait_until_blocked()
        self.drain(clock)
        clock.advance_to(5)
        self.drain(clock)
        self.stop_daemon(thread, stop, clock)
        self.assertEqual(seen[0], None)
        self.assertEqual(seen[1], 'base-one')

    def test_legacy_daemon_records_a_pass_and_honors_stop(self):
        path = self.root / 'legacy.toml'
        path.write_text(
            'project_id="audit-legacy"\njournal_path="legacy.sqlite3"\n'
            'interval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\n',
            encoding='utf-8',
        )
        cfg = load_config(path)
        self.assertFalse(cfg.aligned_schedule)
        stop = threading.Event()
        recorded = threading.Event()
        original = Journal.record

        def wrapped(journal, spec, result, at, duration_ms, *, commit=True):
            ident = original(journal, spec, result, at, duration_ms, commit=commit)
            recorded.set()
            return ident

        with mock.patch.object(Journal, 'record', wrapped), mock.patch(
            'watch_dog.runner.run_check', return_value=(ProbeResult('ok', 'up', ''), 3),
        ):
            thread = threading.Thread(target=run_daemon, args=(cfg, stop))
            thread.start()
            self.addCleanup(lambda: (stop.set(), thread.join(3)))
            self.assertTrue(recorded.wait(3))
            stop.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        rows = self.journal_rows(cfg, 'disk')
        self.assertEqual(rows[0]['status'], 'ok')
        self.assertEqual(rows[0]['duration_ms'], 3)

    def test_child_env_keeps_only_allowed_and_listed_names(self):
        os.environ['WD_AUDIT_VISIBLE'] = 'visible-canary'
        os.environ['WD_AUDIT_HIDDEN'] = 'hidden-canary'
        self.addCleanup(os.environ.pop, 'WD_AUDIT_VISIBLE', None)
        self.addCleanup(os.environ.pop, 'WD_AUDIT_HIDDEN', None)
        spec = CheckSpec(
            'cmd', 'command', True, 1, None, 'def',
            {'argv': ['tool'], 'cwd': '.', 'env': ['WD_AUDIT_VISIBLE']},
        )
        env = child_env(spec)
        self.assertEqual(env['WD_AUDIT_VISIBLE'], 'visible-canary')
        self.assertNotIn('WD_AUDIT_HIDDEN', env)
        self.assertEqual(env['PYTHONUTF8'], '1')

    def test_run_check_classifies_mocked_adapter_outcomes(self):
        spec = CheckSpec(
            'web', 'http', True, 2, None, 'def',
            {'url': 'http://127.0.0.1/', 'timeout_seconds': 2}, 60, True,
        )
        cases = (
            (Outcome(0, b'{"kind":"watch_dog.probe","version":1,"status":"ok","reason_code":"up"}'), 'ok', 'up'),
            (Outcome(0, b'not-json'), 'unknown', 'invalid_result'),
            (Outcome(0, b'{"kind":"watch_dog.probe","version":true,"status":"ok","reason_code":"up"}'), 'unknown', 'invalid_result'),
            (Outcome(1, b''), 'unknown', 'execution_error'),
            (Outcome(0, b'', timed_out=True), 'unknown', 'adapter_timeout'),
            (Outcome(0, b'', output_limited=True), 'unknown', 'output_limit'),
            (Outcome(0, b'', stopped=True), 'unknown', 'interrupted'),
        )
        for outcome, status, reason in cases:
            with self.subTest(reason=reason, status=status):
                with mock.patch('watch_dog.runner.run_bounded', return_value=outcome) as bounded:
                    result, duration = run_check(spec)
                self.assertEqual(result.status, status)
                self.assertEqual(result.reason_code, reason)
                self.assertIsInstance(duration, int)
                self.assertEqual(bounded.call_args.kwargs['timeout_seconds'], 3)

        with mock.patch('watch_dog.runner.run_bounded', side_effect=OSError('no exec')):
            result, _duration = run_check(spec)
        self.assertEqual((result.status, result.reason_code), ('unknown', 'execution_error'))

        huge = CheckSpec(
            'web', 'http', True, 2, None, 'def',
            {'url': 'http://127.0.0.1/', 'expected': 'x' * 70000}, 60, True,
        )
        with mock.patch('watch_dog.runner.run_bounded') as bounded:
            result, _duration = run_check(huge)
        self.assertEqual(result.reason_code, 'invalid_result')
        bounded.assert_not_called()

    def test_run_check_redacts_listed_secret_and_warns_on_slow_ok(self):
        os.environ['WD_AUDIT_SECRET'] = 'CANARY_AUDIT_SECRET_991'
        self.addCleanup(os.environ.pop, 'WD_AUDIT_SECRET', None)
        spec = CheckSpec(
            'cmd', 'command', True, 2, 0, 'def',
            {'argv': ['tool'], 'cwd': '.', 'env': ['WD_AUDIT_SECRET']},
        )
        payload = json.dumps({
            'kind': 'watch_dog.probe', 'version': 1, 'status': 'ok',
            'reason_code': 'up', 'detail': 'token=CANARY_AUDIT_SECRET_991',
        }).encode()
        with mock.patch('watch_dog.runner.run_bounded', return_value=Outcome(0, payload)):
            result, duration = run_check(spec)
        self.assertNotIn('CANARY_AUDIT_SECRET_991', result.detail)
        self.assertIn('[REDACTED]', result.detail)
        self.assertEqual(result.status, 'warn')
        self.assertEqual(result.reason_code, 'slow_response')
        self.assertGreaterEqual(duration, 0)

        command = CheckSpec(
            'cmd', 'command', True, 2, None, 'def',
            {'argv': ['tool'], 'cwd': '.', 'env': ['WD_AUDIT_SECRET']},
        )
        with mock.patch('watch_dog.runner.run_bounded', return_value=Outcome(0, payload)) as bounded:
            run_check(command)
        self.assertEqual(bounded.call_args.kwargs['timeout_seconds'], 2)

    def test_ping_without_measured_rtt_does_not_warn_from_wall_time(self):
        spec = CheckSpec('ping', 'ping', True, 2, 0, 'def', {'host': '127.0.0.1'}, 5, True)
        with mock.patch('watch_dog.runner.safe_probe', return_value=ProbeResult('ok', 'reachable', '')), mock.patch(
            'watch_dog.checks.take_measured', return_value=None,
        ):
            result, duration = run_check(spec)
        self.assertIsNone(duration)
        self.assertEqual(result.status, 'ok')
        self.assertEqual(result.reason_code, 'reachable')

    def test_pass_stop_after_probe_skips_the_record(self):
        cfg = self.config(self.disk_checks((('disk', 5, True),)))
        stop = threading.Event()
        journal = Journal(cfg)
        self.addCleanup(journal.close)

        def probe(spec, flag):
            stop.set()
            return ProbeResult('ok', 'up', ''), 1

        from watch_dog.runner import _pass
        with mock.patch('watch_dog.runner.run_check', side_effect=probe):
            results = _pass(cfg, journal, stop)
        self.assertEqual(results, [])
        self.assertEqual(self.journal_rows(cfg, 'disk'), [])


if __name__ == '__main__':
    unittest.main()
