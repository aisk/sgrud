"""Command line interface.

sgrud                         list the Python processes sgrud can inspect
sgrud PID                     interactive terminal interface
sgrud NAME                    the same, for the one Python process whose command line has NAME
sgrud PID --web               the same interface served to a browser
sgrud run -- python app.py    spawn the target as a child, then inspect it
sgrud ps                      list the Python processes, --json for JSON
sgrud dump PID                one text snapshot
sgrud dump PID -n 0.5         keep printing snapshots every 0.5 s
sgrud dump PID --json         JSON lines instead of text
sgrud dump PID --minidump F   also write a Windows minidump for WinDbg or Visual Studio
sgrud profile PID -d 5        sample stacks for 5 s and print the hottest functions
sgrud profile PID -o out.html sample and write a flame graph (or .bin, .json, .pstats, ...)
sgrud probe PID               run a script inside the target for gc thresholds and type counts
sgrud diagnose PID            watch for 5 s and report what stands out
sgrud watch PID --when EXPR   capture evidence whenever a condition holds
sgrud replay FILE             replay recorded snapshots in the terminal interface
sgrud diff A [B]              compare two recorded snapshots
sgrud metrics PID             serve the target's figures to Prometheus
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import sys
import time
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any

from . import __name__ as _pkg
from .errors import ProcessExited, SgrudError
from .export import FORMATS
from .format import format_snapshot
from .monitor import Monitor
from .remote import MODES
from .watch import parse_condition

if TYPE_CHECKING:
    from .models import Snapshot
    from .sampler import Sampler


def _add_target(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "target",
        help="a pid, part of a Python process's command line, or `run -- CMD [ARGS...]` "
        "to spawn the target as a child",
    )


def _add_sections(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-stacks", action="store_true", help="skip stack traces")
    parser.add_argument("--no-tasks", action="store_true", help="skip asyncio tasks")
    parser.add_argument("--no-gc", action="store_true", help="skip GC statistics")
    parser.add_argument("--no-children", action="store_true", help="skip child processes")
    parser.add_argument(
        "--no-ipc", action="store_true", help="skip open descriptors, locks and shared memory"
    )
    parser.add_argument("--no-native", action="store_true", help="hide <native> marker frames")


COMMANDS = (
    "top",
    "ps",
    "dump",
    "profile",
    "probe",
    "diagnose",
    "watch",
    "replay",
    "diff",
    "metrics",
)


def _add_mode(parser: argparse.ArgumentParser, help: str, default: str = "cpu") -> None:
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=default,
        help=help + ": threads on a core (cpu), every thread (wall), "
        "the GIL holder (gil), threads handling an exception (exception) or asyncio tasks (async)",
    )


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(_pkg)
    except PackageNotFoundError:
        return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_pkg,
        description=__doc__.split("\n\n")[0],
        epilog="With no subcommand sgrud opens the interactive interface. "
        "With no arguments at all it lists the Python processes it can inspect.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    sub = parser.add_subparsers(
        dest="command", metavar="{ps,dump,profile,probe,diagnose,watch,replay,diff,metrics}"
    )

    # The default command. No help text keeps it out of the listing, since
    # `sgrud PID` is the documented spelling.
    top = sub.add_parser("top")
    _add_target(top)
    _add_sections(top)
    top.add_argument("-n", "--interval", type=float, default=1.0, help="refresh interval")
    top.add_argument(
        "--rate",
        type=float,
        default=100.0,
        help="background stack samples per second for the Hotspots tab, 0 to disable",
    )
    _add_mode(top, "initial hotspot mode, cycle with `m` in the TUI")
    top.add_argument(
        "--record",
        metavar="FILE.bin",
        help="also write every sample to a binary profile that "
        "`python -m profiling.sampling replay` can convert",
    )
    top.add_argument(
        "--web",
        action="store_true",
        help="serve the interface to a browser instead of the terminal (needs sgrud[web])",
    )
    top.add_argument("--host", default="127.0.0.1", help="address to serve on (default 127.0.0.1)")
    top.add_argument("--port", type=int, default=8000, help="port to serve on (default 8000)")
    top.add_argument("--no-token", action="store_true", help="serve --web without the access token")

    ps = sub.add_parser(
        "ps",
        help="list the Python processes sgrud can inspect",
        description="List the CPython processes on this machine with their user, uptime, "
        "memory, CPU and command line, and the access sgrud can expect: full, limited (OS "
        "figures only), another Python version, or unknown.",
    )
    ps.add_argument("--json", action="store_true", help="emit a JSON array")

    dump = sub.add_parser("dump", help="print snapshots as text or JSON")
    _add_target(dump)
    _add_sections(dump)
    dump.add_argument(
        "-n",
        "--interval",
        type=float,
        default=None,
        help="repeat every N seconds until the target exits",
    )
    dump.add_argument("-c", "--count", type=int, default=None, help="stop after N snapshots")
    dump.add_argument("--json", action="store_true", help="emit one JSON object per line")
    dump.add_argument("--max-frames", type=int, default=None, help="frames per thread to show")
    dump.add_argument(
        "--minidump",
        metavar="FILE.dmp",
        help="also write a minidump of the target for WinDbg or Visual Studio (Windows). The "
        "kernel clones the process and the dump is written from the clone",
    )
    dump.add_argument(
        "--full-memory",
        action="store_true",
        help="put every page in the minidump, not only private memory, stacks and modules",
    )

    profile = sub.add_parser("profile", help="sample stacks and print the hottest functions")
    _add_target(profile)
    profile.add_argument(
        "-d", "--duration", type=float, default=5.0, help="seconds to sample for (default 5)"
    )
    profile.add_argument("--rate", type=_positive, default=200.0, help="samples per second")
    profile.add_argument(
        "--sort", choices=("self", "total"), default="self", help="hotspot ordering"
    )
    _add_mode(profile, "what to count")
    profile.add_argument(
        "--lines",
        action="store_true",
        help="rank source lines instead of functions (with --json, add a `lines` list)",
    )
    profile.add_argument(
        "--folded",
        action="store_true",
        help="print collapsed stacks for flamegraph.pl or speedscope instead of a table",
    )
    profile.add_argument("--json", action="store_true", help="emit the hotspot table as JSON")
    profile.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="write the samples to PATH instead of printing a table. The extension picks "
        "the format: .html flame graph, .json Firefox Profiler, .pstats, .txt collapsed "
        "stacks, .jsonl, .bin binary for `python -m profiling.sampling replay`, "
        "a directory for a source heat map",
    )
    profile.add_argument(
        "--format", choices=tuple(FORMATS), help="output format when the extension does not say"
    )
    profile.add_argument(
        "--baseline",
        metavar="FILE.bin",
        help="an earlier .bin recording to compare against, making the flame graph differential",
    )
    profile.add_argument(
        "--opcodes",
        action="store_true",
        help="record the bytecode instruction of every frame (gecko, heatmap and binary use it)",
    )
    profile.add_argument("--no-native", action="store_true", help="hide <native> marker frames")

    probe = sub.add_parser(
        "probe",
        help="run a script inside the target for what memory alone cannot show",
        description="Have the target's main thread run a short script (sys.remote_exec) that "
        "reports the GC thresholds and counters, the allocator's block count, module and "
        "thread counts, optionally a histogram of tracked objects by type, and a tracemalloc "
        "snapshot when the target is tracing. This is the one sgrud command that touches the "
        "target, and it waits for the main thread to reach a safe point.",
    )
    _add_target(probe)
    probe.add_argument(
        "-t",
        "--types",
        type=int,
        default=None,
        metavar="N",
        help="also count tracked objects by type and show the N most common "
        "(walks every object the GC tracks; 100 with --diff unless given)",
    )
    probe.add_argument(
        "--allocations",
        type=int,
        default=10,
        metavar="N",
        help="tracemalloc lines to show when the target is tracing (default 10)",
    )
    probe.add_argument(
        "--tracemalloc",
        choices=("start", "stop"),
        help="start tracing allocations in the target, or stop it after reporting what it traced",
    )
    probe.add_argument(
        "--nframes",
        type=int,
        default=1,
        metavar="N",
        help="frames tracemalloc keeps per allocation when starting (default 1)",
    )
    probe.add_argument(
        "--diff",
        type=_positive,
        metavar="SECONDS",
        help="probe twice, SECONDS apart, and show how the type counts changed",
    )
    probe.add_argument(
        "--timeout", type=float, default=5.0, help="seconds to wait for the answer (default 5)"
    )
    probe.add_argument("--json", action="store_true", help="emit the result as JSON")

    diagnose = sub.add_parser(
        "diagnose",
        help="watch the target for a few seconds and report what stands out",
        description="Take a snapshot about once a second for the duration while sampling "
        "stacks in the background, then run the rules of sgrud.diagnose over them: a blocked "
        "asyncio event loop, stuck or deadlocked threads, GIL contention, GC time, memory "
        "limits and growth, CPU starvation, descriptor and pid limits. Findings are printed "
        "most severe first with the figures that triggered them.",
    )
    _add_target(diagnose)
    diagnose.add_argument(
        "-d", "--duration", type=float, default=5.0, help="seconds to watch for (default 5)"
    )
    diagnose.add_argument(
        "--rate",
        type=float,
        default=100.0,
        help="background stack samples per second in wall mode, 0 to disable (default 100)",
    )
    diagnose.add_argument("--json", action="store_true", help="emit the findings as JSON")

    watch = sub.add_parser(
        "watch",
        help="capture evidence whenever a condition holds",
        description="Take snapshots until the target exits and, whenever a --when condition "
        "holds, write the snapshot (JSON and text), the current findings and a flame graph "
        "into a timestamped directory under --out. Conditions are METRIC OP VALUE "
        "[for DURATION], e.g. 'rss > 2G', 'cpu > 90 for 10s', 'gc_share > 20%', "
        "'finding = event-loop-blocked', 'finding >= warning'. Several are OR-ed.",
    )
    _add_target(watch)
    watch.add_argument(
        "--when",
        dest="conditions",
        action="append",
        type=_condition(parse_condition),
        required=True,
        metavar="EXPR",
        help="a condition to watch for, repeat for more",
    )
    watch.add_argument(
        "-n", "--interval", type=_positive, default=1.0, help="seconds between snapshots"
    )
    watch.add_argument(
        "--out",
        default="sgrud-captures",
        metavar="DIR",
        help="directory for the captures (default ./sgrud-captures)",
    )
    watch.add_argument(
        "--profile",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="seconds to sample a flame graph for on each capture, 0 to skip (default 5)",
    )
    watch.add_argument(
        "--rate", type=_positive, default=100.0, help="profile samples per second (default 100)"
    )
    _add_mode(watch, "what the captured profile counts")
    watch.add_argument(
        "--cooldown",
        type=float,
        default=60.0,
        metavar="SECONDS",
        help="seconds before the same condition is captured again (default 60)",
    )
    watch.add_argument(
        "--max-captures", type=int, default=None, metavar="N", help="stop after N captures"
    )
    watch.add_argument("--once", action="store_true", help="stop after the first capture")

    replay = sub.add_parser(
        "replay",
        help="replay recorded snapshots in the terminal interface",
        description="Open the terminal interface on snapshots recorded earlier, as "
        "`sgrud dump -n N --json > FILE` writes them, instead of a live target.",
    )
    replay.add_argument("file", metavar="FILE", help="the recording")
    replay.add_argument(
        "--speed", type=_positive, default=1.0, help="playback speed, 2 for twice as fast"
    )

    diff = sub.add_parser(
        "diff",
        help="compare two recorded snapshots",
        description="Show what changed between two snapshots: memory, threads that came and "
        "went, asyncio tasks by coroutine, GC, handles or descriptors by kind, children. "
        "With one recording the first and last snapshots are compared, with two the last "
        "snapshot of each. Recordings are what `sgrud dump --json` writes, a snapshot saved "
        "with `d` in the interface, or a `sgrud watch` capture's snapshot.json.",
    )
    diff.add_argument("before", metavar="A", help="a recording")
    diff.add_argument("after", metavar="B", nargs="?", help="a second recording")
    diff.add_argument("--json", action="store_true", help="emit the changes as JSON")

    metrics = sub.add_parser(
        "metrics",
        help="serve the target's figures to Prometheus",
        description="Take a snapshot every interval and serve its figures, named "
        "sgrud_<metric> after the `watch` metrics, and the current diagnose findings at "
        "http://HOST:PORT/metrics in the Prometheus text format, until the target exits.",
    )
    _add_target(metrics)
    metrics.add_argument(
        "--host", default="127.0.0.1", help="address to serve on (default 127.0.0.1)"
    )
    metrics.add_argument("--port", type=int, default=9464, help="port to serve on (default 9464)")
    metrics.add_argument(
        "-n",
        "--interval",
        type=_positive,
        default=5.0,
        help="seconds between snapshots (default 5)",
    )
    metrics.add_argument(
        "--once", action="store_true", help="print one exposition to stdout instead of serving"
    )
    return parser


def _positive(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None
    if not value > 0:
        raise argparse.ArgumentTypeError(f"must be positive, got {text}")
    return value


def _condition(parse):
    """Wrap a condition parser so argparse reports its error as a usage error."""

    def convert(text: str):
        try:
            return parse(text)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from None

    convert.__name__ = "condition"
    return convert


def _stderr_fd() -> Any:
    """What to give a spawned child as its stdout so it ends up on sgrud's stderr."""
    try:
        return sys.stderr.fileno()
    except AttributeError, OSError, ValueError:
        return 2


