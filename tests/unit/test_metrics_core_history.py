"""Independent cores commit audit: skip after failed fast write, split groups, core count.

Synthetic counters only. Combined and separate fast commits. A stored cores
sample keeps its new baseline; an unpublished percent must not drop the last
successful counters. Missing numbers and a changed core count must not be
covered by a later numeric window.
"""
from collections import namedtuple
from pathlib import Path
import sys
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import ExtendedSources
from watch_dog.metrics.runner import poll_fast_groups
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

Times = namedtuple('Times', 'user nice system idle iowait irq softirq steal guest guest_nice')
WALL0 = 1_000_000
# Piecewise busy percent: quiet, spike, quiet. Covering 10→30 is the mid value.
CORE0 = ((10.0, 2.5), (20.0, 90.0), (30.0, 2.5), (40.0, 2.5))
CORE1 = ((10.0, 10.0), (20.0, 80.0), (30.0, 10.0), (40.0, 10.0))
CORE2 = ((10.0, 40.0), (20.0, 40.0), (30.0, 40.0), (40.0, 40.0))
COVER0, SHORT0 = 46.25, 2.5
COVER1, SHORT1 = 45.0, 10.0
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'cpu', 'memory', 'swap', 'volumes', 'disk', 'swap_activity',
        'network', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cores]\nenabled = true\ninterval_seconds = 10\n'
    '[temperature]\nenabled = true\ninterval_seconds = 10\n' + OFF
)


