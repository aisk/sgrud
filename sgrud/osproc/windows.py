"""Windows: thread states, wait chains, job objects, commit charge and handles.

The calls themselves are in :mod:`sgrud.winapi`; this backend decides how
often each is made, since some cost milliseconds.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

import psutil

from ..models import Commit, Job, Memory, Priority, WaitChain
from .common import Cached, ProcessExtra, PsutilBackend, ThreadStat, guarded

#: How often the handle table is counted by type and its named file
#: mappings resolved, stretched to :data:`HANDLE_TABLE_COST_FACTOR` times
#: what the last read took.
HANDLE_TABLE_INTERVAL = 5.0
HANDLE_TABLE_COST_FACTOR = 50.0
#: How often the commit charge and priority are reread.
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

#: Wait reasons of a thread waiting on something Wait Chain Traversal may
#: name: a handle, an ALPC reply, a critical section or SRW lock. Sleeps,
#: I/O completion ports and suspended threads are left alone.
_CHAIN_WAIT_REASONS = frozenset({0, 6, 7, 13, 17, 21, 27, 28, 29, 34, 35, 37})


def wait_reason_name(reason: int) -> str:
    """The name of a Windows ``KWAIT_REASON``, ``wait N`` for one sgrud does not know."""
    from ..winapi import WAIT_REASONS

    return WAIT_REASONS.get(reason, f"wait {reason}")


class WaitChains:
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
            chain = guarded(lambda tid=tid: self._api.wait_chain(tid))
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


class WindowsBackend(PsutilBackend):
    def __init__(self, pid: int, proc: psutil.Process) -> None:
        super().__init__(pid, proc)
        from .. import winapi

        self._api = winapi
        self._threads = winapi.SystemThreads()
        self._figures: Cached[tuple[Commit | None, Priority | None]] = Cached(
            WINDOWS_PROCESS_INTERVAL
        )
        self._handles: Cached[Any] = Cached(
            HANDLE_TABLE_INTERVAL, cost_factor=HANDLE_TABLE_COST_FACTOR
        )
        #: The job handles found, searched again while there are none.
        self._jobs: Cached[Any] = Cached(JOB_SEARCH_INTERVAL)
        self._chains: WaitChains | None = None

    def close(self) -> None:
        jobs = self._jobs.peek()
        if jobs is not None:
            jobs.close()
        if self._chains is not None:
            self._chains.close()
            self._chains = None

    def process(self, mem: Any) -> ProcessExtra:
        api, pid = self._api, self.pid
        commit, priority = self._figures.get(
            lambda: (guarded(api.system_commit), guarded(lambda: api.priority(pid)))
        )
        memory = Memory(
            rss=mem.rss,
            vms=mem.vms,
            peak_rss=mem.peak_wset,
            swap=0,
            data=mem.private,
            shared=0,
            uss=self.uss(),
        )
        return ProcessExtra(
            memory=memory,
            page_faults=mem.num_page_faults,
            major_faults=0,
            job=self._job(),
            commit=commit,
            priority=priority,
        )

    def _job(self) -> Job | None:
        found = self._jobs.peek()
        jobs = self._jobs.get(self._find_jobs, refresh=found is None or not found.handles)
        if jobs is None:
            return Job(in_job=True) if guarded(lambda: self._api.in_job(self.pid)) else None
        return guarded(jobs.query) or Job(in_job=True)

    def _find_jobs(self) -> Any:
        old = self._jobs.peek()
        if old is not None:
            old.close()
        if guarded(lambda: self._api.in_job(self.pid)) is not True:
            return None
        try:
            ancestors = [p.pid for p in self.proc.parents()]
        except psutil.Error:
            ancestors = []
        return guarded(lambda: self._api.JobHandles(self.pid, ancestors))

    def ipc(self, info: Any) -> Any:
        table = self._handles.get(lambda: guarded(lambda: self._api.handle_table(self.pid)))
        if table is None:
            return info
        return replace(info, handle_types=table.types, mappings=table.sections)

    def threads(self, *, syscalls: bool) -> dict[int, ThreadStat]:
        try:
            raw = self._threads.threads(self.pid)
        except OSError:
            return self.psutil_threads(thread_name)
        if raw is None:
            raise ProcessLookupError(self.pid)
        now = time.monotonic()
        if syscalls and self._chains is None:
            self._chains = WaitChains(self._api)
        chains = self._chains if syscalls else None
        out: dict[int, ThreadStat] = {}
        for tid, t in raw.items():
            chain = None
            if chains is not None and t.wait_reason in _CHAIN_WAIT_REASONS:
                chain = chains.get(tid, t.context_switches, now)
            out[tid] = ThreadStat(
                tid=tid,
                name=thread_name(tid),
                state=t.state,
                utime=t.user_time,
                stime=t.kernel_time,
                timeslices=t.context_switches,
                wait_reason=wait_reason_name(t.wait_reason) if t.wait_reason >= 0 else "",
                wait_chain=chain,
            )
        if self._chains is not None:
            self._chains.keep(out)
        return out


def thread_name(tid: int) -> str:
    """The name set through ``SetThreadDescription``, which threading uses."""
    from ..winapi import thread_name as read

    return guarded(lambda: read(tid)) or ""
