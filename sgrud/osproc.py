"""Process statistics from the operating system.

psutil supplies the process level figures (memory, CPU times, command line,
executable, state) on Linux, macOS and Windows. Per-thread data goes past
what psutil exposes, so it is platform specific:

- Linux: one read of ``/proc/<pid>/task/<tid>/stat`` gives CPU times, the
  scheduler state and the thread name, and one of ``schedstat`` next to
  it the time the thread waited for a CPU. ``/proc/<pid>/status``,
  ``smaps_rollup``, ``maps`` and ``stat`` add the memory breakdown and
  page faults, and the cgroup files add the container's memory limit,
  CPU quota and throttling, OOM kills, pid limit and pressure stall
  figures. ``smaps_rollup`` walks the target's page tables under its
  memory map lock, which is not free for a process of many gigabytes, so
  it and ``maps`` are refreshed at a bounded duty cycle, see
  :data:`MEMORY_DETAIL_INTERVAL`. The other reads cost well under a
  millisecond together.
- Windows: one ``NtQuerySystemInformation`` call lists every thread with
  its CPU times, scheduler state, wait reason and context switches, and
  ``GetThreadDescription`` adds the name. Waiting threads are followed
  with Wait Chain Traversal. The job object, the system's commit charge,
  the priority and the handle table come from :mod:`sgrud.winapi`.
- macOS: psutil numbers threads by index rather than by the id that
  ``_remote_debugging`` reports, so the threads are read through the
  target's Mach task port instead, see :mod:`sgrud.macproc`. That needs
  root, like reading the target's memory does; without it there are no
  per-thread figures and the thread list comes from the interpreter.

All functions raise :class:`ProcessLookupError` when the process has gone
away so callers can translate that into :class:`sgrud.errors.ProcessExited`.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import psutil

from .errors import NotSupported
from .models import (
    IPC,
    Cgroup,
    Commit,
    IOCounters,
    Job,
    Memory,
    MemoryLimits,
    Pressure,
    Priority,
    WaitChain,
)

LINUX = sys.platform.startswith("linux")
MACOS = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"

#: Whether :meth:`ProcessStats.threads` returns anything on this platform.
#: On macOS that takes root, which reading the target's memory needs anyway.
HAS_THREAD_STATS = not MACOS or (hasattr(os, "geteuid") and os.geteuid() == 0)

_CLK_TCK = os.sysconf("SC_CLK_TCK") if LINUX else 100

#: Thread states that count as on a CPU: running, or runnable and about to
#: be. Linux reports both as ``running``; Windows tells them apart.
RUNNABLE_STATES = frozenset({"running", "ready", "standby", "deferred-ready"})


def wait_reason_name(reason: int) -> str:
    """The name of a Windows ``KWAIT_REASON``, ``wait N`` for one sgrud does not know."""
    from .winapi import WAIT_REASONS

    return WAIT_REASONS.get(reason, f"wait {reason}")


# Linux scheduler state letters, spelled the way psutil spells process states.
_LINUX_STATES = {
    "R": psutil.STATUS_RUNNING,
    "S": psutil.STATUS_SLEEPING,
    "D": psutil.STATUS_DISK_SLEEP,
    "T": psutil.STATUS_STOPPED,
    "t": psutil.STATUS_TRACING_STOP,
    "Z": psutil.STATUS_ZOMBIE,
    "X": psutil.STATUS_DEAD,
    "x": psutil.STATUS_DEAD,
    "K": "wake-kill",
    "W": psutil.STATUS_WAKING,
    "P": psutil.STATUS_PARKED,
    "I": psutil.STATUS_IDLE,
}


def ensure_supported() -> None:
    if not (LINUX or MACOS or WINDOWS):
        raise NotSupported(f"sgrud supports Linux, macOS and Windows, not {sys.platform}")


#: How often the unique set size is refreshed on macOS and Windows, where
#: psutil walks every page of the working set to compute it.
USS_INTERVAL = 1.0
#: How often the socket addresses of the ipc section are refreshed. psutil
#: parses the system wide ``/proc/net`` tables for them, a few milliseconds.
CONNECTIONS_INTERVAL = 1.0
#: The shortest time between two reads of the Linux memory details,
#: ``smaps_rollup`` and ``maps``. Snapshots in between reuse the figures
#: (USS, PSS, huge pages, the brk heap, anonymous mappings and the shared
#: memory of the ipc section). ``smaps_rollup`` walks every page table
#: entry of the target while holding its memory map lock, which stalls the
#: target's own ``mmap`` and page faults for that long.
MEMORY_DETAIL_INTERVAL = 1.0
#: The interval also stretches to this many times what the last read
#: took, so the time the target's memory map is locked for stays below
#: one fiftieth of wall time however large the target grows.
MEMORY_DETAIL_COST_FACTOR = 50.0


def memory_detail_interval(cost: float) -> float:
    """Seconds to reuse the memory details whose last read took ``cost`` seconds."""
    return max(MEMORY_DETAIL_INTERVAL, MEMORY_DETAIL_COST_FACTOR * cost)


#: How often the Windows handle table is counted by type and its named
#: file mappings resolved, stretched like the memory details to
#: :data:`MEMORY_DETAIL_COST_FACTOR` times what the last read took.
HANDLE_TABLE_INTERVAL = 5.0
#: How often the commit charge and priority are reread on Windows.
WINDOWS_PROCESS_INTERVAL = 1.0
#: How often a process Windows says is in a job is searched again for its
#: job handles while none was found.
JOB_SEARCH_INTERVAL = 60.0
#: A waiting thread's wait chain is reused while its context switch count
#: stands still, for at most this long.
WAIT_CHAIN_INTERVAL = 5.0
#: A traversal costs 5 to 40 milliseconds per thread, and opening the
#: session a few hundred once, so they run in a background thread that
#: spends at most this share of wall time on them. Snapshots use the
#: latest chains it found.
WAIT_CHAIN_DUTY = 0.1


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
class _MemoryDetail:
    """The expensive Linux memory figures, with when they were read and what it took."""

    #: ``Pss``, ``Private_Clean``, ``Private_Dirty`` and ``AnonHugePages``
    #: from ``smaps_rollup`` in bytes, 0 on kernels without the file.
    rollup: dict[str, int]
    #: The text of ``/proc/<pid>/maps``, shared with the ipc section.
    maps: str
    #: :func:`_linux_maps` of ``maps``.
    brk: int
    anon_mapped: int
    #: ``time.monotonic()`` of the read and the seconds it took.
    read_at: float
    cost: float


def pid_exists(pid: int) -> bool:
    return psutil.pid_exists(pid)


def _optional(fn: Callable[[], Any], default: Any) -> Any:
    """Call ``fn`` and swallow the failures that leave the process alive."""
    try:
        return fn()
    except psutil.AccessDenied, psutil.ZombieProcess:
        return default


def _allowed(fn: Callable[[], Any], default: Any) -> Any:
    """Call ``fn``, ``default`` when the OS denies it. A zombie still counts as gone."""
    try:
        return fn()
    except psutil.ZombieProcess:
        raise
    except psutil.AccessDenied:
        return default


# Stand-ins for the psutil tuples when the OS denies them, with every
# field any platform reads.
_NO_CPU = SimpleNamespace(user=0.0, system=0.0)
_NO_MEMORY = SimpleNamespace(
    rss=0, vms=0, data=0, shared=0, peak_wset=0, private=0, num_page_faults=0, pfaults=0, pageins=0
)


class ProcessStats:
    """A handle on one process that is cheap to query repeatedly."""

    def __init__(self, pid: int):
        self.pid = pid
        try:
            self._proc = psutil.Process(pid)
            #: Epoch seconds at which the process started.
            self.start_time: float = self._proc.create_time()
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(pid) from e
        self._uss: tuple[float, int] = (float("-inf"), 0)
        self._connections: tuple[float, list[Any]] = (float("-inf"), [])
        self._cgroup: _CgroupFiles | None = _linux_cgroup_files(pid) if LINUX else None
        self._detail: _MemoryDetail | None = None
        self._windows: _WindowsState | None = _WindowsState() if WINDOWS else None

    def close(self) -> None:
        """Release what is held open between snapshots (Windows job handles)."""
        if self._windows is not None:
            self._windows.close()

    def is_running(self) -> bool:
        """Whether the process exists and its pid has not been recycled."""
        return self._proc.is_running()

    def parent_pid(self) -> int:
        try:
            return self._proc.ppid()
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        except psutil.Error:
            return 0

    def ipc(self, related: Iterable[int] = ()) -> IPC:
        """Open descriptors, locks and shared memory, see :func:`sgrud.ipc.read_ipc`.

        Socket addresses are refreshed at most every :data:`CONNECTIONS_INTERVAL`.
        On Linux the shared memory mappings come from the ``maps`` text the
        memory figures were computed from, so it is read once for both and
        is as old as they are, see :data:`MEMORY_DETAIL_INTERVAL`.
        """
        from .ipc import connections, read_ipc

        def cached(proc: psutil.Process) -> list[Any]:
            now = time.monotonic()
            stamp, value = self._connections
            if now - stamp >= CONNECTIONS_INTERVAL:
                value = connections(proc)
                self._connections = (now, value)
            return value

        maps = self._memory_detail(refresh=False).maps if LINUX else None
        info = read_ipc(self._proc, related, cached, maps=maps)
        if self._windows is not None:
            table = self._windows.handle_table(self.pid)
            if table is not None:
                info = replace(info, handle_types=table.types, mappings=table.sections)
        return info

    def _memory_detail(self, *, refresh: bool = True) -> _MemoryDetail:
        """``smaps_rollup`` and ``maps``, reread only once they are due.

        They are due :func:`memory_detail_interval` after the last read.
        Without ``refresh`` whatever was read last is returned, and only a
        first read is made, so a snapshot reads ``maps`` at most once.
        """
        now = time.monotonic()
        detail = self._detail
        if detail is not None and (
            not refresh or now - detail.read_at < memory_detail_interval(detail.cost)
        ):
            return detail
        started = time.perf_counter()
        try:
            rollup = _read(f"/proc/{self.pid}/smaps_rollup")
        except ProcessLookupError:
            if not os.path.exists(f"/proc/{self.pid}"):
                raise
            rollup = ""  # kernels before 4.14
        maps = _read(f"/proc/{self.pid}/maps")
        cost = time.perf_counter() - started
        brk, anon_mapped = _linux_maps(maps)
        self._detail = _MemoryDetail(
            rollup=_kib_fields(rollup, ("Pss", "Private_Clean", "Private_Dirty", "AnonHugePages")),
            maps=maps,
            brk=brk,
            anon_mapped=anon_mapped,
            read_at=now,
            cost=cost,
        )
        return self._detail

    def process(self) -> ProcessStat:
        p = self._proc
        try:
            with p.oneshot():
                state = p.status()
                if state == psutil.STATUS_ZOMBIE:
                    raise ProcessLookupError(self.pid)
                # Another user's process on macOS denies these, which
                # leaves the figures at zero rather than the snapshot failing.
                cpu = _allowed(p.cpu_times, _NO_CPU)
                mem = _allowed(p.memory_info, _NO_MEMORY)
                num_threads = _allowed(p.num_threads, 0)
                exe = _optional(p.exe, "")
                cmdline = tuple(_optional(p.cmdline, ()))
                io = _io_counters(p)
                ctx_switches = -1
                if not LINUX:
                    # Linux's figure is the main thread's alone, see ThreadStat.
                    switches = _allowed(p.num_ctx_switches, None)
                    if switches is not None:
                        ctx_switches = switches.voluntary + switches.involuntary
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        cgroup, cpus_allowed = Cgroup(), 0
        job = commit = priority = None
        if LINUX:
            status = _read(f"/proc/{self.pid}/status")
            detail = self._memory_detail()
            memory = _linux_memory(mem, status, detail.rollup, detail.brk, detail.anon_mapped)
            faults, major = _linux_faults(_read(f"/proc/{self.pid}/stat"))
            limits = _linux_limits(self.pid, self._proc)
            cgroup = _linux_cgroup(self._cgroup)
            cpus_allowed = _cpus_allowed(status)
        elif WINDOWS:
            memory = Memory(
                rss=mem.rss,
                vms=mem.vms,
                peak_rss=mem.peak_wset,
                swap=0,
                data=mem.private,
                shared=0,
                uss=self._uss_cached(),
            )
            faults, major, limits = mem.num_page_faults, 0, MemoryLimits()
            assert self._windows is not None
            job, commit, priority = self._windows.process(self.pid, self._proc)
        else:
            memory = Memory(
                rss=mem.rss,
                vms=mem.vms,
                peak_rss=0,
                swap=0,
                data=0,
                shared=0,
                uss=self._uss_cached(),
            )
            faults, major, limits = mem.pfaults, mem.pageins, MemoryLimits()
        return ProcessStat(
            exe=exe,
            cmdline=cmdline,
            state=state,
            utime=cpu.user,
            stime=cpu.system,
            num_threads=num_threads,
            memory=memory,
            page_faults=faults,
            major_faults=major,
            limits=limits,
            cgroup=cgroup,
            cpus_allowed=cpus_allowed,
            io=io,
            ctx_switches=ctx_switches,
            job=job,
            commit=commit,
            priority=priority,
        )

    def _uss_cached(self) -> int:
        """The unique set size, refreshed at most every :data:`USS_INTERVAL`."""
        now = time.monotonic()
        stamp, value = self._uss
        if now - stamp >= USS_INTERVAL:
            try:
                value = self._proc.memory_full_info().uss
            except psutil.NoSuchProcess as e:
                raise ProcessLookupError(self.pid) from e
            except psutil.Error, OSError:
                value = 0
            self._uss = (now, value)
        return value

    def children(self) -> list[ChildStat]:
        """Every live descendant, parents before children. Zombies are left out."""
        try:
            procs = self._proc.children(recursive=True)
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        out: list[ChildStat] = []
        for p in procs:
            try:
                with p.oneshot():
                    state = p.status()
                    if state == psutil.STATUS_ZOMBIE:
                        continue
                    cpu = p.cpu_times()
                    out.append(
                        ChildStat(
                            pid=p.pid,
                            ppid=p.ppid(),
                            name=_optional(p.name, ""),
                            cmdline=tuple(_optional(p.cmdline, ())),
                            state=state,
                            rss=p.memory_info().rss,
                            num_threads=_optional(p.num_threads, 0),
                            utime=cpu.user,
                            stime=cpu.system,
                            start_time=p.create_time(),
                        )
                    )
            except psutil.NoSuchProcess, psutil.ZombieProcess:
                continue
            except psutil.AccessDenied:
                # A setuid child, say. Still worth listing, under its own
                # parent when the OS tells, since the list is recursive.
                try:
                    ppid = p.ppid()
                except psutil.Error:
                    ppid = self.pid
                out.append(ChildStat(p.pid, ppid, "", (), "", 0, 0, 0.0, 0.0, 0.0))
        return out

    def threads(self, *, syscalls: bool = True) -> dict[int, ThreadStat]:
        """OS threads keyed by the id ``_remote_debugging`` uses for them.

        Empty where the platform cannot provide matching ids (macOS).
        ``syscalls`` asks for the system call each sleeping thread is in,
        which Linux reports when the target's memory is readable.
        """
        if LINUX:
            return _linux_threads(self.pid, syscalls)
        if MACOS:
            from .macproc import mach_threads

            return mach_threads(self.pid) if HAS_THREAD_STATS else {}
        if self._windows is not None:
            threads = self._windows.threads(self.pid, chains=syscalls)
            if threads is not None:
                return threads
        try:
            raw = self._proc.threads()
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        except psutil.AccessDenied:
            return {}
        return {
            t.id: ThreadStat(t.id, _windows_thread_name(t.id), "", t.user_time, t.system_time)
            for t in raw
        }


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
    name = os.path.basename(_optional(proc.exe, "")).lower()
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


# -- Linux -------------------------------------------------------------


def _read(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError) as e:
        raise ProcessLookupError(path) from e


def _kib_fields(text: str, wanted: tuple[str, ...]) -> dict[str, int]:
    """Values in bytes of the ``Key:  123 kB`` lines named in ``wanted``."""
    out = dict.fromkeys(wanted, 0)
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if sep and key in out:
            out[key] = int(rest.split()[0]) * 1024
    return out


def _linux_memory(
    mem: Any, status_text: str, rollup: dict[str, int], brk: int, anon_mapped: int
) -> Memory:
    """The memory figures from /proc, on top of psutil's statm figures.

    ``status_text`` is the content of ``/proc/<pid>/status``, which the
    caller reads once for this and :func:`_cpus_allowed`. ``rollup`` holds
    the ``smaps_rollup`` fields in bytes and ``brk`` and ``anon_mapped``
    come from :func:`_linux_maps`, which the caller refreshes less often.
    """
    status = _kib_fields(
        status_text, ("VmHWM", "VmSwap", "VmPeak", "RssAnon", "RssFile", "RssShmem")
    )
    return Memory(
        rss=mem.rss,
        vms=mem.vms,
        peak_rss=status["VmHWM"],
        swap=status["VmSwap"],
        data=mem.data,
        shared=mem.shared,
        uss=rollup.get("Private_Clean", 0) + rollup.get("Private_Dirty", 0),
        pss=rollup.get("Pss", 0),
        anon=status["RssAnon"],
        file=status["RssFile"],
        shmem=status["RssShmem"],
        brk=brk,
        anon_mapped=anon_mapped,
        huge=rollup.get("AnonHugePages", 0),
        peak_vms=status["VmPeak"],
    )


def _linux_maps(text: str) -> tuple[int, int]:
    """(brk heap size, other anonymous private writable mappings) from /proc/<pid>/maps."""
    brk = anon = 0
    for line in text.splitlines():
        fields = line.split(None, 5)
        if len(fields) < 5:
            continue
        perms = fields[1]
        path = fields[5].strip() if len(fields) > 5 else ""
        if path == "[heap]":
            lo, _, hi = fields[0].partition("-")
            brk += int(hi, 16) - int(lo, 16)
        elif not path.startswith("/") and path != "[stack]" and "rw" in perms and "p" in perms:
            # inode 0 marks anonymous memory. Named pseudo mappings other
            # than the stack ([anon:...] names, [vvar]) are anonymous too.
            if fields[4] == "0":
                lo, _, hi = fields[0].partition("-")
                anon += int(hi, 16) - int(lo, 16)
    return brk, anon


def _linux_faults(stat: str) -> tuple[int, int]:
    """(minor + major, major) page faults from /proc/<pid>/stat."""
    fields = stat[stat.rindex(")") + 2 :].split()
    # fields[0] is field 3 (state); minflt is field 10, majflt field 12.
    minor, major = int(fields[7]), int(fields[9])
    return minor + major, major


@dataclass(frozen=True, slots=True)
class _CgroupFiles:
    """Where the process's cgroup keeps its files, resolved once per process."""

    #: The cgroup's path as ``/proc/<pid>/cgroup`` spells it.
    path: str
    #: The memory limit, throttle threshold and usage files, "" for a
    #: file the hierarchy version does not have.
    limit: str
    high: str
    usage: str
    #: The cgroup's directory on a v2 hierarchy, where the cpu, memory
    #: event and pid files live. "" on v1, which keeps them elsewhere.
    v2: str = ""


