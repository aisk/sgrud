"""Find the CPython processes on this machine that sgrud could inspect.

:func:`find_pythons` lists them with the figures that tell one from
another (user, uptime, memory, CPU, command line) and with the access
sgrud can expect: ``full`` when it can read the interpreter's memory,
``limited`` when only the OS figures are available, ``version-mismatch``
for an interpreter of another Python version, and ``unknown`` when that
cannot be told without attaching. :func:`resolve_target` turns a name
given on the command line into a pid by matching it against their
command lines.

The listing is meant to be quick with hundreds of processes: everything
comes from one pass over the process table, the interpreter check is the
cheap one ``_remote_debugging`` offers, and only the processes that pass
it are looked at more closely. A process that vanishes or refuses on the
way is skipped or shown with what could be read, never an error.
"""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

import psutil

from .errors import AttachError, ProcessExited, SgrudError
from .format import exe_name, human_bytes, human_duration

type Access = Literal["full", "limited", "version-mismatch", "unknown"]

#: How long :func:`find_pythons` measures CPU use over, at the least.
CPU_INTERVAL = 0.1


@dataclass(frozen=True, slots=True)
class PythonProcess:
    """A process that runs a CPython interpreter, as far as can be told from outside."""

    pid: int
    ppid: int
    #: The process name as the OS reports it.
    name: str
    #: The owning user, "" when the OS does not say.
    user: str
    cmdline: tuple[str, ...]
    #: The executable's path, "" when the OS does not say.
    exe: str
    #: Seconds since the process started.
    uptime: float
    rss: int
    #: CPU use over the short time :func:`find_pythons` watched, in percent
    #: of one core, ``None`` when it could not be read.
    cpu_percent: float | None
    #: What attaching can be expected to give, see the module docstring.
    access: Access
    #: The Python version guessed from the executable's path or its
    #: neighbours (``"3.15"``), "" when it gives nothing away.
    version: str = ""
    #: Why the access is not full, "" when it is.
    note: str = field(default="", compare=False)

    @property
    def command(self) -> str:
        """The command line as one string, or the name when the OS hides it."""
        return " ".join(self.cmdline) or self.name


class AmbiguousTarget(SgrudError):
    """A name given as the target matched more than one process."""

    def __init__(self, pattern: str, candidates: Sequence[PythonProcess]):
        self.pattern = pattern
        self.candidates = tuple(candidates)
        super().__init__(f"{len(candidates)} Python processes match {pattern!r}, pick one by pid")


# -- version guesses ------------------------------------------------------

_VERSION_IN_NAME = re.compile(r"python(\d)\.?(\d{1,2})(?:t)?(?:\.exe)?$", re.IGNORECASE)
_VERSION_IN_PATH = re.compile(
    r"(?:cpython-|python|pythoncore-|python@)(\d)\.?(\d{1,2})(?![\d])", re.IGNORECASE
)
_VERSION_DLL = re.compile(r"^python(\d)(\d{1,2})t?\.dll$", re.IGNORECASE)


def guess_version(exe: str, *, listdir=os.listdir) -> str:
    """The ``major.minor`` an interpreter executable most likely is, "" when unclear.

    ``python3.15`` and ``python315.exe`` say so in their name. A Windows
    ``python.exe`` sits next to its ``python315.dll``, and installations
    such as ``cpython-3.15.0-...``, ``Python315`` or ``lib/python3.15``
    carry the version in their path. Only a guess: a renamed or
    relocated interpreter can say anything.
    """
    if not exe:
        return ""
    base = os.path.basename(exe.replace("\\", "/"))
    m = _VERSION_IN_NAME.search(base)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    if base.lower().endswith(".exe"):
        try:
            for entry in listdir(os.path.dirname(exe)):
                m = _VERSION_DLL.match(entry)
                if m:
                    return f"{m.group(1)}.{m.group(2)}"
        except OSError:
            pass
    m = _VERSION_IN_PATH.search(exe.replace("\\", "/"))
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    return ""


def _own_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


# -- the listing ----------------------------------------------------------

_ATTRS = ["pid", "ppid", "name", "exe", "username", "create_time", "cmdline"]


