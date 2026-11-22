"""Textual front end over :class:`sgrud.Monitor`, or over a recording of snapshots.

All rendering works from :class:`~sgrud.models.Snapshot` only
(:mod:`sgrud.tui.base`), so the same tabs show a live target
(:class:`SgrudApp`, which takes its snapshots in a worker thread), a
recording (:class:`ReplayApp`) and snapshots made up by tests.
"""

from __future__ import annotations

from ..monitor import Monitor
from .base import InspectorApp
from .live import SgrudApp
from .replay import Recording, ReplayApp, load_recording, run_replay
from .widgets import FlameGraph, KeyedTable, StackPanel, Summary, ThreadFilter

__all__ = [
    "FlameGraph",
    "InspectorApp",
    "KeyedTable",
    "Recording",
    "ReplayApp",
    "SgrudApp",
    "StackPanel",
    "Summary",
    "ThreadFilter",
    "load_recording",
    "run_replay",
    "run_tui",
]


def run_tui(monitor: Monitor, **options) -> int:
    """Run the interface over ``monitor`` until the user quits, then close it.

    ``options`` are those of :class:`SgrudApp`. A monitor started with
    ``Monitor.spawn(..., capture_output=True)`` gets an Output tab.
    """
    try:
        app = SgrudApp(monitor, **options)
        app.run()
    finally:
        monitor.close()
    return 0
