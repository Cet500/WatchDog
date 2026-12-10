"""Replaceable Windows process events.

The collector listens to Microsoft-Windows-Kernel-Process. Reconciliation never
imports this module. A denied session stays unavailable: nothing here starts a
periodic scanner. The userspace queue is bounded; when it fills, or ETW reports
lost events, the next read is a loss.
"""
import ctypes
import os
from ctypes import (
    POINTER, Structure, addressof, byref, c_byte, c_char, c_long, c_longlong,
    c_ubyte, c_ulong, c_ulonglong, c_ushort, c_void_p, c_wchar, c_wchar_p,
    cast, memmove, sizeof, string_at,
)
import queue
import sys
import threading
import time

from .presence import KernelEvent


_PROVIDER = (0x22FB2CD6, 0x0E7B, 0x422B, (0xA0, 0xC7, 0x2F, 0xAD, 0x1F, 0xD0, 0xE7, 0x16))
_KEYWORD_PROCESS = 0x10
_QUEUE_LIMIT = 8192
_FILETIME_EPOCH_US = 11_644_473_600_000_000
_PROCESS_START = 1
_PROCESS_STOP = 2
_THREAD_START = 3
_THREAD_STOP = 4
_PROCESS_RUNDOWN = 15


class GUID(Structure):
    _fields_ = [
        ('Data1', c_ulong),
        ('Data2', c_ushort),
        ('Data3', c_ushort),
        ('Data4', c_ubyte * 8),
    ]


class WNODE_HEADER(Structure):
    _fields_ = [
        ('BufferSize', c_ulong),
        ('ProviderId', c_ulong),
        ('HistoricalContext', c_ulonglong),
        ('TimeStamp', c_longlong),
        ('Guid', GUID),
        ('ClientContext', c_ulong),
        ('Flags', c_ulong),
    ]


class EVENT_TRACE_PROPERTIES(Structure):
    _fields_ = [
        ('Wnode', WNODE_HEADER),
        ('BufferSize', c_ulong),
        ('MinimumBuffers', c_ulong),
        ('MaximumBuffers', c_ulong),
        ('MaximumFileSize', c_ulong),
        ('LogFileMode', c_ulong),
        ('FlushTimer', c_ulong),
        ('EnableFlags', c_ulong),
        ('AgeLimit', c_ulong),
        ('NumberOfBuffers', c_ulong),
        ('FreeBuffers', c_ulong),
        ('EventsLost', c_ulong),
        ('BuffersWritten', c_ulong),
        ('LogBuffersLost', c_ulong),
        ('RealTimeBuffersLost', c_ulong),
        ('LoggerThreadId', c_void_p),
        ('LogFileNameOffset', c_ulong),
        ('LoggerNameOffset', c_ulong),
    ]


class SYSTEMTIME(Structure):
    _fields_ = [(name, c_ushort) for name in (
        'Year', 'Month', 'DayOfWeek', 'Day', 'Hour', 'Minute', 'Second', 'Milliseconds')]


class TIME_ZONE_INFORMATION(Structure):
    _fields_ = [
        ('Bias', c_long),
        ('StandardName', c_wchar * 32),
        ('StandardDate', SYSTEMTIME),
        ('StandardBias', c_long),
        ('DaylightName', c_wchar * 32),
        ('DaylightDate', SYSTEMTIME),
        ('DaylightBias', c_long),
    ]


class EVENT_TRACE_HEADER_CLASS(Structure):
    _fields_ = [('Type', c_ubyte), ('Level', c_ubyte), ('Version', c_ushort)]


class EVENT_TRACE_HEADER(Structure):
    _fields_ = [
        ('Size', c_ushort),
        ('HeaderType', c_ubyte),
        ('MarkerFlags', c_ubyte),
        ('Class', EVENT_TRACE_HEADER_CLASS),
        ('ThreadId', c_ulong),
        ('ProcessId', c_ulong),
        ('TimeStamp', c_longlong),
        ('Guid', GUID),
        ('ClientContext', c_ulong),
        ('Flags', c_ulong),
    ]


