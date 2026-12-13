"""The process picker that ``sgrud`` opens without a target, over a made-up process list."""

import pytest
from textual.widgets import Static

from sgrud import cli
from sgrud.discover import PythonProcess
from sgrud.tui.picker import PickerApp
from sgrud.tui.widgets import KeyedTable


def _proc(pid: int, *args: str, note: str = "") -> PythonProcess:
    return PythonProcess(
        pid=pid,
        ppid=1,
        name="python",
        user="me",
        cmdline=("/usr/bin/python3.15", *args),
        exe="/usr/bin/python3.15",
        uptime=60.0,
        rss=50 << 20,
        cpu_percent=1.0,
        access="full" if not note else "limited",
        note=note,
    )


PROCESSES = [
    _proc(101, "web.py"),
    _proc(102, "worker.py", "--queue", "a"),
    _proc(103, "worker.py", "--queue", "b", note="owned by another user"),
]


def _status(app: PickerApp) -> str:
    return str(app.query_one("#status", Static).content)


async def _loaded(app: PickerApp, pilot) -> KeyedTable:
    table = app.query_one(KeyedTable)
    for _ in range(50):
        await pilot.pause()
        if table.row_count:
            break
    return table


@pytest.mark.asyncio
async def test_enter_picks_the_highlighted_process():
    app = PickerApp(finder=lambda: PROCESSES)
    async with app.run_test(size=(100, 20)) as pilot:
        table = await _loaded(app, pilot)
        assert table.row_count == 3
        assert "3 Python processes" in _status(app)
        await pilot.press("down", "enter")
    assert app.return_value == 102


@pytest.mark.asyncio
async def test_the_filter_narrows_and_one_match_is_picked_on_enter():
    app = PickerApp(finder=lambda: PROCESSES)
    async with app.run_test(size=(100, 20)) as pilot:
        table = await _loaded(app, pilot)
        await pilot.press("slash", *"queue")
        await pilot.pause()
        assert table.row_count == 2
        await pilot.press(*" b")
        await pilot.pause()
        assert table.row_count == 1
        await pilot.press("enter")
    assert app.return_value == 103


@pytest.mark.asyncio
async def test_a_highlighted_limited_process_shows_why():
    app = PickerApp(pattern="queue b", finder=lambda: PROCESSES)
    async with app.run_test(size=(100, 20)) as pilot:
        table = await _loaded(app, pilot)
        assert table.row_count == 1
        assert "another user" in _status(app)


@pytest.mark.asyncio
async def test_escape_clears_the_filter_then_quits():
    app = PickerApp(pattern="web", finder=lambda: PROCESSES)
    async with app.run_test(size=(100, 20)) as pilot:
        table = await _loaded(app, pilot)
        assert table.row_count == 1
        await pilot.press("escape")
        await pilot.pause()
        assert table.row_count == 3
        await pilot.press("escape")
    assert app.return_value is None


@pytest.mark.asyncio
async def test_nothing_found_says_how_to_start_one():
    app = PickerApp(finder=lambda: [])
    async with app.run_test(size=(100, 20)) as pilot:
        for _ in range(50):
            await pilot.pause()
            if "no Python processes" in _status(app):
                break
        assert "sgrud run" in _status(app)


def test_bare_sgrud_in_a_terminal_opens_the_picked_process(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "_pick", lambda pattern="": "4242")
    monkeypatch.setitem(
        cli.HANDLERS, "top", lambda args: seen.setdefault("target", args.target) and 0
    )
    assert cli.main([]) == 0
    assert seen["target"] == "4242"


def test_quitting_the_picker_exits_quietly(monkeypatch):
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "_pick", lambda pattern="": None)
    assert cli.main([]) == 0


def test_an_ambiguous_name_in_a_terminal_opens_the_picker_filtered(monkeypatch):
    from sgrud.discover import AmbiguousTarget

    def ambiguous(target):
        raise AmbiguousTarget(target, PROCESSES[1:])

    seen = {}
    monkeypatch.setattr(cli, "resolve_target", ambiguous)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(
        cli, "_pick", lambda pattern="": seen.setdefault("pattern", pattern) and "102"
    )
    monkeypatch.setitem(
        cli.HANDLERS, "dump", lambda args: seen.setdefault("target", args.target) and 0
    )
    assert cli.main(["dump", "worker"]) == 0
    assert seen == {"pattern": "worker", "target": "102"}


def test_bare_sgrud_outside_a_terminal_still_prints_the_list(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    monkeypatch.setattr("sgrud.discover.find_pythons", lambda **_: [])
    assert cli.main([]) == 0
    assert "sgrud run" in capsys.readouterr().out
