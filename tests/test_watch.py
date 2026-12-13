"""The watch condition language and the evaluation loop, driven by synthetic snapshots."""

import json

import pytest

from sgrud.diagnose import Finding
from sgrud.figures import METRICS
from sgrud.models import IPC, GCGeneration, Memory, Process, Snapshot
from sgrud.watch import (
    CaptureWriter,
    ConditionError,
    Trigger,
    parse_condition,
    parse_duration,
    parse_size,
    run_watch,
)


def snap(t: float = 0.0, *, rss: int = 100 << 20, cpu: float | None = 10.0, **changes) -> Snapshot:
    process = Process(
        pid=42,
        exe="python",
        cmdline=("python", "app.py"),
        state="running",
        num_threads=changes.pop("threads", 3),
        memory=Memory(rss=rss, vms=0, peak_rss=0, swap=0, data=0, shared=0),
        user_time=1.0,
        system_time=0.0,
        uptime=10.0,
        cpu_percent=cpu,
    )
    return Snapshot(timestamp=1_700_000_000 + t, process=process, **changes)


class Clock:
    """Reads the timestamp of the snapshot most recently handed out."""

    def __init__(self, snaps):
        self.snaps = snaps
        self.now = 0.0

    def __iter__(self):
        for s in self.snaps:
            self.now = s.timestamp
            yield s

    def __call__(self):
        return self.now


def watch(snaps, *conditions, **options) -> list[Trigger]:
    triggers: list[Trigger] = []
    clock = Clock(snaps)
    run_watch(
        clock, [parse_condition(c) for c in conditions], triggers.append, clock=clock, **options
    )
    return triggers


# -- parsing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("512", 512),
        ("2K", 2048),
        ("2G", 2 << 30),
        ("1.5GiB", 1.5 * (1 << 30)),
        ("100MB", 100 << 20),
    ],
)
def test_sizes(text, value):
    assert parse_size(text) == value


@pytest.mark.parametrize(("text", "value"), [("10", 10), ("10s", 10), ("1.5m", 90), ("2h", 7200)])
def test_durations(text, value):
    assert parse_duration(text) == value


def test_conditions_parse():
    c = parse_condition("rss > 2G")
    assert (c.metric, c.op, c.value, c.duration) == ("rss", ">", 2 << 30, 0.0)
    c = parse_condition("cpu > 90 for 10s")
    assert (c.metric, c.value, c.duration) == ("cpu", 90, 10)
    assert parse_condition("gc_share > 20%").value == 20
    assert parse_condition("fds>1000").value == 1000
    assert parse_condition("threads >= 200").op == ">="
    assert parse_condition("io_read > 10M/s").value == 10 << 20
    c = parse_condition("finding = event-loop-blocked")
    assert (c.code, c.severity, c.needs_findings) == ("event-loop-blocked", "", True)
    assert parse_condition("finding >= warning").severity == "warning"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("rsz > 2G", "valid metrics: children, commit_percent, cpu"),
        ("rss >> 2G", "cannot parse"),
        ("rss > 2X", "invalid size"),
        ("threads > 5%", "unexpected unit"),
        ("cpu > 90 for 10y", "invalid duration"),
        ("finding = no-such-code", "valid codes"),
        ("finding > event-loop-blocked", "compare a finding code"),
        ("", "cannot parse"),
    ],
)
def test_bad_conditions_say_what_is_wrong(text, message):
    with pytest.raises(ConditionError, match=message):
        parse_condition(text)


def test_every_metric_reads_a_bare_snapshot():
    s = snap()
    for metric in METRICS.values():
        value = metric.read(s)
        assert value is None or isinstance(value, float), metric.name


def test_evaluate_reports_the_observed_value():
    holds, observed = parse_condition("rss > 50M").evaluate(snap(rss=100 << 20))
    assert holds and observed == "100.0 MiB"
    # An unknown figure (the first snapshot's CPU) never holds.
    assert parse_condition("cpu < 1").evaluate(snap(cpu=None)) == (False, "unknown")
    assert parse_condition("fds > 10").evaluate(snap(ipc=IPC(num_fds=11)))[0]
    assert not parse_condition("fds > 10").evaluate(snap())[0]


def test_finding_conditions():
    warn = Finding("warning", "gc-time", "30% of time in the GC", "")
    info = Finding("info", "rss-growth", "RSS grew", "")
    s = snap()
    assert parse_condition("finding = gc-time").evaluate(s, [info, warn])[0]
    assert not parse_condition("finding = gc-time").evaluate(s, [info])[0]
    assert parse_condition("finding != gc-time").evaluate(s, [info])[0]
    assert parse_condition("finding >= warning").evaluate(s, [warn])[0]
    assert not parse_condition("finding >= warning").evaluate(s, [info])[0]
    assert not parse_condition("finding >= info").evaluate(s, [])[0]
    assert parse_condition("finding > info").evaluate(s, [warn])[0]


