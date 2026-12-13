"""Plain text rendering of snapshots, shared by the CLI and usable in tests."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

from .models import (
    IPC,
    Cgroup,
    ChildProcess,
    Frame,
    Job,
    OpenFile,
    Pressure,
    Process,
    Snapshot,
    Task,
    Thread,
)
from .probe import ProbeResult, TypeGrowth

if TYPE_CHECKING:
    # sgrud.profile imports this module.
    from .profile import LineRow


def exe_name(path: str) -> str:
    """The file name of an executable path, from Windows or POSIX alike.

    A recording made on one system may be shown on another.
    """
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def human_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def human_duration(seconds: float | None) -> str:
    """``250.0ms``, ``1m30s``, or ``?`` for an unknown (``None`` or NaN) duration."""
    if seconds is None or math.isnan(seconds):
        return "?"
    if seconds < 1e-3:
        return f"{seconds * 1e6:.0f}µs"
    if seconds < 1:
        return f"{seconds * 1e3:.1f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{sec:02d}s"


def short_path(path: str, keep: int = 2) -> str:
    if not path or path.startswith("<"):
        return path
    parts = path.replace("\\", "/").split("/")
    return "/".join(parts[-keep:]) if len(parts) > keep else path


def percent(value: float | None) -> str:
    return "  -  " if value is None else f"{value:5.1f}"


def format_frames(frames: Iterable[Frame], indent: str = "    ") -> list[str]:
    lines = []
    for f in frames:
        if f.synthetic:
            lines.append(f"{indent}{f.funcname}")
        else:
            lines.append(f"{indent}{f.funcname}  {short_path(f.filename)}:{f.lineno}")
    return lines


def format_thread(t: Thread, *, frames: bool = True, max_frames: int | None = None) -> list[str]:
    head = (
        f"[{t.tid}] {t.name:<16} {t.status.describe():<12} state={t.state} "
        f"cpu={percent(t.cpu_percent)}%  utime={t.user_time:.2f}s stime={t.system_time:.2f}s"
    )
    if t.sched_wait_percent is not None:
        head += f" wait={t.sched_wait_percent:.1f}%"
    if t.syscall is not None:
        head += f"  in {t.syscall.describe()}"
    lines = [head]
    if t.wait_chain is not None:
        lines.append(f"    waits for {t.wait_chain.describe()}")
    if frames:
        shown = t.frames if max_frames is None else t.frames[:max_frames]
        lines.extend(format_frames(shown))
        if max_frames is not None and len(t.frames) > max_frames:
            lines.append(f"    ... {len(t.frames) - max_frames} more")
    return lines


def format_task_tree(snap: Snapshot) -> list[str]:
    children = snap.task_children()
    by_id = {t.id: t for t in snap.tasks}
    lines: list[str] = []

    def label(t: Task) -> str:
        top = t.frames[0].funcname if t.frames else "?"
        chain = " <- ".join(f.funcname for f in t.frames[:4])
        return f"{t.name} (0x{t.id:x}) [tid {t.thread_id}] {chain or top}"

    def walk(t: Task, prefix: str, last: bool, seen: set[int]) -> None:
        branch = "└─ " if last else "├─ "
        lines.append(f"{prefix}{branch}{label(t)}")
        if t.id in seen:
            lines.append(f"{prefix}{'   ' if last else '│  '}(cycle)")
            return
        seen = seen | {t.id}
        kids = children.get(t.id, [])
        for i, k in enumerate(kids):
            walk(k, prefix + ("   " if last else "│  "), i == len(kids) - 1, seen)

    roots = children.get(None, [])
    for i, root in enumerate(roots):
        walk(root, "", i == len(roots) - 1, set())
    if not roots and by_id:
        lines.append("(all tasks are in await cycles)")
    return lines


def human_rate(value: float | None, unit: str = "/s") -> str:
    if value is None:
        return "-"
    if value == 0 or value >= 100:
        return f"{value:.0f}{unit}"
    return f"{value:.1f}{unit}" if value >= 1 else f"{value:.2f}{unit}"


def human_count(n: int) -> str:
    return "?" if n < 0 else f"{n:,}"


def memory_rows(p: Process) -> list[tuple[str, list[tuple[str, str]]]]:
    """Labelled groups of memory figures, leaving out what the platform lacks.

    Each group is ``(label, [(name, value), ...])`` with the first entry
    of a group being the headline figure. Used by the text dump and the TUI.
    """
    m = p.memory
    lim = p.limits

    def group(label: str, *pairs: tuple[str, int | None]) -> tuple[str, list[tuple[str, str]]]:
        return label, [(name, human_bytes(value)) for name, value in pairs if value]

    rows = [
        group(
            "rss",
            ("", m.rss),
            ("peak", m.peak_rss),
            ("anon", m.anon),
            ("file", m.file),
            ("shmem", m.shmem),
        ),
        group("uss", ("", m.uss), ("pss", m.pss), ("swap", m.swap)),
        group("vms", ("", m.vms), ("peak", m.peak_vms), ("data", m.data), ("shared", m.shared)),
        group("brk", ("", m.brk), ("anon mapped", m.anon_mapped), ("huge pages", m.huge)),
    ]
    faults: list[tuple[str, str]] = [
        ("", human_rate(p.fault_rate)),
        ("major", human_rate(p.major_fault_rate)),
        ("total", human_count(p.page_faults)),
    ]
    rows.append(("faults", faults))
    limits: list[tuple[str, str]] = []
    if lim.address_space:
        limits.append(("address space", human_bytes(lim.address_space)))
    if lim.oom_score >= 0:
        limits.append(("oom score", str(lim.oom_score)))
    if p.cpus_allowed:
        limits.append(("cpus", str(p.cpus_allowed)))
    rows.append(("limits", limits))
    rows.append(("cgroup", cgroup_cells(p.cgroup)))
    if p.job is not None:
        rows.append(("job", job_cells(p.job)))
    if p.commit is not None and p.commit.limit:
        pct = p.commit.percent
        rows.append(
            (
                "commit",
                [
                    ("", f"{human_bytes(p.commit.total)} of {human_bytes(p.commit.limit)}"),
                    ("used", f"{pct:.0f}%" if pct is not None else "?"),
                    ("this process", human_bytes(m.data)),
                ],
            )
        )
    return [(label, pairs) for label, pairs in rows if pairs]


def job_cells(job: Job) -> list[tuple[str, str]]:
    """The job object's figures worth a cell, "in a job" alone when it could not be opened."""
    cells: list[tuple[str, str]] = []
    if job.memory_limit:
        cells.append(
            ("memory", f"{human_bytes(job.memory_usage)} of {human_bytes(job.memory_limit)}")
        )
        pct = job.memory_percent
        if pct is not None:
            cells.append(("used", f"{pct:.0f}%"))
    elif job.memory_usage:
        cells.append(("memory", human_bytes(job.memory_usage)))
    if job.process_memory_limit:
        cells.append(("per process", human_bytes(job.process_memory_limit)))
    if job.cpu_rate:
        cells.append(
            ("cpu", f"{job.cpu_rate:.2g} cores" + (" hard cap" if job.cpu_hard_cap else ""))
        )
    elif job.cpu_weight:
        cells.append(("cpu weight", str(job.cpu_weight)))
    if job.process_limit:
        cells.append(("processes", f"{job.active_processes} of {job.process_limit}"))
    elif job.active_processes:
        cells.append(("processes", str(job.active_processes)))
    if job.nested > 1:
        cells.append(("nested", str(job.nested)))
    cells.insert(0, ("", "yes" if cells else "yes, limits not visible"))
    return cells


