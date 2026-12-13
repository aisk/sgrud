"""The part of the interface that only needs snapshots, wherever they come from.

:class:`InspectorApp` lays out the tabs and renders a
:class:`~sgrud.models.Snapshot` into them. It does not know where the
snapshots come from: :class:`~sgrud.tui.live.SgrudApp` takes them from a
:class:`~sgrud.Monitor` and adds what only a live target has (the sampler,
probes, process switching, the child's output), and
:class:`~sgrud.tui.replay.ReplayApp` plays them back from a recording.
"""

from __future__ import annotations

import itertools
import os
import time
from collections import deque
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.notifications import SeverityLevel
from textual.widgets import (
    DataTable,
    Footer,
    Input,
    Label,
    RichLog,
    Select,
    Sparkline,
    Static,
    TabbedContent,
    TabPane,
    Tabs,
    Tree,
)
from textual.widgets.tree import TreeNode

from ..errors import ProcessExited
from ..format import (
    activity_rows,
    describe_file,
    format_snapshot,
    human_bytes,
    human_count,
    human_duration,
    human_rate,
    ipc_summary,
    memory_rows,
    percent,
    short_path,
)
from ..models import GCCollection, Snapshot, Task, Thread, ThreadStatus, leaf_frame
from ..profile import Hotspots
from ..recording import snapshot_json
from ..sampler import Sampler

if TYPE_CHECKING:
    # Imported when first needed, see InspectorApp._diagnose.
    from ..diagnose import Finding

from .widgets import (
    SEVERITIES,
    SEVERITY_STYLES,
    FlameGraph,
    HelpScreen,
    KeyedTable,
    RowFilter,
    StackPanel,
    Summary,
    ThreadFilter,
    finding_badge,
)

#: Points kept for the sparklines.
HISTORY = 120
#: Snapshots kept for :func:`sgrud.diagnose.diagnose`.
RECENT = 10
#: Rows the hotspots table shows at most.
HOT_ROWS = 200

#: The tabs in the order of their number keys.
TABS = ("threads", "tasks", "gc", "process", "hotspots", "flame", "ipc", "findings", "output")

#: Thread table orders, cycled with ``s``: (name, column it marks, descending).
THREAD_SORTS = (("tid", "tid", False), ("cpu", "cpu", True), ("name", "name", False))


def _status_text(status: ThreadStatus) -> Text:
    label = status.describe()
    if status & ThreadStatus.HAS_EXCEPTION:
        style = "bold red"
    elif status & ThreadStatus.HAS_GIL:
        style = "bold green"
    elif status & ThreadStatus.GIL_REQUESTED:
        style = "yellow"
    elif status & ThreadStatus.ON_CPU:
        style = "cyan"
    else:
        style = "dim"
    return Text(label, style=style)


def _latest_collection(snap: Snapshot) -> GCCollection | None:
    """The most recent collection of any generation."""
    latest = None
    for g in snap.gc:
        if g.history and (latest is None or g.history[0].stopped_at > latest.stopped_at):
            latest = g.history[0]
    return latest


_KIND_STYLES = {"pipe": "yellow", "socket": "green", "shm": "magenta", "anon": "dim"}


def _waiting_threads(snap: Snapshot) -> dict[int, tuple[Thread, str]]:
    """Descriptor to (thread blocked on it, name of the call)."""
    out: dict[int, tuple[Thread, str]] = {}
    for t in snap.threads:
        if t.syscall is not None and t.syscall.fd >= 0:
            out.setdefault(t.syscall.fd, (t, t.syscall.name))
    return out


def _kernel_text(t: Thread) -> str:
    """The threads table's kernel column: the system call, or the wait reason."""
    sc = t.syscall
    if sc is None:
        return t.wait_reason
    return sc.name if sc.fd < 0 else f"{sc.name}(fd {sc.fd})"


def _kernel_note(t: Thread, snap: Snapshot) -> str:
    """One line on what a thread is blocked in, what it waits for and what its descriptor is."""
    if not t.kernel_wait:
        return ""
    note = f"in {t.kernel_wait}"
    if t.wait_chain is not None:
        note += f", waits for {t.wait_chain.describe()}"
    sc = t.syscall
    if sc is None or snap.ipc is None or sc.fd < 0:
        return note
    f = snap.ipc.file(sc.fd)
    if f is None:
        return note
    if f.kind == "socket":
        note = f"in {sc.name}(fd {sc.fd} {describe_file(f)})"
    if f.shared_with:
        note += f", shared with pid {', '.join(map(str, f.shared_with))}"
    others = snap.ipc.same_object(sc.fd)
    if others:
        note += ", also fd " + ", ".join(f"{o.fd} ({o.mode})" for o in others) + " here"
    return note


def _top_frame(frames) -> str:
    leaf = leaf_frame(frames)
    if leaf is not None:
        return f"{leaf.funcname}  {short_path(leaf.filename)}:{leaf.lineno}"
    return frames[0].funcname if frames else ""


def _matches(needle: str, *fields: object) -> bool:
    """Whether the case-insensitive ``needle`` occurs in any of the fields."""
    if not needle:
        return True
    needle = needle.lower()
    return any(needle in str(f).lower() for f in fields)


def _group_lines(rows: Sequence[tuple[str, list[tuple[str, str]]]]) -> list[str]:
    """``label    headline   name value ...`` lines of :func:`sgrud.format.memory_rows`."""
    lines = []
    for label, pairs in rows:
        cells = [f"{name} {value}".strip() for name, value in pairs]
        lines.append(f"{label:<8} " + "   ".join(cells))
    return lines