def _linux_cgroup_files(pid: int) -> _CgroupFiles | None:
    """The files of the process's cgroup, if any.

    Handles cgroup v2 (one ``0::/path`` line) and v1 (a line naming the
    ``memory`` controller). A process rarely moves between cgroups, so
    this is resolved once. Returns None when the cgroup's directory is
    not visible, which is the case for a container watched from outside
    its cgroup namespace. The root cgroup has no limit files, so reading
    them yields 0 like an unlimited cgroup.
    """
    try:
        text = _read(f"/proc/{pid}/cgroup")
    except ProcessLookupError:
        return None
    for line in text.splitlines():
        _, _, rest = line.partition(":")
        controllers, _, path = rest.partition(":")
        if controllers == "":
            base = "/sys/fs/cgroup" + path.rstrip("/")
            files = _CgroupFiles(
                path, f"{base}/memory.max", f"{base}/memory.high", f"{base}/memory.current", base
            )
        elif "memory" in controllers.split(","):
            base = "/sys/fs/cgroup/memory" + path.rstrip("/")
            files = _CgroupFiles(
                path, f"{base}/memory.limit_in_bytes", "", f"{base}/memory.usage_in_bytes"
            )
        else:
            continue
        # cgroup.controllers exists in every v2 cgroup, the root included,
        # and tells a v2 mount from the unified hierarchy of a hybrid
        # layout that has no controllers of its own.
        marker = f"{base}/cgroup.controllers" if files.v2 else base
        if os.path.exists(marker):
            return files
    return None


