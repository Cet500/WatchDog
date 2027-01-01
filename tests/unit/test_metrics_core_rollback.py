"""CoreBook keeps a comparable pair, and a new warmup point otherwise.

Synthetic counters only. Write failure after a reset or a core-count change
must not restore the old baseline. Rollback waits until the background flush
has finished.
"""
from pathlib import Path
from unittest.mock import patch
import sqlite3
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import ExtendedSources
from watch_dog.metrics import runner
from watch_dog.metrics.rates import CoreBook, core_observations, core_percents
from watch_dog.metrics.runner import poll_fast_groups
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

WALL0 = 1_000_000
SAMPLES = {
    0: ((0.0, 10.0), (0.0, 10.0)),
    10: ((2.0, 20.0), (1.0, 20.0)),
    20: ((11.0, 30.0), (9.0, 30.0)),
    30: ((11.25, 40.0), (10.0, 40.0)),
}
RESET = ((0.0, 0.0), (0.0, 0.0))
AFTER_RESET = ((0.0, 10.0), (1.0, 10.0))
THREE = ((11.0, 30.0), (9.0, 30.0), (4.0, 30.0))
THREE_NEXT = ((11.25, 40.0), (10.0, 40.0), (8.0, 40.0))
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'cpu', 'memory', 'swap', 'volumes', 'disk', 'swap_activity',
        'network', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cores]\nenabled = true\ninterval_seconds = 10\n'
    '[temperature]\nenabled = true\ninterval_seconds = 10\n' + OFF
)


class Log:
    def line(self, _text):
        return None


class Fault:
    def __init__(self, inner, slot, fail_groups, *, reject_combined=False, hard=False):
        self._inner = inner
        self._slot = slot
        self._fail = frozenset(fail_groups)
        self._reject_combined = reject_combined
        self._hard = hard
        self.config = inner.config

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def commit_polls(self, polls):
        if (self._reject_combined and len(polls) > 1
                and any(poll[1] == self._slot for poll in polls)):
            raise MetricsStorageError('combined rejected')
        return self._inner.commit_polls(polls)

    def commit_poll(self, group, slot, interval, observed_at, observations, **options):
        if slot == self._slot and group in self._fail:
            if self._hard:
                raise sqlite3.Error('synthetic write fault')
            raise MetricsStorageError('synthetic write fault')
        return self._inner.commit_poll(
            group, slot, interval, observed_at, observations, **options)


class CoreRollbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.samples = SAMPLES[0]
        patcher = patch(
            'watch_dog.metrics.extended._core_samples', side_effect=lambda: self.samples)
        patcher.start()
        self.addCleanup(patcher.stop)
        temp_patch = patch(
            'watch_dog.metrics.extended._temperatures',
            return_value={'chip': [{'label': 't', 'current': 40.0}]})
        temp_patch.start()
        self.addCleanup(temp_patch.stop)

    def open(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store, ExtendedSources()

    def groups(self, store):
        return tuple(
            group for group in store.config.groups
            if group.enabled and group.name in ('cores', 'temperature'))

    def poll(self, store, sources, moment, writer=None, *, combine=True):
        poll_fast_groups(
            writer or store, self.groups(store), sources, store.config, WALL0 + moment,
            Log(), combine=combine)

    def primed(self, name, *, combine=True):
        store, sources = self.open(name)
        self.samples = SAMPLES[0]
        self.poll(store, sources, 0, combine=combine)
        self.samples = SAMPLES[10]
        self.poll(store, sources, 10, combine=combine)
        return store, sources

    def cores(self, store, target='cpu:0'):
        return [
            row for row in store.windows()
            if row['metric'] == 'cpu.core.utilization' and row['target_id'] == target]

    def starts(self, store, target='cpu:0'):
        return [row['bucket_start'] for row in self.cores(store, target)]

    def test_advance_returns_percents_only_for_a_comparable_pair(self):
        book = CoreBook()
        self.assertIsNone(book.advance(SAMPLES[0]))
        self.assertEqual(book.advance(SAMPLES[10]), (20.0, 10.0))
        self.assertIsNone(core_percents(None, SAMPLES[10]))
        self.assertIsNone(book.advance(THREE))
        self.assertEqual(book._previous, THREE)
        self.assertEqual(book.advance(THREE_NEXT), (2.5, 10.0, 40.0))

    def test_restore_rewinds_only_an_unpublished_comparable_pair(self):
        book = CoreBook()
        book.advance(SAMPLES[10])
        held = book.hold()
        book.advance(SAMPLES[20])
        book.restore(held)
        self.assertEqual(book._previous, SAMPLES[10])
        held = book.hold()
        book.advance(RESET)
        book.restore(held)
        self.assertEqual(book._previous, RESET)
        held = book.hold()
        book.advance(THREE)
        book.restore(held)
        self.assertEqual(book._previous, THREE)
        empty = CoreBook()
        first = empty.hold()
        empty.advance(SAMPLES[0])
        empty.restore(first)
        self.assertEqual(empty._previous, SAMPLES[0])

    def test_reset_write_failure_keeps_the_reset_sample_as_warmup(self):
        store, sources = self.primed('reset-fail')
        self.samples = RESET
        self.poll(store, sources, 20, Fault(store, WALL0 + 20, ('cores',), reject_combined=True))
        self.assertEqual(self.starts(store), [WALL0 + 10])
        self.assertEqual(sources._cores._previous, RESET)
        self.samples = AFTER_RESET
        self.poll(store, sources, 30)
        self.assertEqual(self.starts(store), [WALL0 + 10, WALL0 + 30])
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 0.0)
        self.assertAlmostEqual(self.cores(store, 'cpu:1')[-1]['value_max'], 10.0)
        self.assertNotAlmostEqual(self.cores(store)[-1]['value_max'], 46.25)

    def test_separate_reset_write_failure_does_not_cover_from_the_old_pair(self):
        store, sources = self.primed('reset-sep', combine=False)
        self.samples = RESET
        self.poll(
            store, sources, 20, Fault(store, WALL0 + 20, ('cores',)), combine=False)
        self.assertEqual(sources._cores._previous, RESET)
        self.samples = AFTER_RESET
        self.poll(store, sources, 30, combine=False)
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 0.0)
        self.assertNotIn(WALL0 + 20, self.starts(store))

    def test_core_count_change_write_failure_keeps_the_new_topology(self):
        store, sources = self.primed('count-fail')
        self.samples = THREE
        self.poll(store, sources, 20, Fault(store, WALL0 + 20, ('cores',), reject_combined=True))
        self.assertEqual(len(sources._cores._previous), 3)
        self.assertEqual(self.cores(store, 'cpu:2'), [])
        self.samples = THREE_NEXT
        self.poll(store, sources, 30)
        self.assertEqual(self.starts(store, 'cpu:2'), [WALL0 + 30])
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 2.5)
        self.assertAlmostEqual(self.cores(store, 'cpu:2')[-1]['value_max'], 40.0)

    def test_separate_core_count_change_write_failure_keeps_the_new_topology(self):
        store, sources = self.primed('count-sep', combine=False)
        self.samples = THREE
        self.poll(
            store, sources, 20, Fault(store, WALL0 + 20, ('cores',)), combine=False)
        self.assertEqual(len(sources._cores._previous), 3)
        self.samples = THREE_NEXT
        self.poll(store, sources, 30, combine=False)
        self.assertEqual(self.starts(store, 'cpu:2'), [WALL0 + 30])
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 2.5)
        self.assertNotIn(WALL0 + 20, self.starts(store))

    def test_first_read_write_failure_keeps_the_warmup_sample(self):
        store, sources = self.open('first-fail')
        self.samples = SAMPLES[0]
        self.poll(store, sources, 0, Fault(store, WALL0, ('cores',), reject_combined=True))
        self.assertEqual(self.cores(store), [])
        self.assertEqual(sources._cores._previous, SAMPLES[0])
        self.samples = SAMPLES[10]
        self.poll(store, sources, 10)
        self.assertEqual(self.starts(store), [WALL0 + 10])
        self.assertAlmostEqual(self.cores(store)[0]['value_max'], 20.0)

    def test_comparable_write_failure_still_covers_the_gap(self):
        store, sources = self.primed('cover')
        accepted = sources._cores._previous
        self.samples = SAMPLES[20]
        self.poll(store, sources, 20, Fault(store, WALL0 + 20, ('cores',), reject_combined=True))
        self.assertEqual(sources._cores._previous, accepted)
        self.samples = SAMPLES[30]
        self.poll(store, sources, 30)
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 46.25)
        self.assertNotAlmostEqual(self.cores(store)[-1]['value_max'], 2.5)

    def test_failed_commit_rewinds_only_after_batch_abort(self):
        store, sources = self.primed('after-flush')
        accepted = sources._cores._previous
        seen = []
        original = runner._FastBatch.abort

        def abort(batch):
            seen.append(sources._cores._previous)
            return original(batch)

        self.samples = SAMPLES[20]
        fault = Fault(
            store, WALL0 + 20, ('cores',), reject_combined=True, hard=True)
        with patch.object(runner._FastBatch, 'abort', abort):
            with self.assertRaises(sqlite3.Error):
                self.poll(store, sources, 20, fault)
        self.assertEqual(seen, [SAMPLES[20]])
        self.assertEqual(sources._cores._previous, accepted)
        self.assertEqual(self.starts(store), [WALL0 + 10])

    def test_direct_core_observations_still_advance_without_a_store(self):
        book = CoreBook()
        self.assertEqual(core_observations(book, SAMPLES[0]), ())
        points = core_observations(book, SAMPLES[10])
        self.assertEqual([item.value for item in points], [20.0, 10.0])


if __name__ == '__main__':
    unittest.main()