def resolve_target(target: str) -> str:
    """``target`` as a pid string, looking a name up among the Python processes.

    A pid or ``run`` comes back unchanged. Anything else is matched,
    ignoring case, against the command lines of the Python processes
    :func:`sgrud.discover.find_pythons` lists. Raises
    :class:`~sgrud.discover.AmbiguousTarget` when several match and
    SgrudError when none does.
    """
    if target == "run" or target.isdigit():
        return target
    from .discover import resolve_target as lookup

    return str(lookup(target))


def open_monitor(
    target: str, command: Sequence[str], *, spawn: dict[str, Any] | None = None, **options
) -> Monitor:
    """Attach to ``target`` (a pid or a name) or, for ``run``, spawn ``command``.

    ``spawn`` holds the extra :meth:`Monitor.spawn` arguments for ``run``,
    where the child's output goes. The other ``options`` go to both.
    """
    if target == "run":
        if not command:
            raise SgrudError("`run` needs a command after `--`")
        return Monitor.spawn(list(command), **(spawn or {}), **options)
    if command:
        raise SgrudError("a command after `--` only makes sense with `run`")
    return Monitor.attach(int(resolve_target(target)), **options)


def _child_to_stderr() -> dict[str, Any]:
    """Spawn options for the commands whose stdout must stay clean (JSON, collapsed
    stacks): the output of a child started with ``run`` goes to sgrud's stderr.
    """
    return {"stdout": _stderr_fd()}


