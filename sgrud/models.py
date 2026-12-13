"""Plain data model for a snapshot of a remote Python process.

Everything here is a frozen dataclass so snapshots can be compared, cached,
serialized with :func:`dataclasses.asdict` and consumed by any front end
(CLI, TUI, tests) without touching ``_remote_debugging`` or psutil.
"""

from __future__ import annotations

import dataclasses
import enum
import types
import typing
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any


class ThreadStatus(enum.IntFlag):
    """Bit flags reported by ``_remote_debugging`` for each thread."""

    NONE = 0
    HAS_GIL = 1 << 0
    ON_CPU = 1 << 1
    UNKNOWN = 1 << 2
    GIL_REQUESTED = 1 << 3
    HAS_EXCEPTION = 1 << 4
    MAIN_THREAD = 1 << 5

    def describe(self) -> str:
        """Short human readable label such as ``"gil,cpu"``."""
        parts = []
        if self & ThreadStatus.MAIN_THREAD:
            parts.append("main")
        if self & ThreadStatus.HAS_GIL:
            parts.append("gil")
        elif self & ThreadStatus.GIL_REQUESTED:
            parts.append("wait-gil")
        if self & ThreadStatus.ON_CPU:
            parts.append("cpu")
        if self & ThreadStatus.HAS_EXCEPTION:
            parts.append("exc")
        if self & ThreadStatus.UNKNOWN:
            parts.append("?")
        return ",".join(parts) or "idle"


@dataclass(frozen=True, slots=True)
class Frame:
    """One Python stack frame, or a synthetic ``<native>`` / ``<GC>`` marker."""

    funcname: str
    filename: str
    lineno: int | None = None
    end_lineno: int | None = None
    col_offset: int | None = None
    end_col_offset: int | None = None

    @property
    def synthetic(self) -> bool:
        return self.lineno is None

    def format(self) -> str:
        if self.synthetic:
            return self.funcname
        return f"{self.funcname} ({self.filename}:{self.lineno})"


def leaf_frame(frames: Sequence[Frame]) -> Frame | None:
    """The innermost frame with a line, past ``<native>`` and ``<GC>`` markers."""
    return next((f for f in frames if not f.synthetic), None)


@dataclass(frozen=True, slots=True)
class Thread:
    """An OS thread that belongs to the target interpreter."""

    tid: int
    name: str
    interpreter_id: int
    status: ThreadStatus
    #: Scheduler state spelled like psutil does it (running, sleeping,
    #: disk-sleep, ...). Only Linux reports it per thread; "" elsewhere.
    state: str
    user_time: float
    system_time: float
    #: CPU usage since the previous snapshot in percent of one core.
    #: ``None`` for the first snapshot of a monitor.
    cpu_percent: float | None
    #: Leaf frame first.
    frames: tuple[Frame, ...] = ()
    #: The system call the thread is blocked in (Linux), ``None`` when it
    #: is running, not in one, or the platform does not say.
    syscall: Syscall | None = None
    #: Why the kernel has the thread waiting (Windows' ``KWAIT_REASON``):
    #: ``UserRequest`` for a wait on a handle, ``DelayExecution`` for
    #: ``Sleep``, ``WrQueue`` for an I/O completion port, ... "" when it is
    #: not waiting or the platform does not say.
    wait_reason: str = ""
    #: Seconds the thread has spent runnable but waiting for a CPU, from
    #: ``/proc/<pid>/task/<tid>/schedstat``. ``None`` where the kernel does
    #: not keep scheduler statistics or the platform is not Linux.
    sched_wait: float | None = None
    #: Share of wall time since the previous snapshot the thread spent
    #: runnable but waiting for a CPU, in percent, ``None`` for the first
    #: snapshot or without :attr:`sched_wait`. Next to :attr:`cpu_percent`
    #: this tells a thread that is idle from one that is starved.
    sched_wait_percent: float | None = None
    #: Times the scheduler put the thread on a CPU, -1 when unknown. Every
    #: one of them follows a context switch. Linux reads it from the same
    #: file; Windows counts the thread's context switches.
    timeslices: int = -1
    #: Timeslices per second since the previous snapshot, ``None`` for the
    #: first snapshot or without :attr:`timeslices`.
    timeslice_rate: float | None = None
    #: What the waiting thread waits for and who holds it, as Windows'
    #: Wait Chain Traversal follows it. ``None`` where the thread does not
    #: wait on anything it can follow, or on other platforms.
    wait_chain: WaitChain | None = None

    @property
    def is_main(self) -> bool:
        return bool(self.status & ThreadStatus.MAIN_THREAD)

    @property
    def kernel_wait(self) -> str:
        """What the kernel has the thread blocked in: the system call or the wait reason."""
        if self.syscall is not None:
            return self.syscall.describe()
        return self.wait_reason

    @property
    def leaf(self) -> Frame | None:
        """The innermost frame with a line, see :func:`leaf_frame`."""
        return leaf_frame(self.frames)


