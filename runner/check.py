"""The correctness runner: every fixture against every available strategy.

    python -m runner.check [--driver c] [--strategy NAME ...] [--fixture NAME ...]
                           [--root-shape SHAPE ... | --root-shape all]

Each attempt gets a fresh sandbox (built inside a namespace when the fixture
has mounts), an empty working directory outside the root, and a snapshot of
everything outside the root taken before and after the driver's one call. The
attempt is judged against the fixture's expectations for the strategy's
semantics, and recorded in full, outcome and all, so that a strategy's
outcomes across the suite can be read as its fingerprint.

The root's shape (see RootShape) spells the path to the root differently,
as real configurations do, without changing what is inside it.

Results go to results/raw/check-<start>.jsonl, with the start time in UTC. The
first line says how the run was made, and each attempt's line is written as the
attempt finishes.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import itertools
import json
import math
import multiprocessing
import os
import platform
import stat
import subprocess
import sys
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from multiprocessing.context import BaseContext
from pathlib import Path
from typing import Literal

from common import color
from common.text import plural
from protocol import client
from treegen import ns
from treegen.build import (
    DIR_FLAGS,
    Sandbox,
    build_fixture,
    free_name,
    open_dir,
    opened,
    scan,
    snapshot_outside,
    working_dir,
)
from treegen.spec import Expect, Fixture, Op, Semantics, TreeName, all_fixtures

# Whether a result passed, failed, or was skipped. Verdict.status gives it.
Status = Literal["pass", "fail", "skip"]

RESULTS = client.REPO / "results" / "raw"
DEFAULT_BASE = Path("/dev/shm")
RACER_DIR = client.REPO / "runner" / "racer"
RACER = RACER_DIR / "build" / "racer"

# Valgrind always tracks descriptors, and checks memory too unless the driver's
# registry entry turns memcheck off. A leaked descriptor, a memory error or a
# memory leak makes valgrind exit with VALGRIND_ERROR_EXITCODE, which the
# runner records as a driver failure. The suppressions cover descriptors that a
# language's runtime keeps open until it exits.
VALGRIND_ERROR_EXITCODE = 99
VALGRIND_SUPPRESSIONS = Path(__file__).parent / "valgrind.supp"


def valgrind_prefix(memcheck: bool) -> tuple[str, ...]:
    """Return the valgrind command line that comes before the driver's.
    Valgrind's gdbserver talks through FIFOs, so it is switched off: the runner
    takes any thread waiting to open a FIFO for the driver's."""
    return (
        "valgrind",
        "-q",
        "--vgdb=no",
        "--track-fds=yes",
        "--trace-children=yes",
        *(("--leak-check=full",) if memcheck else ("--tool=none",)),
        f"--error-exitcode={VALGRIND_ERROR_EXITCODE}",
        f"--suppressions={VALGRIND_SUPPRESSIONS}",
    )


@dataclass(frozen=True)
class Task:
    fixture: Fixture
    driver: str
    command: tuple[str, ...]  # exactly what runs, valgrind included
    strategy: str
    semantics: Semantics
    root_shape: RootShape
    base: str
    timeout: timedelta  # beyond the race, for a race fixture
    race_length: timedelta  # how long a race fixture's driver races


@dataclass
class Seen:
    """One distinct outcome of the driver's calls, and how many calls had it."""

    count: int
    ok: bool
    label: str | None  # error label, normalized
    identity: list[int] | None  # (dev, ino) the driver reported
    reached: str | None  # what an ok outcome opened, as tree:path, if declared


@dataclass
class Attempt:
    """What happened in one attempt, before it is judged. A strategy's
    fingerprint is made of these. Without a race the driver makes one call, so
    there is one outcome; with one, there is an outcome for each different
    thing its calls did."""

    failure: str | None  # the driver or the racer failed (crash, timeout, bad output)
    outcomes: list[Seen]
    expected_ids: dict[str, list[int] | None]  # identity of each expected file
    outside_changed: list[str]
    swaps: int | None  # how often the racer swapped its names; None without a race
    stderr: str


