"""Aggregate stack samples into per-function hotspot counts.

The aggregator is independent of how samples are obtained and of the
sampling mode: feed it the stacks of a :class:`~sgrud.remote.RawSample`,
which already holds only the threads the mode selects, and read back
sorted rows. It is safe to feed from one thread and read from another.
"""

from __future__ import annotations

import heapq
import math
import threading
import time
from collections import Counter, deque
from collections.abc import Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from operator import itemgetter

from .format import short_path
from .models import Frame, Task

FunctionKey = tuple[str, str]  # (funcname, filename)
StackKey = tuple[FunctionKey, ...]  # outermost function first
LineKey = tuple[str, str, int]  # (funcname, filename, lineno)

#: The marker frame the unwinder inserts where a garbage collection is running.
GC_KEY: FunctionKey = ("<GC>", "~")

#: Where :class:`Hotspots` puts the samples of the rare stacks it folds
#: away to stay under its ``max_stacks``, see :data:`OTHER_STACK`.
OTHER_KEY: FunctionKey = ("<other stacks>", "~")
#: The folded stacks, as one stack of their own.
OTHER_STACK: StackKey = (OTHER_KEY,)
#: The folded stacks that were inside a garbage collection. They keep the
#: marker so :meth:`Hotspots.gc_sites` still counts their samples.
OTHER_GC_STACK: StackKey = (OTHER_KEY, GC_KEY)

#: Distinct stacks a cumulative :class:`Hotspots` keeps before folding the
#: rarest. A deep stack takes a few hundred bytes, so this is tens of
#: megabytes at most, and far more stacks than a flame graph can show.
MAX_STACKS = 50_000


@dataclass(frozen=True, slots=True)
class HotspotRow:
    funcname: str
    filename: str
    #: Samples where this function was the innermost Python frame.
    self_samples: int
    #: Samples where this function appeared anywhere on the stack.
    total_samples: int
    self_percent: float
    total_percent: float

    @property
    def synthetic(self) -> bool:
        return self.filename == "~" or self.funcname.startswith("<")


@dataclass(frozen=True, slots=True)
class LineRow:
    """One source line and the samples in which it was being executed."""

    funcname: str
    filename: str
    lineno: int
    #: Samples in which this was the line of the innermost Python frame.
    self_samples: int
    #: Relative to the samples of the selected thread(s).
    self_percent: float


@dataclass(frozen=True, slots=True)
class GCSite:
    """A function that was running when a garbage collection started."""

    funcname: str
    filename: str
    #: Samples in which a collection triggered from this function was running.
    samples: int
    #: Relative to all samples of the selected threads.
    percent: float


@dataclass(slots=True)
class CallNode:
    """One node of the merged call tree built by :meth:`Hotspots.call_tree`.

    Frame nodes are keyed by ``(funcname, filename)``. When the tree spans
    several threads the root's children are thread nodes keyed by tid.
    """

    name: str
    filename: str
    key: Hashable
    tid: int | None = None
    #: Samples in which this node was on the stack.
    total: int = 0
    #: Samples in which this node was the innermost frame.
    self_samples: int = 0
    children: dict[Hashable, CallNode] = field(default_factory=dict)

    @property
    def synthetic(self) -> bool:
        return self.tid is None and (self.filename == "~" or self.name.startswith("<"))

    def child(self, key: Hashable, name: str, filename: str, tid: int | None = None) -> CallNode:
        node = self.children.get(key)
        if node is None:
            node = self.children[key] = CallNode(name, filename, key, tid)
        return node

    def add_stack(self, stack: StackKey, count: int) -> None:
        """Merge one outermost-first stack seen ``count`` times under this node."""
        self.total += count
        node = self
        for key in stack:
            node = node.child(key, key[0], key[1])
            node.total += count
        node.self_samples += count

    def walk(self, depth: int = 0) -> Iterator[tuple[CallNode, int]]:
        yield self, depth
        for child in self.children.values():
            yield from child.walk(depth + 1)