@dataclass(frozen=True, slots=True)
class Syscall:
    """A system call a thread is blocked in, from ``/proc/<pid>/task/<tid>/syscall``.

    Only the facts the kernel reports: the call and its arguments. ``fd``
    is the descriptor the call operates on for the calls that take one
    (read, write, recv, poll on one descriptor, flock, ...), -1 otherwise.
    ``target`` names what the descriptor is, resolved from the fd table
    (``pipe:[1234]``, a path, ``socket:[5678]``), "" when unknown.
    """

    name: str
    number: int
    args: tuple[int, ...] = ()
    fd: int = -1
    target: str = ""

    def describe(self) -> str:
        """``read(fd 12 pipe:[48453])`` or just ``futex``."""
        if self.fd < 0:
            return self.name
        what = f"fd {self.fd}"
        if self.target:
            what += f" {self.target}"
        return f"{self.name}({what})"


@dataclass(frozen=True, slots=True)
class WaitNode:
    """One step of a :class:`WaitChain`: an object waited on, or a thread that owns one."""

    #: ``critical-section``, ``mutex``, ``alpc``, ``com``, ``send-message``,
    #: ``thread-wait``, ``process-wait``, ``socket-io``, ``smb-io``,
    #: ``com-activation``, ``unknown``, or ``thread`` for an owner.
    kind: str
    #: ``owned``, ``not-owned``, ``abandoned`` for an object; ``blocked``,
    #: ``running``, ``pid-only`` for a thread; ``no-access``, ``error``,
    #: ``unknown`` when Windows could not tell.
    status: str
    #: The object's name, "" for an unnamed one or a thread.
    name: str = ""
    #: The owning thread and its process, 0 for an object.
    pid: int = 0
    tid: int = 0

    def describe(self) -> str:
        if self.kind == "thread":
            return f"thread {self.tid} of pid {self.pid} ({self.status})"
        name = f" {self.name!r}" if self.name else ""
        return f"{self.kind}{name} ({self.status})"


@dataclass(frozen=True, slots=True)
class WaitChain:
    """What a thread waits for, from Windows' Wait Chain Traversal.

    ``nodes`` alternate between an object and the thread that owns it,
    starting with the object the thread itself waits on, and can lead
    into other processes. ``cycle`` is Windows' verdict that the chain
    loops back on itself: a deadlock.
    """

    nodes: tuple[WaitNode, ...]
    cycle: bool = False

    def describe(self) -> str:
        text = " -> ".join(n.describe() for n in self.nodes)
        return text + (" -> (cycle)" if self.cycle else "")

    @property
    def owners(self) -> tuple[WaitNode, ...]:
        """The thread nodes: who holds what the thread waits for, and so on."""
        return tuple(n for n in self.nodes if n.kind == "thread")


@dataclass(frozen=True, slots=True)
class Awaiter:
    """A task waiting on another task, with the frames of the awaiting coroutine."""

    task_id: int
    frames: tuple[Frame, ...] = ()


@dataclass(frozen=True, slots=True)
class Task:
    """An asyncio task discovered in the target process."""

    id: int
    name: str
    thread_id: int
    #: Coroutine call stack, leaf first.
    frames: tuple[Frame, ...] = ()
    awaited_by: tuple[Awaiter, ...] = ()

    @property
    def parent_ids(self) -> tuple[int, ...]:
        return tuple(a.task_id for a in self.awaited_by)


