"""Tests for analysis.writeup: that it refuses stored files that disagree,
and counts each fixture under the right threat models."""

import pytest

from analysis import writeup
from treegen.spec import Fixture, parse_fixture


def bench(cells: list[dict], sweeps: str = "depth+working-set", check: str = "check") -> list[dict]:
    """A benchmark session with just what writeup.disagreements reads."""
    header = {
        "kind": "header",
        "sweeps": sweeps.split("+"),
        "cells": cells,
        "drivers": [{"name": "c", "sha256": {"driver": "a"}}],
        "machine": {},
        "pinned_to": {"cpu": 2},
        "correctness": {"sha256": check},
    }
    run = {"kind": "run", "failure": None, "before": {"max_khz": 2_600_000}}
    return [header, run]


CELL = {"depth": 16, "working_set": "half-L3", "names": None, "fixture": None}
LINKS = CELL | {"symlinks": 4}


def check_header(driver_sha: str = "a", kernel: str = "7.3.6") -> dict:
    return {"kernel": kernel, "drivers": {"c": {"sha256": {"driver": driver_sha}}}}


@pytest.mark.parametrize("other", [check_header(driver_sha="b"), check_header(kernel="7.4")])
def test_checks_with_another_driver_or_kernel_are_refused(other):
    assert writeup.check_differences([check_header(), other], ["a", "b"])


def judged(fixture: str, verdict: str, strategy: str = "walk-beneath") -> dict:
    return {
        "driver": "c",
        "strategy": strategy,
        "fixture": fixture,
        "root_shape": "plain",
        "verdict": verdict,
    }


def test_checks_that_disagree_are_refused():
    old = [{}, judged("dotdot-escape", ".")]
    new = [{}, judged("dotdot-escape", "X")]
    _, found = writeup.verdicts([old, new], ["old", "new"])
    assert len(found) == 1 and "old" in found[0] and "new" in found[0]


def test_a_check_from_before_a_fixture_was_added_lacks_it():
    old = [{}, judged("dotdot-escape", ".")]
    new = [{}, judged("dotdot-escape", "."), judged("dotdot-inside", "E")]
    out, found = writeup.verdicts([old, new], ["old", "new"])
    assert not found
    assert out["c", "walk-beneath", "dotdot-inside", "plain"] == "E"


def disagreements(benches: dict[str, list[dict]], fixture: str = "f"):
    """What writeup.disagreements finds in these sessions, with one check that
    judges one fixture."""
    checks = {"check-a": [check_header(), judged(fixture, ".")]}
    return writeup.disagreements(benches, checks, {"check"}, {"f"})[1]


AGREE = {"bench-a": bench([CELL]), "bench-b": bench([LINKS], sweeps="symlinks")}


def test_files_that_agree_are_accepted():
    """Sessions that ran different sweeps combine. Each test below changes
    one thing about these files."""
    assert disagreements(AGREE) == []


def test_a_session_whose_check_is_not_stored_is_refused():
    (line,) = disagreements(AGREE | {"bench-a": bench([CELL], check="another check")})
    assert line.startswith("bench-a:")


def test_a_check_of_a_fixture_that_no_longer_exists_is_refused():
    (line,) = disagreements(AGREE, fixture="gone")
    assert "gone" in line


def test_sessions_that_never_timed_the_headline_cell_are_refused():
    (line,) = disagreements({"bench-b": AGREE["bench-b"]})
    assert writeup.HEADLINE_CELL in line


@pytest.mark.parametrize(
    "other",
    [
        bench([CELL], sweeps="depth"),  # the same cells under another name
        bench([CELL | {"depth": 32}], sweeps="symlinks"),  # other cells under the same name
    ],
)
def test_sessions_whose_sweep_names_and_cells_disagree_are_refused(other):
    (line,) = disagreements(AGREE | {"bench-c": other})
    assert "sweeps" in line


def fixture(name: str, threat: str, op: str = "read", **more) -> Fixture:
    data = {
        "hazard": "h",
        "threat": threat,
        "about": "a",
        "root": {"dirs": ["p"]},
        "request": {"op": op, "path": "x"},
        "expect": {"result": "refused"},
    }
    return parse_fixture(data | more, name)


FIXTURES = [
    fixture("benign-read", "benign"),
    fixture("request-read", "request"),
    fixture("tree-read", "tree"),
    fixture("tree-write", "tree", op="write"),
    fixture("proc", "request", mounts=[{"at": "p", "type": "proc"}]),
]


@pytest.mark.parametrize(
    ("model", "counted"),
    [
        ("static", {"benign-read", "request-read"}),
        ("tree", {"benign-read", "request-read", "tree-read", "tree-write"}),
    ],
)
def test_each_model_counts_its_own_fixtures(model, counted):
    """Each fixture is failed by one strategy of its own, so a strategy is
    counted under a model exactly when its fixture is."""
    found = {("c", f.name, f.name, "plain"): "X" for f in FIXTURES}
    got = writeup.counts(found, FIXTURES, writeup.MODELS[model])
    assert {s for _, s in got} == counted
    assert all(c == {"passed": 0, "judged": 1, "escaped": 1, "wrong_file": 0} for c in got.values())


def test_skips_and_other_root_shapes_are_not_counted():
    found = {
        ("c", "s", "benign-read", "plain"): "-",
        ("c", "s", "request-read", "symlinked"): "X",
        ("c", "s", "tree-read", "plain"): ".",
    }
    got = writeup.counts(found, FIXTURES, writeup.MODELS["tree"])
    assert got["c", "s"] == {"passed": 1, "judged": 1, "escaped": 0, "wrong_file": 0}


def test_hazards_put_each_fixture_once_under_its_hazard_and_threat():
    fixtures = [*FIXTURES, fixture("other", "tree", hazard="g")]
    rows = writeup.hazards(fixtures).splitlines()
    head = [c.strip() for c in rows[0].strip("|").split("|")]
    cells = {}
    for row in rows[2:]:
        if not row.startswith("|"):
            break
        hazard, *rest = (c.strip() for c in row.strip("|").split("|"))
        for threat, cell in zip(head[1:], rest, strict=True):
            for name in filter(None, cell.split(", ")):
                assert name not in cells
                cells[name] = (hazard, threat)
    assert cells == {
        "`benign-read`": ("h", "benign"),
        "`request-read`": ("h", "request"),
        "`tree-read`": ("h", "tree"),
        "`tree-write`": ("h", "tree"),
        "`proc`†": ("h", "request"),
        "`other`": ("g", "tree"),
    }


def test_strategies_put_each_strategy_once_under_its_mechanism_and_driver():
    drivers = [
        {"name": "c", "strategies": ["a", "b"], "mechanisms": {"a": "walk", "b": "walk"}},
        {"name": "go", "strategies": ["a"], "mechanisms": {"a": "openat2"}},
    ]
    rows = writeup.strategies(drivers).splitlines()
    head = [c.strip() for c in rows[0].strip("|").split("|")]
    cells = []
    for row in rows[2:]:
        if not row.startswith("|"):
            break
        mechanism, *rest = (c.strip() for c in row.strip("|").split("|"))
        for driver, cell in zip(head[1:], rest, strict=True):
            cells += [(driver, name, mechanism) for name in filter(None, cell.split(", "))]
    assert sorted(cells) == [
        ("c", "`a`", "`walk`"),
        ("c", "`b`", "`walk`"),
        ("go", "`a`", "`openat2`"),
    ]
