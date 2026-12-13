"""The figures of a snapshot that ``watch`` conditions and the metrics endpoint name.

Each :class:`Metric` reads one number off a :class:`~sgrud.models.Snapshot`,
``None`` where the snapshot does not have it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .models import Snapshot, ThreadStatus

type Unit = Literal["bytes", "percent", "count", "rate", "bytes_rate", "seconds"]


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    unit: Unit
    help: str
    read: Callable[[Snapshot], float | None]


def _pressure(attr: str) -> Callable[[Snapshot], float | None]:
    def read(s: Snapshot) -> float | None:
        p = getattr(s.process.cgroup, attr)
        return None if p is None else p.some_avg10

    return read


def _gc_share(s: Snapshot) -> float | None:
    share = s.gc_time_share
    return None if share is None else 100.0 * share


def _fds_percent(s: Snapshot) -> float | None:
    if s.ipc is None or s.ipc.max_fds <= 0:
        return None
    return 100.0 * s.ipc.num_fds / s.ipc.max_fds


def _io(attr: str) -> Callable[[Snapshot], float | None]:
    def read(s: Snapshot) -> float | None:
        return None if s.process.io is None else getattr(s.process.io, attr)

    return read


def _memory_percent(s: Snapshot) -> float | None:
    """The cgroup's memory in percent of its limit, else the job object's."""
    pct = s.process.cgroup.memory_percent
    if pct is None and s.process.job is not None:
        pct = s.process.job.memory_percent
    return pct


def _nonzero(value: int) -> float | None:
    """A memory figure, None where the platform reports 0 for "not available"."""
    return float(value) if value else None


#: Every metric a condition can name.
METRICS: dict[str, Metric] = {
    m.name: m
    for m in (
        Metric("rss", "bytes", "resident set size", lambda s: float(s.process.memory.rss)),
        Metric("uss", "bytes", "unique set size", lambda s: _nonzero(s.process.memory.uss)),
        Metric("vms", "bytes", "virtual size", lambda s: float(s.process.memory.vms)),
        Metric("swap", "bytes", "swapped out (Linux)", lambda s: float(s.process.memory.swap)),
        Metric("cpu", "percent", "CPU use, percent of one core", lambda s: s.process.cpu_percent),
        Metric(
            "cpu_wait",
            "percent",
            "runnable but waiting for a CPU, percent of wall time (Linux)",
            lambda s: s.process.sched_wait_percent,
        ),
        Metric("threads", "count", "OS threads", lambda s: float(s.process.num_threads)),
        Metric(
            "gil_waiters",
            "count",
            "threads waiting for the GIL",
            lambda s: (
                float(sum(bool(t.status & ThreadStatus.GIL_REQUESTED) for t in s.threads))
                if any(t.frames for t in s.threads)
                else None
            ),
        ),
        Metric("tasks", "count", "asyncio tasks", lambda s: float(len(s.tasks))),
        Metric("children", "count", "descendant processes", lambda s: float(len(s.children))),
        Metric(
            "fds",
            "count",
            "open descriptors (handles on Windows)",
            lambda s: None if s.ipc is None else float(s.ipc.num_fds),
        ),
        Metric("fds_percent", "percent", "descriptors in percent of the limit", _fds_percent),
        Metric("gc_share", "percent", "share of wall time in the GC", _gc_share),
        Metric("gc_rate", "rate", "collections per second", lambda s: s.gc_rate),
        Metric("faults", "rate", "page faults per second", lambda s: s.process.fault_rate),
        Metric(
            "major_faults",
            "rate",
            "major page faults per second",
            lambda s: s.process.major_fault_rate,
        ),
        Metric("io_read", "bytes_rate", "bytes read per second", _io("read_rate")),
        Metric("io_write", "bytes_rate", "bytes written per second", _io("write_rate")),
        Metric(
            "switches", "rate", "context switches per second", lambda s: s.process.ctx_switch_rate
        ),
        Metric(
            "memory_percent",
            "percent",
            "cgroup (Linux) or job (Windows) memory in percent of its limit",
            _memory_percent,
        ),
        Metric(
            "commit_percent",
            "percent",
            "system commit charge in percent of its limit (Windows)",
            lambda s: None if s.process.commit is None else s.process.commit.percent,
        ),
        Metric(
            "throttled",
            "percent",
            "cgroup periods throttled, percent (Linux)",
            lambda s: s.process.cgroup.throttled_percent,
        ),
        Metric(
            "cpu_pressure", "percent", "cgroup CPU pressure, some avg10", _pressure("cpu_pressure")
        ),
        Metric(
            "memory_pressure",
            "percent",
            "cgroup memory pressure, some avg10",
            _pressure("memory_pressure"),
        ),
        Metric(
            "io_pressure", "percent", "cgroup I/O pressure, some avg10", _pressure("io_pressure")
        ),
        Metric("uptime", "seconds", "seconds since the target started", lambda s: s.process.uptime),
    )
}


__all__ = ["METRICS", "Metric", "Unit"]
