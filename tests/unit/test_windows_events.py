import ctypes
import os
import sys
import unittest

if sys.platform == 'win32':
    from watch_dog.processes.windows_events import (
        EVENT_HEADER, EVENT_RECORD, WindowsEventSource, _query_volumes,
        filetime_to_started_us, parse_kernel_process,
    )
else:
    # ETW uses Windows-only ctypes callbacks, including during module import.
    def load_tests(loader, standard_tests, pattern):
        return unittest.TestSuite()


_EPOCH = 116_444_736_000_000_000


def _u32(value):
    return int(value).to_bytes(4, 'little')


def _u64(value):
    return int(value).to_bytes(8, 'little')


def _utf16(text):
    return text.encode('utf-16le') + b'\x00\x00'


class WindowsEventParserTests(unittest.TestCase):
    def test_filetime_matches_rounded_unix_microseconds(self):
        self.assertEqual(filetime_to_started_us(_EPOCH), 0)
        self.assertEqual(filetime_to_started_us(_EPOCH + 10_000_000), 1_000_000)
        self.assertIsNone(filetime_to_started_us(0))

    def test_start_stop_and_thread_payloads(self):
        create = _EPOCH + 20_000_000
        start_v1 = _u32(40) + _u64(create) + _u32(4) + _u32(1) + _u32(0) + _utf16(
            r'C:\Windows\System32\notepad.exe')
        started = parse_kernel_process(1, 1, start_v1)
        self.assertEqual(started.kind, 'start')
        self.assertEqual(started.pid, 40)
        self.assertEqual(started.started_us, 2_000_000)
        self.assertEqual(started.ppid, 4)
        self.assertEqual(started.name, 'notepad.exe')
        self.assertEqual(started.executable, r'C:\Windows\System32\notepad.exe')
        self.assertFalse(started.thread)

        sid = bytes((1, 1, 0, 0, 0, 0, 0, 16, 1, 0, 0, 0))
        start_v3 = (
            _u32(41) + _u64(7) + _u64(create) + _u32(4) + _u64(3)
            + _u32(1) + _u32(0) + _u32(2) + _u32(1) + sid
            + _utf16(r'\Device\HarddiskVolume2\Windows\System32\cmd.exe'))
        modern = parse_kernel_process(1, 3, start_v3)
        self.assertEqual(modern.pid, 41)
        self.assertEqual(modern.started_us, 2_000_000)
        self.assertEqual(modern.name, 'cmd.exe')
        self.assertTrue(modern.executable.startswith('\\Device\\'))
        mapped = parse_kernel_process(
            1, 3, start_v3, ((r'\Device\HarddiskVolume2', 'C:'),))
        self.assertEqual(mapped.executable, r'C:\Windows\System32\cmd.exe')
        self.assertEqual(mapped.name, 'cmd.exe')

        rundown = parse_kernel_process(15, 1, start_v3)
        self.assertEqual(rundown.kind, 'start')
        self.assertEqual(rundown.pid, 41)
        self.assertEqual(rundown.started_us, 2_000_000)
        self.assertEqual(rundown.name, 'cmd.exe')

        stop_v2 = _u32(40) + _u64(9) + _u64(create)
        stopped = parse_kernel_process(2, 2, stop_v2)
        self.assertEqual(stopped.kind, 'exit')
        self.assertEqual(stopped.pid, 40)
        self.assertEqual(stopped.started_us, 2_000_000)

        thread = parse_kernel_process(3, 1, start_v1)
        self.assertTrue(thread.thread)
        self.assertIsNone(parse_kernel_process(1, 9, start_v1))
        self.assertIsNone(parse_kernel_process(2, 0, b'\x00\x00'))

    def test_live_volume_map_round_trips_this_interpreter(self):
        volumes = _query_volumes()
        win32 = os.path.abspath(sys.executable)
        drive = win32[:2]
        device = next(prefix for prefix, letter in volumes if letter.lower() == drive.lower())
        payload = (
            _u32(41) + _u64(7) + _u64(_EPOCH + 20_000_000) + _u32(4) + _u64(3)
            + _u32(1) + _u32(0) + _u32(2) + _u32(1)
            + bytes((1, 1, 0, 0, 0, 0, 0, 16, 1, 0, 0, 0))
            + _utf16(device + win32[2:]))
        event = parse_kernel_process(1, 3, payload, volumes)
        self.assertEqual(event.executable, win32)
        self.assertEqual(event.name.lower(), os.path.basename(win32).lower())

    def test_event_record_matches_the_64_bit_layout(self):
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            self.skipTest('64-bit pointer layout')
        self.assertEqual(ctypes.sizeof(EVENT_HEADER), 80)
        self.assertEqual(ctypes.sizeof(EVENT_RECORD), 112)

    def test_a_full_queue_is_reported_as_one_loss(self):
        source = WindowsEventSource()
        for index in range(8192):
            source._push(parse_kernel_process(2, 0, _u32(index + 1) + _u64(_EPOCH + 10_000_000)))
        source._push(parse_kernel_process(2, 0, _u32(1) + _u64(_EPOCH + 10_000_000)))
        lost = source.poll()
        self.assertEqual([item.kind for item in lost], ['lost'])
        self.assertEqual(source.poll(), [])
