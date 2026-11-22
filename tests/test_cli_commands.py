"""The command line: argument handling, exit statuses and machine readable output."""

import json
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import spawn_target

from sgrud import cli, discover
from sgrud.errors import SgrudError
from sgrud.models import Frame
from sgrud.probe import ProbeResult, TypeCount
from sgrud.profile import Hotspots

PYTHON = sys.executable


def strict(text: str):
    """Parse JSON refusing NaN and Infinity, as strict parsers do."""

    def refuse(name):
        raise ValueError(f"non-standard JSON constant {name}")

    return json.loads(text, parse_constant=refuse)


def found(*pairs) -> list[discover.PythonProcess]:
    return [
        discover.PythonProcess(
            pid=pid,
            ppid=1,
            name="python",
            user="me",
            cmdline=tuple(cmd.split()),
            exe="python",
            uptime=1.0,
            rss=1,
            cpu_percent=0.0,
            access="full",
        )
        for pid, cmd in pairs
    ]


# -- arguments and exit statuses --------------------------------------------------


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.startswith("sgrud ")


def test_no_arguments_lists_processes_and_a_hint(monkeypatch, capsys):
    monkeypatch.setattr(discover, "find_pythons", lambda **kw: found((7, "python app.py")))
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert "python app.py" in out and "sgrud PID" in out


def test_record_into_a_missing_directory_fails_before_attaching(monkeypatch, tmp_path, capsys):
    monitor = MagicMock()
    monkeypatch.setattr(cli, "open_monitor", monitor)
    assert cli.main(["123", "--record", str(tmp_path / "missing" / "x.bin")]) == 1
    err = capsys.readouterr().err
    assert err.startswith("sgrud: ") and err.count("\n") == 1 and "does not exist" in err
    monitor.assert_not_called()


def test_an_escaping_sgrud_error_is_one_line_and_status_1(monkeypatch, capsys):
    def fail(args):
        raise SgrudError("something broke")

    monkeypatch.setitem(cli.HANDLERS, "dump", fail)
    assert cli.main(["dump", "1"]) == 1
    assert capsys.readouterr().err == "sgrud: something broke\n"


def test_a_name_matching_several_processes_lists_them_and_exits_2(monkeypatch, capsys):
    processes = found((10, "python worker.py a"), (11, "python worker.py b"), (12, "python web"))
    monkeypatch.setattr(discover, "find_pythons", lambda **kw: processes)
    monitor = MagicMock()
    monkeypatch.setattr(cli, "open_monitor", monitor)
    assert cli.main(["dump", "WORKER"]) == 2
    err = capsys.readouterr().err
    assert "2 Python processes match 'WORKER'" in err
    assert "worker.py a" in err and "worker.py b" in err and "web" not in err.split("\n", 1)[1]
    monitor.assert_not_called()


def test_a_name_matching_one_process_attaches_to_its_pid(monkeypatch):
    processes = found((10, "python worker.py"), (12, "python web.py"))
    monkeypatch.setattr(discover, "find_pythons", lambda **kw: processes)
    seen = []

    def open_monitor(target, command, **kw):
        seen.append(target)
        raise SgrudError("stop here")

    monkeypatch.setattr(cli, "open_monitor", open_monitor)
    assert cli.main(["dump", "web"]) == 1
    assert seen == ["12"]


def test_a_name_matching_nothing_is_an_error(monkeypatch, capsys):
    monkeypatch.setattr(discover, "find_pythons", lambda **kw: [])
    assert cli.main(["probe", "nothing-like-this"]) == 1
    assert "no Python process matches" in capsys.readouterr().err


def test_no_token_option_reaches_the_web_server():
    args = cli.build_parser().parse_args(["top", "1", "--web", "--no-token"])
    assert args.no_token is True
    assert cli.build_parser().parse_args(["top", "1"]).no_token is False


def test_bad_watch_condition_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["watch", "1", "--when", "rsz > 1G"])
    assert exc.value.code == 2
    assert "valid metrics" in capsys.readouterr().err


# -- where a spawned child's output goes --------------------------------------


def spawn_options(monkeypatch, argv) -> dict:
    seen: dict = {}

    def open_monitor(target, command, *, spawn=None, **options):
        seen.update(spawn or {})
        raise SgrudError("stop here")

    monkeypatch.setattr(cli, "open_monitor", open_monitor)
    cli.main(argv)
    return seen


def test_the_terminal_interface_captures_the_childs_output(monkeypatch):
    assert spawn_options(monkeypatch, ["run", "--", "python"]) == {"capture_output": True}


