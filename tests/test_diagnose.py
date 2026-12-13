"""The diagnose rules, each firing and not firing on synthetic snapshots."""

import dataclasses

import pytest

from sgrud.diagnose import (
    CODES,
    EVENT_LOOP_BLOCKED_SECONDS,
    STUCK_SECONDS,
    Finding,
    diagnose,
    format_findings,
)
from sgrud.models import (
    IPC,
    Cgroup,
    Commit,
    FileLock,
    Frame,
    GCGeneration,
    Job,
    Memory,
    Pressure,
    Priority,
    Process,
    Snapshot,
    Syscall,
    Thread,
    ThreadStatus,
    WaitChain,
    WaitNode,
)
from sgrud.profile import Hotspots

STDLIB = "/usr/lib/python3.15"
APP = "/srv/app.py"


def process(**changes) -> Process:
    memory = changes.pop(
        "memory", Memory(rss=100 << 20, vms=0, peak_rss=0, swap=0, data=0, shared=0)
    )
    base = Process(
        pid=42,
        exe="/usr/bin/python3.15",
        cmdline=("python", "app.py"),
        state="sleeping",
        num_threads=2,
        memory=memory,
        user_time=1.0,
        system_time=0.1,
        uptime=100.0,
        cpu_percent=5.0,
    )
    return dataclasses.replace(base, **changes)


def thread(tid=1, frames=(), status=ThreadStatus.NONE, cpu=0.0, **changes) -> Thread:
    return Thread(
        tid=tid,
        name=changes.pop("name", f"t{tid}"),
        interpreter_id=0,
        status=status,
        state=changes.pop("state", "sleeping"),
        user_time=0.0,
        system_time=0.0,
        cpu_percent=cpu,
        frames=tuple(frames),
        **changes,
    )


def snap(t: float, threads=(), **changes) -> Snapshot:
    return Snapshot(
        timestamp=t, process=changes.pop("process", process()), threads=tuple(threads), **changes
    )


def series(n: int, step: float = 1.0, **kwargs) -> list[Snapshot]:
    return [snap(i * step, **kwargs) for i in range(n)]


def codes(findings: list[Finding]) -> list[str]:
    return [f.code for f in findings]


# -- general --------------------------------------------------------------


def test_no_snapshots_and_a_quiet_target_give_nothing():
    assert diagnose([]) == []
    assert diagnose(series(1)) == []
    assert diagnose(series(5)) == []
    assert format_findings([]) == "nothing found"


def test_findings_are_ordered_most_severe_first_and_codes_are_known():
    p = process(
        state="zombie",
        memory=Memory(rss=10 << 20, vms=0, peak_rss=0, swap=1 << 20, data=0, shared=0),
    )
    findings = diagnose([snap(0, process=p, errors={"gc": "boom"})])
    assert [f.severity for f in findings] == sorted(
        (f.severity for f in findings), key=["critical", "warning", "info"].index
    )
    assert findings[0].code == "process-state"
    assert all(f.code in CODES for f in findings)
    text = format_findings(findings)
    assert "[critical]" in text and "(process-state)" in text


# -- asyncio --------------------------------------------------------------


def loop_frames(*inner: Frame) -> list[Frame]:
    return [
        *inner,
        Frame("BaseEventLoop._run_once", f"{STDLIB}/asyncio/base_events.py", 2030),
        Frame("BaseEventLoop.run_forever", f"{STDLIB}/asyncio/base_events.py", 682),
        Frame("<module>", APP, 1),
    ]


CALLBACK = loop_frames(
    Frame("handler", APP, 10),
    Frame("<native>", "~"),
    Frame("Handle._run", f"{STDLIB}/asyncio/events.py", 94),
)
SELECTING = loop_frames(
    Frame("EpollSelector.select", f"{STDLIB}/selectors.py", 452),
)


def test_event_loop_blocked_in_one_callback_fires():
    snaps = [snap(t, [thread(1, CALLBACK, ThreadStatus.MAIN_THREAD)]) for t in (0, 0.6, 1.2)]
    (finding,) = diagnose(snaps)
    assert finding.code == "event-loop-blocked"
    assert finding.severity == "warning"
    assert "handler" in finding.title
    assert "srv/app.py:10" in finding.detail


