"""High level entry point: attach to (or spawn) a process and take snapshots."""

from __future__ import annotations

import codecs
import contextlib
import itertools
import os
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import IO, TYPE_CHECKING, Any, Literal, cast

from . import osproc
from .errors import AttachError, ProcessExited, SgrudError
from .ipc import decode_syscall
from .models import (
    IPC,
    ChildProcess,
    GCGeneration,
    Process,
    Snapshot,
    Task,
    Thread,
    ThreadStatus,
)
from .osproc import RUNNABLE_STATES
from .remote import (
    GCRecord,
    GenerationKey,
    RawSample,
    RemoteInspector,
    access_hint,
    build_gc,
    interpreter_pid,
    is_python_process,
    unwinder_mode,
)

if TYPE_CHECKING:
    from .probe import ProbeResult

#: Collections kept per generation across snapshots.
GC_HISTORY = 200
#: What :meth:`Monitor.spawn` passes on to :class:`subprocess.Popen` for one
#: standard stream: ``subprocess.DEVNULL``, ``PIPE``, ``STDOUT``, a
#: descriptor, a file object, or None to inherit sgrud's.
type Redirect = int | IO[Any] | None
#: Lines of a spawned child's output kept by ``capture_output``.
OUTPUT_LINES = 10_000
#: A line is cut at this many characters, so output that never ends a
#: line (a progress bar redrawn with ``\r``) cannot grow without bound.
OUTPUT_LINE_LENGTH = 64 * 1024


