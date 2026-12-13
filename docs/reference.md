# sgrud reference

Everything the [README](../README.md) leaves out: each command and its options, the diagnose rules and watch conditions, the sampling modes and output formats, the TUI, the library, what each platform reports and how to get the permissions.

## Commands

Every command except `ps`, `replay` and `diff` takes a target, which is one of:

- a pid;
- a name: any other word is matched, ignoring case, against the command lines of the Python processes `sgrud ps` lists. Exactly one match is attached to; several open the process picker narrowed to them when sgrud runs in a terminal, and otherwise print the candidates and exit with status 2; none is an error. A name that is also a command (`watch`, say) needs the hidden default command spelled out: `sgrud top watch`;
- `run -- CMD [ARGS...]`, which starts the command as a child and inspects that. Options go before `run --`, since everything after `--` is passed to the target untouched.

`sgrud` with no arguments at all opens a process picker in the terminal: the Python processes, refreshed every two seconds, with `/` to filter by command line, Enter to open the interface on the highlighted one and `q` or Esc to quit. With its input or output not a terminal it lists the processes instead, as `sgrud ps` does, followed by a hint on what to do next. `sgrud --version` prints the version.

### Exit status

| Status | Meaning |
| --- | --- |
| 0 | the command did its job. For `dump` that means at least one snapshot was printed, for `profile` that the samples were reported or written, for `diagnose` that the findings were printed, whether or not there were any, for `watch` that it ended normally: the target exited, `--once` or `--max-captures` was reached, or Ctrl-C |
| 1 | sgrud could not do its job: the target could not be found or attached to, an output path is not writable, the target refused the probe, or an error cut the command short. The message is one line on stderr starting with `sgrud:` |
| 2 | a usage error, or a name that matches several processes outside a terminal (the candidates are listed on stderr) |
| 130 | Ctrl-C while attaching |

The status never passes on the target's own exit code. When a target started with `run` exits on its own before sgrud is done, sgrud says so on stderr (`the target started with run exited with code 3`) and reports what it collected up to then, with status 0 when that was something.

### Where a `run` target's output goes

The terminal interface starts the child with its stdin on the null device and its stdout and stderr captured, so the child cannot draw over the interface; the interface shows the captured output itself. Every other command passes the child's stdout to sgrud's stderr, so `--json` and `--folded` output on stdout stays clean, and leaves the child's stderr alone. With `--web` the server owns the child for the whole run and it keeps the server's terminal, where its output appears among the server's log lines.

### The interface

```
sgrud PID                           interactive terminal interface
sgrud myapp                         the same for the one Python process whose command line has "myapp"
sgrud run -- python app.py          start the target as a child and inspect it
sgrud PID --web                     the same interface served to a browser
sgrud PID --record out.bin          the interface, recording every sample it takes
```