def _python_name(info: dict) -> bool:
    for value in (info.get("exe") or "", info.get("name") or ""):
        base = os.path.basename(value.replace("\\", "/")).lower()
        if base.startswith("python"):
            return True
    return False


def _own_lineage() -> set[int]:
    """sgrud's own pid and its ancestors (a ``uv run`` or venv launcher, a shell)."""
    pids = {os.getpid()}
    try:
        pids.update(p.pid for p in psutil.Process().parents())
    except psutil.Error:
        pass
    return pids


def _check_access(pid: int) -> tuple[Access, str]:
    """What attaching to ``pid`` would give, from opening an unwinder and closing it again."""
    from .remote import RemoteInspector, access_hint, permission_hint

    try:
        hint = access_hint(pid)
    except ProcessExited:
        raise
    except Exception:
        hint = None
    if hint is not None:
        return "limited", hint
    try:
        RemoteInspector(pid, native=False, gc_markers=False, cache_frames=False).close()
    except AttachError as e:
        text = str(e)
        if "version" in text.lower():
            return "version-mismatch", e.hint or text
        if isinstance(e.__cause__, PermissionError) or e.hint == permission_hint():
            return "limited", e.hint or text
        return "unknown", text
    except ProcessExited:
        raise
    except Exception as e:
        return "unknown", f"{type(e).__name__}: {e}"
    return "full", ""


def find_pythons(
    *, interval: float = CPU_INTERVAL, check_access: bool = True, exclude: Iterable[int] = ()
) -> list[PythonProcess]:
    """The CPython processes on this machine, by pid, sgrud itself and its ancestors left out.

    A process counts when ``_remote_debugging`` recognises an interpreter
    in it or, where its memory cannot be read, when its executable is
    named like one. A launcher (a Windows venv's ``python.exe``) whose
    interpreter is its only Python child is left out in favour of that
    child, which carries the same command line. ``check_access`` opens
    an unwinder on each to tell full from limited access and version
    mismatches; without it every process is ``unknown``. CPU use is
    measured over at least ``interval`` seconds.
    """
    from .remote import is_python_process

    skip = _own_lineage() | set(exclude)
    found: dict[int, tuple[dict, bool, psutil.Process]] = {}
    # Only the name in the first pass: some attributes cost a system wide
    # walk per call on Windows (the parent pid), so they are read for the
    # few candidates alone.
    for proc in psutil.process_iter(["name"], ad_value=None):
        try:
            pid = proc.pid
            if pid in skip or pid == 0:
                continue
            interpreter = is_python_process(pid)
            if interpreter or _python_name(proc.info):
                found[pid] = (proc.as_dict(_ATTRS, ad_value=None), interpreter, proc)
        except psutil.Error, OSError:
            continue
    # A launcher is not an interpreter itself and has exactly one child that is.
    children: dict[int, list[int]] = {}
    for pid, (info, interpreter, _) in found.items():
        if interpreter and info.get("ppid") in found:
            children.setdefault(info["ppid"], []).append(pid)
    for pid in [p for p, (_, interp, _) in found.items() if not interp]:
        if len(children.get(pid, ())) == 1:
            del found[pid]

    cpu_before: dict[int, float] = {}
    for pid, (_, _, proc) in found.items():
        try:
            t = proc.cpu_times()
            cpu_before[pid] = t.user + t.system
        except psutil.Error, OSError:
            pass
    first_read = time.monotonic()

    out: list[PythonProcess] = []
    access: dict[int, tuple[Access, str]] = {}
    if check_access:
        for pid in list(found):
            try:
                access[pid] = _check_access(pid)
            except ProcessExited:
                del found[pid]
            except Exception as e:  # never let one process break the listing
                access[pid] = ("unknown", f"{type(e).__name__}: {e}")
    remaining = interval - (time.monotonic() - first_read)
    if remaining > 0 and cpu_before:
        time.sleep(remaining)
    now = time.monotonic()
    elapsed = now - first_read
    wall = time.time()
    own = _own_version()
    for pid, (info, interpreter, proc) in sorted(found.items()):
        try:
            rss = proc.memory_info().rss
        except psutil.NoSuchProcess:
            continue
        except psutil.Error, OSError:
            rss = 0
        cpu = None
        if pid in cpu_before and elapsed > 0:
            try:
                t = proc.cpu_times()
                cpu = max(0.0, 100.0 * (t.user + t.system - cpu_before[pid]) / elapsed)
            except psutil.NoSuchProcess:
                continue
            except psutil.Error, OSError:
                pass
        kind, note = access.get(pid, ("unknown", ""))
        if not interpreter and kind == "full":
            kind = "unknown"  # an unwinder opened, but it is no interpreter yet
        version = own if kind == "full" else guess_version(info.get("exe") or "")
        if kind == "unknown" and version and version != own and not note:
            note = f"looks like Python {version}, sgrud runs {own}"
        create = info.get("create_time")
        out.append(
            PythonProcess(
                pid=pid,
                ppid=info.get("ppid") or 0,
                name=info.get("name") or "",
                user=info.get("username") or "",
                cmdline=tuple(info.get("cmdline") or ()),
                exe=info.get("exe") or "",
                uptime=max(wall - create, 0.0) if create else 0.0,
                rss=rss,
                cpu_percent=cpu,
                access=kind,
                version=version,
                note=note,
            )
        )
    return out


