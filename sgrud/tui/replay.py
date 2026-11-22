"""The interface over a recording of snapshots, as ``sgrud dump PID -n 1 --json`` writes it.

A recording holds one :meth:`~sgrud.models.Snapshot.to_dict` per line and
nothing else: no stack samples, no way to run code in the target, no
target at all. The tabs that show snapshots work as they do live; the
Hotspots and Flame tabs say why they are empty, and the probe, process
switching and the Output tab are not there. Playback follows the recorded
timestamps, scaled by the speed.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from rich.text import Text
from textual.binding import Binding

from ..errors import SgrudError
from ..models import Snapshot
from .base import HISTORY, InspectorApp

#: Bounds of the pause between two snapshots during playback, in seconds.
MIN_STEP, MAX_STEP = 0.05, 10.0
#: Playback speeds, cycled with + and -.
MIN_SPEED, MAX_SPEED = 0.125, 64.0


@dataclass(frozen=True, slots=True)
class Recording:
    """The snapshots of a recording file, in file order."""

    path: str
    snapshots: tuple[Snapshot, ...]
    #: Lines that were not blank but held no readable snapshot.
    skipped: int = 0


def load_recording(path: str) -> Recording:
    """Read a recording, skipping lines that hold no snapshot.

    Raises SgrudError when the file cannot be read or holds no snapshot.
    """
    snapshots: list[Snapshot] = []
    skipped = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                    if not isinstance(data, dict):
                        raise ValueError("not an object")
                    snapshots.append(Snapshot.from_dict(data))
                except ValueError:  # JSONDecodeError included
                    skipped += 1
    except OSError as e:
        raise SgrudError(f"cannot read {path}: {e.strerror or e}") from e
    if not snapshots:
        what = f"{skipped} unreadable lines and no" if skipped else "no"
        raise SgrudError(
            f"{path} holds {what} snapshot; record one with `sgrud dump PID -n 1 --json > FILE`"
        )
    return Recording(path, tuple(snapshots), skipped)


class ReplayApp(InspectorApp):
    """Plays a :class:`Recording` back through the same tabs as a live target."""

    BINDINGS = [
        Binding("p", "toggle_play", "Play/pause"),
        Binding("comma", "step(-1)", "Back", key_display=","),
        Binding("full_stop", "step(1)", "Forward", key_display="."),
        Binding("less_than_sign", "jump('start')", "Start", key_display="<"),
        Binding("greater_than_sign", "jump('end')", "End", key_display=">"),
    ]

    KEY_HELP: ClassVar[list[tuple[str, str, str]]] = [
        ("p", "play / pause the recording", "everywhere"),
        (", / .", "one snapshot back / forward (pauses)", "everywhere"),
        ("< / >", "jump to the first / last snapshot (pauses)", "everywhere"),
        ("+ / -", "double / halve the playback speed", "everywhere"),
    ]

    def __init__(self, recording: Recording, *, speed: float = 1.0) -> None:
        super().__init__()
        self.recording = recording
        self.speed = min(max(speed, MIN_SPEED), MAX_SPEED)
        #: Position in ``recording.snapshots`` of the snapshot shown.
        self.index = 0
        self._timer = None

    @property
    def snapshots(self) -> Sequence[Snapshot]:
        return self.recording.snapshots

    # -- hooks ---------------------------------------------------------

    def banner(self) -> Text | None:
        rec = self.recording
        text = Text.assemble(
            ("REPLAY  ", "bold"),
            f"{rec.path}: {len(rec.snapshots)} snapshots",
        )
        if rec.skipped:
            text.append(f", {rec.skipped} unreadable lines skipped", "bold red")
        text.append(
            ". A recording holds snapshots only: hotspots, the flame graph, probes, "
            "process switching and the output need a live target."
        )
        limited = self.limited
        if limited is not None:
            text.append(f"\nRecorded in limited mode: {limited}")
        return text

    def summary_status(self) -> Text | None:
        snap = self.snapshots[self.index]
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snap.timestamp))
        text = Text(f"{self.index + 1}/{len(self.snapshots)} ", "bold")
        text.append(stamp)
        if self.paused:
            text.append("  PAUSED", "bold yellow")
        else:
            text.append(f"  PLAYING x{self.speed:g}", "bold green")
        return text

    def samples_note(self) -> Text | None:
        return Text("not in a replay: recordings hold snapshots, not stack samples", "dim")

    def help_note(self) -> str:
        return (
            f"Replaying {self.recording.path}. Probing, sampling and process switching need "
            "a live target, so their keys are not bound here."
        )

    def _start(self) -> None:
        self.seek(0)
        if len(self.snapshots) > 1:
            self._schedule()
        else:
            self.paused = True
            self._update_summary()

    def _stop(self) -> None:
        self._cancel()

    # -- playback ------------------------------------------------------

    def seek(self, index: int) -> None:
        """Show the snapshot at ``index``, with the histories leading up to it."""
        index = min(max(index, 0), len(self.snapshots) - 1)
        moved = index != self.index
        self.index = index
        self.clear_history()
        for snap in self.snapshots[max(0, index - HISTORY + 1) : index + 1]:
            self.record_snapshot(snap)
        if moved or self.snapshot is None:
            self.render_snapshot(self.snapshots[index])
        else:
            self._update_summary()

    def _cancel(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _schedule(self) -> None:
        """Arm the timer for the next snapshot, after its recorded distance."""
        self._cancel()
        if self.paused or self.index + 1 >= len(self.snapshots):
            return
        gap = self.snapshots[self.index + 1].timestamp - self.snapshots[self.index].timestamp
        if not 0 < gap < 3600:
            gap = 1.0  # clock jumps and hand-edited files
        delay = min(max(gap / self.speed, MIN_STEP), MAX_STEP)
        self._timer = self.set_timer(delay, self._advance)

    def _advance(self) -> None:
        self._timer = None
        if self.paused or not self.is_running:
            return
        self.seek(self.index + 1)
        if self.index + 1 >= len(self.snapshots):
            self.paused = True
            self._update_summary()
            self.notify("End of the recording", timeout=4)
            return
        self._schedule()

    def action_toggle_play(self) -> None:
        if self.paused and self.index + 1 >= len(self.snapshots):
            self.seek(0)  # play again from the start
        self.paused = not self.paused
        self._update_summary()
        self._schedule()

    def _pause(self) -> None:
        self.paused = True
        self._cancel()

    def action_step(self, delta: int) -> None:
        self._pause()
        self.seek(self.index + delta)
        self._update_summary()

    def action_jump(self, where: str) -> None:
        self._pause()
        self.seek(0 if where == "start" else len(self.snapshots) - 1)
        self._update_summary()

    def action_faster(self) -> None:
        self.speed = min(self.speed * 2, MAX_SPEED)
        self._update_summary()
        self._schedule()

    def action_slower(self) -> None:
        self.speed = max(self.speed / 2, MIN_SPEED)
        self._update_summary()
        self._schedule()


def run_replay(path: str, *, speed: float = 1.0) -> int:
    """Play the recording at ``path`` in the terminal interface.

    Returns the exit status: 1 with a message on stderr when the file
    cannot be read or holds no snapshot, 0 otherwise.
    """
    try:
        recording = load_recording(path)
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    if speed <= 0:
        print("sgrud: the speed must be positive", file=sys.stderr)
        return 1
    ReplayApp(recording, speed=speed).run()
    return 0