def test_event_loop_blocked_names_the_hot_line_from_hotspots():
    snaps = [snap(t, [thread(1, CALLBACK)]) for t in (0, 1, 2)]
    hot = Hotspots()
    for _ in range(3):
        hot.add_frames({1: tuple(CALLBACK)})
    (finding,) = diagnose(snaps, hotspots=hot)
    assert "hottest line" in finding.detail


@pytest.mark.parametrize(
    "frames_by_time",
    [
        # Parked in the selector: the loop is idle.
        [SELECTING, SELECTING, SELECTING],
        # Back in the selector in between.
        [CALLBACK, SELECTING, CALLBACK],
        # Too short a run to say.
        [CALLBACK, CALLBACK],
    ],
)
def test_event_loop_not_blocked(frames_by_time):
    step = EVENT_LOOP_BLOCKED_SECONDS * 0.6
    snaps = [snap(i * step, [thread(1, f)]) for i, f in enumerate(frames_by_time)]
    assert "event-loop-blocked" not in codes(diagnose(snaps))


def test_event_loop_moving_between_lines_is_blocked_only_while_on_cpu():
    other = loop_frames(
        Frame("handler", APP, 11),
        Frame("Handle._run", f"{STDLIB}/asyncio/events.py", 94),
    )
    idle = [snap(t, [thread(1, f, cpu=0.0)]) for t, f in ((0, CALLBACK), (1, other), (2, CALLBACK))]
    assert "event-loop-blocked" not in codes(diagnose(idle))
    busy = [
        snap(t, [thread(1, f, ThreadStatus.ON_CPU, cpu=99.0)])
        for t, f in ((0, CALLBACK), (1, other), (2, CALLBACK))
    ]
    (finding,) = diagnose(busy)
    assert finding.code == "event-loop-blocked"
    assert "busy" in finding.detail


# -- threads --------------------------------------------------------------

LOCKED_A = [Frame("one", APP, 14), Frame("Thread.run", f"{STDLIB}/threading.py", 1000)]
LOCKED_B = [Frame("two", APP, 21), Frame("Thread.run", f"{STDLIB}/threading.py", 1000)]
IDLE_WAIT = [
    Frame("Condition.wait", f"{STDLIB}/threading.py", 359),
    Frame("Event.wait", f"{STDLIB}/threading.py", 655),
    Frame("worker", APP, 30),
]


def stuck_series(*threads_: Thread, n: int = 5) -> list[Snapshot]:
    return [snap(i * STUCK_SECONDS / (n - 1), list(threads_)) for i in range(n)]


def test_one_thread_with_the_same_stack_is_reported_as_info():
    (finding,) = diagnose(stuck_series(thread(1, LOCKED_A)))
    assert (finding.code, finding.severity) == ("thread-stuck", "info")
    assert "srv/app.py:14" in finding.detail


def test_stuck_thread_is_a_warning_when_linux_says_it_never_ran():
    (finding,) = diagnose(stuck_series(thread(1, LOCKED_A, timeslices=7)))
    assert (finding.code, finding.severity) == ("thread-stuck", "warning")
    assert "did not schedule it" in finding.detail


@pytest.mark.parametrize(
    "t",
    [
        thread(1, IDLE_WAIT),  # parked in Event.wait: idle, not stuck
        thread(1, LOCKED_A, ThreadStatus.HAS_GIL),  # holds the GIL
        thread(1, LOCKED_A, cpu=40.0),  # running
        thread(1, LOCKED_A, syscall=Syscall("clock_nanosleep", 230)),  # sleeping
        thread(1, ()),  # no Python stack at all
    ],
)
def test_idle_or_running_threads_are_not_stuck(t):
    assert diagnose(stuck_series(t)) == []


def test_a_stack_that_changes_is_not_stuck():
    snaps = stuck_series(thread(1, LOCKED_A))
    snaps[-2] = snap(snaps[-2].timestamp, [thread(1, LOCKED_B)])
    assert diagnose(snaps) == []


def test_too_short_a_window_is_not_stuck():
    snaps = [snap(t, [thread(1, LOCKED_A)]) for t in (0, STUCK_SECONDS / 2)]
    assert diagnose(snaps) == []