def _exit_note(monitor: Monitor) -> str | None:
    """A line about a child sgrud started that exited on its own, None otherwise."""
    code = monitor.returncode
    if code is None:
        return None
    return f"the target started with `run` exited with code {code}"


def _limited_banner(monitor: Monitor) -> None:
    if monitor.limited is not None:
        print(
            f"sgrud: limited mode, only OS process statistics are available. {monitor.limited}",
            file=sys.stderr,
        )


def _json(value: Any) -> str:
    """Strict JSON: NaN and infinity raise instead of producing what parsers reject."""
    return json.dumps(value, default=str, allow_nan=False)


def _width() -> int | None:
    """The terminal's width to fit a table to, None (no limit) when stdout is not a terminal."""
    return shutil.get_terminal_size().columns if sys.stdout.isatty() else None


def _ps(args: argparse.Namespace) -> int:
    from .discover import find_pythons, format_processes

    processes = find_pythons()
    if args.json:
        print(_json([dataclasses.asdict(p) for p in processes]))
    else:
        print(format_processes(processes, width=_width()))
    return 0


def _dump(args: argparse.Namespace) -> int:
    if args.minidump and sys.platform != "win32":
        print("sgrud: --minidump is only available on Windows", file=sys.stderr)
        return 1
    if args.full_memory and not args.minidump:
        print("sgrud: --full-memory goes with --minidump", file=sys.stderr)
        return 1
    sections = dict(
        stacks=not args.no_stacks,
        tasks=not args.no_tasks,
        gc=not args.no_gc,
        children=not args.no_children,
        ipc=not args.no_ipc,
    )
    try:
        monitor = open_monitor(
            args.target,
            args.command_argv,
            spawn=_child_to_stderr(),
            native_frames=not args.no_native,
        )
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    produced = 0
    _limited_banner(monitor)
    try:
        with monitor:
            if args.minidump:
                from .winapi import write_minidump

                try:
                    size = write_minidump(monitor.pid, args.minidump, full_memory=args.full_memory)
                except OSError as e:
                    print(f"sgrud: cannot write the minidump: {e}", file=sys.stderr)
                    return 1
                print(
                    f"sgrud: minidump of pid {monitor.pid} written to {args.minidump}, "
                    f"{size:,} bytes",
                    file=sys.stderr,
                )
            if args.interval is None:
                # A second sample a moment later gives meaningful CPU, page
                # fault and GC rates.
                monitor.snapshot(
                    stacks=False,
                    tasks=False,
                    gc=sections["gc"],
                    children=sections["children"],
                    ipc=False,
                )
                time.sleep(0.1)
                snaps: Iterator[Snapshot] = iter([monitor.snapshot(**sections)])
            else:
                snaps = monitor.stream(args.interval, **sections)
            for snap in snaps:
                if args.json:
                    print(_json(snap.to_dict()), flush=True)
                else:
                    if produced:
                        print()
                    print(
                        format_snapshot(
                            snap,
                            frames=sections["stacks"],
                            tasks=sections["tasks"],
                            gc=sections["gc"],
                            children=sections["children"],
                            ipc=sections["ipc"],
                            max_frames=args.max_frames,
                        ),
                        flush=True,
                    )
                produced += 1
                if args.count is not None and produced >= args.count:
                    break
    except SgrudError as e:
        print(f"sgrud: {_exit_note(monitor) or e}", file=sys.stderr)
        return 1 if not produced else 0
    except KeyboardInterrupt:
        pass
    return 0


