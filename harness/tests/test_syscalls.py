"""A test of the system-call counts, using the real C driver on a small tree.
It checks that subtracting a one-pass run from a two-pass run leaves exactly
the calls a strategy makes for its requests."""

import shutil

import pytest
from harness import bench, syscalls
from protocol import client

C = next(d for d in client.load_drivers() if d.name == "c")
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


def per_pass(built: bench.Built, strategy: str) -> syscalls.Counts:
    run1, one = syscalls.count(C, strategy, built, 1)
    run2, two = syscalls.count(C, strategy, built, 2)
    assert run1.failure is None and run2.failure is None, (run1.stderr, run2.stderr)
    return syscalls.one_pass(one, two)


def test_string_concat_opens_and_closes_once_per_request(built: bench.Built) -> None:
    n = len(FILES)
    assert per_pass(built, "string-concat") == {"openat": (n, 0), "close": (n, 0)}