# -- the loop -----------------------------------------------------------------


def test_a_condition_fires_and_then_cools_down():
    snaps = [snap(t, rss=3 << 30) for t in range(10)]
    triggers = watch(snaps, "rss > 2G", cooldown=4)
    assert [t.at - snaps[0].timestamp for t in triggers] == [0, 4, 8]
    assert triggers[0].observed == "3.0 GiB"
    assert [t.number for t in triggers] == [1, 2, 3]


def test_for_needs_the_condition_to_hold_throughout():
    cpus = [95, 95, 50, 95, 95, 95, 95]
    snaps = [snap(t, cpu=c) for t, c in enumerate(cpus)]
    triggers = watch(snaps, "cpu > 90 for 3s")
    # The dip at t=2 restarts the clock, so the first time it has held
    # for three seconds is t=6.
    assert [t.at - snaps[0].timestamp for t in triggers] == [6]


def test_conditions_are_ored_and_each_cools_down_on_its_own():
    snaps = [snap(t, rss=3 << 30, threads=300) for t in range(3)]
    triggers = watch(snaps, "rss > 2G", "threads >= 200", cooldown=60)
    assert [t.condition.text for t in triggers] == ["rss > 2G", "threads >= 200"]


def test_once_and_max_captures_stop_the_loop():
    snaps = [snap(t, rss=3 << 30) for t in range(10)]
    assert len(watch(snaps, "rss > 2G", cooldown=0, once=True)) == 1
    assert len(watch(snaps, "rss > 2G", cooldown=0, max_captures=3)) == 3
    assert len(watch(snaps, "rss > 2G", cooldown=0)) == 10


def test_the_loop_ends_with_the_snapshots():
    assert watch([], "rss > 2G") == []
    assert watch([snap(0)], "rss > 2G") == []


def test_finding_conditions_see_diagnose_over_recent_snapshots():
    calm = GCGeneration(0, 10, 100, 0, 0.1, 5000, rate=5.0, time_share=0.01)
    busy = GCGeneration(0, 10, 100, 0, 0.1, 5000, rate=50.0, time_share=0.5)
    snaps = [snap(0, gc=(calm,)), snap(1, gc=(busy,)), snap(2, gc=(busy,))]
    (trigger,) = watch(snaps, "finding = gc-time", cooldown=60)
    assert trigger.at == snaps[1].timestamp
    assert [f.code for f in trigger.findings] == ["gc-time"]
    (trigger,) = watch(snaps, "finding >= critical", cooldown=60)
    assert trigger.at == snaps[2].timestamp  # the mean share crosses 30% there


def test_a_trigger_carries_the_findings_even_for_a_metric_condition():
    busy = GCGeneration(0, 10, 100, 0, 0.1, 5000, rate=50.0, time_share=0.5)
    (trigger,) = watch([snap(0, rss=3 << 30, gc=(busy,))], "rss > 2G")
    assert [f.code for f in trigger.findings] == ["gc-time"]


def test_no_conditions_is_an_error():
    with pytest.raises(ValueError):
        run_watch([], [], lambda t: None)


# -- writing captures ---------------------------------------------------------


def test_capture_writer_writes_strict_json_text_and_findings(tmp_path):
    lines = []
    writer = CaptureWriter(str(tmp_path / "caps"), None, profile=0, log=lines.append)
    gc = GCGeneration(0, 10, 100, 0, 0.1, 5000, rate=50.0, time_share=0.5)
    snaps = [snap(t, rss=3 << 30, gc=(gc,)) for t in range(3)]
    clock = Clock(snaps)
    count = run_watch(clock, [parse_condition("rss > 2G")], writer, clock=clock, cooldown=0)
    assert count == 3
    assert len(writer.written) == 3 and len(set(writer.written)) == 3
    first = tmp_path / "caps" / writer.written[0].split("caps")[-1].strip("\\/")
    assert first.name.endswith("rss-gt-2G")
    names = sorted(p.name for p in first.iterdir())
    assert names == ["findings.json", "findings.txt", "snapshot.json", "snapshot.txt"]
    data = json.loads((first / "snapshot.json").read_text(encoding="utf-8"))
    assert data["process"]["memory"]["rss"] == 3 << 30
    meta = json.loads((first / "findings.json").read_text(encoding="utf-8"))
    assert meta["condition"] == "rss > 2G" and meta["findings"][0]["code"] == "gc-time"
    assert "observed:  3.0 GiB" in (first / "findings.txt").read_text(encoding="utf-8")
    assert "pid 42" in (first / "snapshot.txt").read_text(encoding="utf-8")
    assert len(lines) == 3 and "rss > 2G (3.0 GiB): captured to" in lines[0]


def test_snapshot_json_refuses_nan():
    from sgrud.recording import snapshot_json

    with pytest.raises(ValueError):
        snapshot_json(snap(cpu=float("nan")))