def _profile(args: argparse.Namespace) -> int:
    from .export import Recorder, check_output
    from .sampler import Sampler

    try:
        if args.output:
            # Check the arguments before attaching, but create the file (the
            # binary format truncates it at once) only once there is
            # something to write, so a failed attach keeps an old recording.
            check_output(args.output, args.format, mode=args.mode, baseline=args.baseline)
        monitor = open_monitor(
            args.target,
            args.command_argv,
            spawn=_child_to_stderr(),
            native_frames=not args.no_native,
            opcodes=args.opcodes,
        )
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    with monitor:
        if monitor.limited is not None:
            print(
                f"sgrud: profiling needs access to the target's memory. {monitor.limited}",
                file=sys.stderr,
            )
            return 1
        recorders = []
        if args.output:
            try:
                recorders.append(
                    Recorder(
                        args.output,
                        args.format,
                        interval=1 / args.rate,
                        mode=args.mode,
                        baseline=args.baseline,
                        opcodes=args.opcodes,
                    )
                )
            except (SgrudError, OSError) as e:
                print(f"sgrud: {e}", file=sys.stderr)
                return 1
        sampler = Sampler(monitor, rate=args.rate, mode=args.mode, recorders=recorders)
        try:
            with sampler:
                deadline = time.monotonic() + args.duration
                while time.monotonic() < deadline and sampler.exited is None:
                    time.sleep(0.05)
        except KeyboardInterrupt:
            pass
        finally:
            sampler.close()
        if not recorders:
            return _print_hotspots(monitor, sampler, args)
        for recorder in recorders:
            print(f"{recorder.format} written to {recorder.path}, {recorder.samples} samples")
        _print_footer(monitor, sampler)
        return 0


