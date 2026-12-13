"""What Windows reports about a process beyond psutil, through ctypes.

Every function here reads the target from outside, without suspending it,
except :func:`write_minidump`, which has the kernel clone the process and
dumps the clone. The sources and what they cost:

- ``NtQuerySystemInformation(SystemProcessInformation)``: every thread of
  every process with its scheduler state, wait reason, context switches
  and CPU times, in one call over the whole system. A millisecond or two
  on a desktop with a few hundred processes, so once per snapshot and not
  per stack sample.
- ``GetPriorityClass``, ``GetProcessInformation`` and
  ``NtQueryInformationProcess``: the priority class, efficiency mode
  (EcoQoS), memory and I/O priority. Microseconds.
- ``GlobalMemoryStatusEx``: the system's commit charge and limit.
- ``NtQueryInformationProcess(ProcessHandleInformation)``: the target's
  handle table with each handle's object type, and ``NtQueryObject`` for
  the names of its file mapping (section) objects. A few milliseconds for
  thousands of handles, so callers refresh it less often than snapshots.
- Job objects: the handle tables of the target and its ancestors are
  searched for job handles, which are duplicated and tested with
  ``IsProcessInJob``. Their limits and usage are then cheap to query.
- Wait Chain Traversal (``GetThreadWaitChain``): what a waiting thread
  waits for and who owns it, across processes, with deadlock cycles.

Functions return ``None`` (or an empty result) where Windows denies or
lacks the information, and raise :class:`ProcessLookupError` only where
they can tell the process is gone. None of them may be called on another
platform: they raise :class:`OSError` there.
"""

from __future__ import annotations

import ctypes
import functools
import os
import platform
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass, replace
from typing import Any

from .models import Commit, Job, Priority, SharedMapping, WaitChain, WaitNode

# -- constants --------------------------------------------------------------

_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_STATUS_BUFFER_TOO_SMALL = 0xC0000023
_STATUS_BUFFER_OVERFLOW = 0x80000005

_PROCESS_DUP_HANDLE = 0x0040
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_ALL_ACCESS = 0x1FFFFF
_JOB_OBJECT_QUERY = 0x0004
_SECTION_QUERY = 0x0001
_DUPLICATE_SAME_ACCESS = 0x2

_SYSTEM_PROCESS_INFORMATION = 5
_PROCESS_HANDLE_INFORMATION = 51
_PROCESS_IO_PRIORITY = 33
_OBJECT_NAME_INFORMATION = 1
_OBJECT_TYPES_INFORMATION = 3

#: ``KTHREAD_STATE``, spelled like the psutil states where one fits.
THREAD_STATES: dict[int, str] = {
    0: "initialized",
    1: "ready",
    2: "running",
    3: "standby",
    4: "terminated",
    5: "waiting",
    6: "transition",
    7: "deferred-ready",
    8: "gate-wait",
    9: "waiting-swap",
}

#: ``KWAIT_REASON``, why a thread in the waiting state waits.
WAIT_REASONS: dict[int, str] = {
    0: "Executive",
    1: "FreePage",
    2: "PageIn",
    3: "PoolAllocation",
    4: "DelayExecution",
    5: "Suspended",
    6: "UserRequest",
    7: "WrExecutive",
    8: "WrFreePage",
    9: "WrPageIn",
    10: "WrPoolAllocation",
    11: "WrDelayExecution",
    12: "WrSuspended",
    13: "WrUserRequest",
    14: "WrEventPair",
    15: "WrQueue",
    16: "WrLpcReceive",
    17: "WrLpcReply",
    18: "WrVirtualMemory",
    19: "WrPageOut",
    20: "WrRendezvous",
    21: "WrKeyedEvent",
    22: "WrTerminated",
    23: "WrProcessInSwap",
    24: "WrCpuRateControl",
    25: "WrCalloutStack",
    26: "WrKernel",
    27: "WrResource",
    28: "WrPushLock",
    29: "WrMutex",
    30: "WrQuantumEnd",
    31: "WrDispatchInt",
    32: "WrPreempted",
    33: "WrYieldExecution",
    34: "WrFastMutex",
    35: "WrGuardedMutex",
    36: "WrRundown",
    37: "WrAlertByThreadId",
    38: "WrDeferredPreempt",
    39: "WrPhysicalFault",
    40: "WrIoRing",
    41: "WrMdlCache",
    42: "WrRcu",
}

_PRIORITY_CLASSES = {
    0x40: "idle",
    0x4000: "below-normal",
    0x20: "normal",
    0x8000: "above-normal",
    0x80: "high",
    0x100: "realtime",
}

_IO_PRIORITIES = {0: "very-low", 1: "low", 2: "normal", 3: "high", 4: "critical"}

# Job limit flags.
_JOB_LIMIT_ACTIVE_PROCESS = 0x8
_JOB_LIMIT_PROCESS_MEMORY = 0x100
_JOB_LIMIT_JOB_MEMORY = 0x200
# CPU rate control flags.
_CPU_RATE_ENABLE = 0x1
_CPU_RATE_WEIGHT_BASED = 0x2
_CPU_RATE_HARD_CAP = 0x4
_CPU_RATE_MIN_MAX = 0x10

