"""Tests of a session's steps, with fakes in place of running them and of
building trees: bench mode is turned off and the trees are removed after any
step fails, and the session fails if bench mode doesn't turn off; the timing
and the counting run while the trees exist; and the timing uses the check
from the same session, and the timing and the counting the same trees, seed
and sweeps."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from harness import session

STAMP = "20261213T000000Z"
SEED = 42
SWEEPS = Path("/some/sweeps.toml")


def fake(fail: str | None = None) -> tuple[list[str], list[list[str]], session.Run, session.Trees]:
    """Return the steps taken, by name, and the commands run, and a runner and
    tree builder that record each and fail the first command naming fail."""
    steps: list[str] = []
    commands: list[list[str]] = []

    def run(command: list[str]) -> int:
        steps.append(step(command))
        commands.append(command)
        return 1 if fail and fail in command else 0

    @contextmanager
    def trees(manifest: Path, seed: int, sweeps_file: Path) -> Generator[None]:
        assert STAMP in manifest.name and seed == SEED and sweeps_file == SWEEPS
        steps.append("trees built")
        try:
            yield
        finally:
            steps.append("trees removed")

    return steps, commands, run, trees


def step(command: list[str]) -> str:
    """Name a command by its benchmode action or module."""
    if command[0] == session.BENCHMODE and command[1] != "run":
        return f"benchmode {command[1]}"
    return command[command.index("-m") + 1]


def value(command: list[str], option: str) -> str:
    return command[command.index(option) + 1]


def test_a_session_times_and_counts_on_its_own_check_trees_and_seed():
    steps, commands, run, trees = fake()
    assert session.session(STAMP, 3, SEED, SWEEPS, run, trees) == 0
    by_step = {step(c): c for c in commands}
    check, timed, counted = (
        by_step[m] for m in ("runner.check", "harness.bench", "harness.syscalls")
    )
    # The check comes first, and the timing uses it.
    assert steps.index("runner.check") < steps.index("harness.bench")
    assert value(timed, "--check") == value(check, "--out")
    # The timing and the counting run while the trees exist, on the same
    # trees and seed.
    for m in ("harness.bench", "harness.syscalls"):
        assert steps.index("trees built") < steps.index(m) < steps.index("trees removed")
    for option in ("--trees", "--seed", "--sweeps"):
        assert value(timed, option) == value(counted, option)
    assert value(timed, "--seed") == str(SEED)
    assert value(timed, "--sweeps") == str(SWEEPS)
    assert all(STAMP in value(c, "--out") for c in (check, timed, counted))


@pytest.mark.parametrize("failing", ["on", "runner.check", "harness.bench"])
def test_bench_mode_is_turned_off_and_the_trees_removed_after_a_step_fails(failing: str):
    # Turning bench mode on can fail after it has changed the machine, so off
    # runs even then.
    steps, _, run, trees = fake(fail=failing)
    assert session.session(STAMP, 3, SEED, SWEEPS, run, trees) == 1
    assert "benchmode off" in steps
    assert ("trees built" in steps) == ("trees removed" in steps)
    assert "harness.syscalls" not in steps


def test_a_session_fails_if_bench_mode_doesnt_turn_off():
    steps, _, run, trees = fake(fail="off")
    assert session.session(STAMP, 3, SEED, SWEEPS, run, trees) == 1
    assert "harness.qualify" not in steps


def test_a_cold_session_times_both_modes_inside_bench_mode():
    _, commands, run, _ = fake()
    assert session.cold_session(STAMP, run) == 0
    timed = [c for c in commands if step(c) == "harness.cold"]
    assert all(c[:2] == [session.BENCHMODE, "run"] for c in timed)
    # One run reads the image from the disk and one from the page cache, and
    # each writes its own file.
    assert sorted("--buffered" in c for c in timed) == [False, True]
    outs = {value(c, "--out") for c in timed}
    assert len(outs) == 2 and all(STAMP in o for o in outs)


@pytest.mark.parametrize("failing", [None, "on", "harness.cold"])
def test_a_cold_session_always_turns_bench_mode_off(failing: str | None):
    steps, _, run, _ = fake(fail=failing)
    assert session.cold_session(STAMP, run) == (0 if failing is None else 1)
    # off runs last whatever failed, and it also unmounts the cold image.
    assert steps[-1] == "benchmode off"


def test_a_cold_session_fails_if_bench_mode_doesnt_turn_off():
    _, _, run, _ = fake(fail="off")
    assert session.cold_session(STAMP, run) == 1