def _print_footer(monitor: Monitor, sampler: Sampler, *, stats: bool = True) -> None:
    """Failed samples and read counters on stdout, an exited target on stderr.

    ``stats`` is off for machine readable output, which stdout then
    belongs to entirely.
    """
    from .format import format_read_stats

    if stats:
        if sampler.errors:
            print(f"({sampler.errors} samples failed, last: {sampler.last_error})")
        text = format_read_stats(monitor.read_stats(sampler.mode))
        if text:
            print(text)
    if sampler.exited is not None:
        note = _exit_note(monitor)
        text = f"{note}, the profile covers its run up to then" if note else str(sampler.exited)
        print(f"sgrud: {text}", file=sys.stderr)


def _print_hotspots(monitor: Monitor, sampler: Sampler, args: argparse.Namespace) -> int:
    from .format import format_hotspots, format_line_hotspots

    hot = sampler.hotspots
    if args.folded:
        try:
            names = {t.tid: t.name for t in monitor.snapshot(tasks=False, gc=False).threads}
        except SgrudError:
            names = {}
        for line in hot.folded(names=names):
            print(line)
    elif args.json:
        out: dict[str, Any] = {
            "samples": hot.samples,
            "rate": hot.rate(),
            "mode": sampler.mode,
            "errors": sampler.errors,
            "rows": [dataclasses.asdict(r) for r in hot.rows(sort=args.sort)],
        }
        if args.lines:
            out["lines"] = [dataclasses.asdict(r) for r in hot.line_rows()]
        print(_json(out))
    elif args.lines:
        print(
            format_line_hotspots(
                hot.line_rows(), samples=hot.samples, rate=hot.rate(), mode=sampler.mode
            )
        )
    else:
        print(
            format_hotspots(
                hot.rows(sort=args.sort), samples=hot.samples, rate=hot.rate(), mode=sampler.mode
            )
        )
    _print_footer(monitor, sampler, stats=not (args.folded or args.json))
    return 0