@dataclass(frozen=True, slots=True)
class GCCollection:
    """One garbage collection of a generation.

    ``collected``, ``uncollectable`` and ``candidates`` are -1 and
    ``duration`` is ``None`` when the previous collection of the generation
    was never observed, since the target only keeps cumulative counters.
    """

    generation: int
    interpreter_id: int
    #: Ordinal of the collection within its generation, 1 for the first.
    index: int
    #: Raw ``time.perf_counter_ns()`` readings on the target's clock.
    started_at: int
    stopped_at: int
    #: Seconds the collection took, ``None`` when unknown.
    duration: float | None
    collected: int
    uncollectable: int
    candidates: int
    #: Objects tracked by the GC when the collection started.
    heap_size: int
    #: Seconds between the end of the collection and the snapshot, ``None``
    #: when the snapshot's clock reading was not given.
    age: float | None = None

    @property
    def survivors(self) -> int:
        """Candidates that survived the collection, -1 when unknown."""
        if self.candidates < 0 or self.collected < 0:
            return -1
        return self.candidates - self.collected


@dataclass(frozen=True, slots=True)
class GCGeneration:
    """One generation of one interpreter's garbage collector.

    Every interpreter of the process, sub-interpreters included, has a
    collector of its own, so a snapshot holds the generations of each
    interpreter that has collected, see :attr:`interpreter_id`.
    """

    generation: int
    collections: int
    collected: int
    uncollectable: int
    total_duration: float
    #: Objects tracked by the GC when the last collection started.
    heap_size: int
    #: Collections per second since the previous snapshot, ``None`` for the
    #: first snapshot of a monitor.
    rate: float | None = None
    #: Fraction of wall time the target spent in collections of this
    #: generation since the previous snapshot, ``None`` for the first.
    time_share: float | None = None
    #: Most recent first. A monitor accumulates this across snapshots, so
    #: it can reach back further than the target's own history ring.
    history: tuple[GCCollection, ...] = ()
    #: The interpreter whose collector this is, 0 for the main interpreter.
    interpreter_id: int = 0

    @property
    def mean_duration(self) -> float:
        return self.total_duration / self.collections if self.collections else 0.0


@dataclass(frozen=True, slots=True)
class Memory:
    """Process memory figures in bytes.

    Fields the platform does not report are 0. Linux reports everything.
    macOS has ``rss``, ``vms`` and ``uss``. Windows has those plus ``peak_rss``
    and ``data`` (private bytes), and its ``vms`` is the commit charge,
    which can be smaller than ``rss``.
    """

    rss: int
    vms: int
    #: Peak RSS.
    peak_rss: int
    swap: int
    data: int
    shared: int
    #: Unique set size: pages no other process maps. What the process
    #: would give back if it exited.
    uss: int = 0
    #: Proportional set size: rss with shared pages split between sharers.
    pss: int = 0
    #: Parts of rss: anonymous memory (the allocators), file mappings
    #: (the interpreter binary, extension modules) and shared memory.
    anon: int = 0
    file: int = 0
    shmem: int = 0
    #: The brk heap, where glibc malloc puts small blocks. Python objects
    #: over 512 bytes and raw allocations land here.
    brk: int = 0
    #: Anonymous private mappings outside the brk heap and the main stack:
    #: pymalloc arenas, large mallocs and thread stacks.
    anon_mapped: int = 0
    #: Anonymous memory backed by transparent huge pages.
    huge: int = 0
    #: Peak virtual size.
    peak_vms: int = 0


@dataclass(frozen=True, slots=True)
class MemoryLimits:
    """Ceilings the kernel enforces on this process alone, as opposed to
    its cgroup's, see :class:`Cgroup`. 0 where there is none or the
    platform does not say. Linux only.
    """

    #: ``RLIMIT_AS``, the address space ceiling.
    address_space: int = 0
    #: The kernel's OOM killer score, -1 when unknown.
    oom_score: int = -1


