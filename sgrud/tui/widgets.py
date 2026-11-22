"""Widgets of the terminal interface that know nothing about where snapshots come from."""

from __future__ import annotations

import os
import zlib
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.geometry import Region
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import DataTable, Input, Select, Static

from ..errors import ProcessExited
from ..format import human_bytes, human_duration, percent, short_path
from ..models import Snapshot
from ..profile import CallNode

Path = tuple[Hashable, ...]

#: Severities of :class:`sgrud.diagnose.Finding`, worst first.
SEVERITIES = ("critical", "warning", "info")
SEVERITY_STYLES = {"critical": "bold white on red", "warning": "bold yellow", "info": "cyan"}


def finding_badge(findings: Sequence[Any]) -> Text | None:
    """``2 warnings`` for the summary line, ``None`` when nothing is worse than info."""
    critical = sum(f.severity == "critical" for f in findings)
    warnings = sum(f.severity == "warning" for f in findings)
    if not critical and not warnings:
        return None
    parts = []
    if critical:
        parts.append(f"{critical} critical")
    if warnings:
        parts.append(f"{warnings} warning{'s' if warnings != 1 else ''}")
    return Text(
        " " + ", ".join(parts) + " ", SEVERITY_STYLES["critical" if critical else "warning"]
    )


class Summary(Static):
    """One line process summary shown above the tabs."""

    def update_from(
        self,
        snap: Snapshot,
        interval: float | None,
        paused: bool,
        exited: ProcessExited | None = None,
        *,
        status: Text | None = None,
        badge: Text | None = None,
    ) -> None:
        """``status`` replaces the paused/exited marker, ``badge`` flags findings.

        ``interval`` is left out of the line when it is ``None``, for a
        replay, whose ``status`` says where in the recording it is.
        """
        p = snap.process
        m = p.memory
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(f" pid {p.pid} ", "bold")
        text.append(os.path.basename(p.exe) or "?")
        text.append(f"  up {human_duration(p.uptime)}")
        text.append(f"  cpu {percent(p.cpu_percent).strip()}%", "cyan")
        text.append(f"  rss {human_bytes(m.rss)}", "magenta")
        text.append(f"  vms {human_bytes(m.vms)}")
        text.append(f"  threads {p.num_threads}")
        text.append(f"  tasks {len(snap.tasks)}")
        share = snap.gc_time_share
        if share is not None:
            text.append(f"  gc {share * 100:.1f}%", "bold red" if snap.collecting else "")
        elif snap.gc:
            text.append(f"  gc0 {snap.gc[0].collections}")
        if badge is not None:
            text.append("  ")
            text.append_text(badge)
        if interval is not None:
            text.append(f"  every {interval:g}s")
        if status is not None:
            text.append("  ")
            text.append_text(status)
        elif exited is not None:
            code = "" if exited.returncode is None else f" code {exited.returncode}"
            text.append(f"  EXITED{code}", "bold white on red")
        elif paused:
            text.append("  PAUSED", "bold yellow")
        for section, err in snap.errors.items():
            if section == "attach":
                continue  # shown in the banner
            text.append(f"  !{section}: {err.splitlines()[0]}", "red")
        # Last so it is what gets cut off on a narrow terminal.
        text.append("  " + " ".join(p.cmdline), "dim")
        self.update(text)


class StackPanel(Static):
    """Shows the frames of whatever is selected in the current tab.

    ``stale`` marks frames that belong to a thread or task which is no
    longer present in the latest snapshot.
    """

    last_title: str = ""
    last_frames: tuple = ()
    stale: bool = False

    def show(self, title: str, frames, *, stale: bool = False, note: str = "") -> None:
        """``note`` is a line under the title, for what the thread is blocked in."""
        self.last_title = title
        self.last_frames = tuple(frames)
        self.stale = stale
        header = Text(title, style="bold red" if stale else "bold")
        if note:
            header = Group(header, Text(note, style="dim" if stale else "cyan"))
        if not self.last_frames:
            self.update(Group(header, Text("  (no Python frames)", style="dim")))
            return
        table = Table.grid(padding=(0, 2))
        table.add_column(
            no_wrap=True, overflow="ellipsis", min_width=24, style="dim" if stale else ""
        )
        table.add_column(no_wrap=True, overflow="ellipsis", style="dim")
        for f in self.last_frames:
            where = "" if f.synthetic else f"{short_path(f.filename)}:{f.lineno}"
            table.add_row(f.funcname, where)
        self.update(Group(header, table))


def _signature(cell: Any) -> Hashable:
    """What decides whether a cell changed: Text compares without its style."""
    if isinstance(cell, Text):
        return (cell.plain, str(cell.style), tuple(cell.spans))
    return cell