class EVENT_TRACE(Structure):
    _fields_ = [
        ('Header', EVENT_TRACE_HEADER),
        ('InstanceId', c_ulong),
        ('ParentInstanceId', c_ulong),
        ('ParentGuid', GUID),
        ('MofData', c_void_p),
        ('MofLength', c_ulong),
        ('ClientContext', c_ulong),
    ]


class TRACE_LOGFILE_HEADER(Structure):
    _fields_ = [
        ('BufferSize', c_ulong),
        ('MajorVersion', c_byte),
        ('MinorVersion', c_byte),
        ('SubVersion', c_byte),
        ('SubMinorVersion', c_byte),
        ('ProviderVersion', c_ulong),
        ('NumberOfProcessors', c_ulong),
        ('EndTime', c_longlong),
        ('TimerResolution', c_ulong),
        ('MaximumFileSize', c_ulong),
        ('LogFileMode', c_ulong),
        ('BuffersWritten', c_ulong),
        ('StartBuffers', c_ulong),
        ('PointerSize', c_ulong),
        ('EventsLost', c_ulong),
        ('CpuSpeedInMHz', c_ulong),
        ('LoggerName', c_wchar_p),
        ('LogFileName', c_wchar_p),
        ('TimeZone', TIME_ZONE_INFORMATION),
        ('BootTime', c_longlong),
        ('PerfFreq', c_longlong),
        ('StartTime', c_longlong),
        ('ReservedFlags', c_ulong),
        ('BuffersLost', c_ulong),
    ]


class EVENT_DESCRIPTOR(Structure):
    _fields_ = [
        ('Id', c_ushort),
        ('Version', c_ubyte),
        ('Channel', c_ubyte),
        ('Level', c_ubyte),
        ('Opcode', c_ubyte),
        ('Task', c_ushort),
        ('Keyword', c_ulonglong),
    ]


class EVENT_HEADER(Structure):
    _fields_ = [
        ('Size', c_ushort),
        ('HeaderType', c_ushort),
        ('Flags', c_ushort),
        ('EventProperty', c_ushort),
        ('ThreadId', c_ulong),
        ('ProcessId', c_ulong),
        ('TimeStamp', c_longlong),
        ('ProviderId', GUID),
        ('EventDescriptor', EVENT_DESCRIPTOR),
        ('ProcessorTime', c_ulonglong),
        ('ActivityId', GUID),
    ]


class ETW_BUFFER_CONTEXT(Structure):
    _fields_ = [
        ('ProcessorNumber', c_ubyte),
        ('Alignment', c_ubyte),
        ('LoggerId', c_ushort),
    ]


class EVENT_RECORD(Structure):
    _fields_ = [
        ('EventHeader', EVENT_HEADER),
        ('BufferContext', ETW_BUFFER_CONTEXT),
        ('ExtendedDataCount', c_ushort),
        ('UserDataLength', c_ushort),
        ('ExtendedData', c_void_p),
        ('UserData', c_void_p),
        ('UserContext', c_void_p),
    ]


class EVENT_TRACE_LOGFILE(Structure):
    pass


_EVENT_RECORD_CALLBACK = ctypes.WINFUNCTYPE(None, POINTER(EVENT_RECORD))
_BUFFER_CALLBACK = ctypes.WINFUNCTYPE(c_ulong, POINTER(EVENT_TRACE_LOGFILE))
EVENT_TRACE_LOGFILE._fields_ = [
    ('LogFileName', c_wchar_p),
    ('LoggerName', c_wchar_p),
    ('CurrentTime', c_longlong),
    ('BuffersRead', c_ulong),
    ('ProcessTraceMode', c_ulong),
    ('CurrentEvent', EVENT_TRACE),
    ('LogfileHeader', TRACE_LOGFILE_HEADER),
    ('BufferCallback', _BUFFER_CALLBACK),
    ('BufferSize', c_ulong),
    ('Filled', c_ulong),
    ('EventsLost', c_ulong),
    ('EventRecordCallback', _EVENT_RECORD_CALLBACK),
    ('IsKernelTrace', c_ulong),
    ('Context', c_void_p),
]