@dataclass(frozen=True, slots=True)
class Pressure:
    """Pressure stall information for one resource, from a cgroup v2 ``*.pressure`` file.

    ``some`` is the share of wall time in which at least one task of the
    cgroup was stalled waiting for the resource, ``full`` the share in
    which all of its non-idle tasks were. The averages are percentages
    over the last 10, 60 and 300 seconds as the kernel keeps them, the
    totals cumulative stall seconds. ``full`` is ``None`` where the file
    has no such line (``cpu.pressure`` before Linux 5.13).
    """

    some_avg10: float
    some_avg60: float
    some_avg300: float
    some_total: float
    full_avg10: float | None = None
    full_avg60: float | None = None
    full_avg300: float | None = None
    full_total: float | None = None


@dataclass(frozen=True, slots=True)
class Cgroup:
    """The control group the process runs in, as the kernel reports it.

    Linux only. The memory figures come from either cgroup version, the
    CPU, event and pid figures need cgroup v2. Every figure is for the
    whole cgroup, not just this process. 0 where there is no limit or
    the kernel does not say.
    """

    #: The cgroup's path below the hierarchy root, "" when unknown. "/"
    #: is the root cgroup, which has no limits of its own.
    path: str = ""
    #: The memory limit, throttle threshold and current usage in bytes,
    #: from ``memory.max``, ``memory.high`` and ``memory.current``. This
    #: is the limit a container runs under.
    memory_limit: int = 0
    memory_high: int = 0
    memory_usage: int = 0
    #: The CPU quota from ``cpu.max`` in cores, 0.0 when unlimited.
    cpu_quota: float = 0.0
    #: Counters from ``cpu.stat``: enforcement periods so far, periods in
    #: which the group was throttled and, in seconds, the time its run
    #: queues spent throttled, summed over CPUs so it can outrun wall time.
    periods: int = 0
    throttled: int = 0
    throttled_time: float = 0.0
    #: The share of enforcement periods since the previous snapshot in
    #: which the group was throttled, ``None`` for the first snapshot or
    #: when no period elapsed, which is the case without a quota.
    throttled_percent: float | None = None
    #: Counters from ``memory.events``: processes the OOM killer took,
    #: times usage hit the limit and reclaim ran, times it went past the
    #: high threshold. -1 when the file is not visible.
    oom_kills: int = -1
    limit_hits: int = -1
    high_hits: int = -1
    #: ``pids.max`` and ``pids.current``. Threads count as pids, so this
    #: is the ceiling ``threading.Thread.start`` runs into.
    pids_max: int = 0
    pids_current: int = 0
    #: Pressure stall information from ``cpu.pressure``,
    #: ``memory.pressure`` and ``io.pressure`` (cgroup v2), ``None`` where
    #: the kernel does not provide it. CPU ``some`` pressure is the share
    #: of time tasks were runnable but had no CPU to run on, which is what
    #: a container starved by its quota or its neighbours shows.
    cpu_pressure: Pressure | None = None
    memory_pressure: Pressure | None = None
    io_pressure: Pressure | None = None

    @property
    def memory_percent(self) -> float | None:
        if self.memory_limit <= 0:
            return None
        return 100.0 * self.memory_usage / self.memory_limit


@dataclass(frozen=True, slots=True)
class Job:
    """The job object the process runs in, Windows' counterpart of a cgroup.

    Windows puts processes in jobs to limit and account for them as a
    group: containers, CI runners, IDEs and terminals do. Memory limits
    are on committed memory (private bytes), not on the working set. 0
    where there is no such limit. ``in_job`` alone is set when Windows
    says the process is in a job sgrud cannot open, see
    :class:`sgrud.winapi.JobHandles`.
    """

    in_job: bool = False
    #: The job's limit on the committed memory of all its processes, its
    #: current and peak usage.
    memory_limit: int = 0
    memory_usage: int = 0
    peak_memory: int = 0
    #: The limit on each process's own committed memory.
    process_memory_limit: int = 0
    #: A CPU rate cap in cores, 0.0 without one, or a relative weight
    #: (1 to 9) when the job is scheduled by weight instead.
    cpu_rate: float = 0.0
    cpu_weight: int = 0
    #: Whether the cap is hard (threads wait when it is used up) rather
    #: than applied only under contention.
    cpu_hard_cap: bool = False
    #: Processes in the job now, and the limit on them.
    active_processes: int = 0
    process_limit: int = 0
    #: How many jobs the process was found in; the figures are those of
    #: the one with the tightest memory limit.
    nested: int = 0

    @property
    def memory_percent(self) -> float | None:
        if self.memory_limit <= 0:
            return None
        return 100.0 * self.memory_usage / self.memory_limit


