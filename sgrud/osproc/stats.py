"""Process statistics for one process: psutil's common figures plus a platform backend."""

from __future__ import annotations

from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

import psutil

from ..models import IPC
from .common import (
    CONNECTIONS_INTERVAL,
    LINUX,
    WINDOWS,
    Backend,
    Cached,
    ChildStat,
    ProcessStat,
    ThreadStat,
    _io_counters,
    allowed,
    optional,
)

# Stand-ins for the psutil tuples when the OS denies them, with every
# field any platform reads.
NO_CPU = SimpleNamespace(user=0.0, system=0.0)
NO_MEMORY = SimpleNamespace(
    rss=0, vms=0, data=0, shared=0, peak_wset=0, private=0, num_page_faults=0, pfaults=0, pageins=0
)


def backend_for(pid: int, proc: psutil.Process) -> Backend:
    """The backend for this platform, see :func:`sgrud.osproc.ensure_supported`."""
    if LINUX:
        from .linux import LinuxBackend

        return LinuxBackend(pid, proc)
    if WINDOWS:
        from .windows import WindowsBackend

        return WindowsBackend(pid, proc)
    from .macos import MacBackend

    return MacBackend(pid, proc)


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
        self._connections: Cached[list[Any]] = Cached(CONNECTIONS_INTERVAL)
        #: What this platform adds, see :class:`sgrud.osproc.common.Backend`.
        self.backend = backend_for(pid, self._proc)

    def close(self) -> None:
        """Release what is held open between snapshots (Windows job handles)."""
        self.backend.close()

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
        memory figures were computed from, so it is read once for both.
        """
        from ..ipc import connections, read_ipc

        def cached(proc: psutil.Process) -> list[Any]:
            return self._connections.get(lambda: connections(proc))

        info = read_ipc(self._proc, related, cached, maps=self.backend.maps())
        return self.backend.ipc(info)

    def process(self) -> ProcessStat:
        p = self._proc
        try:
            with p.oneshot():
                state = p.status()
                if state == psutil.STATUS_ZOMBIE:
                    raise ProcessLookupError(self.pid)
                # Another user's process on macOS denies these, which
                # leaves the figures at zero rather than the snapshot failing.
                cpu = allowed(p.cpu_times, NO_CPU)
                mem = allowed(p.memory_info, NO_MEMORY)
                num_threads = allowed(p.num_threads, 0)
                exe = optional(p.exe, "")
                cmdline = tuple(optional(p.cmdline, ()))
                io = _io_counters(p)
                ctx_switches = -1
                if self.backend.process_switches:
                    switches = allowed(p.num_ctx_switches, None)
                    if switches is not None:
                        ctx_switches = switches.voluntary + switches.involuntary
        except psutil.NoSuchProcess as e:
            raise ProcessLookupError(self.pid) from e
        extra = self.backend.process(mem)
        return ProcessStat(
            exe=exe,
            cmdline=cmdline,
            state=state,
            utime=cpu.user,
            stime=cpu.system,
            num_threads=num_threads,
            memory=extra.memory,
            page_faults=extra.page_faults,
            major_faults=extra.major_faults,
            limits=extra.limits,
            cgroup=extra.cgroup,
            cpus_allowed=extra.cpus_allowed,
            io=io,
            ctx_switches=ctx_switches,
            job=extra.job,
            commit=extra.commit,
            priority=extra.priority,
        )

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
                            name=optional(p.name, ""),
                            cmdline=tuple(optional(p.cmdline, ())),
                            state=state,
                            rss=p.memory_info().rss,
                            num_threads=optional(p.num_threads, 0),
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

        Empty where the platform cannot provide matching ids (macOS
        without root). ``syscalls`` asks for the system call each sleeping
        thread is in (Linux, when the target's memory is readable) or its
        wait chain (Windows).
        """
        return self.backend.threads(syscalls=syscalls)