# Wait Chain Traversal.
_WCT_MAX_NODE_COUNT = 16
_WCTP_GETINFO_ALL_FLAGS = 0x7
_WCT_KINDS = {
    1: "critical-section",
    2: "send-message",
    3: "mutex",
    4: "alpc",
    5: "com",
    6: "thread-wait",
    7: "process-wait",
    8: "thread",
    9: "com-activation",
    10: "unknown",
    11: "socket-io",
    12: "smb-io",
}
_WCT_STATUSES = {
    1: "no-access",
    2: "running",
    3: "blocked",
    4: "pid-only",
    5: "pid-only-rpcss",
    6: "owned",
    7: "not-owned",
    8: "abandoned",
    9: "unknown",
    10: "error",
}

# -- structures -------------------------------------------------------------


class _UnicodeString(ctypes.Structure):
    _fields_ = (
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    )


class _SystemProcessInformation(ctypes.Structure):
    _fields_ = (
        ("NextEntryOffset", wintypes.ULONG),
        ("NumberOfThreads", wintypes.ULONG),
        ("WorkingSetPrivateSize", ctypes.c_int64),
        ("HardFaultCount", wintypes.ULONG),
        ("NumberOfThreadsHighWatermark", wintypes.ULONG),
        ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("ImageName", _UnicodeString),
        ("BasePriority", wintypes.LONG),
        ("UniqueProcessId", ctypes.c_void_p),
        ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ("HandleCount", wintypes.ULONG),
        ("SessionId", wintypes.ULONG),
        ("UniqueProcessKey", ctypes.c_void_p),
        ("PeakVirtualSize", ctypes.c_size_t),
        ("VirtualSize", ctypes.c_size_t),
        ("PageFaultCount", wintypes.ULONG),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivatePageCount", ctypes.c_size_t),
        ("ReadOperationCount", ctypes.c_int64),
        ("WriteOperationCount", ctypes.c_int64),
        ("OtherOperationCount", ctypes.c_int64),
        ("ReadTransferCount", ctypes.c_int64),
        ("WriteTransferCount", ctypes.c_int64),
        ("OtherTransferCount", ctypes.c_int64),
    )


