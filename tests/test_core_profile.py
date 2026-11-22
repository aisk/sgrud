"""Hotspots: the cap on distinct stacks and line-level counts."""

import pytest

from sgrud.format import format_line_hotspots
from sgrud.models import Frame
from sgrud.profile import GC_KEY, OTHER_GC_STACK, OTHER_KEY, OTHER_STACK, Hotspots

MAIN = Frame("main", "app.py", 1)
GC = Frame("<GC>", "~")
NATIVE = Frame("<native>", "~")


def _work(i: int, line: int = 10) -> Frame:
    return Frame(f"work{i}", "app.py", line)


def _stack_total(hot: Hotspots, tid: int) -> int:
    return sum(count for _, stacks in hot._stacks(tid) for count in stacks.values())


def test_cumulative_stacks_are_capped_and_the_rarest_folded():
    hot = Hotspots(max_stacks=10)
    for _ in range(50):  # a common stack that must survive folding
        hot.add_stacks([(1, (_work(0), MAIN))])
    # A rare one inside a collection, early enough to be among the first folded.
    hot.add_stacks([(1, (GC, _work(99), MAIN))])
    for i in range(1, 30):
        hot.add_stacks([(1, (_work(i), MAIN))])
    hot.add_stacks([(2, (_work(0), MAIN))])

    assert sum(len(by) for _, by in hot._stacks(None)) <= 10 + 2
    stacks = hot._stacks(1)[0][1]
    assert stacks[(("main", "app.py"), ("work0", "app.py"))] == 50
    assert OTHER_STACK in stacks and OTHER_GC_STACK in stacks
    # Every sample still counts somewhere, per thread.
    assert _stack_total(hot, 1) == 50 + 29 + 1
    assert _stack_total(hot, 2) == 1
    # The function counts are not folded.
    rows = {r.funcname: r for r in hot.rows()}
    assert rows["work29"].self_samples == 1 and rows["main"].total_samples == 81
    # A folded collection still counts as one, under the folded stacks.
    gc_samples, samples, sites = hot.gc_sites()
    assert (gc_samples, samples) == (1, 81)
    assert [(s.funcname, s.samples) for s in sites] == [(OTHER_KEY[0], 1)]
    tree = hot.call_tree(thread=1)
    assert tree.total == 80
    assert tree.children[OTHER_KEY].synthetic
    assert any(line.startswith("<other stacks> ") for line in hot.folded(thread=1))
    assert any(line.startswith("<other stacks>;<GC> ") for line in hot.folded(thread=1))


def test_folding_keeps_room_so_it_is_not_done_on_every_sample():
    hot = Hotspots(max_stacks=100)
    for i in range(101):
        hot.add_stacks([(1, (_work(i), MAIN))])
    after_fold = hot._distinct
    assert after_fold <= 91
    hot.add_stacks([(1, (_work(500), MAIN))])
    assert hot._distinct == after_fold + 1
    hot.reset()
    assert hot._distinct == 0 and hot.rows() == []


def test_a_window_is_not_folded_and_expires_exactly(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("sgrud.profile.time.monotonic", lambda: now[0])
    hot = Hotspots(window=10.0, max_stacks=2)
    for i in range(5):
        hot.add_stacks([(1, (_work(i), MAIN))])
        now[0] += 1
    assert len(hot._stacks(1)[0][1]) == 5  # bounded by time instead
    now[0] += 7.5  # the first three samples age out
    assert sorted(r.funcname for r in hot.rows() if r.funcname != "main") == ["work3", "work4"]
    assert [(r.funcname, r.lineno) for r in hot.line_rows()] == [("work3", 10), ("work4", 10)]
    now[0] += 100
    assert hot.rows() == [] and hot.line_rows() == [] and hot._threads == {}


def test_line_rows_count_the_innermost_line():
    hot = Hotspots()
    hot.add_stacks([(1, (_work(1, 10), MAIN))])
    hot.add_stacks([(1, (_work(1, 10), MAIN))])
    hot.add_stacks([(1, (_work(1, 12), MAIN))])
    # Under a marker the line that called into C, or allocated, counts.
    hot.add_stacks([(1, (NATIVE, _work(1, 12), MAIN))])
    hot.add_stacks([(2, (GC, _work(2, 30), MAIN))])
    hot.add_stacks([(2, (NATIVE,))])  # no Python line at all

    rows = hot.line_rows()
    assert [(r.funcname, r.lineno, r.self_samples) for r in rows] == [
        ("work1", 10, 2),
        ("work1", 12, 2),
        ("work2", 30, 1),
    ]
    assert rows[0].self_percent == pytest.approx(100 * 2 / 6)
    assert [(r.lineno, r.self_percent) for r in hot.line_rows(thread=2)] == [(30, 50.0)]
    assert hot.line_rows(thread=3) == []
    assert len(hot.line_rows(limit=1)) == 1
    # Lines do not split the function-level keys.
    assert {r.funcname: r.self_samples for r in hot.rows()}["work1"] == 3
    assert len(hot._stacks(1)[0][1]) == 2

    text = format_line_hotspots(rows, samples=6, rate=100.0)
    lines = text.splitlines()
    assert lines[0] == "hot lines (cpu): 6 samples at 100/s"
    assert lines[2].split() == ["33.3", "2", "app.py:10", "work1"]
    hot.reset()
    assert hot.line_rows() == []
    assert "(no samples)" in format_line_hotspots([], samples=0)


def test_max_stacks_must_be_positive():
    with pytest.raises(ValueError, match="max_stacks"):
        Hotspots(max_stacks=0)


def test_gc_key_is_kept_in_the_folded_gc_stack():
    assert OTHER_GC_STACK[-1] == GC_KEY
