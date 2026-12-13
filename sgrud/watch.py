"""Watch a target for conditions and capture evidence when one holds.

A condition is a small expression, parsed here without ``eval``::

    METRIC OP VALUE [for DURATION]

``rss > 2G``, ``cpu > 90 for 10s``, ``gc_share > 20%``, ``fds > 1000``,
``threads >= 200``. ``OP`` is one of ``> >= < <= = == !=``. Sizes take
``K``, ``M``, ``G`` and ``T`` suffixes (powers of 1024, an optional
``B`` or ``iB`` after them), percentages an optional ``%``, and a
duration ``s``, ``m`` or ``h`` (seconds without one). A condition with
``for`` must hold in every snapshot over that long before it fires.

``finding`` compares against what :func:`sgrud.diagnose.diagnose` reports
over the recent snapshots: ``finding = event-loop-blocked`` holds while
that finding is there, ``finding >= warning`` while any finding at least
that severe is.

:func:`run_watch` is the evaluation loop. It takes the snapshots and the
clock as arguments, so it can be driven by recorded snapshots, and
hands every trigger to a ``capture`` callable; :class:`CaptureWriter`
is the one the command line uses, writing the evidence to a directory.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .diagnose import CODES, SEVERITIES, Finding, diagnose, format_findings, severity_rank
from .errors import SgrudError
from .format import format_snapshot, human_bytes
from .models import Snapshot, ThreadStatus

if TYPE_CHECKING:
    from .monitor import Monitor

type Unit = Literal["bytes", "percent", "count", "rate", "bytes_rate", "seconds"]

#: Snapshots kept for the ``finding`` conditions, which diagnose them as a window.
WINDOW = 10


class ConditionError(SgrudError, ValueError):
    """A ``--when`` expression that does not parse."""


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

_OPS: dict[str, Callable[[float, float], bool]] = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "=": lambda a, b: a == b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}

_EXPR = re.compile(
    r"^\s*(?P<metric>[A-Za-z_][A-Za-z0-9_]*)\s*(?P<op>>=|<=|==|!=|=|>|<)\s*"
    r"(?P<value>[^\s]+?)(?:\s+for\s+(?P<duration>\S+))?\s*$",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"^(?P<number>[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\s*(?P<suffix>[A-Za-z%/]*)$")
_SIZE = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
_DURATION = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}


def parse_size(text: str) -> float:
    """``512``, ``2G``, ``1.5GiB``, ``100MB`` in bytes, powers of 1024."""
    m = _NUMBER.match(text)
    suffix = m["suffix"].lower() if m else ""
    for tail in ("ib", "b"):
        if suffix.endswith(tail) and suffix[: -len(tail)] in _SIZE:
            suffix = suffix[: -len(tail)]
            break
    if m is None or suffix not in _SIZE:
        raise ConditionError(f"invalid size {text!r}, expected a number with K, M, G or T")
    return float(m["number"]) * _SIZE[suffix]


def parse_duration(text: str) -> float:
    """``10``, ``10s``, ``1.5m``, ``2h`` in seconds."""
    m = _NUMBER.match(text)
    if m is None or m["suffix"].lower() not in _DURATION:
        raise ConditionError(f"invalid duration {text!r}, expected a number with s, m or h")
    return float(m["number"]) * _DURATION[m["suffix"].lower()]


def _parse_value(unit: Unit, text: str) -> float:
    if unit in ("bytes", "bytes_rate"):
        return parse_size(text.removesuffix("/s"))
    m = _NUMBER.match(text)
    if m is None:
        raise ConditionError(f"invalid number {text!r}")
    suffix = m["suffix"].lower()
    allowed = {
        "percent": ("", "%"),
        "count": ("",),
        "rate": ("", "/s"),
        "seconds": tuple(_DURATION),
    }[unit]
    if suffix not in allowed:
        raise ConditionError(f"unexpected unit {m['suffix']!r} in {text!r}")
    if unit == "seconds":
        return parse_duration(text)
    return float(m["number"])


def describe_value(unit: Unit, value: float) -> str:
    """A metric's value as a person reads it: ``2.0 GiB``, ``93%``, ``12``."""
    if unit == "bytes":
        return human_bytes(round(value))
    if unit == "bytes_rate":
        return f"{human_bytes(round(value))}/s"
    if unit == "percent":
        return f"{value:.1f}%"
    if unit == "rate":
        return f"{value:.1f}/s"
    if unit == "seconds":
        return f"{value:.0f}s"
    return f"{value:g}"


