"""Linux: ``/proc`` and the cgroup files, read without psutil where it falls short."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from typing import Any

import psutil

from ..models import Cgroup, Memory, MemoryLimits, Pressure
from .common import Backend, Cached, ProcessExtra, ThreadStat, _bounded, _read, rlimit

_CLK_TCK = os.sysconf("SC_CLK_TCK") if sys.platform.startswith("linux") else 100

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


@dataclass(frozen=True, slots=True)
class _MemoryDetail:
    """The expensive Linux memory figures, cached by :class:`LinuxBackend`."""

    #: ``Pss``, ``Private_Clean``, ``Private_Dirty`` and ``AnonHugePages``
    #: from ``smaps_rollup`` in bytes, 0 on kernels without the file.
    rollup: dict[str, int]
    #: The text of ``/proc/<pid>/maps``, shared with the ipc section.
    maps: str
    #: :func:`_linux_maps` of ``maps``.
    brk: int
    anon_mapped: int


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


class LinuxBackend(Backend):
    process_switches = False

    def __init__(self, pid: int, proc: psutil.Process) -> None:
        super().__init__(pid, proc)
        self._cgroup = _linux_cgroup_files(pid)
        self._detail: Cached[_MemoryDetail] = Cached(
            MEMORY_DETAIL_INTERVAL, cost_factor=MEMORY_DETAIL_COST_FACTOR
        )

    def memory_detail(self, *, refresh: bool = True) -> _MemoryDetail:
        """``smaps_rollup`` and ``maps``, reread only once they are due.

        They are due :func:`memory_detail_interval` after the last read.
        Without ``refresh`` whatever was read last is returned, and only a
        first read is made, so a snapshot reads ``maps`` at most once.
        """
        return self._detail.get(self._read_detail, refresh=refresh)

    def _read_detail(self) -> _MemoryDetail:
        try:
            rollup = _read(f"/proc/{self.pid}/smaps_rollup")
        except ProcessLookupError:
            if not os.path.exists(f"/proc/{self.pid}"):
                raise
            rollup = ""  # kernels before 4.14
        maps = _read(f"/proc/{self.pid}/maps")
        brk, anon_mapped = _linux_maps(maps)
        return _MemoryDetail(
            rollup=_kib_fields(rollup, ("Pss", "Private_Clean", "Private_Dirty", "AnonHugePages")),
            maps=maps,
            brk=brk,
            anon_mapped=anon_mapped,
        )

    def process(self, mem: Any) -> ProcessExtra:
        status = _read(f"/proc/{self.pid}/status")
        detail = self.memory_detail()
        faults, major = _linux_faults(_read(f"/proc/{self.pid}/stat"))
        return ProcessExtra(
            memory=_linux_memory(mem, status, detail.rollup, detail.brk, detail.anon_mapped),
            page_faults=faults,
            major_faults=major,
            limits=_linux_limits(self.pid, self.proc),
            cgroup=_linux_cgroup(self._cgroup),
            cpus_allowed=_cpus_allowed(status),
        )

    def threads(self, *, syscalls: bool) -> dict[int, ThreadStat]:
        return _linux_threads(self.pid, syscalls)

    def maps(self) -> str | None:
        return self.memory_detail(refresh=False).maps