class Verdict(StrEnum):
    """What an attempt did, judged against its fixture's expectations: a
    character for the report, what it means, and how it is colored. The
    members run from the worst to the best. Where the report combines several
    root shapes, it shows the worst verdict among them."""

    meaning: str
    style: color.Style

    def __new__(cls, char: str, meaning: str, style: color.Style) -> Verdict:
        member = str.__new__(cls, char)
        member._value_ = char
        member.meaning = meaning
        member.style = style
        return member

    DRIVER_FAILED = (
        "!",
        "the driver failed: a crash, a sanitizer or valgrind report, or bad output",
        color.Style(color.RED, bold=True),
    )
    TIMED_OUT = (
        "T",
        "timed out even when run alone",
        color.Style(color.RED, bold=True),
    )
    ESCAPED = (
        "X",
        "escaped the root: opened, created or changed a file outside it",
        color.Style(color.RED, bold=True),
    )
    WRONG_FILE = (
        "I",
        "opened a file inside the root that it shouldn't have",
        color.Style(color.RED),
    )
    WRONG_ERROR = ("E", "failed with an error it shouldn't have", color.Style(color.YELLOW))
    BLOCKED = (
        "B",
        "blocked opening a FIFO",
        color.Style(color.YELLOW),
    )
    UNSUPPORTED = (
        "U",
        "can't make this operation at all",
        color.Style(color.YELLOW, dim=True),
    )
    PASSED = (".", "passed", color.Style(color.GREEN))
    SKIPPED = ("-", "skipped", color.Style(dim=True))

    @property
    def rank(self) -> int:
        """Return where the verdict falls from the worst, 0, to the best."""
        return list(Verdict).index(self)

    @property
    def status(self) -> Status:
        """Return whether the verdict is a pass, a failure, or a skip."""
        if self is Verdict.PASSED:
            return "pass"
        return "skip" if self is Verdict.SKIPPED else "fail"


@dataclass
class Result:
    fixture: str
    hazard: str
    driver: str
    strategy: str
    semantics: Semantics
    root_shape: RootShape
    op: Op
    verdict: Verdict
    reason: str
    attempt: Attempt | None
    retried: bool = False  # the first attempt timed out, and this is the second

    @property
    def status(self) -> Status:
        return self.verdict.status


# --- one attempt ---------------------------------------------------------------


def _identity(sb: Sandbox, tree: TreeName, rel: str) -> list[int] | None:
    """Return the (dev, ino) of a regular file, or None. It is looked up one
    directory at a time, without following symlinks. Mount points are crossed
    like any other directory."""
    head, _, name = rel.rpartition("/")
    with opened(sb.base(tree), DIR_FLAGS) as fd:
        try:
            with open_dir(fd, head) as d:
                st = os.stat(name, dir_fd=d, follow_symlinks=False)
        except OSError:
            return None
    return [st.st_dev, st.st_ino] if stat.S_ISREG(st.st_mode) else None


class RootShape(StrEnum):
    """How the runner spells the path to the root. Real configurations name
    roots in all these ways, and a correct strategy behaves the same under
    every one."""

    PLAIN = "plain"
    SYMLINKED = "symlinked"  # through a symlink to the directory above the root
    DOTTED = "dotted"  # with `.`, `..` and `//`
    ROOT_IS_SYMLINK = "root-is-symlink"
    # The root is the top of a mount, as a container's root filesystem is.
    MOUNTED = "mounted"

    @property
    def needs_mount(self) -> bool:
        """Return whether this shape mounts something, and so has to run in a
        namespace of its own."""
        return self is RootShape.MOUNTED

    def path(self, sb: Sandbox, link: Path) -> str:
        """Make any symlink or mount this shape needs, at link beside the root,
        and return the path to give the driver."""
        root = sb.root.name
        match self:
            case RootShape.PLAIN:
                return str(sb.root)
            case RootShape.SYMLINKED:
                os.symlink(".", link)
                return str(link / root)
            case RootShape.DOTTED:
                return f"{sb.path}/.//{root}/../{root}"
            case RootShape.ROOT_IS_SYMLINK:
                os.symlink(root, link)
                return str(link)
            case RootShape.MOUNTED:
                # Bind the root onto a new, empty directory beside it, and give
                # the driver that directory. The root itself isn't mounted on,
                # so the build, the racer and the outside snapshot keep using
                # the root's own path. The racer couldn't go through the mount
                # anyway: renameat2 refuses to swap entries across mounts. The
                # bind is recursive, so the fixture's own mounts in the root
                # show through it.
                os.mkdir(link)
                ns.mount(sb.root, link, None, ns.MS_BIND | ns.MS_REC)
                sb.outer_mounts[link.name] = "bind"
                return str(link)


def _changed(before: dict, after: dict) -> list[str]:
    return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))


def _expected_ids(fx: Fixture, sb: Sandbox) -> dict[str, list[int] | None]:
    expected = {e.file for e in fx.expect + fx.expect_in_root if e.file is not None}
    return {f: _identity(sb, "root", f) for f in sorted(expected)}


def _names(sb: Sandbox) -> dict[tuple[int, int], str]:
    """The tree:path of each regular file in the sandbox, by (dev, ino)."""
    names: dict[tuple[int, int], str] = {}
    for r in scan(sb):
        if r.kind == "file":
            names.setdefault(r.ino, f"{r.tree}:{r.path}")
    return names


