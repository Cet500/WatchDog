"""Windows cpu_times: interrupt and dpc already sit inside system."""
from collections import namedtuple
import sys
import unittest

from watch_dog.metrics.rates import CoreBook, core_observations, split_cpu_time
from watch_dog.metrics.sources import PsutilHost, host_observations

WinTimes = namedtuple('WinTimes', 'user system idle interrupt dpc')
LinuxTimes = namedtuple(
    'LinuxTimes', 'user nice system idle iowait irq softirq steal guest guest_nice')
MacTimes = namedtuple('MacTimes', 'user nice system idle')
BsdTimes = namedtuple('BsdTimes', 'user nice system interrupt idle')


class WindowsCpuTimeTests(unittest.TestCase):
    def test_windows_named_fields_do_not_add_interrupt_or_dpc(self):
        times = WinTimes(10.0, 5.0, 85.0, 1.5, 0.5)
        self.assertEqual(split_cpu_time(times), (15.0, 100.0))
        mapped = {'user': 10.0, 'system': 5.0, 'idle': 85.0, 'interrupt': 1.5, 'dpc': 0.5}
        self.assertEqual(split_cpu_time(mapped), (15.0, 100.0))

    def test_ten_second_window_matches_idle_user_system(self):
        start = WinTimes(0.0, 0.0, 0.0, 0.0, 0.0)
        end = WinTimes(12.0, 12.350259375, 135.743490625, 0.5, 0.28125)
        busy0, total0 = split_cpu_time(start)
        busy1, total1 = split_cpu_time(end)
        self.assertAlmostEqual(total1 - total0, 160.09375)
        self.assertAlmostEqual(100.0 * (busy1 - busy0) / (total1 - total0), 15.21, places=2)

    def test_linux_irq_softirq_macos_and_interrupt_without_dpc_stay_busy(self):
        linux = LinuxTimes(10, 1, 5, 80, 2, 0.5, 0.5, 1, 4, 0)
        self.assertEqual(split_cpu_time(linux), (18.0, 100.0))
        self.assertEqual(split_cpu_time(MacTimes(10, 1, 5, 84)), (16.0, 100.0))
        self.assertEqual(split_cpu_time(BsdTimes(10, 1, 5, 2, 82)), (18.0, 100.0))

    def test_cores_use_the_same_windows_split(self):
        book = CoreBook()
        first = [split_cpu_time(WinTimes(0, 0, 10, 1, 1)), split_cpu_time(WinTimes(0, 0, 10, 0, 0))]
        self.assertEqual(core_observations(book, first), ())
        second = [
            split_cpu_time(WinTimes(2, 2, 16, 3, 2)),
            split_cpu_time(WinTimes(0, 0, 20, 4, 4)),
        ]
        self.assertEqual([item.value for item in core_observations(book, second)], [40.0, 0.0])

    def test_host_percent_uses_windows_named_fields(self):
        samples = [
            WinTimes(0.0, 0.0, 0.0, 0.0, 0.0),
            WinTimes(12.0, 12.350259375, 135.743490625, 0.5, 0.28125),
        ]

        class FakePsutil:
            def cpu_times(self, percpu=False):
                return samples.pop(0)

        fake = FakePsutil()
        original = sys.modules.get('psutil')
        sys.modules['psutil'] = fake
        try:
            host = PsutilHost()
            first = host_observations(host.read_due(('cpu',)))
            second = host_observations(host.read_due(('cpu',)))
        finally:
            if original is None:
                sys.modules.pop('psutil', None)
            else:
                sys.modules['psutil'] = original
        self.assertNotIn('cpu.utilization', [item.metric for item in first])
        cpu = {item.metric: item.value for item in second}['cpu.utilization']
        self.assertAlmostEqual(cpu, 15.21, places=2)