def _cgroup_text(path: str) -> str:
    """A cgroup file's content, "" where it does not exist or cannot be read."""
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _cgroup_counters(text: str) -> dict[str, int]:
    """The ``key value`` lines of a cgroup stat file."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if value.strip().isdigit():
            out[key] = int(value)
    return out


def _cpu_quota(text: str) -> float:
    """Cores from a ``cpu.max`` line, ``$QUOTA $PERIOD`` or ``max $PERIOD``."""
    quota, _, period = text.strip().partition(" ")
    if not quota.isdigit() or not period.isdigit() or int(period) == 0:
        return 0.0
    return int(quota) / int(period)


def _pids_max(text: str) -> int:
    text = text.strip()
    return int(text) if text.isdigit() else 0


def _linux_cgroup(files: _CgroupFiles | None) -> Cgroup:
    """The cgroup's memory limit and usage, CPU quota, throttling, memory events and pids.

    Only cgroup v2 keeps the figures past the memory limit in the
    cgroup's own directory. Missing files, a controller not enabled for
    this cgroup say, leave the figures at their unknown values.
    """
    if files is None:
        return Cgroup()
    memory = Cgroup(
        path=files.path,
        memory_limit=_cgroup_bytes(files.limit),
        memory_high=_cgroup_bytes(files.high),
        memory_usage=_cgroup_bytes(files.usage),
    )
    if not files.v2:
        return memory
    base = files.v2
    cpu = _cgroup_counters(_cgroup_text(f"{base}/cpu.stat"))
    events = _cgroup_counters(_cgroup_text(f"{base}/memory.events"))
    return replace(
        memory,
        cpu_quota=_cpu_quota(_cgroup_text(f"{base}/cpu.max")),
        periods=cpu.get("nr_periods", 0),
        throttled=cpu.get("nr_throttled", 0),
        throttled_time=cpu.get("throttled_usec", 0) / 1e6,
        oom_kills=events.get("oom_kill", -1),
        limit_hits=events.get("max", -1),
        high_hits=events.get("high", -1),
        pids_max=_pids_max(_cgroup_text(f"{base}/pids.max")),
        pids_current=_pids_max(_cgroup_text(f"{base}/pids.current")),
        cpu_pressure=parse_pressure(_cgroup_text(f"{base}/cpu.pressure")),
        memory_pressure=parse_pressure(_cgroup_text(f"{base}/memory.pressure")),
        io_pressure=parse_pressure(_cgroup_text(f"{base}/io.pressure")),
    )


def parse_pressure(text: str) -> Pressure | None:
    """The text of a PSI file such as ``cpu.pressure``.

    That is a ``some avg10=1.23 avg60=0.50 avg300=0.10 total=123456``
    line and, on most kernels, a ``full`` line of the same shape, with
    ``total`` in microseconds. Returns None for an empty text, which is
    what a kernel without PSI (or booted with ``psi=0``) leaves.
    """
    lines: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        values: dict[str, float] = {}
        for item in rest.split():
            key, _, value = item.partition("=")
            try:
                values[key] = float(value)
            except ValueError:
                continue
        if kind in ("some", "full") and {"avg10", "avg60", "avg300", "total"} <= set(values):
            lines[kind] = values
    some = lines.get("some")
    if some is None:
        return None
    full = lines.get("full")
    return Pressure(
        some_avg10=some["avg10"],
        some_avg60=some["avg60"],
        some_avg300=some["avg300"],
        some_total=some["total"] / 1e6,
        full_avg10=full["avg10"] if full else None,
        full_avg60=full["avg60"] if full else None,
        full_avg300=full["avg300"] if full else None,
        full_total=full["total"] / 1e6 if full else None,
    )


def _cpu_list_size(text: str) -> int:
    """How many CPUs a list like ``0-3,8,10-11`` names."""
    count = 0
    for part in text.strip().split(","):
        low, _, high = part.partition("-")
        if not low.isdigit():
            continue
        count += int(high) - int(low) + 1 if high.isdigit() else 1
    return count


def _cpus_allowed(status_text: str) -> int:
    """The size of the affinity mask, from ``Cpus_allowed_list`` in ``/proc/<pid>/status``."""
    for line in status_text.splitlines():
        if line.startswith("Cpus_allowed_list:"):
            return _cpu_list_size(line.partition(":")[2])
    return 0


def _cgroup_bytes(path: str) -> int:
    """A cgroup byte figure, 0 when unset, unlimited or unreadable."""
    text = _cgroup_text(path).strip() if path else ""
    if not text or text == "max":
        return 0
    # cgroup v1 spells "unlimited" as PAGE_COUNTER_MAX, a number near 2**63.
    return _bounded(int(text))


def _linux_limits(pid: int, proc: psutil.Process) -> MemoryLimits:
    try:
        oom_score = int(_read(f"/proc/{pid}/oom_score").strip())
    except ProcessLookupError, ValueError:
        oom_score = -1
    return MemoryLimits(address_space=rlimit(proc, "RLIMIT_AS"), oom_score=oom_score)


def parse_schedstat(text: str) -> tuple[float, float, int] | None:
    """``/proc/<pid>/task/<tid>/schedstat``: (seconds on a CPU, seconds waiting, timeslices).

    The file is three numbers: nanoseconds run, nanoseconds spent runnable
    on a run queue without a CPU, and how many times the thread was put
    on a CPU. None for anything else.
    """
    fields = text.split()
    if len(fields) < 3 or not all(f.isdigit() for f in fields[:3]):
        return None
    return int(fields[0]) / 1e9, int(fields[1]) / 1e9, int(fields[2])


def _linux_threads(pid: int, syscalls: bool = True) -> dict[int, ThreadStat]:
    try:
        names = os.listdir(f"/proc/{pid}/task")
    except FileNotFoundError as e:
        raise ProcessLookupError(pid) from e
    out: dict[int, ThreadStat] = {}
    for name in names:
        if not name.isdigit():
            continue
        tid = int(name)
        try:
            raw = _read(f"/proc/{pid}/task/{tid}/stat")
        except ProcessLookupError:
            continue  # thread finished between listing and reading
        # comm may contain spaces and parens, so split around the last ')'.
        lparen = raw.index("(")
        rparen = raw.rindex(")")
        fields = raw[rparen + 2 :].split()
        # fields[0] is field 3 (state) of the documented layout.
        state = _LINUX_STATES.get(fields[0], fields[0])
        syscall = ""
        if state != "running" and syscalls:
            # Needs ptrace access like reading memory does. Denied reads
            # come back as PermissionError, so stop asking after the first.
            try:
                with open(f"/proc/{pid}/task/{tid}/syscall") as f:
                    syscall = f.read().strip()
            except PermissionError:
                syscalls = False
            except OSError:
                pass
        # The one other file read per thread. It is missing on kernels
        # built without CONFIG_SCHED_INFO, and the thread may be gone.
        try:
            with open(f"/proc/{pid}/task/{tid}/schedstat") as f:
                sched = parse_schedstat(f.read())
        except OSError:
            sched = None
        out[tid] = ThreadStat(
            tid=tid,
            name=raw[lparen + 1 : rparen],
            state=state,
            utime=int(fields[11]) / _CLK_TCK,
            stime=int(fields[12]) / _CLK_TCK,
            syscall=syscall,
            sched_wait=sched[1] if sched else None,
            timeslices=sched[2] if sched else -1,
        )
    return out


# -- Windows -----------------------------------------------------------


class _WaitChains:
    """Traverses wait chains in a background thread, so snapshots never wait for one.

    :meth:`get` returns what the last traversal of a thread found and
    queues a new one when that is stale: the thread has run since (its
    context switches moved) or :data:`WAIT_CHAIN_INTERVAL` passed. The
    worker sleeps between traversals to stay under :data:`WAIT_CHAIN_DUTY`.
    """

    def __init__(self, api: Any) -> None:
        import queue
        import threading

        self._api = api
        self._lock = threading.Lock()
        #: tid -> (context switches, monotonic time, chain) of the last traversal.
        self._done: dict[int, tuple[int, float, WaitChain | None]] = {}
        self._pending: set[int] = set()
        self._queue: queue.SimpleQueue[tuple[int, int] | None] = queue.SimpleQueue()
        self._worker = threading.Thread(target=self._run, name="sgrud-wait-chains", daemon=True)
        self._worker.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            tid, switches = item
            started = time.perf_counter()
            chain = _guarded(lambda tid=tid: self._api.wait_chain(tid))
            cost = time.perf_counter() - started
            with self._lock:
                self._pending.discard(tid)
                self._done[tid] = (switches, time.monotonic(), chain)
            time.sleep(cost * (1 / WAIT_CHAIN_DUTY - 1))

    def get(self, tid: int, switches: int, now: float) -> WaitChain | None:
        with self._lock:
            done = self._done.get(tid)
            stale = done is None or done[0] != switches or now - done[1] >= WAIT_CHAIN_INTERVAL
            if stale and tid not in self._pending:
                self._pending.add(tid)
                self._queue.put((tid, switches))
            return done[2] if done is not None else None

    def keep(self, tids: Iterable[int]) -> None:
        """Forget the threads not in ``tids``, which have exited."""
        alive = set(tids)
        with self._lock:
            for gone in set(self._done) - alive:
                del self._done[gone]

    def close(self) -> None:
        self._queue.put(None)


class _WindowsState:
    """What :class:`ProcessStats` keeps between snapshots on Windows, with its caches."""

    def __init__(self) -> None:
        from . import winapi

        self._api = winapi
        self._threads = winapi.SystemThreads()
        self._process: tuple[float, Commit | None, Priority | None] = (float("-inf"), None, None)
        self._jobs: winapi.JobHandles | None = None
        self._job_search = float("-inf")
        self._handles: tuple[float, float, winapi.HandleTable | None] = (float("-inf"), 0.0, None)
        self._chains: _WaitChains | None = None

    def close(self) -> None:
        if self._jobs is not None:
            self._jobs.close()
            self._jobs = None
        if self._chains is not None:
            self._chains.close()
            self._chains = None

    def process(
        self, pid: int, proc: psutil.Process
    ) -> tuple[Job | None, Commit | None, Priority | None]:
        now = time.monotonic()
        stamp, commit, priority = self._process
        if now - stamp >= WINDOWS_PROCESS_INTERVAL:
            commit = _guarded(self._api.system_commit)
            priority = _guarded(lambda: self._api.priority(pid))
            self._process = (now, commit, priority)
        return self._job(pid, proc, now), commit, priority

    def _job(self, pid: int, proc: psutil.Process, now: float) -> Job | None:
        jobs = self._jobs
        if jobs is None or (not jobs.handles and now - self._job_search >= JOB_SEARCH_INTERVAL):
            if _guarded(lambda: self._api.in_job(pid)) is not True:
                return None
            try:
                ancestors = [p.pid for p in proc.parents()]
            except psutil.Error:
                ancestors = []
            if jobs is not None:
                jobs.close()
            jobs = self._jobs = _guarded(lambda: self._api.JobHandles(pid, ancestors))
            self._job_search = now
            if jobs is None:
                return Job(in_job=True)
        return _guarded(jobs.query) or Job(in_job=True)

    def handle_table(self, pid: int) -> Any:
        now = time.monotonic()
        stamp, cost, table = self._handles
        if now - stamp >= max(HANDLE_TABLE_INTERVAL, MEMORY_DETAIL_COST_FACTOR * cost):
            started = time.perf_counter()
            table = _guarded(lambda: self._api.handle_table(pid))
            self._handles = (now, time.perf_counter() - started, table)
        return table

    def threads(self, pid: int, *, chains: bool) -> dict[int, ThreadStat] | None:
        try:
            raw = self._threads.threads(pid)
        except OSError:
            return None
        if raw is None:
            raise ProcessLookupError(pid)
        now = time.monotonic()
        if chains and self._chains is None:
            self._chains = _WaitChains(self._api)
        out: dict[int, ThreadStat] = {}
        for tid, t in raw.items():
            chain = None
            if self._chains is not None and chains and t.wait_reason in _CHAIN_WAIT_REASONS:
                chain = self._chains.get(tid, t.context_switches, now)
            out[tid] = ThreadStat(
                tid=tid,
                name=_windows_thread_name(tid),
                state=t.state,
                utime=t.user_time,
                stime=t.kernel_time,
                timeslices=t.context_switches,
                wait_reason=t.wait_reason,
                wait_chain=chain,
            )
        if self._chains is not None:
            self._chains.keep(out)
        return out


#: Wait reasons of a thread waiting on something Wait Chain Traversal may
#: name: a handle, an ALPC reply, a critical section or SRW lock. Sleeps,
#: I/O completion ports and suspended threads are left alone.
_CHAIN_WAIT_REASONS = frozenset({0, 6, 7, 13, 17, 21, 27, 28, 29, 34, 35, 37})


def _guarded(fn: Callable[[], Any]) -> Any:
    """``fn()``, None when the Windows API refuses."""
    try:
        return fn()
    except OSError, ValueError, AttributeError:
        return None


_kernel32: Any = None


def _windows_thread_name(tid: int) -> str:
    """The name set through ``SetThreadDescription``, which threading uses."""
    global _kernel32
    if sys.platform != "win32":
        # Spelled out so type checkers know ctypes.WinDLL exists below.
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        if _kernel32 is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            k32.OpenThread.restype = wintypes.HANDLE
            k32.GetThreadDescription.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.LPWSTR))
            k32.GetThreadDescription.restype = ctypes.c_long  # HRESULT
            k32.LocalFree.argtypes = (wintypes.HLOCAL,)
            k32.LocalFree.restype = wintypes.HLOCAL
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle.restype = wintypes.BOOL
            _kernel32 = k32
        k32 = _kernel32
        thread_query_limited_information = 0x0800
        handle = k32.OpenThread(thread_query_limited_information, False, tid)
        if not handle:
            return ""
        try:
            buf = wintypes.LPWSTR()
            if k32.GetThreadDescription(handle, ctypes.byref(buf)) < 0:
                return ""
            try:
                return buf.value or ""
            finally:
                k32.LocalFree(ctypes.cast(buf, ctypes.c_void_p))
        finally:
            k32.CloseHandle(handle)
    except OSError, AttributeError, ValueError:
        return ""