def cgroup_cells(cg: Cgroup) -> list[tuple[str, str]]:
    """The cgroup figures worth a cell, empty for the root cgroup with nothing to say."""
    cells: list[tuple[str, str]] = []
    if cg.memory_limit:
        cells.append(
            ("memory", f"{human_bytes(cg.memory_usage)} of {human_bytes(cg.memory_limit)}")
        )
        pct = cg.memory_percent
        if pct is not None:
            cells.append(("used", f"{pct:.0f}%"))
        if cg.memory_high:
            cells.append(("high", human_bytes(cg.memory_high)))
    elif cg.memory_usage:
        cells.append(("memory", human_bytes(cg.memory_usage)))
    if cg.cpu_quota:
        cells.append(("cpu", f"{cg.cpu_quota:g} cores"))
    if cg.throttled_percent is not None:
        cells.append(("throttled", f"{cg.throttled_percent:.0f}%"))
    if cg.throttled:
        cells.append(("throttled time", human_duration(cg.throttled_time)))
    if cg.oom_kills > 0:
        cells.append(("oom kills", str(cg.oom_kills)))
    if cg.limit_hits > 0:
        cells.append(("limit hits", str(cg.limit_hits)))
    if cg.high_hits > 0:
        cells.append(("high hits", str(cg.high_hits)))
    if cg.pids_max:
        cells.append(("pids", f"{cg.pids_current} of {cg.pids_max}"))
    elif cg.pids_current:
        cells.append(("pids", str(cg.pids_current)))
    if cells or (cg.path and cg.path != "/"):
        cells.insert(0, ("", cg.path or "?"))
    return cells


