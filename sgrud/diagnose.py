"""Rules that look at a few snapshots and say what stands out.

:func:`diagnose` takes snapshots of one target, oldest first, and returns
:class:`Finding` objects, most severe first. Each rule reports what was
observed and the figures that made it fire; none of them claims a cause
it cannot see. The rules are pure functions of the snapshots (and of an
optional :class:`~sgrud.profile.Hotspots`), cheap enough to run on every
refresh of an interface, and every threshold is a module constant below.

One snapshot is enough for the rules on rates and levels (GC time, CPU
wait, memory, descriptors), since a monitor's snapshots carry rates
against the one before. The rules about threads that do not move, and
about an event loop that does not get back to its selector, need two or
more snapshots some time apart.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .format import human_bytes, human_duration, short_path
from .models import Frame, Snapshot, Thread, ThreadStatus, leaf_frame

if TYPE_CHECKING:
    from .profile import Hotspots

type Severity = Literal["critical", "warning", "info"]

#: Severities, most severe first.
SEVERITIES: tuple[Severity, ...] = ("critical", "warning", "info")
_RANKS: dict[str, int] = {s: i for i, s in enumerate(SEVERITIES)}

# -- thresholds -----------------------------------------------------------

#: The event loop thread must be seen running the same callback (and never
#: in its selector) in consecutive snapshots at least this many seconds
#: apart before the loop counts as blocked.
EVENT_LOOP_BLOCKED_SECONDS = 1.0
#: A thread must show the same stack, without running, for at least this
#: long before it counts as stuck.
STUCK_SECONDS = 3.0
#: With sampled hotspots, a thread whose most sampled line has less than
#: this percentage of its samples was running code and is not stuck.
STUCK_LINE_PERCENT = 80.0
#: A thread whose CPU use stays below this percentage counts as not running
#: where the platform does not flag threads on a CPU (Windows, macOS).
IDLE_CPU_PERCENT = 1.0
#: A thread at or above this CPU percentage counts as running.
BUSY_CPU_PERCENT = 50.0
#: Threads waiting for the GIL, on average over the snapshots, from which
#: GIL contention is reported.
GIL_WAITERS = 2.0
#: Share of wall time spent in garbage collection: warning, critical.
GC_SHARE_WARNING = 0.10
GC_SHARE_CRITICAL = 0.30
#: Collections per second of an interpreter's oldest generation.
GC_OLDEST_RATE = 0.5
#: Cgroup memory usage in percent of its limit: warning, critical.
MEMORY_LIMIT_WARNING = 90.0
MEMORY_LIMIT_CRITICAL = 97.0
#: Swap in use, as a share of RSS, from which it is a warning rather than info.
SWAP_SHARE_WARNING = 0.10
#: Major page faults per second.
MAJOR_FAULT_RATE = 100.0
#: RSS growth worth reporting: at least this many snapshots, each at or
#: above the one before, adding at least this many bytes in all.
RSS_GROWTH_SNAPSHOTS = 3
RSS_GROWTH_BYTES = 8 * 1024 * 1024
#: Share of enforcement periods in which the cgroup was throttled.
THROTTLED_PERCENT = 25.0
#: Runnable-but-waiting time of the process in percent of wall time.
SCHED_WAIT_PERCENT = 20.0
#: Pressure stall ``some`` and ``full`` 10 second averages, in percent.
PRESSURE_SOME_PERCENT = 20.0
PRESSURE_FULL_PERCENT = 10.0
#: Descriptors in use in percent of the soft limit: warning, critical.
FDS_WARNING = 80.0
FDS_CRITICAL = 95.0
#: Pids (threads included) in use in percent of the cgroup's ``pids.max``.
PIDS_WARNING = 80.0
PIDS_CRITICAL = 95.0
#: The system's commit charge in percent of its limit (Windows).
COMMIT_WARNING = 90.0
COMMIT_CRITICAL = 97.0
#: Descriptor or handle growth worth reporting: at least this many
#: snapshots, each at or above the one before, adding at least this many.
HANDLE_GROWTH_SNAPSHOTS = 5
HANDLE_GROWTH_COUNT = 200


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing the rules noticed about the target."""

    severity: Severity
    #: A stable kebab-case identifier such as ``event-loop-blocked``.
    code: str
    #: One line saying what was observed.
    title: str
    #: The evidence: figures, threads, frames.
    detail: str


#: Every code :func:`diagnose` can return, with what it means.
CODES: dict[str, str] = {
    "event-loop-blocked": "an asyncio loop kept running one callback instead of polling",
    "thread-stuck": "a thread showed the same stack without running",
    "possible-deadlock": "two or more threads stuck with the GIL free",
    "gil-contention": "threads queueing for the GIL",
    "gc-time": "a large share of time in garbage collection",
    "gc-uncollectable": "objects the collector found but could not free",
    "gc-oldest-rate": "frequent collections of the oldest generation",
    "memory-limit": "cgroup or job memory near its limit",
    "oom-kills": "the OOM killer acted in the cgroup",
    "swap": "part of the process swapped out",
    "major-faults": "pages read back from disk",
    "rss-growth": "RSS rising in every snapshot",
    "cpu-throttled": "the cgroup's CPU quota or the job's CPU rate cap throttled it",
    "cpu-wait": "threads runnable but waiting for a CPU",
    "cpu-pressure": "CPU pressure stall in the cgroup",
    "memory-pressure": "memory pressure stall in the cgroup",
    "io-pressure": "I/O pressure stall in the cgroup",
    "fds-limit": "descriptors near the limit",
    "file-lock-wait": "waiting for a file lock another process holds",
    "pids-limit": "threads and processes near the cgroup's pids.max",
    "wait-deadlock": "Windows found threads waiting on each other in a cycle",
    "commit-limit": "the system's commit charge near its limit (Windows)",
    "efficiency-mode": "the process runs in efficiency mode or at idle priority (Windows)",
    "handle-growth": "descriptors or handles rising in every snapshot",
    "process-state": "the process is a zombie or stopped",
    "not-checked": "what could not be checked, and why",
}