def linux(busy, total):
    idle = max(total - busy, 0.0)
    return Times(busy, 0.0, 0.0, idle, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


def integrate(now, spans):
    busy = prev = 0.0
    for until, rate in spans:
        if now <= prev:
            break
        piece = min(now, until) - prev
        if piece > 0:
            busy += (rate / 100.0) * piece
        prev = until
        if now <= until:
            break
    if now > prev:
        busy += 0.025 * (now - prev)
    return busy, now


class Fake:
    def __init__(self):
        self.now = 0.0
        self.ncores = 2
        self.core_error = None
        self.reset_at = None

    def cpu_times(self, percpu=False):
        if not percpu:
            busy, total = integrate(self.now, CORE0)
            return linux(busy, total)
        if self.core_error is not None:
            raise self.core_error
        spans = (CORE0, CORE1, CORE2)
        rows = []
        for index in range(self.ncores):
            busy, total = integrate(self.now, spans[index])
            if self.reset_at is not None and self.now + 1e-12 >= self.reset_at:
                busy, total = 0.0, max(self.now - self.reset_at, 0.0)
            rows.append(linux(busy, total))
        return rows

    def sensors_temperatures(self):
        return {'pkg': [{'label': 't', 'current': 41.0}]}


class Log:
    def line(self, _text):
        return None


class Fault:
    """Reject a combined tick, then fail selected groups on the separate write."""

    def __init__(self, inner, slot, fail_groups, *, reject_combined):
        self._inner = inner
        self._slot = slot
        self._fail = frozenset(fail_groups)
        self._reject_combined = reject_combined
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
            raise MetricsStorageError('synthetic write fault')
        return self._inner.commit_poll(
            group, slot, interval, observed_at, observations, **options)


class CoreHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.original = sys.modules.get('psutil')
        self.addCleanup(self._restore)

    def _restore(self):
        if self.original is None:
            sys.modules.pop('psutil', None)
        else:
            sys.modules['psutil'] = self.original

    def open(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        fake = Fake()
        sys.modules['psutil'] = fake
        source = ExtendedSources()
        groups = tuple(
            group for group in store.config.groups
            if group.enabled and group.name in ('cores', 'temperature'))
        return store, fake, source, groups

    def poll(self, store, groups, source, fake, moment, *, combine):
        fake.now = float(moment)
        poll_fast_groups(
            store, groups, source, store.config, WALL0 + moment, Log(), combine=combine)

    def primed(self, name, *, combine):
        store, fake, source, groups = self.open(name)
        self.poll(store, groups, source, fake, 0, combine=combine)
        self.poll(store, groups, source, fake, 10, combine=combine)
        return store, fake, source, groups

    def cores(self, store, target=None):
        rows = [
            row for row in store.windows()
            if row['metric'] == 'cpu.core.utilization'
            and (target is None or row['target_id'] == target)]
        return rows

    def starts(self, store, target='cpu:0'):
        return [row['bucket_start'] for row in self.cores(store, target)]

    def value_at(self, store, moment, target='cpu:0'):
        rows = [
            row for row in self.cores(store, target)
            if row['bucket_start'] == WALL0 + moment]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]['value_max']

    def kept_previous(self, store):
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10])
        self.assertEqual(self.starts(store, 'cpu:1'), [WALL0 + 10])
        self.assertAlmostEqual(self.value_at(store, 10, 'cpu:0'), 2.5)
        self.assertAlmostEqual(self.value_at(store, 10, 'cpu:1'), 10.0)

    def assert_covers_gap(self, store):
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10, WALL0 + 30])
        self.assertEqual(self.starts(store, 'cpu:1'), [WALL0 + 10, WALL0 + 30])
        self.assertNotIn(WALL0 + 20, self.starts(store, 'cpu:0'))
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:0'), COVER0)
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:1'), COVER1)
        self.assertNotAlmostEqual(self.value_at(store, 30, 'cpu:0'), SHORT0)
        self.assertNotAlmostEqual(self.value_at(store, 30, 'cpu:1'), SHORT1)

    def assert_keeps_stored_sample(self, store):
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10, WALL0 + 20, WALL0 + 30])
        self.assertAlmostEqual(self.value_at(store, 20, 'cpu:0'), 90.0)
        self.assertAlmostEqual(self.value_at(store, 20, 'cpu:1'), 80.0)
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:0'), SHORT0)
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:1'), SHORT1)
        self.assertNotAlmostEqual(self.value_at(store, 30, 'cpu:0'), COVER0)

    def fail_then_recover(self, name, *, combine, fail_groups):
        store, fake, source, groups = self.primed(name, combine=combine)
        fault = Fault(
            store, WALL0 + 20, fail_groups, reject_combined=combine)
        self.poll(fault, groups, source, fake, 20, combine=combine)
        self.assertEqual(store.cursor('cores'), WALL0 + (20 if 'cores' not in fail_groups else 10))
        self.assertEqual(
            store.cursor('temperature'),
            WALL0 + (10 if 'temperature' in fail_groups else 20))
        if 'cores' in fail_groups:
            self.kept_previous(store)
        self.poll(store, groups, source, fake, 30, combine=combine)
        return store

    def test_combined_failed_cores_keeps_previous_counters_and_covers_gap(self):
        store = self.fail_then_recover(
            'comb-miss', combine=True, fail_groups=('cores',))
        self.assert_covers_gap(store)

    def test_separate_failed_cores_keeps_previous_counters_and_covers_gap(self):
        store = self.fail_then_recover(
            'sep-miss', combine=False, fail_groups=('cores',))
        self.assert_covers_gap(store)

    def test_combined_cores_stored_temperature_missed_keeps_short_window(self):
        store = self.fail_then_recover(
            'comb-kept', combine=True, fail_groups=('temperature',))
        self.assert_keeps_stored_sample(store)
        self.assertEqual(store.cursor('temperature'), WALL0 + 30)
        self.assertEqual(store.cursor('cores'), WALL0 + 30)

    def test_separate_cores_stored_temperature_missed_keeps_short_window(self):
        store = self.fail_then_recover(
            'sep-kept', combine=False, fail_groups=('temperature',))
        self.assert_keeps_stored_sample(store)
        self.assertEqual(store.cursor('temperature'), WALL0 + 30)

    def test_combined_temperature_stored_cores_missed_covers_gap(self):
        store = self.fail_then_recover(
            'comb-split', combine=True, fail_groups=('cores',))
        self.assertEqual(store.cursor('temperature'), WALL0 + 30)
        self.assert_covers_gap(store)

    def test_separate_temperature_stored_cores_missed_covers_gap(self):
        store = self.fail_then_recover(
            'sep-split', combine=False, fail_groups=('cores',))
        self.assertEqual(store.cursor('temperature'), WALL0 + 30)
        self.assert_covers_gap(store)

    def _count_change(self, name, *, combine, fail_write):
        store, fake, source, groups = self.primed(name, combine=combine)
        fake.ncores = 3
        target = store
        if fail_write:
            target = Fault(store, WALL0 + 20, ('cores',), reject_combined=combine)
        self.poll(target, groups, source, fake, 20, combine=combine)
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10])
        self.assertEqual(self.cores(store, 'cpu:2'), [])
        self.assertEqual(len(source._cores._previous), 3)
        self.poll(store, groups, source, fake, 30, combine=combine)
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10, WALL0 + 30])
        self.assertEqual(self.starts(store, 'cpu:2'), [WALL0 + 30])
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:0'), SHORT0)
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:2'), 40.0)
        self.assertNotAlmostEqual(self.value_at(store, 30, 'cpu:0'), COVER0)
        self.assertNotIn(WALL0 + 20, self.starts(store, 'cpu:0'))

    def test_combined_core_count_change_does_not_restore_old_baseline(self):
        self._count_change('comb-count', combine=True, fail_write=False)

    def test_separate_core_count_change_does_not_restore_old_baseline(self):
        self._count_change('sep-count', combine=False, fail_write=False)

    def test_combined_failed_write_after_core_count_change_does_not_restore(self):
        self._count_change('comb-count-fail', combine=True, fail_write=True)

    def test_separate_failed_write_after_core_count_change_does_not_restore(self):
        self._count_change('sep-count-fail', combine=False, fail_write=True)

    def _missing_numbers(self, name, *, combine):
        store, fake, source, groups = self.primed(name, combine=combine)
        previous = source._cores._previous
        fake.core_error = OSError('cores unavailable')
        self.poll(store, groups, source, fake, 20, combine=combine)
        fake.core_error = None
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10])
        self.assertEqual(source._cores._previous, previous)
        self.poll(store, groups, source, fake, 30, combine=combine)
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10, WALL0 + 30])
        self.assertNotIn(WALL0 + 20, self.starts(store, 'cpu:0'))
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:0'), COVER0)
        for row in self.cores(store):
            self.assertIsNotNone(row['value_max'])
            self.assertGreaterEqual(row['sample_count'], 1)

    def test_combined_missing_core_numbers_do_not_write_or_cover_as_zero(self):
        self._missing_numbers('comb-missing', combine=True)

    def test_separate_missing_core_numbers_do_not_write_or_cover_as_zero(self):
        self._missing_numbers('sep-missing', combine=False)

    def _reset_does_not_cover(self, name, *, combine):
        store, fake, source, groups = self.primed(name, combine=combine)
        fake.reset_at = 20.0
        self.poll(store, groups, source, fake, 20, combine=combine)
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10])
        self.poll(store, groups, source, fake, 30, combine=combine)
        self.assertEqual(self.starts(store, 'cpu:0'), [WALL0 + 10, WALL0 + 30])
        # Reset sample is the new base: 20→30, not the covering 10→30 span.
        self.assertAlmostEqual(self.value_at(store, 30, 'cpu:0'), 0.0)
        self.assertNotAlmostEqual(self.value_at(store, 30, 'cpu:0'), COVER0)

    def test_combined_reset_counters_become_new_base_without_covering(self):
        self._reset_does_not_cover('comb-reset', combine=True)

    def test_separate_reset_counters_become_new_base_without_covering(self):
        self._reset_does_not_cover('sep-reset', combine=False)
