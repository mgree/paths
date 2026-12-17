"""Tests of the system-call counts, using the real drivers on a small tree.
They check that a count is of exactly the calls a strategy makes for its
requests, that it doesn't change from run to run, as the start and exit of a
driver with a runtime do, and that each strategy makes the calls its
mechanism needs."""

import shutil

import pytest
from harness import syscalls, trees
from protocol import client

DRIVERS = {d.name: d for d in client.load_drivers() if d.runs_here()}
C = DRIVERS["c"]
# Each driver's simplest strategy: join the root and the request, and open.
SIMPLEST = {"c": "string-concat", "rust": "join", "go": "join", "python": "join"}
FILES = ["a/b/c/f", "a/b/c/g", "a/b/d/f"]
# System calls a driver's runtime makes on the main thread now and then, of
# its own accord, during the measured pass. Go's scheduler wakes other threads
# with futex, preempts the main thread with a signal, whose handler ends in
# rt_sigreturn, and grows its heap with mmap. The counts keep them, as real
# costs of the language, but they vary from run to run, so the test of
# repeatability ignores them.
RUNTIME_CALLS = {
    "go": {"futex", "rt_sigreturn", "mmap", "madvise", "epoll_pwait", "sched_yield", "nanosleep"},
}

pytestmark = pytest.mark.skipif(shutil.which("strace") is None, reason="strace isn't installed")


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> trees.Built:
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
    cell = trees.Cell(3, trees.WorkingSet.HALF_L2)
    return trees.Built(
        "tmpfs",
        cell,
        str(root),
        cwd,
        FILES[0],
        FILES[0],
        (st.st_dev, st.st_ino),
        requests,
        len(FILES),
    )


def counts(driver: client.Driver, strategy: str, built: trees.Built) -> syscalls.Counts:
    run, counted = syscalls.count(driver, strategy, built)
    assert run.failure is None, run.stderr
    return counted


def test_string_concat_opens_and_closes_once_per_request(built: trees.Built) -> None:
    n = len(FILES)
    assert counts(C, "string-concat", built) == {"openat": (n, 0), "close": (n, 0)}


@pytest.mark.parametrize("name", sorted(DRIVERS))
def test_counts_are_the_same_from_run_to_run(built: trees.Built, name: str) -> None:
    """The calls a strategy makes don't change from run to run; those its
    language's runtime makes on its own may."""
    driver = DRIVERS[name]
    client.build(driver)
    runtime = RUNTIME_CALLS.get(name, set())  # ignored calls for this driver

    def strategy_calls() -> syscalls.Counts:
        counted = counts(driver, SIMPLEST[name], built)
        return {call: n for call, n in counted.items() if call not in runtime}

    first = strategy_calls()
    assert first, "the strategy made no system calls"
    for _ in range(4):
        assert strategy_calls() == first


# System calls that look a path up, as opposed to working on a descriptor.
LOOKUPS = {"openat", "openat2", "readlink", "readlinkat", "newfstatat", "statx", "lstat", "stat"}
# Every request in FILES has this many components.
COMPONENTS = 4


def offered() -> list[tuple[str, client.StrategyInfo]]:
    """Return every strategy each driver here offers and can run, with the
    driver's name, building the drivers first."""
    out = []
    for name, driver in DRIVERS.items():
        client.build(driver)
        out += [(name, s) for s in client.list_strategies(driver.command) if not s.unavailable]
    return out


@pytest.mark.parametrize(
    "name, strategy", offered(), ids=lambda x: x if isinstance(x, str) else x.name
)
def test_a_strategy_makes_the_calls_its_mechanism_needs(
    built: trees.Built, name: str, strategy: client.StrategyInfo
) -> None:
    """A strategy's mechanism, as list gives it, matches the system calls it
    makes: a strategy that says it concatenates looks up the file once, by
    its whole path, and one that says it walks opens every component."""
    counted = counts(DRIVERS[name], strategy.name, built)
    calls = {call: n for call, (n, _) in counted.items()}
    n = len(FILES)
    per_component = COMPONENTS * n
    match strategy.mechanism:
        case "concat" | "logical":
            assert sum(calls.get(c, 0) for c in LOOKUPS) == n, calls
        case "resolve":
            assert calls.get("openat") == n, calls
            assert sum(calls.get(c, 0) for c in LOOKUPS - {"openat"}) >= per_component, calls
        case "walk":
            assert calls.get("openat", 0) >= per_component, calls
        case "openat2" | "openat2-walk":
            assert calls.get("openat2", 0) >= n, calls
