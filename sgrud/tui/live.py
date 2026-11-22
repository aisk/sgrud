"""The interface over a live target: snapshots from a :class:`~sgrud.Monitor`.

Snapshots are taken in a worker thread, since with a large descriptor
table, Windows' USS and thread names, or the sampler holding the unwinder
in async mode one can take long enough to stall the interface. At most one
is in flight; a tick that finds one still running is skipped. Results come
back as messages and are dropped when they belong to a target that is no
longer the one shown, or arrive after a pause.
"""

from __future__ import annotations

import itertools
from functools import partial
from typing import ClassVar, Literal

import psutil
from rich.text import Text
from textual import on
from textual.binding import Binding
from textual.message import Message
from textual.widgets import DataTable, RichLog, Static

from ..errors import ProcessExited, SgrudError
from ..export import Recorder
from ..format import human_bytes, human_count, human_duration
from ..models import Snapshot
from ..monitor import Monitor
from ..probe import ProbeResult, diff_types
from ..profile import Hotspots
from ..remote import MODES
from ..sampler import Sampler
from .base import InspectorApp
from .widgets import KeyedTable, ThreadFilter

#: Types the GC tab's probe asks for, so two probes can be compared.
PROBE_TYPES = 100
#: How often the Output tab looks for new lines, in seconds.
OUTPUT_POLL = 0.25


class _SnapshotTaken(Message):
    """A snapshot (or why there is none) from the worker thread."""

    def __init__(
        self,
        generation: int,
        fetch: int,
        snapshot: Snapshot | None,
        error: ProcessExited | str | None,
        forced: bool,
    ) -> None:
        super().__init__()
        self.generation = generation
        self.fetch = fetch
        self.snapshot = snapshot
        self.error = error
        self.forced = forced


class _Attached(Message):
    """The outcome of attaching to a child, or going back to the parent."""

    def __init__(
        self, monitor: Monitor | None, snapshot: Snapshot | None, error: str | None, back: bool
    ) -> None:
        super().__init__()
        self.monitor = monitor
        self.snapshot = snapshot
        self.error = error
        self.back = back


class _Probed(Message):
    def __init__(
        self,
        generation: int,
        result: ProbeResult | None,
        error: str | None,
        tracemalloc: str | None,
    ) -> None:
        super().__init__()
        self.generation = generation
        self.result = result
        self.error = error
        self.tracemalloc = tracemalloc


