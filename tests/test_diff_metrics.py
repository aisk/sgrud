"""sgrud diff and sgrud metrics on synthetic snapshots, no target involved."""

import dataclasses
import json
import urllib.request

from sgrud.cli import main
from sgrud.diagnose import Finding
from sgrud.diff import diff_snapshots, format_diff
from sgrud.format import format_snapshot
from sgrud.metrics import MetricsServer, metric_name, render
from sgrud.models import (
    IPC,
    Commit,
    Frame,
    GCGeneration,
    Job,
    Memory,
    Priority,
    Process,
    SharedMapping,
    Snapshot,
    Syscall,
    Task,
    Thread,
    ThreadStatus,
    WaitChain,
    WaitNode,
)


def process(**changes) -> Process:
    base = Process(
        pid=42,
        exe=r"C:\Python315\python.exe",
        cmdline=("python", "app.py"),
        state="running",
        num_threads=2,
        memory=Memory(rss=100 << 20, vms=0, peak_rss=0, swap=0, data=80 << 20, shared=0),
        user_time=1.0,
        system_time=0.0,
        uptime=10.0,
        cpu_percent=5.0,
    )
    return dataclasses.replace(base, **changes)


def thread(tid: int, name: str, func: str = "work") -> Thread:
    return Thread(
        tid=tid,
        name=name,
        interpreter_id=0,
        status=ThreadStatus.NONE,
        state="waiting",
        user_time=0.0,
        system_time=0.0,
        cpu_percent=0.0,
        frames=(Frame(func, "/srv/app.py", 3),),
    )


def gc(collections: int, heap: int) -> GCGeneration:
    return GCGeneration(0, collections, 0, 0, collections * 0.001, heap)


def task(i: int, func: str) -> Task:
    return Task(id=i, name=f"Task-{i}", thread_id=1, frames=(Frame(func, "/srv/app.py", 9),))


BEFORE = Snapshot(
    timestamp=100.0,
    process=process(),
    threads=(thread(1, "main"), thread(2, "worker")),
    tasks=(task(1, "serve"),),
    gc=(gc(10, 5000),),
    ipc=IPC(num_fds=100, handle_types={"Event": 40, "File": 60}),
)
AFTER = Snapshot(
    timestamp=110.0,
    process=process(
        memory=Memory(rss=150 << 20, vms=0, peak_rss=0, swap=0, data=80 << 20, shared=0),
        user_time=6.0,
        num_threads=2,
    ),
    threads=(thread(1, "main"), thread(3, "pool-1", "fetch")),
    tasks=(task(1, "serve"), task(2, "handle"), task(3, "handle")),
    gc=(gc(25, 9000),),
    ipc=IPC(num_fds=160, handle_types={"Event": 100, "File": 60}),
)


def test_diff_reports_growth_and_threads_that_came_and_went():
    changes = {(c.section, c.name): c for c in diff_snapshots(BEFORE, AFTER)}
    assert changes[("memory", "rss")].change == "+50.0 MiB"
    assert ("memory", "data (private)") not in changes  # unchanged figures are left out
    assert changes[("process", "cpu over the interval")].after == "50.0%"
    assert changes[("threads", "[3] pool-1 at fetch (srv/app.py:3)")].change == "new"
    assert changes[("threads", "[2] worker at work (srv/app.py:3)")].change == "gone"
    assert changes[("tasks", "tasks in handle")].change == "+2"
    assert changes[("gc", "gen0 collections")].delta == 15
    assert changes[("gc", "tracked objects")].change == "+4,000"
    assert changes[("handles", "Event")].change == "+60"
    assert ("handles", "File") not in changes


def test_diff_of_two_processes_counts_threads_by_name():
    other = dataclasses.replace(AFTER, process=dataclasses.replace(AFTER.process, pid=43))
    changes = {(c.section, c.name): c for c in diff_snapshots(BEFORE, other)}
    assert changes[("process", "pid")].after == "43"
    assert ("process", "cpu over the interval") not in changes
    assert changes[("threads", "pool-1")].change == "+1"