@pytest.mark.parametrize("command", ["dump", "profile", "probe", "diagnose"])
def test_other_commands_send_the_childs_stdout_to_stderr(monkeypatch, command):
    options = spawn_options(monkeypatch, [command, "run", "--", "python"])
    assert set(options) == {"stdout"}


def test_dump_json_stays_clean_while_the_child_prints(capfd):
    code = cli.main(
        ["dump", "--json", "--no-stacks", "run", "--", PYTHON, "-c",
         "print('noise from the child', flush=True); import time; time.sleep(3)"]
    )  # fmt: skip
    out, err = capfd.readouterr()
    assert code == 0
    (line,) = out.splitlines()
    assert strict(line)["process"]["pid"] > 0
    assert "noise from the child" in err


def test_a_child_that_exits_on_its_own_is_reported(capfd):
    code = cli.main(
        ["dump", "-n", "0.3", "--no-stacks", "--no-ipc", "--no-children", "run", "--", PYTHON,
         "-c", "import time; time.sleep(1); raise SystemExit(4)"]
    )  # fmt: skip
    out, err = capfd.readouterr()
    # The snapshots were printed, so sgrud did its job: status 0, and the
    # child's own code is in the message.
    assert code == 0
    assert out.count("pid ") >= 1
    assert "exited with code 4" in err


# -- replay -------------------------------------------------------------------


def test_replay_calls_the_interface_with_the_file_and_speed(monkeypatch):
    import sgrud.tui

    calls = []
    monkeypatch.setattr(
        sgrud.tui, "run_replay", lambda path, *, speed=1.0: calls.append((path, speed)) or 7,
        raising=False,
    )  # fmt: skip
    assert cli.main(["replay", "rec.jsonl", "--speed", "2"]) == 7
    assert calls == [("rec.jsonl", 2.0)]


def test_replay_rejects_a_speed_that_is_not_positive(capsys):
    with pytest.raises(SystemExit):
        cli.main(["replay", "rec.jsonl", "--speed", "0"])


# -- profile --lines ------------------------------------------------------------


@pytest.fixture
def fake_profile(monkeypatch):
    monitor = MagicMock()
    monitor.limited = None
    monitor.read_stats.return_value = {}
    hot = Hotspots()
    for line in (10, 10, 11):
        hot.add_frames({1: (Frame("work", "/srv/app.py", line),)})
    sampler = MagicMock()
    sampler.hotspots = hot
    sampler.exited = None
    sampler.errors = 0
    sampler.mode = "cpu"
    sampler.__enter__.return_value = sampler
    monkeypatch.setattr(cli, "open_monitor", lambda *a, **kw: monitor)
    monkeypatch.setattr("sgrud.sampler.Sampler", lambda *a, **kw: sampler)
    return sampler


def test_profile_lines_text(fake_profile, capsys):
    assert cli.main(["profile", "1", "-d", "0", "--lines"]) == 0
    out = capsys.readouterr().out
    assert "hot lines (cpu): 3 samples" in out
    assert "srv/app.py:10  work" in out


def test_profile_lines_json(fake_profile, capsys):
    assert cli.main(["profile", "1", "-d", "0", "--lines", "--json"]) == 0
    data = strict(capsys.readouterr().out)
    assert data["lines"][0] == {
        "funcname": "work",
        "filename": "/srv/app.py",
        "lineno": 10,
        "self_samples": 2,
        "self_percent": pytest.approx(200 / 3),
    }
    assert data["rows"][0]["funcname"] == "work"
    assert cli.main(["profile", "1", "-d", "0", "--json"]) == 0
    assert "lines" not in strict(capsys.readouterr().out)


# -- probe ----------------------------------------------------------------------


def probe_result(**changes: Any) -> ProbeResult:
    base: dict[str, Any] = dict(
        pid=5,
        gc_threshold=(2000, 10, 0),
        gc_count=(1, 2, 3),
        gc_enabled=True,
        gc_frozen=0,
        gc_garbage=0,
        allocated_blocks=100,
        modules=10,
        thread_names=("MainThread",),
        switch_interval=0.005,
        cwd="/",
        elapsed=0.001,
        round_trip=0.01,
    )
    return ProbeResult(**(base | changes))


@pytest.fixture
def fake_probe(monkeypatch):
    monitor = MagicMock()
    monitor.limited = None
    monitor.__enter__.return_value = monitor
    monkeypatch.setattr(cli, "open_monitor", lambda *a, **kw: monitor)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    return monitor


