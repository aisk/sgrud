"""Tables and the task tree keep the user's place while snapshots keep coming."""

from dataclasses import replace
from typing import cast

import pytest
from test_tui import NoMonitor, fake_snapshot, start_fake
from textual.widgets import Tree

from sgrud import Monitor
from sgrud.models import IPC, Awaiter, Frame, OpenFile, Task
from sgrud.tui import KeyedTable, SgrudApp

pytestmark = pytest.mark.asyncio


def _ipc(fds) -> IPC:
    files = tuple(OpenFile(fd, "file", f"/tmp/file-{fd}", "r") for fd in fds)
    return IPC(num_fds=len(files), files=files)


def _fake_app(**options) -> SgrudApp:
    return SgrudApp(cast(Monitor, NoMonitor()), interval=60, sample_rate=0, **options)


async def test_ipc_table_keeps_cursor_and_scroll():
    app = _fake_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await start_fake(app, pilot)
        snap = fake_snapshot(ipc=_ipc(range(3, 203)))
        app.apply_snapshot(snap)
        await pilot.press("7")
        table = app.query_one("#ipc-table", KeyedTable)
        assert table.has_focus and table.row_count == 200
        for _ in range(60):
            await pilot.press("down")
        await pilot.pause()
        assert table.cursor_row == 60 and table.cursor_key == (63, "/tmp/file-63")
        scroll = table.scroll_y
        assert scroll > 0

        # The same descriptors again: nothing moves.
        app.apply_snapshot(replace(snap, timestamp=1))
        await pilot.pause()
        assert table.cursor_row == 60 and table.scroll_y == scroll

        # One more descriptor above: the cursor stays on its descriptor.
        app.apply_snapshot(fake_snapshot(ipc=_ipc([0, *range(3, 203)])))
        await pilot.pause()
        assert table.cursor_key == (63, "/tmp/file-63")
        assert table.cursor_row == 61
        assert table.scroll_y >= scroll

        # Scrolled away from the cursor with the wheel: the view stays put.
        table.scroll_to(y=150, animate=False, immediate=True)
        await pilot.pause()
        far = table.scroll_y
        app.apply_snapshot(fake_snapshot(ipc=_ipc([0, 1, *range(3, 203)])))
        await pilot.pause()
        assert table.cursor_key == (63, "/tmp/file-63")
        assert table.scroll_y == far

        # A descriptor that closes takes its row along; the cursor stays near.
        app.apply_snapshot(fake_snapshot(ipc=_ipc([0, 1, *range(3, 63), *range(64, 203)])))
        await pilot.pause()
        assert table.row_count == 201
        assert table.cursor_row == 62


async def test_hotspots_cursor_follows_function_when_rows_reorder():
    app = _fake_app()
    # Pretend a sampler runs; the samples are fed by hand below.
    vars(app)["samples_note"] = lambda: None
    async with app.run_test(size=(100, 30)) as pilot:
        await start_fake(app, pilot)

        def feed(name: str, n: int) -> None:
            for _ in range(n):
                app.hotspots.add_frames({42: (Frame(name, "a.py", 1),)})

        feed("alpha", 5)
        feed("beta", 3)
        feed("gamma", 1)
        app.apply_snapshot(fake_snapshot())
        await pilot.press("5")
        table = app.query_one("#hot-table", KeyedTable)
        assert [table.key_at(i) for i in range(3)] == [
            ("alpha", "a.py"),
            ("beta", "a.py"),
            ("gamma", "a.py"),
        ]
        await pilot.press("down")
        assert table.cursor_key == ("beta", "a.py")
        feed("gamma", 10)
        app.apply_snapshot(fake_snapshot())
        await pilot.pause()
        assert table.key_at(0) == ("gamma", "a.py")
        assert table.cursor_key == ("beta", "a.py") and table.cursor_row == 2