def test_hotspots_that_saw_the_thread_running_clear_it():
    hot = Hotspots()
    for line in range(10):
        hot.add_frames({1: (Frame("one", APP, line),)})
    assert diagnose(stuck_series(thread(1, LOCKED_A)), hotspots=hot) == []


def test_two_threads_in_futex_waits_are_a_possible_deadlock():
    futex = Syscall("futex", 202)
    findings = diagnose(
        stuck_series(
            thread(1, LOCKED_A, syscall=futex),
            thread(2, LOCKED_B, syscall=futex),
            thread(3, [Frame("busy", APP, 5)], ThreadStatus.HAS_GIL, cpu=90.0),
        )
    )
    (finding,) = findings
    assert (finding.code, finding.severity) == ("possible-deadlock", "warning")
    assert "futex" in finding.detail and "t1" in finding.detail and "t2" in finding.detail


def test_threading_lock_frames_corroborate_a_deadlock():
    rlock = [Frame("_RLock.acquire", f"{STDLIB}/threading.py", 170), *LOCKED_A]
    rlock_b = [Frame("_RLock.acquire", f"{STDLIB}/threading.py", 170), *LOCKED_B]
    (finding,) = diagnose(stuck_series(thread(1, rlock), thread(2, rlock_b)))
    assert (finding.code, finding.severity) == ("possible-deadlock", "warning")


def test_uncorroborated_stuck_threads_with_the_gil_free_are_info():
    (finding,) = diagnose(stuck_series(thread(1, LOCKED_A), thread(2, LOCKED_B)))
    assert (finding.code, finding.severity) == ("possible-deadlock", "info")


def test_uncorroborated_stuck_threads_while_another_holds_the_gil_are_just_stuck():
    busy = thread(3, [Frame("busy", APP, 5)], ThreadStatus.HAS_GIL, cpu=90.0)
    (finding,) = diagnose(stuck_series(thread(1, LOCKED_A), thread(2, LOCKED_B), busy))
    assert (finding.code, finding.severity) == ("thread-stuck", "info")
    assert finding.title.startswith("2 threads")


def test_gil_contention():
    waiting = [thread(i, [Frame("spin", APP, 3)], ThreadStatus.GIL_REQUESTED) for i in range(2, 6)]
    holder = thread(1, [Frame("spin", APP, 3)], ThreadStatus.HAS_GIL, cpu=100.0)
    (finding,) = diagnose([snap(t, [holder, *waiting]) for t in (0, 1)])
    assert finding.code == "gil-contention"
    assert "4.0 threads" in finding.title


def test_one_thread_waiting_for_the_gil_is_not_contention():
    waiting = thread(2, [Frame("spin", APP, 3)], ThreadStatus.GIL_REQUESTED)
    holder = thread(1, [Frame("spin", APP, 3)], ThreadStatus.HAS_GIL, cpu=100.0)
    assert diagnose([snap(t, [holder, waiting]) for t in (0, 1)]) == []


# -- GC ---------------------------------------------------------------------


def gen(generation, *, rate=None, share=None, uncollectable=0, interp=0) -> GCGeneration:
    return GCGeneration(
        generation=generation,
        collections=10,
        collected=100,
        uncollectable=uncollectable,
        total_duration=0.1,
        heap_size=5000,
        rate=rate,
        time_share=share,
        interpreter_id=interp,
    )


def test_gc_time_share():
    gcs = (gen(0, rate=50, share=0.25), gen(1, rate=1, share=0.01), gen(2, rate=0, share=0.0))
    (finding,) = diagnose([snap(0, gc=gcs)])
    assert (finding.code, finding.severity) == ("gc-time", "warning")
    gcs = (gen(0, rate=50, share=0.5), gen(1), gen(2))
    assert diagnose([snap(0, gc=gcs)])[0].severity == "critical"
    gcs = (gen(0, rate=50, share=0.02), gen(1), gen(2))
    assert diagnose([snap(0, gc=gcs)]) == []


def test_gc_uncollectable_is_a_warning_only_when_it_grows():
    before = (gen(0), gen(1), gen(2, uncollectable=3))
    after = (gen(0), gen(1), gen(2, uncollectable=5))
    (finding,) = diagnose([snap(0, gc=before), snap(1, gc=after)])
    assert (finding.code, finding.severity) == ("gc-uncollectable", "warning")
    (finding,) = diagnose([snap(0, gc=after), snap(1, gc=after)])
    assert finding.severity == "info"