def human_bytes_rate(value: float | None) -> str:
    return "-" if value is None else f"{human_bytes(round(value))}/s"


def activity_rows(p: Process) -> list[tuple[str, list[tuple[str, str]]]]:
    """Labelled groups of the process's I/O, context switches, CPU wait and pressure.

    The same shape as :func:`memory_rows`, leaving out what the platform
    lacks: I/O is missing on macOS, CPU wait and pressure are Linux only.
    """
    rows: list[tuple[str, list[tuple[str, str]]]] = []
    if p.io is not None:
        io = p.io
        rows.append(
            (
                "io",
                [
                    ("read", human_bytes_rate(io.read_rate)),
                    ("write", human_bytes_rate(io.write_rate)),
                    ("read calls", human_rate(io.read_count_rate)),
                    ("write calls", human_rate(io.write_count_rate)),
                    ("total read", human_bytes(io.read_bytes)),
                    ("written", human_bytes(io.write_bytes)),
                ],
            )
        )
    if p.ctx_switches >= 0:
        rows.append(
            (
                "switches",
                [("", human_rate(p.ctx_switch_rate)), ("total", human_count(p.ctx_switches))],
            )
        )
    if p.sched_wait is not None:
        wait = "-" if p.sched_wait_percent is None else f"{p.sched_wait_percent:.1f}%"
        rows.append(("cpu wait", [("", wait), ("total", human_duration(p.sched_wait))]))
    cg = p.cgroup
    pressure = [
        (name, pressure_text(value))
        for name, value in (
            ("cpu", cg.cpu_pressure),
            ("memory", cg.memory_pressure),
            ("io", cg.io_pressure),
        )
        if value is not None
    ]
    if pressure:
        rows.append(("pressure", pressure))
    pr = p.priority
    if pr is not None:
        cells = [("", pr.priority_class or "?")]
        if pr.efficiency_mode:
            cells.append(("", "EFFICIENCY MODE"))
        if pr.memory_priority >= 0:
            cells.append(("memory", str(pr.memory_priority)))
        if pr.io_priority:
            cells.append(("io", pr.io_priority))
        rows.append(("priority", cells))
    return rows


def pressure_text(pressure: Pressure) -> str:
    """``some 1.2% full 0.0%``: the 10 second averages of a PSI file."""
    text = f"some {pressure.some_avg10:.1f}%"
    if pressure.full_avg10 is not None:
        text += f" full {pressure.full_avg10:.1f}%"
    return text


def _format_groups(rows: Iterable[tuple[str, list[tuple[str, str]]]]) -> list[str]:
    lines = []
    for label, pairs in rows:
        parts = [f"{name} {value}".strip() for name, value in pairs]
        lines.append(f"{label}={parts[0]}" + "".join(f"  {part}" for part in parts[1:]))
    return lines


def format_memory(p: Process) -> list[str]:
    return _format_groups(memory_rows(p))


