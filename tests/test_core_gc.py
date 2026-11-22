"""GC tracking: unknown figures stay JSON safe, and sub-interpreters are tracked too."""

import json
import time

import pytest
from conftest import spawn_target

from sgrud import Monitor
from sgrud.format import format_gc
from sgrud.models import Memory, Process, Snapshot
from sgrud.monitor import _GCTracker
from sgrud.remote import GCRecord, build_gc


def _record(gen, index, *, interp=0, collected=0, duration=0.0, ts=0):
    return GCRecord(
        generation=gen,
        interpreter_id=interp,
        index=index,
        started_at=ts,
        stopped_at=ts + 1,
        collected=collected,
        uncollectable=0,
        candidates=0,
        duration=duration,
        heap_size=10,
    )


def _snapshot(gc):
    process = Process(
        pid=1,
        exe="python",
        cmdline=(),
        state="sleeping",
        num_threads=1,
        memory=Memory(rss=0, vms=0, peak_rss=0, swap=0, data=0, shared=0),
        user_time=0.0,
        system_time=0.0,
        uptime=0.0,
        cpu_percent=None,
    )
    return Snapshot(timestamp=0.0, process=process, gc=gc)


def _ready(proc):
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line.strip() == b"READY", line


def test_a_record_gap_is_unknown_not_nan():
    # Collections 7 and 9 survive, 8 was overwritten: 7 has no predecessor
    # and neither has 9, and no clock reading means no ages.
    gens = build_gc([_record(0, 7, duration=0.7), _record(0, 9, duration=0.9)])
    history = gens[0].history
    assert [c.index for c in history] == [9, 7]
    assert [c.duration for c in history] == [None, None]
    assert [c.collected for c in history] == [-1, -1]
    assert all(c.age is None for c in history)
    snap = _snapshot(gens)
    json.dumps(snap.to_dict(), allow_nan=False)
    text = "\n".join(format_gc(snap))
    assert "#9: ? collected=?" in text


def test_a_gc_heavy_target_dumps_as_strict_json():
    proc = spawn_target("--gc-heavy")
    try:
        _ready(proc)
        with Monitor.attach(proc.pid) as m:
            m.snapshot(stacks=False, tasks=False, children=False, ipc=False)
            gaps = False
            deadline = time.monotonic() + 10
            while not gaps and time.monotonic() < deadline:
                time.sleep(0.3)
                snap = m.snapshot()
                # Hundreds of young collections a second against a ring of 11.
                gaps = any(c.duration is None for c in snap.gc[0].history)
                json.dumps(snap.to_dict(), allow_nan=False)
            assert gaps, snap.gc[0].history
            assert snap.gc[0].rate is not None and snap.gc[0].rate > 50
    finally:
        proc.kill()
        proc.wait()


def test_tracker_keeps_interpreters_apart_and_forgets_destroyed_ones():
    tracker = _GCTracker()
    first = tracker.update(
        [
            _record(0, 1, collected=1, duration=0.1),
            _record(0, 1, interp=2, collected=5, duration=0.5),
            _record(0, 2, interp=2, collected=9, duration=0.7),
        ],
        now=1.0,
        now_ns=10,
    )
    # The main interpreter's three generations first, then interpreter 2's.
    assert [(g.interpreter_id, g.generation) for g in first] == [
        (0, 0),
        (0, 1),
        (0, 2),
        (2, 0),
        (2, 1),
        (2, 2),
    ]
    assert (first[0].collections, first[3].collections) == (1, 2)
    # Same generation and index in two interpreters are two collections.
    assert [c.collected for c in first[3].history] == [4, 5]
    assert all(c.interpreter_id == 2 for c in first[3].history)
    snap = _snapshot(first)
    assert snap.gc_interpreters == (0, 2)
    assert [g.generation for g in snap.gc_generations(2)] == [0, 1, 2]
    assert snap.gc_time_share is None

    second = tracker.update(
        [
            _record(0, 3, collected=3, duration=0.3),
            _record(0, 4, interp=2, collected=12, duration=1.1),
        ],
        now=3.0,
        now_ns=20,
    )
    snap = _snapshot(second)
    main, sub = snap.gc_generations(0)[0], snap.gc_generations(2)[0]
    assert main.rate == pytest.approx(1.0) and main.time_share == pytest.approx(0.1)
    assert sub.rate == pytest.approx(1.0) and sub.time_share == pytest.approx(0.2)
    # Both collectors' time counts, as CPU time of parallel threads would.
    assert snap.gc_time_share == pytest.approx(0.3)
    assert snap.gc_rate == pytest.approx(2.0)
    text = "\n".join(format_gc(snap))
    assert "gen0: 3 collections" in text and "interp 2 gen0: 4 collections" in text

    # Interpreter 2 is gone: nothing of it is kept, the main one stays.
    third = tracker.update([], now=4.0, now_ns=30)
    assert {g.interpreter_id for g in third} == {0}
    assert [c.index for c in third[0].history] == [3, 1]
    assert (2, 0) not in tracker._records and (2, 0) not in tracker._prev


def test_sub_interpreter_collections_are_tracked():
    proc = spawn_target("--subinterpreter")
    try:
        _ready(proc)
        with Monitor.attach(proc.pid) as m:
            deadline = time.monotonic() + 10
            while True:
                snap = m.snapshot(stacks=False, tasks=False, children=False, ipc=False)
                subs = [i for i in snap.gc_interpreters if i != 0]
                if subs and snap.gc_generations(subs[0])[0].rate:
                    break
                assert time.monotonic() < deadline, snap.gc
                time.sleep(0.2)
            (sub,) = subs
            young = snap.gc_generations(sub)[0]
            assert young.collections > 0 and young.history and young.rate is not None
            assert all(c.interpreter_id == sub for c in young.history)
            # The main interpreter's generations still come first.
            assert snap.gc[0].interpreter_id == 0 and snap.gc[0].generation == 0
            assert snap.gc_rate is not None and snap.gc_rate >= young.rate
            json.dumps(snap.to_dict(), allow_nan=False)
    finally:
        proc.kill()
        proc.wait()