def test_frequent_oldest_generation_collections():
    gcs = (gen(0, rate=10), gen(1, rate=1), gen(2, rate=2.0))
    (finding,) = diagnose([snap(0, gc=gcs)])
    assert finding.code == "gc-oldest-rate"
    sub = (gen(0), gen(1), gen(2), gen(0, interp=3), gen(1, interp=3), gen(2, rate=1.0, interp=3))
    (finding,) = diagnose([snap(0, gc=sub)])
    assert "interpreter 3" in finding.detail
    calm = (gen(0, rate=10), gen(1, rate=1), gen(2, rate=0.1))
    assert diagnose([snap(0, gc=calm)]) == []


# -- memory -----------------------------------------------------------------


def with_cgroup(**fields) -> Process:
    return process(cgroup=Cgroup(path="/app", **fields))


def test_cgroup_memory_near_the_limit():
    (finding,) = diagnose([snap(0, process=with_cgroup(memory_limit=100, memory_usage=92))])
    assert (finding.code, finding.severity) == ("memory-limit", "warning")
    (finding,) = diagnose([snap(0, process=with_cgroup(memory_limit=100, memory_usage=99))])
    assert finding.severity == "critical"
    assert diagnose([snap(0, process=with_cgroup(memory_limit=100, memory_usage=50))]) == []


def test_oom_kills():
    a = snap(0, process=with_cgroup(oom_kills=1))
    b = snap(1, process=with_cgroup(oom_kills=2))
    (finding,) = diagnose([a, b])
    assert (finding.code, finding.severity) == ("oom-kills", "critical")
    (finding,) = diagnose([a, a])
    assert finding.severity == "warning"
    assert diagnose([snap(0, process=with_cgroup(oom_kills=0))]) == []


def test_swap_and_major_faults():
    mem = Memory(rss=100, vms=0, peak_rss=0, swap=50, data=0, shared=0)
    (finding,) = diagnose([snap(0, process=process(memory=mem))])
    assert (finding.code, finding.severity) == ("swap", "warning")
    (finding,) = diagnose([snap(0, process=process(major_fault_rate=500.0))])
    assert finding.code == "major-faults"
    assert diagnose([snap(0, process=process(major_fault_rate=5.0))]) == []


def rss(n: int) -> Process:
    return process(memory=Memory(rss=n, vms=0, peak_rss=0, swap=0, data=0, shared=0))


def test_monotonic_rss_growth_reports_the_slope():
    snaps = [snap(t, process=rss((100 + 10 * t) << 20)) for t in range(4)]
    (finding,) = diagnose(snaps)
    assert (finding.code, finding.severity) == ("rss-growth", "info")
    assert "10.0 MiB/s" in finding.title
    assert "leak" in finding.detail  # says not to call it one yet


def test_rss_that_dips_or_grows_little_is_not_growth():
    dips = [snap(t, process=rss(r << 20)) for t, r in enumerate((100, 130, 120, 160))]
    assert diagnose(dips) == []
    little = [snap(t, process=rss((100 << 20) + t * 1024)) for t in range(4)]
    assert diagnose(little) == []


# -- CPU and pressure -------------------------------------------------------


def test_cpu_throttling_and_wait():
    (finding,) = diagnose([snap(0, process=with_cgroup(throttled_percent=60.0, cpu_quota=0.5))])
    assert finding.code == "cpu-throttled" and "0.5 cores" in finding.detail
    starved = thread(1, [Frame("f", APP, 1)], sched_wait_percent=45.0)
    (finding,) = diagnose([snap(0, [starved], process=process(sched_wait_percent=45.0))])
    assert finding.code == "cpu-wait" and "t1" in finding.detail
    assert diagnose([snap(0, process=process(sched_wait_percent=2.0))]) == []