@dataclass(frozen=True, slots=True)
class Condition:
    """One parsed ``--when`` expression."""

    #: The text it was parsed from.
    text: str
    #: A metric from :data:`METRICS`, or ``finding``.
    metric: str
    op: str
    #: The threshold for a metric, ``None`` for a finding condition.
    value: float | None
    #: Seconds the condition must hold before it fires, 0 for at once.
    duration: float = 0.0
    #: For ``finding``: a code to look for, or a severity to compare with.
    code: str = ""
    severity: str = ""

    @property
    def needs_findings(self) -> bool:
        return self.metric == "finding"

    @property
    def slug(self) -> str:
        """A file name friendly form, ``rss-gt-2G``."""
        words = {">=": "ge", "<=": "le", "==": "eq", "!=": "ne", "=": "eq", ">": "gt", "<": "lt"}
        right = self.code or self.severity or self.text.split(self.op, 1)[1].split()[0]
        raw = f"{self.metric}-{words[self.op]}-{right}"
        return re.sub(r"[^A-Za-z0-9.-]+", "_", raw).strip("_")[:60]

    def evaluate(self, snap: Snapshot, findings: Sequence[Finding] = ()) -> tuple[bool, str]:
        """Whether the condition holds for one snapshot, and the observed value as text.

        A metric the snapshot does not have (``None``, the first
        snapshot's CPU say) never holds.
        """
        if self.metric == "finding":
            if self.code:
                hit = [f for f in findings if f.code == self.code]
                holds = bool(hit) if self.op != "!=" else not hit
                return holds, hit[0].title if hit else "absent"
            # Severities compare most severe highest, critical > warning >
            # info, and no finding at all lowest of all.
            worst = max((len(SEVERITIES) - severity_rank(f.severity) for f in findings), default=0)
            wanted = len(SEVERITIES) - severity_rank(self.severity)
            holds = _OPS[self.op](float(worst), float(wanted))
            shown = (
                min(findings, key=lambda f: severity_rank(f.severity)).severity
                if findings
                else "none"
            )
            return holds, f"{shown} ({len(findings)} finding{'s' if len(findings) != 1 else ''})"
        metric = METRICS[self.metric]
        value = metric.read(snap)
        if value is None:
            return False, "unknown"
        assert self.value is not None
        return _OPS[self.op](value, self.value), describe_value(metric.unit, value)


def parse_condition(text: str) -> Condition:
    """Parse one ``--when`` expression, raising ConditionError with what is wrong."""
    m = _EXPR.match(text)
    if m is None:
        raise ConditionError(
            f"cannot parse {text!r}, expected METRIC OP VALUE [for DURATION] such as 'rss > 2G'"
        )
    metric = m["metric"].lower()
    op = m["op"]
    raw = m["value"]
    duration = parse_duration(m["duration"]) if m["duration"] else 0.0
    if metric == "finding":
        value = raw.lower()
        if value in SEVERITIES:
            return Condition(text, metric, op, None, duration, severity=value)
        if op not in ("=", "==", "!="):
            raise ConditionError(
                f"{text!r}: compare a finding code with = or !=, or use a severity "
                f"({', '.join(SEVERITIES)}) with > >= < <="
            )
        if value not in CODES:
            raise ConditionError(
                f"unknown finding {raw!r}, valid codes: {', '.join(sorted(CODES))}"
            )
        return Condition(text, metric, op, None, duration, code=value)
    if metric not in METRICS:
        raise ConditionError(
            f"unknown metric {m['metric']!r}, valid metrics: {', '.join(sorted(METRICS))}, finding"
        )
    return Condition(text, metric, op, _parse_value(METRICS[metric].unit, raw), duration)


@dataclass(frozen=True, slots=True)
class Trigger:
    """A condition that fired, with what was seen at that moment."""

    condition: Condition
    #: The observed value, as text.
    observed: str
    snapshot: Snapshot
    findings: tuple[Finding, ...]
    #: The clock reading of :func:`run_watch` when it fired.
    at: float
    #: The number of this capture among all of the run's, from 1.
    number: int


@dataclass(slots=True)
class _State:
    since: float | None = None
    last_capture: float | None = None


def run_watch(
    snapshots: Iterable[Snapshot],
    conditions: Sequence[Condition],
    capture: Callable[[Trigger], object],
    *,
    clock: Callable[[], float] = time.monotonic,
    cooldown: float = 60.0,
    max_captures: int | None = None,
    once: bool = False,
    window: int = WINDOW,
) -> int:
    """Evaluate ``conditions`` (OR-ed) over ``snapshots`` and call ``capture`` on triggers.

    A condition fires when it holds in the current snapshot and, with a
    ``for`` duration, has held in every snapshot since at least that
    long ago by ``clock``. It then does not fire again for ``cooldown``
    seconds, whether or not it keeps holding. Several conditions firing
    on the same snapshot are each captured. The loop ends when the
    snapshots do (the target exited), after the first capture with
    ``once``, or after ``max_captures``. Returns the number of captures.

    ``finding`` conditions see the findings of :func:`diagnose` over the
    last ``window`` snapshots, computed only when one is asked for.
    """
    if not conditions:
        raise ValueError("no conditions to watch for")
    limit = 1 if once else max_captures
    if limit is not None and limit <= 0:
        return 0
    states = [_State() for _ in conditions]
    recent: deque[Snapshot] = deque(maxlen=max(window, 1))
    want_findings = any(c.needs_findings for c in conditions)
    captures = 0
    for snap in snapshots:
        now = clock()
        recent.append(snap)
        findings: tuple[Finding, ...] = tuple(diagnose(recent)) if want_findings else ()
        for condition, state in zip(conditions, states, strict=True):
            holds, observed = condition.evaluate(snap, findings)
            if not holds:
                state.since = None
                continue
            if state.since is None:
                state.since = now
            if now - state.since < condition.duration:
                continue
            if state.last_capture is not None and now - state.last_capture < cooldown:
                continue
            state.last_capture = now
            captures += 1
            if not findings and not want_findings:
                findings = tuple(diagnose(recent))
            capture(Trigger(condition, observed, snap, findings, now, captures))
            if limit is not None and captures >= limit:
                return captures
    return captures