@dataclass(frozen=True, slots=True)
class Commit:
    """The system's commit charge (Windows).

    Windows backs every committed page with RAM or the page file, so it
    refuses allocations once the charge reaches the limit, whatever the
    free physical memory, which is how memory runs out there.
    """

    total: int
    limit: int
    physical: int = 0

    @property
    def percent(self) -> float | None:
        return 100.0 * self.total / self.limit if self.limit > 0 else None


@dataclass(frozen=True, slots=True)
class Priority:
    """How the scheduler treats the process (Windows)."""

    #: ``idle``, ``below-normal``, ``normal``, ``above-normal``, ``high``
    #: or ``realtime``, "" when unknown.
    priority_class: str = ""
    #: The process has asked for, or been put in, efficiency mode
    #: (EcoQoS): Windows runs it on efficient cores at a low clock. The
    #: throttling Windows applies on its own to background processes is
    #: not visible from outside.
    efficiency_mode: bool = False
    #: Whether the process (or Task Manager) took control of its power
    #: throttling rather than leaving it to Windows.
    throttling_controlled: bool = False
    #: Memory priority 1 (lowest) to 5 (normal), -1 when unknown. Pages of
    #: low priority processes leave the working set first.
    memory_priority: int = -1
    #: ``very-low``, ``low``, ``normal``, ``high``, "" when unknown.
    io_priority: str = ""


@dataclass(frozen=True, slots=True)
class IOCounters:
    """The process's I/O since it started, from psutil's ``io_counters()``.

    What counts differs by platform. Linux counts the bytes that reached
    the storage layer (page cache hits and pipes do not count) and the
    ``read``/``write`` style system calls of any kind. Windows counts the
    bytes and operations of every read and write, files, pipes and
    sockets alike. macOS reports none of it.
    """

    read_bytes: int
    write_bytes: int
    #: Read and write calls.
    read_count: int
    write_count: int
    #: Per-second rates since the previous snapshot, ``None`` for the first.
    read_rate: float | None = None
    write_rate: float | None = None
    read_count_rate: float | None = None
    write_count_rate: float | None = None


@dataclass(frozen=True, slots=True)
class Process:
    pid: int
    exe: str
    cmdline: tuple[str, ...]
    state: str
    num_threads: int
    memory: Memory
    user_time: float
    system_time: float
    #: Seconds since the process started.
    uptime: float
    #: CPU usage since the previous snapshot in percent of one core.
    cpu_percent: float | None
    #: Page faults since the process started. Major faults (those that
    #: had to read from disk) are counted in both figures. Windows reports
    #: no major faults separately.
    page_faults: int = 0
    major_faults: int = 0
    #: Faults per second since the previous snapshot, ``None`` for the
    #: first snapshot. Minor faults are the allocators touching new pages,
    #: so this moves before rss does.
    fault_rate: float | None = None
    major_fault_rate: float | None = None
    limits: MemoryLimits = MemoryLimits()
    cgroup: Cgroup = Cgroup()
    #: How many CPUs the scheduler may run the process on, its affinity
    #: mask, which a cpuset or ``taskset`` narrows. This is what
    #: ``os.process_cpu_count()`` reports inside the target. 0 where the
    #: platform does not say.
    cpus_allowed: int = 0
    #: Bytes and calls read and written, ``None`` where the platform does
    #: not report them (macOS) or denies them.
    io: IOCounters | None = None
    #: Context switches of all threads since the process started, -1 where
    #: unknown. Windows and macOS count them for the whole process. Linux
    #: keeps them per thread, and this is the sum of the threads'
    #: :attr:`Thread.timeslices`, so threads that exited no longer count.
    #: No platform splits the whole process's switches cheaply into
    #: voluntary (blocking) and involuntary (preempted) ones; on Linux
    #: :attr:`sched_wait_percent` is the better sign of preemption.
    ctx_switches: int = -1
    #: Switches per second since the previous snapshot, ``None`` for the
    #: first. On Linux summed over the threads seen in both snapshots.
    ctx_switch_rate: float | None = None
    #: The job object it runs in (Windows), ``None`` outside a job or on
    #: other platforms.
    job: Job | None = None
    #: The system's commit charge (Windows), ``None`` elsewhere.
    commit: Commit | None = None
    #: Priority class, efficiency mode, memory and I/O priority (Windows),
    #: ``None`` elsewhere.
    priority: Priority | None = None
    #: Seconds the threads seen in this snapshot spent runnable but waiting
    #: for a CPU, summed over them (Linux, see :attr:`Thread.sched_wait`).
    #: ``None`` where unknown.
    sched_wait: float | None = None
    #: Runnable-but-waiting time since the previous snapshot in percent of
    #: wall time, summed over the threads seen in both, so like
    #: :attr:`cpu_percent` it can exceed 100 with several threads.
    #: ``None`` for the first snapshot or where unknown.
    sched_wait_percent: float | None = None


