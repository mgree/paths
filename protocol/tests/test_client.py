"""Tests for the protocol client: strict parsing, label normalization, and
reporting a hang as a timeout. test_conformance.py checks whether drivers
follow the protocol."""

import errno
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
from protocol import client
from treegen import ns
from treegen.build import Sandbox


@pytest.mark.parametrize(
    "stdout, mode",
    [
        ("OUTCOME 1 ok 29 1234\nTIME 5\n", "once"),
        ("OUTCOME 1 error ENOENT\nTIME 5\n", "once"),
        ("OUTCOME 3 ok 29 1\nOUTCOME 2 error escape\n", "race"),
        ("OUTCOME 4 ok\nTIME 400\nWARMUP 2\nHIST 0 96 3\nHIST 0 104 1\n", "time"),
        (
            "OUTCOME 1 error ENOENT\nOUTCOME 2 ok\nTIME 400\nWARMUP 2\nHIST 0 96 1\nHIST 1 96 2\n",
            "time",
        ),
    ],
)
def test_parses_what_the_protocol_allows(stdout, mode):
    run = client.parse_run(stdout, mode)
    assert run.outcomes


@pytest.mark.parametrize(
    "stdout, mode, msg",
    [
        ("", "once", "no outcome"),
        ("OUTCOME 1 ok 29 1234\n", "once", "TIME is expected"),
        ("OUTCOME 2 ok 29 1234\nTIME 5\n", "once", "exactly one call"),
        ("OUTCOME 1 ok\nTIME 5\n", "once", "need dev ino"),
        ("OUTCOME 1 ok 29 1\nTIME 5\nHIST 0 1 1\n", "once", "HIST lines are not"),
        ("OUTCOME 1 ok 29 1\nTIME 5\n", "race", "TIME is not"),
        ("OUTCOME 4 ok\nTIME 400\nHIST 0 96 4\n", "time", "WARMUP is expected"),
        ("OUTCOME 1 ok 29 1\nTIME 5\nWARMUP 0\n", "once", "WARMUP is not expected"),
        ("OUTCOME 4 ok 29 1\nTIME 400\nWARMUP 2\nHIST 0 96 4\n", "time", "take no dev ino"),
        ("OUTCOME 4 ok\nTIME 400\nWARMUP 2\nHIST 0 96 3\n", "time", "do not add up"),
        # The total is right, but the calls are counted against the wrong outcome.
        (
            "OUTCOME 1 error ENOENT\nOUTCOME 2 ok\nTIME 4\nWARMUP 2\nHIST 0 96 2\nHIST 1 96 1\n",
            "time",
            "do not add up",
        ),
        ("OUTCOME 2 ok\nTIME 4\nWARMUP 2\nHIST 0 96 1\nHIST 1 96 1\n", "time", "isn't there"),
        ("OUTCOME 2 ok\nTIME 4\nWARMUP 2\nHIST 0 104 1\nHIST 0 96 1\n", "time", "out of order"),
        ("OUTCOME 4 ok\nTIME 400\nWARMUP 2\nHIST 96 4\n", "time", "unexpected line"),
        ("OUTCOME 1 ok 29 1\nTIME 5\nhello\n", "once", "unexpected line"),
        ("OUTCOME 01 ok 29 1\nTIME 5\n", "once", "unexpected line"),
        ("OUTCOME 1 error has space\nTIME 5\n", "once", "unexpected line"),
        ("OUTCOME 0 error ENOENT\nTIME 5\n", "once", "no outcome"),
    ],
)
def test_rejects_anything_else(stdout, mode, msg):
    with pytest.raises(client.ProtocolError, match=msg):
        client.parse_run(stdout, mode)


def test_list_parses_uncommon_lines():
    out = client.parse_list(
        "STRATEGY openat2-beneath beneath openat2 openat2 with OPENAT2_REGULAR\n"
        "UNAVAILABLE openat2-in-root in_root openat2 no openat2 here\n"
    )
    assert out == [
        client.StrategyInfo(
            "openat2-beneath", "beneath", "openat2", how="openat2 with OPENAT2_REGULAR"
        ),
        client.StrategyInfo("openat2-in-root", "in_root", "openat2", unavailable="no openat2 here"),
    ]


@pytest.mark.parametrize(
    "stdout, msg",
    [
        ("STRATEGY a beneath walk\nSTRATEGY a in_root walk\n", "listed twice"),
        ("STRATEGY a sideways walk\n", "unexpected line"),
        ("STRATEGY a beneath\n", "unexpected line"),  # no mechanism
        ("STRATEGY a beneath teleport\n", "unexpected line"),
        ("STRATEGY Walk_Beneath beneath walk\n", "unexpected line"),
        ("UNAVAILABLE a beneath walk\n", "unexpected line"),  # no reason
    ],
)
def test_list_rejects_anything_else(stdout, msg):
    with pytest.raises(client.ProtocolError, match=msg):
        client.parse_list(stdout)


