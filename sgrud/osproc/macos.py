"""Per-thread figures on macOS through the target's Mach task port.

psutil numbers a macOS process's threads by their index in the task,
while ``_remote_debugging`` names them by the 64-bit system-wide thread
id that ``pthread_threadid_np`` returns, which is what CPython stores as
``threading.get_native_id()``. The Mach calls below read that id
(``THREAD_IDENTIFIER_INFO``) next to the thread's name, CPU times and run
state (``THREAD_EXTENDED_INFO``), so the two can be matched.

``task_for_pid`` needs root, as reading the target's memory does. Without
it :func:`mach_threads` returns an empty dict and the snapshot falls back
to the interpreter's own thread list. One call costs two ``thread_info``
calls per thread, a few microseconds each.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any

from ..models import Memory
from .common import HAS_THREAD_STATS, ProcessExtra, PsutilBackend, ThreadStat

_KERN_SUCCESS = 0
_THREAD_IDENTIFIER_INFO = 4
_THREAD_EXTENDED_INFO = 5

#: ``pth_run_state``, spelled like the psutil states.
_RUN_STATES = {1: "running", 2: "stopped", 3: "sleeping", 4: "disk-sleep", 5: "dead"}


class _IdentifierInfo(ctypes.Structure):
    _fields_ = (
        ("thread_id", ctypes.c_uint64),
        ("thread_handle", ctypes.c_uint64),
        ("dispatch_qaddr", ctypes.c_uint64),
    )


class _ExtendedInfo(ctypes.Structure):
    _fields_ = (
        ("pth_user_time", ctypes.c_uint64),
        ("pth_system_time", ctypes.c_uint64),
        ("pth_cpu_usage", ctypes.c_int32),
        ("pth_policy", ctypes.c_int32),
        ("pth_run_state", ctypes.c_int32),
        ("pth_flags", ctypes.c_int32),
        ("pth_sleep_time", ctypes.c_int32),
        ("pth_curpri", ctypes.c_int32),
        ("pth_priority", ctypes.c_int32),
        ("pth_maxpriority", ctypes.c_int32),
        ("pth_name", ctypes.c_char * 64),
    )


_libc: Any = None


def _lib() -> Any:
    global _libc
    if _libc is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        port = ctypes.c_uint
        lib.task_for_pid.argtypes = (port, ctypes.c_int, ctypes.POINTER(port))
        lib.task_for_pid.restype = ctypes.c_int
        lib.task_threads.argtypes = (
            port,
            ctypes.POINTER(ctypes.POINTER(port)),
            ctypes.POINTER(ctypes.c_uint),
        )
        lib.task_threads.restype = ctypes.c_int
        lib.thread_info.argtypes = (
            port,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint),
        )
        lib.thread_info.restype = ctypes.c_int
        lib.mach_port_deallocate.argtypes = (port, port)
        lib.mach_port_deallocate.restype = ctypes.c_int
        lib.vm_deallocate.argtypes = (port, ctypes.c_size_t, ctypes.c_size_t)
        lib.vm_deallocate.restype = ctypes.c_int
        _libc = lib
    return _libc


def _info(lib: Any, thread: int, flavor: int, struct: Any) -> bool:
    count = ctypes.c_uint(ctypes.sizeof(struct) // 4)
    return lib.thread_info(thread, flavor, ctypes.byref(struct), ctypes.byref(count)) == 0


def mach_threads(pid: int) -> dict[int, ThreadStat]:
    """The target's threads keyed by their system-wide id, empty without access.

    Raises ProcessLookupError when the process is gone.
    """
    if sys.platform != "darwin":
        return {}
    try:
        lib = _lib()
        self_task = ctypes.c_uint.in_dll(lib, "mach_task_self_").value
    except OSError, ValueError, AttributeError:
        return {}
    task = ctypes.c_uint(0)
    if lib.task_for_pid(self_task, pid, ctypes.byref(task)) != _KERN_SUCCESS:
        # A pid that does not exist fails the same way as a denied one.
        import psutil

        if not psutil.pid_exists(pid):
            raise ProcessLookupError(pid)
        return {}
    out: dict[int, ThreadStat] = {}
    try:
        threads = ctypes.POINTER(ctypes.c_uint)()
        count = ctypes.c_uint(0)
        if lib.task_threads(task, ctypes.byref(threads), ctypes.byref(count)) != _KERN_SUCCESS:
            raise ProcessLookupError(pid)
        try:
            for i in range(count.value):
                thread = threads[i]
                ident = _IdentifierInfo()
                ext = _ExtendedInfo()
                if _info(lib, thread, _THREAD_IDENTIFIER_INFO, ident) and _info(
                    lib, thread, _THREAD_EXTENDED_INFO, ext
                ):
                    out[ident.thread_id] = ThreadStat(
                        tid=ident.thread_id,
                        name=ext.pth_name.decode("utf-8", "replace"),
                        state=_RUN_STATES.get(ext.pth_run_state, ""),
                        utime=ext.pth_user_time / 1e9,
                        stime=ext.pth_system_time / 1e9,
                    )
                lib.mach_port_deallocate(self_task, thread)
        finally:
            lib.vm_deallocate(
                self_task,
                ctypes.cast(threads, ctypes.c_void_p).value or 0,
                count.value * ctypes.sizeof(ctypes.c_uint),
            )
    finally:
        lib.mach_port_deallocate(self_task, task.value)
    return out


class MacBackend(PsutilBackend):
    def process(self, mem: Any) -> ProcessExtra:
        memory = Memory(
            rss=mem.rss, vms=mem.vms, peak_rss=0, swap=0, data=0, shared=0, uss=self.uss()
        )
        return ProcessExtra(memory=memory, page_faults=mem.pfaults, major_faults=mem.pageins)

    def threads(self, *, syscalls: bool) -> dict[int, ThreadStat]:
        return mach_threads(self.pid) if HAS_THREAD_STATS else {}
