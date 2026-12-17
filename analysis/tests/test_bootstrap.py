"""Tests of the bootstrap intervals, on made-up sessions whose ratios are
known. They check that the intervals respond to how runs and sessions vary,
that a slowdown shared by a strategy and its baseline cancels, that every
session counts the same, and that sessions from differently set-up machines
or that ran different drivers are told apart."""

import math
import random

from analysis import bootstrap

CELL = {"depth": 1, "working_set": "half-L3", "names": None}
NAME = "depth 1, half-L3"


MACHINE = {
    "hostname": "h",
    "platform": "Linux-7.3.6",
    "cmdline": "ro quiet",
    "cpu_model_name": "cpu",
    "cpu_count": 12,
    "cpu_affinity": "4",
    "cpu_config": "governor:performance",
    "aslr": "Full randomization",
}


def session(
    times: dict[str, list[int]],
    fails: tuple[str, ...] = (),
    khz: int = 2_600_000,
    machine: dict | None = None,
    driver_sha: str = "a",
) -> list[dict]:
    """Return the records of a session of the C driver on one cell and target,
    with times giving each strategy's runs, one bucket's lower edge each, in
    nanoseconds. Lower edges that are powers of two times one number make
    geometric means in exactly the same proportions. khz is the speed the CPU
    was limited to, machine replaces fields of MACHINE, and driver_sha is the
    driver's hash."""
    cell = {**CELL, "fails": {"c": {s: "fails" for s in fails}}}
    header = {
        "kind": "header",
        "commit": "x",
        "cells": [cell],
        "machine": {**MACHINE, **(machine or {})},
        "drivers": [{"name": "c", "sha256": {"driver": driver_sha}}],
        "pinned_to": {"cpu": 4},
    }
    records: list[dict] = [header]
    for strategy, runs in times.items():
        for n, lower in enumerate(runs, start=1):
            records.append(
                {
                    "kind": "run",
                    "driver": "c",
                    "target": "tmpfs",
                    "cell": CELL,
                    "strategy": strategy,
                    "run": n,
                    "failure": None,
                    "before": {"max_khz": khz},
                    "after": {"max_khz": khz},
                    "outcomes": [{"ok": True, "label": None, "count": 10, "hist": [[lower, 10]]}],
                }
            )
    return records


def only(rows: list[dict]) -> dict:
    assert len(rows) == 1
    return rows[0]


def rows_for(sessions: list[list[dict]], draws: int = 2000) -> list[dict]:
    rows, _ = bootstrap.intervals(sessions, draws, precision=math.log1p(0.05), seed=1)
    return rows


def test_a_slowdown_shared_by_a_strategy_and_its_baseline_cancels():
    steady = session({"string-concat": [1024, 1024, 1024], "walk-beneath": [2048, 2048, 2048]})
    # Run 2 of both strategies took twice as long, as if the machine slowed
    # for that round.
    slowed = session({"string-concat": [1024, 2048, 1024], "walk-beneath": [2048, 4096, 2048]})
    a, b = only(rows_for([steady])), only(rows_for([slowed]))
    for k in ("ratio", "low", "high"):
        assert math.isclose(a[k], b[k])


def test_spread_between_sessions_widens_the_interval_around_the_estimate():
    def sessions(spread: int) -> list[list[dict]]:
        rng = random.Random(7)
        out = []
        for _ in range(8):
            walk = 2048 + rng.randint(-spread, spread)
            out.append(session({"string-concat": [1024] * 3, "walk-beneath": [walk] * 3}))
        return out

    narrow, wide = only(rows_for(sessions(50))), only(rows_for(sessions(500)))
    for row in (narrow, wide):
        assert row["low"] <= row["ratio"] <= row["high"]
        assert row["t_low"] <= row["ratio"] <= row["t_high"]
    assert wide["high"] - wide["low"] > 2 * (narrow["high"] - narrow["low"])
    assert wide["session_sd"] > narrow["session_sd"]


def test_every_session_counts_the_same_however_many_runs_it_has():
    one_run = session({"string-concat": [1024], "walk-beneath": [4096]})
    five_runs = session({"string-concat": [1024] * 5, "walk-beneath": [1024] * 5})
    # One session's ratio is 4 and the other's 1: their geometric mean is 2.
    assert math.isclose(only(rows_for([one_run, five_runs]))["ratio"], 2.0)


def test_a_strategy_that_fails_the_cells_fixture_has_no_ratio():
    s = session(
        {"string-concat": [1024], "walk-beneath": [2048], "realpath": [4096]}, fails=("realpath",)
    )
    assert [r["strategy"] for r in rows_for([s])] == ["walk-beneath"]


def test_a_ratio_missing_from_a_session_is_left_out_and_named():
    both = session({"string-concat": [1024], "walk-beneath": [2048], "realpath": [4096]})
    without = session({"string-concat": [1024], "walk-beneath": [2048]})
    rows, missing = bootstrap.intervals([both, without], 100, math.log1p(0.05), seed=1)
    assert [r["strategy"] for r in rows] == ["walk-beneath"]
    assert missing == [("c", "tmpfs", NAME, "realpath")]


def test_sessions_with_different_machines_or_drivers_are_told_apart():
    times = {"string-concat": [1024], "walk-beneath": [2048]}
    base = session(times)
    assert bootstrap.differences([base, session(times)], ["a", "b"]) == []
    other_cells = session(times)
    other_cells[0]["cells"].append({**CELL, "symlinks": 4, "fails": {"c": {}}})
    (line,) = bootstrap.differences([base, other_cells], ["a", "b"])
    assert line.startswith("cells differs")
    assert bootstrap.by_cells([base, other_cells, session(times)]) == [[0, 2], [1]]
    faster = session(times, khz=3_200_000)
    (line,) = bootstrap.differences([base, faster], ["a", "b"])
    assert line.startswith("max_khz differs") and "3200000 in b" in line
    newer = session(times, machine={"platform": "Linux-7.3.7"})
    (line,) = bootstrap.differences([base, newer], ["a", "b"])
    assert line.startswith("platform differs")
    rebuilt = session(times, driver_sha="b")
    (line,) = bootstrap.differences([base, rebuilt], ["a", "b"])
    assert line.startswith("c driver differs")
