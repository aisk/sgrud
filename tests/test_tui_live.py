"""The live app: snapshots in a worker thread, the Output tab, probes and the phase 1 figures."""

import sys
import threading
import time
from dataclasses import replace
from typing import cast

import pytest
from test_tui import NoMonitor, fake_snapshot, start_fake, wait_for
from textual.widgets import RichLog, Static, TabbedContent

from sgrud import Monitor, ProcessExited
from sgrud.models import GCGeneration, IOCounters, Snapshot
from sgrud.tui import KeyedTable, SgrudApp

pytestmark = pytest.mark.asyncio


class SlowMonitor:
    """A fake monitor whose snapshots take ``delay`` seconds, or until released."""

    limited = None
    captures_output = False
    options: dict = {}

    def __init__(self, pid: int = 42, delay: float = 0.0) -> None:
        self.pid = pid
        self.delay = delay
        self.gate = threading.Event()
        self.gate.set()
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()
        self.exit_next = False

    def snapshot(self, **kw) -> Snapshot:
        with self._lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay)
            self.gate.wait(10)
            if self.exit_next:
                raise ProcessExited(self.pid, 7)
            return fake_snapshot(pid=self.pid)
        finally:
            with self._lock:
                self.active -= 1

    def close(self, **kw) -> None:
        pass


def _app(monitor, **options) -> SgrudApp:
    return SgrudApp(cast(Monitor, monitor), sample_rate=0, **options)


async def test_snapshots_do_not_block_or_overlap():
    monitor = SlowMonitor(delay=0.3)
    app = _app(monitor, interval=0.1)
    async with app.run_test() as pilot:
        started = time.monotonic()
        await wait_for(pilot, lambda: app.snapshot is not None)
        await pilot.pause(1.0)
        elapsed = time.monotonic() - started
        assert monitor.max_active == 1, "snapshots must never overlap"
        # Ticks that find one in flight are skipped, not queued.
        assert monitor.calls <= elapsed / 0.3 + 2

        # A snapshot that never returns leaves the interface working.
        monitor.delay = 0
        monitor.gate.clear()
        await wait_for(pilot, lambda: monitor.active == 1)
        await pilot.press("2")
        assert app.query_one(TabbedContent).active == "tasks"
        await pilot.press("+")
        assert app.interval == pytest.approx(0.1)
        assert monitor.active == 1
        monitor.gate.set()


async def test_result_for_previous_target_is_dropped():
    old = SlowMonitor(pid=1)
    app = _app(old, interval=60)
    async with app.run_test() as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        old.gate.clear()
        app.refresh_snapshot(force=True)
        await wait_for(pilot, lambda: old.active == 1)
        # Switch targets while the old one's snapshot is in flight.
        new = SlowMonitor(pid=2)
        app._switch_process(cast(Monitor, new), fake_snapshot(pid=2))
        old.gate.set()
        await wait_for(pilot, lambda: old.active == 0)
        await pilot.pause(0.2)
        assert app.snapshot is not None and app.snapshot.process.pid == 2
        # The new target refreshes as usual.
        app.refresh_snapshot(force=True)
        await wait_for(pilot, lambda: new.calls >= 1)
        await pilot.pause(0.2)
        assert app.snapshot.process.pid == 2


async def test_pause_and_forced_refresh_while_in_flight():
    monitor = SlowMonitor()
    app = _app(monitor, interval=60)
    async with app.run_test() as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        first = app.snapshot
        monitor.gate.clear()
        app.refresh_snapshot()
        await wait_for(pilot, lambda: monitor.active == 1)
        await pilot.press("p")
        assert app.paused
        monitor.gate.set()
        await wait_for(pilot, lambda: app._inflight is None)
        assert app.snapshot is first, "a snapshot taken before the pause is not shown"

        # r while one is in flight: another is taken once it is back.
        monitor.gate.clear()
        app.refresh_snapshot(force=True)
        await wait_for(pilot, lambda: monitor.active == 1)
        calls = monitor.calls
        await pilot.press("r")
        monitor.gate.set()
        await wait_for(pilot, lambda: monitor.calls > calls and app._inflight is None)
        assert app.snapshot is not first
        assert app.paused


