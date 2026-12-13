"""Serve a target's figures in the Prometheus text format.

:func:`render` turns a snapshot (and the findings over the recent ones)
into the exposition format: every :data:`sgrud.watch.METRICS` figure the
snapshot has, named ``sgrud_<metric>`` with its unit as a suffix, plus
the findings by severity and code. :class:`MetricsServer` serves the
latest rendering over HTTP from a thread of its own, so Prometheus, an
OpenTelemetry collector's Prometheus receiver or anything else that
scrapes ``/metrics`` can keep an eye on the target.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .diagnose import CODES, SEVERITIES, Finding
from .models import Snapshot
from .watch import METRICS

#: The suffix each unit gets, so ``rss`` becomes ``sgrud_rss_bytes``.
_SUFFIXES = {
    "bytes": "_bytes",
    "percent": "_percent",
    "count": "",
    "rate": "_per_second",
    "bytes_rate": "_bytes_per_second",
    "seconds": "_seconds",
}

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _number(value: float) -> str:
    return repr(float(value)) if value != int(value) else str(int(value))


def metric_name(name: str) -> str:
    """The exposed name of a watch metric: ``sgrud_rss_bytes`` for ``rss``."""
    return f"sgrud_{name}{_SUFFIXES[METRICS[name].unit]}"


def render(snap: Snapshot, findings: Sequence[Finding] = ()) -> str:
    """The snapshot in the Prometheus text exposition format."""
    pid = str(snap.process.pid)
    labels = f'pid="{pid}"'
    # Either separator: a recording made on Windows may be rendered elsewhere.
    exe = snap.process.exe.replace("\\", "/").rsplit("/", 1)[-1]
    lines = [
        "# HELP sgrud_target_info The inspected process.",
        "# TYPE sgrud_target_info gauge",
        f'sgrud_target_info{{pid="{pid}",exe="{_label(exe)}"}} 1',
    ]
    for name, metric in METRICS.items():
        value = metric.read(snap)
        if value is None or not math.isfinite(value):
            continue
        exposed = metric_name(name)
        lines.append(f"# HELP {exposed} {metric.help}.")
        lines.append(f"# TYPE {exposed} gauge")
        lines.append(f"{exposed}{{{labels}}} {_number(value)}")
    by_severity = {s: 0 for s in SEVERITIES}
    for f in findings:
        by_severity[f.severity] = by_severity.get(f.severity, 0) + 1
    lines.append("# HELP sgrud_findings Findings of the diagnose rules over the recent snapshots.")
    lines.append("# TYPE sgrud_findings gauge")
    for severity, n in by_severity.items():
        lines.append(f'sgrud_findings{{{labels},severity="{severity}"}} {n}')
    codes: dict[str, str] = {}
    for f in findings:
        # The most severe finding of a code comes first.
        codes.setdefault(f.code, f.severity)
    lines.append("# HELP sgrud_finding Diagnose findings present now, by code.")
    lines.append("# TYPE sgrud_finding gauge")
    for code in CODES:
        severity = codes.get(code)
        if severity is not None:
            lines.append(f'sgrud_finding{{{labels},code="{code}",severity="{severity}"}} 1')
    return "\n".join(lines) + "\n"


class MetricsServer:
    """Serves the latest :func:`render` text at ``/metrics`` until closed."""

    def __init__(self, host: str = "127.0.0.1", port: int = 9464) -> None:
        self._text = "# no snapshot yet\n"
        self._lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the http.server spelling
                if self.path.split("?", 1)[0] not in ("/metrics", "/"):
                    self.send_error(404)
                    return
                body = server.text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", CONTENT_TYPE)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="sgrud-metrics", daemon=True
        )
        self._thread.start()

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    @property
    def text(self) -> str:
        with self._lock:
            return self._text

    def update(self, text: str) -> None:
        with self._lock:
            self._text = text

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def __enter__(self) -> MetricsServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = ["CONTENT_TYPE", "MetricsServer", "metric_name", "render"]
