"""Recordings of snapshots: one :meth:`~sgrud.models.Snapshot.to_dict` per line.

``sgrud dump PID -n 1 --json > FILE`` writes them, and a single snapshot
saved by the terminal interface or by ``sgrud watch`` is a recording of
one. ``sgrud replay`` plays them back and ``sgrud diff`` compares them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .errors import SgrudError
from .models import Snapshot


@dataclass(frozen=True, slots=True)
class Recording:
    """The snapshots of a recording file, in file order."""

    path: str
    snapshots: tuple[Snapshot, ...]
    #: Lines that were not blank but held no readable snapshot.
    skipped: int = 0


def snapshot_json(snap: Snapshot) -> str:
    """``snap`` as one line of a recording. Raises ValueError on a NaN or infinity."""
    return json.dumps(snap.to_dict(), default=str, allow_nan=False)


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
