"""One view per tab of :class:`~sgrud.tui.base.InspectorApp`: its rendering and its state.

The app owns the views and forwards its event handlers to them, since
Textual only finds handlers on message pumps such as the app itself.
"""

from __future__ import annotations

from .common import View
from .findings import FindingsView
from .gc import GCView
from .hotspots import HotspotsView
from .ipc import IPCView
from .process import ProcessView
from .tasks import TasksView
from .threads import ThreadsView

__all__ = [
    "FindingsView",
    "GCView",
    "HotspotsView",
    "IPCView",
    "ProcessView",
    "TasksView",
    "ThreadsView",
    "View",
]