def match(processes: Iterable[PythonProcess], pattern: str) -> list[PythonProcess]:
    """The processes whose command line contains ``pattern``, ignoring case."""
    needle = pattern.casefold()
    return [p for p in processes if needle in p.command.casefold()]


def resolve_target(pattern: str, processes: Sequence[PythonProcess] | None = None) -> int:
    """The pid of the one Python process whose command line contains ``pattern``.

    Raises :class:`AmbiguousTarget` listing the candidates when several
    match, and SgrudError when none does.
    """
    if processes is None:
        processes = find_pythons(interval=0.0, check_access=False)
    hits = match(processes, pattern)
    if not hits:
        raise SgrudError(
            f"no Python process matches {pattern!r}; `sgrud ps` lists the ones there are"
        )
    if len(hits) > 1:
        raise AmbiguousTarget(pattern, hits)
    return hits[0].pid


# -- text -----------------------------------------------------------------


def access_label(p: PythonProcess) -> str:
    """The access column: the access, or the other Python version that blocks it."""
    if p.access != "version-mismatch":
        return p.access
    return "other build" if p.version == _own_version() else f"python {p.version or '?'}"


def short_command(p: PythonProcess) -> str:
    """The command line with the interpreter's path cut to its name, which says enough."""
    return " ".join((exe_name(p.cmdline[0]), *p.cmdline[1:])) if p.cmdline else p.name


def format_processes(
    processes: Sequence[PythonProcess], *, width: int | None = 100, brief: bool = False
) -> str:
    """A table of :func:`find_pythons` results, one line each, cut to ``width`` (None: never).

    ``brief`` leaves out the CPU and access columns, for a listing made
    without measuring them.
    """
    head = f"{'PID':>7} {'USER':<12} {'UPTIME':>7} {'RSS':>10}  "
    if not brief:
        head = head[:-2] + f" {'CPU%':>6}  {'ACCESS':<12} "
    lines = [head + "COMMAND"]
    for p in processes:
        user = p.user.rsplit("\\", 1)[-1][:12]
        prefix = f"{p.pid:>7} {user:<12} {human_duration(p.uptime):>7} {human_bytes(p.rss):>10}  "
        if not brief:
            cpu = "-" if p.cpu_percent is None else f"{p.cpu_percent:.1f}"
            prefix = prefix[:-2] + f" {cpu:>6}  {access_label(p):<12} "
        room = max(width - len(prefix), 20) if width is not None else None
        # The match in resolve_target still sees the interpreter's full path.
        command = short_command(p)
        if room is not None and len(command) > room:
            command = command[: room - 3] + "..."
        lines.append(prefix + command)
    if not processes:
        lines.append("(no Python processes found)")
    return "\n".join(lines)


__all__ = [
    "AmbiguousTarget",
    "PythonProcess",
    "access_label",
    "find_pythons",
    "format_processes",
    "guess_version",
    "match",
    "resolve_target",
    "short_command",
]