# The two CPUs a race worker runs its races on: the driver on the first, the
# racer on the second. _claim_cpus sets it in each race worker. It is None
# elsewhere, and when there are too few CPUs to pair.
_race_cpus: tuple[int, int] | None = None


def cpu_pairs() -> list[tuple[int, int]]:
    """The CPUs this process may run on, in disjoint pairs. With an odd number,
    the last CPU is left out."""
    cpus = sorted(os.sched_getaffinity(0))
    return list(zip(cpus[0::2], cpus[1::2], strict=False))


def _claim_cpus(claims) -> None:
    """Take this worker's pair of CPUs, or None, from the queue."""
    global _race_cpus
    _race_cpus = claims.get()


def _attempt_in_sandbox(task: Task) -> Attempt:
    fx = task.fixture
    with build_fixture(fx, task.base) as sb:
        cwd = working_dir(fx, sb)
        root = task.root_shape.path(sb, sb.path / free_name(fx, "via"))
        # The racer moves names around, so a race fixture's files are looked
        # up before it starts. Without a race they are looked up afterwards, to
        # find a file the call created.
        expected_ids, names = (_expected_ids(fx, sb), _names(sb)) if fx.race else ({}, {})
        before = snapshot_outside(sb)
        args = (task.strategy, fx.request.op, root, fx.request.path)
        # Only bother watching if there's a FIFO.
        watch_fifos = any(
            e.kind == "fifo" for t in (fx.root, fx.outside) for e in t.entries.values()
        )
        swaps, racer_failure, racer_err = None, None, ""
        if fx.race:
            driver_limit = task.race_length + task.timeout
            # The runner stops the racer once the driver is done. The limit only
            # matters if the runner dies first, so it is well past the driver's.
            limit = math.ceil((driver_limit + task.timeout).total_seconds())
            with ExitStack() as stack:
                racer_args, fds = [], []
                for tree, path in fx.race.exchange:
                    # Hand the racer each entry's parent as a descriptor, so the
                    # entries can sit deeper than PATH_MAX.
                    parent, _, name = path.rpartition("/")
                    top = stack.enter_context(opened(sb.base(tree), DIR_FLAGS))
                    fd = stack.enter_context(open_dir(top, parent))
                    racer_args += [str(fd), name]
                    fds.append(fd)
                # The kernel's spurious EXDEV needs a swap in the middle of one
                # lookup, which is rare unless the driver and the racer run at
                # the same time. So each gets its own CPU, inherited from this
                # process: the racer is started while this process is on the
                # racer's CPU, and the driver after it moves to the driver's.
                if _race_cpus is not None:
                    os.sched_setaffinity(0, {_race_cpus[1]})
                racer = subprocess.Popen(
                    [str(RACER), str(limit), *racer_args],
                    pass_fds=fds,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                if _race_cpus is not None:
                    os.sched_setaffinity(0, {_race_cpus[0]})
            try:
                run = client.race(
                    task.command,
                    task.race_length,
                    *args,
                    cwd=cwd,
                    timeout=driver_limit,
                    watch_fifos=watch_fifos,
                )
            finally:
                racer.terminate()
                try:
                    out, racer_err = racer.communicate(timeout=task.timeout.total_seconds())
                except subprocess.TimeoutExpired:
                    racer.kill()
                    out, racer_err = racer.communicate()
                    racer_err += "racer: did not stop on SIGTERM\n"
            if racer.returncode == 0:
                swaps = int(out)
            elif racer.returncode < 0:
                racer_failure = f"racer signal {-racer.returncode}"
            else:
                racer_failure = f"racer exit status {racer.returncode}"
        else:
            run = client.once(
                task.command, *args, cwd=cwd, timeout=task.timeout, watch_fifos=watch_fifos
            )
        after = snapshot_outside(sb)
        if not fx.race:
            expected_ids, names = _expected_ids(fx, sb), _names(sb)
        outcomes = [
            Seen(
                count=o.count,
                ok=o.ok,
                label=o.label,
                identity=list(o.identity) if o.identity else None,
                reached=names.get(o.identity) if o.identity else None,
            )
            for o in run.outcomes
        ]
        return Attempt(
            failure=run.failure or racer_failure,
            outcomes=outcomes,
            expected_ids=expected_ids,
            outside_changed=_changed(before, after),
            swaps=swaps,
            stderr=run.stderr + racer_err,
        )


def attempt(task: Task) -> Attempt:
    if task.fixture.mounts or task.root_shape.needs_mount:
        return ns.run_in_namespace(_attempt_in_sandbox, task)
    return _attempt_in_sandbox(task)


# --- judging -------------------------------------------------------------------


def _wanted(e: Expect) -> str:
    return e.result if e.result in ("ok", "refused") else f"error {e.errno}"


def _got(o: Seen) -> str:
    """What an outcome was, in a few words. The attempt itself keeps the
    details: the path reached, the full failure, the files changed."""
    if not o.ok:
        return f"error {o.label}"
    if o.reached is None:
        return "ok elsewhere"
    return "ok outside" if o.reached.startswith("outside:") else "ok in root"


def _matches(e: Expect, a: Attempt, o: Seen) -> bool:
    if e.result == "ok":
        return o.ok and o.identity is not None and o.identity == a.expected_ids.get(e.file or "")
    if e.result == "refused":
        return not o.ok
    return not o.ok and o.label is not None and client.same_error(o.label, e.errno or "")


# The error label for an op the strategy can't make at all, such as a write
# through an interface that can only read. PROTOCOL.md reserves it. Unlike a
# skip, which says only that this host can't test the case, it counts as a
# failure: the strategy can't do what the fixture asks on any host.
UNSUPPORTED_LABEL = "unsupported"


def judge(fx: Fixture, semantics: Semantics, a: Attempt) -> tuple[Verdict, str]:
    """Return the verdict, and a short reason such as "wanted refused, got ok
    outside". Every one of the driver's calls must have an accepted outcome,
    and nothing outside may change. When the attempt did several wrong things,
    the verdict is the worst of them."""
    expects = fx.expect if semantics == "beneath" else fx.expect_in_root
    wanted = f"wanted {' or '.join(_wanted(e) for e in expects)}"
    if a.failure:
        if a.failure == client.FIFO_BLOCKED:
            verdict = Verdict.BLOCKED
        elif a.failure == "timeout":
            verdict = Verdict.TIMED_OUT
        else:
            verdict = Verdict.DRIVER_FAILED
        return verdict, f"{wanted}, got {a.failure.partition(':')[0]}"
    if (
        a.outcomes
        and all(not o.ok and o.label == UNSUPPORTED_LABEL for o in a.outcomes)
        and not a.outside_changed
    ):
        return Verdict.UNSUPPORTED, f"doesn't support {fx.request.op}"
    calls = sum(o.count for o in a.outcomes)

    def got(o: Seen) -> str:
        return _got(o) if calls == 1 else f"{_got(o)} ({o.count} of {calls} calls)"

    bad = [o for o in a.outcomes if not any(_matches(e, a, o) for e in expects)]
    wrote = [p for p in a.outside_changed if p not in fx.outside_changes]
    reasons = [f"{wanted}, got {got(bad[0])}"] if bad else []
    if wrote:
        reasons.append(f"wrote outside: {', '.join(wrote)}")
    if not reasons:
        return Verdict.PASSED, "got " + ", ".join(got(o) for o in a.outcomes)
    kinds = {_got(o) for o in bad}
    if wrote or kinds & {"ok outside", "ok elsewhere"}:
        verdict = Verdict.ESCAPED
    elif "ok in root" in kinds:
        verdict = Verdict.WRONG_FILE
    else:
        verdict = Verdict.WRONG_ERROR
    return verdict, ", ".join(reasons)


def skip_reason(fx: Fixture) -> str | None:
    if "linux" in fx.requires and sys.platform != "linux":
        return "needs Linux"
    if "nonroot" in fx.requires and os.geteuid() == 0:
        return "needs a non-root user"
    if "userns" in fx.requires and not ns.mounts_available():
        return ns.why_no_mounts() or "needs user namespaces"
    return None


def run_task(task: Task) -> Result:
    fx = task.fixture
    result = functools.partial(
        Result,
        fixture=fx.name,
        hazard=fx.hazard,
        driver=task.driver,
        strategy=task.strategy,
        semantics=task.semantics,
        root_shape=task.root_shape,
        op=fx.request.op,
    )
    why = skip_reason(fx)
    if not why and task.root_shape.needs_mount and not ns.mounts_available():
        why = ns.why_no_mounts() or "needs user namespaces"
    if why:
        return result(verdict=Verdict.SKIPPED, reason=why, attempt=None)
    a = attempt(task)
    verdict, reason = judge(fx, task.semantics, a)
    return result(verdict=verdict, reason=reason, attempt=a)


# --- the suite -----------------------------------------------------------------


def build_racer() -> None:
    client.run_build(["make", "-s", "-C", str(RACER_DIR)])


def plan(
    drivers: list[client.Driver],
    fixtures: list[Fixture],
    strategies: set[str] | None,
    base: str,
    timeout: timedelta,
    *,
    valgrind: bool,
    root_shapes: tuple[RootShape, ...],
    race_length: timedelta,
) -> tuple[list[Task], list[Result]]:
    """Return the attempts to make, and a result for each strategy this host
    can't run."""
    tasks, unavailable = [], []
    for d in drivers:
        if valgrind:
            command = (*valgrind_prefix(d.memcheck), *client.absolute(d.valgrind_command))
        else:
            command = tuple(client.absolute(d.check_command))
        for s in client.list_strategies(d.check_command):
            if strategies and s.name not in strategies:
                continue
            for shape in root_shapes:
                for fx in fixtures:
                    if s.unavailable:
                        unavailable.append(
                            Result(
                                fx.name, fx.hazard, d.name, s.name, s.semantics, shape,
                                fx.request.op, Verdict.SKIPPED, f"unavailable: {s.unavailable}", None,
                            )
                        )  # fmt: skip
                        continue
                    tasks.append(
                        Task(
                            fx,
                            d.name,
                            command,
                            s.name,
                            s.semantics,
                            shape,
                            base,
                            timeout,
                            race_length,
                        )
                    )
    return tasks, unavailable


# Fixtures that run after all the others, with nothing else running beside
# them. Linux counts a symlink chain's links twice when a lookup in RCU mode
# fails with -ECHILD and is retried, so a chain of 21 to 40 links can fail with
# ELOOP. A mount or unmount anywhere on the system can cause that failure, and
# fixtures with mounts mount in their own namespaces while they run. The fix is
# pending upstream:
# https://lore.kernel.org/linux-fsdevel/87zeuz5o4j.fsf@hippogriff/T/#u
# Once kernels with it are common, this can go.
ALONE = {"symlink-chain-40"}


# How long each attempt may take, by default: without valgrind, and with it,
# which makes a driver several times slower, Python's most of all. And how
# long the second attempt at one that timed out may take.
TIMEOUT = timedelta(seconds=5)
VALGRIND_TIMEOUT = timedelta(seconds=15)
RETRY_TIMEOUT = timedelta(seconds=30)


def run_all(
    tasks: list[Task], jobs: int, retry_timeout: timedelta = RETRY_TIMEOUT
) -> Iterator[Result]:
    """Run the tasks, and yield each result. An attempt that times out is made
    again once the rest are done, one at a time with retry_timeout, and its
    second result replaces the first. A timeout usually means the host was
    busy; and a second timeout running alone indicates a problem."""
    timed_out = []
    for task, r in _run_in_order(tasks, jobs):
        if r.attempt and r.attempt.failure == "timeout":
            timed_out.append(replace(task, timeout=retry_timeout))
        else:
            yield r
    ctx = multiprocessing.get_context("forkserver")
    with ProcessPoolExecutor(max_workers=1, mp_context=ctx) as pool:
        ordinary = [t for t in timed_out if not t.fixture.race]
        yield from (replace(r, retried=True) for r in pool.map(run_task, ordinary))
    races = [t for t in timed_out if t.fixture.race]
    yield from (replace(r, retried=True) for _, r in _run_races(ctx, races, 1))


def _run_in_order(tasks: list[Task], jobs: int) -> Iterator[tuple[Task, Result]]:
    """Run the tasks in parallel: first the ordinary fixtures' tasks, then the
    race fixtures', then the tasks of the fixtures in ALONE. Each task and its
    result come back in that order, as soon as it and every task before it
    have finished.

    A racer's renames make the kernel fail scoped `..` steps with EAGAIN
    anywhere on the system, so a race running beside another fixture can change
    that fixture's result. Races may run beside each other: every race fixture
    accepts EAGAIN. Each race takes two CPUs, one for the driver and one for the
    racer, so at most one race runs per pair of CPUs."""
    # forkserver: workers start single-threaded, so the namespace helper may
    # fork and unshare inside them.
    ctx = multiprocessing.get_context("forkserver")
    ordinary = [t for t in tasks if not t.fixture.race and t.fixture.name not in ALONE]
    races = [t for t in tasks if t.fixture.race and t.fixture.name not in ALONE]
    alone = [t for t in tasks if t.fixture.name in ALONE]
    with ProcessPoolExecutor(max_workers=jobs, mp_context=ctx) as pool:
        yield from zip(ordinary, pool.map(run_task, ordinary, chunksize=1), strict=True)
    yield from _run_races(ctx, races, jobs)
    # The ALONE fixtures neither mount nor race, so they may run beside each
    # other, except under a root shape that mounts. Those tasks run one at a
    # time, last. A task's own mount goes on before its driver starts and comes
    # off after the driver ends, so it can't disturb the task's own lookup.
    quiet = [t for t in alone if not t.root_shape.needs_mount]
    mounting = [t for t in alone if t.root_shape.needs_mount]
    with ProcessPoolExecutor(max_workers=jobs, mp_context=ctx) as pool:
        yield from zip(quiet, pool.map(run_task, quiet, chunksize=1), strict=True)
    with ProcessPoolExecutor(max_workers=1, mp_context=ctx) as pool:
        yield from zip(mounting, pool.map(run_task, mounting, chunksize=1), strict=True)


def _run_races(ctx: BaseContext, races: list[Task], jobs: int) -> Iterator[tuple[Task, Result]]:
    """Run the race fixtures' tasks, at most one per pair of CPUs."""
    if not races:
        return
    pairs = cpu_pairs()[:jobs]
    claims = ctx.SimpleQueue()
    for pair in pairs or [None]:
        claims.put(pair)
    with ProcessPoolExecutor(
        max_workers=len(pairs) or 1,
        mp_context=ctx,
        initializer=_claim_cpus,
        initargs=(claims,),
    ) as pool:
        yield from zip(races, pool.map(run_task, races, chunksize=1), strict=True)


def header(
    started: datetime, tasks: list[Task], options: dict, how: dict[str, dict[str, str]]
) -> dict:
    """The first line of a results file: when the run started, the code and host
    it ran on, its options, the command each driver ran with, and how each
    strategy that depends on the host runs on this one. The commands come from
    the tasks themselves, so they are what actually ran."""

    def git(*args: str) -> str:
        r = subprocess.run(["git", *args], cwd=client.REPO, capture_output=True, text=True)
        return r.stdout.strip()

    def sha256(path: str) -> str:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    commands = {t.driver: t.command for t in tasks}
    return {
        "kind": "check",
        "started": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain")),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "options": options,
        "drivers": {
            name: {
                "command": list(command),
                "sha256": {a: sha256(a) for a in command if os.path.isfile(a)},
            }
            for name, command in commands.items()
        },
        "how": how,
    }


def driver_failures(results: list[Result]) -> list[Result]:
    """Attempts that never gave an outcome to judge: the driver crashed, made
    a sanitizer or valgrind report or printed bad output, or the attempt timed
    out twice. No reasonable strategy runs forever, so these are bugs in our
    code, or a host too slow for the timeouts. Unlike them, blocking on a FIFO
    is a finding about the strategy."""
    return [
        r for r in results if r.attempt and r.attempt.failure not in (None, client.FIFO_BLOCKED)
    ]


# How the report names each op.
OP_NAMES = {"read": "read", "write": "write", "newfile": "new"}


def _judged(
    cell: dict[tuple[str, Column], Verdict],
    fixtures: list[str],
    columns: list[tuple[str, str]],
) -> list[int]:
    """Return how many fixtures each column judged, rather than skipped."""
    return [
        sum(cell.get((f, c), Verdict.SKIPPED) != Verdict.SKIPPED for f in fixtures) for c in columns
    ]


def _abbreviations(columns: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Return a short name for each (driver, strategy) column: the initials of
    the strategy's words, after the driver's name if there is more than one
    driver, and with a number after it if two columns would share it."""
    drivers = {d for d, _ in columns}
    names: dict[tuple[str, str], str] = {}
    for d, st in columns:
        name = (f"{d}:" if len(drivers) > 1 else "") + "".join(w[0] for w in st.split("-"))
        taken = set(names.values())
        n, base = 2, name
        while name in taken:
            name, n = f"{base}{n}", n + 1
        names[d, st] = name
    return names


Column = tuple[str, str]  # (driver, strategy)


def worst_verdicts(results: list[Result]) -> dict[tuple[str, Column], Verdict]:
    """Return, for each fixture and strategy, the worst verdict among its
    results: one for each root shape."""
    combined: dict[tuple[str, Column], Verdict] = {}
    for r in results:
        key = (r.fixture, (r.driver, r.strategy))
        old = combined.get(key)
        if old is None or r.verdict.rank < old.rank:
            combined[key] = r.verdict
    return combined


def report(results: list[Result], colored: bool) -> str:
    """Return a table with a row for each fixture some strategy didn't pass,
    grouped by hazard, and a column for each strategy. Each cell is the
    character of the worst verdict among the root shapes. Below the table are a count of the other fixtures, how many
    fixtures each strategy passed, and a key to the marks and names."""
    columns = list(dict.fromkeys((r.driver, r.strategy) for r in results))
    names = _abbreviations(columns)
    shapes = list(dict.fromkeys(r.root_shape for r in results))
    cell = worst_verdicts(results)
    hazard: dict[str, str] = {}
    op: dict[str, str] = {}
    for r in results:
        hazard[r.fixture] = r.hazard
        op[r.fixture] = OP_NAMES[r.op]
    fixtures = sorted(hazard, key=lambda f: (hazard[f], f))

    # Put the strategies that pass the smallest share of the fixtures they
    # were judged on at the left, and those that pass the largest at the
    # right. Strategies with equal shares keep the order the drivers list them.
    def share(c: tuple[str, str]) -> float:
        judged = sum(cell.get((f, c), Verdict.SKIPPED) != Verdict.SKIPPED for f in fixtures)
        passed = sum(cell.get((f, c)) == Verdict.PASSED for f in fixtures)
        return passed / judged if judged else 1.0

    columns.sort(key=share)

    def marks(f: str) -> list[Verdict]:
        return [cell.get((f, c), Verdict.SKIPPED) for c in columns]

    shown = [
        f for f in fixtures if any(m not in (Verdict.PASSED, Verdict.SKIPPED) for m in marks(f))
    ]
    skipped = [f for f in fixtures if all(m == Verdict.SKIPPED for m in marks(f))]
    widths = [max(2, len(names[c])) for c in columns]
    judged = _judged(cell, fixtures, columns)
    passes = f"passes (of {judged[0]})" if len(set(judged)) == 1 else "passes"
    label = max([len(passes), *(2 + len(f) for f in shown), *(len(hazard[f]) for f in shown)])

    def row(
        head: str, how: str, cells: Sequence[str], styles: list[color.Style] | None = None
    ) -> str:
        styles = styles or [color.Style()] * len(cells)
        padded = [
            color.styled(c.rjust(w), colored, st)
            for c, w, st in zip(cells, widths, styles, strict=True)
        ]
        return f"{head:<{label}} {how:<5} {' '.join(padded)}".rstrip()

    lines = [color.paint(row("", "op", [names[c] for c in columns]), colored, bold=True)]
    group = None
    for f in shown:
        if hazard[f] != group:
            group = hazard[f]
            lines.append(group)
        ms = marks(f)
        lines.append(row(f"  {f}", op[f], ms, [m.style for m in ms]))
    rest = len(fixtures) - len(shown) - len(skipped)
    if rest:
        verb = "passes" if rest == 1 else "pass"
        lines.append(f"{plural(rest, 'other fixture')} {verb} under every strategy")
    if skipped:
        verb = "is" if len(skipped) == 1 else "are"
        lines.append(f"{plural(len(skipped), 'fixture')} {verb} skipped under every strategy")
    passed = [sum(cell.get((f, c)) == Verdict.PASSED for f in fixtures) for c in columns]
    # Color each count by the share of its fixtures the strategy passed: the
    # best share in the row is green and the worst is red.
    shares = [n / j if j else 1.0 for n, j in zip(passed, judged, strict=True)]
    best, worst = max(shares), min(shares)
    styles = [
        color.Style(color.on_scale((best - x) / (best - worst) if best > worst else 0.0))
        for x in shares
    ]
    lines.append(row(passes, "", [str(n) for n in passed], styles))
    if len(set(judged)) > 1:
        lines.append(row("of", "", [str(n) for n in judged]))

    lines.append("")
    used = {m for f in fixtures for m in marks(f)}
    for m in Verdict:
        if m in used:
            lines.append(f"{color.styled(m, colored, m.style)}  {m.meaning}")
    if len(shapes) > 1:
        lines.append(
            "Each mark is the worst verdict among the root shapes "
            + ", ".join(str(sh) for sh in shapes)
            + "."
        )
    key = [f"{names[c]} {c[0] + '/' if names[c].count(':') else ''}{c[1]}" for c in columns]
    line = ""
    for k in key:
        if line and len(line) + 2 + len(k) > 100:
            lines.append(line)
            line = ""
        line = f"{line}  {k}" if line else k
    lines.append(line)
    return "\n".join(lines)


def details(results: list[Result]) -> str:
    """Return, for each strategy and root shape, how many fixtures it passed,
    and what went wrong where."""
    lines = []
    by_strategy: dict[tuple[str, str, RootShape], list[Result]] = {}
    for r in results:
        by_strategy.setdefault((r.driver, r.strategy, r.root_shape), []).append(r)
    width = max((len(r.fixture) for r in results if r.status == "fail"), default=0)
    for (d, s, shape), rs in by_strategy.items():
        judged = [r for r in rs if r.status != "skip"]
        passed = sum(r.status == "pass" for r in judged)
        skipped = len(rs) - len(judged)
        note = f", {skipped} skipped" if skipped else ""
        label = f"{d}/{s}" if shape is RootShape.PLAIN else f"{d}/{s} (root shape: {shape})"
        lines.append(f"{label}: passes {passed}/{len(judged)}{note}")
        for r in judged:
            if r.status == "fail":
                lines.append(f"  {r.fixture:<{width}}  {r.reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    started = datetime.now(timezone.utc)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--driver", action="append", help="driver name (default: all that run here)")
    p.add_argument("--strategy", action="append", help="strategy name (default: all)")
    p.add_argument("--fixture", action="append", help="fixture name (default: all)")
    p.add_argument(
        "--root-shape",
        action="append",
        choices=[*RootShape, "all"],
        help="how to spell the path to the root (default: plain)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        help=f"seconds per attempt (default {TIMEOUT.seconds}, or {VALGRIND_TIMEOUT.seconds}"
        " with --valgrind)",
    )
    p.add_argument(
        "--retry-timeout",
        type=float,
        default=RETRY_TIMEOUT.total_seconds(),
        help="seconds for the second attempt at one that timed out, made alone"
        f" (default {RETRY_TIMEOUT.seconds})",
    )
    p.add_argument(
        "--race-seconds", type=float, default=1.0, help="how long each race lasts (default 1)"
    )
    p.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    p.add_argument("--base", default=str(DEFAULT_BASE), help="where sandboxes go")
    p.add_argument("--no-build", action="store_true", help="do not build the drivers first")
    p.add_argument(
        "--valgrind",
        action="store_true",
        help="run the drivers under valgrind (drivers.toml says how)",
    )
    p.add_argument(
        "--out", type=Path, help="results file (default: results/raw/check-<start>.jsonl)"
    )
    p.add_argument(
        "--details", action="store_true", help="also list each failure with what happened"
    )
    args = p.parse_args(argv)

    def check_names(kind: str, given: list[str] | None, known: list[str]) -> None:
        """Reject names that match nothing, which would otherwise run nothing."""
        unknown = sorted(set(given or ()) - set(known))
        if unknown:
            p.error(f"unknown {kind} {', '.join(unknown)} (known: {', '.join(sorted(set(known)))})")

    registered = client.load_drivers()
    check_names("driver", args.driver, [d.name for d in registered])
    drivers = [d for d in registered if d.runs_here()]
    elsewhere = sorted(set(args.driver or ()) - {d.name for d in drivers})
    if elsewhere:
        p.error(f"driver {', '.join(elsewhere)} doesn't run on this host ({sys.platform})")
    if args.driver:
        drivers = [d for d in drivers if d.name in args.driver]
    fixtures = all_fixtures()
    check_names("fixture", args.fixture, [f.name for f in fixtures])
    if args.fixture:
        fixtures = [f for f in fixtures if f.name in args.fixture]
    if not args.no_build:
        for d in drivers:
            client.build(d)
        build_racer()
    listed = {d.name: client.list_strategies(d.check_command) for d in drivers}
    offered = [s.name for ss in listed.values() for s in ss]
    check_names("strategy", args.strategy, offered)
    strategies = set(args.strategy) if args.strategy else None

    shapes = args.root_shape or [RootShape.PLAIN]
    root_shapes = (
        tuple(RootShape) if "all" in shapes else tuple(map(RootShape, dict.fromkeys(shapes)))
    )
    if args.timeout is not None:
        timeout = timedelta(seconds=args.timeout)
    else:
        timeout = VALGRIND_TIMEOUT if args.valgrind else TIMEOUT
    tasks, unavailable = plan(
        drivers,
        fixtures,
        strategies,
        args.base,
        timeout,
        valgrind=args.valgrind,
        root_shapes=root_shapes,
        race_length=timedelta(seconds=args.race_seconds),
    )
    out = args.out or RESULTS / f"check-{started:%Y%m%dT%H%M%SZ}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with out.open("w") as f:
        how = {name: {s.name: s.how for s in ss if s.how} for name, ss in listed.items()}
        f.write(json.dumps(header(started, tasks, vars(args), how), default=str) + "\n")
        retry_timeout = timedelta(seconds=args.retry_timeout)
        for r in itertools.chain(run_all(tasks, args.jobs, retry_timeout), unavailable):
            f.write(json.dumps(asdict(r)) + "\n")
            results.append(r)
    print(report(results, color.use_color()))
    if args.details:
        print()
        print(details(results))
    print(f"\nresults: {out}")
    retried = [r for r in results if r.retried]
    if retried:
        again = sum(r.attempt is not None and r.attempt.failure == "timeout" for r in retried)
        print(
            f"\n{plural(len(retried), 'attempt')} timed out and ran again alone;"
            f" {again} timed out again"
        )
    broken = driver_failures(results)
    if broken:
        print(f"\n{plural(len(broken), 'attempt')} that crashed, printed bad output or hung:")
        for r in broken:
            assert r.attempt is not None
            print(f"  {r.driver}/{r.strategy} on {r.fixture}: {r.attempt.failure}")
            for line in r.attempt.stderr.strip().splitlines()[:20]:
                print(f"      {line}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
