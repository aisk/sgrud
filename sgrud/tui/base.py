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
from typing import ClassVar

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

from ..errors import ProcessExited
from ..format import format_snapshot
from ..models import Snapshot
from ..profile import Hotspots
from ..recording import snapshot_json
from ..sampler import Sampler
from .views import (
    FindingsView,
    GCView,
    HotspotsView,
    IPCView,
    ProcessView,
    TasksView,
    ThreadsView,
    View,
)
from .views.common import latest_collection
from .widgets import (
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

#: The tabs in the order of their number keys.
TABS = ("threads", "tasks", "gc", "process", "hotspots", "flame", "ipc", "findings", "output")


class InspectorApp(App[int]):
    """Renders snapshots into the tabs. Subclasses decide where snapshots come from.

    A subclass calls :meth:`apply_snapshot` for every new snapshot and
    overrides the hooks below (:meth:`_start`, :meth:`_stop`,
    :meth:`banner`, :meth:`summary_status`, :meth:`samples_note`,
    :attr:`has_output`) to describe its source.

    What each tab shows, and the state behind it, lives in a view of
    :mod:`sgrud.tui.views`. The app keeps the layout, the keys, the event
    handlers (which forward to the views) and what the tabs share: the
    snapshot shown, the histories, the samples and the ``/`` filters.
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
        self.threads_view = ThreadsView(self)
        self.tasks_view = TasksView(self)
        self.gc_view = GCView(self)
        self.process_view = ProcessView(self)
        self.hotspots_view = HotspotsView(self)
        self.ipc_view = IPCView(self)
        self.findings_view = FindingsView(self)
        #: The views of the tabs with a ``/`` filter, by tab.
        self.filtered_views: dict[str, ThreadsView | HotspotsView | IPCView] = {
            "threads": self.threads_view,
            "hotspots": self.hotspots_view,
            "ipc": self.ipc_view,
        }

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

    def sample_mode_label(self) -> str:
        """The sampling mode the Hotspots and Flame tabs name."""
        return "?"

    def children_hint(self) -> str:
        """What follows the child count, the key to inspect one say."""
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

    @property
    def views(self) -> tuple[View, ...]:
        return (
            self.threads_view,
            self.tasks_view,
            self.gc_view,
            self.process_view,
            self.hotspots_view,
            self.ipc_view,
            self.findings_view,
        )

    def on_mount(self) -> None:
        for view in self.views:
            view.mount()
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
            return action == "toggle_lines" or not self.hotspots_view.lines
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
            self.hotspots_view.update_flame(self.snapshot)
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
        self.hotspots_view.thread_changed(event.select, event.value)

    @on(DataTable.RowHighlighted, "#threads-table")
    def _thread_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.threads_view.highlighted(event.cursor_row)

    @on(Tree.NodeHighlighted, "#tasks-tree")
    def _task_highlighted(self, event: Tree.NodeHighlighted) -> None:
        self.tasks_view.highlighted(event.node)

    @on(Tree.NodeCollapsed, "#tasks-tree")
    def _task_collapsed(self, event: Tree.NodeCollapsed) -> None:
        self.tasks_view.collapse(event.node)

    @on(Tree.NodeExpanded, "#tasks-tree")
    def _task_expanded(self, event: Tree.NodeExpanded) -> None:
        self.tasks_view.expand(event.node)

    @on(FlameGraph.Changed)
    def _flame_changed(self) -> None:
        self.hotspots_view.update_flame_status()

    @on(DataTable.RowHighlighted, "#findings-table")
    def _finding_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.findings_view.show(event.cursor_row)

    # -- sorting, filtering, saving ------------------------------------

    def action_sort(self) -> None:
        if self.active_tab == "threads":
            self.threads_view.next_sort()
            if self.snapshot:
                self.threads_view.update(self.snapshot)
            return
        self.hotspots_view.toggle_sort()
        if self.snapshot:
            self.hotspots_view.update(self.snapshot)

    def action_toggle_lines(self) -> None:
        self.hotspots_view.lines = not self.hotspots_view.lines
        self.refresh_bindings()
        if self.snapshot:
            self.hotspots_view.update(self.snapshot)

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
        view = self.filtered_views.get(tab)
        if view is not None:
            view.update(snap)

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
        latest = latest_collection(snap)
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
        self.findings_view.update()
        self._update_summary()
        self._update_banner()
        self.threads_view.update(snap)
        self.tasks_view.update(snap)
        self.gc_view.update(snap)
        self.process_view.update(snap)
        self.ipc_view.update(snap)
        self.hotspots_view.update(snap)
        if self.active_tab == "flame":
            self.hotspots_view.update_flame(snap)

    def reset_view(self) -> None:
        """Forget the selection and rows of a target, before showing another one."""
        self.clear_history()
        self.threads_view.reset()
        self.tasks_view.reset()
        self.hotspots_view.reset()

    def _update_summary(self) -> None:
        if self.snapshot:
            self.query_one(Summary).update_from(
                self.snapshot,
                self.summary_interval(),
                self.paused,
                self.exited,
                status=self.summary_status(),
                badge=finding_badge(self.findings_view.findings),
            )

    def _update_banner(self) -> None:
        banner = self.query_one("#banner", Static)
        text = self.banner()
        banner.display = text is not None
        banner.update(text or "")


#: Lines of a captured output the Output tab keeps.
OUTPUT_KEEP = 5000