class SgrudApp(InspectorApp):
    """The interface over a :class:`~sgrud.Monitor`, with its sampler and probes."""

    BINDINGS = [
        Binding("p", "toggle_pause", "Pause"),
        Binding("r", "refresh_now", "Refresh"),
        Binding("f", "focus_filter", "Thread"),
        Binding("c", "clear_hotspots", "Clear samples"),
        Binding("m", "toggle_mode", "Mode"),
        Binding("x", "probe", "Probe target"),
        Binding("t", "toggle_tracemalloc", "Tracemalloc"),
        Binding("w", "toggle_window", "Window"),
        Binding("b", "parent_process", "Back to parent"),
    ]

    TAB_ACTIONS: ClassVar[dict[str, tuple[str, ...]]] = {
        **InspectorApp.TAB_ACTIONS,
        "focus_filter": ("hotspots", "flame"),
        "clear_hotspots": ("hotspots", "flame"),
        "toggle_mode": ("hotspots", "flame"),
        "toggle_window": ("hotspots", "flame"),
        "probe": ("gc",),
        "toggle_tracemalloc": ("gc",),
    }

    KEY_HELP: ClassVar[list[tuple[str, str, str]]] = [
        ("p", "pause / resume refreshing", "everywhere"),
        ("r", "refresh now, also while paused", "everywhere"),
        ("+ / -", "halve / double the refresh interval (0.1 s to 30 s)", "everywhere"),
        ("b", "back to the parent process after inspecting a child", "everywhere, once inside"),
        ("enter", "inspect the selected Python child process", "Process"),
        ("f", "pick the thread whose samples are shown", "Hotspots, Flame"),
        ("c", "clear the samples", "Hotspots, Flame"),
        ("m", "cycle the sampling mode (fixed while recording)", "Hotspots, Flame"),
        ("w", "cycle cumulative / last 30 s / last 5 min", "Hotspots, Flame"),
        ("x", "probe the target: gc counters, allocator, type growth since the last probe", "GC"),
        ("t", "start / stop tracemalloc in the target (slows its allocations)", "GC"),
        ("end", "follow the output again after scrolling up", "Output"),
    ]

    def __init__(
        self,
        monitor: Monitor,
        *,
        interval: float = 1.0,
        stacks: bool = True,
        tasks: bool = True,
        gc: bool = True,
        children: bool = True,
        ipc: bool = True,
        sample_rate: float = 100.0,
        sample_mode: str = "cpu",
        record: str | None = None,
    ):
        """``record`` is a path for a binary recording of every sample taken."""
        # The monitor is needed by has_output while the widgets are composed.
        self.monitor = monitor
        #: The monitor run_tui was given, whose child's output the Output tab shows.
        self.root_monitor = monitor
        super().__init__()
        self._parents: list[Monitor] = []
        self._sample_rate = sample_rate
        #: The sampling mode, kept here too so it shows without a sampler.
        self.sample_mode = sample_mode
        if sample_rate > 0 and monitor.limited is None:
            recorders = []
            if record:
                recorders.append(
                    Recorder(record, "binary", interval=1 / sample_rate, mode=sample_mode)
                )
            self.sampler = Sampler(
                monitor, self.hotspots, rate=sample_rate, mode=sample_mode, recorders=recorders
            )
        self.interval = interval
        self.sections = dict(stacks=stacks, tasks=tasks, gc=gc, children=children, ipc=ipc)
        self._timer = None
        # Bumped whenever the target changes or stops, so an answer that
        # arrives later for the old one is recognised and dropped.
        self._generation = 0
        self._fetch_ids = itertools.count(1)
        #: The id of the snapshot being taken, ``None`` when none is.
        self._inflight: int | None = None
        # A forced refresh that came while a snapshot was in flight.
        self._refetch = False
        self._switching = False
        self._probing = False
        #: The last answer from the target, see :meth:`action_probe`.
        self.probe_result: ProbeResult | None = None
        # The last probe with a type histogram, the baseline of the next.
        self._type_baseline: ProbeResult | None = None
        #: Whether tracemalloc traces in the target, ``None`` until a probe says.
        self.tracemalloc: bool | None = None
        self._output_cursor = 0
        self._output_done = False
        self._output_timer = None

    # -- hooks ---------------------------------------------------------

    @property
    def has_output(self) -> bool:
        return bool(getattr(self.root_monitor, "captures_output", False))

    @property
    def limited(self) -> str | None:
        return self.monitor.limited

    def summary_interval(self) -> float | None:
        return self.interval

    def samples_note(self) -> Text | None:
        if self.monitor.limited is not None:
            return Text("unavailable without memory access, see banner", "yellow")
        if self.sampler is None:
            return Text("sampling disabled (--rate 0)", "dim")
        return None

    def diagnose_hotspots(self) -> Hotspots | None:
        return self.hotspots if self.sampler is not None else None

    def sample_mode_label(self) -> str:
        return self.sample_mode

    def children_hint(self) -> str:
        return " — Enter to inspect"

    def action_enabled(self, action: str) -> bool:
        if action == "parent_process":
            return bool(self._parents)
        return super().action_enabled(action)

    def _start(self) -> None:
        self._reset_probe_info()
        if self.sampler is not None:
            self.sampler.start()
        self.refresh_snapshot()
        self._timer = self.set_interval(self.interval, self.refresh_snapshot)
        if self.has_output:
            self.query_one("#output-log", RichLog).write(
                Text("output of the process sgrud started, stdout and stderr merged", "dim")
            )
            self._poll_output()
            self._output_timer = self.set_interval(OUTPUT_POLL, self._poll_output)

    def _stop(self) -> None:
        self._generation += 1
        if self.sampler is not None:
            self.sampler.close()
        # The caller owns the initial monitor (and any spawned process).
        if self._parents:
            self.monitor.close(kill_child=False)
            for monitor in self._parents[1:]:
                monitor.close(kill_child=False)

    # -- refreshing ----------------------------------------------------

    def action_toggle_pause(self) -> None:
        if self.exited:
            return
        self.paused = not self.paused
        self._update_summary()

    def action_refresh_now(self) -> None:
        self.refresh_snapshot(force=True)

    def action_faster(self) -> None:
        self._set_interval(max(0.1, self.interval / 2))

    def action_slower(self) -> None:
        self._set_interval(min(30.0, self.interval * 2))

    def _set_interval(self, value: float) -> None:
        self.interval = value
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_interval(self.interval, self.refresh_snapshot)
        self._update_summary()

    def refresh_snapshot(self, force: bool = False) -> None:
        """Start taking a snapshot in a worker thread, unless one is in flight already."""
        # Textual removes the widgets before it stops the timers on shutdown,
        # so a tick in between finds nothing to render into.
        if not self.is_running or self.exited or self._switching:
            return
        if self.paused and not force:
            return
        if self._inflight is not None:
            self._refetch = self._refetch or force
            return
        fetch = next(self._fetch_ids)
        self._inflight = fetch
        work = partial(
            self._take_snapshot, self.monitor, self._generation, fetch, force, dict(self.sections)
        )
        self.run_worker(work, thread=True, group="snapshot", exit_on_error=False)

    def _take_snapshot(
        self, monitor: Monitor, generation: int, fetch: int, forced: bool, sections: dict
    ) -> None:
        """Runs in a worker thread: everything it hands back goes in a message."""
        snap: Snapshot | None = None
        error: ProcessExited | str | None = None
        try:
            snap = monitor.snapshot(**sections)
        except ProcessExited as e:
            error = e
        except SgrudError as e:
            error = str(e)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        self.post_message(_SnapshotTaken(generation, fetch, snap, error, forced))

    @on(_SnapshotTaken)
    def _snapshot_taken(self, message: _SnapshotTaken) -> None:
        if message.fetch == self._inflight:
            self._inflight = None
        if message.generation != self._generation or self.exited or not self.is_running:
            return  # for a target that is no longer shown
        error = message.error
        if isinstance(error, ProcessExited):
            self.mark_exited(error)
            return
        if error is not None:
            self.notify(error, severity="error", timeout=10)
        elif message.snapshot is not None and (message.forced or not self.paused):
            self.apply_snapshot(message.snapshot)
        if self._refetch:
            self._refetch = False
            self.refresh_snapshot(force=True)

    def mark_exited(self, exc: ProcessExited) -> None:
        """Freeze the UI on the last snapshot and announce the exit."""
        self.exited = exc
        self._generation += 1
        self._inflight = None
        self._refetch = False
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self.sampler is not None:
            self.sampler.stop()
        self.hotspots.freeze()
        self.notify(str(exc), severity="warning", timeout=10)
        self._update_summary()
        self._show_thread(None)
        self._show_task(None)

    # -- hotspots ------------------------------------------------------

    def action_focus_filter(self) -> None:
        select = self.query_one(f"#{self.active_tab}").query_one(ThreadFilter)
        select.focus()
        select.action_show_overlay()

    def action_toggle_mode(self) -> None:
        if self.sampler is not None and self.sampler.recorders:
            self.notify("Sampling mode is fixed for this recording", severity="warning")
            return
        self.sample_mode = MODES[(MODES.index(self.sample_mode) + 1) % len(MODES)]
        if self.sampler is not None:
            self.sampler.mode = self.sample_mode
        # Samples are not comparable across modes, so start over.
        self.action_clear_hotspots()

    def action_toggle_window(self) -> None:
        windows = (None, 30.0, 300.0)
        window = windows[(windows.index(self.hotspots.window) + 1) % len(windows)]
        if self.sampler is not None:
            self.sampler.stop()
        self.hotspots = Hotspots(window=window)
        if self.sampler is not None:
            self.sampler.hotspots = self.hotspots
            if not self.exited:
                self.sampler.start()
        if self.snapshot:
            self._update_hotspots(self.snapshot)
            self._update_flame(self.snapshot)

    def action_clear_hotspots(self) -> None:
        self.hotspots.reset()
        if self.snapshot:
            self._update_hotspots(self.snapshot)
            self._update_flame(self.snapshot)

    # -- probing -------------------------------------------------------

    def _reset_probe_info(self) -> None:
        self.query_one("#probe-info", Static).update(
            Text(
                "x runs a probe inside the target: gc thresholds and counts, allocator blocks, "
                "object types and their growth since the previous probe. t starts or stops "
                "tracemalloc there.",
                "dim",
            )
        )

    def _can_probe(self) -> bool:
        if self.exited or self._probing:
            return False
        if self._switching:
            self.notify("Wait for the process switch to finish", severity="warning")
            return False
        if self.monitor.limited is not None:
            self.notify("probing needs access to the target's memory", severity="error")
            return False
        return True

    def action_probe(self) -> None:
        """Run the probe in a thread and show the answer on the GC tab."""
        if not self._can_probe():
            return
        self._start_probe(None)

    def action_toggle_tracemalloc(self) -> None:
        """Start tracemalloc in the target, or stop it once it is known to run."""
        if not self._can_probe():
            return
        self._start_probe("stop" if self.tracemalloc else "start")

    def _start_probe(self, tracemalloc: Literal["start", "stop"] | None) -> None:
        self._probing = True
        doing = {None: "probing", "start": "starting tracemalloc", "stop": "stopping tracemalloc"}
        self.query_one("#probe-info", Static).update(Text(f"{doing[tracemalloc]}...", "dim"))
        work = partial(self._run_probe, self.monitor, self._generation, tracemalloc)
        self.run_worker(work, thread=True, group="probe", exit_on_error=False)

    def _run_probe(
        self, monitor: Monitor, generation: int, tracemalloc: Literal["start", "stop"] | None
    ) -> None:
        # A plain probe brings a type histogram to compare with the next;
        # switching tracemalloc stays cheap and skips the walk over objects.
        types = 0 if tracemalloc else PROBE_TYPES
        result: ProbeResult | None = None
        error: str | None = None
        try:
            result = monitor.probe(types=types, tracemalloc=tracemalloc)
        except SgrudError as e:
            error = str(e)
        except Exception as e:
            # Anything else would leave _probing stuck.
            error = f"{type(e).__name__}: {e}"
        self.post_message(_Probed(generation, result, error, tracemalloc))

    @on(_Probed)
    def _probed(self, message: _Probed) -> None:
        self._probing = False
        if message.generation != self._generation:
            # The target changed or exited while the probe ran.
            self._reset_probe_info()
            return
        self._show_probe(message.result, message.error)
        result = message.result
        if result is None or message.tracemalloc is None:
            return
        pid = result.pid
        if result.tracemalloc_tracing:
            frames = result.tracemalloc_nframes
            self.notify(
                f"tracemalloc is now TRACING in process {pid} ({frames} frame"
                f"{'s' if frames != 1 else ''} per allocation). Every allocation there is "
                "slower and each live block carries a trace. Press t on the GC tab to stop it.",
                severity="warning",
                timeout=12,
            )
        else:
            self.notify(
                f"tracemalloc is now OFF in process {pid}; its traces are freed.", timeout=8
            )

    def _show_probe(self, result: ProbeResult | None, error: str | None) -> None:
        self.probe_result = result if result is not None else self.probe_result
        info = self.query_one("#probe-info", Static)
        if result is None:
            info.update(Text(f"probe failed: {error}", "red"))
            return
        self.tracemalloc = result.tracemalloc_tracing
        text = Text()
        thr = "/".join(str(n) for n in result.gc_threshold)
        cnt = "/".join(str(n) for n in result.gc_count)
        text.append("probe  ", "bold")
        text.append(f"threshold {thr}  count {cnt}  ")
        if result.gc_enabled:
            text.append("enabled")
        else:
            text.append("DISABLED", "red")
        text.append(
            f"  frozen {human_count(result.gc_frozen)}  garbage {human_count(result.gc_garbage)}"
            f"  blocks {human_count(result.allocated_blocks)}  modules {result.modules}"
        )
        text.append(f"  ({human_duration(result.elapsed)} in target)", "dim")
        text.append("\ntracemalloc  ", "bold")
        if result.tracemalloc_tracing:
            text.append(f"TRACING ({result.tracemalloc_nframes} frames)", "yellow")
        else:
            text.append("off")
        if result.tracing:
            text.append(
                f"  {human_bytes(result.tracemalloc_traced)} traced,"
                f" peak {human_bytes(result.tracemalloc_peak)}"
            )
            if result.allocations:
                top = result.allocations[0]
                text.append(
                    f"  biggest {human_bytes(top.size)} at "
                    f"{top.filename.rsplit('/', 1)[-1]}:{top.lineno}",
                    "dim",
                )
        if result.tracked >= 0:
            text.append("\ntypes  ", "bold")
            text.append(
                "  ".join(f"{t.name} {human_count(t.count)}" for t in result.types[:8])
                + f"  of {human_count(result.tracked)} tracked"
            )
            baseline = self._type_baseline
            if baseline is not None and baseline.pid == result.pid:
                self._append_growth(text, baseline, result)
            self._type_baseline = result
        info.update(text)

    @staticmethod
    def _append_growth(text: Text, before: ProbeResult, after: ProbeResult) -> None:
        diffs = diff_types(before, after)
        text.append("\ngrowth ", "bold")
        text.append(f"since the previous probe, tracked {after.tracked - before.tracked:+,}  ")
        grew = [g for g in diffs if g.delta > 0][:6]
        shrank = [g for g in diffs if g.delta < 0]
        if not diffs:
            text.append("no type changed", "dim")
        for g in grew:
            text.append(f"{g.name} ", "")
            text.append(f"{g.delta:+,}{' ?' if g.uncertain else ''}  ", "yellow")
        if shrank:
            text.append(f"{len(shrank)} types shrank", "dim")

    # -- process switching ---------------------------------------------

    def _can_switch_process(self) -> bool:
        if self._switching:
            self.notify("Already switching processes", severity="warning")
            return False
        if self._probing:
            self.notify("Wait for the probe to finish", severity="warning")
            return False
        if self.sampler is not None and self.sampler.recorders:
            self.notify("Target process is fixed for this recording", severity="warning")
            return False
        return True

    @on(DataTable.RowSelected, "#children-table")
    def _inspect_child(self, event: DataTable.RowSelected) -> None:
        if not self._can_switch_process() or self.snapshot is None:
            return
        pid = self.query_one("#children-table", KeyedTable).key_at(event.cursor_row)
        child = next((c for c in self.snapshot.children if c.pid == pid), None)
        if child is None or not child.python:
            self.notify("Select a Python child process", severity="warning")
            return
        self._switching = True
        self.notify(f"Attaching to process {child.pid}...", timeout=3)
        work = partial(self._attach_worker, child.pid, self.monitor.options, dict(self.sections))
        self.run_worker(work, thread=True, group="switch", exit_on_error=False)

    def _attach_worker(self, pid: int, options: dict, sections: dict) -> None:
        """Runs in a worker thread: attach to a child and take its first snapshot."""
        monitor = None
        try:
            monitor = Monitor.attach(pid, **options)
            snap = monitor.snapshot(**sections)
        except (SgrudError, OSError, psutil.Error) as exc:
            error = str(exc)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        else:
            if not self.post_message(_Attached(monitor, snap, None, back=False)):
                monitor.close(kill_child=False)  # the interface is gone
            return
        if monitor is not None:
            monitor.close(kill_child=False)
        self.post_message(_Attached(None, None, error, back=False))

    def action_parent_process(self) -> None:
        if not self._parents or not self._can_switch_process():
            return
        self._switching = True
        work = partial(self._reattach, self._parents[-1], dict(self.sections))
        self.run_worker(work, thread=True, group="switch", exit_on_error=False)

    def _reattach(self, parent: Monitor, sections: dict) -> None:
        """Runs in a worker thread: take a fresh snapshot of the parent."""
        parent.reset_rates()
        try:
            snap = parent.snapshot(**sections)
        except (SgrudError, OSError, psutil.Error) as exc:
            self.post_message(_Attached(None, None, str(exc), back=True))
        except Exception as exc:
            self.post_message(_Attached(None, None, f"{type(exc).__name__}: {exc}", back=True))
        else:
            self.post_message(_Attached(parent, snap, None, back=True))

    @on(_Attached)
    def _attached(self, message: _Attached) -> None:
        self._switching = False
        monitor, snap = message.monitor, message.snapshot
        if message.error is not None or monitor is None or snap is None:
            self.notify(message.error or "attach failed", severity="error")
            return
        if message.back:
            previous = self.monitor
            self._parents.pop()
            self._switch_process(monitor, snap)
            previous.close(kill_child=False)
        else:
            self._parents.append(self.monitor)
            self._switch_process(monitor, snap)

    def _switch_process(self, monitor: Monitor, snap: Snapshot) -> None:
        if self.sampler is not None:
            self.sampler.close()
        self.monitor = monitor
        self._generation += 1
        self._inflight = None
        self._refetch = False
        self.hotspots = Hotspots(window=self.hotspots.window)
        self.sampler = None
        if self._sample_rate > 0 and monitor.limited is None:
            self.sampler = Sampler(
                monitor, self.hotspots, rate=self._sample_rate, mode=self.sample_mode
            ).start()
        self.exited = None
        self.paused = False
        self.probe_result = None
        self._type_baseline = None
        self.tracemalloc = None
        self._reset_probe_info()
        self.reset_view()
        self.apply_snapshot(snap)
        self._set_interval(self.interval)
        self.refresh_bindings()
        self.notify(f"Inspecting process {monitor.pid}")

    # -- output --------------------------------------------------------

    def _poll_output(self) -> None:
        """Move what the child wrote since the last call into the Output tab."""
        if self._output_done or not self.is_running:
            return
        monitor = self.root_monitor
        log = self.query_one("#output-log", RichLog)
        since = self._output_cursor
        cursor, lines = monitor.output_lines(since)
        self._output_cursor = cursor
        # Follow the tail unless the user scrolled up to read something.
        follow = log.is_vertical_scroll_end
        dropped = cursor - since - len(lines)
        keep = log.max_lines
        if keep and len(lines) > keep:
            # More than the log holds: rendering them only to trim them is waste.
            dropped += len(lines) - keep
            lines = lines[-keep:]
        if dropped > 0:
            log.write(
                Text(f"[{dropped:,} lines dropped: only the most recent are kept]", "yellow"),
                scroll_end=follow,
            )
        if lines:
            # One write for the batch: a line may carry ANSI colours, and
            # only what follows the last carriage return is what a terminal
            # would show of a line redrawn in place.
            text = "\n".join(line.rsplit("\r", 1)[-1] for line in lines)
            log.write(Text.from_ansi(text), scroll_end=follow)
            return
        returncode = monitor.returncode
        if returncode is not None:
            self._output_done = True
            if self._output_timer is not None:
                self._output_timer.stop()
            if returncode < 0:
                status = f"killed by signal {-returncode}"
            else:
                status = f"exited with code {returncode}"
            log.write(
                Text(f"[the process {status}]", "bold red" if returncode else "bold"),
                scroll_end=follow,
            )
