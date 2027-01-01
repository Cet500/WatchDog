"""Independent Windows CPU bounds vs GetSystemTimes sums; Linux irq/steal/guest."""
from collections import namedtuple
import sys
import unittest

from watch_dog.metrics.extended import ExtendedSources
from watch_dog.metrics.rates import split_cpu_time
from watch_dog.metrics.sources import PsutilHost

Win = namedtuple('Win', 'user system idle interrupt dpc')
Lin = namedtuple('Lin', 'user nice system idle iowait irq softirq steal guest guest_nice')
# Kernel includes Idle; psutil.system is Kernel-Idle. interrupt/dpc are not extra sums.
W0 = ((10, 90, 70, 3, 2), (6, 44, 34, 1, 1), (4, 46, 36, 2, 1))
W1 = ((25, 175, 120, 9, 6), (15, 85, 55, 4, 3), (10, 90, 65, 5, 3))
L0 = (Lin(10, 1, 5, 70, 4, 3, 2, 5, 4, 0), Lin(6, 1, 3, 34, 2, 2, 1, 3, 2, 0),
      Lin(4, 0, 2, 36, 2, 1, 1, 2, 2, 0))
L1 = (Lin(22, 2, 9, 118, 6, 8, 3, 10, 9, 1), Lin(13, 2, 5, 58, 3, 5, 2, 6, 5, 1),
      Lin(9, 0, 4, 60, 3, 3, 1, 4, 4, 0))


def win_times(user, kernel, idle, interrupt, dpc):
    return Win(user, kernel - idle, idle, interrupt, dpc)


def win_ref(user, kernel, idle):
    total = float(kernel + user)
    return total - idle, total


def lin_ref(times):
    busy = float(times.user + times.nice + times.system + times.irq + times.softirq + times.steal)
    return busy, busy + times.idle + times.iowait


def pct(before, after):
    return 100.0 * (after[0] - before[0]) / (after[1] - before[1])


class Fake:
    def __init__(self, hosts, cores):
        self.hosts, self.cores = list(hosts), list(cores)

    def cpu_times(self, percpu=False):
        return self.cores.pop(0) if percpu else self.hosts.pop(0)

    def virtual_memory(self):
        return type('M', (), {'total': 8, 'available': 3})()

    def swap_memory(self):
        return type('S', (), {'total': 0, 'used': 0})()


class CpuPlatformTests(unittest.TestCase):
    def setUp(self):
        previous = sys.modules.get('psutil')
        self.addCleanup(lambda: sys.modules.__setitem__('psutil', previous)
                        if previous is not None else sys.modules.pop('psutil', None))

    def _pair(self, hosts, cores, refs):
        sys.modules['psutil'] = Fake(hosts, cores)
        host, ext = PsutilHost(), ExtendedSources()
        self.assertFalse(host.read().cpu_ready)
        self.assertEqual(ext.read('cores', None, 0), ())
        reading, points = host.read(), ext.read('cores', None, 1)
        self.assertTrue(reading.cpu_ready)
        self.assertAlmostEqual(reading.cpu_percent, pct(refs[0][0], refs[1][0]))
        self.assertEqual([point.value for point in points],
                         [pct(refs[0][i], refs[1][i]) for i in range(1, len(refs[0]))])

    def _win_row(self, raw):
        times = tuple(win_times(*item) for item in raw)
        refs = tuple(win_ref(item[0], item[1], item[2]) for item in raw)
        high = []
        for item, sample, expect in zip(raw, times, refs):
            got = split_cpu_time(sample)
            extra = item[3] + item[4]
            if got[0] > expect[0] or got[1] > expect[1]:
                high.append(f'{got} vs {expect}, interrupt+dpc={extra}')
            else:
                self.assertEqual(got, expect)
        return times, refs, high

    def test_windows_host_and_cores_follow_getsystemtimes_sums(self):
        t0, r0, high0 = self._win_row(W0)
        t1, r1, high1 = self._win_row(W1)
        pair_error = None
        try:
            self._pair((t0[0], t1[0]), (t0[1:], t1[1:]), (r0, r1))
        except AssertionError as err:
            pair_error = err
        high = high0 + high1
        if high:
            self.fail(
                'Windows busy/total exceed GetSystemTimes sums (' + '; '.join(high) + '). '
                'Do not add interrupt and dpc again: they already sit in system. '
                'Busy = user+system, total = user+system+idle; recheck host and each core.'
                + (f' Host/core: {pair_error}' if pair_error else ''))
        if pair_error is not None:
            raise pair_error

    def test_linux_irq_steal_and_guest_match_independent_sums(self):
        for sample in L0 + L1:
            self.assertEqual(split_cpu_time(sample), lin_ref(sample))
            doubled = lin_ref(sample)[0] + sample.guest + sample.guest_nice
            self.assertNotEqual(split_cpu_time(sample)[0], doubled)
        refs = (tuple(lin_ref(item) for item in L0), tuple(lin_ref(item) for item in L1))
        self._pair((L0[0], L1[0]), (L0[1:], L1[1:]), refs)