@dataclass(slots=True)
class _ThreadCounts:
    samples: int = 0
    self_counts: Counter[FunctionKey] = field(default_factory=Counter)
    total_counts: Counter[FunctionKey] = field(default_factory=Counter)
    #: Whole stacks, outermost function first. This is what a flame graph
    #: needs and, unlike the per-function counters, it keeps recursion as is.
    stacks: Counter[StackKey] = field(default_factory=Counter)
    #: The line of the innermost frame that has one, per sample.
    lines: Counter[LineKey] = field(default_factory=Counter)


def _subtract[K](counter: Counter[K], key: K, count: int) -> None:
    counter[key] -= count
    if counter[key] == 0:
        del counter[key]


def _line_key(frames: tuple[Frame, ...]) -> LineKey | None:
    """The line of the innermost frame that has one, leaf frame first.

    Marker frames have no line, so the samples under a ``<native>`` or
    ``<GC>`` marker go to the Python line that called into C or allocated.
    """
    for f in frames:
        if f.lineno is not None:
            return (f.funcname, f.filename, f.lineno)
    return None


class Hotspots:
    """Counts self and total samples per function, per thread.

    ``window`` limits aggregation to the last N seconds; None accumulates
    until reset. Window history is discarded as samples age out, until
    :meth:`freeze` stops the clock once no more samples will come.

    A cumulative aggregation keeps at most ``max_stacks`` distinct whole
    stacks, which a long session over code with many distinct paths
    would otherwise grow without bound. Past that the rarest stacks are
    folded into one ``<other stacks>`` stack per thread (two, when some
    of them were in a garbage collection), so every sample still counts
    in :meth:`call_tree`, :meth:`folded` and :meth:`gc_sites`, only less
    precisely placed. The per-function and per-line counts are kept in
    full. A window needs no cap, since it forgets samples by itself.
    """

    def __init__(self, *, window: float | None = None, max_stacks: int = MAX_STACKS) -> None:
        if window is not None and (window <= 0 or not math.isfinite(window)):
            raise ValueError("window must be finite and positive")
        if max_stacks < 1:
            raise ValueError("max_stacks must be positive")
        self.window = window
        self.max_stacks = max_stacks
        self._history: deque[tuple[float, Counter[tuple[int, StackKey, LineKey | None]]]] = deque()
        self._lock = threading.Lock()
        self._threads: dict[int, _ThreadCounts] = {}
        # Distinct stacks over all threads. Only kept exact, and only needed,
        # in cumulative mode: a window does not count the stacks it expires.
        self._distinct = 0
        # One copy of each function key, shared by every stored stack.
        self._keys: dict[FunctionKey, FunctionKey] = {}
        self.samples = 0
        self.started = time.monotonic()
        self.first_sample_at: float | None = None
        self.last_sample_at: float | None = None
        self._frozen_at: float | None = None

    def reset(self) -> None:
        with self._lock:
            self._threads.clear()
            self._history.clear()
            self._distinct = 0
            self._keys.clear()
            self.samples = 0
            self.started = time.monotonic()
            self.first_sample_at = self.last_sample_at = None
            self._frozen_at = None

    def freeze(self) -> None:
        """Keep the window where it is: the sampler stopped for good.

        Without this a window would go on expiring and a target that
        exited would lose its last profile to the passing time.
        """
        with self._lock:
            if self._frozen_at is None:
                self._frozen_at = time.monotonic()

    def _now(self) -> float:
        return self._frozen_at if self._frozen_at is not None else time.monotonic()

    def add(self, stacks: Mapping[int, tuple[int, object, tuple[Frame, ...]]]) -> None:
        """Record one sample as :meth:`sgrud.remote.RawSample.stacks` returns it."""
        self.add_frames({tid: frames for tid, (_, _, frames) in stacks.items()})

    def add_tasks(self, tasks: Iterable[Task]) -> None:
        """Record one sample of asyncio tasks, see :func:`task_stacks`."""
        self.add_stacks(task_stacks(tasks, task_names=False))

    def add_frames(self, frames_by_tid: Mapping[int, tuple[Frame, ...]]) -> None:
        self.add_stacks(frames_by_tid.items())

    def add_stacks(self, stacks: Iterable[tuple[int, tuple[Frame, ...]]]) -> None:
        """Record one sample given as ``(tid, frames)`` pairs, leaf frame first.

        A thread may contribute several stacks to one sample, as it does in
        ``async`` mode where each task is a stack of its own. Each stack
        counts as one sample of that thread.
        """
        with self._lock:
            self._expire()
            recorded: Counter[tuple[int, StackKey, LineKey | None]] = Counter()
            self.samples += 1
            self.last_sample_at = time.monotonic()
            if self.first_sample_at is None:
                self.first_sample_at = self.last_sample_at
            for tid, frames in stacks:
                if not frames:
                    continue
                counts = self._threads.get(tid)
                if counts is None:
                    counts = self._threads[tid] = _ThreadCounts()
                counts.samples += 1
                leaf = frames[0]
                counts.self_counts[(leaf.funcname, leaf.filename)] += 1
                stack = tuple((f.funcname, f.filename) for f in reversed(frames))
                if stack in counts.stacks:
                    counts.stacks[stack] += 1
                else:
                    # A new stack is rare once a profile warms up, so this
                    # is where the copies of its function keys are shared.
                    keys = self._keys
                    counts.stacks[tuple(keys.setdefault(k, k) for k in stack)] = 1
                    self._distinct += 1
                line = _line_key(frames)
                if line is not None:
                    counts.lines[line] += 1
                if self.window is not None:
                    recorded[(tid, stack, line)] += 1
                # Count each function once per sample so recursion does not
                # inflate its total beyond 100 percent.
                seen: set[FunctionKey] = set()
                for f in frames:
                    key = (f.funcname, f.filename)
                    if key not in seen:
                        seen.add(key)
                        counts.total_counts[key] += 1

            if self.window is not None:
                self._history.append((self.last_sample_at, recorded))
            elif self._distinct > self.max_stacks:
                self._fold()

    def _fold(self) -> None:
        """Fold the rarest stacks into the ``<other stacks>`` ones, holding the lock.

        Folds down to nine tenths of :attr:`max_stacks`, so the next fold
        is thousands of new stacks away rather than one. Only for the
        cumulative mode: a window subtracts expired samples by their exact
        stack, which folding would have removed.
        """
        excess = self._distinct - self.max_stacks * 9 // 10
        candidates = (
            (n, tid, stack)
            for tid, counts in self._threads.items()
            for stack, n in counts.stacks.items()
            if stack[0] != OTHER_KEY
        )
        for n, tid, stack in heapq.nsmallest(excess, candidates, key=itemgetter(0)):
            counts = self._threads[tid]
            del counts.stacks[stack]
            other = OTHER_GC_STACK if GC_KEY in stack else OTHER_STACK
            if other not in counts.stacks:
                self._distinct += 1
            counts.stacks[other] += n
            self._distinct -= 1

    def _expire(self) -> None:
        """Remove expired samples while holding the lock, including idle reads."""
        if self.window is None:
            return
        cutoff = self._now() - self.window
        while self._history and self._history[0][0] <= cutoff:
            _, stacks = self._history.popleft()
            self.samples -= 1
            for (tid, stack, line), n in stacks.items():
                counts = self._threads[tid]
                counts.samples -= n
                _subtract(counts.stacks, stack, n)
                _subtract(counts.self_counts, stack[-1], n)
                if line is not None:
                    _subtract(counts.lines, line, n)
                for key in set(stack):
                    _subtract(counts.total_counts, key, n)
                if counts.samples == 0:
                    del self._threads[tid]

    @property
    def thread_ids(self) -> list[int]:
        with self._lock:
            self._expire()
            return sorted(self._threads)

    def rate(self) -> float:
        """Achieved samples per second, over the window or since the last reset.

        Measured between the first and the last sample counted, so the
        moment right after a reset does not divide by next to nothing.
        """
        with self._lock:
            self._expire()
            if self.window is not None:
                first = self._history[0][0] if self._history else None
            else:
                first = self.first_sample_at
            if first is None or self.last_sample_at is None or self.samples < 2:
                return 0.0
            elapsed = self.last_sample_at - first
            return (self.samples - 1) / elapsed if elapsed > 0 else 0.0

    def rows(
        self,
        *,
        thread: int | None = None,
        sort: str = "self",
        limit: int | None = None,
    ) -> list[HotspotRow]:
        """Sorted hotspot rows for one thread, or merged over all threads.

        ``sort`` is ``"self"`` or ``"total"``. Percentages are relative to the
        number of samples in which the selected thread(s) had a Python stack.
        """
        with self._lock:
            self._expire()
            if thread is None:
                selected = list(self._threads.values())
            else:
                counts = self._threads.get(thread)
                selected = [counts] if counts else []
            self_counts: Counter[FunctionKey] = Counter()
            total_counts: Counter[FunctionKey] = Counter()
            samples = 0
            for counts in selected:
                samples += counts.samples
                self_counts.update(counts.self_counts)
                total_counts.update(counts.total_counts)
        if samples == 0:
            return []
        rows = [
            HotspotRow(
                funcname=key[0],
                filename=key[1],
                self_samples=self_counts.get(key, 0),
                total_samples=total,
                self_percent=100.0 * self_counts.get(key, 0) / samples,
                total_percent=100.0 * total / samples,
            )
            for key, total in total_counts.items()
        ]
        if sort == "total":
            rows.sort(key=lambda r: (-r.total_samples, -r.self_samples, r.funcname))
        else:
            rows.sort(key=lambda r: (-r.self_samples, -r.total_samples, r.funcname))
        return rows[:limit] if limit is not None else rows

    def line_rows(self, *, thread: int | None = None, limit: int | None = None) -> list[LineRow]:
        """Source lines by self samples, for one thread or merged over all threads.

        A sample counts for the line of its innermost frame that has one,
        so the time under a ``<native>`` or ``<GC>`` marker goes to the
        line that called into C or triggered the collection. Percentages
        are relative to the samples of the selected thread(s), as in
        :meth:`rows`. Ties are ordered by file and line.
        """
        with self._lock:
            self._expire()
            if thread is None:
                selected = list(self._threads.values())
            else:
                counts = self._threads.get(thread)
                selected = [counts] if counts else []
            lines: Counter[LineKey] = Counter()
            samples = 0
            for counts in selected:
                samples += counts.samples
                lines.update(counts.lines)
        if samples == 0:
            return []
        rows = [
            LineRow(func, filename, lineno, n, 100.0 * n / samples)
            for (func, filename, lineno), n in lines.items()
        ]
        rows.sort(key=lambda r: (-r.self_samples, r.filename, r.lineno, r.funcname))
        return rows[:limit] if limit is not None else rows

    def gc_sites(
        self, *, thread: int | None = None, limit: int | None = None
    ) -> tuple[int, int, list[GCSite]]:
        """Where garbage collections were triggered from.

        Returns ``(gc_samples, samples, sites)``: how many samples of the
        selected thread(s) were inside a collection, how many samples there
        were in all, and the functions the collections interrupted, most
        frequent first. The triggering function is the frame right outside
        the ``<GC>`` marker, so this answers which allocation sites make the
        collector run. Needs the monitor's ``gc_markers`` option, the default.
        """
        with self._lock:
            self._expire()
            if thread is None:
                selected = list(self._threads.values())
            else:
                counts = self._threads.get(thread)
                selected = [counts] if counts else []
            samples = sum(c.samples for c in selected)
            by_site: Counter[FunctionKey] = Counter()
            gc_samples = 0
            for c in selected:
                for stack, n in c.stacks.items():
                    try:
                        i = stack.index(GC_KEY)
                    except ValueError:
                        continue
                    gc_samples += n
                    by_site[stack[i - 1] if i else ("<no Python frame>", "~")] += n
        sites = [
            GCSite(key[0], key[1], n, 100.0 * n / samples) for key, n in by_site.most_common(limit)
        ]
        return gc_samples, samples, sites

    def _stacks(self, thread: int | None) -> list[tuple[int, dict[StackKey, int]]]:
        with self._lock:
            self._expire()
            if thread is None:
                return [(tid, dict(c.stacks)) for tid, c in sorted(self._threads.items())]
            counts = self._threads.get(thread)
            return [(thread, dict(counts.stacks))] if counts else []

    def call_tree(
        self, *, thread: int | None = None, names: Mapping[int, str] | None = None
    ) -> CallNode:
        """Merge the sampled stacks into one tree, outermost functions first.

        With ``thread`` set the root's children are that thread's outermost
        functions. Otherwise the root has one child per thread, labelled
        from ``names`` when given, so threads sit side by side in a flame
        graph instead of having their stacks mixed together.
        """
        if thread is None:
            root = CallNode("all threads", "", None)
            for tid, stacks in self._stacks(None):
                node = root.child(tid, _thread_label(tid, names), "", tid)
                for stack, count in stacks.items():
                    node.add_stack(stack, count)
                root.total += node.total
            return root
        root = CallNode(_thread_label(thread, names), "", None, thread)
        for _, stacks in self._stacks(thread):
            for stack, count in stacks.items():
                root.add_stack(stack, count)
        return root

    def folded(
        self, *, thread: int | None = None, names: Mapping[int, str] | None = None
    ) -> list[str]:
        """Collapsed stacks in the ``a;b;c count`` format of flamegraph.pl.

        Without a ``thread`` filter each line starts with the thread label,
        so the resulting graph shows threads side by side like the TUI.
        """
        lines = []
        for tid, stacks in self._stacks(thread):
            prefix = [] if thread is not None else [_thread_label(tid, names).replace(";", ",")]
            for stack, count in sorted(stacks.items()):
                parts = prefix + [_folded_frame(name, filename) for name, filename in stack]
                lines.append(f"{';'.join(parts)} {count}")
        return lines


