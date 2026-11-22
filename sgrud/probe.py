"""Run a small script inside the target to read what memory alone cannot.

Everything else in sgrud reads the target's memory from outside. The
probe is the one exception: it uses :func:`sys.remote_exec` (PEP 768) to
have the target's main thread run a short script at its next safe point,
which writes its findings to a file for sgrud to pick up. That is how the
GC thresholds and counters, the allocator's block count, a histogram of
tracked objects by type and a tracemalloc snapshot become reachable, since
``_Py_DebugOffsets`` exports none of them.

The cost is real: the script runs on the target's main thread, so it
waits for that thread to reach a safe point and takes time from it, a
type histogram walks every tracked object, and a target started with
``-X disable-remote-debug`` refuses it. It is therefore never run unless
asked for explicitly.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Literal

import psutil

from .errors import ProcessExited, SgrudError

#: What the script writes back, as a JSON object.
_SCRIPT = """
import gc, json, os, sys, threading, time
_t0 = time.perf_counter()
_out = {}
try:
    import tracemalloc
    _out["gc"] = {
        "threshold": gc.get_threshold(),
        "count": gc.get_count(),
        "enabled": gc.isenabled(),
        "frozen": gc.get_freeze_count(),
        "garbage": len(gc.garbage),
    }
    _out["allocated_blocks"] = sys.getallocatedblocks()
    _out["modules"] = len(sys.modules)
    _out["threads"] = [t.name for t in threading.enumerate()]
    _out["switch_interval"] = sys.getswitchinterval()
    _out["cwd"] = os.getcwd()
    if TYPES:
        _objects = gc.get_objects()
        # Count by type object, which is cheap, and name the types after.
        _by_type = {}
        for _o in _objects:
            _t = type(_o)
            _by_type[_t] = _by_type.get(_t, 0) + 1
        _counts = {}
        for _t, _n in _by_type.items():
            _module = str(getattr(_t, "__module__", None) or "builtins")
            _qualname = getattr(_t, "__qualname__", _t.__name__)
            _name = _qualname if _module == "builtins" else f"{_module}.{_qualname}"
            _counts[_name] = _counts.get(_name, 0) + _n
        _out["tracked"] = len(_objects)
        _out["types"] = sorted(_counts.items(), key=lambda kv: -kv[1])[:TYPES]
        del _objects, _by_type, _counts
    # Absent when an older sgrud wrote the header.
    _action = globals().get("TRACEMALLOC")
    if _action == "start" and not tracemalloc.is_tracing():
        tracemalloc.start(NFRAMES)
    if tracemalloc.is_tracing():
        _stats = tracemalloc.take_snapshot().statistics("lineno")[:ALLOCATIONS]
        _out["tracemalloc"] = {
            "traced": tracemalloc.get_traced_memory()[0],
            "peak": tracemalloc.get_traced_memory()[1],
            "top": [
                (f.traceback[0].filename, f.traceback[0].lineno, f.size, f.count) for f in _stats
            ],
        }
    if _action == "stop":
        tracemalloc.stop()
    _out["tracing"] = tracemalloc.is_tracing()
    _out["nframes"] = tracemalloc.get_traceback_limit() if _out["tracing"] else 0
except BaseException as _e:
    _out = {"error": f"{type(_e).__name__}: {_e}"}
_out["elapsed"] = time.perf_counter() - _t0
try:
    with open(RESULT + ".tmp", "x") as _f:
        json.dump(_out, _f)
    os.replace(RESULT + ".tmp", RESULT)
except FileNotFoundError:
    pass  # The caller gave up and removed its private directory.
# A caller that timed out left its directory for this script to read and
# marked it abandoned, so removing it falls to the script.
if os.path.exists(ABANDONED):
    import shutil
    shutil.rmtree(os.path.dirname(RESULT), ignore_errors=True)