class KeyedTable(DataTable):
    """A table that is refilled wholesale every refresh without losing its place.

    :meth:`set_rows` takes the complete list of rows, each with a key that
    identifies what the row shows (a thread id, a descriptor, a function).
    Rows are written in place into positional slots, only the cells that
    changed are touched, and slots are added or removed at the end, so
    unlike :meth:`DataTable.clear` nothing resets the cursor or the scroll
    offset. The cursor then follows its row's key to wherever the row went,
    which matters for tables whose order changes, like the hotspots. Slot
    keys are internal: use :meth:`key_at` and :meth:`index_of`.
    """

    #: Shrinking by more than this many rows clears the table instead,
    #: since every removal renumbers the remaining rows.
    REBUILD_AT = 64

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._columns_spec: tuple[tuple[str, str], ...] = ()
        self._keys: list[Hashable] = []
        self._sigs: list[tuple[Hashable, ...]] = []
        self._index: dict[Hashable, int] = {}
        # Each row's key with how many rows above it share that key, which
        # is what the cursor follows. Keys need not be unique: Windows has
        # no descriptor numbers, so its sockets all look alike.
        self._places: list[tuple[Hashable, int]] = []
        # The cursor's place across a column change, which clears the rows.
        self._pending_place: tuple[Hashable, int] | None = None

    def set_columns(self, *columns: tuple[str, str]) -> bool:
        """Set ``(key, label)`` columns, rebuilding the table only when they changed."""
        if columns == self._columns_spec:
            return False
        keep = self._cursor_place
        self.clear(columns=True)
        for key, label in columns:
            self.add_column(label, key=key)
        self._columns_spec = columns
        self._keys, self._sigs, self._index, self._places = [], [], {}, []
        self._pending_place = keep
        return True

    @property
    def cursor_key(self) -> Hashable | None:
        return self.key_at(self.cursor_row) if self.row_count else None

    @property
    def _cursor_place(self) -> tuple[Hashable, int] | None:
        row = self.cursor_row
        return self._places[row] if 0 <= row < len(self._places) else None

    def key_at(self, row: int) -> Hashable | None:
        return self._keys[row] if 0 <= row < len(self._keys) else None

    def index_of(self, key: Hashable) -> int | None:
        return self._index.get(key)

    def _row_in_view(self, row: int) -> bool:
        if not self.size:
            return True
        header = self.header_height if self.show_header else 0
        top = round(self.scroll_y)
        return top <= row < top + max(self.size.height - header, 1)

    def set_rows(self, rows: Iterable[tuple[Hashable, Sequence[Any]]]) -> None:
        rows = list(rows)
        follow = self._pending_place if self._pending_place is not None else self._cursor_place
        self._pending_place = None
        in_view = self._row_in_view(self.cursor_row)
        scroll_y = self.scroll_y
        if self.row_count - len(rows) > self.REBUILD_AT:
            self.clear()
            self._sigs = []
        while self.row_count > len(rows):
            self.remove_row(str(self.row_count - 1))
        del self._sigs[len(rows) :]
        columns = list(self.columns)
        keys: list[Hashable] = []
        for i, (key, cells) in enumerate(rows):
            keys.append(key)
            # A string cell is markup to DataTable, and names, paths and
            # command lines can hold brackets.
            cells = [Text(c) if isinstance(c, str) and "[" in c else c for c in cells]
            sig = tuple(_signature(c) for c in cells)
            if i < len(self._sigs):
                old = self._sigs[i]
                if old != sig:
                    for column, before, after, value in zip(columns, old, sig, cells, strict=True):
                        if before != after:
                            self.update_cell(str(i), column, value, update_width=True)
                    self._sigs[i] = sig
            else:
                self.add_row(*cells, key=str(i))
                self._sigs.append(sig)
        self._keys = keys
        self._index = {}
        seen: dict[Hashable, int] = {}
        places: list[tuple[Hashable, int]] = []
        for i, key in enumerate(keys):
            self._index.setdefault(key, i)
            places.append((key, seen.get(key, 0)))
            seen[key] = places[-1][1] + 1
        self._places = places
        target = None
        if follow is not None:
            try:
                target = places.index(follow)
            except ValueError:
                # Fewer rows share the key now: settle for the first of them.
                target = self._index.get(follow[0])
        if target is not None and target != self.cursor_row and self.cursor_type != "none":
            self.move_cursor(row=target, scroll=in_view)
            if not in_view:
                # The cursor was scrolled out of view by hand: moving it
                # must not drag the view along.
                self.scroll_to(y=scroll_y, animate=False, immediate=True)
                self.call_after_refresh(self.scroll_to, y=scroll_y, animate=False)


