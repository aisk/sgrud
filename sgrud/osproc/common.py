"""What every platform backend shares: the figures' types, the backend interface, a cache."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import psutil

from ..errors import NotSupported
from ..models import Cgroup, Commit, IOCounters, Job, Memory, MemoryLimits, Priority, WaitChain

LINUX = sys.platform.startswith("linux")
MACOS = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"

#: Whether :meth:`ProcessStats.threads` returns anything on this platform.
#: On macOS that takes root, which reading the target's memory needs anyway.
HAS_THREAD_STATS = not MACOS or (hasattr(os, "geteuid") and os.geteuid() == 0)

#: Thread states that count as on a CPU: running, or runnable and about to
#: be. Linux reports both as ``running``; Windows tells them apart.
RUNNABLE_STATES = frozenset({"running", "ready", "standby", "deferred-ready"})


def wait_reason_name(reason: int) -> str:
    """The name of a Windows ``KWAIT_REASON``, ``wait N`` for one sgrud does not know."""
    from ..winapi import WAIT_REASONS

    return WAIT_REASONS.get(reason, f"wait {reason}")


def ensure_supported() -> None:
    if not (LINUX or MACOS or WINDOWS):
        raise NotSupported(f"sgrud supports Linux, macOS and Windows, not {sys.platform}")


#: How often the unique set size is refreshed on macOS and Windows, where
#: psutil walks every page of the working set to compute it.
USS_INTERVAL = 1.0
#: How often the socket addresses of the ipc section are refreshed. psutil
#: parses the system wide ``/proc/net`` tables for them, a few milliseconds.
CONNECTIONS_INTERVAL = 1.0


@dataclass(frozen=True, slots=True)
class ProcessStat:
    exe: str
    cmdline: tuple[str, ...]
    state: str
    utime: float
    stime: float
    num_threads: int
    memory: Memory
    page_faults: int = 0
    major_faults: int = 0
    limits: MemoryLimits = MemoryLimits()
    cgroup: Cgroup = Cgroup()
    cpus_allowed: int = 0
    #: Cumulative counters, rates left to the caller. ``None`` where unknown.
    io: IOCounters | None = None
    #: Context switches of the whole process, -1 where unknown. Linux
    #: keeps them per thread only, see :attr:`ThreadStat.timeslices`.
    ctx_switches: int = -1
    #: Windows only, ``None`` elsewhere.
    job: Job | None = None
    commit: Commit | None = None
    priority: Priority | None = None


@dataclass(frozen=True, slots=True)
class ChildStat:
    pid: int
    ppid: int
    name: str
    cmdline: tuple[str, ...]
    state: str
    rss: int
    num_threads: int
    utime: float
    stime: float
    #: Epoch seconds at which the child started.
    start_time: float


@dataclass(frozen=True, slots=True)
class ThreadStat:
    tid: int
    name: str
    #: Scheduler state, "" when the platform does not report one.
    state: str
    utime: float
    stime: float
    #: The raw ``/proc/<pid>/task/<tid>/syscall`` line, "" where unreadable
    #: or unsupported. See :func:`sgrud.ipc.decode_syscall`.
    syscall: str = ""
    #: From ``/proc/<pid>/task/<tid>/schedstat`` (Linux): seconds spent
    #: runnable but waiting for a CPU, ``None`` where unknown, and times
    #: the thread was put on a CPU, -1 where unknown.
    sched_wait: float | None = None
    timeslices: int = -1
    #: Windows: the ``KWAIT_REASON`` of a waiting thread, -1 otherwise, and
    #: what Wait Chain Traversal found it waiting for.
    wait_reason: int = -1
    wait_chain: WaitChain | None = None


@dataclass(frozen=True, slots=True)
class ProcessExtra:
    """What a backend adds to a :class:`ProcessStat` beyond psutil's common figures."""

    memory: Memory
    page_faults: int
    major_faults: int
    limits: MemoryLimits = field(default_factory=MemoryLimits)
    cgroup: Cgroup = field(default_factory=Cgroup)
    cpus_allowed: int = 0
    job: Job | None = None
    commit: Commit | None = None
    priority: Priority | None = None


