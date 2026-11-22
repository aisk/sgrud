"""Finding Python processes and resolving a target given by name."""

import os
import sys
import time

import pytest
from conftest import spawn_sleeper, spawn_target

from sgrud.discover import (
    AmbiguousTarget,
    PythonProcess,
    find_pythons,
    format_processes,
    guess_version,
    match,
    resolve_target,
)
from sgrud.errors import SgrudError


def proc(pid: int, *cmdline: str, access="full", version="3.15") -> PythonProcess:
    return PythonProcess(
        pid=pid,
        ppid=1,
        name="python",
        user="me",
        cmdline=cmdline,
        exe="/usr/bin/python3.15",
        uptime=65.0,
        rss=10 << 20,
        cpu_percent=1.5,
        access=access,
        version=version,
    )


PROCESSES = [
    proc(10, "/usr/bin/python3", "worker.py", "--queue", "Mail"),
    proc(11, "/usr/bin/python3", "worker.py", "--queue", "jobs"),
    proc(12, "/usr/bin/python3", "-m", "uvicorn", "app:api"),
]


@pytest.mark.parametrize(
    ("exe", "version"),
    [
        ("/usr/bin/python3.15", "3.15"),
        ("/usr/local/bin/python3.14t", "3.14"),
        ("C:\\Python312\\python.exe", "3.12"),
        ("/home/me/.local/share/uv/python/cpython-3.15.0rc2-linux/bin/python", "3.15"),
        ("/opt/venv/lib/python3.13/site-packages/../../../bin/python", "3.13"),
        ("/usr/bin/python", ""),
        ("", ""),
    ],
)
def test_guess_version(exe, version):
    assert guess_version(exe, listdir=lambda d: []) == version


def test_guess_version_reads_the_dll_next_to_a_windows_python():
    files = ["python.exe", "python3.dll", "python315.dll", "vcruntime140.dll"]
    assert guess_version("D:\\py\\python.exe", listdir=lambda d: files) == "3.15"


def test_match_ignores_case_and_sees_the_whole_command_line():
    assert [p.pid for p in match(PROCESSES, "mail")] == [10]
    assert [p.pid for p in match(PROCESSES, "WORKER")] == [10, 11]
    assert [p.pid for p in match(PROCESSES, "/usr/bin")] == [10, 11, 12]
    assert match(PROCESSES, "celery") == []


def test_resolve_target():
    assert resolve_target("uvicorn", PROCESSES) == 12
    with pytest.raises(AmbiguousTarget) as exc:
        resolve_target("worker", PROCESSES)
    assert [p.pid for p in exc.value.candidates] == [10, 11]
    assert "2 Python processes match 'worker'" in str(exc.value)
    with pytest.raises(SgrudError, match="no Python process matches 'celery'"):
        resolve_target("celery", PROCESSES)


def test_format_processes():
    rows = [*PROCESSES, proc(13, "python", "old.py", access="version-mismatch", version="3.12")]
    text = format_processes(rows, width=None)
    lines = text.splitlines()
    assert lines[0].split() == ["PID", "USER", "UPTIME", "RSS", "CPU%", "ACCESS", "COMMAND"]
    # The interpreter's path is shortened for display.
    assert lines[1].endswith("python3 worker.py --queue Mail")
    assert "python 3.12" in lines[4]
    narrow = format_processes(rows, width=85)
    assert all(len(line) <= 85 for line in narrow.splitlines()[1:])
    assert narrow.splitlines()[1].endswith("...")
    brief = format_processes(rows, brief=True, width=None)
    assert "ACCESS" not in brief and "CPU%" not in brief
    assert format_processes([]).endswith("(no Python processes found)")


def test_find_pythons_lists_a_live_target_and_not_sgrud_itself():
    target = spawn_target()
    other = spawn_sleeper(10)
    try:
        started = time.monotonic()
        found = {p.pid: p for p in find_pythons()}
        elapsed = time.monotonic() - started
        assert target.pid in found or any(p.ppid == target.pid for p in found.values())
        entry = found.get(target.pid) or next(p for p in found.values() if p.ppid == target.pid)
        assert entry.access == "full"
        assert entry.version == f"{sys.version_info.major}.{sys.version_info.minor}"
        assert "target_app.py" in entry.command
        assert entry.rss > 0 and entry.uptime > 0
        assert os.getpid() not in found
        assert other.pid not in found
        # A generous bound: the point is that it does not crawl.
        assert elapsed < 10
        # The name resolves to the interpreter, not to a launcher next to it.
        # Only this target's processes are offered: a concurrent test run
        # may have a target_app.py of its own.
        ours = [p for p in found.values() if target.pid in (p.pid, p.ppid)]
        assert resolve_target("target_app.py", ours) == entry.pid
    finally:
        for p in (target, other):
            p.kill()
            p.wait()


def test_find_pythons_survives_processes_that_vanish(monkeypatch):
    from sgrud import discover

    def gone(pid):
        raise discover.ProcessExited(pid)

    monkeypatch.setattr(discover, "_check_access", gone)
    target = spawn_target()
    try:
        assert all(p.pid != target.pid for p in find_pythons())
    finally:
        target.kill()
        target.wait()
