"""sgrud: inspect a running CPython process from the outside.

Quick start::

    from sgrud import Monitor

    with Monitor.attach(pid) as m:
        snap = m.snapshot()
        print(snap.process.memory.rss, snap.process.cpu_percent)
        for t in snap.threads:
            print(t.tid, t.name, t.status.describe(), t.frames[:1])
"""

from .errors import AttachError, NotSupported, ProcessExited, SgrudError
from .export import Recorder
from .models import (
    IPC,
    Awaiter,
    Cgroup,
    ChildProcess,
    FileLock,
    Frame,
    GCCollection,
    GCGeneration,
    IOCounters,
    Memory,
    MemoryLimits,
    OpenFile,
    Pressure,
    Process,
    SharedMapping,
    Snapshot,
    Syscall,
    Task,
    Thread,
    ThreadStatus,
)
from .monitor import Monitor
from .probe import ProbeResult, TypeCount, TypeGrowth, diff_types
from .profile import HotspotRow, Hotspots, LineRow
from .sampler import Sampler

__all__ = [
    "AttachError",
    "Awaiter",
    "Cgroup",
    "ChildProcess",
    "FileLock",
    "Frame",
    "GCCollection",
    "GCGeneration",
    "HotspotRow",
    "Hotspots",
    "IOCounters",
    "IPC",
    "LineRow",
    "Memory",
    "MemoryLimits",
    "Monitor",
    "NotSupported",
    "OpenFile",
    "Pressure",
    "ProbeResult",
    "Process",
    "ProcessExited",
    "Recorder",
    "Sampler",
    "SgrudError",
    "SharedMapping",
    "Snapshot",
    "Syscall",
    "Task",
    "Thread",
    "ThreadStatus",
    "TypeCount",
    "TypeGrowth",
    "diff_types",
]
