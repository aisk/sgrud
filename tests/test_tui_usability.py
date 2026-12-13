"""Help, sorting, the row filter and saving snapshots."""

import json
from dataclasses import replace
from typing import cast

import pytest
from test_tui import NoMonitor, fake_snapshot, start_fake
from textual.widgets import Input

from sgrud import Monitor
from sgrud.models import Snapshot
from sgrud.tui import InspectorApp, KeyedTable, SgrudApp
from sgrud.tui.widgets import HelpScreen, RowFilter

pytestmark = pytest.mark.asyncio

#: How the help screen spells a binding's key.
_KEY_NAMES = {"question_mark": "?", "slash": "/", "shift+tab": "shift+tab", "+,=": "+"}


def _fake_app() -> SgrudApp:
    return SgrudApp(cast(Monitor, NoMonitor()), interval=60, sample_rate=0)


def _threads_snapshot() -> Snapshot:
    snap = fake_snapshot([(10, "zeta"), (11, "alpha"), (12, "worker-b"), (13, "worker-a")])
    cpu = {10: 5.0, 11: 50.0, 12: None, 13: 20.0}
    threads = tuple(replace(t, cpu_percent=cpu[t.tid]) for t in snap.threads)
    return replace(snap, threads=threads)


async def test_help_lists_every_key():
    app = _fake_app()
    async with app.run_test(size=(120, 50)) as pilot:
        await start_fake(app, pilot)
        rows = app.help_rows()
        keys = " ".join(key for key, _, _ in rows)
        for cls in type(app).__mro__:
            if not issubclass(cls, InspectorApp):
                continue  # Textual's own keys
            for binding in cls.__dict__.get("BINDINGS") or ():
                if binding.key.isdigit():
                    assert "1-9" in keys
                    continue
                name = binding.key_display or _KEY_NAMES.get(binding.key, binding.key)
                assert name in keys, f"{binding.action} ({name}) missing from help"
        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        assert not isinstance(app.screen, HelpScreen)


async def test_sort_threads_cycles_and_keeps_selection():
    app = _fake_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await start_fake(app, pilot)
        app.apply_snapshot(_threads_snapshot())
        table = app.query_one("#threads-table", KeyedTable)

        def order() -> list[object]:
            return [table.key_at(i) for i in range(table.row_count)]

        assert order() == [10, 11, 12, 13]
        await pilot.press("down")
        assert table.cursor_key == 11
        await pilot.press("s")
        assert app.threads_view.sort == "cpu"
        assert order() == [11, 13, 10, 12], "busiest first, unknown last"
        assert table.cursor_key == 11
        assert "cpu% ▼" in [str(c.label) for c in table.columns.values()]
        await pilot.press("s")
        assert order() == [11, 13, 12, 10]
        await pilot.press("s")
        assert app.threads_view.sort == "tid" and order() == [10, 11, 12, 13]
        # The order holds across refreshes.
        await pilot.press("s")
        app.apply_snapshot(_threads_snapshot())
        assert order() == [11, 13, 10, 12]


async def test_row_filter_per_tab():
    app = _fake_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await start_fake(app, pilot)
        app.apply_snapshot(_threads_snapshot())
        table = app.query_one("#threads-table", KeyedTable)
        box = app.query_one(RowFilter)
        assert not box.display
        await pilot.press("slash")
        assert box.display and box.has_focus
        # Typed keys go to the box, not to the app's bindings.
        await pilot.press("w", "o", "r", "k")
        assert [table.key_at(i) for i in range(table.row_count)] == [12, 13]
        await pilot.press("enter")
        assert table.has_focus and box.display
        assert app.filters == {"threads": "work"}
        # Refreshes keep filtering.
        app.apply_snapshot(_threads_snapshot())
        assert table.row_count == 2
        # Other tabs have filters of their own.
        await pilot.press("7")
        assert not box.display
        await pilot.press("1")
        assert box.display and box.value == "work"
        # Escape in the box drops the filter.
        await pilot.press("slash")
        await pilot.press("escape")
        assert not box.display and not app.filters
        assert table.row_count == 4 and table.has_focus
        # Not on tabs without rows to filter.
        await pilot.press("2")
        assert not app.check_action("filter_rows", ())


async def test_filter_matches_hotspots_and_ipc():
    from sgrud.models import IPC, Frame, OpenFile

    app = _fake_app()
    vars(app)["samples_note"] = lambda: None
    async with app.run_test(size=(120, 30)) as pilot:
        await start_fake(app, pilot)
        for name in ("parse_json", "render", "parse_xml"):
            app.hotspots.add_frames({42: (Frame(name, "m.py", 1),)})
        files = (OpenFile(3, "pipe", "pipe:[1]", "r"), OpenFile(4, "socket", "socket:[2]", "rw"))
        app.apply_snapshot(fake_snapshot(ipc=IPC(2, files=files)))
        await pilot.press("5", "slash", "p", "a", "r", "s", "e", "enter")
        hot = app.query_one("#hot-table", KeyedTable)
        assert hot.row_count == 2
        await pilot.press("7", "slash", "s", "o", "c", "k", "enter")
        ipc = app.query_one("#ipc-table", KeyedTable)
        assert [ipc.key_at(i) for i in range(ipc.row_count)] == [(4, "socket:[2]")]
        assert app.filters == {"hotspots": "parse", "ipc": "sock"}


async def test_dump_writes_json_and_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = _fake_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await start_fake(app, pilot)
        snap = _threads_snapshot()
        app.apply_snapshot(snap)
        await pilot.press("d", "d")
        files = sorted(p.name for p in tmp_path.iterdir())
        assert len(files) == 4, files
        json_files = [name for name in files if name.endswith(".json")]
        assert all(name.startswith("sgrud-42-") for name in files)
        data = json.loads((tmp_path / json_files[0]).read_text(encoding="utf-8"))
        assert Snapshot.from_dict(data) == snap
        text = (tmp_path / json_files[0].replace(".json", ".txt")).read_text(encoding="utf-8")
        assert "threads (4):" in text
        assert any("Saved" in n.message for n in app._notifications)

        # NaN is not JSON: nothing is written, the user is told.
        bad = replace(snap, process=replace(snap.process, cpu_percent=float("nan")))
        app.apply_snapshot(bad)
        await pilot.press("d")
        assert len(list(tmp_path.iterdir())) == 4
        assert any("Cannot save" in n.message for n in app._notifications)
        assert isinstance(app.query_one(RowFilter), Input)
