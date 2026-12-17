"""Tests of how the timing treats a CPU at the wrong speed, with fakes in place
of the drivers and the CPU's readings: a session in bench mode stops at once
and doesn't record the run that saw it, but carries on if the firmware only
moves the base frequency above the CPU's limit. An unpinned session, which
can't qualify anyway, carries on at any speed."""

import io
import json
from pathlib import Path

import pytest
from harness import bench, system, trees
from protocol import client


def reading(limit: int, base: int) -> dict:
    return {"max_khz": limit, "base_khz": base, "platform_profile": None}


GOOD = reading(system.BENCH_KHZ, system.BENCH_KHZ)
COOL = reading(system.BENCH_KHZ, system.BENCH_KHZ + 600_000)
UNCAPPED = reading(system.BENCH_KHZ + 600_000, system.BENCH_KHZ + 600_000)
LOW_BASE = reading(system.BENCH_KHZ, system.BENCH_KHZ - 600_000)
DRIVER = client.Driver("c", (), ("driver",), ("driver",), ("linux",), ("driver",), True)
STRATEGY = client.StrategyInfo("string-concat", "beneath", "concat")
BUILT = trees.Built(
    "tmpfs",
    trees.Cell(1, trees.WorkingSet.HALF_L2),
    "/root",
    Path("/"),
    "f",
    "f",
    (1, 1),
    Path("/requests"),
    10,
)


def time_three_runs(
    monkeypatch: pytest.MonkeyPatch, readings: list[dict], *, any_speed: bool = False
) -> tuple[int, bool]:
    """Time three runs on a CPU whose conditions are readings, one before and
    one after each run. Return how many runs were recorded, and whether
    the timing stopped early."""
    left = iter(readings)
    monkeypatch.setattr(bench, "conditions", lambda cpu: next(left))
    monkeypatch.setattr(client, "time", lambda *args, **kwargs: client.Run())
    out = io.StringIO()
    stopped = False
    try:
        bench.bench([DRIVER], {"c": [STRATEGY]}, [BUILT], 3, 10, 0, out, any_speed=any_speed)
    except SystemExit:
        stopped = True
    return len([json.loads(line) for line in out.getvalue().splitlines()]), stopped


@pytest.mark.parametrize(
    "readings, recorded",
    [
        ([UNCAPPED], 0),  # wrong from the start
        ([GOOD, GOOD, GOOD, LOW_BASE], 1),  # changed during the second run
        ([GOOD, GOOD, UNCAPPED], 1),  # changed between the first and the second
    ],
)
def test_bench_stops_as_soon_as_the_speed_is_wrong(monkeypatch, readings, recorded):
    assert time_three_runs(monkeypatch, readings) == (recorded, True)


def test_an_unpinned_session_carries_on_at_any_speed(monkeypatch):
    assert time_three_runs(monkeypatch, [UNCAPPED] * 6, any_speed=True) == (3, False)


def test_the_base_frequency_may_move_above_the_limit(monkeypatch):
    assert time_three_runs(monkeypatch, [GOOD, COOL, COOL, GOOD, GOOD, GOOD]) == (3, False)
