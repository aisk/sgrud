"""The Findings tab: what :func:`sgrud.diagnose.diagnose` finds in the recent snapshots."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual.widgets import Static

from ..widgets import SEVERITIES, SEVERITY_STYLES, KeyedTable
from .common import View

if TYPE_CHECKING:
    # Imported when first needed, see FindingsView._diagnose.
    from ...diagnose import Finding
    from ..base import InspectorApp


class FindingsView(View):
    """``#findings-info``, ``#findings-table`` and ``#finding-detail``."""

    def __init__(self, app: InspectorApp) -> None:
        super().__init__(app)
        #: What :func:`sgrud.diagnose.diagnose` found in the app's recent snapshots, worst first.
        self.findings: list[Finding] = []
        self._error: str | None = None

    def mount(self) -> None:
        self.app.query_one("#findings-table", KeyedTable).set_columns(
            ("severity", "severity"), ("title", "finding"), ("code", "code")
        )

    def _diagnose(self) -> list[Finding]:
        try:
            from ...diagnose import diagnose
        except ImportError as e:
            self._error = f"findings are unavailable: {e}"
            return []
        try:
            found = diagnose(tuple(self.app.recent), hotspots=self.app.diagnose_hotspots())
        except Exception as e:
            # A bug in one rule must not take the interface down.
            self._error = f"diagnose failed: {type(e).__name__}: {e}"
            return []
        self._error = None
        rank = {s: i for i, s in enumerate(SEVERITIES)}
        return sorted(found, key=lambda f: rank.get(f.severity, len(rank)))

    def update(self) -> None:
        """Run the rules over the app's recent snapshots and list what they find."""
        self.findings = self._diagnose()
        recent = self.app.recent
        info = self.app.query_one("#findings-info", Static)
        table = self.app.query_one("#findings-table", KeyedTable)
        if self._error is not None:
            info.update(Text(self._error, "red"))
        elif not self.findings:
            info.update(Text(f"nothing found in the last {len(recent)} snapshots", "dim"))
        else:
            counts = {s: sum(f.severity == s for f in self.findings) for s in SEVERITIES}
            text = Text(f"over the last {len(recent)} snapshots: ")
            text.append(", ".join(f"{n} {s}" for s, n in counts.items() if n))
            info.update(text)
        rows = []
        for f in self.findings:
            cells = (Text(f.severity, SEVERITY_STYLES.get(f.severity, "")), f.title, f.code)
            rows.append(((f.code, f.title), cells))
        table.set_rows(rows)
        self.show(table.cursor_row if rows else None)

    def show(self, row: int | None) -> None:
        """Show the detail of the finding in ``row``, or hide it for ``None``."""
        detail = self.app.query_one("#finding-detail", Static)
        if row is None or not 0 <= row < len(self.findings):
            detail.display = False
            return
        f = self.findings[row]
        detail.display = True
        detail.update(
            Text.assemble((f.title, "bold"), "\n", f.detail, (f"\n{f.severity} · {f.code}", "dim"))
        )
