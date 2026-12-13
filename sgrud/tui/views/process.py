"""The Process tab: the process's figures, their sparklines and its child processes."""

from __future__ import annotations

from collections.abc import Sequence

from rich.text import Text
from textual.widgets import Sparkline, Static

from ...format import activity_rows, human_bytes, human_duration, memory_rows, percent
from ...models import Snapshot
from ..widgets import KeyedTable
from .common import View


def _group_lines(rows: Sequence[tuple[str, list[tuple[str, str]]]]) -> list[str]:
    """``label    headline   name value ...`` lines of :func:`sgrud.format.memory_rows`."""
    lines = []
    for label, pairs in rows:
        cells = [f"{name} {value}".strip() for name, value in pairs]
        lines.append(f"{label:<8} " + "   ".join(cells))
    return lines


class ProcessView(View):
    """The ``#memhist``, ``#cpuhist`` and ``#faulthist`` sparklines, ``#procinfo``
    and the children in ``#children-label`` and ``#children-table``."""

    def mount(self) -> None:
        self.app.query_one("#children-table", KeyedTable).set_columns(
            ("pid", "pid"),
            ("kind", "kind"),
            ("state", "state"),
            ("cpu", "cpu%"),
            ("rss", "rss"),
            ("threads", "threads"),
            ("command", "command"),
        )

    def update(self, snap: Snapshot) -> None:
        app = self.app
        app.query_one("#memhist", Sparkline).data = list(app.rss_history)
        app.query_one("#cpuhist", Sparkline).data = list(app.cpu_history)
        app.query_one("#faulthist", Sparkline).data = list(app.fault_history)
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
        app.query_one("#procinfo", Static).update(Text("\n".join(lines)))
        self._update_children(snap)

    def _update_children(self, snap: Snapshot) -> None:
        label = self.app.query_one("#children-label", Static)
        table = self.app.query_one("#children-table", KeyedTable)
        if not snap.children:
            table.set_rows(())
            label.update(Text("no child processes", "dim"))
            table.display = False
            return
        pythons = sum(c.python for c in snap.children)
        label.update(f"children: {len(snap.children)}, {pythons} python{self.app.children_hint()}")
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