# -- writing captures -----------------------------------------------------


def snapshot_json(snap: Snapshot) -> str:
    """A snapshot as strict JSON: no NaN or infinity, which most parsers reject."""
    return json.dumps(snap.to_dict(), default=str, allow_nan=False)


class CaptureWriter:
    """Writes each trigger's evidence into a directory of its own under ``out``.

    The directory is named after the local time and the condition,
    ``20261123-140502-rss-gt-2G``, and holds ``snapshot.json`` (strict
    JSON, the shape of :meth:`Snapshot.to_dict`), ``snapshot.txt``,
    ``findings.txt`` and ``findings.json`` (with the condition and the
    observed value), and ``profile.html``, a flame graph of ``profile``
    seconds of sampling, when ``profile`` is above 0 and ``monitor`` can
    be sampled. Profiling blocks the watch for that long.
    """

    def __init__(
        self,
        out: str,
        monitor: Monitor | None = None,
        *,
        profile: float = 5.0,
        rate: float = 100.0,
        mode: str = "cpu",
        log: Callable[[str], object] = print,
    ):
        self.out = out
        self.monitor = monitor
        self.profile = profile
        self.rate = rate
        self.mode = mode
        self.log = log
        #: Every directory written so far.
        self.written: list[str] = []

    def _directory(self, trigger: Trigger) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(trigger.snapshot.timestamp))
        base = os.path.join(self.out, f"{stamp}-{trigger.condition.slug}")
        path, n = base, 1
        while os.path.exists(path):
            n += 1
            path = f"{base}-{n}"
        os.makedirs(path)
        return path

    def __call__(self, trigger: Trigger) -> str:
        path = self._directory(trigger)
        snap = trigger.snapshot
        with open(os.path.join(path, "snapshot.json"), "w", encoding="utf-8") as f:
            f.write(snapshot_json(snap) + "\n")
        with open(os.path.join(path, "snapshot.txt"), "w", encoding="utf-8") as f:
            f.write(format_snapshot(snap) + "\n")
        meta = {
            "condition": trigger.condition.text,
            "observed": trigger.observed,
            "pid": snap.process.pid,
            "timestamp": snap.timestamp,
            "capture": trigger.number,
            "findings": [dataclasses.asdict(f) for f in trigger.findings],
        }
        with open(os.path.join(path, "findings.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(meta, allow_nan=False, indent=2) + "\n")
        with open(os.path.join(path, "findings.txt"), "w", encoding="utf-8") as f:
            f.write(
                f"condition: {trigger.condition.text}\nobserved:  {trigger.observed}\n\n"
                + format_findings(trigger.findings)
                + "\n"
            )
        note = ""
        if self.profile > 0 and self.monitor is not None and self.monitor.limited is None:
            note = self._profile(os.path.join(path, "profile.html"))
        self.written.append(path)
        self.log(
            f"sgrud: {time.strftime('%H:%M:%S')} {trigger.condition.text} "
            f"({trigger.observed}): captured to {path}{note}"
        )
        return path

    def _profile(self, path: str) -> str:
        """Sample into a flame graph at ``path``, returning a note on what happened."""
        from .export import Recorder
        from .sampler import Sampler

        assert self.monitor is not None
        recorder = Recorder(path, "flamegraph", interval=1 / self.rate, mode=self.mode)
        sampler = Sampler(self.monitor, rate=self.rate, mode=self.mode, recorders=[recorder])
        try:
            with sampler:
                deadline = time.monotonic() + self.profile
                while time.monotonic() < deadline and sampler.exited is None:
                    time.sleep(0.05)
        finally:
            sampler.close()
        if recorder.samples == 0:
            return ", no profile samples"
        return f", {recorder.samples} profile samples"


__all__ = [
    "METRICS",
    "CaptureWriter",
    "Condition",
    "ConditionError",
    "Metric",
    "Trigger",
    "describe_value",
    "parse_condition",
    "parse_duration",
    "parse_size",
    "run_watch",
    "snapshot_json",
]
