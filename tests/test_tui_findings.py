"""The Findings tab and the summary's badge, over sgrud.diagnose."""

import json
from typing import cast

import pytest
from test_tui import NoMonitor, fake_snapshot, start_fake, wait_for
from textual.widgets import Static

import sgrud.diagnose
from sgrud import Monitor
from sgrud.diagnose import Finding
from sgrud.recording import load_recording
from sgrud.tui import KeyedTable, ReplayApp, SgrudApp, Summary

pytestmark = pytest.mark.asyncio

FINDINGS = [
    Finding("info", "not-checked", "pressure not checked", "no cgroup v2 here"),
    Finding("warning", "gc-time", "12% of the time in gc", "gen2 collects 3/s"),
    Finding("critical", "possible-deadlock", "two threads stuck", "t1 waits for t2"),
    Finding("warning", "swap", "64 MiB swapped", "swap 64 MiB of rss 1 GiB"),
]


def _fake_app() -> SgrudApp:
    return SgrudApp(cast(Monitor, NoMonitor()), interval=60, sample_rate=0)


async def test_findings_tab_lists_by_severity_with_badge(monkeypatch):
    seen = []

    def fake(snapshots, *, hotspots=None):
        seen.append((len(snapshots), hotspots))
        return list(FINDINGS)

    monkeypatch.setattr(sgrud.diagnose, "diagnose", fake)
    app = _fake_app()
    async with app.run_test(size=(140, 40)) as pilot:
        await start_fake(app, pilot)
        for _ in range(12):
            app.apply_snapshot(fake_snapshot())
        assert seen[-1] == (10, None), "a short window of snapshots, no samples without a sampler"
        summary = str(app.query_one(Summary).content)
        assert "1 critical, 2 warnings" in summary
        await pilot.press("8")
        table = app.query_one("#findings-table", KeyedTable)
        assert table.has_focus
        severities = [str(table.get_row_at(i)[0]) for i in range(table.row_count)]
        assert severities == ["critical", "warning", "warning", "info"]
        detail = str(app.query_one("#finding-detail", Static).render())
        assert "t1 waits for t2" in detail
        await pilot.press("down")
        assert "gen2 collects" in str(app.query_one("#finding-detail", Static).render())
        # Nothing worse than info: no badge.
        monkeypatch.setattr(sgrud.diagnose, "diagnose", lambda s, *, hotspots=None: FINDINGS[:1])
        app.apply_snapshot(fake_snapshot())
        assert "critical" not in str(app.query_one(Summary).content)
        assert table.row_count == 1


async def test_failing_diagnose_does_not_take_the_app_down(monkeypatch):
    def broken(snapshots, *, hotspots=None):
        raise ZeroDivisionError("oops")

    monkeypatch.setattr(sgrud.diagnose, "diagnose", broken)
    app = _fake_app()
    async with app.run_test() as pilot:
        await start_fake(app, pilot)
        app.apply_snapshot(fake_snapshot())
        info = str(app.query_one("#findings-info", Static).render())
        assert "diagnose failed: ZeroDivisionError" in info


async def test_findings_live_and_in_replay(monitor, tmp_path):
    app = SgrudApp(monitor, interval=0.2, sample_rate=100)
    async with app.run_test(size=(140, 40)) as pilot:
        await wait_for(pilot, lambda: len(app.recent) >= 3)
        await pilot.press("8")
        info = str(app.query_one("#findings-info", Static).render())
        assert "snapshots" in info and "unavailable" not in info
        recorded = list(app.recent)
    path = tmp_path / "rec.jsonl"
    path.write_text("\n".join(json.dumps(s.to_dict()) for s in recorded), encoding="utf-8")
    replay = ReplayApp(load_recording(str(path)), speed=64)
    async with replay.run_test(size=(140, 40)) as pilot:
        await wait_for(pilot, lambda: replay.paused)
        await pilot.press("8")
        info = str(replay.query_one("#findings-info", Static).render())
        assert f"last {len(recorded)} snapshots" in info or "snapshots:" in info