def _probe(args: argparse.Namespace) -> int:
    from .format import format_probe, format_type_diff
    from .probe import diff_types

    types = args.types if args.types is not None else (100 if args.diff else 0)
    if args.diff and types <= 0:
        print("sgrud: --diff needs a type histogram, give -t a positive N", file=sys.stderr)
        return 1
    if args.nframes < 1:
        print("sgrud: --nframes must be at least 1", file=sys.stderr)
        return 1
    monitor: Monitor | None = None
    try:
        monitor = open_monitor(args.target, args.command_argv, spawn=_child_to_stderr())
        with monitor:
            if monitor.limited is not None:
                print(
                    f"sgrud: probing needs access to the target's memory. {monitor.limited}",
                    file=sys.stderr,
                )
                return 1
            result = monitor.probe(
                types=types,
                allocations=args.allocations,
                timeout=args.timeout,
                tracemalloc=args.tracemalloc,
                nframes=args.nframes,
            )
            after = None
            if args.diff:
                time.sleep(args.diff)
                after = monitor.probe(
                    types=types, allocations=args.allocations, timeout=args.timeout
                )
    except ProcessExited as e:
        note = _exit_note(monitor) if monitor is not None else None
        print(f"sgrud: {note or e}", file=sys.stderr)
        return 1
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    if after is not None:
        growth = diff_types(result, after)
        if args.json:
            print(
                _json(
                    {
                        "interval": args.diff,
                        "before": result.to_dict(),
                        "after": after.to_dict(),
                        "growth": [dict(dataclasses.asdict(g), delta=g.delta) for g in growth],
                    }
                )
            )
        else:
            print(
                f"type counts of pid {after.pid}, {after.tracked - result.tracked:+,} tracked "
                f"objects over {args.diff:g}s:"
            )
            print(format_type_diff(growth))
        return 0
    if args.json:
        print(_json(result.to_dict()))
    else:
        print(format_probe(result))
    return 0


def collect(
    monitor: Monitor, duration: float, *, interval: float = 1.0, rate: float = 100.0
) -> tuple[list[Snapshot], Any, str | None]:
    """Snapshots about every ``interval`` seconds for ``duration``, with a background sampler.

    Returns the snapshots, the sampler's hotspots (None without one) and
    why collection ended early (the target exited, Ctrl-C), None when it
    ran its course.
    """
    from .sampler import Sampler

    sampler = None
    if rate > 0 and monitor.limited is None:
        sampler = Sampler(monitor, rate=rate, mode="wall").start()
    snaps: list[Snapshot] = []
    stopped: str | None = None
    deadline = time.monotonic() + max(duration, 0.0)
    try:
        while True:
            started = time.monotonic()
            snaps.append(monitor.snapshot())
            if started >= deadline:
                break
            time.sleep(max(min(interval, deadline - time.monotonic()), 0.0))
    except ProcessExited as e:
        stopped = _exit_note(monitor) or str(e)
    except KeyboardInterrupt:
        stopped = "interrupted"
    finally:
        if sampler is not None:
            sampler.stop()
    return snaps, sampler.hotspots if sampler is not None else None, stopped


def _diagnose(args: argparse.Namespace) -> int:
    from .diagnose import diagnose, format_findings

    try:
        monitor = open_monitor(
            args.target, args.command_argv, spawn=_child_to_stderr(), native_frames=False
        )
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    with monitor:
        _limited_banner(monitor)
        if not args.json:
            print(
                f"sgrud: watching pid {monitor.pid} for {args.duration:g}s ...",
                file=sys.stderr,
                flush=True,
            )
        snaps, hotspots, stopped = collect(monitor, args.duration, rate=args.rate)
    if not snaps:
        print(f"sgrud: {stopped or 'no snapshot was taken'}", file=sys.stderr)
        return 1
    findings = diagnose(snaps, hotspots=hotspots)
    span = snaps[-1].timestamp - snaps[0].timestamp
    samples = hotspots.samples if hotspots is not None else 0
    if stopped:
        print(f"sgrud: {stopped}, findings cover the {span:.1f}s before", file=sys.stderr)
    if args.json:
        print(
            _json(
                {
                    "pid": monitor.pid,
                    "duration": span,
                    "snapshots": len(snaps),
                    "samples": samples,
                    "findings": [dataclasses.asdict(f) for f in findings],
                }
            )
        )
        return 0
    head = f"pid {monitor.pid}: {len(snaps)} snapshots over {span:.1f}s"
    if samples:
        head += f", {samples} stack samples"
    print(head)
    if findings:
        print(format_findings(findings))
    else:
        print("nothing found: no rule fired")
    return 0