def test_pressure():
    some = Pressure(some_avg10=30.0, some_avg60=10.0, some_avg300=1.0, some_total=5.0)
    full = dataclasses.replace(some, full_avg10=15.0, full_total=1.0)
    calm = Pressure(some_avg10=1.0, some_avg60=1.0, some_avg300=1.0, some_total=0.1, full_avg10=0.0)
    findings = diagnose(
        [snap(0, process=with_cgroup(cpu_pressure=some, memory_pressure=full, io_pressure=calm))]
    )
    assert {(f.code, f.severity) for f in findings} == {
        ("cpu-pressure", "warning"),
        ("memory-pressure", "critical"),
    }


# -- descriptors, pids, state ---------------------------------------------------


def test_descriptors_near_the_limit():
    (finding,) = diagnose([snap(0, ipc=IPC(num_fds=900, max_fds=1024))])
    assert (finding.code, finding.severity) == ("fds-limit", "warning")
    (finding,) = diagnose([snap(0, ipc=IPC(num_fds=1000, max_fds=1024))])
    assert finding.severity == "critical"
    assert diagnose([snap(0, ipc=IPC(num_fds=100, max_fds=1024))]) == []
    # Windows: handles without a limit.
    assert diagnose([snap(0, ipc=IPC(num_fds=100_000, max_fds=0))]) == []


def test_waiting_for_a_file_lock_names_the_holder():
    lock = FileLock("flock", "write", "/tmp/x.lock", "08:01:1234", waiting=True, holder=777)
    held = dataclasses.replace(lock, waiting=False, holder=42)
    (finding,) = diagnose([snap(0, ipc=IPC(num_fds=3, locks=(lock, held)))])
    assert finding.code == "file-lock-wait"
    assert "pid 777" in finding.title and "/tmp/x.lock" in finding.detail


def test_pids_near_the_cgroup_limit():
    (finding,) = diagnose([snap(0, process=with_cgroup(pids_max=100, pids_current=85))])
    assert (finding.code, finding.severity) == ("pids-limit", "warning")
    assert diagnose([snap(0, process=with_cgroup(pids_max=100, pids_current=10))]) == []


@pytest.mark.parametrize(("state", "severity"), [("zombie", "critical"), ("stopped", "warning")])
def test_process_state(state, severity):
    (finding,) = diagnose([snap(0, process=process(state=state))])
    assert (finding.code, finding.severity) == ("process-state", severity)


# -- what could not be checked ------------------------------------------------


def test_limited_mode_is_reported_as_info():
    errors = {"attach": "needs ptrace rights"}
    (finding,) = diagnose([snap(0, errors=errors), snap(1, errors=errors)])
    assert (finding.code, finding.severity) == ("not-checked", "info")
    assert "ptrace" in finding.detail


def test_a_section_that_failed_only_once_is_not_reported():
    snaps = [snap(0, errors={"stacks": "torn read"}), snap(1), snap(2, errors={"gc": "x"})]
    assert diagnose(snaps) == []
    (finding,) = diagnose([snap(0, errors={"gc": "x"}), snap(1, errors={"gc": "y"})])
    assert "gc" in finding.title and "y" in finding.detail


# -- Windows ----------------------------------------------------------------


def _mutex_chain(own: int, other: int, *, cycle: bool) -> WaitChain:
    return WaitChain(
        (
            WaitNode("mutex", "owned", "m2"),
            WaitNode("thread", "blocked", pid=42, tid=other),
            WaitNode("mutex", "owned", "m1"),
            WaitNode("thread", "blocked", pid=42, tid=own),
        ),
        cycle=cycle,
    )


def test_a_wait_cycle_is_a_critical_deadlock():
    t1 = thread(1, LOCKED_A, wait_chain=_mutex_chain(1, 2, cycle=True))
    t2 = thread(2, LOCKED_B, wait_chain=_mutex_chain(2, 1, cycle=True))
    findings = diagnose([snap(0, [t1, t2])])
    assert codes(findings) == ["wait-deadlock"]
    assert findings[0].severity == "critical"
    assert "mutex 'm2' (owned)" in findings[0].detail and "(cycle)" in findings[0].detail


def test_threads_in_a_wait_cycle_are_not_also_reported_as_stuck():
    t1 = thread(1, LOCKED_A, wait_chain=_mutex_chain(1, 2, cycle=True))
    t2 = thread(2, LOCKED_B, wait_chain=_mutex_chain(2, 1, cycle=True))
    assert codes(diagnose(stuck_series(t1, t2))) == ["wait-deadlock"]