def filetime_to_started_us(filetime):
    """Match psutil's rounded Unix microseconds for a Windows FILETIME."""
    if not isinstance(filetime, int) or filetime < _FILETIME_EPOCH_US * 10:
        return None
    return (filetime + 5) // 10 - _FILETIME_EPOCH_US


def parse_kernel_process(event_id, version, payload, volumes=()):
    """Turn one Kernel-Process user blob into a kernel event, or None."""
    if event_id in (_THREAD_START, _THREAD_STOP):
        return KernelEvent('start', thread=True)
    if event_id == _PROCESS_RUNDOWN:
        version = {0: 0, 1: 3, 2: 4}.get(version)
    if event_id in (_PROCESS_START, _PROCESS_RUNDOWN) and version is not None:
        parsed = _process_start(version, payload, volumes)
        kind = 'start'
    elif event_id == _PROCESS_STOP:
        parsed = _process_stop(version, payload)
        kind = 'exit'
    else:
        return None
    if parsed is None:
        return None
    pid, started, name, executable, ppid = parsed
    return KernelEvent(
        kind, pid, started, pid, name, executable, ppid, int(time.time()), False)


def _process_start(version, payload, volumes):
    if version in (0, 1, 2):
        prefix = 20 if version == 0 else 24
        if len(payload) < prefix:
            return None
        pid, create, parent = _start_head(payload, sequence=False)
        image, _rest = _utf16(payload, prefix)
    elif version in (3, 4):
        if len(payload) < 48:
            return None
        pid, create, parent = _start_head(payload, sequence=True)
        image, _rest = _utf16(payload, 48 + _sid_size(payload, 48))
    else:
        return None
    name, executable = _image_names(image, volumes)
    return pid, filetime_to_started_us(create), name, executable, parent


def _process_stop(version, payload):
    if version in (0, 1):
        if len(payload) < 12:
            return None
        pid = int.from_bytes(payload[0:4], 'little')
        create = int.from_bytes(payload[4:12], 'little')
    elif version == 2:
        if len(payload) < 20:
            return None
        pid = int.from_bytes(payload[0:4], 'little')
        create = int.from_bytes(payload[12:20], 'little')
    else:
        return None
    return pid, filetime_to_started_us(create), None, None, None


def _start_head(payload, *, sequence):
    pid = int.from_bytes(payload[0:4], 'little')
    if sequence:
        create = int.from_bytes(payload[12:20], 'little')
        parent = int.from_bytes(payload[20:24], 'little')
    else:
        create = int.from_bytes(payload[4:12], 'little')
        parent = int.from_bytes(payload[12:16], 'little')
    return pid, create, parent


def _sid_size(payload, offset):
    if offset + 8 > len(payload):
        return 0
    count = payload[offset + 1]
    if count > 15:
        return 0
    return 8 + 4 * count


def _utf16(payload, offset):
    if offset >= len(payload):
        return None, offset
    end = offset
    while end + 1 < len(payload) and payload[end:end + 2] != b'\x00\x00':
        end += 2
    text = payload[offset:end].decode('utf-16le', errors='replace').rstrip('\x00') or None
    return text, end + 2


def _image_names(image, volumes=()):
    if not image:
        return None, None
    executable = image
    for device, drive in volumes:
        if image == device or image.startswith(device + '\\'):
            executable = drive + image[len(device):]
            break
    base = executable.replace('/', '\\').rsplit('\\', 1)[-1] or None
    return base, executable