def _watch(args: argparse.Namespace) -> int:
    from .watch import CaptureWriter, run_watch

    # Checked up front, so a directory that cannot be written fails now and
    # not at the first capture, possibly hours in. It is only made then.
    existing = os.path.abspath(args.out)
    while not os.path.exists(existing) and os.path.dirname(existing) != existing:
        existing = os.path.dirname(existing)
    if not os.path.isdir(existing) or not os.access(existing, os.W_OK):
        print(
            f"sgrud: cannot write captures to {args.out!r}: {existing!r} is not a writable "
            "directory",
            file=sys.stderr,
        )
        return 1
    try:
        monitor = open_monitor(args.target, args.command_argv, spawn=_child_to_stderr())
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    writer = CaptureWriter(
        args.out,
        monitor,
        profile=args.profile,
        rate=args.rate,
        mode=args.mode,
        log=lambda line: print(line, file=sys.stderr, flush=True),
    )
    with monitor:
        _limited_banner(monitor)
        conditions = " or ".join(c.text for c in args.conditions)
        print(f"sgrud: watching pid {monitor.pid} for {conditions}", file=sys.stderr, flush=True)

        def snapshots() -> Iterator[Snapshot]:
            try:
                yield from monitor.stream(args.interval)
            except ProcessExited as e:
                print(f"sgrud: {_exit_note(monitor) or e}", file=sys.stderr)

        try:
            count = run_watch(
                snapshots(),
                args.conditions,
                writer,
                cooldown=args.cooldown,
                max_captures=args.max_captures,
                once=args.once,
            )
        except KeyboardInterrupt:
            count = len(writer.written)
        except OSError as e:
            print(f"sgrud: cannot write a capture: {e}", file=sys.stderr)
            return 1
    print(f"sgrud: {count} capture{'s' if count != 1 else ''} in {args.out}", file=sys.stderr)
    return 0


def _replay(args: argparse.Namespace) -> int:
    import importlib

    # Looked up at run time: the terminal interface is imported only when
    # needed, like for the other commands, and older builds lack replay.
    run_replay = getattr(importlib.import_module(f"{_pkg}.tui"), "run_replay", None)
    if run_replay is None:
        print("sgrud: replay is not available in this version", file=sys.stderr)
        return 1
    return run_replay(args.file, speed=args.speed)


def _diff(args: argparse.Namespace) -> int:
    from .diff import diff_snapshots, format_diff
    from .recording import load_recording

    first = load_recording(args.before)
    if args.after is None:
        if len(first.snapshots) < 2:
            print(
                f"sgrud: {args.before} holds one snapshot, give a second recording to compare",
                file=sys.stderr,
            )
            return 1
        before, after = first.snapshots[0], first.snapshots[-1]
    else:
        before, after = first.snapshots[-1], load_recording(args.after).snapshots[-1]
    changes = diff_snapshots(before, after)
    if args.json:
        print(
            _json(
                {
                    "before": {"pid": before.process.pid, "timestamp": before.timestamp},
                    "after": {"pid": after.process.pid, "timestamp": after.timestamp},
                    "changes": [dataclasses.asdict(c) for c in changes],
                }
            )
        )
    else:
        print(format_diff(before, after, changes))
    return 0


def _metrics(args: argparse.Namespace) -> int:
    from collections import deque

    from .diagnose import diagnose
    from .metrics import MetricsServer, render
    from .watch import WINDOW

    try:
        monitor = open_monitor(args.target, args.command_argv, spawn=_child_to_stderr())
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    with monitor:
        _limited_banner(monitor)
        if args.once:
            monitor.snapshot(stacks=False, tasks=False, children=False, ipc=False)
            time.sleep(0.1)
            snap = monitor.snapshot()
            print(render(snap, diagnose([snap])), end="")
            return 0
        try:
            server = MetricsServer(args.host, args.port)
        except OSError as e:
            print(f"sgrud: cannot serve on {args.host}:{args.port}: {e}", file=sys.stderr)
            return 1
        host, port = server.address
        print(
            f"sgrud: serving pid {monitor.pid} at http://{host}:{port}/metrics",
            file=sys.stderr,
            flush=True,
        )
        recent: deque[Snapshot] = deque(maxlen=WINDOW)
        try:
            for snap in monitor.stream(args.interval):
                recent.append(snap)
                server.update(render(snap, diagnose(recent)))
        except ProcessExited as e:
            print(f"sgrud: {_exit_note(monitor) or e}", file=sys.stderr)
        except KeyboardInterrupt:
            pass
        finally:
            server.close()
    return 0