def severity_rank(severity: str) -> int:
    """0 for critical, 1 for warning, 2 for info, 3 for anything else."""
    return _RANKS.get(severity, len(SEVERITIES))


def diagnose(snapshots: Sequence[Snapshot], *, hotspots: Hotspots | None = None) -> list[Finding]:
    """Run every rule over ``snapshots`` (oldest first) and return findings, most severe first.

    ``hotspots`` adds sampled evidence where a rule can use it, the hottest
    line of a blocked event loop thread, say. Findings of equal severity
    keep the order of the rules. An empty sequence gives no findings.
    """
    snaps = list(snapshots)
    if not snaps:
        return []
    findings: list[Finding] = []
    for rule in RULES:
        findings.extend(rule(snaps, hotspots))
    findings.sort(key=lambda f: severity_rank(f.severity))
    return findings


# -- helpers --------------------------------------------------------------


type Rule = Callable[[Sequence[Snapshot], "Hotspots | None"], list[Finding]]


def _emits[R: Rule](*codes: str) -> Callable[[R], R]:
    """Declare the :data:`CODES` a rule produces; a test holds them to the table."""

    def mark(rule: R) -> R:
        setattr(rule, "codes", codes)  # noqa: B010 (a function attribute)
        return rule

    return mark


def _near_limit(pct: float | None, warning: float, critical: float) -> Severity | None:
    """The severity of a use at ``pct`` percent of a limit, ``None`` below ``warning``."""
    if pct is None or pct < warning:
        return None
    return "critical" if pct >= critical else "warning"


def _rising(values: Sequence[float], snapshots: int, by: float) -> bool:
    """Whether ``values`` never fell over at least ``snapshots`` and rose by ``by`` or more."""
    return (
        len(values) >= snapshots
        and all(b >= a for a, b in zip(values, values[1:], strict=False))
        and values[-1] - values[0] >= by
    )


def _where(f: Frame) -> str:
    """``func (dir/file.py:12)``."""
    if f.synthetic:
        return f.funcname
    return f"{f.funcname} ({short_path(f.filename)}:{f.lineno})"


def _label(t: Thread) -> str:
    return f"thread {t.tid}" + (f" ({t.name})" if t.name else "")


def _in(f: Frame, module: str) -> bool:
    """Whether ``f`` is in the file ``module`` (``asyncio/base_events.py``, ``threading.py``)."""
    path = f.filename.replace("\\", "/")
    return path == module or path.endswith("/" + module)


def _method(f: Frame) -> str:
    """The bare function name of a qualified ``Class.method``."""
    return f.funcname.rsplit(".", 1)[-1]


def _span(snaps: Sequence[Snapshot]) -> float:
    return snaps[-1].timestamp - snaps[0].timestamp if len(snaps) > 1 else 0.0