@dataclass(frozen=True, slots=True)
class ChildProcess:
    """A descendant of the target: a worker of a pool, a subprocess, a shell."""

    pid: int
    parent_pid: int
    #: The executable's base name.
    name: str
    cmdline: tuple[str, ...]
    #: Whether it is a CPython interpreter sgrud could attach to. False
    #: also when its memory cannot be read.
    python: bool
    state: str
    rss: int
    num_threads: int
    user_time: float
    system_time: float
    #: Seconds since the child started.
    uptime: float
    #: CPU usage since the previous snapshot in percent of one core,
    #: ``None`` the first time the child is seen.
    cpu_percent: float | None = None


@dataclass(frozen=True, slots=True)
class OpenFile:
    """One entry of the target's descriptor table."""

    fd: int
    #: One of ``pipe``, ``socket``, ``shm``, ``file``, ``anon``, ``other``.
    #: ``shm`` is POSIX shared memory under ``/dev/shm``, ``anon`` an
    #: anonymous inode (eventfd, epoll, timerfd, signalfd).
    kind: str
    #: What the descriptor refers to: a path, ``pipe:[inode]``,
    #: ``socket:[inode]``, ``anon_inode:[eventfd]``.
    target: str
    #: ``r``, ``w`` or ``rw``. "" where the platform does not say.
    mode: str = ""
    #: The pipe or socket inode, 0 for anything else.
    inode: int = 0
    #: Pids of the target's parent and descendants that have the same
    #: pipe or socket open, for a pipe the ones holding the other end
    #: included. Only Linux resolves this.
    shared_with: tuple[int, ...] = ()
    #: For a socket, its addresses as psutil reports them: ``tcp``,
    #: ``udp`` or ``unix`` plus local address, remote address and state.
    family: str = ""
    local: str = ""
    remote: str = ""
    status: str = ""


@dataclass(frozen=True, slots=True)
class FileLock:
    """A file lock the target holds or is waiting for, from ``/proc/locks``. Linux only."""

    #: ``flock``, ``posix`` (fcntl record lock) or ``ofd`` (open file description lock).
    kind: str
    #: ``read`` or ``write``.
    mode: str
    #: The locked file as the target has it open, "" when it does not
    #: (a lock inherited across exec, say) so only the inode is known.
    path: str
    #: ``major:minor:inode`` as the kernel spells it.
    inode: str
    #: Byte range, ``end`` -1 for the end of file.
    start: int = 0
    end: int = -1
    #: True when the target is blocked waiting for this lock, in which
    #: case ``holder`` is the pid holding it. Otherwise the target holds
    #: it and ``holder`` is the target itself, or -1 for an OFD lock which
    #: the kernel does not attribute to a pid.
    waiting: bool = False
    holder: int = -1


@dataclass(frozen=True, slots=True)
class SharedMapping:
    """A shared memory object mapped by the target, from ``/proc/<pid>/maps``. Linux only.

    ``multiprocessing.shared_memory`` segments are ``/dev/shm/psm_*``
    and ``multiprocessing`` locks, semaphores and queues each map one
    ``/dev/shm/sem.*`` page that is unlinked right after creation.
    """

    path: str
    size: int
    #: ``shm`` for shared memory, ``sem`` for a POSIX semaphore.
    kind: str
    deleted: bool = False


