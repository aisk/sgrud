"""sgrud: inspect a running CPython process from the outside.

Quick start::

    from sgrud import Monitor

    with Monitor.attach(pid) as m:
        snap = m.snapshot()
        print(snap.process.memory.rss, snap.process.cpu_percent)
        for t in snap.threads:
            print(t.tid, t.name, t.status.describe(), t.frames[:1])
"""

from .diagnose import Finding
from .diff import Change, diff_snapshots
from .discover import PythonProcess, find_pythons
from .errors import AttachError, NotSupported, ProcessExited, SgrudError
from .export import Recorder
from .models import (
    IPC,
    Awaiter,
    Cgroup,
    ChildProcess,
    Commit,
    FileLock,
    Frame,
    GCCollection,
    GCGeneration,
    IOCounters,
    Job,
    Memory,
    MemoryLimits,
    OpenFile,
    Pressure,
    Priority,
    Process,
    SharedMapping,
    Snapshot,
    Syscall,
    Task,
    Thread,
    ThreadStatus,
    WaitChain,
    WaitNode,
)
from .monitor import Monitor
from .probe import ProbeResult, TypeCount, TypeGrowth, diff_types
from .profile import HotspotRow, Hotspots, LineRow
from .recording import Recording, load_recording
from .sampler import Sampler
from .watch import Condition, parse_condition, run_watch

# The diagnose() function stays in sgrud.diagnose: bound here under the
# same name it would hide the submodule.

__all__ = [
    "AttachError",
    "Awaiter",
    "Cgroup",
    "Change",
    "ChildProcess",
    "Commit",
    "Condition",
    "FileLock",
    "Finding",
    "Frame",
    "GCCollection",
    "GCGeneration",
    "HotspotRow",
    "Hotspots",
    "IOCounters",
    "IPC",
    "Job",
    "LineRow",
    "Memory",
    "MemoryLimits",
    "Monitor",
    "NotSupported",
    "OpenFile",
    "Pressure",
    "Priority",
    "ProbeResult",
    "Process",
    "ProcessExited",
    "PythonProcess",
    "Recorder",
    "Recording",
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
    "WaitChain",
    "WaitNode",
    "diff_snapshots",
    "diff_types",
    "find_pythons",
    "load_recording",
    "parse_condition",
    "run_watch",
]