class Cached[T]:
    """A value reread only once it is due, ``interval`` seconds after the last read.

    With ``cost_factor`` the interval stretches to that many times what the
    last read took, which bounds the share of wall time spent reading.
    ``clock`` and ``timer`` are the time sources, replaceable in tests.
    """

    def __init__(
        self,
        interval: float,
        *,
        cost_factor: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        timer: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.interval = interval
        self.cost_factor = cost_factor
        self.clock = clock
        self.timer = timer
        self.read_at = float("-inf")
        #: Seconds the last read took.
        self.cost = 0.0
        self._value: T | None = None
        self._has = False

    def due(self) -> bool:
        return not self._has or self.clock() - self.read_at >= max(
            self.interval, self.cost_factor * self.cost
        )

    def get(self, read: Callable[[], T], *, refresh: bool = True) -> T:
        """The cached value, or ``read()`` when it is due. Without ``refresh`` only a first read."""
        if self._has and (not refresh or not self.due()):
            return cast(T, self._value)
        now = self.clock()
        started = self.timer()
        value = read()
        self.cost = self.timer() - started
        self.read_at = now
        self._value, self._has = value, True
        return value

    def peek(self) -> T | None:
        """The last value read, without reading."""
        return self._value


class Backend:
    """The platform specific part of :class:`sgrud.osproc.ProcessStats`."""

    #: Whether psutil's process-wide context switch count means what it says.
    #: Linux's is the main thread's alone, see :class:`ThreadStat`.
    process_switches = True

    def __init__(self, pid: int, proc: psutil.Process) -> None:
        self.pid = pid
        self.proc = proc

    def process(self, mem: Any) -> ProcessExtra:
        """The memory breakdown and what else the platform tells, from psutil's ``mem``."""
        raise NotImplementedError

    def threads(self, *, syscalls: bool) -> dict[int, ThreadStat]:
        """OS threads keyed by the id ``_remote_debugging`` uses, empty where there are none."""
        return {}

    def maps(self) -> str | None:
        """The text of the memory map for the ipc section's shared memory, where read anyway."""
        return None

    def ipc(self, info: Any) -> Any:
        """``info`` with what the platform adds to the ipc section."""
        return info

    def close(self) -> None:
        """Release what is held open between snapshots."""


class PsutilBackend(Backend):
    """A backend whose USS and fallback thread list come from psutil (macOS, Windows)."""

    def __init__(self, pid: int, proc: psutil.Process) -> None:
        super().__init__(pid, proc)
        self._uss: Cached[int] = Cached(USS_INTERVAL)

    def uss(self) -> int:
        """The unique set size, refreshed at most every :data:`USS_INTERVAL`."""
        return self._uss.get(self._read_uss)

    def _read_uss(self) -> int:
        try:
            return self.proc.memory_full_info().uss
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        except psutil.Error, OSError:
            return 0

    def psutil_threads(self, name: Callable[[int], str]) -> dict[int, ThreadStat]:
        try:
            raw = self.proc.threads()
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        except psutil.AccessDenied:
            return {}
        return {t.id: ThreadStat(t.id, name(t.id), "", t.user_time, t.system_time) for t in raw}


def pid_exists(pid: int) -> bool:
    return psutil.pid_exists(pid)


def optional(fn: Callable[[], Any], default: Any) -> Any:
    """Call ``fn`` and swallow the failures that leave the process alive."""
    try:
        return fn()
    except psutil.AccessDenied, psutil.ZombieProcess:
        return default


def allowed(fn: Callable[[], Any], default: Any) -> Any:
    """Call ``fn``, ``default`` when the OS denies it. A zombie still counts as gone."""
    try:
        return fn()
    except psutil.ZombieProcess:
        raise
    except psutil.AccessDenied:
        return default


def _io_counters(proc: psutil.Process) -> IOCounters | None:
    """The process's I/O counters, ``None`` where psutil has none (macOS) or is denied."""
    read = getattr(proc, "io_counters", None)
    if read is None:
        return None
    try:
        io = read()
    except psutil.NoSuchProcess:
        raise
    except psutil.Error, OSError, NotImplementedError:
        return None
    return IOCounters(
        read_bytes=io.read_bytes,
        write_bytes=io.write_bytes,
        read_count=io.read_count,
        write_count=io.write_count,
    )


def exe(pid: int) -> str:
    try:
        return psutil.Process(pid).exe()
    except psutil.NoSuchProcess as e:
        raise ProcessLookupError(pid) from e
    except psutil.AccessDenied:
        return ""


def looks_like_python(pid: int) -> bool:
    """Cheap guess from the executable name and mapped libraries.

    Used when the target's memory cannot be read, which is what the
    authoritative check in ``_remote_debugging`` needs.
    """
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return False
    name = os.path.basename(optional(proc.exe, "")).lower()
    if name.startswith("python"):
        return True
    memory_maps = getattr(proc, "memory_maps", None)  # psutil has none on macOS
    if memory_maps is None:
        return False
    try:
        for mapping in memory_maps():
            base = os.path.basename(mapping.path).lower()
            if "python" in base and any(ext in base for ext in (".so", ".dll", ".dylib")):
                return True
    except psutil.Error:
        pass
    return False


def can_read_memory(pid: int) -> bool | None:
    """Whether the target's memory is readable, or None when only attaching can tell.

    On Linux a denied ptrace (Yama ``ptrace_scope``, missing
    ``CAP_SYS_PTRACE``) does not surface as a PermissionError from
    ``_remote_debugging``, it just fails to find the interpreter, so probe
    ``/proc/<pid>/mem`` directly. macOS and Windows raise PermissionError
    from the attach itself.
    """
    if not LINUX:
        return None
    try:
        with open(f"/proc/{pid}/maps") as maps:
            first = maps.readline()
        if not first:
            # A zombie or a kernel thread has no mappings to try.
            return None
        start = int(first.split("-", 1)[0], 16)
        fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY)
        try:
            os.pread(fd, 1, start)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def ptrace_scope() -> int | None:
    """Linux Yama ``ptrace_scope`` setting, or None where it does not apply."""
    if not LINUX:
        return None
    try:
        return int(_read("/proc/sys/kernel/yama/ptrace_scope").strip())
    except OSError, ValueError:
        return None


def _bounded(value: int) -> int:
    """``value`` unless it spells "unlimited", which is 0 here.

    Both rlimits and cgroup v1 counters spell it as a number near 2**63,
    and psutil sometimes as -1.
    """
    return 0 if value < 0 or value >= 1 << 62 else value


def rlimit(proc: psutil.Process, name: str) -> int:
    """The soft limit ``name`` (``"RLIMIT_AS"``, say) of ``proc``.

    0 when unlimited, unreadable or on a platform without that limit.
    Raises ProcessLookupError when the process is gone.
    """
    which = getattr(psutil, name, None)
    if which is None:
        return 0
    try:
        soft, _ = proc.rlimit(which)
    except psutil.NoSuchProcess as e:
        raise ProcessLookupError(proc.pid) from e
    except psutil.Error, OSError:
        return 0
    return _bounded(soft)


def _read(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError) as e:
        raise ProcessLookupError(path) from e


def guarded(fn: Callable[[], Any]) -> Any:
    """``fn()``, None when the Windows API refuses."""
    try:
        return fn()
    except OSError, ValueError, AttributeError:
        return None
