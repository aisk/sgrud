# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `sgrud` without arguments opens a process picker in a terminal: the Python processes,
  refreshed every two seconds and filtered with `/`; Enter opens the interface on one. A name
  that matches several processes opens the picker narrowed to them.
- On Windows, threads carry the scheduler state (`running`, `ready`, `waiting`), the kernel's
  wait reason (`UserRequest`, `DelayExecution`, `WrQueue`, ...) as `Thread.wait_reason` and their
  context switches as `Thread.timeslices`, so wall mode marks threads on a CPU and the stuck
  thread rule can tell a thread that never ran.
- On Windows, waiting threads are followed with Wait Chain Traversal (`Thread.wait_chain`): what
  a thread waits for and who owns it, across processes. A new `wait-deadlock` finding reports a
  chain that loops back on itself, and a wait on a mutex or critical section corroborates
  `possible-deadlock`.
- On Windows, the job object the process runs in (`Process.job`: memory limits and usage, CPU
  rate cap, process count), the system's commit charge (`Process.commit`) and the priority
  class, efficiency mode, memory and I/O priority (`Process.priority`). The `memory-limit` finding
  and the `memory_percent` watch metric cover job limits, and new `commit-limit` and
  `efficiency-mode` findings and a `commit_percent` metric were added. `cpu-throttled` fires when
  threads wait for a job's CPU rate control.
- On Windows, handles counted by object type (`IPC.handle_types`) and named file mappings,
  `multiprocessing.shared_memory` segments among them, listed as shared memory.
- A `handle-growth` finding for descriptors or handles that rise in every snapshot, naming the
  handle types that grew on Windows.
- `sgrud dump --minidump FILE` writes a minidump for WinDbg or Visual Studio on Windows, from a
  clone of the process so the target pauses only for the clone, with `--full-memory` for every
  page.
- `sgrud diff` and `sgrud.diff_snapshots()` compare two recorded snapshots.
- `sgrud metrics` serves the watch metrics and the current findings in the Prometheus text format.
- On macOS, threads have names, CPU times and run state when sgrud runs as root, read through the
  target's Mach task port.

### Changed

- `load_recording`, `Recording` and `snapshot_json` live in `sgrud.recording`; `sgrud.tui` no
  longer re-exports the first two and `sgrud.watch` no longer has the last.
- `sgrud.osproc` is a package with one backend per platform (`sgrud.osproc.linux`, `.windows`,
  `.macos`); `ProcessStats.backend` holds this platform's. `sgrud.macproc` is now
  `sgrud.osproc.macos`, and the Linux parsers moved to `sgrud.osproc.linux`.
- The watch metrics registry (`Metric`, `METRICS`) moved from `sgrud.watch` to `sgrud.figures`.
- The Windows wait reason is `Thread.wait_reason` instead of `Thread.syscall`, which is Linux's
  system call alone; `Thread.kernel_wait` gives whichever the platform has. The threads table's
  `syscall` column is now `kernel`.
- `format_snapshot(frames=...)` is `format_snapshot(stacks=...)`, so `Sections.flags()` fits both
  it and `Monitor.snapshot`.
- The executable name is taken from Windows and POSIX paths alike everywhere, so a recording made
  on Windows shows `python.exe` rather than its whole path on Linux.

## [0.3.0] - 2026-12-13

### Changed

- The sampling mode now defaults to `cpu`.
- `Memory.hwm` is renamed to `Memory.peak_rss`, and the profiling classes are exported from the
  `sgrud` package.
- Closing a monitor of a target started with `run` (or `Monitor.spawn`) sends it SIGTERM and kills
  it only if it is still running 3 seconds later, so it can clean up. `Monitor.close()` takes
  `kill_child` and `grace`.
- `GCCollection.duration` and `GCCollection.age` are `None` instead of NaN when unknown, so
  snapshots serialize to strict JSON.
- The GC rates passed to `build_gc` are keyed by `(interpreter_id, generation)`, since every
  interpreter has a collector of its own.
- Type names in probe histograms are qualified by their module (`collections.OrderedDict`);
  builtins keep their bare names.
- The terminal interface starts a `run` target with its output captured instead of letting it
  write over the screen. The other commands pass the child's stdout to sgrud's stderr, so JSON
  and collapsed stack output stays clean.
- `sgrud` with no arguments lists the Python processes it can inspect instead of printing the help.
- Every error that reaches the command line is a one-line `sgrud: ...` message with exit status 1,
  and the exit status of each command is documented.
- On Linux the memory details from `smaps_rollup` and `maps` are read at most once a second, and
  less often for a large target, since reading them holds the target's memory map lock.

### Added

- `sgrud diagnose`, which watches the target for a few seconds and reports a blocked asyncio
  event loop, stuck or deadlocked threads, GIL contention, GC time, uncollectable objects, memory
  near its limits, OOM kills, swap, RSS growth, CPU throttling, wait and pressure, descriptor and
  pid limits and a stopped or zombie process, each with the figures that made it fire. The rules
  are available as `sgrud.diagnose.diagnose()`.