class _SystemThreadInformation(ctypes.Structure):
    _fields_ = (
        ("KernelTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("CreateTime", ctypes.c_int64),
        ("WaitTime", wintypes.ULONG),
        ("StartAddress", ctypes.c_void_p),
        ("UniqueProcess", ctypes.c_void_p),
        ("UniqueThread", ctypes.c_void_p),
        ("Priority", wintypes.LONG),
        ("BasePriority", wintypes.LONG),
        ("ContextSwitches", wintypes.ULONG),
        ("ThreadState", wintypes.ULONG),
        ("WaitReason", wintypes.ULONG),
    )


class _ProcessHandleTableEntry(ctypes.Structure):
    _fields_ = (
        ("HandleValue", ctypes.c_void_p),
        ("HandleCount", ctypes.c_size_t),
        ("PointerCount", ctypes.c_size_t),
        ("GrantedAccess", wintypes.ULONG),
        ("ObjectTypeIndex", wintypes.ULONG),
        ("HandleAttributes", wintypes.ULONG),
        ("Reserved", wintypes.ULONG),
    )


class _ProcessHandleSnapshotHeader(ctypes.Structure):
    _fields_ = (("NumberOfHandles", ctypes.c_size_t), ("Reserved", ctypes.c_size_t))


class _GenericMapping(ctypes.Structure):
    _fields_ = (
        ("GenericRead", wintypes.ULONG),
        ("GenericWrite", wintypes.ULONG),
        ("GenericExecute", wintypes.ULONG),
        ("GenericAll", wintypes.ULONG),
    )


class _ObjectTypeInformation(ctypes.Structure):
    _fields_ = (
        ("TypeName", _UnicodeString),
        ("TotalNumberOfObjects", wintypes.ULONG),
        ("TotalNumberOfHandles", wintypes.ULONG),
        ("TotalPagedPoolUsage", wintypes.ULONG),
        ("TotalNonPagedPoolUsage", wintypes.ULONG),
        ("TotalNamePoolUsage", wintypes.ULONG),
        ("TotalHandleTableUsage", wintypes.ULONG),
        ("HighWaterNumberOfObjects", wintypes.ULONG),
        ("HighWaterNumberOfHandles", wintypes.ULONG),
        ("HighWaterPagedPoolUsage", wintypes.ULONG),
        ("HighWaterNonPagedPoolUsage", wintypes.ULONG),
        ("HighWaterNamePoolUsage", wintypes.ULONG),
        ("HighWaterHandleTableUsage", wintypes.ULONG),
        ("InvalidAttributes", wintypes.ULONG),
        ("GenericMapping", _GenericMapping),
        ("ValidAccessMask", wintypes.ULONG),
        ("SecurityRequired", wintypes.BOOLEAN),
        ("MaintainHandleCount", wintypes.BOOLEAN),
        ("TypeIndex", ctypes.c_ubyte),
        ("ReservedByte", ctypes.c_char),
        ("PoolType", wintypes.ULONG),
        ("DefaultPagedPoolCharge", wintypes.ULONG),
        ("DefaultNonPagedPoolCharge", wintypes.ULONG),
    )


class _SectionBasicInformation(ctypes.Structure):
    _fields_ = (
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationAttributes", wintypes.ULONG),
        ("MaximumSize", ctypes.c_int64),
    )


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = (
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    )


class _PowerThrottlingState(ctypes.Structure):
    _fields_ = (
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = tuple(
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    )


class _JobBasicLimits(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    )


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _JobBasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _JobBasicAccounting(ctypes.Structure):
    _fields_ = (
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    )


class _JobLimitViolation(ctypes.Structure):
    _fields_ = (
        ("LimitFlags", wintypes.DWORD),
        ("ViolationLimitFlags", wintypes.DWORD),
        ("IoReadBytes", ctypes.c_uint64),
        ("IoReadBytesLimit", ctypes.c_uint64),
        ("IoWriteBytes", ctypes.c_uint64),
        ("IoWriteBytesLimit", ctypes.c_uint64),
        ("PerJobUserTime", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("JobMemory", ctypes.c_uint64),
        ("JobMemoryLimit", ctypes.c_uint64),
        ("RateControlTolerance", wintypes.DWORD),
        ("RateControlToleranceLimit", wintypes.DWORD),
    )


class _JobCpuRateControl(ctypes.Structure):
    _fields_ = (("ControlFlags", wintypes.DWORD), ("Value", wintypes.DWORD))


class _WctLockObject(ctypes.Structure):
    _fields_ = (
        ("ObjectName", ctypes.c_wchar * 128),
        ("Timeout", ctypes.c_int64),
        ("Alertable", wintypes.BOOL),
    )


class _WctThreadObject(ctypes.Structure):
    _fields_ = (
        ("ProcessId", wintypes.DWORD),
        ("ThreadId", wintypes.DWORD),
        ("WaitTime", wintypes.DWORD),
        ("ContextSwitches", wintypes.DWORD),
    )


class _WctUnion(ctypes.Union):
    _fields_ = (("LockObject", _WctLockObject), ("ThreadObject", _WctThreadObject))


class _WaitChainNodeInfo(ctypes.Structure):
    _fields_ = (
        ("ObjectType", wintypes.DWORD),
        ("ObjectStatus", wintypes.DWORD),
        ("u", _WctUnion),
    )


# -- loading ------------------------------------------------------------------


class _Api:
    """The DLL functions, loaded and given signatures on first use."""

    OpenProcess: Any
    CloseHandle: Any
    GetCurrentProcess: Any
    DuplicateHandle: Any
    GetPriorityClass: Any
    GetProcessInformation: Any
    IsProcessInJob: Any
    QueryInformationJobObject: Any
    GlobalMemoryStatusEx: Any
    NtQuerySystemInformation: Any
    NtQueryInformationProcess: Any
    NtQueryObject: Any
    NtQuerySection: Any
    OpenThreadWaitChainSession: Any
    GetThreadWaitChain: Any
    RegisterWaitChainCOMCallback: Any
    OpenThread: Any
    GetThreadDescription: Any
    LocalFree: Any
    PssCaptureSnapshot: Any
    PssFreeSnapshot: Any

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("the Windows API is only available on Windows")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        handle, dword, bool_ = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        ulong, pulong = wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)

        def sig(fn: Any, restype: Any, *argtypes: Any) -> Any:
            fn.restype = restype
            fn.argtypes = argtypes
            return fn

        self.OpenProcess = sig(k32.OpenProcess, handle, dword, bool_, dword)
        self.CloseHandle = sig(k32.CloseHandle, bool_, handle)
        self.GetCurrentProcess = sig(k32.GetCurrentProcess, handle)
        self.DuplicateHandle = sig(
            k32.DuplicateHandle,
            bool_,
            handle,
            handle,
            handle,
            ctypes.POINTER(handle),
            dword,
            bool_,
            dword,
        )
        self.OpenThread = sig(k32.OpenThread, handle, dword, bool_, dword)
        self.GetThreadDescription = sig(
            k32.GetThreadDescription, ctypes.c_long, handle, ctypes.POINTER(wintypes.LPWSTR)
        )
        self.LocalFree = sig(k32.LocalFree, wintypes.HLOCAL, wintypes.HLOCAL)
        self.PssCaptureSnapshot = sig(
            k32.PssCaptureSnapshot, dword, handle, dword, dword, ctypes.POINTER(handle)
        )
        self.PssFreeSnapshot = sig(k32.PssFreeSnapshot, dword, handle, handle)
        self.GetPriorityClass = sig(k32.GetPriorityClass, dword, handle)
        self.GetProcessInformation = sig(
            k32.GetProcessInformation, bool_, handle, ctypes.c_int, ctypes.c_void_p, dword
        )
        self.IsProcessInJob = sig(k32.IsProcessInJob, bool_, handle, handle, ctypes.POINTER(bool_))
        self.QueryInformationJobObject = sig(
            k32.QueryInformationJobObject,
            bool_,
            handle,
            ctypes.c_int,
            ctypes.c_void_p,
            dword,
            ctypes.POINTER(dword),
        )
        self.GlobalMemoryStatusEx = sig(
            k32.GlobalMemoryStatusEx, bool_, ctypes.POINTER(_MemoryStatusEx)
        )
        self.NtQuerySystemInformation = sig(
            ntdll.NtQuerySystemInformation, ctypes.c_long, ulong, ctypes.c_void_p, ulong, pulong
        )
        self.NtQueryInformationProcess = sig(
            ntdll.NtQueryInformationProcess,
            ctypes.c_long,
            handle,
            ulong,
            ctypes.c_void_p,
            ulong,
            pulong,
        )
        self.NtQueryObject = sig(
            ntdll.NtQueryObject, ctypes.c_long, handle, ulong, ctypes.c_void_p, ulong, pulong
        )
        self.NtQuerySection = sig(
            ntdll.NtQuerySection,
            ctypes.c_long,
            handle,
            ulong,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        )
        self.OpenThreadWaitChainSession = sig(
            advapi.OpenThreadWaitChainSession, ctypes.c_void_p, dword, ctypes.c_void_p
        )
        self.GetThreadWaitChain = sig(
            advapi.GetThreadWaitChain,
            bool_,
            ctypes.c_void_p,
            ctypes.c_size_t,
            dword,
            dword,
            ctypes.POINTER(dword),
            ctypes.POINTER(_WaitChainNodeInfo),
            ctypes.POINTER(bool_),
        )
        self.RegisterWaitChainCOMCallback = sig(
            advapi.RegisterWaitChainCOMCallback, None, ctypes.c_void_p, ctypes.c_void_p
        )

    @functools.cached_property
    def MiniDumpWriteDump(self) -> Any:
        """dbghelp's writer, loaded only when a minidump is written."""
        if sys.platform != "win32":
            raise OSError("the Windows API is only available on Windows")
        fn = ctypes.WinDLL("dbghelp", use_last_error=True).MiniDumpWriteDump
        fn.restype = wintypes.BOOL
        fn.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_MinidumpCallbackInformation),
        )
        return fn

    @functools.cached_property
    def com_wait_callbacks(self) -> tuple[int, int]:
        """ole32's ``CoGetCallState`` and ``CoGetActivationState``, for COM wait chains."""
        if sys.platform != "win32":
            raise OSError("the Windows API is only available on Windows")
        ole32 = ctypes.WinDLL("ole32")
        return (
            ctypes.cast(ole32.CoGetCallState, ctypes.c_void_p).value or 0,
            ctypes.cast(ole32.CoGetActivationState, ctypes.c_void_p).value or 0,
        )


