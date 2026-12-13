"""The IPC tab: the target's descriptors, what they connect to and who waits on them."""

from __future__ import annotations

from rich.text import Text
from textual.widgets import Static

from ...format import describe_file, ipc_summary
from ...models import Snapshot, Thread
from ..widgets import KeyedTable
from .common import View, matches

_KIND_STYLES = {"pipe": "yellow", "socket": "green", "shm": "magenta", "anon": "dim"}


def _waiting_threads(snap: Snapshot) -> dict[int, tuple[Thread, str]]:
    """Descriptor to (thread blocked on it, name of the call)."""
    out: dict[int, tuple[Thread, str]] = {}
    for t in snap.threads:
        if t.syscall is not None and t.syscall.fd >= 0:
            out.setdefault(t.syscall.fd, (t, t.syscall.name))
    return out


class IPCView(View):
    """``#ipc-info`` and ``#ipc-table``."""

    def mount(self) -> None:
        self.app.query_one("#ipc-table", KeyedTable).set_columns(
            ("fd", "fd"),
            ("kind", "kind"),
            ("mode", "mode"),
            ("object", "object"),
            ("shared", "shared with"),
            ("thread", "thread"),
        )

    def update(self, snap: Snapshot) -> None:
        info = self.app.query_one("#ipc-info", Static)
        table = self.app.query_one("#ipc-table", KeyedTable)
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
        needle = self.app.filters.get("ipc", "")
        waiting = _waiting_threads(snap)
        rows = []
        for f in ipc.files:
            blocked: str | Text = ""
            if f.fd in waiting:
                t, name = waiting[f.fd]
                blocked = Text(f"{t.name or t.tid} in {name}", "cyan")
            obj = describe_file(f)
            shared = ", ".join(map(str, f.shared_with))
            if needle and not matches(needle, f.fd, f.kind, f.mode, obj, shared, blocked):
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