@dataclass(frozen=True, slots=True)
class IPC:
    """What the target has open and shares with other processes."""

    #: Descriptors in use and the soft ``RLIMIT_NOFILE`` (0 when unknown).
    #: Windows counts handles instead.
    num_fds: int
    max_fds: int = 0
    #: The descriptor table, ordered by fd. On Linux every descriptor up
    #: to :data:`sgrud.ipc.MAX_FILES` is listed; elsewhere psutil supplies
    #: regular files and sockets only.
    files: tuple[OpenFile, ...] = ()
    locks: tuple[FileLock, ...] = ()
    mappings: tuple[SharedMapping, ...] = ()
    #: True where :attr:`files` can only ever hold regular files and
    #: sockets (macOS and Windows), so :attr:`num_fds` does not bound it.
    partial: bool = False
    #: Handles by object type (``File``, ``Event``, ``Section``, ...),
    #: most numerous first (Windows). Refreshed less often than the rest,
    #: see :data:`sgrud.osproc.windows.HANDLE_TABLE_INTERVAL`.
    handle_types: dict[str, int] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        """Whether descriptors were cut off the end of :attr:`files`."""
        return not self.partial and 0 < len(self.files) < self.num_fds

    def counts(self) -> dict[str, int]:
        """Descriptors per kind, in the order the kinds are worth reading."""
        out: dict[str, int] = {}
        for f in self.files:
            out[f.kind] = out.get(f.kind, 0) + 1
        order = ("pipe", "socket", "shm", "file", "anon", "other")
        return {k: out[k] for k in order if k in out}

    def file(self, fd: int) -> OpenFile | None:
        for f in self.files:
            if f.fd == fd:
                return f
        return None

    def same_object(self, fd: int) -> tuple[OpenFile, ...]:
        """Other descriptors of the target that refer to the same pipe or socket.

        For a pipe that is the process's own copy of the other end, or a
        duplicate of the same end.
        """
        f = self.file(fd)
        if f is None or not f.inode:
            return ()
        return tuple(o for o in self.files if o.inode == f.inode and o.fd != fd)

    @property
    def semaphores(self) -> int:
        return sum(m.kind == "sem" for m in self.mappings)


@dataclass(frozen=True, slots=True)
class Sections:
    """Which optional parts of a snapshot are read, and shown.

    ``flags()`` are the keyword arguments of :meth:`sgrud.Monitor.snapshot`
    and :func:`sgrud.format.format_snapshot`.
    """

    stacks: bool = True
    tasks: bool = True
    gc: bool = True
    children: bool = True
    ipc: bool = True

    def flags(self) -> dict[str, bool]:
        return {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}


