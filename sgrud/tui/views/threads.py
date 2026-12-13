"""The Threads tab: one row per thread and the stack of the one selected."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rich.text import Text

from ...format import describe_file, percent, short_path
from ...models import Snapshot, Thread, ThreadStatus, leaf_frame
from ..widgets import KeyedTable, StackPanel
from .common import View, matches

if TYPE_CHECKING:
    from ..base import InspectorApp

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


class ThreadsView(View):
    """``#threads-table`` and ``#thread-stack``."""

    def __init__(self, app: InspectorApp) -> None:
        super().__init__(app)
        #: One of the names in :data:`THREAD_SORTS`.
        self.sort = "tid"
        #: The tid whose stack is shown, ``None`` before the first rows.
        self.selected: int | None = None
        self._last: Thread | None = None

    def mount(self) -> None:
        self.app.query_one("#threads-table", KeyedTable).set_columns(*self._columns(False))

    def reset(self) -> None:
        """Forget the selection and the rows of the target shown."""
        self.selected = None
        self._last = None
        self.app.query_one("#thread-stack", StackPanel).show("", ())
        # Rows of another process: drop them with their cursor, which would
        # otherwise sit on whatever the new process has in that row.
        self.app.query_one("#threads-table", KeyedTable).set_rows(())
        self.app.query_one("#threads-table", KeyedTable).move_cursor(row=0)

    def next_sort(self) -> None:
        """Move on to the next order of :data:`THREAD_SORTS`."""
        names = [name for name, _, _ in THREAD_SORTS]
        self.sort = names[(names.index(self.sort) + 1) % len(names)]

    def _columns(self, wait: bool) -> list[tuple[str, str]]:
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
            if name == self.sort:
                columns = [
                    (key, label + (" ▼" if descending else " ▲") if key == column else label)
                    for key, label in columns
                ]
        return columns

    def _sorted(self, snap: Snapshot) -> list[Thread]:
        threads = list(snap.threads)
        if self.sort == "cpu":
            threads.sort(key=lambda t: -1.0 if t.cpu_percent is None else t.cpu_percent)
            threads.reverse()
        elif self.sort == "name":
            threads.sort(key=lambda t: (t.name.lower(), t.tid))
        return threads

    def update(self, snap: Snapshot) -> None:
        table = self.app.query_one("#threads-table", KeyedTable)
        wait = any(t.sched_wait is not None for t in snap.threads)
        table.set_columns(*self._columns(wait))
        needle = self.app.filters.get("threads", "")
        rows = []
        for t in self._sorted(snap):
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
            if needle and not matches(
                needle, t.tid, t.name, t.status.describe(), t.state, cells[-2], cells[-1]
            ):
                continue
            rows.append((t.tid, cells))
        table.set_rows(rows)
        if self.selected is None and rows:
            self.selected = int(rows[0][0])
        self.show(snap.thread(self.selected) if self.selected else None)

    def show(self, t: Thread | None) -> None:
        """Show the stack of ``t``, or the last one seen when it is gone."""
        panel = self.app.query_one("#thread-stack", StackPanel)
        if t is not None:
            self._last = t
            note = ""
            if self.app.snapshot is not None:
                note = _kernel_note(t, self.app.snapshot)
            panel.show(f"[{t.tid}] {t.name}  {t.status.describe()}", t.frames, note=note)
            return
        last = self._last
        if last is None:
            panel.show("no thread selected", ())
        else:
            reason = "process exited" if self.app.exited else "thread gone"
            panel.show(
                f"[{last.tid}] {last.name}  ({reason}, last seen stack)", last.frames, stale=True
            )

    def highlighted(self, row: int) -> None:
        """The cursor moved to ``row`` of the table."""
        key = self.app.query_one("#threads-table", KeyedTable).key_at(row)
        if not isinstance(key, int) or self.app.snapshot is None:
            return
        self.selected = key
        self.show(self.app.snapshot.thread(key))