async def test_threads_and_gc_tables_keep_cursor():
    app = _fake_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await start_fake(app, pilot)
        threads = [(tid, f"t{tid}") for tid in range(100, 140)]
        app.apply_snapshot(fake_snapshot(threads))
        table = app.query_one("#threads-table", KeyedTable)
        for _ in range(30):
            await pilot.press("down")
        assert table.cursor_key == 130
        scroll = table.scroll_y
        app.apply_snapshot(fake_snapshot(threads))
        await pilot.pause()
        assert table.cursor_key == 130 and table.scroll_y == scroll
        # A thread that started sorts before it: the cursor stays on 130.
        app.apply_snapshot(fake_snapshot([(99, "new"), *threads]))
        await pilot.pause()
        assert table.cursor_key == 130 and table.cursor_row == 31


def _task(task_id: int, name: str, *parents: int) -> Task:
    return Task(
        task_id,
        name,
        42,
        (Frame(f"coro_{name}", "t.py", 1),),
        tuple(Awaiter(p) for p in parents),
    )


def _cursor_task(tree: Tree) -> object:
    node = tree.cursor_node
    return None if node is None else node.data


async def test_task_tree_keeps_collapsed_nodes_and_cursor_by_task():
    app = _fake_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await start_fake(app, pilot)
        tasks = (
            _task(1, "root-a"),
            _task(11, "a-child-1", 1),
            _task(12, "a-child-2", 1),
            _task(2, "root-b"),
            _task(21, "b-child", 2),
        )
        app.apply_snapshot(fake_snapshot(tasks=tasks))
        await pilot.press("2")
        tree = app.query_one("#tasks-tree", Tree)
        assert tree.has_focus
        root_a = next(n for n in tree.root.children if n.data == 1)
        root_a.collapse()
        await pilot.pause()
        assert 1 in app.tasks_view.collapsed

        # Put the cursor on root-b.
        tree.move_cursor(next(n for n in tree.root.children if n.data == 2))
        await pilot.pause()
        assert _cursor_task(tree) == 2

        # A new root task above, and a child of root-a gone.
        tasks = (_task(0, "root-new"), *tasks[:2], *tasks[3:])
        app.apply_snapshot(fake_snapshot(tasks=tasks))
        await pilot.pause()
        root_a = next(n for n in tree.root.children if n.data == 1)
        assert not root_a.is_expanded, "a collapsed task must stay collapsed"
        assert next(n for n in tree.root.children if n.data == 2).is_expanded
        assert _cursor_task(tree) == 2, "the cursor stays on its task, not its line"
        assert app.tasks_view.selected == 2

        # Expanding it again is remembered as well.
        root_a.expand()
        await pilot.pause()
        app.apply_snapshot(fake_snapshot(tasks=tasks))
        await pilot.pause()
        assert next(n for n in tree.root.children if n.data == 1).is_expanded
        assert _cursor_task(tree) == 2


async def test_cursor_stays_on_a_row_whose_key_others_share():
    # Windows has no descriptor numbers, so every socket there is fd -1
    # with the same target and the rows cannot be told apart by key.
    app = _fake_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await start_fake(app, pilot)
        files = tuple(OpenFile(-1, "socket", "tcp socket") for _ in range(12))
        snap = fake_snapshot(ipc=IPC(num_fds=12, files=files, partial=True))
        app.apply_snapshot(snap)
        await pilot.press("7")
        table = app.query_one("#ipc-table", KeyedTable)
        for _ in range(8):
            await pilot.press("down")
        await pilot.pause()
        assert table.cursor_row == 8
        app.apply_snapshot(replace(snap, timestamp=snap.timestamp + 1))
        await pilot.pause()
        assert table.cursor_row == 8
        # With fewer such rows left the cursor settles on the first of them.
        fewer = IPC(num_fds=4, files=files[:4], partial=True)
        app.apply_snapshot(replace(snap, ipc=fewer))
        await pilot.pause()
        assert table.cursor_row == 0
