"""Pick a Python process to inspect, for ``sgrud`` run without a target.

:class:`PickerApp` lists what :func:`sgrud.discover.find_pythons` finds,
refreshes it in a worker thread every :data:`REFRESH_INTERVAL` seconds
and exits with the pid of the row the user picks, or ``None``. Typing
after ``/`` narrows the list by command line, as a target name does on
the command line.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import DataTable, Footer, Input, Static

from ..discover import PythonProcess, access_label, find_pythons, match, short_command
from ..format import human_bytes, human_duration
from .widgets import KeyedTable

#: Seconds between listings. One takes a tenth of a second or more.
REFRESH_INTERVAL = 2.0

COLUMNS = (
    ("pid", "PID"),
    ("user", "USER"),
    ("uptime", "UPTIME"),
    ("rss", "RSS"),
    ("cpu", "CPU%"),
    ("access", "ACCESS"),
    ("command", "COMMAND"),
)

type Finder = Callable[[], Sequence[PythonProcess]]


class PickerApp(App[int | None]):
    """The Python processes on this machine; Enter on one exits with its pid."""

    TITLE = "sgrud"
    SUB_TITLE = "pick a Python process"
    CSS = """
    #filter { display: none; }
    #filter.shown { display: block; }
    #processes { height: 1fr; }
    #status { height: 1; padding: 0 1; color: $text-muted; }
    """
    BINDINGS = [
        Binding("enter", "pick", "Inspect", priority=False),
        Binding("slash", "filter", "Filter"),
        Binding("r", "refresh", "Refresh"),
        Binding("escape", "dismiss_filter", "Clear filter", show=False),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, *, pattern: str = "", finder: Finder | None = None) -> None:
        super().__init__()
        self._finder: Finder = finder or (lambda: find_pythons())
        self._pattern = pattern
        self._processes: list[PythonProcess] = []
        self._loaded = False

    def compose(self) -> ComposeResult:
        yield Input(self._pattern, placeholder="filter by command line", id="filter")
        yield KeyedTable(id="processes", cursor_type="row", zebra_stripes=True)
        yield Static("looking for Python processes ...", id="status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(KeyedTable)
        table.set_columns(*COLUMNS)
        table.focus()
        if self._pattern:
            self.query_one(Input).add_class("shown")
        self.action_refresh()
        self.set_interval(REFRESH_INTERVAL, self.action_refresh)

    # -- listing ---------------------------------------------------------

    @work(thread=True, exclusive=True, group="list")
    def action_refresh(self) -> None:
        processes = list(self._finder())
        self.call_from_thread(self._show, processes)

    def _show(self, processes: list[PythonProcess]) -> None:
        self._processes = processes
        self._loaded = True
        self._fill()

    def _visible(self) -> list[PythonProcess]:
        return match(self._processes, self._pattern) if self._pattern else self._processes

    def _fill(self) -> None:
        table = self.query_one(KeyedTable)
        table.set_rows((p.pid, _cells(p)) for p in self._visible())
        self._update_status()

    def _update_status(self) -> None:
        status = self.query_one("#status", Static)
        shown = self._visible()
        if not self._loaded:
            return
        if not self._processes:
            status.update("no Python processes found; start one with `sgrud run -- python app.py`")
        elif not shown:
            status.update(f"nothing matches {self._pattern!r} among {len(self._processes)}")
        else:
            picked = self.highlighted
            note = picked.note if picked is not None else ""
            count = f"{len(shown)} of {len(self._processes)}" if self._pattern else len(shown)
            status.update(note or f"{count} Python processes, Enter to inspect one")

    @property
    def highlighted(self) -> PythonProcess | None:
        """The process under the cursor, if any."""
        pid = self.query_one(KeyedTable).cursor_key
        return next((p for p in self._processes if p.pid == pid), None)

    @on(DataTable.RowHighlighted)
    def _highlighted(self) -> None:
        self._update_status()

    # -- actions ---------------------------------------------------------

    @on(DataTable.RowSelected)
    def action_pick(self) -> None:
        picked = self.highlighted
        if picked is not None and picked in self._visible():
            self.exit(picked.pid)

    def action_filter(self) -> None:
        box = self.query_one(Input)
        box.add_class("shown")
        box.focus()

    def action_dismiss_filter(self) -> None:
        box = self.query_one(Input)
        if box.has_focus and box.value:
            box.value = ""
        elif self._pattern or box.has_class("shown"):
            box.value = ""
            box.remove_class("shown")
            self.query_one(KeyedTable).focus()
        else:
            self.exit(None)

    @on(Input.Changed, "#filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        self._pattern = event.value.strip()
        self._fill()

    @on(Input.Submitted, "#filter")
    def _filter_submitted(self) -> None:
        shown = self._visible()
        if len(shown) == 1:
            self.exit(shown[0].pid)
        else:
            self.query_one(KeyedTable).focus()


def _cells(p: PythonProcess) -> tuple[str, ...]:
    return (
        str(p.pid),
        p.user.rsplit("\\", 1)[-1],
        human_duration(p.uptime),
        human_bytes(p.rss),
        "-" if p.cpu_percent is None else f"{p.cpu_percent:.1f}",
        access_label(p),
        short_command(p),
    )


def pick_process(pattern: str = "") -> int | None:
    """Run the picker in the terminal and return the chosen pid, ``None`` when quit."""
    return PickerApp(pattern=pattern).run()


__all__ = ["PickerApp", "pick_process"]