_api: _Api | None = None
_api_lock = threading.Lock()


def _get_api() -> _Api:
    global _api
    if _api is None:
        with _api_lock:
            if _api is None:
                _api = _Api()
    return _api


def _status(value: int) -> int:
    """An NTSTATUS as the unsigned number it is documented as."""
    return value & 0xFFFFFFFF


class _Handle:
    """A kernel handle closed on exit, falsy when opening failed."""

    def __init__(self, value: int | None) -> None:
        self.value = value or 0

    def __bool__(self) -> bool:
        return bool(self.value)

    def __enter__(self) -> _Handle:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.value:
            _get_api().CloseHandle(self.value)
            self.value = 0


def _open_process(pid: int, access: int) -> _Handle:
    return _Handle(_get_api().OpenProcess(access, False, pid))


# -- threads ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WinThread:
    """One thread as ``SystemProcessInformation`` reports it."""

    tid: int
    #: A :data:`THREAD_STATES` name.
    state: str
    #: ``KWAIT_REASON`` while waiting, -1 otherwise.
    wait_reason: int
    context_switches: int
    priority: int
    base_priority: int
    #: Seconds.
    user_time: float
    kernel_time: float


class SystemThreads:
    """Reads ``SystemProcessInformation`` into a buffer that is kept between calls."""

    def __init__(self) -> None:
        self._size = 1 << 20
        self._buffer: Any = None

    def _read(self) -> Any:
        api = _get_api()
        while True:
            if self._buffer is None or len(self._buffer) < self._size:
                self._buffer = ctypes.create_string_buffer(self._size)
            needed = wintypes.ULONG(0)
            status = _status(
                api.NtQuerySystemInformation(
                    _SYSTEM_PROCESS_INFORMATION, self._buffer, self._size, ctypes.byref(needed)
                )
            )
            if status == _STATUS_INFO_LENGTH_MISMATCH:
                # Processes start between the two calls, so leave room.
                self._size = max(self._size * 2, needed.value + (64 << 10))
                continue
            if status >= 0x80000000:
                raise OSError(f"NtQuerySystemInformation failed: 0x{status:08x}")
            return self._buffer

    def threads(self, pid: int) -> dict[int, WinThread] | None:
        """The threads of ``pid``, None when the process is not in the list."""
        buf = self._read()
        offset = 0
        spi_size = ctypes.sizeof(_SystemProcessInformation)
        while True:
            spi = _SystemProcessInformation.from_buffer(buf, offset)
            if (spi.UniqueProcessId or 0) == pid:
                entries = (_SystemThreadInformation * spi.NumberOfThreads).from_buffer(
                    buf, offset + spi_size
                )
                out: dict[int, WinThread] = {}
                for t in entries:
                    state = THREAD_STATES.get(t.ThreadState, f"state {t.ThreadState}")
                    tid = t.UniqueThread or 0
                    out[tid] = WinThread(
                        tid=tid,
                        state=state,
                        wait_reason=t.WaitReason if state == "waiting" else -1,
                        context_switches=t.ContextSwitches,
                        priority=t.Priority,
                        base_priority=t.BasePriority,
                        user_time=t.UserTime / 1e7,
                        kernel_time=t.KernelTime / 1e7,
                    )
                return out
            if not spi.NextEntryOffset:
                return None
            offset += spi.NextEntryOffset


_THREAD_QUERY_LIMITED_INFORMATION = 0x0800


def thread_name(tid: int) -> str:
    """The name set through ``SetThreadDescription``, which threading uses, "" for none."""
    api = _get_api()
    with _Handle(api.OpenThread(_THREAD_QUERY_LIMITED_INFORMATION, False, tid)) as thread:
        if not thread:
            return ""
        buf = wintypes.LPWSTR()
        if api.GetThreadDescription(thread.value, ctypes.byref(buf)) < 0:
            return ""
        try:
            return buf.value or ""
        finally:
            api.LocalFree(ctypes.cast(buf, ctypes.c_void_p))