_FLAME_COLORS = (
    "#d9432f",
    "#e8622e",
    "#f07f2f",
    "#f39a33",
    "#f5b23a",
    "#f7c948",
    "#e0993a",
    "#cc5a2b",
)
_FLAME_THREAD = "black on #7aa6c2"
_FLAME_SYNTHETIC = "black on #9e9e9e"
_FLAME_CURSOR = "bold white on #1f5fbf"


def _flame_style(node: CallNode) -> str:
    if node.tid is not None:
        return _FLAME_THREAD
    if node.synthetic:
        return _FLAME_SYNTHETIC
    return f"black on {_FLAME_COLORS[zlib.crc32(node.filename.encode()) % len(_FLAME_COLORS)]}"


@dataclass(slots=True)
class _Cell:
    node: CallNode
    path: Path
    depth: int
    x: int
    width: int


class FlameGraph(Widget, can_focus=True):
    """Draws a :class:`~sgrud.profile.CallNode` tree as a flame graph.

    The root sits on the bottom row and callees stack upwards, one row per
    depth, each cell as wide as its share of the zoomed root's samples. A
    keyboard cursor replaces mouse hover: arrows move between cells, enter
    zooms into the cursor cell, backspace zooms out one level.
    """

    DEFAULT_CSS = "FlameGraph { height: auto; }"
    BINDINGS = [
        Binding("left", "move('left')", "Prev", show=False),
        Binding("right", "move('right')", "Next", show=False),
        Binding("up", "move('up')", "Callee", show=False),
        Binding("down", "move('down')", "Caller", show=False),
        Binding("enter", "zoom", "Zoom"),
        Binding("backspace", "zoom_out", "Zoom out"),
        Binding("escape", "zoom_reset", "Reset zoom", show=False),
    ]

    class Changed(Message):
        """Cursor or zoom moved."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.root: CallNode | None = None
        #: Keys from the root down to the node shown at the bottom row.
        self.zoom: Path = ()
        #: Keys from the root down to the cell the cursor is on.
        self.cursor: Path = ()
        self._cells_cache: tuple[int, list[_Cell]] | None = None

    # -- data ----------------------------------------------------------

    def set_tree(self, root: CallNode) -> None:
        self.root = root
        self.zoom = self._existing(self.zoom)
        self.cursor = self._existing(self.cursor)
        if self.cursor[: len(self.zoom)] != self.zoom:
            self.cursor = self.zoom
        self._cells_cache = None
        self.refresh(layout=True)
        self.post_message(self.Changed())

    def node_at(self, path: Path) -> CallNode | None:
        node = self.root
        for key in path:
            if node is None:
                return None
            node = node.children.get(key)
        return node

    def _existing(self, path: Path) -> Path:
        node = self.root
        for i, key in enumerate(path):
            if node is None or key not in node.children:
                return path[:i]
            node = node.children[key]
        return path

    @property
    def cursor_node(self) -> CallNode | None:
        return self.node_at(self.cursor)

    # -- layout --------------------------------------------------------

    def cells(self, width: int | None = None) -> list[_Cell]:
        width = width or self.size.width
        if self._cells_cache is not None and self._cells_cache[0] == width:
            return self._cells_cache[1]
        cells: list[_Cell] = []
        zoomed = self.node_at(self.zoom)
        if zoomed is not None and zoomed.total > 0 and width > 0:
            self._place(cells, zoomed, self.zoom, 0, 0.0, float(width))
        self._cells_cache = (width, cells)
        return cells

    def _place(
        self, cells: list[_Cell], node: CallNode, path: Path, depth: int, x0: float, x1: float
    ) -> None:
        start, end = round(x0), round(x1)
        if end - start < 1:
            return
        cells.append(_Cell(node, path, depth, start, end - start))
        scale = (x1 - x0) / node.total
        x = x0
        for child in sorted(node.children.values(), key=lambda c: (-c.total, c.name)):
            w = child.total * scale
            self._place(cells, child, path + (child.key,), depth + 1, x, x + w)
            x += w

    def _rows(self, width: int | None = None) -> int:
        cells = self.cells(width)
        return max((c.depth for c in cells), default=0) + 1

    def get_content_width(self, container, viewport) -> int:
        return container.width

    def get_content_height(self, container, viewport, width: int) -> int:
        return self._rows(width)

    def render(self):
        width = self.size.width
        cells = self.cells(width)
        if not cells:
            return Text("(no samples yet)", style="dim")
        rows = self._rows(width)
        lines = [Text(no_wrap=True, overflow="crop") for _ in range(rows)]
        fill = [0] * rows
        for cell in sorted(cells, key=lambda c: (c.depth, c.x)):
            line = lines[cell.depth]
            if cell.x > fill[cell.depth]:
                line.append(" " * (cell.x - fill[cell.depth]))
            name = cell.node.name
            label = (" " + name) if cell.width >= 3 else name
            style = _FLAME_CURSOR if cell.path == self.cursor else _flame_style(cell.node)
            line.append(label[: cell.width].ljust(cell.width), style)
            fill[cell.depth] = cell.x + cell.width
        return Group(*reversed(lines))

    # -- navigation ----------------------------------------------------

    def _cursor_cell(self) -> _Cell | None:
        for cell in self.cells():
            if cell.path == self.cursor:
                return cell
        return None

    def action_move(self, direction: str) -> None:
        cells = self.cells()
        current = self._cursor_cell()
        if current is None:
            if not cells:
                return
            self._set_cursor(cells[0])
            return
        target: _Cell | None = None
        if direction in ("left", "right"):
            siblings = sorted(
                (c for c in cells if c.depth == current.depth and c.path[:-1] == current.path[:-1]),
                key=lambda c: c.x,
            )
            i = siblings.index(current) + (1 if direction == "right" else -1)
            if 0 <= i < len(siblings):
                target = siblings[i]
        elif direction == "up":
            kids = [
                c for c in cells if c.depth == current.depth + 1 and c.path[:-1] == current.path
            ]
            if kids:
                target = max(kids, key=lambda c: c.width)
        elif len(current.path) > len(self.zoom):
            target = next((c for c in cells if c.path == current.path[:-1]), None)
        if target is not None:
            self._set_cursor(target)

    def _set_cursor(self, cell: _Cell) -> None:
        self.cursor = cell.path
        self.refresh()
        self.post_message(self.Changed())
        rows = self._rows()
        region = Region(cell.x, rows - 1 - cell.depth, cell.width, 1)
        parent = self.parent
        if isinstance(parent, Widget):
            parent.scroll_to_region(region.translate(self.virtual_region.offset), animate=False)

    def action_zoom(self) -> None:
        self._set_zoom(self.cursor)

    def action_zoom_out(self) -> None:
        if self.zoom:
            self._set_zoom(self.zoom[:-1])

    def action_zoom_reset(self) -> None:
        self._set_zoom(())

    def _set_zoom(self, path: Path) -> None:
        if path == self.zoom:
            return
        self.zoom = path
        if self.cursor[: len(path)] != path:
            self.cursor = path
        self._cells_cache = None
        self.refresh(layout=True)
        self.post_message(self.Changed())


class ThreadFilter(Select[int]):
    """Thread selector that tells the app when its dropdown closes.

    The app moves focus back to the tab's content on :class:`Closed`, so
    picking a thread (or cancelling with escape) never leaves the user
    parked on the filter.
    """

    class Closed(Message):
        def __init__(self, select: ThreadFilter) -> None:
            super().__init__()
            self.select = select

        @property
        def control(self) -> ThreadFilter:
            return self.select

    def watch_expanded(self, expanded: bool) -> None:
        if not expanded:
            self.post_message(self.Closed(self))


class RowFilter(Input):
    """The ``/`` text filter: enter keeps it and returns to the table, escape drops it."""

    BINDINGS = [Binding("escape", "cancel", "Clear filter", show=False)]

    class Cancelled(Message):
        """Escape: the filter is to be cleared."""

    def action_cancel(self) -> None:
        self.post_message(self.Cancelled())


class HelpScreen(ModalScreen[None]):
    """Every key with what it does and on which tab, see :meth:`InspectorApp.help_rows`."""

    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen > VerticalScroll {
        width: 90%; max-width: 110; height: 90%;
        border: round $secondary; background: $surface; padding: 0 1;
    }
    """
    BINDINGS = [
        Binding("escape,question_mark,q", "dismiss", "Close", key_display="esc"),
    ]

    def __init__(self, title: str, rows: Sequence[tuple[str, str, str]], note: str = "") -> None:
        super().__init__()
        self._title = title
        self._rows = rows
        self._note = note

    def compose(self) -> ComposeResult:
        table = Table(box=None, expand=True, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold cyan", no_wrap=True)
        table.add_column("action")
        table.add_column("where", style="dim")
        for key, action, where in self._rows:
            table.add_row(key, action, where)
        parts: list[Any] = [Text(self._title, "bold"), Text("")]
        if self._note:
            parts += [Text(self._note, "dim"), Text("")]
        parts.append(table)
        parts.append(Text("\nesc, ? or q closes this", "dim"))
        with VerticalScroll():
            yield Static(Group(*parts), id="help-body")
