"""sgrud.winapi against the test process itself and one idle child. Windows only."""

import ctypes
import mmap
import os
import subprocess
import sys
import threading
import time

import pytest

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from sgrud import winapi  # noqa: E402
from sgrud.osproc import ProcessStats  # noqa: E402

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateMutexW.restype = ctypes.c_void_p
kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
kernel32.ReleaseMutex.argtypes = (ctypes.c_void_p,)
kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
kernel32.CreateJobObjectW.restype = ctypes.c_void_p
kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
kernel32.SetInformationJobObject.argtypes = (
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_uint,
)
kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.OpenProcess.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_uint)


def native_id(t: threading.Thread) -> int:
    assert t.native_id is not None
    return t.native_id


@pytest.fixture
def idle_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        yield child
    finally:
        child.kill()
        child.wait()


def test_system_threads_report_state_wait_reason_and_switches():
    done = threading.Event()
    waiter = threading.Thread(target=done.wait, daemon=True)
    waiter.start()
    try:
        threads = winapi.SystemThreads().threads(os.getpid())
        assert threads is not None
        me = threads[threading.get_native_id()]
        assert me.state == "running" and me.wait_reason == -1
        assert me.context_switches > 0
        other = threads[native_id(waiter)]
        assert other.state == "waiting"
        assert winapi.WAIT_REASONS[other.wait_reason] == "UserRequest"
    finally:
        done.set()
    assert winapi.SystemThreads().threads(0xFFFFFFF0) is None


def test_priority_and_commit():
    p = winapi.priority(os.getpid())
    # CI runners may start jobs below normal priority.
    assert p is not None and p.priority_class in winapi._PRIORITY_CLASSES.values()
    assert 1 <= p.memory_priority <= 5
    commit = winapi.system_commit()
    assert commit is not None and 0 < commit.total <= commit.limit


def test_handle_table_counts_types_and_names_file_mappings():
    tag = f"sgrud_test_{os.getpid()}"
    with mmap.mmap(-1, 1 << 16, tagname=tag):
        table = winapi.handle_table(os.getpid())
    assert table is not None
    assert table.types["Event"] > 0 and "File" in table.types
    counts = list(table.types.values())
    assert counts == sorted(counts, reverse=True)
    (section,) = [m for m in table.sections if m.path == tag]
    assert section.size == 1 << 16 and section.kind == "shm"


def test_short_object_names():
    assert winapi.short_object_name("\\Sessions\\1\\BaseNamedObjects\\wnsm_1") == "wnsm_1"
    assert winapi.short_object_name("\\BaseNamedObjects\\x") == "Global\\x"
    assert winapi.short_object_name("\\Device\\Foo") == "\\Device\\Foo"


def test_wait_chain_finds_a_mutex_deadlock():
    m1 = kernel32.CreateMutexW(None, False, None)
    m2 = kernel32.CreateMutexW(None, False, None)
    barrier = threading.Barrier(3)
    release = threading.Event()

    def cross(first: int, second: int) -> None:
        kernel32.WaitForSingleObject(first, 0xFFFFFFFF)
        barrier.wait()
        # Times out so the test cannot leave the threads stuck for good.
        if kernel32.WaitForSingleObject(second, 2_000) == 0:
            kernel32.ReleaseMutex(second)
        release.wait()
        kernel32.ReleaseMutex(first)

    a = threading.Thread(target=cross, args=(m1, m2), daemon=True)
    b = threading.Thread(target=cross, args=(m2, m1), daemon=True)
    a.start()
    b.start()
    barrier.wait()
    try:
        deadline = time.monotonic() + 5
        chain = None
        while time.monotonic() < deadline:
            chain = winapi.wait_chain(native_id(a))
            if chain is not None and chain.cycle:
                break
            time.sleep(0.05)
        assert chain is not None and chain.cycle
        assert chain.nodes[0].kind == "mutex"
        assert {n.tid for n in chain.owners} == {a.native_id, b.native_id}
    finally:
        release.set()
    # A thread waiting on a CPython lock gives the traversal nothing to name.
    done = threading.Event()
    waiter = threading.Thread(target=done.wait, daemon=True)
    waiter.start()
    time.sleep(0.05)
    try:
        assert winapi.wait_chain(native_id(waiter)) is None
    finally:
        done.set()
        a.join(15)
        b.join(15)
        kernel32.CloseHandle(m1)
        kernel32.CloseHandle(m2)


def test_job_handles_find_a_job_this_process_created(idle_child):
    job = kernel32.CreateJobObjectW(None, None)
    limits = winapi._JobExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
    limits.JobMemoryLimit = 1 << 30
    assert kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    process = kernel32.OpenProcess(0x1F0FFF, False, idle_child.pid)
    try:
        assert kernel32.AssignProcessToJobObject(job, process)
        assert winapi.in_job(idle_child.pid) is True
        handles = winapi.JobHandles(idle_child.pid, [os.getpid()])
        try:
            info = handles.query()
            assert info.memory_limit == 1 << 30
            assert info.active_processes >= 1
            assert 0 < (info.memory_percent or 0) < 100
        finally:
            handles.close()
        stats = ProcessStats(idle_child.pid)
        try:
            stat = stats.process()
            assert stat.job is not None and stat.job.memory_limit == 1 << 30
            assert stat.commit is not None and stat.priority is not None
        finally:
            stats.close()
    finally:
        kernel32.CloseHandle(process)
        kernel32.CloseHandle(job)


def test_minidump_of_an_idle_child(idle_child, tmp_path):
    path = tmp_path / "child.dmp"
    size = winapi.write_minidump(idle_child.pid, str(path))
    assert size == path.stat().st_size > 0
    assert path.read_bytes()[:4] == b"MDMP"
    assert idle_child.poll() is None  # the child keeps running


def test_process_stats_threads_carry_windows_state():
    stats = ProcessStats(os.getpid())
    try:
        threads = stats.threads()
    finally:
        stats.close()
    me = threads[threading.get_native_id()]
    assert me.state == "running" and me.timeslices > 0
    assert any(t.wait_reason >= 0 for t in threads.values()) or len(threads) == 1


def test_process_stats_find_wait_chains_in_the_background():
    mutex = kernel32.CreateMutexW(None, True, None)  # owned by this thread
    waiter = threading.Thread(target=kernel32.WaitForSingleObject, args=(mutex, 3_000), daemon=True)
    waiter.start()
    stats = ProcessStats(os.getpid())
    try:
        chain = None
        deadline = time.monotonic() + 5
        while chain is None and time.monotonic() < deadline:
            chain = stats.threads()[native_id(waiter)].wait_chain
            time.sleep(0.1)
        assert chain is not None and not chain.cycle
        assert chain.nodes[0].kind == "mutex"
        assert chain.owners[0].tid == threading.get_native_id()
    finally:
        stats.close()
        kernel32.ReleaseMutex(mutex)
        waiter.join(5)
        kernel32.CloseHandle(mutex)
