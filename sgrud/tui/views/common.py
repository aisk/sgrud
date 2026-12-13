"""What more than one tab's view needs: the :class:`View` base and a few helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...models import GCCollection, Snapshot

if TYPE_CHECKING:
    from ..base import InspectorApp


class View:
    """The rendering and the state of one tab, kept out of :class:`InspectorApp`.

    A view queries its widgets through the app and reads the app's shared
    state (the snapshot shown, the ``/`` filters, the histories). The app
    keeps the event handlers, since Textual only finds those on message
    pumps, and forwards them to the view.
    """

    def __init__(self, app: InspectorApp) -> None:
        self.app = app

    def mount(self) -> None:
        """Called once the widgets exist: set up columns and the like."""


def latest_collection(snap: Snapshot) -> GCCollection | None:
    """The most recent collection of any generation."""
    latest = None
    for g in snap.gc:
        if g.history and (latest is None or g.history[0].stopped_at > latest.stopped_at):
            latest = g.history[0]
    return latest


def matches(needle: str, *fields: object) -> bool:
    """Whether the case-insensitive ``needle`` occurs in any of the fields."""
    if not needle:
        return True
    needle = needle.lower()
    return any(needle in str(f).lower() for f in fields)
