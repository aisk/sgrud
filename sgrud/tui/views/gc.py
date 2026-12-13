"""The GC tab: the collector's figures, its recent collections and what triggers them."""

from __future__ import annotations

from rich.text import Text
from textual.widgets import Sparkline, Static

from ...format import human_bytes, human_count, human_duration, human_rate
from ...models import Snapshot
from ..widgets import KeyedTable
from .common import View, latest_collection


def _columns(interps: bool) -> list[tuple[str, str]]:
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


def _history_columns(interps: bool) -> list[tuple[str, str]]:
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


class GCView(View):
    """``#gc-info``, the ``#heaphist`` and ``#gchist`` sparklines, ``#gc-table``, ``#gc-history``.

    ``#probe-info`` belongs to :class:`~sgrud.tui.live.SgrudApp`, which fills it.
    """

    def mount(self) -> None:
        self.app.query_one("#gc-table", KeyedTable).set_columns(*_columns(False))
        self.app.query_one("#gc-history", KeyedTable).set_columns(*_history_columns(False))

    def update(self, snap: Snapshot) -> None:
        app = self.app
        app.query_one("#heaphist", Sparkline).data = list(app.heap_history)
        app.query_one("#gchist", Sparkline).data = list(app.gc_history)
        app.query_one("#gc-info", Static).update(self._info(snap))
        # With sub-interpreters each row says whose collector it is.
        interps = len(snap.gc_interpreters) > 1
        table = app.query_one("#gc-table", KeyedTable)
        table.set_columns(*_columns(interps))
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
        hist = app.query_one("#gc-history", KeyedTable)
        hist.set_columns(*_history_columns(interps))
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

    def _info(self, snap: Snapshot) -> Text:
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
        latest = latest_collection(snap)
        if latest is not None:
            info.append(f"  {human_count(latest.heap_size)} tracked objects")
            anon = snap.process.memory.anon or snap.process.memory.uss
            if anon and latest.heap_size:
                info.append(f"  {human_bytes(anon // latest.heap_size)} anon per object")
        for t in snap.collecting:
            info.append(f"  COLLECTING in {t.name or t.tid}", "bold red")
        info.append("\n")
        note = self.app.samples_note()
        if note is not None:
            info.append("trigger sites: ", "dim")
            info.append_text(note)
        else:
            gc_samples, samples, sites = self.app.hotspots.gc_sites(limit=4)
            if not samples:
                info.append("waiting for samples", "dim")
            else:
                info.append(f"in gc {100 * gc_samples / samples:.1f}% of {samples} samples")
                if sites:
                    info.append("  triggered from ", "dim")
                    info.append(", ".join(f"{site.funcname} {site.percent:.1f}%" for site in sites))
        return info