def _query_volumes():
    """Map ``\\Device\\HarddiskVolumeN`` prefixes to ``C:`` style drives."""
    try:
        kernel = ctypes.windll.kernel32
        kernel.GetLogicalDriveStringsW.argtypes = [c_ulong, c_wchar_p]
        kernel.GetLogicalDriveStringsW.restype = c_ulong
        kernel.QueryDosDeviceW.argtypes = [c_wchar_p, c_wchar_p, c_ulong]
        kernel.QueryDosDeviceW.restype = c_ulong
        needed = kernel.GetLogicalDriveStringsW(0, None)
        if not needed:
            return ()
        drives = ctypes.create_unicode_buffer(needed)
        wrote = kernel.GetLogicalDriveStringsW(needed, drives)
        if not wrote:
            return ()
        pairs = []
        for item in drives[:wrote].split('\x00'):
            letter = item.rstrip('\\')
            if len(letter) != 2 or letter[1] != ':':
                continue
            target = ctypes.create_unicode_buffer(1024)
            if kernel.QueryDosDeviceW(letter, target, len(target)) and target.value:
                pairs.append((target.value, letter))
        pairs.sort(key=lambda item: len(item[0]), reverse=True)
        return tuple(pairs)
    except OSError:
        return ()


class WindowsEventSource:
    def __init__(self):
        self.detail = None
        self.probe = None
        self._queue = queue.Queue()
        self._lost = False
        self._seen_lost = 0
        self._lock = threading.Lock()
        self._session = None
        self._trace = None
        self._thread = None
        self._callbacks = None
        self._logfile = None
        self._properties = None
        self._volume_map = None
        self._volume_until = 0.0
        self._closed = False

    def start(self):
        self.close()
        self._closed = False
        self.probe = {'platform': sys.platform, 'provider': 'Microsoft-Windows-Kernel-Process'}
        if sys.platform != 'win32':
            self.detail = 'not_windows'
            return False
        try:
            self._session = _open_session()
        except OSError as exc:
            self._session = None
            code = getattr(exc, 'winerror', None) or getattr(exc, 'errno', None)
            self.detail = 'event_source_unavailable' if code is None else f'event_source_unavailable:{code}'
            return False
        self._trace, self._thread, self._callbacks, self._logfile = _consume(self)
        self.detail = None
        return True

    def poll(self):
        events = []
        lost = False
        with self._lock:
            if self._lost:
                lost = True
                self._lost = False
        while len(events) < _QUEUE_LIMIT:
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if lost or len(events) >= _QUEUE_LIMIT:
            self._drain()
            return [KernelEvent('lost', at=int(time.time()))]
        return events

    def close(self):
        self._closed = True
        trace = self._trace
        self._trace = None
        if trace:
            _close_trace(trace)
        session = self._session
        self._session = None
        if session is not None:
            _stop_session(session)
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(15)
        if thread is not None and thread.is_alive():
            _RETAINED.append((self._callbacks, self._logfile, self._properties))
        self._callbacks = None
        self._logfile = None
        self._properties = None
        self._drain()

    def _push(self, event):
        with self._lock:
            if self._lost or self._queue.qsize() >= _QUEUE_LIMIT:
                self._lost = True
                return
            self._queue.put(event)

    def _note_lost(self, count):
        if count > self._seen_lost:
            self._seen_lost = count
            with self._lock:
                self._lost = True

    def _event(self, event_id, version, payload):
        event = parse_kernel_process(event_id, version, payload, self._cached_volumes())
        if event is not None and event.executable and event.executable.startswith('\\Device\\'):
            event = parse_kernel_process(event_id, version, payload, self._cached_volumes(force=True))
        return event

    def _cached_volumes(self, force=False):
        now = time.monotonic()
        if force or self._volume_map is None or now >= self._volume_until:
            self._volume_map = _query_volumes()
            self._volume_until = now + 30
        return self._volume_map

    def _drain(self):
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return


def _provider_guid():
    data1, data2, data3, data4 = _PROVIDER
    guid = GUID()
    guid.Data1 = data1
    guid.Data2 = data2
    guid.Data3 = data3
    guid.Data4[:] = data4
    return guid


def _properties(name):
    encoded = (name + '\0').encode('utf-16le')
    raw = (c_char * (sizeof(EVENT_TRACE_PROPERTIES) + len(encoded)))()
    props = cast(raw, POINTER(EVENT_TRACE_PROPERTIES)).contents
    props.Wnode.BufferSize = sizeof(raw)
    props.Wnode.Flags = 0x00020000
    props.Wnode.ClientContext = 1
    props.LogFileMode = 0x00000100
    props.BufferSize = 64
    props.MinimumBuffers = 4
    props.MaximumBuffers = 16
    props.LoggerNameOffset = sizeof(EVENT_TRACE_PROPERTIES)
    memmove(addressof(raw) + sizeof(EVENT_TRACE_PROPERTIES), encoded, len(encoded))
    return raw, props