async def test_exit_and_shutdown_with_snapshot_in_flight():
    monitor = SlowMonitor()
    app = _app(monitor, interval=60)
    async with app.run_test() as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        monitor.exit_next = True
        app.refresh_snapshot(force=True)
        await wait_for(pilot, lambda: app.exited is not None)
        assert app.exited is not None and app.exited.returncode == 7
        assert app._timer is None

    # Quitting while a snapshot is still being taken.
    monitor = SlowMonitor()
    monitor.gate.clear()
    app = _app(monitor, interval=60)
    async with app.run_test() as pilot:
        await wait_for(pilot, lambda: monitor.active == 1)
        threading.Timer(0.3, monitor.gate.set).start()
        await pilot.press("q")
    assert app.snapshot is None


async def test_output_tab_follows_child_output_and_reports_exit():
    script = (
        "import sys, time\n"
        "for i in range(300): print(f'line {i}')\n"
        "sys.stdout.flush()\n"
        "print('\\x1b[31mred\\x1b[0m', file=sys.stderr, flush=True)\n"
        "time.sleep(1.5)\n"
        "print('late', flush=True)\n"
        "sys.exit(3)\n"
    )
    monitor = Monitor.spawn([sys.executable, "-c", script], capture_output=True)
    try:
        app = SgrudApp(monitor, interval=0.2, sample_rate=0)
        async with app.run_test(size=(100, 30)) as pilot:
            assert app.has_output
            log = app.query_one("#output-log", RichLog)

            def text() -> str:
                return "\n".join(strip.text for strip in log.lines)

            await pilot.press("9")
            assert app.query_one(TabbedContent).active == "output"
            assert log.has_focus
            await wait_for(pilot, lambda: "red" in text())
            assert "line 299" in text()
            await pilot.pause()
            assert log.is_vertical_scroll_end
            # Reading back up stops the following.
            log.scroll_to(y=0, animate=False, immediate=True)
            await wait_for(pilot, lambda: "late" in text())
            assert log.scroll_y == 0
            await wait_for(pilot, lambda: "exited with code 3" in text(), timeout=15)
            await wait_for(pilot, lambda: app.exited is not None)
    finally:
        monitor.close()


async def test_output_tab_notes_dropped_lines():
    class Chatty(SlowMonitor):
        captures_output = True
        returncode = None
        cursor = 0

        def output_lines(self, since: int = 0):
            # 50 new lines a call, 30 of them already gone, until it exits.
            if self.returncode is not None:
                return self.cursor, []
            self.cursor += 50
            return self.cursor, [f"out {n}" for n in range(self.cursor - 20, self.cursor)]

    monitor = Chatty()
    app = _app(monitor, interval=60)
    async with app.run_test() as pilot:
        log = app.query_one("#output-log", RichLog)
        # A log renders what it was given once it is shown.
        await pilot.press("9")
        await wait_for(pilot, lambda: any("30 lines dropped" in s.text for s in log.lines))
        monitor.returncode = -9
        await wait_for(pilot, lambda: any("killed by signal 9" in s.text for s in log.lines))


async def test_no_output_tab_without_capture():
    app = _app(NoMonitor(), interval=60)
    async with app.run_test() as pilot:
        await start_fake(app, pilot)
        assert not app.query("#output")
        await pilot.press("9")
        assert app.query_one(TabbedContent).active == "threads"
        assert not app.check_action("tab", ("output",))