def task_stacks(
    tasks: Iterable[Task], *, task_names: bool = True
) -> list[tuple[int, tuple[Frame, ...]]]:
    """Join asyncio tasks into linear stacks, one per innermost task.

    A task that no other task awaits through is a leaf. Its stack is its own
    coroutine frames, a synthetic ``<task NAME>`` marker, then the frames of
    the task awaiting it, and so on up to a root task. This mirrors what the
    ``profiling.sampling`` module does in async-aware mode, so a flame graph
    shows ``main -> gather -> worker`` even though the worker task runs on no
    thread's stack. Returns ``(thread_id, frames)`` pairs, leaf frame first.
    A task awaited by several tasks follows the first of them.
    ``task_names=False`` uses stable markers for aggregate hotspot counts.
    """
    by_id = {t.id: t for t in tasks}
    awaiting: set[int] = set()
    for t in by_id.values():
        awaiting.update(p for p in t.parent_ids if p in by_id)
    stacks: list[tuple[int, tuple[Frame, ...]]] = []
    for leaf in by_id.values():
        if leaf.id in awaiting:
            continue
        frames: list[Frame] = []
        seen: set[int] = set()
        task: Task | None = leaf
        while task is not None and task.id not in seen:
            seen.add(task.id)
            frames.extend(task.frames)
            # Instance names often contain an ever-increasing task number.
            # Aggregation uses a stable boundary so finished tasks do not
            # leave a distinct stack behind for every request.
            marker = f"<task {task.name}>" if task_names else "<task>"
            frames.append(Frame(marker, "~"))
            parents = [by_id[p] for p in task.parent_ids if p in by_id]
            task = parents[0] if parents else None
        stacks.append((leaf.thread_id, tuple(frames)))
    return stacks


def _thread_label(tid: int, names: Mapping[int, str] | None) -> str:
    name = names.get(tid) if names else None
    return f"{name} [{tid}]" if name else f"thread {tid}"


def _folded_frame(name: str, filename: str) -> str:
    if filename == "~" or name.startswith("<"):
        return name
    return f"{name} ({short_path(filename)})".replace(";", ",")