def format_activity(p: Process) -> list[str]:
    """The lines of :func:`activity_rows`."""
    return _format_groups(activity_rows(p))


def format_gc(snap: Snapshot) -> list[str]:
    lines = []
    share = snap.gc_time_share
    if share is not None:
        lines.append(f"time in gc {share * 100:.2f}%  {human_rate(snap.gc_rate)} collections")
    for t in snap.collecting:
        lines.append(f"collecting now in thread {t.tid} {t.name}".rstrip())
    for g in snap.gc:
        # The main interpreter's generations keep their short names; a
        # sub-interpreter's are prefixed with its id.
        name = f"gen{g.generation}"
        if g.interpreter_id:
            name = f"interp {g.interpreter_id} {name}"
        line = (
            f"{name}: {g.collections} collections, {g.collected} collected, "
            f"{g.uncollectable} uncollectable, total {human_duration(g.total_duration)}, "
            f"mean {human_duration(g.mean_duration)}, heap {human_count(g.heap_size)}"
        )
        if g.rate is not None and g.time_share is not None:
            line += f", {human_rate(g.rate)}, {g.time_share * 100:.2f}% of time"
        lines.append(line)
        for c in g.history[:3]:
            ago = "" if c.age is None else f"{human_duration(max(c.age, 0.0))} ago, "
            lines.append(
                f"    #{c.index}: {ago}{human_duration(c.duration)} "
                f"collected={human_count(c.collected)} survivors={human_count(c.survivors)} "
                f"heap={human_count(c.heap_size)}"
            )
    return lines


def format_children(children: Iterable[ChildProcess]) -> list[str]:
    """One line per descendant, indented by depth under the target."""
    children = list(children)
    depth = {c.pid: 0 for c in children}
    for c in children:
        depth[c.pid] = depth.get(c.parent_pid, -1) + 1
    lines = []
    for c in children:
        cmd = " ".join(c.cmdline)[:60] or c.name or "?"
        kind = "python" if c.python else "other"
        lines.append(
            f"  {'  ' * depth[c.pid]}[{c.pid}] {kind:<6} {c.state or '?':<8} "
            f"cpu={percent(c.cpu_percent)}%  rss={human_bytes(c.rss)}  "
            f"threads={c.num_threads}  {cmd}"
        )
    return lines


def describe_file(f: OpenFile) -> str:
    """What a descriptor refers to, addresses included for a socket."""
    if f.kind != "socket" or not f.family:
        return f.target
    text = f.family
    if f.local:
        text += f" {f.local}"
    if f.remote:
        text += f" -> {f.remote}"
    if f.status:
        text += f" {status_lower(f.status)}"
    return text


def status_lower(status: str) -> str:
    return status.lower().replace("_", "-")


def ipc_summary(ipc: IPC) -> list[str]:
    """The headline lines of the ipc section: fd usage, shared memory, locks."""
    usage = f"{ipc.num_fds}"
    if ipc.max_fds:
        usage += f" of {ipc.max_fds} ({100 * ipc.num_fds / ipc.max_fds:.0f}%)"
    counts = "  ".join(f"{kind} {n}" for kind, n in ipc.counts().items())
    lines = [f"fds      {usage}   {counts}".rstrip()]
    if ipc.truncated:
        lines[-1] += f"   (first {len(ipc.files)} listed)"
    elif ipc.partial:
        lines[-1] += "   (files and sockets listed)"
    if ipc.handle_types:
        top = list(ipc.handle_types.items())[:8]
        text = "  ".join(f"{name} {n}" for name, n in top)
        if len(ipc.handle_types) > len(top):
            text += f"  +{len(ipc.handle_types) - len(top)} types"
        lines.append(f"handles  {text}")
    shm = [m for m in ipc.mappings if m.kind == "shm"]
    if shm or ipc.semaphores:
        parts = [f"{m.path}{' (deleted)' if m.deleted else ''} {human_bytes(m.size)}" for m in shm]
        if ipc.semaphores:
            parts.append(f"semaphores {ipc.semaphores}")
        lines.append("shared   " + "   ".join(parts))
    for lock in ipc.locks:
        span = "" if lock.start == 0 and lock.end < 0 else f" bytes {lock.start}-{lock.end}"
        if lock.waiting:
            state = f"WAITING for pid {lock.holder}" if lock.holder > 0 else "WAITING"
        else:
            state = "held"
        lines.append(f"lock     {lock.kind} {lock.mode} {lock.path or lock.inode}{span}  {state}")
    return lines