def _top(args: argparse.Namespace) -> int:
    from .export import check_output
    from .tui import run_tui

    if args.record and (args.mode == "async" or args.rate <= 0 or args.web):
        print(
            "sgrud: --record needs a positive sample rate, a thread sampling mode, "
            "and the terminal interface",
            file=sys.stderr,
        )
        return 1
    if args.record:
        # As profile -o does: refuse before attaching, and before the
        # interface takes over the terminal.
        check_output(args.record, "binary", mode=args.mode)
    command = args.command_argv
    spawn: dict[str, Any] = {"capture_output": True}
    if args.web:
        try:
            from . import web
        except ImportError:
            print(
                "sgrud: --web needs textual-serve, install it with `pip install sgrud[web]`",
                file=sys.stderr,
            )
            return 1
        if args.target == "run":
            command = web.allow_ptrace(command)
        # The server owns the child for the whole run and has no screen of
        # its own to hold, so the child keeps the server's terminal.
        spawn = {}
    try:
        monitor = open_monitor(args.target, command, spawn=spawn, native_frames=not args.no_native)
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    if args.web:
        return web.serve(monitor, args)
    return run_tui(
        monitor,
        interval=args.interval,
        stacks=not args.no_stacks,
        tasks=not args.no_tasks,
        gc=not args.no_gc,
        children=not args.no_children,
        ipc=not args.no_ipc,
        sample_rate=args.rate,
        sample_mode=args.mode,
        record=args.record,
    )


HANDLERS = {
    "top": _top,
    "ps": _ps,
    "dump": _dump,
    "profile": _profile,
    "probe": _probe,
    "diagnose": _diagnose,
    "watch": _watch,
    "replay": _replay,
    "diff": _diff,
    "metrics": _metrics,
}


def _no_arguments() -> int:
    """``sgrud`` alone outside a terminal: the processes there are, then how to inspect one."""
    from .discover import find_pythons, format_processes

    print(format_processes(find_pythons(), width=_width()))
    print()
    print(
        "Inspect one with `sgrud PID` or `sgrud NAME`, start one with "
        "`sgrud run -- python app.py`.\nMore commands: `sgrud --help`."
    )
    return 0


def _interactive() -> bool:
    """Whether a picker can take over the terminal: both ends are one."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _pick(pattern: str = "") -> str | None:
    from .tui.picker import pick_process

    pid = pick_process(pattern)
    return None if pid is None else str(pid)


def main(argv: Sequence[str] | None = None) -> int:
    from .discover import AmbiguousTarget, format_processes

    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        if not _interactive():
            return _no_arguments()
        # In a terminal, pick a process and open the interface on it.
        picked = _pick()
        if picked is None:
            return 0
        argv = [picked]
    command_argv: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, command_argv = argv[:cut], argv[cut + 1 :]
    if argv and argv[0] not in {*COMMANDS, "-h", "--help", "--version"}:
        argv.insert(0, "top")
    args = build_parser().parse_args(argv)
    args.command_argv = command_argv
    handler = HANDLERS.get(args.command)
    if handler is None:
        build_parser().print_help()
        return 2
    try:
        if hasattr(args, "target"):
            # Resolved once here, so each command attaches to a pid.
            try:
                args.target = resolve_target(args.target)
            except AmbiguousTarget as e:
                if not _interactive():
                    raise
                picked = _pick(e.pattern)
                if picked is None:
                    return 0
                args.target = picked
        return handler(args)
    except AmbiguousTarget as e:
        print(f"sgrud: {e}:", file=sys.stderr)
        print(format_processes(e.candidates, brief=True, width=None), file=sys.stderr)
        return 2
    except SgrudError as e:
        print(f"sgrud: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # Ctrl-C while attaching, say. A spawned child is killed on the way.
        return 130


if __name__ == "__main__":
    sys.exit(main())