@pytest.mark.parametrize(
    "table, msg",
    [
        ('[x]\ncommand = ["x"]\n', "has no platforms"),
        ('[x]\ncommand = ["x"]\nplatforms = ["macos"]\n', "not a sys.platform value"),
        (
            '[x]\nbuild = ["make", "-C", "x"]\ncommand = ["x"]\nplatforms = ["linux"]\n',
            "build must be a list of commands",
        ),
    ],
)
def test_registry_rejects_a_driver_that_could_never_run(tmp_path, table, msg):
    """A driver with no platforms, or with a name that sys.platform never has,
    would silently never run. A build written as one command, not a list of
    them, would run each word as a command."""
    path = tmp_path / "drivers.toml"
    path.write_text(table)
    with pytest.raises(ValueError, match=msg):
        client.load_drivers(path)


def test_labels_compare_by_errno_value():
    assert client.same_error("EWOULDBLOCK", "EAGAIN")
    assert client.same_error(f"E{errno.ENOENT}", "ENOENT")
    assert not client.same_error("ENOENT", "ENOTDIR")
    assert client.normalize_label("escape") == "escape"
    assert client.normalize_label("NoSuchFileException") == "NoSuchFileException"
    assert client.normalize_label("E99999") == "E99999"  # no such errno: kept as is


def test_a_hang_is_a_timeout(tmp_path):
    """string-concat blocks when it opens a FIFO that has no writer. This checks
    that the client reports the hang as a timeout."""
    c = next(d for d in client.load_drivers() if d.name == "c")
    client.build(c)
    with Sandbox(tmp_path) as sb:
        os.mkfifo(sb.root / "p")
        run = client.once(
            c.check_command,
            "string-concat",
            "read",
            str(sb.root),
            "p",
            cwd=tmp_path,
            timeout=timedelta(seconds=0.5),
        )
    assert run.failure == "timeout"


def watched_fifo_hang(tmp_path: Path) -> tuple[client.Run, float]:
    """string-concat's hang on a FIFO with no writer, run with watch_fifos and
    a timeout far longer than the hang should take to notice. Returns the run,
    and how long it took in seconds."""
    c = next(d for d in client.load_drivers() if d.name == "c")
    with Sandbox(tmp_path) as sb:
        os.mkfifo(sb.root / "p")
        start = time.monotonic()
        run = client.once(
            c.check_command,
            "string-concat",
            "read",
            str(sb.root),
            "p",
            cwd=tmp_path,
            timeout=timedelta(seconds=30),
            watch_fifos=True,
        )
        return run, time.monotonic() - start


@pytest.mark.parametrize("in_namespace", [False, True], ids=["host", "namespace"])
def test_watching_reports_a_fifo_hang_long_before_the_timeout(tmp_path, in_namespace):
    """In a fixture's namespace, the driver's PID differs from the one /proc
    shows, so the namespace case checks that the client finds it there too."""
    client.build(next(d for d in client.load_drivers() if d.name == "c"))
    if in_namespace:
        if not ns.mounts_available():
            pytest.skip(ns.why_no_mounts() or "")
        run, took = ns.run_in_namespace(watched_fifo_hang, tmp_path)
    else:
        run, took = watched_fifo_hang(tmp_path)
    assert run.failure == client.FIFO_BLOCKED and took < 5


def test_failed_build_reports_what_it_printed():
    # Compiler errors go to standard error; they must reach the exception.
    with pytest.raises(client.BuildError, match="x.c:1: error"):
        client.run_build(["sh", "-c", "echo 'x.c:1: error: expected ;' >&2; exit 2"])


def test_a_driver_that_exits_instead_of_stopping_fails_at_once(tmp_path):
    """A driver that exits before its first stop must fail as soon as it
    exits, not when the timeout runs out. invoke appends the mode and its
    arguments, which sh takes as the script's positional parameters."""
    start = time.monotonic()
    run = client.invoke(
        ("sh", "-c", "exit 3", "sh"),
        "time",
        [],
        cwd=tmp_path,
        timeout=timedelta(seconds=30),
        around_passes=lambda pid, deadline: client.wait_until_stopped(pid, deadline, "first"),
    )
    assert run.failure is not None and "status 3" in run.failure
    assert time.monotonic() - start < 5


def test_the_python_drivers_hashes_cover_the_code_it_loads():
    python = next(d for d in client.load_drivers() if d.name == "python")
    client.build(python)
    hashed = {Path(p).name for p in client.hashes(python.command, python.sources)}
    assert {"driver.py", "walk.py", "strategy.py", "idioms.py", "libpathrs.py"} <= hashed
    assert "libpathrs.so" in hashed


def test_the_hashes_cover_the_c_drivers_libc_and_the_python_drivers_interpreter():
    drivers = {d.name: d for d in client.load_drivers()}
    client.build(drivers["c"])
    c = drivers["c"]
    assert any(Path(p).name == "libc.so.6" for p in client.hashes(c.command, c.sources))
    py = drivers["python"]
    client.build(py)
    assert any(Path(p).name.startswith("python3") for p in client.hashes(py.command, py.sources))


def test_a_source_pattern_that_matches_nothing_is_an_error():
    with pytest.raises(ValueError, match="matches no file"):
        client.hashes(("strategies/python/driver.py",), ("strategies/python/*.pyx",))