def format_ipc(snap: Snapshot, *, limit: int | None = None) -> list[str]:
    """The ipc section: summary lines, then one line per descriptor."""
    ipc = snap.ipc
    if ipc is None:
        return []
    lines = ipc_summary(ipc)
    waiting: dict[int, str] = {}
    for t in snap.threads:
        if t.syscall is not None and t.syscall.fd >= 0:
            waiting.setdefault(t.syscall.fd, f"thread {t.tid} {t.name} in {t.syscall.name}")
    shown = ipc.files if limit is None else ipc.files[:limit]
    for f in shown:
        fd = "-" if f.fd < 0 else str(f.fd)
        line = f"  {fd:>4} {f.kind:<6} {f.mode or '-':<3} {describe_file(f)}"
        if f.shared_with:
            line += f"  shared with pid {', '.join(map(str, f.shared_with))}"
        if f.fd in waiting:
            line += f"  <- {waiting[f.fd]}".rstrip()
        lines.append(line)
    if limit is not None and len(ipc.files) > limit:
        lines.append(f"  ... {len(ipc.files) - limit} more")
    return lines


def format_snapshot(
    snap: Snapshot,
    *,
    threads: bool = True,
    frames: bool = True,
    tasks: bool = True,
    gc: bool = True,
    children: bool = True,
    ipc: bool = True,
    max_frames: int | None = None,
) -> str:
    p = snap.process
    lines = [
        f"pid {p.pid}  {exe_name(p.exe) or '?'}  {' '.join(p.cmdline)[:80]}",
        f"state={p.state} threads={p.num_threads} uptime={human_duration(p.uptime)} "
        f"cpu={percent(p.cpu_percent)}%  utime={p.user_time:.2f}s stime={p.system_time:.2f}s",
        *format_memory(p),
        *format_activity(p),
    ]
    if threads:
        lines.append("")
        lines.append(f"threads ({len(snap.threads)}):")
        for t in snap.threads:
            lines.extend(format_thread(t, frames=frames, max_frames=max_frames))
    if tasks:
        lines.append("")
        lines.append(f"asyncio tasks ({len(snap.tasks)}):")
        lines.extend(format_task_tree(snap))
    if gc:
        lines.append("")
        lines.append("gc:")
        lines.extend(format_gc(snap))
    if children and snap.children:
        pythons = sum(c.python for c in snap.children)
        lines.append("")
        lines.append(f"children ({len(snap.children)}, {pythons} python):")
        lines.extend(format_children(snap.children))
    if ipc and snap.ipc is not None:
        lines.append("")
        lines.append("ipc:")
        lines.extend(format_ipc(snap))
    for section, err in snap.errors.items():
        lines.append(f"! {section}: {err}")
    return "\n".join(lines)


def format_read_stats(stats: Mapping[str, int | float]) -> str:
    """One line on what reading the target cost, from :meth:`Monitor.read_stats`."""
    reads = int(stats.get("memory_reads", 0))
    if not reads:
        return ""
    text = f"read {human_bytes(int(stats.get('memory_bytes_read', 0)))} in {reads:,} memory reads"
    lookups = stats.get("frame_cache_hits", 0) + stats.get("frame_cache_misses", 0)
    if lookups:
        text += f", frame cache {stats.get('frame_cache_hit_rate', 0):.0f}% hits"
    return text


