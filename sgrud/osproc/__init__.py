"""Process statistics from the operating system.

:class:`ProcessStats` reads what psutil offers everywhere and hands the
rest to one backend per platform (:mod:`.linux`, :mod:`.windows`,
:mod:`.macos`), which share :mod:`.common`.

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
  the priority and the handle table come from :mod:`sgrud.winapi`,
  see :mod:`sgrud.osproc.windows`.
- macOS: psutil numbers threads by index rather than by the id that
  ``_remote_debugging`` reports, so the threads are read through the
  target's Mach task port instead, see :mod:`sgrud.osproc.macos`. That needs
  root, like reading the target's memory does; without it there are no
  per-thread figures and the thread list comes from the interpreter.

All functions raise :class:`ProcessLookupError` when the process has gone
away so callers can translate that into :class:`sgrud.errors.ProcessExited`.
"""

from __future__ import annotations

from .common import (
    CONNECTIONS_INTERVAL,
    HAS_THREAD_STATS,
    LINUX,
    MACOS,
    RUNNABLE_STATES,
    USS_INTERVAL,
    WINDOWS,
    Backend,
    Cached,
    ChildStat,
    ProcessExtra,
    ProcessStat,
    ThreadStat,
    can_read_memory,
    ensure_supported,
    exe,
    looks_like_python,
    pid_exists,
    ptrace_scope,
    rlimit,
    wait_reason_name,
)
from .stats import ProcessStats

__all__ = [
    "CONNECTIONS_INTERVAL",
    "HAS_THREAD_STATS",
    "LINUX",
    "MACOS",
    "RUNNABLE_STATES",
    "USS_INTERVAL",
    "WINDOWS",
    "Backend",
    "Cached",
    "ChildStat",
    "ProcessExtra",
    "ProcessStat",
    "ProcessStats",
    "ThreadStat",
    "can_read_memory",
    "ensure_supported",
    "exe",
    "looks_like_python",
    "pid_exists",
    "ptrace_scope",
    "rlimit",
    "wait_reason_name",
]