def test_format_diff_groups_by_section():
    text = format_diff(BEFORE, AFTER, diff_snapshots(BEFORE, AFTER))
    assert text.startswith("pid 42, 10.0s apart")
    assert "\nmemory:\n" in text and "+50.0 MiB" in text
    assert format_diff(BEFORE, BEFORE, []).endswith("no figure changed")


def test_diff_command_compares_first_and_last_of_one_recording(tmp_path, capsys):
    path = tmp_path / "rec.jsonl"
    path.write_text("\n".join(json.dumps(s.to_dict()) for s in (BEFORE, AFTER)) + "\n")
    assert main(["diff", str(path)]) == 0
    assert "+50.0 MiB" in capsys.readouterr().out
    assert main(["diff", str(path), str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == []


def test_diff_command_needs_two_snapshots(tmp_path, capsys):
    path = tmp_path / "one.json"
    path.write_text(json.dumps(BEFORE.to_dict()))
    assert main(["diff", str(path)]) == 1
    assert "one snapshot" in capsys.readouterr().err


def test_render_exposes_watch_metrics_and_findings():
    findings = [
        Finding("warning", "gc-time", "t", "d"),
        Finding("info", "gc-time", "t", "d"),
        Finding("info", "rss-growth", "t", "d"),
    ]
    text = render(AFTER, findings)
    assert 'sgrud_rss_bytes{pid="42"} 157286400' in text
    assert 'sgrud_cpu_percent{pid="42"} 5' in text
    assert 'sgrud_findings{pid="42",severity="warning"} 1' in text
    assert 'sgrud_findings{pid="42",severity="info"} 2' in text
    assert 'sgrud_finding{pid="42",code="gc-time",severity="warning"} 1' in text
    assert "sgrud_cpu_wait_percent" not in text  # not in the snapshot, not exposed
    assert 'exe="python.exe"' in text
    assert metric_name("io_read") == "sgrud_io_read_bytes_per_second"
    assert text.endswith("\n")


def test_metrics_server_serves_the_latest_text():
    with MetricsServer("127.0.0.1", 0) as server:
        server.update("sgrud_up 1\n")
        host, port = server.address
        with urllib.request.urlopen(f"http://{host}:{port}/metrics", timeout=5) as response:
            assert response.read() == b"sgrud_up 1\n"
            assert response.headers["Content-Type"].startswith("text/plain")


WINDOWS_SNAPSHOT = Snapshot(
    timestamp=1.0,
    process=process(
        job=Job(in_job=True, memory_limit=1 << 30, memory_usage=1 << 29, cpu_rate=2.0, nested=2),
        commit=Commit(total=30 << 30, limit=40 << 30, physical=32 << 30),
        priority=Priority("below-normal", efficiency_mode=True, memory_priority=2),
    ),
    threads=(
        dataclasses.replace(
            thread(1, "main"),
            syscall=Syscall("UserRequest", 6),
            timeslices=12,
            wait_chain=WaitChain(
                (WaitNode("mutex", "owned", "lock"), WaitNode("thread", "blocked", pid=7, tid=8)),
                cycle=True,
            ),
        ),
    ),
    ipc=IPC(
        num_fds=10,
        handle_types={"Event": 6, "Section": 4},
        mappings=(SharedMapping("wnsm_1234", 4096, "shm"),),
        partial=True,
    ),
)


def test_windows_figures_round_trip_through_json():
    data = json.loads(json.dumps(WINDOWS_SNAPSHOT.to_dict()))
    assert Snapshot.from_dict(data) == WINDOWS_SNAPSHOT


def test_windows_figures_are_formatted():
    text = format_snapshot(WINDOWS_SNAPSHOT)
    assert "job=yes  memory 512.0 MiB of 1.0 GiB  used 50%  cpu 2 cores  nested 2" in text
    assert "commit=30.0 GiB of 40.0 GiB  used 75%" in text
    assert "priority=below-normal  EFFICIENCY MODE  memory 2" in text
    assert "in UserRequest" in text
    assert "waits for mutex 'lock' (owned) -> thread 8 of pid 7 (blocked) -> (cycle)" in text
    assert "handles  Event 6  Section 4" in text
    assert "wnsm_1234 4.0 KiB" in text