def test_a_wait_chain_through_another_process_names_it():
    chain = WaitChain(
        (WaitNode("mutex", "owned", "m"), WaitNode("thread", "blocked", pid=777, tid=9)),
        cycle=True,
    )
    (finding,) = diagnose([snap(0, [thread(1, LOCKED_A, wait_chain=chain)])])
    assert "pid 777" in finding.detail


def test_a_wait_on_a_mutex_corroborates_a_lock():
    chain = _mutex_chain(1, 2, cycle=False)
    findings = diagnose(
        stuck_series(thread(1, LOCKED_A, wait_chain=chain), thread(2, LOCKED_B, wait_chain=chain))
    )
    (finding,) = findings
    assert (finding.code, finding.severity) == ("possible-deadlock", "warning")
    assert "waiting for mutex" in finding.detail


@pytest.mark.parametrize("reason", ["DelayExecution", "WrQueue", "WrUserRequest"])
def test_windows_idle_wait_reasons_are_not_stuck(reason):
    assert diagnose(stuck_series(thread(1, LOCKED_A, wait_reason=reason))) == []


def test_job_memory_near_its_limit():
    job = Job(in_job=True, memory_limit=100 << 20, memory_usage=98 << 20)
    (finding,) = diagnose([snap(0, process=process(job=job))])
    assert (finding.code, finding.severity) == ("memory-limit", "critical")
    assert finding.title == "job memory at 98% of its limit"


def test_process_near_its_jobs_per_process_limit():
    memory = Memory(rss=0, vms=0, peak_rss=0, swap=0, data=95 << 20, shared=0)
    job = Job(in_job=True, process_memory_limit=100 << 20)
    (finding,) = diagnose([snap(0, process=process(job=job, memory=memory))])
    assert (finding.code, finding.severity) == ("memory-limit", "warning")


def test_a_job_without_limits_says_nothing():
    assert diagnose([snap(0, process=process(job=Job(in_job=True, memory_usage=1 << 30)))]) == []


def test_commit_charge_near_the_limit():
    p = process(commit=Commit(total=95, limit=100))
    (finding,) = diagnose([snap(0, process=p)])
    assert (finding.code, finding.severity) == ("commit-limit", "warning")
    assert diagnose([snap(0, process=process(commit=Commit(total=50, limit=100)))]) == []


def test_efficiency_mode_is_a_warning_when_the_process_is_busy():
    busy = process(priority=Priority("normal", efficiency_mode=True), cpu_percent=90.0)
    (finding,) = diagnose([snap(0, process=busy)])
    assert (finding.code, finding.severity) == ("efficiency-mode", "warning")
    idle = process(priority=Priority("idle"), cpu_percent=0.0)
    (finding,) = diagnose([snap(0, process=idle)])
    assert (finding.code, finding.severity) == ("efficiency-mode", "info")
    assert diagnose([snap(0, process=process(priority=Priority("normal")))]) == []


def test_threads_waiting_for_the_job_cpu_rate_are_throttled():
    p = process(job=Job(in_job=True, cpu_rate=0.5, cpu_hard_cap=True))
    waiting = thread(1, LOCKED_A, wait_reason="WrCpuRateControl")
    (finding,) = diagnose([snap(0, [waiting], process=p)])
    assert finding.code == "cpu-throttled"
    assert "0.5 cores" in finding.detail


def test_handles_rising_in_every_snapshot_name_the_type_that_grew():
    snaps = [
        snap(i, ipc=IPC(num_fds=100 + 100 * i, handle_types={"Event": 50 + 100 * i, "File": 50}))
        for i in range(5)
    ]
    (finding,) = diagnose(snaps)
    assert (finding.code, finding.severity) == ("handle-growth", "info")
    assert "Event +400" in finding.detail and "handles" in finding.title


def test_handles_that_dip_are_not_growth():
    counts = [100, 400, 300, 600, 800]
    assert diagnose([snap(i, ipc=IPC(num_fds=n)) for i, n in enumerate(counts)]) == []


def test_every_code_has_a_rule_and_every_rule_declares_its_codes():
    from sgrud.diagnose import RULES

    declared = [code for rule in RULES for code in getattr(rule, "codes")]  # noqa: B009
    assert sorted(set(declared)) == sorted(CODES)