class InspectorApp(App[int]):
    """Renders snapshots into the tabs. Subclasses decide where snapshots come from.

    A subclass calls :meth:`apply_snapshot` for every new snapshot and
    overrides the hooks below (:meth:`_start`, :meth:`_stop`,
    :meth:`banner`, :meth:`summary_status`, :meth:`samples_note`,
    :attr:`has_output`) to describe its source.
    """

    TITLE = "sgrud"
    CSS = """
    Summary { height: 1; background: $primary-background; }
    #banner { height: auto; padding: 0 1; background: $warning 30%; color: $text; }
    #tabs { height: 1fr; }
    #left { width: 3fr; }
    .stack { width: 2fr; border-left: solid $secondary; padding: 0 1; }
    DataTable { height: 1fr; }
    Tree { height: 1fr; }
    #memhist, #cpuhist, #faulthist, #heaphist, #gchist { height: 3; }
    #gc-info { height: 2; padding: 0 1; }
    #probe-info { height: auto; max-height: 14; padding: 0 1; color: $text-muted; }
    #gc-table { height: auto; }
    #hot-bar, #flame-bar { height: 3; }
    #hot-filter, #flame-filter { width: 40; }
    #hot-info, #flame-info { padding: 1 2; color: $text-muted; }
    #flame-scroll { height: 1fr; align-vertical: bottom; }
    #flame-status { height: 2; padding: 0 1; border-top: solid $secondary; }
    .hist-label { color: $text-muted; }
    #procinfo { padding: 1; height: auto; }
    #children-label { padding: 0 1; color: $text-muted; }
    #children-table { height: 1fr; }
    #ipc-info { padding: 1; height: auto; }
    #ipc-table { height: 1fr; }
    #findings-info { padding: 0 1; height: auto; color: $text-muted; }
    #findings-table { height: 1fr; }
    #finding-detail { height: auto; max-height: 10; padding: 0 1; border-top: solid $secondary; }
    #output-log { height: 1fr; }
    #row-filter { display: none; }
    """
    # Focus always lives in the active tab's content, never on the tab bar,
    # so the arrow keys drive tables, trees and the flame graph while tab
    # switching has keys of its own. ``tab`` takes priority over Textual's
    # focus cycling because no pane has more than one main widget; the
    # thread filter is reached with ``f`` and the row filter with ``/``.
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("question_mark", "help", "Help", key_display="?"),
        Binding("+,=", "faster", "Faster", key_display="+"),
        Binding("-", "slower", "Slower"),
        Binding("1", "tab('threads')", "Tabs", key_display="1-9 tab"),
        Binding("2", "tab('tasks')", "Tasks", show=False),
        Binding("3", "tab('gc')", "GC", show=False),
        Binding("4", "tab('process')", "Process", show=False),
        Binding("5", "tab('hotspots')", "Hotspots", show=False),
        Binding("6", "tab('flame')", "Flame", show=False),
        Binding("7", "tab('ipc')", "IPC", show=False),
        Binding("8", "tab('findings')", "Findings", show=False),
        Binding("9", "tab('output')", "Output", show=False),
        Binding("tab", "next_tab", "Next tab", show=False, priority=True),
        Binding("shift+tab", "previous_tab", "Previous tab", show=False, priority=True),
        Binding("slash", "filter_rows", "Filter rows", key_display="/"),
        Binding("s", "sort", "Sort"),
        Binding("l", "toggle_lines", "Lines/functions"),
        Binding("d", "dump", "Save snapshot", show=False),
    ]

    #: The widget that gets focus when a tab becomes active.
    TAB_CONTENT = {
        "threads": "#threads-table",
        "tasks": "#tasks-tree",
        "gc": "#gc-table",
        "process": "#children-table",
        "hotspots": "#hot-table",
        "flame": "#flame-graph",
        "ipc": "#ipc-table",
        "findings": "#findings-table",
        "output": "#output-log",
    }

    #: Keys that only make sense (and only show in the footer) on some tabs.
    TAB_ACTIONS: ClassVar[dict[str, tuple[str, ...]]] = {
        "filter_rows": ("threads", "hotspots", "ipc"),
        "sort": ("threads", "hotspots"),
        "toggle_lines": ("hotspots",),
    }

    #: Help lines for the keys of this class: (keys, what they do, where).
    KEY_HELP: ClassVar[list[tuple[str, str, str]]] = [
        ("q", "quit", "everywhere"),
        ("?", "this help", "everywhere"),
        (
            "1-9",
            "go to tab 1 Threads ... 9 Output (Output only with captured output)",
            "everywhere",
        ),
        ("tab / shift+tab", "next / previous tab", "everywhere"),
        ("d", "save the snapshot shown as sgrud-PID-TIME.json and .txt here", "everywhere"),
        (
            "/",
            "filter rows by text; enter keeps the filter, escape clears it",
            "Threads, Hotspots, IPC",
        ),
        ("s", "sort threads by tid, cpu% or name", "Threads"),
        ("s", "order functions by self or total samples", "Hotspots (functions)"),
        ("l", "show source lines instead of functions, and back", "Hotspots"),
        ("arrows, pgup/pgdn", "move through the table or tree", "every tab"),
        ("space / enter", "collapse or expand a task", "Tasks"),
        ("arrows", "move between frames; up is the callee", "Flame"),
        ("enter / backspace / esc", "zoom in / out / reset", "Flame"),
    ]

    def __init__(self) -> None:
        super().__init__()
        #: Samples behind the Hotspots and Flame tabs and GC trigger sites.
        self.hotspots = Hotspots()
        #: The sampler filling :attr:`hotspots`, ``None`` without one.
        self.sampler: Sampler | None = None
        self.hot_sort = "self"
        #: Whether the Hotspots tab lists source lines instead of functions.
        self.hot_lines = False
        self.hot_thread: int | None = None
        # None forces the next snapshot to rebuild the thread filters.
        self._hot_options: tuple[int, ...] | None = None
        #: One of the names in :data:`THREAD_SORTS`.
        self.thread_sort = "tid"
        #: The ``/`` filter text of each tab that has one.
        self.filters: dict[str, str] = {}
        self._filter_tab: str | None = None
        self.paused = False
        #: Set once the target has gone away. The last snapshot is kept.
        self.exited: ProcessExited | None = None
        self.snapshot: Snapshot | None = None
        self.rss_history: deque[int] = deque(maxlen=HISTORY)
        self.cpu_history: deque[float] = deque(maxlen=HISTORY)
        self.fault_history: deque[float] = deque(maxlen=HISTORY)
        self.heap_history: deque[int] = deque(maxlen=HISTORY)
        self.gc_history: deque[float] = deque(maxlen=HISTORY)
        #: The last few snapshots, oldest first, for the findings.
        self.recent: deque[Snapshot] = deque(maxlen=RECENT)
        #: What :func:`sgrud.diagnose.diagnose` found in :attr:`recent`, worst first.
        self.findings: list[Finding] = []
        self._findings_error: str | None = None
        self._selected_tid: int | None = None
        self._selected_task: int | None = None
        self._last_thread: Thread | None = None
        self._last_task: Task | None = None
        #: Ids of the tasks the user collapsed in the tree.
        self._collapsed_tasks: set[int] = set()

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = False,
    ) -> None:
        """As :meth:`App.notify`, but plain text by default: messages quote paths and errors."""
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=markup)

    # -- hooks for subclasses ------------------------------------------

    @property
    def has_output(self) -> bool:
        """Whether there is an Output tab, see :class:`~sgrud.tui.live.SgrudApp`."""
        return False

    @property
    def limited(self) -> str | None:
        """Why the target's memory could not be read, ``None`` with full access."""
        return self.snapshot.errors.get("attach") if self.snapshot is not None else None

    def banner(self) -> Text | None:
        """The line above the tabs, ``None`` for none."""
        limited = self.limited
        if limited is None:
            return None
        return Text.assemble(
            ("LIMITED MODE  ", "bold"),
            "stacks, tasks, GC and hotspots are unavailable: ",
            limited,
        )

    def summary_interval(self) -> float | None:
        return None

    def summary_status(self) -> Text | None:
        """What replaces the PAUSED / EXITED marker on the summary line."""
        return None

    def samples_note(self) -> Text | None:
        """Why there are no samples, ``None`` when the sampler runs."""
        return Text("no sampler", "dim")

    def diagnose_hotspots(self) -> Hotspots | None:
        """The samples handed to the findings, ``None`` when there are none."""
        return None

    def help_note(self) -> str:
        return ""

    def _start(self) -> None:
        """Called once the widgets exist: start producing snapshots."""

    def _stop(self) -> None:
        """Called on unmount: release whatever :meth:`_start` acquired."""

    # -- layout --------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Summary(id="summary")
        yield Static("", id="banner")
        with TabbedContent(id="tabs"):
            with TabPane("Threads", id="threads"):
                with Horizontal():
                    with Vertical(id="left"):
                        yield KeyedTable(id="threads-table", cursor_type="row", zebra_stripes=True)
                    yield StackPanel("", id="thread-stack", classes="stack")
            with TabPane("Tasks", id="tasks"):
                with Horizontal():
                    with Vertical(id="left"):
                        yield Tree("asyncio", id="tasks-tree")
                    yield StackPanel("", id="task-stack", classes="stack")
            with TabPane("GC", id="gc"):
                yield Static("", id="gc-info")
                yield Static("", id="probe-info")
                yield Label("tracked objects", classes="hist-label")
                yield Sparkline([], id="heaphist")
                yield Label("time in gc %", classes="hist-label")
                yield Sparkline([], id="gchist")
                yield KeyedTable(id="gc-table", cursor_type="row")
                history = KeyedTable(id="gc-history", cursor_type="none")
                history.can_focus = False
                yield history
            with TabPane("Process", id="process"):
                yield Label("rss", classes="hist-label")
                yield Sparkline([], id="memhist")
                yield Label("cpu %", classes="hist-label")
                yield Sparkline([], id="cpuhist")
                yield Label("page faults /s", classes="hist-label")
                yield Sparkline([], id="faulthist")
                yield Static("", id="procinfo")
                yield Static("", id="children-label")
                yield KeyedTable(id="children-table", cursor_type="row", zebra_stripes=True)
            with TabPane("Hotspots", id="hotspots"):
                with Horizontal(id="hot-bar"):
                    yield ThreadFilter(
                        [("all threads", -1)], value=-1, allow_blank=False, id="hot-filter"
                    )
                    yield Static("", id="hot-info")
                yield KeyedTable(id="hot-table", cursor_type="row", zebra_stripes=True)
            with TabPane("Flame", id="flame"):
                with Horizontal(id="flame-bar"):
                    yield ThreadFilter(
                        [("all threads", -1)], value=-1, allow_blank=False, id="flame-filter"
                    )
                    yield Static("", id="flame-info")
                with VerticalScroll(id="flame-scroll", can_focus=False):
                    yield FlameGraph(id="flame-graph")
                yield Static("", id="flame-status")
            with TabPane("IPC", id="ipc"):
                yield Static("", id="ipc-info")
                yield KeyedTable(id="ipc-table", cursor_type="row", zebra_stripes=True)
            with TabPane("Findings", id="findings"):
                yield Static("", id="findings-info")
                yield KeyedTable(id="findings-table", cursor_type="row", zebra_stripes=True)
                yield Static("", id="finding-detail")
            if self.has_output:
                with TabPane("Output", id="output"):
                    yield RichLog(id="output-log", max_lines=OUTPUT_KEEP, wrap=False)
        yield RowFilter(id="row-filter")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#threads-table", KeyedTable).set_columns(*self._thread_columns(False))
        self.query_one("#gc-table", KeyedTable).set_columns(*self._gc_columns(False))
        self.query_one("#gc-history", KeyedTable).set_columns(*self._gc_history_columns(False))
        self.query_one("#hot-table", KeyedTable).set_columns(*self._hot_columns())
        self.query_one("#children-table", KeyedTable).set_columns(
            ("pid", "pid"),
            ("kind", "kind"),
            ("state", "state"),
            ("cpu", "cpu%"),
            ("rss", "rss"),
            ("threads", "threads"),
            ("command", "command"),
        )
        self.query_one("#ipc-table", KeyedTable).set_columns(
            ("fd", "fd"),
            ("kind", "kind"),
            ("mode", "mode"),
            ("object", "object"),
            ("shared", "shared with"),
            ("thread", "thread"),
        )
        self.query_one("#findings-table", KeyedTable).set_columns(
            ("severity", "severity"), ("title", "finding"), ("code", "code")
        )
        self.query_one("#flame-scroll", VerticalScroll).anchor()
        self.query_one(Tabs).can_focus = False
        self._update_banner()
        self._focus_content()
        self._start()

    def on_unmount(self) -> None:
        self._stop()

    # -- bindings ------------------------------------------------------

    @property
    def active_tab(self) -> str:
        return self.query_one("#tabs", TabbedContent).active

    @property
    def tab_ids(self) -> tuple[str, ...]:
        return tuple(t for t in TABS if t != "output" or self.has_output)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "tab":
            return bool(parameters) and parameters[0] in self.tab_ids
        tabs = self.TAB_ACTIONS.get(action)
        if tabs is not None:
            try:
                active = self.active_tab
            except NoMatches:
                return False
            if active not in tabs:
                return False
        return self.action_enabled(action)

    def action_enabled(self, action: str) -> bool:
        """Whether ``action`` applies, past the tab scoping of :attr:`TAB_ACTIONS`."""
        if action == "toggle_lines" or (action == "sort" and self.active_tab == "hotspots"):
            # Nothing to order without samples, and lines have one order.
            if self.samples_note() is not None:
                return False
            return action == "toggle_lines" or not self.hot_lines
        return True

    def help_rows(self) -> list[tuple[str, str, str]]:
        rows: list[tuple[str, str, str]] = []
        for cls in reversed(type(self).__mro__):
            rows.extend(cls.__dict__.get("KEY_HELP", ()))
        return rows

    def action_help(self) -> None:
        if isinstance(self.screen, HelpScreen):
            return
        self.push_screen(HelpScreen("sgrud keys", self.help_rows(), self.help_note()))

    def action_tab(self, tab: str) -> None:
        if tab in self.tab_ids:
            self.query_one("#tabs", TabbedContent).active = tab

    def action_next_tab(self) -> None:
        self.query_one(Tabs).action_next_tab()

    def action_previous_tab(self) -> None:
        self.query_one(Tabs).action_previous_tab()

    def action_faster(self) -> None:
        pass

    def action_slower(self) -> None:
        pass

    def _focus_content(self) -> None:
        selector = self.TAB_CONTENT.get(self.active_tab)
        if selector is None:
            self.screen.set_focus(None)
        else:
            self.query_one(selector).focus()

    @on(TabbedContent.TabActivated)
    def _tab_changed(self, event: TabbedContent.TabActivated) -> None:
        self.refresh_bindings()
        if event.pane.id == "flame" and self.snapshot:
            # The tree is only rebuilt while the tab is visible.
            self._update_flame(self.snapshot)
        self._sync_filter_box()
        self._focus_content()

    @on(ThreadFilter.Closed)
    def _filter_closed(self, event: ThreadFilter.Closed) -> None:
        # Select re-focuses itself after a choice or escape. Only take the
        # focus away in that case, not when the user clicked elsewhere.
        if event.select.has_focus:
            self._focus_content()

    @on(Select.Changed, "#hot-filter, #flame-filter")
    def _hot_filter_changed(self, event: Select.Changed) -> None:
        value = event.value
        self.hot_thread = value if isinstance(value, int) and value != -1 else None
        # The Hotspots and Flame tabs share one thread filter.
        for select in self.query(Select):
            if select is not event.select and select.value != value:
                select.value = value
        if self.snapshot:
            self._update_hotspots(self.snapshot)
            self._update_flame(self.snapshot)

    # -- sorting, filtering, saving ------------------------------------

    def action_sort(self) -> None:
        if self.active_tab == "threads":
            names = [name for name, _, _ in THREAD_SORTS]
            self.thread_sort = names[(names.index(self.thread_sort) + 1) % len(names)]
            if self.snapshot:
                self._update_threads(self.snapshot)
            return
        self.hot_sort = "total" if self.hot_sort == "self" else "self"
        if self.snapshot:
            self._update_hotspots(self.snapshot)

    def action_toggle_lines(self) -> None:
        self.hot_lines = not self.hot_lines
        self.refresh_bindings()
        if self.snapshot:
            self._update_hotspots(self.snapshot)

    def action_filter_rows(self) -> None:
        box = self.query_one(RowFilter)
        tab = self.active_tab
        self._filter_tab = tab
        with box.prevent(Input.Changed):
            box.value = self.filters.get(tab, "")
        box.placeholder = f"filter the {tab} rows: enter keeps it, escape clears it"
        box.display = True
        box.focus()

    def _sync_filter_box(self) -> None:
        """Show the active tab's filter under the tabs while it has one."""
        box = self.query_one(RowFilter)
        tab = self.active_tab
        text = self.filters.get(tab, "")
        self._filter_tab = tab if text else None
        with box.prevent(Input.Changed):
            box.value = text
        box.display = bool(text)

    def _rerender(self, tab: str) -> None:
        snap = self.snapshot
        if snap is None:
            return
        if tab == "threads":
            self._update_threads(snap)
        elif tab == "hotspots":
            self._update_hotspots(snap)
        elif tab == "ipc":
            self._update_ipc(snap)

    @on(Input.Changed, "#row-filter")
    def _row_filter_changed(self, event: Input.Changed) -> None:
        tab = self._filter_tab
        if tab is None:
            return
        if event.value:
            self.filters[tab] = event.value
        else:
            self.filters.pop(tab, None)
        self._rerender(tab)

    @on(Input.Submitted, "#row-filter")
    def _row_filter_submitted(self) -> None:
        self._sync_filter_box()
        self._focus_content()

    @on(RowFilter.Cancelled)
    def _row_filter_cancelled(self) -> None:
        tab = self._filter_tab or self.active_tab
        if self.filters.pop(tab, None) is not None:
            self._rerender(tab)
        self._sync_filter_box()
        self._focus_content()

    def action_dump(self) -> None:
        """Save the snapshot on screen as JSON and as text in the current directory."""
        snap = self.snapshot
        if snap is None:
            self.notify("No snapshot to save yet", severity="warning")
            return
        try:
            data = snapshot_json(snap)
        except ValueError as e:
            self.notify(f"Cannot save the snapshot as JSON: {e}", severity="error")
            return
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(snap.timestamp))
        try:
            for n in itertools.count():
                base = f"sgrud-{snap.process.pid}-{stamp}" + (f"-{n}" if n else "")
                try:
                    with open(base + ".json", "x", encoding="utf-8") as f:
                        f.write(data + "\n")
                except FileExistsError:
                    continue
                break
            with open(base + ".txt", "w", encoding="utf-8") as f:
                f.write(format_snapshot(snap) + "\n")
        except OSError as e:
            self.notify(f"Cannot save the snapshot: {e}", severity="error")
            return
        path = os.path.abspath(base)
        self.notify(f"Saved {path}.json and .txt", timeout=8)

    # -- data flow -----------------------------------------------------

    def apply_snapshot(self, snap: Snapshot) -> None:
        """Take in a new snapshot and render it. Public so tests can drive the UI."""
        self.record_snapshot(snap)
        self.render_snapshot(snap)

    def record_snapshot(self, snap: Snapshot) -> None:
        """Add a snapshot to the histories and the findings' window, without rendering."""
        self.rss_history.append(snap.process.memory.rss)
        if snap.process.cpu_percent is not None:
            self.cpu_history.append(snap.process.cpu_percent)
        if snap.process.fault_rate is not None:
            self.fault_history.append(snap.process.fault_rate)
        latest = _latest_collection(snap)
        if latest is not None:
            self.heap_history.append(latest.heap_size)
        if snap.gc_time_share is not None:
            self.gc_history.append(snap.gc_time_share * 100)
        self.recent.append(snap)

    def clear_history(self) -> None:
        for history in (
            self.rss_history,
            self.cpu_history,
            self.fault_history,
            self.heap_history,
            self.gc_history,
            self.recent,
        ):
            history.clear()

    def render_snapshot(self, snap: Snapshot) -> None:
        """Show ``snap`` in every tab."""
        self.snapshot = snap
        self._update_findings()
        self._update_summary()
        self._update_banner()
        self._update_threads(snap)
        self._update_tasks(snap)
        self._update_gc(snap)
        self._update_process(snap)
        self._update_ipc(snap)
        self._update_hotspots(snap)
        if self.active_tab == "flame":
            self._update_flame(snap)

    def reset_view(self) -> None:
        """Forget the selection and rows of a target, before showing another one."""
        self.clear_history()
        self.hot_thread = None
        self._hot_options = None
        self._selected_tid = self._selected_task = None
        self._last_thread = self._last_task = None
        self._collapsed_tasks.clear()
        self.query_one("#thread-stack", StackPanel).show("", ())
        self.query_one("#task-stack", StackPanel).show("", ())
        # Rows of another process: drop them with their cursor, which would
        # otherwise sit on whatever the new process has in that row.
        self.query_one("#threads-table", KeyedTable).set_rows(())
        self.query_one("#threads-table", KeyedTable).move_cursor(row=0)
        tree = self.query_one("#tasks-tree", Tree)
        tree.clear()
        tree.cursor_line = -1
        self.query_one(FlameGraph).set_tree(self.hotspots.call_tree())

    def _update_summary(self) -> None:
        if self.snapshot:
            self.query_one(Summary).update_from(
                self.snapshot,
                self.summary_interval(),
                self.paused,
                self.exited,
                status=self.summary_status(),
                badge=finding_badge(self.findings),
            )

    def _update_banner(self) -> None:
        banner = self.query_one("#banner", Static)
        text = self.banner()
        banner.display = text is not None
        banner.update(text or "")

    # -- threads -------------------------------------------------------

    def _thread_columns(self, wait: bool) -> list[tuple[str, str]]:
        columns = [
            ("tid", "tid"),
            ("name", "name"),
            ("status", "status"),
            ("st", "st"),
            ("cpu", "cpu%"),
        ]
        if wait:
            columns.append(("wait", "wait%"))
        columns += [("utime", "utime"), ("kernel", "kernel"), ("where", "where")]
        for name, column, descending in THREAD_SORTS:
            if name == self.thread_sort:
                columns = [
                    (key, label + (" ▼" if descending else " ▲") if key == column else label)
                    for key, label in columns
                ]
        return columns

    def _sorted_threads(self, snap: Snapshot) -> list[Thread]:
        threads = list(snap.threads)
        if self.thread_sort == "cpu":
            threads.sort(key=lambda t: -1.0 if t.cpu_percent is None else t.cpu_percent)
            threads.reverse()
        elif self.thread_sort == "name":
            threads.sort(key=lambda t: (t.name.lower(), t.tid))
        return threads

    def _update_threads(self, snap: Snapshot) -> None:
        table = self.query_one("#threads-table", KeyedTable)
        wait = any(t.sched_wait is not None for t in snap.threads)
        table.set_columns(*self._thread_columns(wait))
        needle = self.filters.get("threads", "")
        rows = []
        for t in self._sorted_threads(snap):
            cells: list[Any] = [
                str(t.tid),
                t.name,
                _status_text(t.status),
                t.state,
                percent(t.cpu_percent),
            ]
            if wait:
                cells.append(percent(t.sched_wait_percent))
            cells += [f"{t.user_time + t.system_time:.2f}", _kernel_text(t), _top_frame(t.frames)]
            if needle and not _matches(
                needle, t.tid, t.name, t.status.describe(), t.state, cells[-2], cells[-1]
            ):
                continue
            rows.append((t.tid, cells))
        table.set_rows(rows)
        if self._selected_tid is None and rows:
            self._selected_tid = int(rows[0][0])
        self._show_thread(snap.thread(self._selected_tid) if self._selected_tid else None)

    def _show_thread(self, t: Thread | None) -> None:
        panel = self.query_one("#thread-stack", StackPanel)
        if t is not None:
            self._last_thread = t
            note = ""
            if self.snapshot is not None:
                note = _kernel_note(t, self.snapshot)
            panel.show(f"[{t.tid}] {t.name}  {t.status.describe()}", t.frames, note=note)
            return
        last = self._last_thread
        if last is None:
            panel.show("no thread selected", ())
        else:
            reason = "process exited" if self.exited else "thread gone"
            panel.show(
                f"[{last.tid}] {last.name}  ({reason}, last seen stack)", last.frames, stale=True
            )

    @on(DataTable.RowHighlighted, "#threads-table")
    def _thread_highlighted(self, event: DataTable.RowHighlighted) -> None:
        key = self.query_one("#threads-table", KeyedTable).key_at(event.cursor_row)
        if not isinstance(key, int) or self.snapshot is None:
            return
        self._selected_tid = key
        self._show_thread(self.snapshot.thread(key))

    # -- tasks ---------------------------------------------------------

    def _update_tasks(self, snap: Snapshot) -> None:
        tree = self.query_one("#tasks-tree", Tree)
        children = snap.task_children()
        tree.root.label = f"asyncio ({len(snap.tasks)} tasks)"
        if "tasks" not in snap.errors:
            # A failed read is no reason to forget what the user collapsed.
            self._collapsed_tasks &= {t.id for t in snap.tasks}
        cursor_line = tree.cursor_line
        in_view = tree.scroll_y <= cursor_line < tree.scroll_y + max(tree.size.height, 1)
        tree.clear()
        # The first node of every task, in display order: a task awaited by
        # several others appears under each of them.
        nodes: dict[int, TreeNode] = {}

        def add(parent: TreeNode, task: Task, seen: frozenset[int]) -> None:
            label = Text.assemble(
                (task.name, "bold"),
                f"  {task.frames[0].funcname if task.frames else '?'}",
                (f"  tid {task.thread_id}", "dim"),
            )
            kids = children.get(task.id, [])
            node = parent.add(
                label,
                data=task.id,
                expand=task.id not in self._collapsed_tasks,
                allow_expand=bool(kids),
            )
            nodes.setdefault(task.id, node)
            if task.id in seen:
                node.add_leaf("(cycle)")
                return
            for k in kids:
                add(node, k, seen | {task.id})

        for root in children.get(None, []):
            add(tree.root, root, frozenset())
        tree.root.expand()
        if cursor_line >= 0:
            target = nodes.get(self._selected_task) if self._selected_task is not None else None
            # Under a collapsed parent the task has no line: use the parent.
            while target is not None and not all(
                n.is_expanded for n in _ancestors(target) if n is not tree.root
            ):
                target = target.parent
            tree.get_node_at_line(0)  # lays the lines out, so node.line is valid
            if target is not None and target.line >= 0:
                tree.cursor_line = target.line
                if in_view:
                    tree.scroll_to_node(target, animate=False)
            else:
                tree.cursor_line = min(cursor_line, tree.last_line)
        if self._selected_task is None and snap.tasks:
            roots = children.get(None, [])
            self._selected_task = (roots[0] if roots else snap.tasks[0]).id
        self._show_task(snap.task(self._selected_task) if self._selected_task else None)

    def _show_task(self, task: Task | None) -> None:
        panel = self.query_one("#task-stack", StackPanel)
        if task is not None:
            self._last_task = task
            panel.show(f"{task.name} (0x{task.id:x})", task.frames)
            return
        last = self._last_task
        if last is None:
            panel.show("select a task", ())
        else:
            reason = "process exited" if self.exited else "task finished"
            panel.show(
                f"{last.name} (0x{last.id:x})  ({reason}, last seen stack)", last.frames, stale=True
            )

    @on(Tree.NodeHighlighted, "#tasks-tree")
    def _task_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if isinstance(event.node.data, int) and self.snapshot is not None:
            self._selected_task = event.node.data
            self._show_task(self.snapshot.task(self._selected_task))

    @on(Tree.NodeCollapsed, "#tasks-tree")
    def _task_collapsed(self, event: Tree.NodeCollapsed) -> None:
        if isinstance(event.node.data, int):
            self._collapsed_tasks.add(event.node.data)

    @on(Tree.NodeExpanded, "#tasks-tree")
    def _task_expanded(self, event: Tree.NodeExpanded) -> None:
        if isinstance(event.node.data, int):
            self._collapsed_tasks.discard(event.node.data)

    # -- gc ------------------------------------------------------------

    @staticmethod
    def _gc_columns(interps: bool) -> list[tuple[str, str]]:
        columns = [("interp", "interp")] if interps else []
        return columns + [
            ("gen", "gen"),
            ("collections", "collections"),
            ("rate", "rate"),
            ("time", "time%"),
            ("mean", "mean"),
            ("collected", "collected"),
            ("uncollectable", "uncollectable"),
            ("objects", "objects"),
        ]

    @staticmethod
    def _gc_history_columns(interps: bool) -> list[tuple[str, str]]:
        columns = [("interp", "interp")] if interps else []
        return columns + [
            ("gen", "gen"),
            ("index", "#"),
            ("ago", "ago"),
            ("duration", "duration"),
            ("collected", "collected"),
            ("survivors", "survivors"),
            ("objects", "objects"),
        ]

    def _update_gc(self, snap: Snapshot) -> None:
        self.query_one("#heaphist", Sparkline).data = list(self.heap_history)
        self.query_one("#gchist", Sparkline).data = list(self.gc_history)
        self.query_one("#gc-info", Static).update(self._gc_info(snap))
        # With sub-interpreters each row says whose collector it is.
        interps = len(snap.gc_interpreters) > 1
        table = self.query_one("#gc-table", KeyedTable)
        table.set_columns(*self._gc_columns(interps))
        rows = []
        for g in snap.gc:
            cells = [
                str(g.generation),
                str(g.collections),
                human_rate(g.rate),
                "-" if g.time_share is None else f"{g.time_share * 100:.2f}",
                human_duration(g.mean_duration),
                str(g.collected),
                str(g.uncollectable),
                human_count(g.heap_size),
            ]
            if interps:
                cells.insert(0, "main" if g.interpreter_id == 0 else str(g.interpreter_id))
            rows.append(((g.interpreter_id, g.generation), cells))
        table.set_rows(rows)
        hist = self.query_one("#gc-history", KeyedTable)
        hist.set_columns(*self._gc_history_columns(interps))
        collections = sorted(
            (c for g in snap.gc for c in g.history), key=lambda c: c.stopped_at, reverse=True
        )
        history = []
        for c in collections[:50]:
            cells = [
                str(c.generation),
                str(c.index),
                "?" if c.age is None else human_duration(max(c.age, 0.0)),
                human_duration(c.duration),
                human_count(c.collected),
                human_count(c.survivors),
                human_count(c.heap_size),
            ]
            if interps:
                cells.insert(0, "main" if c.interpreter_id == 0 else str(c.interpreter_id))
            history.append(((c.interpreter_id, c.generation, c.index), cells))
        hist.set_rows(history)

    def _gc_info(self, snap: Snapshot) -> Text:
        info = Text(no_wrap=True, overflow="ellipsis")
        share = snap.gc_time_share
        if share is None:
            info.append("waiting for a second snapshot", "dim")
        else:
            info.append(f"time in gc {share * 100:.2f}%", "bold")
            info.append(f"  {human_rate(snap.gc_rate)} collections")
        interps = snap.gc_interpreters
        if len(interps) > 1:
            info.append(f"  {len(interps)} interpreters")
        latest = _latest_collection(snap)
        if latest is not None:
            info.append(f"  {human_count(latest.heap_size)} tracked objects")
            anon = snap.process.memory.anon or snap.process.memory.uss
            if anon and latest.heap_size:
                info.append(f"  {human_bytes(anon // latest.heap_size)} anon per object")
        for t in snap.collecting:
            info.append(f"  COLLECTING in {t.name or t.tid}", "bold red")
        info.append("\n")
        note = self.samples_note()
        if note is not None:
            info.append("trigger sites: ", "dim")
            info.append_text(note)
        else:
            gc_samples, samples, sites = self.hotspots.gc_sites(limit=4)
            if not samples:
                info.append("waiting for samples", "dim")
            else:
                info.append(f"in gc {100 * gc_samples / samples:.1f}% of {samples} samples")
                if sites:
                    info.append("  triggered from ", "dim")
                    info.append(", ".join(f"{site.funcname} {site.percent:.1f}%" for site in sites))
        return info

    # -- process -------------------------------------------------------

    def _update_process(self, snap: Snapshot) -> None:
        self.query_one("#memhist", Sparkline).data = list(self.rss_history)
        self.query_one("#cpuhist", Sparkline).data = list(self.cpu_history)
        self.query_one("#faulthist", Sparkline).data = list(self.fault_history)
        p = snap.process
        lines = [
            f"exe      {p.exe}",
            f"cmdline  {' '.join(p.cmdline)}",
            f"state    {p.state}    uptime {human_duration(p.uptime)}    threads {p.num_threads}",
            f"cpu      {percent(p.cpu_percent).strip()}%"
            f"   user {p.user_time:.2f}s   sys {p.system_time:.2f}s",
        ]
        lines += _group_lines(memory_rows(p))
        lines += _group_lines(activity_rows(p))
        # Text, not markup: a command line can hold anything.
        self.query_one("#procinfo", Static).update(Text("\n".join(lines)))
        self._update_children(snap)

    def _update_children(self, snap: Snapshot) -> None:
        label = self.query_one("#children-label", Static)
        table = self.query_one("#children-table", KeyedTable)
        if not snap.children:
            table.set_rows(())
            label.update(Text("no child processes", "dim"))
            table.display = False
            return
        pythons = sum(c.python for c in snap.children)
        label.update(f"children: {len(snap.children)}, {pythons} python{self.children_hint()}")
        table.display = True
        depth = {c.pid: 0 for c in snap.children}
        for c in snap.children:
            depth[c.pid] = depth.get(c.parent_pid, -1) + 1
        rows = []
        for c in snap.children:
            cmd = " ".join(c.cmdline) or c.name or "?"
            cells = (
                str(c.pid),
                Text("python", "cyan") if c.python else Text("other", "dim"),
                c.state or "?",
                percent(c.cpu_percent),
                human_bytes(c.rss),
                str(c.num_threads),
                "  " * depth[c.pid] + cmd,
            )
            rows.append((c.pid, cells))
        table.set_rows(rows)

    def children_hint(self) -> str:
        """What follows the child count, the key to inspect one say."""
        return ""

    # -- ipc -----------------------------------------------------------

    def _update_ipc(self, snap: Snapshot) -> None:
        info = self.query_one("#ipc-info", Static)
        table = self.query_one("#ipc-table", KeyedTable)
        ipc = snap.ipc
        if ipc is None:
            err = snap.errors.get("ipc")
            info.update(Text(err or "ipc section disabled (--no-ipc)", "dim"))
            table.display = False
            return
        text = Text()
        for i, line in enumerate(ipc_summary(ipc)):
            if i:
                text.append("\n")
            text.append(line, "bold red" if "WAITING" in line else "")
        needle = self.filters.get("ipc", "")
        waiting = _waiting_threads(snap)
        rows = []
        for f in ipc.files:
            blocked: str | Text = ""
            if f.fd in waiting:
                t, name = waiting[f.fd]
                blocked = Text(f"{t.name or t.tid} in {name}", "cyan")
            obj = describe_file(f)
            shared = ", ".join(map(str, f.shared_with))
            if needle and not _matches(needle, f.fd, f.kind, f.mode, obj, shared, blocked):
                continue
            cells = (
                "-" if f.fd < 0 else str(f.fd),
                Text(f.kind, _KIND_STYLES.get(f.kind, "")),
                f.mode or "-",
                obj,
                shared,
                blocked,
            )
            rows.append(((f.fd, f.target), cells))
        if needle:
            text.append(f"\n{len(rows)} of {len(ipc.files)} descriptors match", "cyan")
        info.update(text)
        table.display = True
        table.set_rows(rows)

    # -- hotspots and flame --------------------------------------------

    def _hot_columns(self) -> list[tuple[str, str]]:
        if self.hot_lines:
            return [
                ("self_pct", "self%"),
                ("self", "self"),
                ("line", "line"),
                ("function", "function"),
            ]
        return [
            ("self_pct", "self%"),
            ("total_pct", "total%"),
            ("self", "self"),
            ("total", "total"),
            ("function", "function"),
            ("file", "file"),
        ]

    def _sync_thread_filters(self, snap: Snapshot) -> None:
        tids = tuple(t.tid for t in snap.threads)
        if tids == self._hot_options:
            return
        self._hot_options = tids
        options = [("all threads", -1)] + [(f"{t.name} [{t.tid}]", t.tid) for t in snap.threads]
        keep = self.hot_thread if self.hot_thread in tids else -1
        if keep == -1:
            self.hot_thread = None
        for select in self.query(Select):
            select.set_options(options)
            select.value = keep

    def _hot_info(self) -> Text:
        info = Text()
        note = self.samples_note()
        if note is not None:
            info.append_text(note)
            return info
        hot = self.hotspots
        sampler = self.sampler
        if sampler is not None:
            state = "stopped" if not sampler.running else "sampling"
            info.append(f"{state} at {hot.rate():.0f}/s, {hot.samples} samples")
            if sampler.errors:
                info.append(f", {sampler.errors} failed", "yellow")
        info.append(f"  mode: {self.sample_mode_label()}", "cyan")
        window = "cumulative" if hot.window is None else f"last {hot.window:g}s"
        info.append(f"  window: {window}", "cyan")
        return info

    def sample_mode_label(self) -> str:
        return "?"

    def _update_hotspots(self, snap: Snapshot) -> None:
        self._sync_thread_filters(snap)
        table = self.query_one("#hot-table", KeyedTable)
        table.set_columns(*self._hot_columns())
        info = self._hot_info()
        needle = self.filters.get("hotspots", "")
        rows: list[tuple[Any, Sequence[Any]]] = []
        if self.samples_note() is None:
            if self.hot_lines:
                info.append("  view: lines", "cyan")
                for r in self.hotspots.line_rows(thread=self.hot_thread):
                    where = f"{short_path(r.filename)}:{r.lineno}"
                    if needle and not _matches(needle, r.funcname, r.filename, where):
                        continue
                    cells = (f"{r.self_percent:5.1f}", str(r.self_samples), where, r.funcname)
                    rows.append(((r.filename, r.lineno, r.funcname), cells))
                    if len(rows) >= HOT_ROWS:
                        break
            else:
                info.append(f"  sort: {self.hot_sort}", "cyan")
                for r in self.hotspots.rows(thread=self.hot_thread, sort=self.hot_sort):
                    if needle and not _matches(needle, r.funcname, r.filename):
                        continue
                    cells = (
                        f"{r.self_percent:5.1f}",
                        f"{r.total_percent:5.1f}",
                        str(r.self_samples),
                        str(r.total_samples),
                        Text(r.funcname, style="dim" if r.synthetic else ""),
                        short_path(r.filename),
                    )
                    rows.append(((r.funcname, r.filename), cells))
                    if len(rows) >= HOT_ROWS:
                        break
        self.query_one("#hot-info", Static).update(info)
        table.set_rows(rows)

    def _update_flame(self, snap: Snapshot) -> None:
        self._sync_thread_filters(snap)
        self.query_one("#flame-info", Static).update(self._hot_info())
        names = {t.tid: t.name for t in snap.threads}
        tree = self.hotspots.call_tree(thread=self.hot_thread, names=names)
        self.query_one(FlameGraph).set_tree(tree)

    @on(FlameGraph.Changed)
    def _update_flame_status(self) -> None:
        graph = self.query_one(FlameGraph)
        root, node = graph.root, graph.cursor_node
        status = Text(no_wrap=True, overflow="ellipsis")
        if root is None or node is None or root.total == 0:
            note = self.samples_note()
            if note is not None:
                status.append_text(note)
            else:
                status.append("waiting for samples", "dim")
        else:
            status.append(node.name, "bold")
            if node.tid is None and node.filename and not node.synthetic:
                status.append(f"  {short_path(node.filename)}", "dim")
            share = 100 / root.total
            status.append(f"  self {node.self_samples} ({node.self_samples * share:.1f}%)")
            status.append(f"  total {node.total} ({node.total * share:.1f}%)")
        status.append("\n")
        if graph.zoom:
            crumbs = []
            for i in range(1, len(graph.zoom) + 1):
                zoomed = graph.node_at(graph.zoom[:i])
                crumbs.append(zoomed.name if zoomed else "?")
            status.append("zoom: " + " > ".join(crumbs), "cyan")
            status.append("  backspace out, esc reset", "dim")
        else:
            status.append("arrows move, enter zoom", "dim")
        self.query_one("#flame-status", Static).update(status)

    # -- findings ------------------------------------------------------

    def _diagnose(self) -> list[Finding]:
        try:
            from ..diagnose import diagnose
        except ImportError as e:
            self._findings_error = f"findings are unavailable: {e}"
            return []
        try:
            found = diagnose(tuple(self.recent), hotspots=self.diagnose_hotspots())
        except Exception as e:
            # A bug in one rule must not take the interface down.
            self._findings_error = f"diagnose failed: {type(e).__name__}: {e}"
            return []
        self._findings_error = None
        rank = {s: i for i, s in enumerate(SEVERITIES)}
        return sorted(found, key=lambda f: rank.get(f.severity, len(rank)))

    def _update_findings(self) -> None:
        self.findings = self._diagnose()
        info = self.query_one("#findings-info", Static)
        table = self.query_one("#findings-table", KeyedTable)
        if self._findings_error is not None:
            info.update(Text(self._findings_error, "red"))
        elif not self.findings:
            info.update(Text(f"nothing found in the last {len(self.recent)} snapshots", "dim"))
        else:
            counts = {s: sum(f.severity == s for f in self.findings) for s in SEVERITIES}
            text = Text(f"over the last {len(self.recent)} snapshots: ")
            text.append(", ".join(f"{n} {s}" for s, n in counts.items() if n))
            info.update(text)
        rows = []
        for f in self.findings:
            cells = (Text(f.severity, SEVERITY_STYLES.get(f.severity, "")), f.title, f.code)
            rows.append(((f.code, f.title), cells))
        table.set_rows(rows)
        self._show_finding(table.cursor_row if rows else None)

    def _show_finding(self, row: int | None) -> None:
        detail = self.query_one("#finding-detail", Static)
        if row is None or not 0 <= row < len(self.findings):
            detail.display = False
            return
        f = self.findings[row]
        detail.display = True
        detail.update(
            Text.assemble((f.title, "bold"), "\n", f.detail, (f"\n{f.severity} · {f.code}", "dim"))
        )

    @on(DataTable.RowHighlighted, "#findings-table")
    def _finding_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._show_finding(event.cursor_row)


#: Lines of a captured output the Output tab keeps.
OUTPUT_KEEP = 5000


def _ancestors(node: TreeNode) -> list[TreeNode]:
    out = []
    parent = node.parent
    while parent is not None:
        out.append(parent)
        parent = parent.parent
    return out