async def test_process_tab_shows_activity_and_threads_wait_column():
    app = _app(NoMonitor(), interval=60)
    async with app.run_test(size=(120, 40)) as pilot:
        await start_fake(app, pilot)
        snap = fake_snapshot([(1, "main"), (2, "worker")])
        io = IOCounters(1 << 20, 2 << 20, 10, 20, read_rate=4096.0, write_rate=0.0)
        process = replace(
            snap.process, io=io, ctx_switches=1234, ctx_switch_rate=56.0, sched_wait=0.5
        )
        threads = tuple(
            replace(t, sched_wait=0.1, sched_wait_percent=12.5 if t.tid == 2 else 0.0)
            for t in snap.threads
        )
        app.apply_snapshot(replace(snap, process=process, threads=threads))
        info = str(app.query_one("#procinfo", Static).render())
        assert "io" in info and "4.0 KiB/s" in info
        assert "switches 56.0/s" in info
        assert "cpu wait" in info
        table = app.query_one("#threads-table", KeyedTable)
        labels = [str(c.label) for c in table.columns.values()]
        assert "wait%" in labels
        row = table.get_row_at(table.index_of(2) or 0)
        assert " 12.5" in row
        # Without the figures (Windows, macOS) there is no such column.
        app.apply_snapshot(fake_snapshot([(1, "main"), (2, "worker")]))
        labels = [str(c.label) for c in table.columns.values()]
        assert "wait%" not in labels


async def test_gc_tab_names_interpreters():
    app = _app(NoMonitor(), interval=60)
    async with app.run_test(size=(120, 40)) as pilot:
        await start_fake(app, pilot)
        gens = tuple(
            GCGeneration(gen, 10, 5, 0, 0.01, 100, interpreter_id=interp)
            for interp in (0, 3)
            for gen in range(3)
        )
        app.apply_snapshot(fake_snapshot(gc=gens[:3]))
        table = app.query_one("#gc-table", KeyedTable)
        assert "interp" not in [str(c.label) for c in table.columns.values()]
        app.apply_snapshot(fake_snapshot(gc=gens))
        assert [str(c.label) for c in table.columns.values()][0] == "interp"
        assert [table.get_row_at(i)[0] for i in range(table.row_count)] == ["main"] * 3 + ["3"] * 3
        assert "2 interpreters" in str(app.query_one("#gc-info", Static).render())


async def test_probe_growth_and_tracemalloc_toggle(monitor):
    app = SgrudApp(monitor, interval=0.5, sample_rate=0)
    async with app.run_test(size=(140, 45)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        await pilot.press("3", "x")
        await wait_for(pilot, lambda: app.probe_result is not None and not app._probing)
        first = app.probe_result
        assert first is not None and first.tracked > 0
        await pilot.press("x")
        await wait_for(pilot, lambda: app.probe_result is not first and not app._probing)
        info = str(app.query_one("#probe-info", Static).render())
        assert "growth" in info and "since the previous probe" in info

        await pilot.press("t")
        await wait_for(pilot, lambda: app.tracemalloc is True and not app._probing)
        assert "TRACING" in str(app.query_one("#probe-info", Static).render())
        assert any("TRACING" in n.message for n in app._notifications)
        await pilot.press("t")
        await wait_for(pilot, lambda: app.tracemalloc is False and not app._probing)
        assert any("now OFF" in n.message for n in app._notifications)


async def test_hotspots_line_view(monitor):
    app = SgrudApp(monitor, interval=0.2, sample_rate=200)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("5")
        await wait_for(pilot, lambda: app.hotspots.samples > 20 and app.snapshot is not None)
        await pilot.press("l")
        assert app.hotspots_view.lines
        await wait_for(pilot, lambda: app.query_one("#hot-table", KeyedTable).row_count > 0)
        table = app.query_one("#hot-table", KeyedTable)
        labels = [str(c.label) for c in table.columns.values()]
        assert labels == ["self%", "self", "line", "function"]
        lines = [str(table.get_row_at(i)[2]) for i in range(table.row_count)]
        assert any(line.startswith("tests/target_app.py:") for line in lines) or any(
            "target_app.py:" in line for line in lines
        )
        # s has nothing to order in the line view.
        assert not app.check_action("sort", ())
        await pilot.press("l")
        assert [str(c.label) for c in table.columns.values()][1] == "total%"
