"""Check incomplete and unavailable systemd responses."""
from unittest.mock import patch
import subprocess
import unittest

from watch_dog.processes.linux import SystemctlServices


INVOCATION = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
ACTIVE_SHOW = (
    'ActiveState=active\n'
    'InvocationID=' + INVOCATION + '\n'
    'ActiveEnterTimestamp=Thu 2026-12-24 01:02:03 UTC\n'
    'MainPID=11\n'
    'ControlGroup=/system.slice/app.service\n'
)


class _Completed:
    def __init__(self, stdout='', returncode=0):
        self.stdout = stdout
        self.returncode = returncode


def _assert_failed_unavailable(test, report):
    test.assertEqual(report.state, 'unavailable')
    test.assertEqual(report.detail, 'service_lookup_failed')
    test.assertEqual(report.starts_us, {})
    test.assertEqual(report.main_pids, {})
    test.assertEqual(report.control_groups, {})


class SystemdLookupFailureTests(unittest.TestCase):
    def test_missing_systemctl_without_a_confirmed_unit_is_unavailable(self):
        def run(*_args, **_kwargs):
            raise FileNotFoundError('systemctl')

        with patch('watch_dog.processes.linux.subprocess.run', run):
            report = SystemctlServices().lookup(('app.service', 'core.service'), 5)
        _assert_failed_unavailable(self, report)

    def test_timeout_without_a_confirmed_unit_is_unavailable(self):
        def run(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(cmd=['systemctl', 'show'], timeout=1)

        with patch('watch_dog.processes.linux.subprocess.run', run):
            report = SystemctlServices().lookup(('app.service',), 5)
        _assert_failed_unavailable(self, report)

    def test_nonzero_blank_stdout_is_unavailable(self):
        def run(*_args, **_kwargs):
            return _Completed('  \n', returncode=1)

        with patch('watch_dog.processes.linux.subprocess.run', run):
            report = SystemctlServices().lookup(('app.service',), 5)
        _assert_failed_unavailable(self, report)

    def test_later_lookup_failure_keeps_the_confirmed_unit(self):
        calls = {'n': 0}

        def run(*_args, **_kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                return _Completed(ACTIVE_SHOW, returncode=0)
            raise FileNotFoundError('systemctl')

        with patch('watch_dog.processes.linux.subprocess.run', run):
            report = SystemctlServices().lookup(('app.service', 'core.service'), 5)
        self.assertEqual(report.state, 'partial')
        self.assertEqual(report.detail, 'service_lookup_failed')
        self.assertEqual(report.starts_us['app.service'][0], INVOCATION)
        self.assertNotIn('core.service', report.starts_us)
        self.assertEqual(report.main_pids, {'app.service': 11})
        self.assertEqual(report.control_groups, {'app.service': '/system.slice/app.service'})
        self.assertEqual(calls['n'], 2)


if __name__ == '__main__':
    unittest.main()
