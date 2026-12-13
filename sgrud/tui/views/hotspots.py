"""The Hotspots and Flame tabs: the samples by function or line, and as a flame graph.

The two tabs share one thread filter, so one view serves both.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Select, Static

from ...format import short_path
from ...models import Snapshot
from ..widgets import FlameGraph, KeyedTable
from .common import View, matches

if TYPE_CHECKING:
    from ..base import InspectorApp

#: Rows the hotspots table shows at most.
HOT_ROWS = 200


class HotspotsView(View):
    """``#hot-filter``, ``#hot-info`` and ``#hot-table`` on the Hotspots tab, and
    ``#flame-filter``, ``#flame-info``, ``#flame-graph`` and ``#flame-status`` on the Flame tab."""

    def __init__(self, app: InspectorApp) -> None:
        super().__init__(app)
        #: The order of the functions: ``"self"`` or ``"total"`` samples.
        self.sort = "self"
        #: Whether the Hotspots tab lists source lines instead of functions.
        self.lines = False
        #: The tid whose samples are shown, ``None`` for all threads.
        self.thread: int | None = None
        # None forces the next snapshot to rebuild the thread filters.
        self._options: tuple[int, ...] | None = None

    def mount(self) -> None:
        self.app.query_one("#hot-table", KeyedTable).set_columns(*self._columns())
        self.app.query_one("#flame-scroll", VerticalScroll).anchor()

    def reset(self) -> None:
        """Forget the thread filter and the flame graph of the target shown."""
        self.thread = None
        self._options = None
        self.app.query_one(FlameGraph).set_tree(self.app.hotspots.call_tree())

    def toggle_sort(self) -> None:
        self.sort = "total" if self.sort == "self" else "self"

    def _columns(self) -> list[tuple[str, str]]:
        if self.lines:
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
        if tids == self._options:
            return
        self._options = tids
        options = [("all threads", -1)] + [(f"{t.name} [{t.tid}]", t.tid) for t in snap.threads]
        keep = self.thread if self.thread in tids else -1
        if keep == -1:
            self.thread = None
        for select in self.app.query(Select):
            select.set_options(options)
            select.value = keep

    def thread_changed(self, changed: Select, value: object) -> None:
        """One of the thread filters was set to ``value``."""
        self.thread = value if isinstance(value, int) and value != -1 else None
        # The Hotspots and Flame tabs share one thread filter.
        for select in self.app.query(Select):
            if select is not changed and select.value != value:
                select.value = value
        snap = self.app.snapshot
        if snap:
            self.update(snap)
            self.update_flame(snap)

    def _info(self) -> Text:
        info = Text()
        note = self.app.samples_note()
        if note is not None:
            info.append_text(note)
            return info
        hot = self.app.hotspots
        sampler = self.app.sampler
        if sampler is not None:
            state = "stopped" if not sampler.running else "sampling"
            info.append(f"{state} at {hot.rate():.0f}/s, {hot.samples} samples")
            if sampler.errors:
                info.append(f", {sampler.errors} failed", "yellow")
        info.append(f"  mode: {self.app.sample_mode_label()}", "cyan")
        window = "cumulative" if hot.window is None else f"last {hot.window:g}s"
        info.append(f"  window: {window}", "cyan")
        return info

    def update(self, snap: Snapshot) -> None:
        """Render the Hotspots tab."""
        self._sync_thread_filters(snap)
        table = self.app.query_one("#hot-table", KeyedTable)
        table.set_columns(*self._columns())
        info = self._info()
        needle = self.app.filters.get("hotspots", "")
        hotspots = self.app.hotspots
        rows: list[tuple[Any, Sequence[Any]]] = []
        if self.app.samples_note() is None:
            if self.lines:
                info.append("  view: lines", "cyan")
                for r in hotspots.line_rows(thread=self.thread):
                    where = f"{short_path(r.filename)}:{r.lineno}"
                    if needle and not matches(needle, r.funcname, r.filename, where):
                        continue
                    cells = (f"{r.self_percent:5.1f}", str(r.self_samples), where, r.funcname)
                    rows.append(((r.filename, r.lineno, r.funcname), cells))
                    if len(rows) >= HOT_ROWS:
                        break
            else:
                info.append(f"  sort: {self.sort}", "cyan")
                for r in hotspots.rows(thread=self.thread, sort=self.sort):
                    if needle and not matches(needle, r.funcname, r.filename):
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
        self.app.query_one("#hot-info", Static).update(info)
        table.set_rows(rows)

    def update_flame(self, snap: Snapshot) -> None:
        """Rebuild the flame graph, which only pays off while its tab is visible."""
        self._sync_thread_filters(snap)
        self.app.query_one("#flame-info", Static).update(self._info())
        names = {t.tid: t.name for t in snap.threads}
        tree = self.app.hotspots.call_tree(thread=self.thread, names=names)
        self.app.query_one(FlameGraph).set_tree(tree)

    def update_flame_status(self) -> None:
        """Describe the frame under the flame graph's cursor and the zoom."""
        graph = self.app.query_one(FlameGraph)
        root, node = graph.root, graph.cursor_node
        status = Text(no_wrap=True, overflow="ellipsis")
        if root is None or node is None or root.total == 0:
            note = self.app.samples_note()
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
        self.app.query_one("#flame-status", Static).update(status)