def _mean(values: Iterable[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return sum(known) / len(known) if known else None


_ACTIVE = int(ThreadStatus.ON_CPU | ThreadStatus.HAS_GIL | ThreadStatus.GIL_REQUESTED)


def _running(t: Thread) -> bool:
    """Whether the thread was seen on a CPU or holding or wanting the GIL."""
    if int(t.status) & _ACTIVE:
        return True
    return t.cpu_percent is not None and t.cpu_percent >= IDLE_CPU_PERCENT


def _on_cpu(t: Thread) -> bool:
    if t.status & ThreadStatus.ON_CPU:
        return True
    return t.cpu_percent is not None and t.cpu_percent >= BUSY_CPU_PERCENT


def _hot_line(hotspots: Hotspots | None, tid: int) -> str:
    """`` The sampler's hottest line in that thread: ...`` or ""."""
    if hotspots is None:
        return ""
    rows = hotspots.line_rows(thread=tid, limit=1)
    if not rows:
        return ""
    r = rows[0]
    return (
        f" The sampler's hottest line in that thread was {r.funcname} "
        f"({short_path(r.filename)}:{r.lineno}), in {r.self_percent:.0f}% of its samples."
    )


# -- asyncio --------------------------------------------------------------

#: Functions an event loop polls for I/O in, by file. Seeing one of them
#: between ``_run_once`` and the leaf means the loop is parked, waiting.
_SELECTOR_FILES = ("selectors.py", "asyncio/windows_events.py", "asyncio/selector_events.py")


def _loop_state(frames: Sequence[Frame]) -> tuple[str, Frame | None, Frame | None]:
    """Where an event loop thread is: ``("callback", entry, leaf)``, ``("select", ...)`` or "".

    ``entry`` is the outermost frame of the running callback (a task's
    coroutine, say) and ``leaf`` the innermost frame with a line. The
    state is "" when the stack holds no asyncio loop.
    """
    loop_at = None
    for i, f in enumerate(frames):
        # The cheap test on the name first: this runs for every thread of
        # every snapshot.
        name = f.funcname
        if name.endswith(("_run_once", "run_forever")) and _in(f, "asyncio/base_events.py"):
            loop_at = i
            break
    if loop_at is None:
        return "", None, None
    inner = frames[:loop_at]
    for i, f in enumerate(inner):
        if _method(f) == "_run" and _in(f, "asyncio/events.py"):
            callback = [g for g in inner[:i] if not g.synthetic]
            entry = callback[-1] if callback else None
            return "callback", entry, leaf_frame(inner[:i])
        if any(_in(f, m) for m in _SELECTOR_FILES):
            return "select", None, None
    return "", None, None


#: One snapshot of an event loop thread in a callback: the snapshot, the
#: thread, the callback's outermost frame and the innermost one.
type _Step = tuple[Snapshot, Thread, Frame | None, Frame | None]


def _steps_span(steps: Sequence[_Step]) -> float:
    return steps[-1][0].timestamp - steps[0][0].timestamp


@_emits("event-loop-blocked")
def _event_loop_blocked(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    """A loop thread running one callback in consecutive snapshots, never in its selector."""
    out: list[Finding] = []
    # One pass over the snapshots, keeping the current and the longest run
    # of each thread, so the cost stays linear in threads times snapshots.
    runs: dict[int, list[_Step]] = {}
    bests: dict[int, list[_Step]] = {}
    for s in snaps:
        seen: set[int] = set()
        for t in s.threads:
            state, entry, leaf = _loop_state(t.frames)
            if state != "callback" or entry is None:
                continue
            seen.add(t.tid)
            run = runs.setdefault(t.tid, [])
            if run:
                _, pt, pentry, pleaf = run[-1]
                same_entry = pentry is not None and (pentry.funcname, pentry.filename) == (
                    entry.funcname,
                    entry.filename,
                )
                same_leaf = pleaf is not None and leaf is not None and pleaf == leaf
                if not (same_entry and (same_leaf or (_on_cpu(pt) and _on_cpu(t)))):
                    run.clear()
            run.append((s, t, entry, leaf))
            best = bests.get(t.tid)
            if len(run) > 1 and (best is None or _steps_span(run) >= _steps_span(best)):
                bests[t.tid] = list(run)
        for tid in [tid for tid in runs if tid not in seen]:
            del runs[tid]
    for tid in sorted(bests):
        best = bests[tid]
        span = _steps_span(best)
        if len(best) < 2 or span < EVENT_LOOP_BLOCKED_SECONDS:
            continue
        _, t, entry, leaf = best[-1]
        assert entry is not None
        cpu = _mean(r[1].cpu_percent for r in best)
        where = _where(leaf) if leaf is not None else _where(entry)
        detail = (
            f"In {len(best)} consecutive snapshots over {human_duration(span)} the event loop "
            f"in {_label(t)} was running a callback of {_where(entry)} and was never seen "
            f"polling its selector; the latest position was {where}."
        )
        if cpu is not None:
            detail += f" The thread used {cpu:.0f}% CPU meanwhile"
            detail += " (busy)." if cpu >= BUSY_CPU_PERCENT else " (waiting, not computing)."
        detail += (
            " Other tasks and I/O callbacks wait while a callback runs. Snapshots cannot rule "
            "out that the loop got back to its selector in between."
        )
        detail += _hot_line(hotspots, tid)
        out.append(
            Finding(
                "warning",
                "event-loop-blocked",
                f"asyncio event loop blocked in {entry.funcname} for {human_duration(span)}",
                detail,
            )
        )
    return out


# -- threads --------------------------------------------------------------

#: Functions a thread waits in when it has nothing to do, as (file, bare
#: function name). A thread parked in one of them is idle, not stuck.
IDLE_WAITS: frozenset[tuple[str, str]] = frozenset(
    {
        ("threading.py", "wait"),  # Condition.wait, Event.wait, Barrier.wait
        ("threading.py", "join"),
        ("threading.py", "_wait_for_tstate_lock"),
        ("threading.py", "wait_for"),
        ("queue.py", "get"),
        ("queue.py", "put"),
        ("asyncio/windows_events.py", "_poll"),
        ("asyncio/windows_events.py", "select"),
        ("socketserver.py", "serve_forever"),
        ("concurrent/futures/thread.py", "_worker"),
        ("concurrent/futures/_base.py", "result"),
        ("concurrent/futures/_base.py", "wait"),
        ("concurrent/futures/_base.py", "as_completed"),
        ("subprocess.py", "wait"),
        ("subprocess.py", "_wait"),
        ("subprocess.py", "communicate"),
        ("subprocess.py", "_communicate"),
        ("multiprocessing/connection.py", "_recv"),
        ("multiprocessing/connection.py", "_recv_bytes"),
        ("multiprocessing/connection.py", "_poll"),
        ("multiprocessing/connection.py", "wait"),
        ("multiprocessing/connection.py", "accept"),
        ("multiprocessing/pool.py", "_handle_workers"),
        ("multiprocessing/pool.py", "_handle_tasks"),
        ("multiprocessing/pool.py", "_handle_results"),
        ("multiprocessing/pool.py", "worker"),
        ("multiprocessing/queues.py", "get"),
        ("multiprocessing/queues.py", "_feed"),
        ("multiprocessing/synchronize.py", "wait"),
        ("socket.py", "accept"),
        ("socket.py", "readinto"),
        ("ssl.py", "read"),
        ("ssl.py", "recv"),
        ("ssl.py", "recv_into"),
        ("selectors.py", "select"),
        ("code.py", "raw_input"),
        ("code.py", "interact"),
    }
)

#: Functions of ``threading`` that acquire a lock, as opposed to waiting
#: for a notification. A thread stuck in one of them is blocked on a lock
#: (``threading.Lock`` itself is in C and leaves no frame of its own).
LOCK_ACQUIRES: frozenset[str] = frozenset({"acquire", "__enter__", "_acquire_restore"})

#: Linux system calls of a thread that waits for a timer or for I/O rather
#: than for a lock, so its unchanged stack is idle waiting.
IDLE_SYSCALLS: frozenset[str] = frozenset(
    {
        "nanosleep",
        "clock_nanosleep",
        "select",
        "pselect6",
        "poll",
        "ppoll",
        "epoll_wait",
        "epoll_pwait",
        "epoll_pwait2",
        "accept",
        "accept4",
        "recvfrom",
        "recvmsg",
        "read",
        "wait4",
        "waitid",
        "pause",
        "rt_sigsuspend",
        "rt_sigtimedwait",
        "io_getevents",
        "io_uring_enter",
    }
)


#: Windows wait reasons of a thread that sleeps, waits for work on an I/O
#: completion port or the thread pool, or for a window message.
IDLE_WAIT_REASONS: frozenset[str] = frozenset(
    {"DelayExecution", "WrDelayExecution", "WrQueue", "WrLpcReceive", "WrUserRequest"}
)

#: Wait chain objects that have an owner, so a wait on one is a wait on a lock.
LOCK_OBJECTS: frozenset[str] = frozenset({"critical-section", "mutex"})


def _idle_wait(t: Thread) -> bool:
    leaf = leaf_frame(t.frames)
    if leaf is None:
        return True  # no Python code running at all
    if any(_in(f, m) and _method(f) == name for f in t.frames[:3] for m, name in IDLE_WAITS):
        return True
    if t.syscall is not None and t.syscall.name in IDLE_SYSCALLS:
        return True
    return t.wait_reason in IDLE_WAIT_REASONS


def _in_lock(t: Thread) -> bool:
    """Whether the thread is corroborated to be acquiring a lock."""
    leaf = leaf_frame(t.frames)
    if leaf is not None and _in(leaf, "threading.py") and _method(leaf) in LOCK_ACQUIRES:
        return True
    if t.wait_chain is not None and t.wait_chain.nodes:
        if t.wait_chain.nodes[0].kind in LOCK_OBJECTS:
            return True
    return t.syscall is not None and t.syscall.name == "futex"


@dataclass(frozen=True, slots=True)
class _Stuck:
    thread: Thread
    span: float
    snapshots: int
    #: Linux says the thread was not scheduled once in the whole span.
    never_ran: bool
    lock: bool


def _stuck_threads(snaps: Sequence[Snapshot]) -> list[_Stuck]:
    """Threads with an unchanged stack, not running, up to the latest snapshot."""
    out: list[_Stuck] = []
    last = snaps[-1]
    # Built lazily, once, so a target without candidates costs nothing more.
    by_tid: list[dict[int, Thread]] | None = None
    for t in last.threads:
        if not t.frames or _running(t) or _idle_wait(t):
            continue
        if _loop_state(t.frames)[0] == "callback":
            continue  # the event loop rule reports it, with more to say
        if t.wait_chain is not None and t.wait_chain.cycle:
            continue  # the wait-deadlock rule reports it, with certainty

        run = [t]
        first = last
        if by_tid is None:
            by_tid = [{x.tid: x for x in s.threads} for s in snaps]
        for s, threads in zip(reversed(snaps[:-1]), reversed(by_tid[:-1]), strict=True):
            prev = threads.get(t.tid)
            if prev is None or prev.frames != t.frames or _running(prev):
                break
            run.append(prev)
            first = s
        span = last.timestamp - first.timestamp
        if len(run) < 2 or span < STUCK_SECONDS:
            continue
        oldest = run[-1]
        never_ran = 0 <= oldest.timeslices == t.timeslices
        lock = all(_in_lock(r) for r in run)
        out.append(_Stuck(t, span, len(run), never_ran, lock))
    return out


def _moved(hotspots: Hotspots | None, tid: int) -> bool:
    """Whether the sampler mostly caught the thread away from one line, so it is not stuck.

    In ``cpu`` mode a blocked thread is never sampled, in ``wall`` mode
    always on the same line. The sampler's window can reach back before
    the thread got stuck, so a few samples elsewhere do not count.
    """
    if hotspots is None:
        return False
    rows = hotspots.line_rows(thread=tid, limit=1)
    return bool(rows) and rows[0].self_percent < STUCK_LINE_PERCENT


def _stuck_text(x: _Stuck) -> str:
    leaf = leaf_frame(x.thread.frames)
    text = f"{_label(x.thread)} at {_where(leaf) if leaf else '?'}"
    if x.thread.kernel_wait:
        text += f" in {x.thread.kernel_wait}"
    if x.thread.wait_chain is not None:
        text += f", waiting for {x.thread.wait_chain.describe()}"
    return text


@_emits("wait-deadlock")
def _wait_deadlock(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    """Threads whose wait chain Windows found to be a cycle, in the latest snapshot."""
    cycles = [
        (t, t.wait_chain)
        for t in snaps[-1].threads
        if t.wait_chain is not None and t.wait_chain.cycle
    ]
    if not cycles:
        return []
    pid = snaps[-1].process.pid
    others = sorted({n.pid for _, c in cycles for n in c.owners if n.pid and n.pid != pid})
    parts = []
    for t, chain in cycles:
        leaf = leaf_frame(t.frames)
        parts.append(f"{_label(t)} at {_where(leaf) if leaf else '?'} waits for {chain.describe()}")
    many = "s" if len(cycles) != 1 else ""
    detail = (
        f"Wait Chain Traversal found {len(cycles)} thread{many} whose wait leads back to "
        f"itself: {'; '.join(parts)}. None of them can go on until one of the waits is broken."
    )
    if others:
        detail += f" The cycle runs through pid {', '.join(map(str, others))}."
    return [
        Finding(
            "critical",
            "wait-deadlock",
            f"deadlock: {len(cycles)} thread{many} in a wait cycle",
            detail,
        )
    ]


@_emits("possible-deadlock", "thread-stuck")
def _threads_stuck(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    """Threads that did not move, and two or more of them stuck on locks or with the GIL free."""
    stuck = [x for x in _stuck_threads(snaps) if not _moved(hotspots, x.thread.tid)]
    if not stuck:
        return []
    out: list[Finding] = []
    span = min(x.span for x in stuck)
    locked = [x for x in stuck if x.lock]
    last = snaps[-1]
    gil_free = all(
        not any(t.status & ThreadStatus.HAS_GIL for t in s.threads)
        for s in snaps
        if s.timestamp >= last.timestamp - span
    )
    if len(locked) >= 2:
        out.append(
            Finding(
                "warning",
                "possible-deadlock",
                f"{len(locked)} threads stuck acquiring locks",
                f"{len(locked)} threads kept the same stack without running for at least "
                f"{human_duration(min(x.span for x in locked))}, each acquiring a lock (a "
                "threading lock frame or a futex wait): "
                + "; ".join(_stuck_text(x) for x in locked)
                + ". If each holds a lock another one wants, this is a deadlock.",
            )
        )
        stuck = [x for x in stuck if not x.lock]
    elif len(stuck) >= 2 and gil_free:
        out.append(
            Finding(
                "info",
                "possible-deadlock",
                f"{len(stuck)} threads stuck with the GIL free",
                f"{len(stuck)} threads kept the same stack without running for at least "
                f"{human_duration(span)} while no thread held the GIL: "
                + "; ".join(_stuck_text(x) for x in stuck)
                + ". If they wait on locks the others hold, this is a deadlock; threads "
                "in a sleep or a blocking call without a timeout look the same from outside.",
            )
        )
        return out
    plain: list[_Stuck] = []
    for x in stuck:
        if not (x.lock or x.never_ran):
            plain.append(x)
            continue
        detail = (
            f"{_label(x.thread)} showed the same stack in {x.snapshots} snapshots over "
            f"{human_duration(x.span)} without running: {_stuck_text(x)}."
        )
        if x.never_ran:
            detail += " The kernel did not schedule it once in that time."
        if x.lock:
            detail += " It is acquiring a lock."
        out.append(
            Finding(
                "warning",
                "thread-stuck",
                f"{_label(x.thread)} has not moved for {human_duration(x.span)}",
                detail,
            )
        )
    if plain:
        title = (
            f"{_label(plain[0].thread)} has not moved for {human_duration(plain[0].span)}"
            if len(plain) == 1
            else f"{len(plain)} threads have not moved for {human_duration(span)} or more"
        )
        out.append(
            Finding(
                "info",
                "thread-stuck",
                title,
                "Same stack in every snapshot without running: "
                + "; ".join(_stuck_text(x) for x in plain)
                + ". A thread blocked on a lock, in a long sleep or in a call without a "
                "timeout looks like this; nothing here tells which.",
            )
        )
    return out


@_emits("gil-contention")
def _gil_contention(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    """Threads flagged as waiting for the GIL, on average over the snapshots."""
    with_stacks = [s for s in snaps if any(t.frames for t in s.threads)]
    if not with_stacks:
        return []
    waiting = [
        sum(bool(t.status & ThreadStatus.GIL_REQUESTED) for t in s.threads) for s in with_stacks
    ]
    mean = sum(waiting) / len(waiting)
    if mean < GIL_WAITERS:
        return []
    names = sorted(
        {_label(t) for s in with_stacks for t in s.threads if t.status & ThreadStatus.GIL_REQUESTED}
    )
    shown = ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    detail = (
        f"On average {mean:.1f} threads were waiting for the GIL in each of {len(waiting)} "
        f"snapshot{'s' if len(waiting) != 1 else ''} (at most {max(waiting)}): {shown}. "
        "Only one thread runs Python code at a time, so these threads add latency, not "
        "throughput."
    )
    return [Finding("warning", "gil-contention", f"{mean:.1f} threads waiting for the GIL", detail)]


# -- garbage collection ---------------------------------------------------


@_emits("gc-time", "gc-uncollectable", "gc-oldest-rate")
def _gc_rules(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    out: list[Finding] = []
    share = _mean(s.gc_time_share for s in snaps)
    if share is not None and share >= GC_SHARE_WARNING:
        severity: Severity = "critical" if share >= GC_SHARE_CRITICAL else "warning"
        detail = (
            f"The target spent {share * 100:.1f}% of wall time in garbage collection "
            f"(mean over the snapshots; {_mean(s.gc_rate for s in snaps) or 0:.1f} "
            "collections per second)."
        )
        if hotspots is not None:
            gc_samples, samples, sites = hotspots.gc_sites(limit=1)
            if gc_samples and sites:
                site = sites[0]
                detail += (
                    f" Of {samples} samples {gc_samples} were inside a collection, most often "
                    f"started from {site.funcname} ({short_path(site.filename)})."
                )
        out.append(Finding(severity, "gc-time", f"{share * 100:.0f}% of time in the GC", detail))
    last = snaps[-1]
    if last.gc:
        total = sum(g.uncollectable for g in last.gc)
        first_total = sum(g.uncollectable for g in snaps[0].gc) if snaps[0].gc else total
        if total > 0:
            grew = total - first_total
            detail = (
                f"Collections have found {total:,} uncollectable objects since the target "
                "started"
                + (f", {grew:,} of them during this window" if grew > 0 else "")
                + ". They stay in memory, usually in gc.garbage."
            )
            out.append(
                Finding(
                    "warning" if grew > 0 else "info",
                    "gc-uncollectable",
                    f"{total:,} uncollectable objects",
                    detail,
                )
            )
        for interp in last.gc_interpreters:
            gens = last.gc_generations(interp)
            if len(gens) < 2:
                continue
            oldest = max(g.generation for g in gens)
            rate = _mean(
                g.rate for s in snaps for g in s.gc_generations(interp) if g.generation == oldest
            )
            if rate is not None and rate >= GC_OLDEST_RATE:
                where = "" if interp == 0 else f" of interpreter {interp}"
                gen = next(g for g in gens if g.generation == oldest)
                detail = (
                    f"Generation {oldest}{where} was collected {rate:.2f} times per second, "
                    f"mean {human_duration(gen.mean_duration)} each, with "
                    f"{gen.heap_size:,} objects tracked at the last one. Each such collection "
                    "walks every tracked object."
                )
                out.append(
                    Finding(
                        "warning",
                        "gc-oldest-rate",
                        f"oldest generation collected {rate:.2f}/s",
                        detail,
                    )
                )
    return out


# -- memory ---------------------------------------------------------------


@_emits("memory-limit", "commit-limit")
def _memory_limits(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    out: list[Finding] = []
    last = snaps[-1].process
    cg = last.cgroup
    pct = cg.memory_percent
    if severity := _near_limit(pct, MEMORY_LIMIT_WARNING, MEMORY_LIMIT_CRITICAL):
        out.append(
            Finding(
                severity,
                "memory-limit",
                f"cgroup memory at {pct:.0f}% of its limit",
                f"The cgroup {cg.path or '?'} uses {human_bytes(cg.memory_usage)} of its "
                f"{human_bytes(cg.memory_limit)} limit; this process has "
                f"{human_bytes(last.memory.rss)} RSS. At the limit the kernel reclaims, "
                "then the OOM killer picks a process.",
            )
        )
    job = last.job
    if job is not None:
        pct = job.memory_percent
        if severity := _near_limit(pct, MEMORY_LIMIT_WARNING, MEMORY_LIMIT_CRITICAL):
            out.append(
                Finding(
                    severity,
                    "memory-limit",
                    f"job memory at {pct:.0f}% of its limit",
                    f"The job object the process runs in has {human_bytes(job.memory_usage)} "
                    f"committed of its {human_bytes(job.memory_limit)} limit; this process has "
                    f"{human_bytes(last.memory.data)} private bytes. At the limit allocations "
                    "in the job fail with MemoryError.",
                )
            )
        if job.process_memory_limit and last.memory.data:
            pct = 100.0 * last.memory.data / job.process_memory_limit
            if severity := _near_limit(pct, MEMORY_LIMIT_WARNING, MEMORY_LIMIT_CRITICAL):
                out.append(
                    Finding(
                        severity,
                        "memory-limit",
                        f"process memory at {pct:.0f}% of its job's per-process limit",
                        f"The process has {human_bytes(last.memory.data)} private bytes "
                        f"committed against a per-process limit of "
                        f"{human_bytes(job.process_memory_limit)} set by its job object. At "
                        "the limit its allocations fail with MemoryError.",
                    )
                )
    commit = last.commit
    if commit is not None:
        pct = commit.percent
        if severity := _near_limit(pct, COMMIT_WARNING, COMMIT_CRITICAL):
            out.append(
                Finding(
                    severity,
                    "commit-limit",
                    f"system commit charge at {pct:.0f}% of its limit",
                    f"Windows has {human_bytes(commit.total)} committed of a "
                    f"{human_bytes(commit.limit)} limit (RAM plus page files); this process "
                    f"has {human_bytes(last.memory.data)} private bytes. At the limit every "
                    "process's allocations fail, whatever the free physical memory.",
                )
            )
    return out


@_emits("oom-kills")
def _oom_kills(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    cg = snaps[-1].process.cgroup
    if cg.oom_kills <= 0:
        return []
    before = snaps[0].process.cgroup.oom_kills
    grew = cg.oom_kills - before if before >= 0 else 0
    return [
        Finding(
            "critical" if grew > 0 else "warning",
            "oom-kills",
            f"OOM killer took {cg.oom_kills} process{'es' if cg.oom_kills != 1 else ''}",
            f"memory.events of the cgroup {cg.path or '?'} counts {cg.oom_kills} OOM kills"
            + (f", {grew} during this window" if grew > 0 else " since the cgroup was created")
            + ". They may have been other processes of the same cgroup.",
        )
    ]


@_emits("swap")
def _swap(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    memory = snaps[-1].process.memory
    if memory.swap <= 0:
        return []
    share = memory.swap / memory.rss if memory.rss else 1.0
    return [
        Finding(
            "warning" if share >= SWAP_SHARE_WARNING else "info",
            "swap",
            f"{human_bytes(memory.swap)} swapped out",
            f"{human_bytes(memory.swap)} of the process's memory is in swap, against "
            f"{human_bytes(memory.rss)} resident. Touching it costs a disk read.",
        )
    ]


@_emits("major-faults")
def _major_faults(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    major = _mean(s.process.major_fault_rate for s in snaps)
    if major is None or major < MAJOR_FAULT_RATE:
        return []
    return [
        Finding(
            "warning",
            "major-faults",
            f"{major:.0f} major page faults per second",
            f"The process took {major:.0f} major faults per second on average, each a page "
            "read from disk (swap or a file mapping) before the thread could go on.",
        )
    ]


@_emits("rss-growth")
def _rss_growth(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    rss = [s.process.memory.rss for s in snaps]
    span = _span(snaps)
    if span <= 0 or not _rising(rss, RSS_GROWTH_SNAPSHOTS, RSS_GROWTH_BYTES):
        return []
    grown = rss[-1] - rss[0]
    slope = grown / span
    return [
        Finding(
            "info",
            "rss-growth",
            f"RSS grew {human_bytes(grown)} at {human_bytes(round(slope))}/s",
            f"RSS rose in every one of {len(rss)} snapshots over {human_duration(span)}, "
            f"from {human_bytes(rss[0])} to {human_bytes(rss[-1])}, "
            f"{human_bytes(round(slope))} per second. Growth over a short window can be a "
            "cache warming up; watch it over a longer one before calling it a leak.",
        )
    ]


# -- CPU and pressure -----------------------------------------------------


@_emits("cpu-throttled")
def _cpu_throttled(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    out: list[Finding] = []
    last = snaps[-1].process
    throttled = _mean(s.process.cgroup.throttled_percent for s in snaps)
    if throttled is not None and throttled >= THROTTLED_PERCENT:
        quota = last.cgroup.cpu_quota
        out.append(
            Finding(
                "warning",
                "cpu-throttled",
                f"CPU quota throttled {throttled:.0f}% of periods",
                f"The cgroup {last.cgroup.path or '?'} was throttled in {throttled:.0f}% of its "
                f"enforcement periods"
                + (f" under a quota of {quota:g} cores" if quota else "")
                + f"; throttled time so far {human_duration(last.cgroup.throttled_time)}. "
                "Threads wait out the rest of each period once the quota is used up.",
            )
        )
    rate_waits = [t for s in snaps for t in s.threads if t.wait_reason == "WrCpuRateControl"]
    if rate_waits:
        job = last.job
        seen = len({t.tid for t in rate_waits})
        out.append(
            Finding(
                "warning",
                "cpu-throttled",
                "job CPU rate cap throttled it",
                f"{seen} thread{'s' if seen != 1 else ''} were caught waiting for the job's CPU "
                f"rate control (WrCpuRateControl) in {len(rate_waits)} thread snapshots"
                + (f", under a cap of {job.cpu_rate:.2g} cores" if job and job.cpu_rate else "")
                + ". Threads wait out the rest of each interval once the job used its share.",
            )
        )
    return out


@_emits("efficiency-mode")
def _efficiency_mode(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    pr = snaps[-1].process.priority
    if pr is None or not (pr.efficiency_mode or pr.priority_class == "idle"):
        return []
    busy = _mean(s.process.cpu_percent for s in snaps)
    what = "efficiency mode (EcoQoS)" if pr.efficiency_mode else "idle priority class"
    return [
        Finding(
            "warning" if busy is not None and busy >= BUSY_CPU_PERCENT else "info",
            "efficiency-mode",
            f"process runs in {what}",
            f"The process is in {what}"
            + (", at idle priority" if pr.efficiency_mode and pr.priority_class == "idle" else "")
            + (f" while using {busy:.0f}% CPU" if busy is not None else "")
            + ". Windows runs such a process on efficient cores at a low clock and after "
            "everything else, so it can run several times slower. Task Manager's "
            "efficiency mode, a launcher or the program itself may have set it.",
        )
    ]


@_emits("cpu-wait")
def _cpu_wait(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    wait = _mean(s.process.sched_wait_percent for s in snaps)
    if wait is None or wait < SCHED_WAIT_PERCENT:
        return []
    worst = max(
        (t for t in snaps[-1].threads if t.sched_wait_percent is not None),
        key=lambda t: t.sched_wait_percent or 0.0,
        default=None,
    )
    detail = (
        f"The threads spent {wait:.0f}% of wall time (summed over threads) runnable but "
        "waiting for a CPU."
    )
    if worst is not None and worst.sched_wait_percent:
        detail += f" Most in {_label(worst)}: {worst.sched_wait_percent:.0f}%."
    detail += " The machine or the process's CPU set has fewer free CPUs than it wants."
    return [Finding("warning", "cpu-wait", f"{wait:.0f}% CPU wait", detail)]


@_emits("cpu-pressure", "memory-pressure", "io-pressure")
def _pressure(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    out: list[Finding] = []
    cgroup = snaps[-1].process.cgroup
    for code, name, attr in (
        ("cpu-pressure", "CPU", "cpu_pressure"),
        ("memory-pressure", "memory", "memory_pressure"),
        ("io-pressure", "I/O", "io_pressure"),
    ):
        p = getattr(cgroup, attr)
        if p is None:
            continue
        full = p.full_avg10
        if full is not None and full >= PRESSURE_FULL_PERCENT:
            severity: Severity = "critical"
        elif p.some_avg10 >= PRESSURE_SOME_PERCENT:
            severity = "warning"
        else:
            continue
        detail = (
            f"In the last 10 s at least one task of the cgroup {cgroup.path or '?'} was "
            f"stalled on {name} {p.some_avg10:.1f}% of the time"
        )
        if full is not None:
            detail += f", all of its tasks at once {full:.1f}%"
        detail += f" (60 s average {p.some_avg60:.1f}%)."
        out.append(Finding(severity, code, f"{name} pressure {p.some_avg10:.0f}%", detail))
    return out


# -- descriptors, pids, state ---------------------------------------------


@_emits("fds-limit")
def _fds_limit(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    ipc = snaps[-1].ipc
    if ipc is None or ipc.max_fds <= 0:
        return []
    pct = 100.0 * ipc.num_fds / ipc.max_fds
    severity = _near_limit(pct, FDS_WARNING, FDS_CRITICAL)
    if severity is None:
        return []
    counts = ", ".join(f"{kind} {n}" for kind, n in ipc.counts().items())
    return [
        Finding(
            severity,
            "fds-limit",
            f"{ipc.num_fds} of {ipc.max_fds} descriptors in use",
            f"The process has {ipc.num_fds} descriptors open, {pct:.0f}% of its soft "
            f"RLIMIT_NOFILE of {ipc.max_fds}"
            + (f" ({counts})" if counts else "")
            + ". Past the limit open(), socket() and accept() fail with EMFILE.",
        )
    ]


@_emits("handle-growth")
def _handle_growth(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    counts = [s.ipc.num_fds for s in snaps if s.ipc is not None]
    if not _rising(counts, HANDLE_GROWTH_SNAPSHOTS, HANDLE_GROWTH_COUNT):
        return []
    with_types = [s.ipc.handle_types for s in snaps if s.ipc is not None and s.ipc.handle_types]
    what = "handles" if with_types else "descriptors"
    detail = (
        f"The process's {what} rose in every one of {len(counts)} snapshots over "
        f"{human_duration(_span(snaps))}, from {counts[0]:,} to {counts[-1]:,}."
    )
    if len(with_types) >= 2:
        first, latest = with_types[0], with_types[-1]
        grown = sorted(((n - first.get(name, 0), name) for name, n in latest.items()), reverse=True)
        grown = [(d, name) for d, name in grown if d > 0][:3]
        if grown:
            detail += " Most growth: " + ", ".join(f"{name} +{d:,}" for d, name in grown) + "."
    detail += " A steady climb is usually a leak: objects opened and never closed."
    return [Finding("info", "handle-growth", f"{what} grew by {counts[-1] - counts[0]:,}", detail)]


@_emits("file-lock-wait")
def _file_lock_wait(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    ipc = snaps[-1].ipc
    out: list[Finding] = []
    for lock in ipc.locks if ipc is not None else ():
        if not lock.waiting:
            continue
        holder = f"pid {lock.holder}" if lock.holder > 0 else "an unknown process"
        out.append(
            Finding(
                "warning",
                "file-lock-wait",
                f"waiting for a {lock.kind} lock held by {holder}",
                f"The process is blocked on a {lock.mode} {lock.kind} lock of "
                f"{lock.path or lock.inode}, which {holder} holds.",
            )
        )
    return out


@_emits("pids-limit")
def _pids_limit(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    p = snaps[-1].process
    cg = p.cgroup
    if cg.pids_max <= 0:
        return []
    used = max(cg.pids_current, p.num_threads)
    severity = _near_limit(100.0 * used / cg.pids_max, PIDS_WARNING, PIDS_CRITICAL)
    if severity is None:
        return []
    return [
        Finding(
            severity,
            "pids-limit",
            f"{used} of {cg.pids_max} pids in use",
            f"The cgroup {cg.path or '?'} runs {cg.pids_current} tasks (threads count) "
            f"against pids.max {cg.pids_max}; this process has {p.num_threads} threads. "
            "At the limit starting a thread or a process fails.",
        )
    ]


@_emits("process-state")
def _process_state(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    p = snaps[-1].process
    if p.state in ("zombie", "dead"):
        return [
            Finding(
                "critical",
                "process-state",
                f"process is a {p.state}",
                f"The kernel reports pid {p.pid} as {p.state}: it has exited and its parent "
                "has not collected its status.",
            )
        ]
    if p.state in ("stopped", "tracing-stop"):
        return [
            Finding(
                "warning",
                "process-state",
                f"process is {p.state.replace('-', ' ')}",
                f"The kernel reports pid {p.pid} as {p.state}: it runs no code until it is "
                "continued (SIGCONT) or its debugger lets it go.",
            )
        ]
    return []


# -- what could not be checked --------------------------------------------

#: The rules a missing section takes out, for the not-checked finding.
_SECTION_RULES = {
    "attach": "stacks, asyncio, GIL and GC",
    "stacks": "stuck threads, event loops and GIL contention",
    "tasks": "asyncio tasks",
    "gc": "garbage collection",
    "ipc": "descriptors and file locks",
    "children": "child processes",
}


@_emits("not-checked")
def _not_checked(snaps: Sequence[Snapshot], hotspots: Hotspots | None) -> list[Finding]:
    """Sections that failed in every snapshot, so their rules saw nothing."""
    failed = set(snaps[0].errors)
    for s in snaps[1:]:
        failed &= set(s.errors)
    if not failed:
        return []
    last = snaps[-1].errors
    if "attach" in failed:
        return [
            Finding(
                "info",
                "not-checked",
                "limited mode: only OS figures were checked",
                f"sgrud could not read the target's memory, so {_SECTION_RULES['attach']} "
                f"were not checked. {last['attach']}",
            )
        ]
    parts = [
        f"{section} ({_SECTION_RULES.get(section, section)}): {last[section]}"
        for section in sorted(failed)
    ]
    return [
        Finding(
            "info",
            "not-checked",
            f"not checked: {', '.join(sorted(failed))}",
            "These sections failed in every snapshot, so their rules saw nothing: "
            + "; ".join(parts),
        )
    ]


#: The rules :func:`diagnose` runs, in the order findings of one severity come out.
RULES: tuple[Rule, ...] = (
    _wait_deadlock,
    _fds_limit,
    _handle_growth,
    _file_lock_wait,
    _pids_limit,
    _process_state,
    _event_loop_blocked,
    _threads_stuck,
    _gil_contention,
    _gc_rules,
    _memory_limits,
    _oom_kills,
    _swap,
    _major_faults,
    _rss_growth,
    _cpu_throttled,
    _efficiency_mode,
    _cpu_wait,
    _pressure,
    _not_checked,
)


def format_findings(findings: Sequence[Finding]) -> str:
    """Findings as text, one block each, or one line when there are none."""
    if not findings:
        return "nothing found"
    lines = []
    for f in findings:
        lines.append(f"[{f.severity}] {f.title}  ({f.code})")
        lines.append(f"    {f.detail}")
    return "\n".join(lines)


__all__ = [
    "CODES",
    "RULES",
    "SEVERITIES",
    "Finding",
    "Severity",
    "diagnose",
    "format_findings",
    "severity_rank",
]
