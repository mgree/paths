"""Tests of the system-call counts, using the real drivers on a small tree.
They check that a count is of exactly the calls a strategy makes for its
requests, and that it doesn't change from run to run, as the start and exit
of a driver with a runtime do."""

import shutil

import pytest
from harness import bench, syscalls
from protocol import client

DRIVERS = {d.name: d for d in client.load_drivers() if d.runs_here()}
C = DRIVERS["c"]
# Each driver's simplest strategy: join the root and the request, and open.
SIMPLEST = {"c": "string-concat", "rust": "join", "go": "join", "python": "join"}
FILES = ["a/b/c/f", "a/b/c/g", "a/b/d/f"]

pytestmark = pytest.mark.skipif(shutil.which("strace") is None, reason="strace isn't installed")


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> bench.Built:
    client.build(C)
    base = tmp_path_factory.mktemp("tree")
    root = base / "root"
    for f in FILES:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).touch()
    cwd = base / "cwd"
    cwd.mkdir()
    requests = base / "requests"
    client.write_requests(requests, FILES)
    st = (root / FILES[0]).stat()
    cell = bench.Cell(3, bench.WorkingSet.HALF_L2)
    return bench.Built(
        "tmpfs", cell, str(root), cwd, FILES[0], (st.st_dev, st.st_ino), requests, len(FILES)
    )


def counts(driver: client.Driver, strategy: str, built: bench.Built) -> syscalls.Counts:
    run, counted = syscalls.count(driver, strategy, built)
    assert run.failure is None, run.stderr
    return counted


def test_string_concat_opens_and_closes_once_per_request(built: bench.Built) -> None:
    n = len(FILES)
    assert counts(C, "string-concat", built) == {"openat": (n, 0), "close": (n, 0)}


@pytest.mark.parametrize("name", sorted(DRIVERS))
def test_counts_are_the_same_from_run_to_run(built: bench.Built, name: str) -> None:
    driver = DRIVERS[name]
    client.build(driver)
    first = counts(driver, SIMPLEST[name], built)
    assert first, "the strategy made no system calls"
    for _ in range(4):
        assert counts(driver, SIMPLEST[name], built) == first