"""


@dataclass(frozen=True, slots=True)
class TypeCount:
    """How many tracked objects of one type the target holds.

    ``name`` is qualified by the type's module, ``collections.OrderedDict``
    say, so unrelated classes of the same name stay apart. Builtin types
    keep their bare names (``dict``, ``list``).
    """

    name: str
    count: int


@dataclass(frozen=True, slots=True)
class TypeGrowth:
    """How the count of one type changed between two probes, see :func:`diff_types`."""

    name: str
    before: int
    after: int
    #: True when one of the probes did not list the type and listed only
    #: the most common types, so its count there was taken as 0 but may
    #: have been up to the smallest count that histogram did list.
    uncertain: bool = False

    @property
    def delta(self) -> int:
        return self.after - self.before


@dataclass(frozen=True, slots=True)
class Allocation:
    """One line of a tracemalloc snapshot, biggest first."""

    filename: str
    lineno: int
    size: int
    count: int


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """What the target reported about itself."""

    pid: int
    #: ``gc.get_threshold()``.
    gc_threshold: tuple[int, int, int]
    #: ``gc.get_count()``: allocations minus deallocations since the last
    #: collection of each generation, what the thresholds are compared to.
    gc_count: tuple[int, int, int]
    gc_enabled: bool
    #: Objects moved out of the collector's reach with ``gc.freeze()``.
    gc_frozen: int
    #: ``len(gc.garbage)``.
    gc_garbage: int
    #: ``sys.getallocatedblocks()``: blocks the object allocator holds.
    allocated_blocks: int
    #: ``len(sys.modules)``.
    modules: int
    #: Names from ``threading.enumerate()``.
    thread_names: tuple[str, ...]
    switch_interval: float
    cwd: str
    #: Seconds the script took inside the target.
    elapsed: float
    #: Seconds from asking to the answer arriving.
    round_trip: float
    #: Objects the collector tracks, -1 when no type histogram was asked for.
    tracked: int = -1
    #: The most common types among tracked objects, when asked for.
    types: tuple[TypeCount, ...] = ()
    #: Only when the target has tracemalloc running, or ran it until the
    #: probe stopped it.
    tracemalloc_traced: int = 0
    tracemalloc_peak: int = 0
    allocations: tuple[Allocation, ...] = ()
    #: Whether tracemalloc is tracing in the target once the probe is done,
    #: so after it was started or stopped, and the frames it keeps per
    #: allocation, 0 when it is off.
    tracemalloc_tracing: bool = False
    tracemalloc_nframes: int = 0

    @property
    def tracing(self) -> bool:
        """Whether the probe brought back a tracemalloc snapshot."""
        return self.tracemalloc_peak > 0 or bool(self.allocations)

    @property
    def types_complete(self) -> bool:
        """Whether :attr:`types` lists every type, not just the most common."""
        return self.tracked >= 0 and sum(t.count for t in self.types) >= self.tracked

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def probe(
    pid: int,
    *,
    types: int = 0,
    allocations: int = 10,
    timeout: float = 5.0,
    tracemalloc: Literal["start", "stop"] | None = None,
    nframes: int = 1,
) -> ProbeResult:
    """Run the probe script in ``pid`` and wait for its answer.

    ``types`` is how many entries the type histogram should have, 0 to skip
    it, which also skips walking every tracked object. ``allocations`` is
    how many tracemalloc lines to bring back when the target is tracing.

    ``tracemalloc="start"`` starts tracing in the target, keeping
    ``nframes`` frames of each allocation's traceback, unless it traces
    already. Tracing slows every allocation of the target down and costs
    memory for each live block, so stop it again with ``"stop"``, which
    still brings back what was traced before it stops. The result's
    :attr:`~ProbeResult.tracemalloc_tracing` says where tracing stands.

    Raises SgrudError when the target refuses or does not answer within
    ``timeout`` seconds, which happens when its main thread is stuck in C
    code or the target was started with ``-X disable-remote-debug``, and
    when its answer cannot be read.
    """
    if tracemalloc not in (None, "start", "stop"):
        raise ValueError("tracemalloc must be 'start', 'stop' or None")
    if nframes < 1:
        raise ValueError("nframes must be at least 1")
    if not hasattr(sys, "remote_exec"):
        raise SgrudError("this Python has no sys.remote_exec, so it cannot probe")
    target_uid = None
    if os.name == "posix":
        try:
            target_uid = psutil.Process(pid).uids().effective
        except psutil.NoSuchProcess as e:
            raise ProcessExited(pid) from e
        except psutil.Error:
            pass
        if target_uid is not None and os.geteuid() not in (0, target_uid):
            # Reading its memory may be allowed (CAP_SYS_PTRACE), but the
            # target could not open the script in our private directory.
            raise SgrudError(
                f"cannot probe process {pid}: it runs as another user (uid {target_uid}), "
                "probe it as that user or as root"
            )
    directory = tempfile.mkdtemp(prefix="sgrud-probe-")
    result = os.path.join(directory, "result.json")
    script = os.path.join(directory, "probe.py")
    abandoned = os.path.join(directory, "abandoned")
    started = time.monotonic()
    sent = answered = False
    try:
        with open(script, "x") as f:
            f.write(
                f"TYPES = {int(types)}\nALLOCATIONS = {int(allocations)}\n"
                f"TRACEMALLOC = {tracemalloc!r}\nNFRAMES = {int(nframes)}\n"
                f"RESULT = {result!r}\nABANDONED = {abandoned!r}\n"
            )
            f.write(_SCRIPT)
        # A root inspector may probe an unprivileged target (required on
        # macOS). Give that target access without opening the directory
        # to other users, even under a restrictive inspector umask.
        if target_uid is not None and os.geteuid() == 0:
            os.chown(script, target_uid, -1)
            os.chown(directory, target_uid, -1)
        try:
            sys.remote_exec(pid, script)
        except ProcessLookupError as e:
            raise ProcessExited(pid) from e
        except PermissionError as e:
            raise SgrudError(f"cannot probe process {pid}: {e}") from e
        except RuntimeError as e:
            hint = ""
            if "not enabled" in str(e):
                hint = " (started with -X disable-remote-debug or PYTHON_DISABLE_REMOTE_DEBUG)"
            raise SgrudError(f"process {pid} refused the probe: {e}{hint}") from e
        except OSError as e:
            raise SgrudError(f"cannot probe process {pid}: {e}") from e
        sent = True
        while not os.path.exists(result):
            if time.monotonic() - started > timeout:
                raise SgrudError(
                    f"process {pid} did not run the probe within {timeout:g}s. Its main "
                    "thread may be blocked in C code, or it stopped responding."
                )
            time.sleep(0.005)
        answered = True
        try:
            with open(result, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError as e:  # JSONDecodeError and UnicodeDecodeError alike
            raise SgrudError(f"process {pid} sent back an unreadable probe result: {e}") from e
    finally:
        _release(directory, abandoned, result, pending=sent and not answered)
    round_trip = time.monotonic() - started
    try:
        return parse_result(pid, data, round_trip)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise SgrudError(
            f"process {pid} sent back an incomplete probe result: {type(e).__name__}: {e}"
        ) from e


def parse_result(pid: int, data: Any, round_trip: float) -> ProbeResult:
    """Turn the JSON the probe script wrote into a :class:`ProbeResult`.

    Raises SgrudError for the script's own failure, and KeyError,
    TypeError or ValueError for an answer of the wrong shape.
    """
    if not isinstance(data, dict):
        raise TypeError(f"expected an object, got {type(data).__name__}")
    if "error" in data:
        raise SgrudError(f"the probe failed inside process {pid}: {data['error']}")
    gc = data["gc"]
    trace = data.get("tracemalloc") or {}
    return ProbeResult(
        pid=pid,
        gc_threshold=_triple(gc["threshold"]),
        gc_count=_triple(gc["count"]),
        gc_enabled=bool(gc["enabled"]),
        gc_frozen=int(gc["frozen"]),
        gc_garbage=int(gc["garbage"]),
        allocated_blocks=int(data["allocated_blocks"]),
        modules=int(data["modules"]),
        thread_names=tuple(str(name) for name in data["threads"]),
        switch_interval=float(data["switch_interval"]),
        cwd=str(data["cwd"]),
        elapsed=float(data["elapsed"]),
        round_trip=round_trip,
        tracked=int(data.get("tracked", -1)),
        types=tuple(TypeCount(str(name), int(n)) for name, n in data.get("types", ())),
        tracemalloc_traced=int(trace.get("traced", 0)),
        tracemalloc_peak=int(trace.get("peak", 0)),
        allocations=tuple(
            Allocation(str(filename), int(lineno), int(size), int(count))
            for filename, lineno, size, count in trace.get("top", ())
        ),
        tracemalloc_tracing=bool(data.get("tracing", False)),
        tracemalloc_nframes=int(data.get("nframes", 0)),
    )


def diff_types(before: ProbeResult, after: ProbeResult) -> list[TypeGrowth]:
    """How the type histogram changed from ``before`` to ``after``, for leak hunting.

    Types whose count changed, the largest growth first and the largest
    shrinkage last. Both probes need a type histogram (``types`` > 0);
    give them the same, generous ``types`` so that a type listed in one
    is listed in the other too. One missing from a histogram counts as 0
    there, which is exact when that histogram is complete (see
    :attr:`ProbeResult.types_complete`) and marked
    :attr:`~TypeGrowth.uncertain` when it is not.
    """
    if before.tracked < 0 or after.tracked < 0:
        raise ValueError("both probes need a type histogram, probe with types > 0")
    old = {t.name: t.count for t in before.types}
    new = {t.name: t.count for t in after.types}
    out: list[TypeGrowth] = []
    for name in old.keys() | new.keys():
        growth = TypeGrowth(
            name,
            old.get(name, 0),
            new.get(name, 0),
            uncertain=(name not in old and not before.types_complete)
            or (name not in new and not after.types_complete),
        )
        if growth.delta:
            out.append(growth)
    out.sort(key=lambda g: (-g.delta, g.name))
    return out


def _release(directory: str, abandoned: str, result: str, *, pending: bool) -> None:
    """Remove the probe's directory, unless the target may still need it.

    A target that was sent the script reads it whenever it gets there,
    which may be after the caller gave up (a timeout, Ctrl-C). Then the
    directory is left to the script, which removes it on finding the
    ``abandoned`` mark. When the script has run already (the result is
    there) the directory is the caller's again.
    """
    if pending:
        try:
            with open(abandoned, "x"):
                pass
        except OSError:
            pass
        else:
            if not os.path.exists(result):
                return
    shutil.rmtree(directory, ignore_errors=True)


def _triple(values: Any) -> tuple[int, int, int]:
    a, b, c = (int(v) for v in values)
    return a, b, c
