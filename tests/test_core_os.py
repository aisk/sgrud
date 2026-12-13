"""OS signals: I/O, context switches, CPU wait, pressure, and the cost of the memory reads."""

import dataclasses
import json
import os
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from sgrud import Monitor
from sgrud.format import activity_rows, format_activity, format_snapshot, format_thread
from sgrud.ipc import _linux_mappings, parse_shared_mappings
from sgrud.models import Cgroup, IOCounters, Memory, Pressure, Process
from sgrud.osproc import ThreadStat
from sgrud.osproc.linux import parse_pressure, parse_schedstat


def _process(**overrides):
    fields = dict(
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
    return Process(**(fields | overrides))  # ty: ignore[invalid-argument-type]


def test_parse_schedstat():
    assert parse_schedstat("1234567890 2500000000 812\n") == (1.23456789, 2.5, 812)
    assert parse_schedstat("") is None
    assert parse_schedstat("1 2\n") is None
    assert parse_schedstat("a b c\n") is None


def test_parse_pressure():
    cpu = parse_pressure(
        "some avg10=12.34 avg60=5.00 avg300=1.25 total=98765432\n"
        "full avg10=0.50 avg60=0.10 avg300=0.00 total=1500000\n"
    )
    assert cpu == Pressure(12.34, 5.0, 1.25, 98.765432, 0.5, 0.1, 0.0, 1.5)
    # cpu.pressure before Linux 5.13 has no full line.
    old = parse_pressure("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    assert old is not None and old.full_avg10 is None and old.full_total is None
    assert parse_pressure("") is None
    assert parse_pressure("some avg10=1.00\n") is None


def test_pressure_is_read_from_a_v2_cgroup(tmp_path):
    from sgrud.osproc.linux import _CgroupFiles, _linux_cgroup

    (tmp_path / "cpu.pressure").write_text(
        "some avg10=40.00 avg60=30.00 avg300=20.00 total=5000000\n"
        "full avg10=10.00 avg60=5.00 avg300=1.00 total=1000000\n"
    )
    (tmp_path / "memory.pressure").write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    )
    cg = _linux_cgroup(_CgroupFiles("/box", "", "", "", str(tmp_path)))
    assert cg.cpu_pressure is not None and cg.cpu_pressure.some_avg10 == 40.0
    assert cg.memory_pressure is not None and cg.memory_pressure.full_total == 0.0
    assert cg.io_pressure is None  # no file, PSI off for it
    text = "\n".join(format_activity(_process(cgroup=cg)))
    assert text == "pressure=cpu some 40.0% full 10.0%  memory some 0.0% full 0.0%"


def test_shared_mappings_come_from_the_maps_text():
    maps = """\
00400000-00401000 r--p 00000000 08:01 1234       /usr/bin/python3.15
7f1000000000-7f1000002000 rw-s 00000000 00:1a 77         /dev/shm/psm_abc
7f1000002000-7f1000003000 rw-s 00000000 00:1a 77         /dev/shm/psm_abc
7f1000010000-7f1000011000 rw-s 00000000 00:1a 78         /dev/shm/sem.mp-x (deleted)
7f1000020000-7f1000030000 rw-s 00000000 00:01 9          /memfd:buffer (deleted)
"""
    found = {m.path: m for m in parse_shared_mappings(maps)}
    assert found["/dev/shm/psm_abc"].size == 0x3000 and found["/dev/shm/psm_abc"].kind == "shm"
    assert found["/dev/shm/sem.mp-x"].kind == "sem" and found["/dev/shm/sem.mp-x"].deleted
    assert found["/memfd:buffer"].size == 0x10000
    # Given the text, nothing is read from /proc, which this machine may lack.
    assert _linux_mappings(2**22 - 1, maps) == parse_shared_mappings(maps)


def test_linux_memory_from_the_cached_details():
    from sgrud.osproc.linux import _linux_memory

    status = "VmPeak:\t  20000 kB\nVmHWM:\t 9000 kB\nRssAnon:\t 6000 kB\nRssFile:\t 2000 kB\n"
    mem = SimpleNamespace(rss=8192000, vms=16384000, data=4096, shared=1024)
    rollup = {"Pss": 7000 * 1024, "Private_Clean": 1024, "Private_Dirty": 5 * 1024}
    m = _linux_memory(mem, status, rollup, brk=4096, anon_mapped=8192)
    assert (m.rss, m.peak_rss, m.anon, m.file, m.shmem) == (
        8192000,
        9000 << 10,
        6000 << 10,
        2000 << 10,
        0,
    )
    assert (m.uss, m.pss, m.huge, m.brk, m.anon_mapped) == (6 << 10, 7000 << 10, 0, 4096, 8192)
    assert m.peak_vms == 20000 << 10


def test_memory_details_are_reread_at_a_bounded_duty_cycle(monkeypatch):
    from sgrud.osproc import linux

    # The reads are faked, so the Linux backend runs anywhere.
    monkeypatch.setattr(linux, "_linux_cgroup_files", lambda pid: None)
    backend = linux.LinuxBackend(os.getpid(), psutil.Process())
    reads: list[str] = []
    clock = {"now": 1000.0, "cost": 0.001, "perf": 0.0}

    def read(path):
        reads.append(path.rsplit("/", 1)[-1])
        if path.endswith("maps"):
            clock["perf"] += clock["cost"]  # the read is what takes the time
            return "01000000-01100000 rw-p 00000000 00:00 0          [heap]\n"
        return "Pss:  100 kB\nAnonHugePages:  2048 kB\n"

    monkeypatch.setattr(linux, "_read", read)
    backend._detail.clock = lambda: clock["now"]
    backend._detail.timer = lambda: clock["perf"]

    first = backend.memory_detail()
    assert reads == ["smaps_rollup", "maps"]
    assert first.brk == 0x100000 and first.rollup["AnonHugePages"] == 2048 << 10
    clock["now"] += 0.5
    assert backend.memory_detail() is first and len(reads) == 2
    # The ipc section reuses what the memory figures read, even when due.
    clock["now"] += 0.6
    assert backend.memory_detail(refresh=False) is first and len(reads) == 2
    second = backend.memory_detail()
    assert second is not first and len(reads) == 4

    # A read that took 100 ms keeps the next one 5 s away, not 1 s.
    clock["cost"] = 0.1
    clock["now"] += 1.0
    slow = backend.memory_detail()
    assert backend._detail.cost == pytest.approx(0.1) and len(reads) == 6
    assert linux.memory_detail_interval(0.1) == pytest.approx(5.0)
    clock["now"] += 4.9
    assert backend.memory_detail() is slow
    clock["now"] += 0.2
    assert backend.memory_detail() is not slow and len(reads) == 8
    assert linux.memory_detail_interval(0.0) == linux.MEMORY_DETAIL_INTERVAL


def test_io_and_switches_of_a_real_process(target):
    with Monitor.attach(target.pid) as m:
        first = m.snapshot(stacks=False, tasks=False, gc=False, children=False, ipc=False)
        time.sleep(0.2)
        snap = m.snapshot(stacks=False, tasks=False, gc=False, children=False, ipc=False)
        p = snap.process
        if sys.platform == "darwin":
            assert p.io is None
        else:
            assert first.process.io is not None and first.process.io.read_rate is None
            assert p.io is not None and p.io.read_count > 0
            assert p.io.read_rate is not None and p.io.write_count_rate is not None
        assert p.ctx_switches > 0, p
        assert p.ctx_switch_rate is not None and p.ctx_switch_rate > 0
        if sys.platform.startswith("linux") and p.sched_wait is not None:
            assert p.sched_wait_percent is not None
            busy = next(t for t in snap.threads if t.name == "busy")
            assert busy.timeslices > 0 and busy.timeslice_rate is not None
        text = format_snapshot(snap, frames=False)
        assert "switches=" in text
        if p.io is not None:
            assert "io=read " in text
        json.dumps(snap.to_dict(), allow_nan=False)
        m.reset_rates()
        again = m.snapshot(stacks=False, tasks=False, gc=False, children=False, ipc=False).process
        assert again.ctx_switch_rate is None
        assert again.io is None or again.io.read_rate is None


def test_cpu_wait_and_switches_from_per_thread_scheduler_figures(monkeypatch):
    """What Linux reports per thread, fed to a monitor on any platform."""
    with Monitor.attach(os.getpid()) as m:
        figures = {101: (0.5, 100), 102: (2.0, 40)}

        def threads(*, syscalls=True):
            return {
                tid: ThreadStat(tid, f"t{tid}", "sleeping", 0.0, 0.0, "", wait, slices)
                for tid, (wait, slices) in figures.items()
            }

        real_process = m._stats.process
        monkeypatch.setattr(m._stats, "threads", threads)
        monkeypatch.setattr(
            m._stats, "process", lambda: dataclasses.replace(real_process(), ctx_switches=-1)
        )
        sections = dict(stacks=False, tasks=False, gc=False, children=False, ipc=False)
        first = m.snapshot(**sections)
        assert first.process.sched_wait == pytest.approx(2.5)
        assert first.process.ctx_switches == 140
        assert first.process.sched_wait_percent is None and first.process.ctx_switch_rate is None
        assert all(t.sched_wait_percent is None for t in first.threads)

        time.sleep(0.5)
        # Thread 101 waited 0.25 s more, 102 exited and 103 is new.
        figures = {101: (0.75, 150), 103: (9.0, 7)}
        snap = m.snapshot(**sections)
        p = snap.process
        t101, t103 = snap.thread(101), snap.thread(103)
        assert t101 is not None and t103 is not None
        assert t101.sched_wait_percent == pytest.approx(50.0, rel=0.2)
        assert t101.timeslice_rate == pytest.approx(100.0, rel=0.2)
        assert t103.sched_wait_percent is None and t103.timeslices == 7
        # Only threads seen in both count towards the rates.
        assert p.sched_wait_percent == pytest.approx(t101.sched_wait_percent)
        assert p.ctx_switch_rate == pytest.approx(t101.timeslice_rate)
        assert p.sched_wait == pytest.approx(9.75) and p.ctx_switches == 157
        assert "wait=" in format_thread(t101)[0]
        rows = dict(activity_rows(p))
        assert rows["cpu wait"][1] == ("total", "9.8s")
        assert m._thread_sched.keys() == {101, 103}


def test_activity_rows_leave_out_what_is_unknown():
    assert activity_rows(_process()) == []
    p = _process(
        io=IOCounters(
            read_bytes=3 << 20,
            write_bytes=1024,
            read_count=10,
            write_count=2,
            read_rate=2048.0,
            write_rate=0.0,
            read_count_rate=1.5,
            write_count_rate=None,
        ),
        ctx_switches=1234,
        ctx_switch_rate=250.0,
        sched_wait=1.5,
        sched_wait_percent=12.5,
        cgroup=Cgroup(),
    )
    assert format_activity(p) == [
        "io=read 2.0 KiB/s  write 0 B/s  read calls 1.5/s  write calls -  total read 3.0 MiB"
        "  written 1.0 KiB",
        "switches=250/s  total 1,234",
        "cpu wait=12.5%  total 1.5s",
    ]