#: Every section, the default.
ALL_SECTIONS = Sections()


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A consistent-as-practical picture of the target at one instant."""

    timestamp: float
    process: Process
    threads: tuple[Thread, ...] = ()
    tasks: tuple[Task, ...] = ()
    #: The generations of every interpreter's collector, ordered by
    #: interpreter, then generation. The main interpreter's three come
    #: first and are always there when GC was collected, so ``gc[0]`` is
    #: its young generation.
    gc: tuple[GCGeneration, ...] = ()
    #: Every descendant of the target, parents before children.
    children: tuple[ChildProcess, ...] = ()
    #: Open descriptors, locks and shared memory, ``None`` when not collected.
    ipc: IPC | None = None
    #: Sections that could not be collected, mapped to the error text.
    errors: dict[str, str] = field(default_factory=dict)

    def thread(self, tid: int) -> Thread | None:
        for t in self.threads:
            if t.tid == tid:
                return t
        return None

    def task(self, task_id: int) -> Task | None:
        for t in self.tasks:
            if t.id == task_id:
                return t
        return None

    @property
    def collecting(self) -> tuple[Thread, ...]:
        """Threads that are inside a garbage collection right now."""
        return tuple(
            t for t in self.threads if any(f.synthetic and f.funcname == "<GC>" for f in t.frames)
        )

    @property
    def gc_time_share(self) -> float | None:
        """Fraction of wall time spent in the GC since the previous snapshot.

        Summed over generations and interpreters. Sub-interpreters with a
        GIL of their own collect in parallel with the main interpreter, so
        like a CPU percentage the sum can exceed 1. See
        :meth:`gc_generations` for one interpreter's figures.
        """
        shares = [g.time_share for g in self.gc if g.time_share is not None]
        return sum(shares) if shares else None

    @property
    def gc_rate(self) -> float | None:
        """Collections per second since the previous snapshot, all generations and interpreters."""
        rates = [g.rate for g in self.gc if g.rate is not None]
        return sum(rates) if rates else None

    @property
    def gc_interpreters(self) -> tuple[int, ...]:
        """The ids of the interpreters :attr:`gc` has generations for, main first."""
        return tuple(sorted({g.interpreter_id for g in self.gc}))

    def gc_generations(self, interpreter_id: int = 0) -> tuple[GCGeneration, ...]:
        """The generations of one interpreter's collector, youngest first."""
        return tuple(g for g in self.gc if g.interpreter_id == interpreter_id)

    def task_children(self) -> dict[int | None, list[Task]]:
        """Map parent task id (``None`` for roots) to its child tasks."""
        known = {t.id for t in self.tasks}
        children: dict[int | None, list[Task]] = {}
        for t in self.tasks:
            parents = [p for p in t.parent_ids if p in known] or [None]
            for p in parents:
                children.setdefault(p, []).append(t)
        return children

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Snapshot:
        """Rebuild a snapshot from :meth:`to_dict` output, after a JSON round trip.

        Lists become tuples again and the nested dataclasses and
        :class:`ThreadStatus` flags are restored. Fields missing from
        ``data`` take their defaults, so a snapshot recorded by an older
        sgrud loads, and keys this version does not know are ignored, so
        one recorded by a newer sgrud does too. A required field that is
        missing or a value of the wrong shape raises :class:`ValueError`.
        """
        try:
            return _from_value(cls, data)
        except (KeyError, TypeError, AttributeError) as e:
            raise ValueError(f"not a snapshot: {type(e).__name__}: {e}") from e


_HINTS: dict[type, dict[str, Any]] = {}


def _from_value(tp: Any, value: Any) -> Any:
    """Convert a JSON value back into the type ``tp`` names, see :meth:`Snapshot.from_dict`."""
    origin = typing.get_origin(tp)
    if origin is types.UnionType or origin is typing.Union:
        options = [a for a in typing.get_args(tp) if a is not type(None)]
        if value is None:
            if len(options) < len(typing.get_args(tp)):
                return None
            raise TypeError(f"{tp} is not optional")
        # Every union in the model is ``X | None``.
        return _from_value(options[0], value)
    if origin is tuple:
        args = typing.get_args(tp)
        if not isinstance(value, (list, tuple)):
            raise TypeError(f"expected a list for {tp}, got {type(value).__name__}")
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_from_value(args[0], v) for v in value)
        if len(args) != len(value):
            raise TypeError(f"expected {len(args)} items for {tp}, got {len(value)}")
        return tuple(_from_value(a, v) for a, v in zip(args, value, strict=True))
    if origin is dict:
        key_type, value_type = typing.get_args(tp)
        if not isinstance(value, dict):
            raise TypeError(f"expected an object for {tp}, got {type(value).__name__}")
        return {_from_value(key_type, k): _from_value(value_type, v) for k, v in value.items()}
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            raise TypeError(f"expected an object for {tp.__name__}, got {type(value).__name__}")
        hints = _HINTS.get(tp)
        if hints is None:
            hints = _HINTS[tp] = typing.get_type_hints(tp)
        kwargs = {
            f.name: _from_value(hints[f.name], value[f.name])
            for f in dataclasses.fields(tp)
            if f.init and f.name in value
        }
        return tp(**kwargs)
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return tp(value)
    if tp is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"expected a number, got {type(value).__name__}")
        return float(value)
    if tp is int or tp is str or tp is bool:
        if not isinstance(value, tp) or (tp is int and isinstance(value, bool)):
            raise TypeError(f"expected {tp.__name__}, got {type(value).__name__}")
        return value
    return value