# -- priority -----------------------------------------------------------------


def priority(pid: int) -> Priority | None:
    """The process's priority class, efficiency mode, memory and I/O priority."""
    api = _get_api()
    handle = _open_process(pid, _PROCESS_QUERY_INFORMATION)
    if not handle:
        handle = _open_process(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return None
    with handle:
        cls = api.GetPriorityClass(handle.value)
        memory = wintypes.ULONG(0)
        memory_priority = -1
        if api.GetProcessInformation(handle.value, 0, ctypes.byref(memory), 4):
            memory_priority = memory.value
        throttling = _PowerThrottlingState(Version=1)
        efficiency = False
        controlled = False
        if api.GetProcessInformation(
            handle.value, 4, ctypes.byref(throttling), ctypes.sizeof(throttling)
        ):
            controlled = bool(throttling.ControlMask & 1)
            efficiency = controlled and bool(throttling.StateMask & 1)
        io = wintypes.ULONG(0)
        io_priority = ""
        if (
            _status(
                api.NtQueryInformationProcess(
                    handle.value, _PROCESS_IO_PRIORITY, ctypes.byref(io), 4, None
                )
            )
            < 0x80000000
        ):
            io_priority = _IO_PRIORITIES.get(io.value, str(io.value))
    return Priority(
        priority_class=_PRIORITY_CLASSES.get(cls, ""),
        efficiency_mode=efficiency,
        throttling_controlled=controlled,
        memory_priority=memory_priority,
        io_priority=io_priority,
    )


# -- commit -------------------------------------------------------------------


def system_commit() -> Commit | None:
    """The system's commit charge against its commit limit."""
    status = _MemoryStatusEx(dwLength=ctypes.sizeof(_MemoryStatusEx))
    if not _get_api().GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    limit = status.ullTotalPageFile
    return Commit(
        total=limit - status.ullAvailPageFile,
        limit=limit,
        physical=status.ullTotalPhys,
    )


# -- handles ------------------------------------------------------------------

_type_names: dict[int, str] | None = None


def object_type_names() -> dict[int, str]:
    """Object type index to name (``File``, ``Event``, ``Section``, ...), read once."""
    global _type_names
    if _type_names is not None:
        return _type_names
    api = _get_api()
    size = 64 << 10
    while True:
        buf = ctypes.create_string_buffer(size)
        needed = wintypes.ULONG(0)
        status = _status(
            api.NtQueryObject(None, _OBJECT_TYPES_INFORMATION, buf, size, ctypes.byref(needed))
        )
        if status == _STATUS_INFO_LENGTH_MISMATCH and size < (16 << 20):
            size = max(size * 2, needed.value)
            continue
        if status >= 0x80000000:
            return {}
        break
    pointer = ctypes.sizeof(ctypes.c_void_p)

    def align(n: int) -> int:
        return (n + pointer - 1) & ~(pointer - 1)

    count = wintypes.ULONG.from_buffer(buf).value
    offset = align(ctypes.sizeof(wintypes.ULONG))
    names: dict[int, str] = {}
    entry_size = ctypes.sizeof(_ObjectTypeInformation)
    for i in range(count):
        if offset + entry_size > size:
            break
        info = _ObjectTypeInformation.from_buffer(buf, offset)
        name = ctypes.wstring_at(info.TypeName.Buffer, info.TypeName.Length // 2)
        # TypeIndex exists from Windows 8.1 on; before, indexes start at 2.
        names[info.TypeIndex or i + 2] = name
        offset += entry_size + align(info.TypeName.MaximumLength)
    _type_names = names
    return names


def _handle_entries(process: int) -> list[tuple[int, int]]:
    """(handle value, object type index) of every handle in a process handle's table."""
    api = _get_api()
    size = 64 << 10
    while True:
        buf = ctypes.create_string_buffer(size)
        needed = wintypes.ULONG(0)
        status = _status(
            api.NtQueryInformationProcess(
                process, _PROCESS_HANDLE_INFORMATION, buf, size, ctypes.byref(needed)
            )
        )
        if status == _STATUS_INFO_LENGTH_MISMATCH and size < (256 << 20):
            size = max(size * 2, needed.value + (16 << 10))
            continue
        if status >= 0x80000000:
            return []
        break
    header = _ProcessHandleSnapshotHeader.from_buffer(buf)
    entry_size = ctypes.sizeof(_ProcessHandleTableEntry)
    room = (size - ctypes.sizeof(header)) // entry_size
    n = min(header.NumberOfHandles, room)
    entries = (_ProcessHandleTableEntry * n).from_buffer(buf, ctypes.sizeof(header))
    return [(e.HandleValue or 0, e.ObjectTypeIndex) for e in entries]


def _duplicate(owner: int, value: int, access: int) -> _Handle:
    api = _get_api()
    out = wintypes.HANDLE()
    if not api.DuplicateHandle(
        owner, value, api.GetCurrentProcess(), ctypes.byref(out), access, False, 0
    ):
        return _Handle(None)
    return _Handle(out.value)


def _object_name(handle: int) -> str:
    """The name of a kernel object, "" for an unnamed one or on failure.

    Only for object types whose name query cannot block, which rules out
    files: a synchronous pipe with a read pending stalls the query.
    """
    api = _get_api()
    buf = ctypes.create_string_buffer(2048)
    needed = wintypes.ULONG(0)
    status = _status(
        api.NtQueryObject(handle, _OBJECT_NAME_INFORMATION, buf, len(buf), ctypes.byref(needed))
    )
    if status >= 0x80000000:
        return ""
    name = _UnicodeString.from_buffer(buf)
    if not name.Buffer or not name.Length:
        return ""
    return ctypes.wstring_at(name.Buffer, name.Length // 2)


def _section_size(handle: int) -> int:
    info = _SectionBasicInformation()
    status = _status(
        _get_api().NtQuerySection(handle, 0, ctypes.byref(info), ctypes.sizeof(info), None)
    )
    return info.MaximumSize if status < 0x80000000 else 0


#: Named file mappings resolved per refresh.
MAX_SECTIONS = 256


def short_object_name(name: str) -> str:
    """``wnsm_1234`` for ``\\Sessions\\1\\BaseNamedObjects\\wnsm_1234``, ``Global\\x`` for
    the global namespace's ``\\BaseNamedObjects\\x``, the full name otherwise.
    """
    marker = "\\BaseNamedObjects\\"
    head, sep, tail = name.partition(marker)
    if not sep:
        return name
    return tail if head.startswith("\\Sessions\\") else "Global\\" + tail


@dataclass(frozen=True, slots=True)
class HandleTable:
    """What :func:`handle_table` found."""

    #: Handles per object type name, most numerous first.
    types: dict[str, int]
    #: The named file mappings (``multiprocessing.shared_memory`` segments,
    #: ``mmap`` with a tag name), as shared memory.
    sections: tuple[SharedMapping, ...]


def handle_table(pid: int) -> HandleTable | None:
    """Count the target's handles by type and resolve its named file mappings.

    None when the handle table cannot be read (another user's process).
    Duplicating the section handles needs ``PROCESS_DUP_HANDLE``; without
    it the counts are still there.
    """
    handle = _open_process(pid, _PROCESS_QUERY_INFORMATION | _PROCESS_DUP_HANDLE)
    can_duplicate = bool(handle)
    if not handle:
        handle = _open_process(pid, _PROCESS_QUERY_INFORMATION)
    if not handle:
        return None
    with handle:
        entries = _handle_entries(handle.value)
        if not entries:
            return None
        names = object_type_names()
        counts: dict[str, int] = {}
        sections: list[int] = []
        for value, index in entries:
            name = names.get(index, f"type {index}")
            counts[name] = counts.get(name, 0) + 1
            if name == "Section":
                sections.append(value)
        mappings: list[SharedMapping] = []
        for value in sections[:MAX_SECTIONS] if can_duplicate else ():
            with _duplicate(handle.value, value, _SECTION_QUERY) as dup:
                if not dup:
                    continue  # a section created without query access
                name = _object_name(dup.value)
                if name:
                    mappings.append(
                        SharedMapping(
                            path=short_object_name(name), size=_section_size(dup.value), kind="shm"
                        )
                    )
    mappings.sort(key=lambda m: m.path)
    ordered = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return HandleTable(types=ordered, sections=tuple(mappings))


# -- jobs ---------------------------------------------------------------------


def in_job(pid: int) -> bool | None:
    """Whether the process runs in any job object, None when Windows does not say."""
    api = _get_api()
    with _open_process(pid, _PROCESS_QUERY_LIMITED_INFORMATION) as handle:
        if not handle:
            return None
        result = wintypes.BOOL(False)
        if not api.IsProcessInJob(handle.value, None, ctypes.byref(result)):
            return None
        return bool(result.value)


class JobHandles:
    """The job objects a process runs in, found once and kept open for queries.

    A job's handle is held by whoever created it: the process itself, one
    of its ancestors (a terminal, an IDE, a CI runner, a service host), or
    sgrud when both run in the same job. Their handle tables are searched,
    each job handle duplicated and tested against the target. Jobs nest,
    so there can be several. A job created by a process sgrud cannot open
    (a container's silo, another user's service) stays invisible.
    """

    def __init__(self, pid: int, ancestors: list[int]) -> None:
        self.pid = pid
        self.handles: list[_Handle] = []
        api = _get_api()
        with _open_process(pid, _PROCESS_QUERY_LIMITED_INFORMATION) as target:
            if not target:
                return
            job_index = {i for i, name in object_type_names().items() if name == "Job"}
            if not job_index:
                return
            owners = [os.getpid(), pid, *ancestors]
            seen: set[int] = set()
            for owner_pid in owners:
                if owner_pid in seen or owner_pid <= 4:
                    continue
                seen.add(owner_pid)
                if owner_pid == os.getpid():
                    owner = _Handle(None)
                    owner_value = api.GetCurrentProcess()
                else:
                    owner = _open_process(
                        owner_pid, _PROCESS_QUERY_INFORMATION | _PROCESS_DUP_HANDLE
                    )
                    if not owner:
                        continue
                    owner_value = owner.value
                with owner:
                    for value, index in _handle_entries(owner_value):
                        if index not in job_index:
                            continue
                        dup = _duplicate(owner_value, value, _JOB_OBJECT_QUERY)
                        if not dup:
                            continue
                        result = wintypes.BOOL(False)
                        if api.IsProcessInJob(target.value, dup.value, ctypes.byref(result)) and (
                            result.value
                        ):
                            self.handles.append(dup)
                        else:
                            dup.close()

    def close(self) -> None:
        for h in self.handles:
            h.close()
        self.handles.clear()

    def query(self) -> Job:
        """The limits and usage of the job with the tightest memory limit, else the first."""
        jobs = [j for j in (_query_job(h.value) for h in self.handles) if j is not None]
        if not jobs:
            return Job(in_job=True)

        def tightness(j: Job) -> tuple[int, int, int]:
            limits = [v for v in (j.memory_limit, j.process_memory_limit) if v]
            return (0 if limits else 1, min(limits) if limits else 0, 0 if j.cpu_rate else 1)

        return replace(min(jobs, key=tightness), nested=len(jobs))


def _query(job: int, cls: int, struct: Any) -> bool:
    return bool(
        _get_api().QueryInformationJobObject(
            job, cls, ctypes.byref(struct), ctypes.sizeof(struct), None
        )
    )


def _query_job(job: int) -> Job | None:
    limits = _JobExtendedLimits()
    if not _query(job, 9, limits):
        return None
    flags = limits.BasicLimitInformation.LimitFlags
    accounting = _JobBasicAccounting()
    active = accounting.ActiveProcesses if _query(job, 1, accounting) else 0
    violation = _JobLimitViolation()
    usage = violation.JobMemory if _query(job, 13, violation) else 0
    rate = _JobCpuRateControl()
    cores = 0.0
    weight = 0
    hard_cap = False
    if _query(job, 15, rate) and rate.ControlFlags & _CPU_RATE_ENABLE:
        cpus = os.cpu_count() or 1
        if rate.ControlFlags & _CPU_RATE_WEIGHT_BASED:
            weight = rate.Value
        elif rate.ControlFlags & _CPU_RATE_MIN_MAX:
            cores = (rate.Value >> 16) / 10000 * cpus  # MaxRate in the high word
            hard_cap = True
        else:
            cores = rate.Value / 10000 * cpus
            hard_cap = bool(rate.ControlFlags & _CPU_RATE_HARD_CAP)
    return Job(
        in_job=True,
        memory_limit=limits.JobMemoryLimit if flags & _JOB_LIMIT_JOB_MEMORY else 0,
        process_memory_limit=(
            limits.ProcessMemoryLimit if flags & _JOB_LIMIT_PROCESS_MEMORY else 0
        ),
        memory_usage=usage,
        peak_memory=limits.PeakJobMemoryUsed,
        cpu_rate=cores,
        cpu_weight=weight,
        cpu_hard_cap=hard_cap,
        active_processes=active,
        process_limit=(
            limits.BasicLimitInformation.ActiveProcessLimit
            if flags & _JOB_LIMIT_ACTIVE_PROCESS
            else 0
        ),
    )


# -- wait chains --------------------------------------------------------------

_wct_session: int | None = None
_wct_lock = threading.Lock()


def _session() -> int | None:
    global _wct_session
    if sys.platform != "win32":
        return None
    if _wct_session is None:
        api = _get_api()
        try:
            # Lets the traversal follow COM calls into other processes.
            api.RegisterWaitChainCOMCallback(*api.com_wait_callbacks)
        except OSError, AttributeError:
            pass
        _wct_session = api.OpenThreadWaitChainSession(0, None) or 0
    return _wct_session or None


def _node(info: _WaitChainNodeInfo) -> WaitNode:
    kind = _WCT_KINDS.get(info.ObjectType, "unknown")
    status = _WCT_STATUSES.get(info.ObjectStatus, "unknown")
    if kind == "thread":
        t = info.u.ThreadObject
        return WaitNode(kind=kind, status=status, pid=t.ProcessId, tid=t.ThreadId)
    return WaitNode(kind=kind, status=status, name=short_object_name(info.u.LockObject.ObjectName))


def wait_chain(tid: int) -> WaitChain | None:
    """What thread ``tid`` waits for, as Wait Chain Traversal follows it.

    None when the traversal fails or finds nothing past the thread itself
    and an object it cannot name: Windows only follows critical sections,
    mutexes, ALPC, COM, SendMessage, socket and SMB I/O, and waits on a
    thread or process. The locks of CPython itself are not among them.
    """
    api = _get_api()
    with _wct_lock:
        session = _session()
        if session is None:
            return None
        nodes = (_WaitChainNodeInfo * _WCT_MAX_NODE_COUNT)()
        count = wintypes.DWORD(_WCT_MAX_NODE_COUNT)
        cycle = wintypes.BOOL(False)
        if not api.GetThreadWaitChain(
            session,
            0,
            _WCTP_GETINFO_ALL_FLAGS,
            tid,
            ctypes.byref(count),
            nodes,
            ctypes.byref(cycle),
        ):
            return None
        chain = tuple(_node(nodes[i]) for i in range(1, min(count.value, _WCT_MAX_NODE_COUNT)))
    if not any(n.kind not in ("unknown", "thread") for n in chain):
        return None
    return WaitChain(nodes=chain, cycle=bool(cycle.value))


# -- minidump -----------------------------------------------------------------

# MINIDUMP_TYPE flags.
_MINIDUMP_WITH_DATA_SEGS = 0x1
_MINIDUMP_WITH_FULL_MEMORY = 0x2
_MINIDUMP_WITH_HANDLE_DATA = 0x4
_MINIDUMP_WITH_UNLOADED_MODULES = 0x20
_MINIDUMP_WITH_INDIRECTLY_REFERENCED_MEMORY = 0x40
_MINIDUMP_WITH_PROCESS_THREAD_DATA = 0x100
_MINIDUMP_WITH_PRIVATE_READ_WRITE_MEMORY = 0x200
_MINIDUMP_WITH_FULL_MEMORY_INFO = 0x800
_MINIDUMP_WITH_THREAD_INFO = 0x1000

# PssCaptureSnapshot flags: clone the address space, capture handles and
# threads with their contexts, and do it in a breakaway clone process.
_PSS_FLAGS = (
    0x1  # PSS_CAPTURE_VA_CLONE
    | 0x4  # PSS_CAPTURE_HANDLES
    | 0x8  # PSS_CAPTURE_HANDLE_NAME_INFORMATION
    | 0x10  # PSS_CAPTURE_HANDLE_BASIC_INFORMATION
    | 0x20  # PSS_CAPTURE_HANDLE_TYPE_SPECIFIC_INFORMATION
    | 0x40  # PSS_CAPTURE_HANDLE_TRACE
    | 0x80  # PSS_CAPTURE_THREADS
    | 0x100  # PSS_CAPTURE_THREAD_CONTEXT
    | 0x200  # PSS_CAPTURE_THREAD_CONTEXT_EXTENDED
    | 0x04000000  # PSS_CREATE_BREAKAWAY_OPTIONAL
    | 0x08000000  # PSS_CREATE_BREAKAWAY
    | 0x20000000  # PSS_CREATE_USE_VM_ALLOCATIONS
    | 0x80000000  # PSS_CREATE_RELEASE_SECTION
)
_IS_PROCESS_SNAPSHOT_CALLBACK = 16
_S_FALSE = 1


class _MinidumpCallbackInput(ctypes.Structure):
    # dbghelp packs its minidump structures on 4 bytes.
    _pack_ = 4
    _fields_ = (
        ("ProcessId", wintypes.ULONG),
        ("ProcessHandle", wintypes.HANDLE),
        ("CallbackType", wintypes.ULONG),
    )


class _MinidumpCallbackInformation(ctypes.Structure):
    _pack_ = 4
    _fields_ = (("CallbackRoutine", ctypes.c_void_p), ("CallbackParam", ctypes.c_void_p))


def _context_all() -> int:
    """``CONTEXT_ALL`` for the machine's architecture."""
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return 0x0040001F
    if machine in ("x86", "i386", "i686"):
        return 0x0001003F
    return 0x0010001F


def write_minidump(pid: int, path: str, *, full_memory: bool = False) -> int:
    """Write a minidump of ``pid`` to ``path`` for WinDbg or Visual Studio, return its size.

    The kernel clones the process (``PssCaptureSnapshot``) and the dump is
    written from the clone, so the target is paused only for as long as
    the clone takes, not for the whole write. Without ``full_memory`` the
    dump holds the private read-write memory (the Python heap among it),
    thread stacks and contexts, handles and modules; with it every page.
    Raises OSError with Windows' reason on failure.
    """
    if sys.platform != "win32":
        raise OSError("minidumps are a Windows feature")
    api = _get_api()
    write = api.MiniDumpWriteDump
    dump_type = (
        _MINIDUMP_WITH_DATA_SEGS
        | _MINIDUMP_WITH_HANDLE_DATA
        | _MINIDUMP_WITH_UNLOADED_MODULES
        | _MINIDUMP_WITH_INDIRECTLY_REFERENCED_MEMORY
        | _MINIDUMP_WITH_PROCESS_THREAD_DATA
        | _MINIDUMP_WITH_FULL_MEMORY_INFO
        | _MINIDUMP_WITH_THREAD_INFO
    )
    dump_type |= (
        _MINIDUMP_WITH_FULL_MEMORY if full_memory else _MINIDUMP_WITH_PRIVATE_READ_WRITE_MEMORY
    )

    prototype = ctypes.WINFUNCTYPE(
        wintypes.BOOL, ctypes.c_void_p, ctypes.POINTER(_MinidumpCallbackInput), ctypes.c_void_p
    )

    @prototype
    def callback(param: Any, info: Any, output: Any) -> int:
        # Tell dbghelp that the handle passed in is a snapshot, not a process.
        if info and info.contents.CallbackType == _IS_PROCESS_SNAPSHOT_CALLBACK and output:
            ctypes.c_long.from_address(output).value = _S_FALSE
        return True

    with _open_process(pid, _PROCESS_ALL_ACCESS) as process:
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        snapshot = wintypes.HANDLE()
        error = api.PssCaptureSnapshot(
            process.value, _PSS_FLAGS, _context_all(), ctypes.byref(snapshot)
        )
        if error:
            raise ctypes.WinError(error)
        try:
            with open(path, "wb") as f:
                import msvcrt

                file_handle = msvcrt.get_osfhandle(f.fileno())
                info = _MinidumpCallbackInformation(ctypes.cast(callback, ctypes.c_void_p), None)
                if not write(snapshot, pid, file_handle, dump_type, None, None, ctypes.byref(info)):
                    raise ctypes.WinError(ctypes.get_last_error())
        finally:
            api.PssFreeSnapshot(api.GetCurrentProcess(), snapshot)
    return os.path.getsize(path)


__all__ = [
    "THREAD_STATES",
    "WAIT_REASONS",
    "HandleTable",
    "JobHandles",
    "SystemThreads",
    "WinThread",
    "handle_table",
    "in_job",
    "object_type_names",
    "priority",
    "short_object_name",
    "system_commit",
    "thread_name",
    "wait_chain",
    "write_minidump",
]
