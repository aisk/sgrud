"""The probe: qualified type names, tracemalloc control, unreadable answers, type diffs."""

import importlib
import json
import os
from pathlib import Path

import pytest

from sgrud import SgrudError, TypeGrowth, diff_types
from sgrud.format import format_probe, format_type_diff
from sgrud.probe import ProbeResult, TypeCount

probe_module = importlib.import_module("sgrud.probe")


def _result(types, tracked):
    return ProbeResult(
        pid=1,
        gc_threshold=(2000, 10, 0),
        gc_count=(0, 0, 0),
        gc_enabled=True,
        gc_frozen=0,
        gc_garbage=0,
        allocated_blocks=0,
        modules=0,
        thread_names=(),
        switch_interval=0.005,
        cwd="/",
        elapsed=0.0,
        round_trip=0.0,
        tracked=tracked,
        types=tuple(TypeCount(name, n) for name, n in types),
    )


def test_diff_types_largest_growth_first():
    before = _result([("dict", 100), ("app.Node", 10), ("list", 50), ("gone.Thing", 5)], 165)
    after = _result([("dict", 120), ("app.Node", 510), ("list", 40), ("new.Leak", 30)], 800)
    assert before.types_complete and not after.types_complete
    diffs = diff_types(before, after)
    assert [(g.name, g.delta) for g in diffs] == [
        ("app.Node", 500),
        ("new.Leak", 30),
        ("dict", 20),
        ("gone.Thing", -5),
        ("list", -10),
    ]
    # Absent from a complete histogram means none; from a truncated one, unknown.
    assert not diffs[1].uncertain
    assert diffs[3].uncertain and diffs[3].after == 0
    text = format_type_diff(diffs, limit=3)
    lines = text.splitlines()
    assert lines[1].split() == ["+500", "10", "510", "app.Node"]
    assert lines[-1] == "... 2 more types changed"
    assert format_type_diff(diff_types(before, before)).endswith("(no type changed)")
    assert "?" in format_type_diff([TypeGrowth("x", 1, 0, uncertain=True)])
    with pytest.raises(ValueError, match="type histogram"):
        diff_types(_result([], -1), after)


@pytest.mark.parametrize(
    "content",
    [
        b'{"gc": {"threshold": [1, 2',  # cut short
        b"\xff\xfe not json",
        b'{"allocated_blocks": 1}',  # keys missing
        b'{"gc": {"threshold": "abc"}}',
        b"[1, 2, 3]",
    ],
)
def test_an_unreadable_answer_is_a_sgrud_error(monkeypatch, content):
    def remote_exec(pid, script):
        result = Path(script).with_name("result.json")
        result.write_bytes(content)

    monkeypatch.setattr(probe_module.sys, "remote_exec", remote_exec)
    with pytest.raises(SgrudError, match="probe result"):
        probe_module.probe(os.getpid())


def test_the_script_failing_inside_the_target_is_reported(monkeypatch):
    def remote_exec(pid, script):
        Path(script).with_name("result.json").write_text(json.dumps({"error": "boom"}))

    monkeypatch.setattr(probe_module.sys, "remote_exec", remote_exec)
    with pytest.raises(SgrudError, match="failed inside process \\d+: boom"):
        probe_module.probe(os.getpid())


def test_probe_arguments_are_checked():
    with pytest.raises(ValueError, match="tracemalloc"):
        probe_module.probe(1, tracemalloc="restart")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="nframes"):
        probe_module.probe(1, tracemalloc="start", nframes=0)


def test_probe_names_types_by_module_and_controls_tracemalloc(monitor):
    first = monitor.probe(types=1000)
    names = {t.name for t in first.types}
    # Builtins stay bare, everything else carries its module.
    assert {"dict", "function", "tuple"} <= names
    assert "asyncio.tasks.Task" in names or "_asyncio.Task" in names
    assert not any(n == "Task" for n in names)
    assert not first.tracemalloc_tracing and first.tracemalloc_nframes == 0

    started = monitor.probe(tracemalloc="start", nframes=4)
    assert started.tracemalloc_tracing and started.tracemalloc_nframes == 4
    assert "tracemalloc tracing, 4 frames" in format_probe(started)
    traced = monitor.probe(allocations=5)
    assert traced.tracemalloc_tracing and traced.tracing
    assert 0 < len(traced.allocations) <= 5
    stopped = monitor.probe(tracemalloc="stop")
    # What was traced comes back once more as tracing stops.
    assert stopped.tracing and not stopped.tracemalloc_tracing
    assert "tracemalloc stopped" in format_probe(stopped)
    after = monitor.probe(types=1000)
    assert not after.tracemalloc_tracing and not after.tracing
    json.dumps(after.to_dict())
    # The probes themselves leave objects behind, so something changed.
    assert all(isinstance(g.delta, int) for g in diff_types(first, after))