def format_hotspots(
    rows, *, samples: int, rate: float | None = None, mode: str = "cpu", limit: int = 25
) -> str:
    """Render hotspot rows (see :meth:`sgrud.profile.Hotspots.rows`) as a table."""
    head = f"hotspots ({mode}): {samples} samples"
    if rate:
        head += f" at {rate:.0f}/s"
    lines = [head, f"{'self%':>6} {'total%':>7} {'self':>7} {'total':>7}  function  file"]
    for r in rows[:limit]:
        lines.append(
            f"{r.self_percent:6.1f} {r.total_percent:7.1f} {r.self_samples:7d} "
            f"{r.total_samples:7d}  {r.funcname}  {short_path(r.filename)}"
        )
    if not rows:
        lines.append("(no samples)")
    return "\n".join(lines)


def format_line_hotspots(
    rows: Sequence[LineRow],
    *,
    samples: int,
    rate: float | None = None,
    mode: str = "cpu",
    limit: int = 25,
) -> str:
    """Render line rows (see :meth:`sgrud.profile.Hotspots.line_rows`) as a table."""
    head = f"hot lines ({mode}): {samples} samples"
    if rate:
        head += f" at {rate:.0f}/s"
    lines = [head, f"{'self%':>6} {'self':>7}  line  function"]
    for r in rows[:limit]:
        lines.append(
            f"{r.self_percent:6.1f} {r.self_samples:7d}  "
            f"{short_path(r.filename)}:{r.lineno}  {r.funcname}"
        )
    if not rows:
        lines.append("(no samples)")
    return "\n".join(lines)


def format_type_diff(diffs: Sequence[TypeGrowth], *, limit: int = 20) -> str:
    """Render :func:`sgrud.probe.diff_types` as a table, growth first.

    A ``?`` marks a count that is uncertain because the type was not in
    one of the histograms, see :attr:`~sgrud.probe.TypeGrowth.uncertain`.
    """
    lines = [f"{'change':>12} {'before':>12} {'after':>12}  type"]
    for g in diffs[:limit]:
        mark = " ?" if g.uncertain else ""
        before, after = human_count(g.before), human_count(g.after)
        lines.append(f"{g.delta:>+12,} {before:>12} {after:>12}  {g.name}{mark}")
    if not diffs:
        lines.append("(no type changed)")
    elif len(diffs) > limit:
        lines.append(f"... {len(diffs) - limit} more types changed")
    return "\n".join(lines)


def format_probe(r: ProbeResult) -> str:
    """Render what :func:`sgrud.probe.probe` brought back."""
    thr = "/".join(str(n) for n in r.gc_threshold)
    cnt = "/".join(str(n) for n in r.gc_count)
    if r.tracemalloc_tracing:
        frames = r.tracemalloc_nframes
        tracing = f"tracing, {frames} frame{'s' if frames != 1 else ''}"
    else:
        tracing = "stopped" if r.tracing else "off"
    lines = [
        f"probe of pid {r.pid}: {human_duration(r.elapsed)} in the target, "
        f"{human_duration(r.round_trip)} round trip",
        f"gc        threshold {thr}   count {cnt}   {'enabled' if r.gc_enabled else 'DISABLED'}"
        f"   frozen {human_count(r.gc_frozen)}   garbage {human_count(r.gc_garbage)}",
        f"memory    allocated blocks {human_count(r.allocated_blocks)}   tracemalloc {tracing}",
        f"modules   {human_count(r.modules)}   switch interval {r.switch_interval * 1e3:g}ms   "
        f"cwd {r.cwd}",
        f"threads   {', '.join(r.thread_names)}",
    ]
    if r.tracked >= 0:
        lines.append(f"tracked   {human_count(r.tracked)} objects, most common types:")
        for t in r.types:
            lines.append(f"    {human_count(t.count):>12}  {t.name}")
    if r.tracing:
        lines.append(
            f"tracemalloc  {human_bytes(r.tracemalloc_traced)} traced, "
            f"peak {human_bytes(r.tracemalloc_peak)}, biggest lines:"
        )
        for a in r.allocations:
            lines.append(
                f"    {human_bytes(a.size):>10}  {human_count(a.count):>8} blocks  "
                f"{short_path(a.filename)}:{a.lineno}"
            )
    return "\n".join(lines)
