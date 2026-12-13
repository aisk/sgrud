"""Snapshot.from_dict and replaying recorded snapshots."""

import json
from dataclasses import replace

import pytest
from test_tui import fake_snapshot, wait_for
from textual.widgets import Static

from sgrud.errors import SgrudError
from sgrud.models import Snapshot, ThreadStatus
from sgrud.recording import load_recording
from sgrud.tui import KeyedTable, ReplayApp, Summary, run_replay


def _line(snap: Snapshot) -> str:
    # As `sgrud dump --json` writes it.
    return json.dumps(snap.to_dict(), default=str)


def test_from_dict_round_trips_a_live_snapshot(snapshot):
    data = json.loads(_line(snapshot))
    back = Snapshot.from_dict(data)
    assert back == snapshot
    assert isinstance(back.threads, tuple)
    assert all(isinstance(t.status, ThreadStatus) for t in back.threads)


def test_from_dict_tolerates_missing_and_unknown_fields():
    data = json.loads(_line(fake_snapshot([(1, "main")])))
    # Recorded by an older sgrud: newer fields are absent.
    for key in ("io", "ctx_switches", "sched_wait", "sched_wait_percent", "cgroup"):
        del data["process"][key]
    del data["threads"][0]["sched_wait"]
    del data["ipc"]
    del data["errors"]
    # Recorded by a newer one: fields this version does not know.
    data["future_section"] = [1, 2]
    data["process"]["future_figure"] = 3
    snap = Snapshot.from_dict(data)
    assert snap.process.io is None and snap.process.ctx_switches == -1
    assert snap.threads[0].sched_wait is None
    assert snap.ipc is None and snap.errors == {}


@pytest.mark.parametrize(
    "mangle",
    [
        lambda d: d.pop("process"),
        lambda d: d.__setitem__("threads", "nope"),
        lambda d: d["process"].__setitem__("pid", "42"),
        lambda d: d["process"].__setitem__("memory", None),
    ],
)
def test_from_dict_rejects_what_is_not_a_snapshot(mangle):
    data = json.loads(_line(fake_snapshot()))
    mangle(data)
    with pytest.raises(ValueError):
        Snapshot.from_dict(data)


def _recording(tmp_path, snaps, extra=()):
    path = tmp_path / "rec.jsonl"
    path.write_text("\n".join([*map(_line, snaps), *extra]) + "\n", encoding="utf-8")
    return str(path)


def _snaps(n: int) -> list[Snapshot]:
    base = fake_snapshot([(1, "main"), (2, "worker")])
    return [
        replace(base, timestamp=1_700_000_000 + i, process=replace(base.process, pid=100 + i))
        for i in range(n)
    ]


def test_load_recording_skips_blank_and_corrupt_lines(tmp_path):
    path = _recording(tmp_path, _snaps(3), extra=["", "   ", "{not json", "[1, 2]", '{"a": 1}'])
    rec = load_recording(path)
    assert len(rec.snapshots) == 3 and rec.skipped == 3


def test_empty_or_missing_recording_is_an_error(tmp_path, capsys):
    empty = tmp_path / "empty.jsonl"
    empty.write_text("\n\n", encoding="utf-8")
    with pytest.raises(SgrudError, match="no snapshot"):
        load_recording(str(empty))
    assert run_replay(str(empty)) == 1
    assert "no snapshot" in capsys.readouterr().err
    garbage = tmp_path / "garbage.jsonl"
    garbage.write_text("x\ny\n", encoding="utf-8")
    with pytest.raises(SgrudError, match="2 unreadable lines"):
        load_recording(str(garbage))
    assert run_replay(str(tmp_path / "missing.jsonl")) == 1
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_replay_plays_and_steps(tmp_path):
    path = _recording(tmp_path, _snaps(5), extra=["corrupt"])
    app = ReplayApp(load_recording(path), speed=1000)
    async with app.run_test(size=(140, 40)) as pilot:
        banner = str(app.query_one("#banner", Static).render())
        assert "REPLAY" in banner and "1 unreadable lines skipped" in banner
        # Plays to the end by itself, then stops.
        await wait_for(pilot, lambda: app.index == 4 and app.paused)
        summary = str(app.query_one(Summary).content)
        assert "5/5" in summary and "PAUSED" in summary
        assert app.snapshot is not None and app.snapshot.process.pid == 104
        assert len(app.rss_history) == 5

        await pilot.press("less_than_sign")
        assert app.index == 0 and app.paused
        assert len(app.rss_history) == 1, "histories lead up to the position only"
        await pilot.press("full_stop", "full_stop")
        assert app.index == 2 and app.snapshot.process.pid == 102
        await pilot.press("comma")
        assert app.index == 1
        assert "2/5" in str(app.query_one(Summary).content)
        await pilot.press("greater_than_sign")
        assert app.index == 4
        await pilot.press("full_stop")
        assert app.index == 4

        # Play again from the end restarts; the speed is adjustable.
        await pilot.press("minus")
        assert app.speed == 32
        await pilot.press("p")
        assert not app.paused and app.index < 4
        await pilot.press("p")
        assert app.paused

        # The tabs work from snapshots; what needs a target says so.
        table = app.query_one("#threads-table", KeyedTable)
        assert table.row_count == 2
        await pilot.press("5")
        assert "not in a replay" in str(app.query_one("#hot-info", Static).render())
        assert not app.check_action("toggle_lines", ())
        # Live-only keys are not bound at all.
        await pilot.press("3", "x", "t", "r", "b", "m")
        assert not app.query("#output")


@pytest.mark.asyncio
async def test_replay_of_live_recording(tmp_path, monitor):
    # Taken back to back, so spread out: playback follows the recorded gaps
    # and would otherwise be past the first snapshot before the first check.
    snaps = [replace(monitor.snapshot(), timestamp=1000.0 + 60 * i) for i in range(3)]
    path = _recording(tmp_path, snaps)
    app = ReplayApp(load_recording(path), speed=0.125)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert app.snapshot == snaps[0]
        assert app.query_one("#threads-table", KeyedTable).row_count == len(snaps[0].threads)
        await pilot.press("full_stop")
        assert app.snapshot == snaps[1]
        await pilot.press("7")
        assert app.query_one("#ipc-table", KeyedTable).row_count == len(snaps[1].ipc.files)