def _apis():
    library = ctypes.windll.advapi32
    library.StartTraceW.argtypes = [POINTER(c_ulonglong), c_wchar_p, POINTER(EVENT_TRACE_PROPERTIES)]
    library.StartTraceW.restype = c_ulong
    library.ControlTraceW.argtypes = [c_ulonglong, c_wchar_p, POINTER(EVENT_TRACE_PROPERTIES), c_ulong]
    library.ControlTraceW.restype = c_ulong
    library.EnableTraceEx2.argtypes = [
        c_ulonglong, POINTER(GUID), c_ulong, c_ubyte, c_ulonglong, c_ulonglong, c_ulong, c_void_p]
    library.EnableTraceEx2.restype = c_ulong
    library.OpenTraceW.argtypes = [POINTER(EVENT_TRACE_LOGFILE)]
    library.OpenTraceW.restype = c_ulonglong
    library.ProcessTrace.argtypes = [POINTER(c_ulonglong), c_ulong, c_void_p, c_void_p]
    library.ProcessTrace.restype = c_ulong
    library.CloseTrace.argtypes = [c_ulonglong]
    library.CloseTrace.restype = c_ulong
    return library


def _check(code):
    if code:
        raise ctypes.WinError(code)


def _open_session():
    library = _apis()
    name = f'wd-proc-{os.getpid()}'
    raw, props = _properties(name)
    handle = c_ulonglong()
    code = library.StartTraceW(byref(handle), name, byref(props))
    if code == 183:
        library.ControlTraceW(0, name, byref(props), 1)
        code = library.StartTraceW(byref(handle), name, byref(props))
    _check(code)
    guid = _provider_guid()
    code = library.EnableTraceEx2(handle, byref(guid), 1, 4, _KEYWORD_PROCESS, 0, 0, None)
    if code:
        library.ControlTraceW(handle, name, byref(props), 1)
        _check(code)
    return {'name': name, 'handle': handle.value, 'raw': raw, 'props': props}


def _stop_session(session):
    try:
        _apis().ControlTraceW(session['handle'], session['name'], byref(session['props']), 1)
    except OSError:
        pass


def _consume(source):
    library = _apis()

    def on_event(record):
        if source._closed:
            return
        try:
            header = record.contents.EventHeader.EventDescriptor
            length = record.contents.UserDataLength
            pointer = record.contents.UserData
            payload = b'' if not pointer else string_at(pointer, length)
            event = source._event(header.Id, header.Version, payload)
            if event is not None:
                source._push(event)
        except Exception:
            source._note_lost(source._seen_lost + 1)

    def on_buffer(logfile):
        if source._closed:
            return 1
        try:
            source._note_lost(int(logfile.contents.LogfileHeader.EventsLost))
        except Exception:
            source._note_lost(source._seen_lost + 1)
        return 1

    event_callback = _EVENT_RECORD_CALLBACK(on_event)
    buffer_callback = _BUFFER_CALLBACK(on_buffer)
    logfile = EVENT_TRACE_LOGFILE()
    logfile.LoggerName = source._session['name']
    logfile.ProcessTraceMode = 0x10000100
    logfile.EventRecordCallback = event_callback
    logfile.BufferCallback = buffer_callback
    handle = library.OpenTraceW(byref(logfile))
    if handle == c_ulonglong(-1).value:
        _stop_session(source._session)
        source._session = None
        raise ctypes.WinError()

    def run():
        library.ProcessTrace((c_ulonglong * 1)(handle), 1, None, None)

    thread = threading.Thread(target=run, name='watch-dog-etw', daemon=False)
    thread.start()
    return handle, thread, (event_callback, buffer_callback), logfile


_RETAINED = []


def _close_trace(handle):
    try:
        _apis().CloseTrace(handle)
    except OSError:
        pass
