"""Compare two snapshots: what grew, what shrank, which threads came and went.

:func:`diff_snapshots` takes an earlier and a later snapshot, of the same
target or of two runs of one program, and returns :class:`Change` rows
grouped by section, leaving out figures that did not change. Rates such
as CPU and page faults are recomputed over the interval between the two
when both snapshots are of the same process, since each snapshot's own
rates only cover the second before it was taken.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .format import human_bytes, human_duration, short_path
from .models import Snapshot, Thread


@dataclass(frozen=True, slots=True)
class Change:
    """One figure in both snapshots, or a thing in only one of them."""

    #: ``process``, ``memory``, ``io``, ``threads``, ``tasks``, ``gc``,
    #: ``handles``, ``children``.
    section: str
    name: str
    #: Display text, "" for a thing missing from that snapshot.
    before: str
    after: str
    #: The numeric difference where there is one, ``None`` otherwise.
    delta: float | None = None
    #: The difference as text: ``+12.0 MiB``, ``+3``, ``new``, ``gone``.
    change: str = ""


def _bytes_delta(n: float) -> str:
    return ("+" if n >= 0 else "-") + human_bytes(int(abs(n)))


def _count_delta(n: float) -> str:
    return f"{n:+,.0f}"


def _row(
    out: list[Change],
    section: str,
    name: str,
    before: float | None,
    after: float | None,
    fmt: Callable[[float], str],
    delta_fmt: Callable[[float], str],
    *,
    keep_zero: bool = False,
) -> None:
    if before is None and after is None:
        return
    if before is not None and after is not None:
        delta = after - before
        if delta == 0 and not keep_zero:
            return
        out.append(Change(section, name, fmt(before), fmt(after), delta, delta_fmt(delta)))
    else:
        out.append(
            Change(
                section,
                name,
                "" if before is None else fmt(before),
                "" if after is None else fmt(after),
            )
        )


def _bytes(n: float) -> str:
    return human_bytes(int(n))


def _count(n: float) -> str:
    return f"{n:,.0f}"


def _thread_label(t: Thread) -> str:
    where = next((f for f in t.frames if not f.synthetic), None)
    text = f"[{t.tid}] {t.name}".rstrip()
    if where is not None:
        text += f" at {where.funcname} ({short_path(where.filename)}:{where.lineno})"
    return text


def diff_snapshots(before: Snapshot, after: Snapshot) -> list[Change]:
    """The changes from ``before`` to ``after``, by section in a fixed order."""
    out: list[Change] = []
    a, b = before.process, after.process
    same = a.pid == b.pid and before.timestamp < after.timestamp
    interval = after.timestamp - before.timestamp
    if a.pid != b.pid:
        out.append(Change("process", "pid", str(a.pid), str(b.pid)))
    if same and interval > 0:
        cpu = (b.user_time + b.system_time - a.user_time - a.system_time) / interval * 100
        out.append(
            Change(
                "process",
                "cpu over the interval",
                "",
                f"{max(cpu, 0.0):.1f}%",
                change=f"over {human_duration(interval)}",
            )
        )
    _row(out, "process", "threads", a.num_threads, b.num_threads, _count, _count_delta)
    _row(
        out, "process", "children", len(before.children), len(after.children), _count, _count_delta
    )
    if a.state != b.state:
        out.append(Change("process", "state", a.state, b.state))

    for name, x, y in (
        ("rss", a.memory.rss, b.memory.rss),
        ("peak rss", a.memory.peak_rss, b.memory.peak_rss),
        ("uss", a.memory.uss, b.memory.uss),
        ("pss", a.memory.pss, b.memory.pss),
        ("vms", a.memory.vms, b.memory.vms),
        ("data (private)", a.memory.data, b.memory.data),
        ("swap", a.memory.swap, b.memory.swap),
        ("anon", a.memory.anon, b.memory.anon),
        ("brk heap", a.memory.brk, b.memory.brk),
        ("anon mapped", a.memory.anon_mapped, b.memory.anon_mapped),
    ):
        if x or y:
            _row(out, "memory", name, x, y, _bytes, _bytes_delta)
    if a.cgroup.memory_limit or b.cgroup.memory_limit:
        _row(
            out,
            "memory",
            "cgroup memory",
            a.cgroup.memory_usage,
            b.cgroup.memory_usage,
            _bytes,
            _bytes_delta,
        )
    if a.job is not None and b.job is not None and (a.job.memory_usage or b.job.memory_usage):
        _row(
            out,
            "memory",
            "job memory",
            a.job.memory_usage,
            b.job.memory_usage,
            _bytes,
            _bytes_delta,
        )
    if a.commit is not None and b.commit is not None:
        _row(out, "memory", "system commit", a.commit.total, b.commit.total, _bytes, _bytes_delta)
    if same:
        _row(out, "memory", "page faults", a.page_faults, b.page_faults, _count, _count_delta)
        _row(out, "memory", "major faults", a.major_faults, b.major_faults, _count, _count_delta)

    if same and a.io is not None and b.io is not None:
        _row(out, "io", "read", a.io.read_bytes, b.io.read_bytes, _bytes, _bytes_delta)
        _row(out, "io", "written", a.io.write_bytes, b.io.write_bytes, _bytes, _bytes_delta)
    if same and a.ctx_switches >= 0 and b.ctx_switches >= 0:
        _row(out, "io", "context switches", a.ctx_switches, b.ctx_switches, _count, _count_delta)

    old = {t.tid: t for t in before.threads}
    new = {t.tid: t for t in after.threads}
    if same:
        for tid in sorted(new.keys() - old.keys()):
            out.append(Change("threads", _thread_label(new[tid]), "", "present", change="new"))
        for tid in sorted(old.keys() - new.keys()):
            out.append(Change("threads", _thread_label(old[tid]), "present", "", change="gone"))
    else:
        names_a = Counter(t.name or "?" for t in before.threads)
        names_b = Counter(t.name or "?" for t in after.threads)
        for name in sorted(names_a.keys() | names_b.keys()):
            _row(
                out,
                "threads",
                name,
                names_a.get(name, 0),
                names_b.get(name, 0),
                _count,
                _count_delta,
            )

    _row(out, "tasks", "asyncio tasks", len(before.tasks), len(after.tasks), _count, _count_delta)
    tasks_a = Counter(_task_where(t.frames) for t in before.tasks)
    tasks_b = Counter(_task_where(t.frames) for t in after.tasks)
    for where in sorted(tasks_a.keys() | tasks_b.keys()):
        _row(
            out, "tasks", where, tasks_a.get(where, 0), tasks_b.get(where, 0), _count, _count_delta
        )

    gens_a = {(g.interpreter_id, g.generation): g for g in before.gc}
    gens_b = {(g.interpreter_id, g.generation): g for g in after.gc}
    for key in sorted(gens_a.keys() & gens_b.keys()):
        ga, gb = gens_a[key], gens_b[key]
        label = f"gen{key[1]}" if not key[0] else f"interp {key[0]} gen{key[1]}"
        _row(
            out, "gc", f"{label} collections", ga.collections, gb.collections, _count, _count_delta
        )
        _row(
            out,
            "gc",
            f"{label} time",
            ga.total_duration,
            gb.total_duration,
            human_duration,
            lambda d: "+" + human_duration(d) if d >= 0 else "-" + human_duration(-d),
        )
        _row(
            out,
            "gc",
            f"{label} uncollectable",
            ga.uncollectable,
            gb.uncollectable,
            _count,
            _count_delta,
        )
    if before.gc and after.gc:
        _row(
            out,
            "gc",
            "tracked objects",
            before.gc[0].heap_size,
            after.gc[0].heap_size,
            _count,
            _count_delta,
        )

    if before.ipc is not None and after.ipc is not None:
        _row(out, "handles", "open", before.ipc.num_fds, after.ipc.num_fds, _count, _count_delta)
        types_a = before.ipc.handle_types or before.ipc.counts()
        types_b = after.ipc.handle_types or after.ipc.counts()
        for name in sorted(types_a.keys() | types_b.keys()):
            _row(
                out,
                "handles",
                name,
                types_a.get(name, 0),
                types_b.get(name, 0),
                _count,
                _count_delta,
            )

    kids_a = {c.pid: c for c in before.children}
    kids_b = {c.pid: c for c in after.children}
    for pid in sorted(kids_b.keys() - kids_a.keys()):
        c = kids_b[pid]
        out.append(Change("children", f"[{pid}] {c.name}", "", "running", change="new"))
    for pid in sorted(kids_a.keys() - kids_b.keys()):
        c = kids_a[pid]
        out.append(Change("children", f"[{pid}] {c.name}", "running", "", change="gone"))
    return out


def _task_where(frames: Sequence) -> str:
    """The coroutine a task is parked in, the key tasks are counted by."""
    for f in frames:
        if not f.synthetic:
            return f"tasks in {f.funcname}"
    return "tasks without frames"


def format_diff(before: Snapshot, after: Snapshot, changes: Sequence[Change]) -> str:
    """The changes as a table, one block per section."""
    a, b = before.process, after.process
    head = (
        f"pid {a.pid} -> pid {b.pid}" if a.pid != b.pid else f"pid {a.pid}"
    ) + f", {human_duration(after.timestamp - before.timestamp)} apart"
    lines = [head]
    if not changes:
        lines.append("no figure changed")
        return "\n".join(lines)
    width = min(max(len(c.name) for c in changes), 60)
    section = None
    for c in changes:
        if c.section != section:
            section = c.section
            lines.append("")
            lines.append(f"{section}:")
        name = c.name if len(c.name) <= width else c.name[: width - 1] + "…"
        lines.append(f"  {name:<{width}}  {c.before:>12}  {c.after:>12}  {c.change}".rstrip())
    return "\n".join(lines)


__all__ = ["Change", "diff_snapshots", "format_diff"]