- `sgrud watch --when EXPR`, which captures the snapshot, the findings and a flame graph whenever
  a condition such as `rss > 2G`, `cpu > 90 for 10s` or `finding >= warning` holds, with
  `--cooldown`, `--max-captures` and `--once`. The loop is available as `sgrud.run_watch()`.
- `sgrud ps` and `sgrud.find_pythons()`, which list the Python processes on the machine with the
  access sgrud can expect, and targets given by part of their command line instead of a pid.
- `sgrud replay FILE` opens the terminal interface on recorded snapshots.
- `sgrud profile --lines` and `Hotspots.line_rows()`: hotspots per source line.
- `sgrud probe --tracemalloc start|stop --nframes N` starts and stops tracing in the target, and
  `sgrud probe --diff SECONDS` shows which types grew between two probes (`sgrud.diff_types()`).
- `sgrud --version`, and `--no-token` to serve `--web` without the access token.
- `Monitor.spawn()` takes `capture_output`, `stdin`, `stdout` and `stderr`, with
  `Monitor.output_lines()` and `Monitor.returncode` for the child's output and exit status.
- I/O counters and rates, context switches, the time threads spend waiting for a CPU, and the
  cgroup's CPU, memory and I/O pressure (`Process.io`, `Process.ctx_switches`,
  `Process.sched_wait_percent`, `Thread.sched_wait_percent`, `Cgroup.cpu_pressure`, ...).
- The GC of sub-interpreters, with `GCGeneration.interpreter_id` and
  `Snapshot.gc_generations()`.
- `Hotspots(max_stacks=...)` bounds the distinct stacks a long cumulative session keeps.
- The cgroup's CPU quota, throttling, OOM kills and pid limit are shown on Linux.
- Hotspots can be viewed over rolling time windows, and the TUI can switch to a child process.
- Package metadata: project URLs, keywords and trove classifiers.
- A `py.typed` marker, so type checkers use the package's inline annotations.

#### Terminal interface

- Tables and the task tree keep the cursor, the scroll position and collapsed tasks across
  refreshes.
- Snapshots are taken in a background thread, so a slow one no longer stalls the interface.
- A Findings tab that runs the diagnose rules on every refresh, and an Output tab with the output
  of a target started through `sgrud run`.
- `?` lists the keys, `/` filters rows, `s` sorts the threads, `l` shows hotspots by source line,
  `d` saves the snapshot, `t` starts or stops tracemalloc in the target.
- The Process tab shows I/O, context switches, CPU wait and pressure, the Threads tab the CPU wait
  per thread, and the GC tab sub-interpreters and type growth between probes.
- `sgrud replay FILE` opens the interface on recorded snapshots.
- A command line or name containing `[` no longer crashes the interface.

### Security

- `--web` refuses requests whose `Origin` header does not match the host they were sent to, and
  websocket upgrades without an `Origin` header, so other web pages can no longer drive the
  interface.
- `--web` requires a random per-run access token, printed as part of the page URL and kept in a
  cookie afterwards, which also stops DNS rebinding attacks.
- Probes are run more defensively in the target.

### Fixed

- `sgrud --version` no longer fails asking for a target.
- `sgrud PID --record` checks the output directory before attaching instead of failing with a
  traceback.
- `dump --json` and the other JSON output is strict JSON, never `NaN` or `Infinity`.
- Async hotspot aggregation and the lifecycle of `--record` files.
- Failures in profiling, spawning with `run`, probe cleanup, the sampler and switching between
  processes.
- A child's Python flag is rechecked after it execs a new program.
- The refresh tick that lands during Textual's shutdown is skipped.

## [0.2.0] - 2026-09-08

First tagged release.

### Added

- Attach to a running CPython 3.15 process and show its memory, CPU, threads and their status,
  asyncio tasks, stacks and GC, read from outside the target's memory.
- A Textual TUI, opened by default, with a flame graph tab and folded stack export.
- Hotspot profiling with `wall`, `gil`, `cpu`, `exception` and `async` sampling modes, as the
  `profile` subcommand, with export to Tachyon formats.
- A limited mode for targets that cannot be read with ptrace.
- GC rates, history and a memory breakdown.
- The target's child processes, open descriptors, sockets, locks and the system call each thread
  waits in.
- `sgrud probe`, which runs a short script inside the target with `sys.remote_exec`.
- `--web`, which serves the TUI to a browser through textual-serve.
- macOS and Windows support through psutil, including attaching through launcher processes.
- A demo target with something on every tab.

### Fixed

- Stack reads torn by the target moving its frames are retried.
- The main thread is listed first in snapshots.
- The IPC section works on macOS and Windows.

[Unreleased]: https://github.com/aisk/sgrud/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/aisk/sgrud/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/aisk/sgrud/releases/tag/v0.2.0