def test_probe_passes_tracemalloc_options(fake_probe):
    fake_probe.probe.return_value = probe_result(tracemalloc_tracing=True, tracemalloc_nframes=5)
    assert cli.main(["probe", "1", "--tracemalloc", "start", "--nframes", "5"]) == 0
    kwargs = fake_probe.probe.call_args.kwargs
    assert (kwargs["tracemalloc"], kwargs["nframes"], kwargs["types"]) == ("start", 5, 0)


def test_probe_diff(fake_probe, capsys):
    before = probe_result(tracked=100, types=(TypeCount("dict", 50), TypeCount("app.Node", 10)))
    after = probe_result(tracked=160, types=(TypeCount("dict", 55), TypeCount("app.Node", 65)))
    fake_probe.probe.side_effect = [before, after]
    assert cli.main(["probe", "1", "--diff", "2"]) == 0
    assert [c.kwargs["types"] for c in fake_probe.probe.call_args_list] == [100, 100]
    out = capsys.readouterr().out
    assert "+60 tracked objects over 2s" in out
    assert out.index("app.Node") < out.index("dict")

    fake_probe.probe.side_effect = [before, after]
    assert cli.main(["probe", "1", "--diff", "2", "-t", "5", "--json"]) == 0
    data = strict(capsys.readouterr().out)
    assert data["interval"] == 2
    assert data["growth"][0] == {
        "name": "app.Node",
        "before": 10,
        "after": 65,
        "uncertain": False,
        "delta": 55,
    }


def test_probe_diff_needs_types(fake_probe, capsys):
    assert cli.main(["probe", "1", "--diff", "1", "-t", "0"]) == 1
    assert "type histogram" in capsys.readouterr().err


# -- live targets -----------------------------------------------------------------


@pytest.fixture(scope="module")
def live():
    proc = spawn_target()
    yield proc
    proc.kill()
    proc.wait()


def test_ps_json_is_strict_and_lists_the_target(live, capsys):
    assert cli.main(["ps", "--json"]) == 0
    rows = strict(capsys.readouterr().out)
    pids = {r["pid"] for r in rows} | {r["ppid"] for r in rows}
    assert live.pid in pids
    assert {"pid", "user", "uptime", "rss", "cpu_percent", "access", "cmdline"} <= set(rows[0])


def test_dump_json_is_strict(live, capsys):
    assert cli.main(["dump", str(live.pid), "--json"]) == 0
    data = strict(capsys.readouterr().out)
    assert data["threads"]


def test_diagnose_json(live, capsys):
    assert cli.main(["diagnose", str(live.pid), "-d", "1", "--json"]) == 0
    data = strict(capsys.readouterr().out)
    assert data["snapshots"] >= 2 and data["samples"] > 0
    for f in data["findings"]:
        assert set(f) == {"severity", "code", "title", "detail"}


def test_diagnose_text(live, capsys):
    assert cli.main(["diagnose", str(live.pid), "-d", "0.5", "--rate", "0"]) == 0
    out = capsys.readouterr().out
    # The live pid may be a venv launcher, whose interpreter child is diagnosed.
    assert out.startswith("pid ") and "snapshots over" in out.splitlines()[0]


def test_watch_captures_once_with_a_profile(live, tmp_path, capsys):
    out = tmp_path / "caps"
    code = cli.main(
        ["watch", str(live.pid), "--when", "uptime > 0", "--once", "--profile", "0.3",
         "-n", "0.2", "--out", str(out)]
    )  # fmt: skip
    assert code == 0
    (capture,) = out.iterdir()
    names = sorted(p.name for p in capture.iterdir())
    assert names == [
        "findings.json",
        "findings.txt",
        "profile.html",
        "snapshot.json",
        "snapshot.txt",
    ]
    strict((capture / "snapshot.json").read_text(encoding="utf-8"))
    err = capsys.readouterr().err
    assert "uptime > 0" in err and "captured to" in err and "1 capture in" in err


def test_watch_refuses_an_unwritable_output(live, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    code = cli.main(["watch", str(live.pid), "--when", "cpu > 1", "--out", str(blocker / "x")])
    assert code == 1
    assert "cannot write captures" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "nt", reason="the access hint differs per platform")
def test_resolve_target_keeps_pids_and_run():
    assert cli.resolve_target("123") == "123"
    assert cli.resolve_target("run") == "run"


def test_open_monitor_rejects_a_command_without_run():
    with pytest.raises(SgrudError, match="only makes sense with `run`"):
        cli.open_monitor("1", ["python"])
    with pytest.raises(SgrudError, match="needs a command"):
        cli.open_monitor("run", [])


def test_stderr_fd_falls_back_to_2(monkeypatch):
    monkeypatch.setattr(sys, "stderr", SimpleNamespace())
    assert cli._stderr_fd() == 2
