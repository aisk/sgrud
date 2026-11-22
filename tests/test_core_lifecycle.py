"""Spawned children, closing a monitor, and its public options."""

import subprocess
import sys
import time

import pytest
from conftest import TARGET

from sgrud import Monitor, SgrudError
from sgrud.monitor import _OutputBuffer
from sgrud.sampler import Sampler

CHATTY = """
import sys, time
print("first", flush=True)
print("to stderr", file=sys.stderr, flush=True)
sys.stdout.buffer.write(b"caf\\xc3\\xa9\\n" + b"bad \\xff byte\\r\\n")
sys.stdout.flush()
print("stdin is", repr(sys.stdin.read()), flush=True)
time.sleep(60)
"""


def _wait_for_lines(m, count, timeout=10.0):
    deadline = time.monotonic() + timeout
    while True:
        cursor, lines = m.output_lines()
        if len(lines) >= count or time.monotonic() > deadline:
            return cursor, lines
        time.sleep(0.05)


def test_captured_output_is_kept_off_the_terminal_and_polled_by_cursor():
    with Monitor.spawn([sys.executable, "-c", CHATTY], capture_output=True) as m:
        assert m.captures_output and m.returncode is None
        cursor, lines = _wait_for_lines(m, 5)
        assert lines == [
            "first",
            "to stderr",
            "café",
            "bad � byte",
            "stdin is ''",  # /dev/null, not the terminal
        ]
        assert cursor == 5
        assert m.output_lines(cursor) == (5, [])
        assert m.output_lines(3) == (5, lines[3:])
    # Closed, and the child is gone.
    assert m.returncode is not None


def test_output_buffer_is_bounded_and_reports_what_was_skipped():
    proc = subprocess.Popen(
        [sys.executable, "-c", "for i in range(50): print(i)\nprint('x' * 100, end='')"],
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    buffer = _OutputBuffer(proc.stdout, limit=10)
    proc.wait()
    deadline = time.monotonic() + 10
    while buffer.draining and time.monotonic() < deadline:
        time.sleep(0.01)
    cursor, lines = buffer.lines()
    # 50 numbered lines and the unterminated last one, of which 10 are kept.
    assert cursor == 51
    assert lines == [str(i) for i in range(41, 50)] + ["x" * 100]
    assert buffer.lines(45) == (51, ["45", "46", "47", "48", "49", "x" * 100])
    assert buffer.lines(51) == (51, [])


def test_spawn_passes_redirections_through(tmp_path):
    out = tmp_path / "out.txt"
    with open(out, "wb") as f:
        m = Monitor.spawn(
            [sys.executable, "-c", "print('hello', flush=True); import time; time.sleep(60)"],
            stdout=f,
            stdin=subprocess.DEVNULL,
        )
    with m:
        assert not m.captures_output and m.output_lines(7) == (7, [])
        deadline = time.monotonic() + 10
        while b"hello" not in out.read_bytes() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert out.read_bytes().strip() == b"hello"
    with pytest.raises(ValueError, match="capture_output"):
        Monitor.spawn([sys.executable, "-c", "pass"], capture_output=True, stdout=subprocess.PIPE)


def test_returncode_of_a_child_that_exits():
    m = Monitor.spawn([sys.executable, str(TARGET), "--exit-after", "1.0"], capture_output=True)
    try:
        assert m.returncode is None
        deadline = time.monotonic() + 10
        while m.returncode is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert m.returncode == 3
    finally:
        m.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to handle")
def test_close_lets_the_child_clean_up_before_killing_it(tmp_path):
    marker = tmp_path / "cleaned"
    script = (
        "import signal, sys, time\n"
        "def bye(*_):\n"
        f"    open({str(marker)!r}, 'w').close()\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, bye)\n"
        "time.sleep(60)\n"
    )
    m = Monitor.spawn([sys.executable, "-c", script], settle=0.5)
    m.close()
    assert marker.exists()
    assert m.returncode == 0

    stubborn = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)"
    m = Monitor.spawn([sys.executable, "-c", stubborn], settle=0.5)
    started = time.monotonic()
    m.close(grace=0.5)
    assert 0.4 < time.monotonic() - started < 5
    assert m.returncode is not None and m.returncode < 0


def test_close_can_leave_the_child_running():
    m = Monitor.spawn([sys.executable, str(TARGET)], capture_output=True)
    try:
        m.close(kill_child=False)
        assert m.returncode is None
    finally:
        assert m.child is not None
        m.child.kill()
        m.child.wait()


def test_a_closed_monitor_refuses_to_read(target):
    m = Monitor.attach(target.pid)
    m.snapshot(stacks=False, tasks=False, children=False, ipc=False)
    m.close()
    m.close()  # again is fine
    assert m.closed
    for read in (m.snapshot, lambda: m.sample("wall"), m.probe):
        with pytest.raises(SgrudError, match="closed"):
            read()
    assert m._inspectors == {}


def test_options_attach_another_monitor_the_same_way(target):
    with Monitor.attach(target.pid, native_frames=False, gc_markers=False, opcodes=True) as m:
        options = m.options
        assert options == {
            "native_frames": False,
            "gc_markers": False,
            "cache_frames": True,
            "opcodes": True,
        }
        with Monitor.attach(target.pid, **options) as again:
            assert again.options == options


def test_sampler_closes_every_recorder_and_raises_the_first_error():
    closed = []

    class Recorder:
        def __init__(self, name, fails):
            self.name, self.fails = name, fails

        def close(self):
            closed.append(self.name)
            if self.fails:
                raise OSError(f"{self.name} failed")

    class Idle:
        def sample(self, mode):
            raise SgrudError("not sampling")

    recorders = [Recorder("a", False), Recorder("b", True), Recorder("c", True)]
    sampler = Sampler(Idle(), recorders=recorders)  # ty: ignore[invalid-argument-type]
    with pytest.raises(OSError, match="b failed"):
        sampler.close()
    assert closed == ["a", "b", "c"]
    assert sampler.recorders == []