| Option | Meaning |
| --- | --- |
| `-n`, `--interval N` | refresh interval in seconds (default 1) |
| `--rate N` | background stack samples per second for Hotspots and Flame (default 100), 0 to disable |
| `--mode MODE` | initial sampling mode, cycle with `m` in the TUI |
| `--record FILE.bin` | also write every sample to a binary profile that `python -m profiling.sampling replay` can convert. The directory is checked before attaching |
| `--web` | serve the interface to a browser instead of the terminal, see [Web](#web) |
| `--host ADDR`, `--port N` | where `--web` listens (default 127.0.0.1:8000) |
| `--no-token` | serve `--web` without the access token, see [Web](#web) |
| `--no-stacks`, `--no-tasks`, `--no-gc`, `--no-children`, `--no-ipc` | drop sections you do not need |
| `--no-native` | hide `<native>` marker frames |

### ps

```
sgrud ps                            the Python processes on this machine
sgrud ps --json                     the same as a JSON array
```

One line per CPython process with its pid, user, uptime, RSS, CPU use over a tenth of a second, command line and the access sgrud can expect:

- **full**: sgrud can read the interpreter's memory, so everything is available;
- **limited**: only the OS figures are, see [Permissions](#permissions);
- **python 3.x** (`version-mismatch` in JSON): an interpreter of another version, or **other build** for a different build of the same version (a pre-release next to a final release), which sgrud cannot read;
- **unknown**: it could not be told without attaching, a process still starting say.

A process counts when `_remote_debugging` recognises an interpreter in it or, where its memory cannot be read, when its executable is named `python*`. sgrud itself and its parent processes are left out, and so is a launcher (a Windows venv's `python.exe`) in favour of the interpreter it started, which has the same command line. The listing takes one pass over the process table and opens an unwinder on each Python process, a few hundred milliseconds on a machine with hundreds of processes. A process that vanishes or refuses access on the way is skipped or shown with what could be read.

| Option | Meaning |
| --- | --- |
| `--json` | emit a JSON array of objects with `pid`, `ppid`, `name`, `user`, `cmdline`, `exe`, `uptime`, `rss`, `cpu_percent`, `access`, `version` and `note` (why the access is not full) |

### dump

```
sgrud dump PID                      one text snapshot
sgrud dump PID -n 0.5               keep printing every 0.5 s until the target exits
sgrud dump PID --json               one JSON object per line
sgrud dump run -- python app.py     `run -- CMD` works in place of a pid everywhere
```

| Option | Meaning |
| --- | --- |
| `-n`, `--interval N` | repeat every N seconds until the target exits |
| `-c`, `--count N` | stop after N snapshots |
| `--json` | emit one JSON object per line, the same shape as `Snapshot.to_dict()`. The JSON is strict: it never contains `NaN` or `Infinity`, an unknown figure is `null` |
| `--max-frames N` | frames per thread to show |
| `--minidump FILE.dmp` | also write a minidump of the target for WinDbg or Visual Studio (Windows). The kernel clones the process (`PssCaptureSnapshot`) and the dump is written from the clone, so the target pauses only for as long as cloning takes. The dump holds the private read-write memory, which is where the Python heap is, thread stacks and contexts, handles and modules |
| `--full-memory` | with `--minidump`, put every page of the target in the dump, which makes it about as large as the target's virtual memory in use |
| `--no-stacks`, `--no-tasks`, `--no-gc`, `--no-children`, `--no-ipc`, `--no-native` | as above |

### profile

```
sgrud profile PID                   sample stacks for 5 s, print the hottest functions
sgrud profile PID -d 30 --mode gil  sample for 30 s, count only the thread holding the GIL
sgrud profile PID --lines           rank source lines instead of functions
sgrud profile PID --mode async      sample asyncio tasks instead of threads
sgrud profile PID --folded          collapsed stacks for flamegraph.pl or speedscope
sgrud profile PID -o out.html       write a flame graph, or .json / .pstats / .txt / .jsonl / a directory
sgrud profile PID -o out.bin        record for `python -m profiling.sampling replay`
```

| Option | Meaning |
| --- | --- |
| `-d`, `--duration N` | seconds to sample for (default 5) |
| `--rate N` | samples per second (default 200) |
| `--mode MODE` | what to count, see [Sampling modes](#sampling-modes) |
| `--sort self\|total` | hotspot ordering |
| `--lines` | rank source lines by self samples instead of functions. A sample counts for the line of its innermost frame that has one, so time in C code goes to the line that called it. With `--json` the output gains a `lines` list of `{funcname, filename, lineno, self_samples, self_percent}` |
| `--folded` | print collapsed stacks for flamegraph.pl or speedscope instead of a table |
| `--json` | emit the hotspot table as JSON |
| `-o`, `--output PATH` | write the samples to PATH instead of printing a table, see [Output formats](#output-formats) |
| `--format FMT` | output format when the extension does not say: `binary`, `flamegraph`, `gecko`, `pstats`, `collapsed`, `heatmap` or `jsonl` |
| `--baseline FILE.bin` | an earlier `.bin` recording to compare against, making the flame graph differential |
| `--opcodes` | record the bytecode instruction of every frame (gecko, heatmap and binary use it) |
| `--no-native` | hide `<native>` marker frames |

When the target exits during the run, sampling stops there and the profile covers the time up to then.

### probe

```
sgrud probe PID                     run a script inside the target: gc thresholds, allocator, threads
sgrud probe PID -t 10               also count the tracked objects by type, ten most common
sgrud probe PID --tracemalloc start start tracing allocations in the target
sgrud probe PID --tracemalloc stop  report what was traced, then stop tracing
sgrud probe PID --diff 30           probe twice, 30 s apart, and show which types grew
```

| Option | Meaning |
| --- | --- |
| `-t`, `--types N` | also count tracked objects by type and show the N most common (walks every object the GC tracks). Type names are qualified by their module, `collections.OrderedDict` say; builtins keep their bare names |
| `--allocations N` | tracemalloc lines to show when the target is tracing (default 10) |
| `--tracemalloc start\|stop` | start tracing allocations in the target, or report what it traced and stop. Tracing slows every allocation down and costs memory per live block, so stop it when done |
| `--nframes N` | frames tracemalloc keeps per allocation when starting (default 1) |
| `--diff SECONDS` | probe twice, SECONDS apart, and print how the count of each type changed, largest growth first, with `-t` defaulting to 100. A `?` marks a count that is uncertain because the type was missing from one of the two top N lists. With `--json` the output is `{interval, before, after, growth}`, `growth` a list of `{name, before, after, delta, uncertain}` |
| `--timeout N` | seconds to wait for each answer (default 5) |
| `--json` | emit the result as JSON |

This is the one command that touches the target, see [Probing](#probing).

### diagnose

```
sgrud diagnose PID                  watch for 5 s, then print what stands out
sgrud diagnose PID -d 20 --json     watch for 20 s, findings as JSON
```

Takes a snapshot about once a second for the duration while a background sampler reads the stacks in wall mode, then runs the rules of `sgrud.diagnose` over them and prints the findings, most severe first, each with the figures that made it fire, or `nothing found: no rule fired`. The rules report what was observed and avoid claiming causes they cannot see; see [Diagnose rules](#diagnose-rules). Ctrl-C, or the target exiting, ends the watch early and prints the findings so far.

| Option | Meaning |
| --- | --- |
| `-d`, `--duration N` | seconds to watch for (default 5) |
| `--rate N` | background stack samples per second, 0 to disable (default 100). The samples name the hottest line of a blocked event loop and the sites that trigger collections, and keep a thread the sampler saw running from counting as stuck |
| `--json` | emit `{pid, duration, snapshots, samples, findings}`, each finding `{severity, code, title, detail}` |

### watch

```
sgrud watch PID --when 'rss > 2G'
sgrud watch PID --when 'cpu > 90 for 10s' --when 'finding = event-loop-blocked'
sgrud watch myapp --when 'finding >= warning' --out /tmp/caps --profile 10 --once
```

Takes a snapshot every interval until the target exits and, whenever one of the conditions holds, captures evidence and carries on. Several `--when` are OR-ed. Each capture is a directory under `--out` named after the time and the condition, `20261123-140502-rss-gt-2G`, holding:

- `snapshot.json`, the snapshot as strict JSON in the shape of `Snapshot.to_dict()`, and `snapshot.txt`, the same as `dump` prints it;
- `findings.json` and `findings.txt`, the condition, the value observed and what `diagnose` found over the last ten snapshots;
- `profile.html`, a flame graph of `--profile` seconds of sampling, unless that is 0 or the target can only be read in limited mode. Snapshots pause while it is recorded.

One line per capture goes to stderr. The output directory is checked when the watch starts and created at the first capture. See [Watch conditions](#watch-conditions) for the expressions.

| Option | Meaning |
| --- | --- |
| `--when EXPR` | a condition, repeat for more |
| `-n`, `--interval N` | seconds between snapshots (default 1) |
| `--out DIR` | where captures go (default `./sgrud-captures`) |
| `--profile SECONDS` | seconds of sampling for each capture's flame graph, 0 to skip (default 5) |
| `--rate N` | profile samples per second (default 100) |
| `--mode MODE` | what the profile counts (default cpu), see [Sampling modes](#sampling-modes) |
| `--cooldown SECONDS` | seconds before the same condition is captured again (default 60) |
| `--max-captures N` | stop after N captures |
| `--once` | stop after the first capture |

### replay

```
sgrud dump PID -n 1 --json > run.jsonl
sgrud replay run.jsonl --speed 4
```

Opens the terminal interface on snapshots recorded earlier instead of a live target.

| Option | Meaning |
| --- | --- |
| `--speed N` | playback speed, 2 for twice as fast (default 1) |

### diff

```
sgrud diff run.jsonl                compare the first and the last snapshot of a recording
sgrud diff before.json after.json   compare the last snapshot of each
```

Shows what changed between two snapshots, section by section, leaving out the figures that did not: memory figures, the threads that started and ended (by name when the snapshots are of two processes), asyncio tasks counted by the coroutine they are parked in, collections and tracked objects per generation, handles by type on Windows or descriptors by kind elsewhere, and children that came and went. Between two snapshots of the same process it also gives the CPU share, page faults, I/O and context switches over the interval, since a snapshot's own rates only cover the second before it. A recording is anything `replay` reads: `sgrud dump --json` output, a snapshot saved with `d` in the interface, or a `watch` capture's `snapshot.json`. The comparison is available as `sgrud.diff_snapshots(before, after)`, which returns `Change` objects.

| Option | Meaning |
| --- | --- |
| `--json` | emit `{before, after, changes}`, `changes` a list of `{section, name, before, after, delta, change}` |

### metrics

```
sgrud metrics PID                   serve http://127.0.0.1:9464/metrics until the target exits
sgrud metrics myapp --port 9100 -n 15
sgrud metrics PID --once            print one exposition and exit
```

Takes a snapshot every interval and serves its figures in the Prometheus text format, for Prometheus, an OpenTelemetry collector's Prometheus receiver or anything else that scrapes. Every [watch metric](#watch-conditions) the snapshot has becomes a gauge named `sgrud_<metric>` with its unit as a suffix (`sgrud_rss_bytes`, `sgrud_cpu_percent`, `sgrud_faults_per_second`), labelled with the pid. `sgrud_findings{severity=...}` counts what the diagnose rules report over the last ten snapshots, and `sgrud_finding{code=...,severity=...}` is 1 for each code present. `sgrud_target_info{pid,exe}` names the process. A target named `diff` or `metrics` needs `sgrud top NAME` like the other command names.

| Option | Meaning |
| --- | --- |
| `--host HOST` | address to serve on (default 127.0.0.1) |
| `--port PORT` | port to serve on (default 9464) |
| `-n`, `--interval N` | seconds between snapshots (default 5) |
| `--once` | print one exposition to stdout instead of serving, for a node_exporter textfile say |

### Demo

`examples/demo_app.py` puts something on every tab. It runs busy and blocked threads, an asyncio task tree, `multiprocessing` workers, pipes, sockets, shared memory and a file lock a child process holds. Start it and point sgrud at the pid it prints, or at its name: `sgrud demo_app`.

## Diagnose rules

`sgrud.diagnose.diagnose(snapshots, hotspots=None)` runs these rules over snapshots of one target, oldest first, and returns `Finding` objects, most severe first. One snapshot is enough for the rules on rates and levels, since a monitor's snapshots carry rates against the previous one; the rules on threads and event loops need several snapshots some seconds apart. Every threshold is a constant in `sgrud/diagnose.py`.

| Code | Severity | Fires when |
| --- | --- | --- |
| `event-loop-blocked` | warning | a thread's stack holds an asyncio event loop (`_run_once` in `asyncio/base_events.py`) that is running a callback (`Handle._run`) rather than polling its selector, in consecutive snapshots at least `EVENT_LOOP_BLOCKED_SECONDS` (1 s) apart, in the same callback and either at the same line or on a CPU throughout. The finding names the callback, the latest line and, with hotspots, the thread's most sampled line. Snapshots cannot rule out that the loop got back to its selector between them |
| `wait-deadlock` | critical | Windows' Wait Chain Traversal found a thread whose wait leads back to itself: it waits on a mutex, critical section or another thread that, step by step, waits on it. The finding gives each step of the chain, which can run through other processes. The traversal does not know CPython's own locks, so this catches deadlocks in extension modules, COM and the Windows API |
| `thread-stuck` | info, warning | a thread has had the same stack, without holding or waiting for the GIL and without using CPU (under `IDLE_CPU_PERCENT`, 1%), in every snapshot of the last `STUCK_SECONDS` (3 s). Threads parked in a known idle wait (`Event.wait`, `Condition.wait`, `queue.Queue.get`, a selector, a thread pool worker waiting for work, ...), on Linux in an idle system call (`clock_nanosleep`, `epoll_wait`, `read`, ...) or on Windows in an idle wait reason (`DelayExecution`, `WrQueue`, `WrUserRequest`, ...) do not count, nor does a thread the sampler mostly caught elsewhere (its top line under `STUCK_LINE_PERCENT`, 80%, of its samples). A warning when the kernel did not schedule the thread once in that time (Linux and Windows count that), or when it is acquiring a lock; info otherwise, since a long `time.sleep` or a blocking call without a timeout looks the same |
| `possible-deadlock` | warning, info | a warning when two or more stuck threads are acquiring locks: their innermost frame is a lock acquisition in `threading.py`, on Linux they wait in `futex`, or on Windows their wait chain starts at a mutex or critical section. Info when two or more stuck threads have no such corroboration but no thread held the GIL in that time either. `threading.Lock` is written in C and leaves no frame, so on macOS a deadlock on plain locks shows as the info finding |
| `gil-contention` | warning | on average at least `GIL_WAITERS` (2) threads were flagged as waiting for the GIL in the snapshots |
| `gc-time` | warning, critical | the mean share of wall time in garbage collection is at least `GC_SHARE_WARNING` (10%), critical from `GC_SHARE_CRITICAL` (30%). With hotspots it names the function collections were most often started from |
| `gc-uncollectable` | info, warning | collections have found uncollectable objects; a warning when the count grew during the window |
| `gc-oldest-rate` | warning | an interpreter's oldest generation was collected at least `GC_OLDEST_RATE` (0.5) times per second. Each of those collections walks every tracked object |
| `memory-limit` | warning, critical | cgroup memory usage, or on Windows the committed memory of the job object the process runs in or the process's own private bytes against the job's per-process limit, is at least `MEMORY_LIMIT_WARNING` (90%) of the limit, critical from `MEMORY_LIMIT_CRITICAL` (97%) |
| `commit-limit` | warning, critical | the system's commit charge is at least `COMMIT_WARNING` (90%) of the commit limit, RAM plus page files, critical from `COMMIT_CRITICAL` (97%) (Windows). At the limit allocations fail in every process, whatever the free physical memory |
| `oom-kills` | warning, critical | the cgroup's `memory.events` counts OOM kills, critical when the count grew during the window. They may have been other processes of the cgroup |
| `swap` | info, warning | part of the process is in swap, a warning from `SWAP_SHARE_WARNING` (10%) of RSS |
| `major-faults` | warning | at least `MAJOR_FAULT_RATE` (100) major faults per second |
| `rss-growth` | info | RSS rose or stayed level in every one of at least `RSS_GROWTH_SNAPSHOTS` (3) snapshots and grew by `RSS_GROWTH_BYTES` (8 MiB) or more. The finding gives the slope and calls it growth, since a short window cannot tell a leak from a cache warming up |
| `cpu-throttled` | warning | the cgroup was throttled in at least `THROTTLED_PERCENT` (25%) of its enforcement periods, or on Windows a thread was seen waiting for its job's CPU rate control (`WrCpuRateControl`) |
| `efficiency-mode` | info, warning | the process runs in efficiency mode (EcoQoS) or in the idle priority class (Windows), a warning when it used at least `BUSY_CPU_PERCENT` (50%) CPU meanwhile. Windows runs it on efficient cores at a low clock, after everything else. The throttling Windows decides on its own for background windows is not visible from outside |
| `cpu-wait` | warning | the threads spent at least `SCHED_WAIT_PERCENT` (20%) of wall time, summed over threads, runnable but waiting for a CPU (Linux) |
| `cpu-pressure`, `memory-pressure`, `io-pressure` | warning, critical | the cgroup's 10 second `some` pressure is at least `PRESSURE_SOME_PERCENT` (20%), critical when `full` is at least `PRESSURE_FULL_PERCENT` (10%) |
| `fds-limit` | warning, critical | descriptors in use are at least `FDS_WARNING` (80%) of the soft `RLIMIT_NOFILE`, critical from `FDS_CRITICAL` (95%). Windows has no such limit |
| `file-lock-wait` | warning | the target is blocked on a file lock, naming the pid holding it (Linux) |
| `pids-limit` | warning, critical | the cgroup's tasks, threads included, are at least `PIDS_WARNING` (80%) of `pids.max`, critical from `PIDS_CRITICAL` (95%) |
| `handle-growth` | info | descriptors, or handles on Windows, rose or stayed level in every one of at least `HANDLE_GROWTH_SNAPSHOTS` (5) snapshots and grew by `HANDLE_GROWTH_COUNT` (200) or more. On Windows the finding names the handle types that grew most |
| `process-state` | warning, critical | the process is stopped or being traced (warning) or a zombie (critical) |
| `not-checked` | info | a section failed in every snapshot, so the rules that need it saw nothing. In limited mode that is the stacks, asyncio, GIL and GC rules |

On macOS threads carry no scheduler state, so "not running" means no GIL flag and less than 1% CPU, and stuck threads are never more than info unless a `threading` lock frame corroborates them.

## Watch conditions

```
METRIC OP VALUE [for DURATION]
finding OP CODE
finding OP SEVERITY
```

`OP` is one of `>`, `>=`, `<`, `<=`, `=` (or `==`) and `!=`. Sizes take `K`, `M`, `G` and `T` suffixes, powers of 1024, optionally followed by `B` or `iB` (`2G`, `512MiB`); a byte rate may end in `/s`. Percentages take an optional `%`, so `gc_share > 20` and `gc_share > 20%` are the same. Durations take `s`, `m` or `h`, seconds without a suffix. With `for DURATION` the condition must hold in every snapshot over that long before it fires; one snapshot where it does not restarts the count. A metric the snapshot does not have (CPU in the first snapshot, `cpu_wait` outside Linux) never holds. An unknown metric is a usage error that lists the valid ones.

| Metric | Unit | Meaning |
| --- | --- | --- |
| `rss`, `uss`, `vms`, `swap` | bytes | memory figures, see [Platforms](#platforms) |
| `cpu` | percent | CPU use in percent of one core, above 100 with several busy threads |
| `cpu_wait` | percent | runnable but waiting for a CPU, summed over threads (Linux) |
| `threads` | count | OS threads |
| `gil_waiters` | count | threads waiting for the GIL |
| `tasks` | count | asyncio tasks |
| `children` | count | descendant processes |
| `fds` | count | open descriptors (handles on Windows) |
| `fds_percent` | percent | descriptors in percent of the soft limit |
| `gc_share` | percent | share of wall time in garbage collection |
| `gc_rate` | per second | collections per second |
| `faults`, `major_faults` | per second | page faults |
| `io_read`, `io_write` | bytes per second | I/O, see [Platforms](#platforms) |
| `switches` | per second | context switches |
| `memory_percent` | percent | cgroup memory (Linux) or job object memory (Windows) in percent of its limit |
| `commit_percent` | percent | the system's commit charge in percent of its limit (Windows) |
| `throttled` | percent | cgroup periods throttled (Linux) |
| `cpu_pressure`, `memory_pressure`, `io_pressure` | percent | the cgroup's 10 second `some` pressure (Linux, cgroup v2) |
| `uptime` | seconds | time since the target started |

`finding = CODE` holds while `diagnose`, run over the last ten snapshots, reports a finding with that code (see [Diagnose rules](#diagnose-rules)); `finding != CODE` while it does not. `finding >= warning` holds while any finding is at least that severe, with severities ordered `info` < `warning` < `critical`.

## Sampling modes

- **cpu** (default): only threads the OS has on a core count, so C code that released the GIL still counts and a thread waiting for the GIL does not. This answers "where does the CPU go".
- **wall**: every thread with a Python stack counts, so a sleeping thread weighs as much as a busy one. This answers "where does the time go", waits included, which is what to look at when something is slow but not busy.
- **gil**: only the GIL holder counts, which shows where the time spent running Python code goes.
- **exception**: only threads handling an exception count, which shows where exceptions are raised and how far they travel before being caught.
- **async**: samples asyncio tasks instead of thread stacks, since a coroutine parked in an `await` is on no thread's stack. Each leaf task becomes one stack: its own frames, a `<task NAME>` marker, then the frames of each task awaiting it up to the root. Every task counts, running or suspended, so this answers "what are my tasks waiting on". It is slower per sample than reading a stack, so expect a lower achieved rate.

Async hotspot aggregation uses a stable `<task>` boundary instead of task instance names, so completed requests with the same coroutine stack share one entry. The Tasks tab still shows individual names.

## Output formats

`profile -o PATH` writes the samples in a format of the standard library's `profiling.sampling` (the Tachyon profiler) instead of printing a table. The extension picks the format: `.html` is a flame graph, `.json` a Firefox Profiler document, `.pstats` loads into `pstats.Stats`, `.txt` is collapsed stacks, `.jsonl` one sample per line and a directory gets a source heat map. `.bin` is Tachyon's binary format, which `python -m profiling.sampling replay` converts into any of the others later. `--baseline old.bin` makes the flame graph a differential one against an earlier recording, and `--opcodes` records the bytecode instruction of every frame for the formats that show it. `sgrud PID --record out.bin` does the same recording under the terminal interface. Recording fixes the sampling mode for the session; async mode cannot be recorded as binary. Ctrl-C during `profile` exports the samples collected so far.

## TUI

| Key | Action |
| --- | --- |
| `1`-`9`, `tab`, `shift+tab` | switch tabs (`8` Findings, `9` Output when sgrud started the target) |
| `?` | list every key and the tabs it works on |
| `p` / `r` | pause / refresh |
| `+` / `-` | halve / double the refresh interval (0.1 s to 30 s) |
| `q` | quit |
| `/` | filter the rows by a substring (Threads, Hotspots, IPC); `enter` keeps it, `esc` clears it |
| `s` | cycle the order tid / cpu% / name (Threads), toggle self/total ordering (Hotspots) |
| `l` | switch between functions and source lines (Hotspots) |
| `f` | pick the thread whose samples are shown (Hotspots and Flame) |
| `m` | cycle the sampling mode (Hotspots and Flame) |
| `w` | cycle cumulative / last 30 seconds / last 5 minutes (Hotspots and Flame) |
| `c` | clear samples (Hotspots and Flame) |
| `enter` | inspect the selected Python child (Process) |
| `b` | return to the previously inspected parent |
| `x` | probe the target (GC) |
| `t` | start or stop tracemalloc in the target (GC) |
| `d` | save the current snapshot as `sgrud-PID-DATE-TIME.json` and `.txt` in the current directory |
| `enter` / `backspace` / `esc` | zoom in / out / reset (Flame) |
| `end` | follow the output again after scrolling up (Output) |

Arrow keys move through the current tab's content right away. Tables and the task tree keep the cursor, the scroll position and collapsed tasks while snapshots keep coming, and the cursor follows its row when the order changes. Snapshots are taken in a background thread, so a slow one (a target with thousands of descriptors, say) does not stall the keys.

### Findings

The Findings tab runs the [diagnose rules](#diagnose-rules) over the last ten snapshots and the sampler's hotspots on every refresh and lists what fired, most severe first, with the detail of the selected finding below. The summary line carries a count while there is a warning or worse.

### Output

When sgrud started the target (`sgrud run -- ...`) the target does not share the terminal: its stdin is empty and its stdout and stderr, merged, show on the Output tab, which follows the tail until you scroll up. The last 5000 lines are kept, and the tab says when lines were dropped and how the process ended. It always shows the process sgrud started, also while a child of it is being inspected.

### Replay

`sgrud replay FILE` opens the same interface on recorded snapshots, see [replay](#replay). `p` plays and pauses, `,` and `.` step back and forward, `<` and `>` jump to the first and last snapshot, and `+` / `-` double and halve the speed. The summary line shows the position and the recorded time. Hotspots, Flame, probes, process switching and Output need a live target and say so.

### Process

The Process tab breaks memory down as far as the platform allows, see [Platforms](#platforms), and lists the target's child processes with their CPU and memory, marking the ones that are Python interpreters, so a `multiprocessing` pool or a worker started by a supervisor is one glance away. Select a Python child and press `enter` to inspect it in the same interface; `b` returns to the previous target, including after the child exits. Each switch clears the displayed histories and hotspots while keeping the sampling mode, window and refresh interval. Failed attachment leaves the current target intact. Returning from a child does not terminate it. Process switching is disabled during recording or a probe. On Linux the tab also shows the cgroup the target runs in, the container's cgroup say: its memory limit and usage, its CPU quota and the share of periods it was throttled in, OOM kills, and the pid limit, which threads count against, next to how many CPUs the process may run on. Every cgroup figure is for the whole cgroup, not just the target. On Windows the tab shows the job object the target runs in instead, Windows' counterpart of a cgroup that containers, CI runners and IDEs put their processes in: its limit on committed memory and its usage, the per-process limit, a CPU rate cap or weight and the process count. It also shows the system's commit charge against its limit, and below the activity figures the priority class, efficiency mode, memory and I/O priority. Below the memory figures are the [activity figures](#activity-figures): I/O, context switches, time spent waiting for a CPU and the cgroup's pressure, where the platform reports them.

### Threads

Every thread with its state, CPU share and live Python stack. Its `kernel` column says what the kernel has a sleeping thread blocked in. On Linux that is the system call and the descriptor it is on, `read(fd 4)` say (`Thread.syscall`). On Windows it is the kernel's wait reason (`Thread.wait_reason`): `UserRequest` for a wait on a handle (a lock, an event, a socket), `DelayExecution` for `Sleep`, `WrQueue` for an I/O completion port or the thread pool, `WrLpcReply` for a call into another process, `WrCpuRateControl` for a job's CPU cap. For a thread waiting on something Wait Chain Traversal can follow (a mutex, a critical section, a COM or ALPC call, SendMessage, another thread or process) the stack panel adds the chain: what it waits for, which thread owns it, what that thread waits for, across processes. Only what the kernel reports is shown: a `futex` wait is a lock or the GIL, and the Python stack next to it says which. Where the kernel reports it (Linux) a `wait%` column shows the share of time each thread was runnable but had no CPU.

### Tasks

![The Tasks tab, showing the asyncio task tree with what each task is awaiting](https://github.com/user-attachments/assets/e8f1e9b0-2d8c-4b39-b67a-b9ba3ae2fa1d)

*The Tasks tab: asyncio tasks as a tree, each with the coroutine frames it is parked in.*

### GC

The GC tab shows the share of wall time spent collecting, collections per second, the number of tracked objects and a history of collections. The target only keeps its last 11 young and 3 old collections, so the monitor accumulates every record it has seen. While the sampler runs the tab also names the functions collections were triggered from, which is where the allocation churn is. `x` runs a [probe](#probing) for the thresholds and counters. With sub-interpreters every interpreter's generations are listed, marked by interpreter. From the second probe on the tab also shows which types grew since the previous one, and `t` starts or stops tracemalloc in the target: tracing slows every allocation there, so stop it when done.

### Hotspots and Flame

![The Hotspots tab, listing the functions with the most CPU samples](https://github.com/user-attachments/assets/32c75ac9-e279-41e8-83a2-b7e2970275e4)

*The Hotspots tab: functions ranked by self and total samples from the background sampler.*

![The Flame tab, showing a flame graph of the sampled stacks](https://github.com/user-attachments/assets/b78cfbec-3619-45a6-a2a9-5bc57f2e45f3)

*The Flame tab: the same samples as a flame graph, one block per thread on the first row.*

Hotspots and Flame share one background sampler (`--rate`, default 100 Hz) that keeps running while you look at other tabs. Press `w` to cycle cumulative, last 30 seconds and last 5 minutes. Switching windows starts a fresh aggregation; expired samples are removed from the hotspot table, flame graph and GC trigger sites, including when sampling stops. Recording still receives every sample independently of the display window. Library callers can use `Hotspots(window=30)` for the same behavior. The flame graph grows from the bottom and gives each thread its own block on the first row, so an idle thread shows up as a tall column instead of being mixed into the others.

### IPC

The IPC tab is for the process that hangs: it lists every descriptor the target has open, pipes, sockets with their addresses and state, shared memory, files, and for each pipe which of the target's parent and children hold the other end. Above the table are the descriptor count against its limit, the shared memory segments and `multiprocessing` semaphores mapped, and the file locks the target holds or, in red, is blocked waiting for and by which pid. On Linux the table names the thread blocked on each descriptor, matching the system call shown on the Threads tab. On Windows the summary counts the handles by object type (`File`, `Event`, `Section`, `Semaphore`, `ALPC Port`, ...), which tells what a growing handle count is made of, and lists the named file mappings as shared memory, `multiprocessing.shared_memory` segments among them. The handle table is read at most every five seconds, less often when reading it takes long.

## Web

`--web` serves the same interface to a browser through [textual-serve](https://github.com/Textualize/textual-serve), which is an optional dependency, so install `sgrud[web]` to get it. It listens on `http://127.0.0.1:8000` unless `--host` and `--port` say otherwise. Every browser tab gets its own copy of the interface attached to the same target. Each run prints the page URL with a random `?token=`; the page stores it in a cookie, and requests without it are refused, as are requests (and every websocket) whose `Origin` does not match the host they were sent to. Behind a reverse proxy, pass the original `Host` header through. The token travels in plain HTTP, so off localhost put TLS in front. `--no-token` turns the token off, which leaves the server open to any local process and to DNS rebinding. With `run -- CMD` the server owns the child for the whole run, the browser sessions attach to it, and it is ended when the server stops; the child keeps the server's terminal for its output. On Linux it is started allowing any process of the same user to read it, since the browser sessions are not its parent.

## Probing

Everything else reads the target's memory from outside. `sgrud probe` is the one exception: it uses `sys.remote_exec` to have the target's main thread run a short script at its next safe point, which reports what the interpreter does not export in memory. That is the GC thresholds and the counters they are compared to, whether the collector is enabled, how many objects are frozen or in `gc.garbage`, the allocator's block count, module and thread counts, with `-t N` a histogram of tracked objects by type, and a tracemalloc snapshot when the target has tracing on. `--tracemalloc start` turns tracing on and `stop` turns it off again, and `--diff` probes twice to show which types grew in between. `x` on the GC tab runs the same probe. It costs the target a few milliseconds on its main thread, more with a type histogram, and it waits for that thread to reach a safe point, so a main thread stuck in C code makes it time out. sgrud never runs it on its own.

When a sub-interpreter is active in the target, `sys.remote_exec` may run the script in that sub-interpreter rather than the main one. `tracemalloc` cannot be imported there, so the tracemalloc figures are missing from such a probe.

## Library

The TUI is only a front end. Everything comes from `Monitor`, which returns plain frozen dataclasses:

```python
from sgrud import Monitor

with Monitor.attach(pid) as m:  # or Monitor.spawn(["python", "app.py"])
    snap = m.snapshot()  # snapshot(stacks=..., tasks=..., gc=...)
    print(snap.process.memory.rss, snap.process.cpu_percent)
    for t in snap.threads:
        print(t.tid, t.name, t.status.describe(), t.cpu_percent, t.frames[:1])
    for task in snap.tasks:
        print(task.name, task.parent_ids, [f.funcname for f in task.frames])
    print(snap.gc[0].rate, snap.gc_time_share, snap.gc[0].history[:1])
    print(snap.gc_interpreters, snap.gc_generations(0))  # one collector per interpreter
    print(snap.process.memory.anon, snap.process.fault_rate, snap.process.limits)
    print(snap.process.io, snap.process.ctx_switch_rate, snap.process.sched_wait_percent)
    print(
        snap.process.cgroup.memory_limit,
        snap.process.cgroup.cpu_quota,
        snap.process.cgroup.oom_kills,
        snap.process.cgroup.cpu_pressure,
    )
    print([(c.pid, c.python, c.rss) for c in snap.children])
    print(snap.ipc.num_fds, snap.ipc.locks, [(f.fd, f.kind, f.target) for f in snap.ipc.files])
    # The system call (Linux) or the wait reason (Windows) of each blocked thread.
    print([(t.name, t.kernel_wait) for t in snap.threads if t.kernel_wait])
    print([t.wait_chain.describe() for t in snap.threads if t.wait_chain])  # Windows
    print(snap.process.job, snap.process.commit, snap.process.priority)  # Windows
    print(snap.ipc.handle_types)  # Windows: handles by object type
    print(snap.to_dict())  # JSON friendly, no NaN
    result = m.probe(types=5)  # runs code in the target, see Probing
    print(result.gc_threshold, result.gc_count, result.types)
```

`Monitor.stream(interval)` yields snapshots until the target exits, then raises `ProcessExited`. CPU percentages and every other rate need two snapshots, so the first one reports `None`. Pass `require_full=True` to `Monitor.attach` to fail instead of degrading when the [permissions](#permissions) are missing. Once a monitor is closed, reading the target through it raises `SgrudError`.

`Monitor.spawn(argv)` starts the target as a child. By default the child shares sgrud's terminal; `stdin`, `stdout` and `stderr` redirect it as `subprocess.Popen` would, and `capture_output=True` instead keeps the child off the terminal, its stdin the null device and its stdout and stderr merged into the last 10,000 lines, read with `Monitor.output_lines(since)`. `Monitor.returncode` is the child's exit status, `None` while it runs. `close()` ends the child: it sends SIGTERM (on Windows terminating is already a hard kill), waits 3 seconds and only then kills it, so the target can run its cleanup; `close(kill_child=False)` leaves it running and `grace=` changes the wait.

```python
with Monitor.spawn(["python", "app.py"], capture_output=True) as m:
    cursor = 0
    while m.returncode is None:
        cursor, lines = m.output_lines(cursor)
        ...
```

For profiling, `Sampler` calls `Monitor.sample(mode)` in a background thread and feeds a `Hotspots` aggregator. A `Recorder` writes the samples in any of the [output formats](#output-formats):

```python
from sgrud import Recorder, Sampler

flame = Recorder("profile.html", interval=1 / 500)
with Sampler(monitor, rate=500, mode="gil", recorders=[flame]) as sampler:
    time.sleep(5)
sampler.close()  # writes profile.html
for row in sampler.hotspots.rows(sort="self", limit=10):
    print(row.self_percent, row.funcname, row.filename)
for line in sampler.hotspots.line_rows(limit=10):  # per source line
    print(line.self_percent, line.filename, line.lineno)
tree = sampler.hotspots.call_tree()  # merged call tree, one child per thread
print("\n".join(sampler.hotspots.folded()))  # flamegraph.pl input
```

A cumulative `Hotspots` keeps at most `max_stacks` distinct stacks (50,000 by default) and folds the rarest into an `<other stacks>` entry past that, so a long session stays bounded.

The probe, the diagnose rules, process discovery and the watch loop are available too:

```python
from sgrud import ProcessExited, diff_types, find_pythons, parse_condition, run_watch
from sgrud.diagnose import diagnose

before = m.probe(types=100, tracemalloc="start", nframes=5)
time.sleep(30)
after = m.probe(types=100, tracemalloc="stop")
for growth in diff_types(before, after)[:10]:
    print(growth.delta, growth.name, growth.uncertain)

snaps = []
for _ in range(5):
    snaps.append(m.snapshot())
    time.sleep(1)
for finding in diagnose(snaps, hotspots=sampler.hotspots):
    print(finding.severity, finding.code, finding.title, finding.detail)

for p in find_pythons():  # what `sgrud ps` lists
    print(p.pid, p.access, p.command)

conditions = [parse_condition("rss > 2G"), parse_condition("finding >= warning")]
try:
    run_watch(m.stream(1.0), conditions, capture=print, cooldown=60)
except ProcessExited:
    pass  # the stream ends this way when the target exits
```

`diagnose(snapshots, *, hotspots=None)` is a pure function of its arguments and cheap enough to call on every refresh. `run_watch(snapshots, conditions, capture, *, clock=time.monotonic, cooldown=60, max_captures=None, once=False)` calls `capture` with a `Trigger` (the condition, the observed value, the snapshot and the findings) each time a condition fires, and returns the number of captures; `sgrud.watch.CaptureWriter` is the capture the command line uses.

## Platforms

Stacks, asyncio tasks, GC and the profiler come from `_remote_debugging` and behave the same everywhere. Process and thread accounting comes from the OS, through psutil and the platform's own interfaces, and that is where the platforms differ.

- **Linux** reports everything, including per-thread scheduler state, which is what marks a thread as on CPU in wall mode, and the full memory picture: the anonymous and file backed parts of rss, USS and PSS, the brk heap and anonymous mappings, transparent huge pages, page fault rates, the cgroup memory limit and the OOM score, and with cgroup v2 the cgroup's CPU quota, throttling, OOM kills, pid limit and pressure. It is also the only platform with the full IPC picture: pipes and their other ends, shared memory, file locks and the system call each thread is blocked in (which needs the same access as reading memory, and a call table sgrud has for x86_64, aarch64, riscv64 and loongarch64; elsewhere calls show by number).
- **Windows** has thread names, per-thread CPU time and scheduler state from one `NtQuerySystemInformation` call per snapshot: a thread is `running`, `ready` (runnable, waiting for a CPU, which counts as on CPU like Linux's `R`) or `waiting` with the kernel's wait reason, and its context switches count as `timeslices`. Waiting threads are followed with Wait Chain Traversal in a background thread, since a traversal costs 5 to 40 milliseconds and setting it up a few hundred once: it spends at most `WAIT_CHAIN_DUTY` (10%) of wall time, traverses a thread again only once it has run or five seconds passed, and snapshots show the latest chain it found, so a chain appears a snapshot or two after the wait began. Memory is `rss`, `vms`, the peak working set, private bytes, USS and the page fault rate, plus the system's commit charge and the job object the process runs in, found by searching the handle tables of the process, its ancestors and sgrud for a job that holds it. A job created by a process sgrud cannot open, a container's say, shows as "in a job" without its limits. IPC is the handle count, by type, the named file mappings, open files and sockets, without descriptor numbers. `sgrud dump --minidump` writes a minidump.
- **macOS** reads per-thread names, CPU times and run state through the target's Mach task port, which needs root, as reading the target's memory does; `task_for_pid` names threads by the same 64-bit id the interpreter uses. Without root threads show without names or CPU figures. Memory is `rss`, `vms`, USS and the page fault rate. IPC is the descriptor count, open files and sockets. Reading another process's memory needs root, so run sgrud with `sudo`.

On Linux the memory details that come from `smaps_rollup` and `maps` (USS, PSS, huge pages, the brk heap, anonymous mappings and the shared memory of the IPC section) are read at most once a second, and less often for a large target, since reading them holds the target's memory map lock. Those figures can lag the others by up to that interval.

### Activity figures

`Process` and `Thread` also carry figures on what the process does besides computing. Each rate is per second since the previous snapshot, `None` for the first.

| Figure | Linux | Windows | macOS |
| --- | --- | --- | --- |
| `Process.io` (`read_bytes`, `write_bytes`, `read_count`, `write_count` and their rates) | bytes that reached the storage layer, so page cache hits and pipes do not count, and read/write style calls of any kind | bytes and operations of every read and write: files, pipes and sockets alike | `None` |
| `Process.ctx_switches`, `ctx_switch_rate` | the sum of the threads' `timeslices`, so threads that exited no longer count | for the whole process | for the whole process |
| `Thread.timeslices`, `timeslice_rate` | see below | the thread's context switches | -1 / `None` |
| `Process.sched_wait`, `sched_wait_percent` | seconds runnable but waiting for a CPU, summed over threads, and that time in percent of wall time, which can exceed 100 with several threads | `None` | `None` |
| `Thread.sched_wait`, `sched_wait_percent`, `timeslices`, `timeslice_rate` | from `/proc/PID/task/TID/schedstat`: next to the thread's CPU share, a high wait share tells a starved thread from an idle one | `None`, timeslices see above | `None` / -1 |
| `Cgroup.cpu_pressure`, `memory_pressure`, `io_pressure` | the cgroup v2 `*.pressure` files: `some` is the share of time at least one task waited for the resource, `full` the share all of them did, as 10, 60 and 300 second averages | `None` | `None` |

None of the platforms splits a whole process's context switches cheaply into voluntary and involuntary ones; on Linux `sched_wait_percent` is the better sign of preemption. `format.activity_rows(process)` and `format.format_activity(process)` render these figures as `dump` shows them.

## Permissions

Memory, CPU and thread names come from the OS and work for any process you own. Everything else reads the target's memory. On Linux that needs ptrace rights, and the default `kernel.yama.ptrace_scope=1` only grants those for child processes. Without them sgrud attaches in limited mode and shows a banner explaining what is missing. To get everything, start the target through `sgrud run -- ...`, run sgrud with `sudo`, grant `CAP_SYS_PTRACE`, or relax Yama for the session:

```
echo 0 | sudo tee /proc/sys/kernel/yama/ptrace_scope
```

On macOS only root can read another process's memory, so use `sudo`. On Windows any process of the same user works, others need an administrator.

A target started with `-X disable-remote-debug` can still be inspected, since that flag only disables code injection. The one thing it blocks is `sgrud probe`.