class _OutputBuffer:
    """Drains a child's output pipe into a bounded list of lines.

    A daemon thread reads the pipe as data arrives, so a chatty child
    never blocks on a full pipe, and keeps the last ``limit`` lines,
    decoded as UTF-8 (the encoding Python 3.15 children write to a pipe)
    with undecodable bytes replaced. Lines are numbered from 0 in the
    order they arrived; :meth:`lines` hands out the ones from a number
    on, so a reader can poll for what is new.
    """

    def __init__(self, pipe: IO[bytes], limit: int = OUTPUT_LINES) -> None:
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=limit)
        #: Number of the next line to arrive, so the first kept one is
        #: ``_next - len(_lines)``.
        self._next = 0
        self._pipe = pipe
        self._thread = threading.Thread(target=self._drain, name="sgrud-child-output", daemon=True)
        self._thread.start()

    def _append(self, line: str) -> None:
        with self._lock:
            self._lines.append(line)
            self._next += 1

    def _drain(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        partial = ""
        try:
            # Unbuffered reads return whatever the child has written so far.
            fd = self._pipe.fileno()
            while chunk := os.read(fd, 65536):
                text = partial + decoder.decode(chunk)
                *complete, partial = text.split("\n")
                for line in complete:
                    self._append(line.removesuffix("\r"))
                while len(partial) > OUTPUT_LINE_LENGTH:
                    self._append(partial[:OUTPUT_LINE_LENGTH])
                    partial = partial[OUTPUT_LINE_LENGTH:]
        except OSError, ValueError:
            pass  # the pipe was closed under us
        finally:
            partial += decoder.decode(b"", final=True)
            if partial:
                self._append(partial.removesuffix("\r"))
            with contextlib.suppress(OSError):
                self._pipe.close()

    def lines(self, since: int = 0) -> tuple[int, list[str]]:
        with self._lock:
            first = self._next - len(self._lines)
            skip = max(since - first, 0)
            return self._next, list(itertools.islice(self._lines, skip, None))

    @property
    def draining(self) -> bool:
        """Whether the pipe is still open, so more output may come."""
        return self._thread.is_alive()


@dataclass(slots=True)
class _RateSample:
    """Cumulative counters read at wall time ``wall``, for differencing."""

    wall: float
    values: tuple[float, ...]


def _rates(
    prev: _RateSample | None, now: float, values: tuple[float, ...]
) -> tuple[float | None, ...]:
    """Per-second change of each value since ``prev``, ``None`` without one."""
    if prev is None or now <= prev.wall:
        return (None,) * len(values)
    elapsed = now - prev.wall
    return tuple(max(0.0, (v - p) / elapsed) for v, p in zip(values, prev.values, strict=True))


def _sum_known(values: Iterable[float | None]) -> float | None:
    """The sum of the values that are not ``None``, ``None`` when all are."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _share(prev: _RateSample | None, values: tuple[float, ...]) -> float | None:
    """Percent the second counter grew relative to the first since ``prev``.

    ``None`` without a previous sample or when the first counter stood still.
    """
    if prev is None:
        return None
    total = values[0] - prev.values[0]
    if total <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (values[1] - prev.values[1]) / total))


class _Rates:
    """The previous reading of each cumulative counter, for per-second rates.

    Keys are strings for the process's counters and ``(kind, id)`` pairs
    for per-thread and per-child ones, which :meth:`prune` drops once the
    thread or child is gone.
    """

    def __init__(self) -> None:
        self._prev: dict[Hashable, _RateSample] = {}

    def rates(self, key: Hashable, now: float, *values: float) -> tuple[float | None, ...]:
        """Per-second change of each value since the last call with ``key``."""
        sample = _RateSample(now, values)
        prev, self._prev[key] = self._prev.get(key), sample
        return _rates(prev, now, sample.values)

    def cpu_percent(self, key: Hashable, now: float, cpu_seconds: float) -> float | None:
        """CPU use since the last call with ``key``, in percent of one core."""
        (rate,) = self.rates(key, now, cpu_seconds)
        return None if rate is None else rate * 100.0

    def share(self, key: Hashable, now: float, total: float, part: float) -> float | None:
        """Percent ``part`` grew relative to ``total`` since the last call, see :func:`_share`."""
        prev, self._prev[key] = self._prev.get(key), _RateSample(now, (total, part))
        return _share(prev, (total, part))

    def ids(self, kind: str) -> set[int]:
        """The ids of the ``(kind, id)`` readings kept."""
        return {k[1] for k in self._prev if isinstance(k, tuple) and k[0] == kind}

    def forget(self, key: Hashable) -> None:
        self._prev.pop(key, None)

    def prune(self, kind: str, alive: Iterable[int]) -> None:
        """Drop the ``(kind, id)`` readings whose id is not in ``alive``."""
        keep = set(alive)
        for key in [k for k in self._prev if isinstance(k, tuple) and k[0] == kind]:
            if key[1] not in keep:
                del self._prev[key]

    def reset(self) -> None:
        self._prev.clear()


class _GCTracker:
    """Accumulates GC ring records across reads and derives rates.

    The target keeps only the last few collections per generation (11 for
    the young generation, 3 for the others), so at a one second refresh a
    busy process has already overwritten most of them. Keeping every record
    seen gives a continuous history, and resolves the per-collection
    figures of records whose predecessor was read earlier.

    Each interpreter has rings of its own, so records are kept per
    ``(interpreter_id, generation)``. An interpreter that no longer
    appears in a read has been destroyed (interpreter ids are never
    reused), and what was kept for it is dropped, so a pool that keeps
    creating sub-interpreters does not grow the tracker.
    """

    def __init__(self, limit: int = GC_HISTORY) -> None:
        self.limit = limit
        self._records: dict[GenerationKey, dict[int, GCRecord]] = {}
        self._prev: dict[GenerationKey, _RateSample] = {}

    def reset_rates(self) -> None:
        self._prev.clear()

    def update(
        self, records: Iterable[GCRecord], *, now: float, now_ns: int
    ) -> tuple[GCGeneration, ...]:
        latest: dict[GenerationKey, GCRecord] = {}
        for r in records:
            key = (r.interpreter_id, r.generation)
            self._records.setdefault(key, {})[r.index] = r
            if key not in latest or r.index > latest[key].index:
                latest[key] = r
        # Ring slots are never cleared, so a live interpreter that has
        # collected is always in the read. The main one stays regardless.
        alive = {interp for interp, _ in latest} | {0}
        for key in [k for k in self._records if k[0] not in alive]:
            del self._records[key]
        for key in [k for k in self._prev if k[0] not in alive]:
            del self._prev[key]
        for slots in self._records.values():
            if len(slots) > self.limit:
                for index in sorted(slots)[: len(slots) - self.limit]:
                    del slots[index]
        rates: dict[GenerationKey, tuple[float | None, float | None]] = {}
        for key, r in latest.items():
            sample = _RateSample(now, (float(r.index), r.duration))
            rate, share = _rates(self._prev.get(key), now, sample.values)
            self._prev[key] = sample
            rates[key] = (rate, share)
        # A generation with no collection yet is not among the records at
        # all, so it gets no sample and its rates stay unknown until the
        # second snapshot after its first collection.
        return build_gc(
            (r for slots in self._records.values() for r in slots.values()),
            now_ns=now_ns,
            rates=rates,
        )


class Monitor:
    """Collects :class:`~sgrud.models.Snapshot` objects for one target process.

    Use :meth:`attach` for a running pid or :meth:`spawn` to start the
    target as a child, which sidesteps ``ptrace_scope`` restrictions.
    Snapshots are cheap (tens of microseconds for the stacks) so calling
    :meth:`snapshot` several times per second is fine.
    """

    def __init__(
        self,
        pid: int,
        *,
        child: subprocess.Popen[bytes] | None = None,
        native_frames: bool = True,
        gc_markers: bool = True,
        cache_frames: bool | None = None,
        opcodes: bool = False,
    ):
        """``cache_frames`` defaults to the opposite of ``gc_markers``.

        The unwinder's frame cache returns the cached stack whenever the
        frame addresses are unchanged, and a running collection does not
        change them, so with the cache on the ``<GC>`` marker never shows
        up (CPython 3.15). Reading a stack without the cache costs a few
        microseconds more.

        ``opcodes`` makes raw samples carry the current bytecode
        instruction of every frame, for the ``profiling.sampling`` formats
        that show it (gecko, heatmap, binary).
        """
        osproc.ensure_supported()
        if cache_frames is None:
            cache_frames = not gc_markers
        self.pid = pid
        self._child = child
        # Set by spawn(capture_output=True).
        self._output: _OutputBuffer | None = None
        # Set by close(), after which nothing reads the target any more.
        self._closed = False
        # One unwinder per unwinder mode, created on demand. The unwinder
        # decides which threads a mode includes, so a mode is a property
        # of the unwinder rather than of a read.
        self._inspectors: dict[str, RemoteInspector] = {}
        #: Why the target's memory cannot be read, or None for full access.
        #: In limited mode only what the OS reports (memory, CPU, thread
        #: names) is available; stacks, tasks, GC and hotspots are not.
        self.limited: str | None = None
        # The unwinder keeps per-call caches, so serialize access to it when a
        # background Sampler and the UI thread share one Monitor.
        self._lock = threading.Lock()
        self._inspector_opts = dict(
            native=native_frames, gc_markers=gc_markers, cache_frames=cache_frames, opcodes=opcodes
        )
        self._rates = _Rates()
        # Whether a child is a CPython process, with the name it had then. A
        # fresh interpreter says no until it has mapped its runtime, so only
        # a yes is kept, and only until an exec changes the name: a forked
        # child still carries the parent's runtime before it execs.
        self._child_python: dict[int, tuple[str, bool]] = {}
        self._gc = _GCTracker()
        try:
            self._stats = osproc.ProcessStats(pid)
        except ProcessLookupError as e:
            raise ProcessExited(pid) from e

    @classmethod
    def attach(
        cls, pid: int, *, retry: float = 1.0, require_full: bool = False, **options
    ) -> Monitor:
        """Attach to a running process. Raises AttachError with a hint on failure.

        When the target's memory cannot be read (ptrace restrictions) the
        monitor comes back in limited mode, see :attr:`limited`, unless
        ``require_full`` is set. Transient failures (the interpreter is
        still starting) are retried for up to ``retry`` seconds.

        When ``pid`` is a launcher whose only child is the interpreter (a
        Windows venv's ``python.exe``) the child is attached instead.
        """
        if not osproc.pid_exists(pid):
            raise ProcessExited(pid)
        hint = access_hint(pid)
        if hint is not None:
            # is_python_process() also needs to read memory and would report
            # a perfectly good interpreter as "not Python", so check first.
            if require_full or not osproc.looks_like_python(pid):
                raise AttachError(pid, "permission denied", hint)
            monitor = cls(pid, **options)
            monitor.limited = hint
            return monitor
        deadline = time.monotonic() + retry
        while True:
            target = interpreter_pid(pid)
            if target is not None:
                break
            try:
                exe = osproc.exe(pid)
            except ProcessLookupError:
                raise ProcessExited(pid) from None
            # A launcher named python whose interpreter child has not
            # started yet, or an interpreter that has not loaded its DLL.
            if time.monotonic() < deadline and osproc.looks_like_python(pid):
                time.sleep(0.05)
                continue
            raise AttachError(
                pid,
                f"{exe or 'process'} does not look like a CPython interpreter",
                "sgrud can only inspect CPython processes of the same version as itself.",
            )
        monitor = cls(target, **options)
        while True:
            try:
                monitor._get_inspector()  # fail early with a useful message
                return monitor
            except AttachError as e:
                if not e.transient or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    @classmethod
    def spawn(
        cls,
        argv: Sequence[str],
        *,
        settle: float = 0.2,
        capture_output: bool = False,
        stdin: Redirect = None,
        stdout: Redirect = None,
        stderr: Redirect = None,
        **options,
    ) -> Monitor:
        """Start ``argv`` as a child process and attach to it.

        ``settle`` is how long to wait for the interpreter to initialise
        before the first attach attempt. If the child turns out to be a
        launcher (a Windows venv's ``python.exe``) its interpreter child
        is attached instead, while the launcher stays :attr:`child`.

        By default the child shares sgrud's terminal. ``stdin``, ``stdout``
        and ``stderr`` are passed to :class:`subprocess.Popen` as they are
        to redirect it. ``capture_output`` instead keeps the child away
        from the terminal altogether, which is what a full screen interface
        needs: its stdin is ``/dev/null`` and its stdout and stderr go,
        merged, to a pipe that a background thread drains into the last
        :data:`OUTPUT_LINES` lines, see :meth:`output_lines`. It cannot be
        combined with the three redirections. The remaining ``options`` go
        to :meth:`attach`.
        """
        if capture_output:
            if stdin is not None or stdout is not None or stderr is not None:
                raise ValueError("capture_output cannot be combined with stdin, stdout or stderr")
            stdin, stdout, stderr = subprocess.DEVNULL, subprocess.PIPE, subprocess.STDOUT
        # Only what was asked for, so the default is a plain Popen(argv).
        given = dict(stdin=stdin, stdout=stdout, stderr=stderr)
        redirects: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
        try:
            # Bytes, since neither text nor an encoding is asked for.
            child = cast("subprocess.Popen[bytes]", subprocess.Popen(list(argv), **redirects))
        except OSError as e:
            raise SgrudError(f"cannot start {argv[0]!r}: {e.strerror or e}") from e
        # Drain from the start, or a child that writes a lot while sgrud
        # attaches would block on a full pipe.
        output = _OutputBuffer(child.stdout) if capture_output and child.stdout else None
        try:
            monitor = cls._attach_child(child, settle, options)
        except BaseException:
            # Whatever went wrong, including Ctrl-C, the child must not
            # outlive a monitor that never came to be.
            if child.poll() is None:
                child.kill()
            child.wait()
            raise
        monitor._output = output
        return monitor

    @classmethod
    def _attach_child(cls, child: subprocess.Popen[bytes], settle: float, options: dict) -> Monitor:
        deadline = time.monotonic() + max(settle, 0.05) + 5.0
        time.sleep(settle)
        last: Exception | None = None
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise ProcessExited(child.pid, child.returncode)
            monitor = None
            try:
                target = interpreter_pid(child.pid)
                if target is None:
                    raise AttachError(child.pid, "no interpreter started yet", transient=True)
                monitor = cls(target, child=child, **options)
                monitor._get_inspector()
                return monitor
            except AttachError as e:
                if monitor is not None:
                    monitor.close(kill_child=False)
                if not e.transient:
                    raise
                last = e
            except ProcessExited as e:
                # A launcher's interpreter child that is gone again. The
                # launcher's own exit is caught by poll() above.
                last = e
            time.sleep(0.05)
        raise last or AttachError(child.pid, "timed out waiting for the interpreter")

    # -- lifecycle -----------------------------------------------------

    @property
    def child(self) -> subprocess.Popen[bytes] | None:
        """The process :meth:`spawn` started, None for an attached monitor."""
        return self._child

    @property
    def returncode(self) -> int | None:
        """The exit status of :attr:`child`, None while it runs or without a child.

        As :attr:`subprocess.Popen.returncode` has it: negative for a
        child killed by a signal on POSIX.
        """
        return self._child.poll() if self._child is not None else None

    @property
    def options(self) -> dict[str, Any]:
        """The reading options this monitor was made with, as :meth:`attach` takes them.

        ``Monitor.attach(other_pid, **monitor.options)`` inspects another
        process the same way, a child of the target say.
        """
        opts = self._inspector_opts
        return dict(
            native_frames=opts["native"],
            gc_markers=opts["gc_markers"],
            cache_frames=opts["cache_frames"],
            opcodes=opts["opcodes"],
        )

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def captures_output(self) -> bool:
        """Whether :meth:`spawn` was asked to ``capture_output``."""
        return self._output is not None

    def output_lines(self, since: int = 0) -> tuple[int, list[str]]:
        """The captured output of the child from line number ``since`` on.

        Returns ``(cursor, lines)``. Lines are numbered from 0 in the order
        the child wrote them, and ``cursor`` is the number the next line
        will get, so passing it back as ``since`` returns only what arrived
        in between::

            cursor = 0
            while ...:
                cursor, new = monitor.output_lines(cursor)

        Only the last :data:`OUTPUT_LINES` lines are kept: lines that fell
        out before they were asked for are skipped, which a caller can
        tell from ``cursor - since > len(lines)``. Without
        ``capture_output`` there is never any output, and ``(since, [])``
        comes back. Output keeps being collected after :meth:`close` until
        the child exits, and stays readable.
        """
        if self._output is None:
            return since, []
        return self._output.lines(since)

    def close(self, *, kill_child: bool = True, grace: float = 3.0) -> None:
        """Release the target and, with ``kill_child``, end a spawned child.

        The child is asked to terminate first (SIGTERM on POSIX) so it can
        run its cleanup, and killed only if it is still there ``grace``
        seconds later. On Windows terminating is already a hard kill.
        After this, reading the target raises :class:`SgrudError`. Calling
        it again does nothing more than ending a child the first call left
        running.
        """
        with self._lock:
            self._closed = True
            for inspector in self._inspectors.values():
                inspector.close()
            self._inspectors.clear()
            self._stats.close()
        child = self._child
        if child is not None and kill_child and child.poll() is None:
            child.terminate()
            try:
                child.wait(max(grace, 0.0))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def __enter__(self) -> Monitor:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _check_open(self) -> None:
        if self._closed:
            raise SgrudError(f"the monitor of process {self.pid} is closed")

    def _get_inspector(self, mode: str = "wall") -> RemoteInspector:
        """The inspector serving sampling ``mode``, built on first use."""
        if self.limited is not None:
            raise AttachError(self.pid, "limited mode", self.limited)
        key = unwinder_mode(mode)
        with self._lock:
            # Checked under the lock, so close() cannot slip in between and
            # leave a fresh unwinder behind.
            self._check_open()
            inspector = self._inspectors.get(key)
            if inspector is None:
                inspector = RemoteInspector(self.pid, mode=key, **self._inspector_opts)
                self._inspectors[key] = inspector
            return inspector

    def sample(self, mode: str = "cpu", *, retries: int = 5) -> RawSample:
        """One read of the stacks (or, in ``async`` mode, the tasks), unconverted.

        This is what a profiler wants to call hundreds of times per second.
        ``mode`` is one of :data:`sgrud.remote.MODES` and decides which
        threads the read includes. The result converts to sgrud's types
        with :meth:`RawSample.stacks` or :meth:`RawSample.tasks` and can be
        recorded as is, see :mod:`sgrud.export`. A read torn by the target
        changing its frames is retried at once up to ``retries`` times.
        Raises ProcessExited when the target is gone.
        """
        inspector = self._get_inspector(mode)
        with self._lock:
            try:
                return inspector.sample(retries, tasks=mode == "async")
            except ProcessExited:
                raise
            except Exception:
                self._check_alive()
                raise

    def probe(
        self,
        *,
        types: int = 0,
        allocations: int = 10,
        timeout: float = 5.0,
        tracemalloc: Literal["start", "stop"] | None = None,
        nframes: int = 1,
    ) -> ProbeResult:
        """Run a script inside the target, see :func:`sgrud.probe.probe`.

        This is the one thing sgrud does that touches the target: its main
        thread runs the script at its next safe point. Fails in limited
        mode, since injecting code needs the same access as reading memory.
        ``tracemalloc`` starts or stops tracing in the target, keeping
        ``nframes`` frames per allocation when starting.
        """
        from .probe import probe

        self._check_open()
        if self.limited is not None:
            raise AttachError(self.pid, "limited mode", self.limited)
        self._check_alive()
        return probe(
            self.pid,
            types=types,
            allocations=allocations,
            timeout=timeout,
            tracemalloc=tracemalloc,
            nframes=nframes,
        )

    def read_stats(self, mode: str = "wall") -> dict[str, int | float]:
        """Counters of the reader used for ``mode``: memory reads, bytes, cache hits.

        They count every read made in that mode since the monitor was
        opened, so for ``wall`` the snapshots are included. Empty in
        limited mode or before the first read.
        """
        with self._lock:
            inspector = self._inspectors.get(unwinder_mode(mode))
            return inspector.stats() if inspector is not None else {}

    def reset_rates(self) -> None:
        """Forget the previous readings that rates are computed against.

        For a monitor that was left alone for a while: its next snapshot
        would otherwise average CPU, fault and GC rates over the whole gap.
        That snapshot then has no rates, like the first one.
        """
        with self._lock:
            self._rates.reset()
            self._gc.reset_rates()

    def _check_alive(self) -> None:
        if self._child is not None and self._child.poll() is not None:
            raise ProcessExited(self.pid, self._child.returncode)
        if not self._stats.is_running():
            raise ProcessExited(self.pid)

    # -- sampling ------------------------------------------------------

    def snapshot(
        self,
        *,
        stacks: bool = True,
        tasks: bool = True,
        gc: bool = True,
        children: bool = True,
        ipc: bool = True,
    ) -> Snapshot:
        """Collect one snapshot. Sections that fail are reported in ``errors``."""
        self._check_open()
        self._check_alive()
        now = time.monotonic()
        errors: dict[str, str] = {}
        try:
            stat = self._stats.process()
            os_threads = self._stats.threads(syscalls=ipc and self.limited is None)
        except ProcessLookupError as e:
            raise ProcessExited(self.pid) from e

        inspector: RemoteInspector | None = None
        if self.limited is not None:
            errors["attach"] = self.limited
        elif stacks or tasks or gc:
            try:
                inspector = self._get_inspector()
            except AttachError as e:
                errors["attach"] = str(e)

        def section[T](name: str, wanted: bool, read: Callable[[], T], default: T) -> T:
            if not wanted:
                return default
            try:
                return read()
            except ProcessExited:
                raise
            except ProcessLookupError as e:
                raise ProcessExited(self.pid) from e
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"
                return default

        def locked[T](read: Callable[[], T]) -> Callable[[], T]:
            def run() -> T:
                with self._lock:
                    return read()

            return run

        remote: dict[int, tuple[int, ThreadStatus, tuple]] = {}
        if inspector is not None:
            remote = section("stacks", stacks, locked(lambda: inspector.sample().stacks()), {})
        child_list = section("children", children, lambda: self._children(now), ())

        def read_ipc() -> IPC:
            related = [self._stats.parent_pid()] + [c.pid for c in child_list]
            return self._stats.ipc(pid for pid in related if pid > 1)

        ipc_info: IPC | None = section("ipc", ipc, read_ipc, None)
        if osproc.MACOS and remote and os_threads and not remote.keys() & os_threads.keys():
            # The Mach thread ids are expected to be the interpreter's; if
            # they are not, the interpreter's list is the one with stacks.
            os_threads = {}
        threads = self._threads(os_threads, remote, ipc_info, now)
        process = self._process(stat, threads, now)

        task_list: tuple[Task, ...] = ()
        gc_list: tuple[GCGeneration, ...] = ()
        if inspector is not None:
            task_list = section(
                "tasks", tasks, locked(lambda: inspector.sample(tasks=True).tasks()), ()
            )

            def read_gc() -> tuple[GCGeneration, ...]:
                with self._lock:
                    records = inspector.gc_records()
                    now_ns = time.perf_counter_ns()
                return self._gc.update(records, now=time.monotonic(), now_ns=now_ns)

            gc_list = section("gc", gc, read_gc, ())

        return Snapshot(
            timestamp=time.time(),
            process=process,
            threads=threads,
            tasks=task_list,
            gc=gc_list,
            children=child_list,
            ipc=ipc_info,
            errors=errors,
        )

    def _process(self, stat: osproc.ProcessStat, threads: Sequence[Thread], now: float) -> Process:
        """The :class:`Process` of ``stat``, with the rates since the last snapshot."""
        rates = self._rates
        fault_rate, major_fault_rate = rates.rates(
            "faults", now, float(stat.page_faults), float(stat.major_faults)
        )
        throttled = rates.share(
            "throttle", now, float(stat.cgroup.periods), float(stat.cgroup.throttled)
        )
        io = stat.io
        if io is None:
            rates.forget("io")
        else:
            read_rate, write_rate, read_count_rate, write_count_rate = rates.rates(
                "io",
                now,
                float(io.read_bytes),
                float(io.write_bytes),
                float(io.read_count),
                float(io.write_count),
            )
            io = replace(
                io,
                read_rate=read_rate,
                write_rate=write_rate,
                read_count_rate=read_count_rate,
                write_count_rate=write_count_rate,
            )
        switches, switch_rate = self._switches_rate(stat.ctx_switches, threads, now)
        return Process(
            pid=self.pid,
            exe=stat.exe,
            cmdline=stat.cmdline,
            state=stat.state,
            num_threads=stat.num_threads,
            memory=stat.memory,
            user_time=stat.utime,
            system_time=stat.stime,
            uptime=max(time.time() - self._stats.start_time, 0.0),
            cpu_percent=rates.cpu_percent("cpu", now, stat.utime + stat.stime),
            page_faults=stat.page_faults,
            major_faults=stat.major_faults,
            fault_rate=fault_rate,
            major_fault_rate=major_fault_rate,
            limits=stat.limits,
            cgroup=replace(stat.cgroup, throttled_percent=throttled),
            cpus_allowed=stat.cpus_allowed,
            io=io,
            ctx_switches=switches,
            ctx_switch_rate=switch_rate,
            sched_wait=_sum_known(t.sched_wait for t in threads),
            sched_wait_percent=_sum_known(t.sched_wait_percent for t in threads),
            job=stat.job,
            commit=stat.commit,
            priority=stat.priority,
        )

    def _threads(
        self,
        os_threads: dict[int, osproc.ThreadStat],
        remote: dict[int, tuple[int, ThreadStatus, tuple]],
        ipc: IPC | None,
        now: float,
    ) -> tuple[Thread, ...]:
        """The OS's and the interpreter's view of the threads, merged by thread id.

        Where the OS cannot name threads by the same id as the interpreter
        (macOS without root) the interpreter's own list is all there is.
        Main thread first, then the other interpreter threads, then threads
        the OS knows but the interpreter does not (on Windows those can
        have the lowest ids).
        """

        def order(tid: int) -> tuple[int, int]:
            if tid not in remote:
                return (2, tid)
            return (0 if remote[tid][1] & ThreadStatus.MAIN_THREAD else 1, tid)

        files_by_fd = {f.fd: f for f in ipc.files} if ipc is not None else None
        tids = sorted(os_threads or remote, key=order)
        threads = tuple(
            self._thread(tid, os_threads.get(tid), remote.get(tid), files_by_fd, now)
            for tid in tids
        )
        self._rates.prune("thread cpu", tids)
        self._rates.prune("sched", tids)
        return threads

    def _thread(
        self,
        tid: int,
        tstat: osproc.ThreadStat | None,
        remote: tuple[int, ThreadStatus, tuple] | None,
        files_by_fd: dict[int, Any] | None,
        now: float,
    ) -> Thread:
        interp, status, frames = remote or (0, ThreadStatus.UNKNOWN, ())
        if tstat is None:
            return Thread(
                tid=tid,
                name="",
                interpreter_id=interp,
                status=status,
                state="",
                user_time=0.0,
                system_time=0.0,
                cpu_percent=None,
                frames=frames,
            )
        if remote is not None and tstat.state:
            # In wall mode the unwinder does not check CPU state and flags
            # it UNKNOWN. The OS already told us, so fill it in.
            status &= ~ThreadStatus.UNKNOWN
            if tstat.state in RUNNABLE_STATES:
                status |= ThreadStatus.ON_CPU
        wait_percent = timeslice_rate = None
        if tstat.sched_wait is not None or tstat.timeslices >= 0:
            wait = tstat.sched_wait if tstat.sched_wait is not None else 0.0
            wait_rate, timeslice_rate = self._rates.rates(
                ("sched", tid), now, wait, float(max(tstat.timeslices, 0))
            )
            if tstat.sched_wait is not None and wait_rate is not None:
                wait_percent = 100.0 * wait_rate
            if tstat.timeslices < 0:
                timeslice_rate = None
        return Thread(
            tid=tid,
            name=tstat.name,
            interpreter_id=interp,
            status=status,
            state=tstat.state,
            user_time=tstat.utime,
            system_time=tstat.stime,
            cpu_percent=self._rates.cpu_percent(
                ("thread cpu", tid), now, tstat.utime + tstat.stime
            ),
            frames=frames,
            syscall=decode_syscall(tstat.syscall, files_by_fd),
            wait_reason=tstat.wait_reason,
            sched_wait=tstat.sched_wait,
            sched_wait_percent=wait_percent,
            timeslices=tstat.timeslices,
            timeslice_rate=timeslice_rate,
            wait_chain=tstat.wait_chain,
        )

    def _switches_rate(
        self, total: int, threads: Sequence[Thread], now: float
    ) -> tuple[int, float | None]:
        """The process's context switches and their rate.

        ``total`` is what the OS reports for the whole process, -1 where it
        keeps them per thread (Linux). Then the threads' timeslices are
        summed, and so are the rates of the threads seen in both snapshots,
        which a thread exiting in between cannot drive negative.
        """
        if total >= 0:
            (rate,) = self._rates.rates("switches", now, float(total))
            return total, rate
        self._rates.forget("switches")
        known = [t for t in threads if t.timeslices >= 0]
        if not known:
            return -1, None
        return sum(t.timeslices for t in known), _sum_known(t.timeslice_rate for t in known)

    def _children(self, now: float) -> tuple[ChildProcess, ...]:
        stats = self._stats.children()
        seen = {c.pid for c in stats}
        self._rates.prune("child cpu", seen)
        for gone in set(self._child_python) - seen:
            del self._child_python[gone]
        out: list[ChildProcess] = []
        for c in stats:
            name, python = self._child_python.get(c.pid, (c.name, False))
            if not python or name != c.name:
                # Without memory access fall back to the executable's name.
                python = is_python_process(c.pid) or (
                    self.limited is not None and osproc.looks_like_python(c.pid)
                )
                self._child_python[c.pid] = (c.name, python)
            out.append(
                ChildProcess(
                    pid=c.pid,
                    parent_pid=c.ppid,
                    name=c.name,
                    cmdline=c.cmdline,
                    python=python,
                    state=c.state,
                    rss=c.rss,
                    num_threads=c.num_threads,
                    user_time=c.utime,
                    system_time=c.stime,
                    uptime=max(time.time() - c.start_time, 0.0) if c.start_time else 0.0,
                    cpu_percent=self._rates.cpu_percent(
                        ("child cpu", c.pid), now, c.utime + c.stime
                    ),
                )
            )
        return tuple(out)

    def stream(self, interval: float = 1.0, **kwargs) -> Iterator[Snapshot]:
        """Yield snapshots forever, ``interval`` seconds apart, until the target exits."""
        while True:
            started = time.monotonic()
            yield self.snapshot(**kwargs)
            remaining = interval - (time.monotonic() - started)
            if remaining > 0:
                time.sleep(remaining)
