#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0

"""The Python driver: runs the strategies in this directory as
protocol/PROTOCOL.md specifies.

    driver.py list
    driver.py once                                  <strategy> <op> <root> <path>
    driver.py race                        <seconds> <strategy> <op> <root> <path>
    driver.py time [--stop-around-passes]
                   <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>

Every argument has a fixed place, and the last one is data that may begin
with "-" or be "--", so the driver matches sys.argv against each command's
shape instead of using argparse. time's one flag can only come straight after
time.

The exit status is 0 when the command ran (a strategy's errors are outcomes),
2 for bad arguments, and 1 for anything else that stops the driver.
"""

import errno
import math
import os
import signal
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple, NoReturn

from idioms import HttpServer, Join, Pathlib, Realpath, Resolve
from libpathrs import Libpathrs
from strategy import Op, Refused, Strategy
from walk import WalkBeneath, WalkInRoot

STRATEGIES: dict[str, type[Strategy]] = {
    s.name: s
    for s in [Join, Pathlib, Realpath, Resolve, HttpServer, WalkBeneath, WalkInRoot, Libpathrs]
}

MASK = (1 << 64) - 1

# Makes time stop the driver around its measured passes, so that the harness
# can trace them alone. It traces only the main thread, the one whose thread
# ID is the process ID, which is the only one this driver has.
STOP_FLAG = "--stop-around-passes"
# From <linux/prctl.h>, for the prctl call that STOP_FLAG makes.
PR_SET_PTRACER = 0x59616D61


def usage(why: str) -> NoReturn:
    n = os.path.basename(sys.argv[0])
    print(
        f"{n}: {why}\n"
        f"usage: {n} list\n"
        f"       {n} once                                  <strategy> <op> <root> <path>\n"
        f"       {n} race                        <seconds> <strategy> <op> <root> <path>\n"
        f"       {n} time [--stop-around-passes]\n"
        f"                <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>",
        file=sys.stderr,
    )
    sys.exit(2)


class Outcome(NamedTuple):
    """What one call did: it opened a file, identified by its device and
    inode numbers when the mode asks for that, or it failed with an errno or,
    for a strategy's own refusal, a label. The errno's name is looked up only
    when the outcome is printed, outside the timed calls."""

    ok: bool
    dev: int | None = None
    ino: int | None = None
    errno: int | None = None
    label: str | None = None

    def __str__(self) -> str:
        """Give the outcome as an OUTCOME line gives it, after the count."""
        if self.ok:
            return "ok" if self.dev is None else f"ok {self.dev} {self.ino}"
        if self.label is not None:
            return f"error {self.label}"
        assert self.errno is not None
        return f"error {errno.errorcode.get(self.errno, f'E{self.errno}')}"


class Caller(NamedTuple):
    """Makes calls with one strategy and one operation."""

    strategy: Strategy
    op: Op

    def call(self, path: str, identify: bool) -> tuple[Outcome, int]:
        """Make one call and close what it opened. If identify, fstat the file
        first, to identify it, and return how long that took, in
        nanoseconds, because that time isn't the strategy's."""
        try:
            f = self.strategy.open(path, self.op)
        except OSError as e:
            return Outcome(False, errno=e.errno), 0
        except Refused as r:
            return Outcome(False, label=r.label), 0
        with f:
            if not identify:
                return Outcome(True), 0
            start = time.perf_counter_ns()
            st = os.fstat(f.fileno())
            return Outcome(True, st.st_dev, st.st_ino), time.perf_counter_ns() - start

    def __enter__(self) -> "Caller":
        return self

    def __exit__(self, *exc: object) -> None:
        self.strategy.close()


class SplitMix64:
    """The generator PROTOCOL.md specifies, so that every driver orders its
    requests the same way for the same seed. Python's random.shuffle draws
    from its own generator in its own way, so it would put the requests in a
    different order."""

    def __init__(self, seed: int):
        self.state = seed

    def next(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
        return z ^ (z >> 31)

    def shuffle(self, x: list[str]) -> None:
        """The protocol's Fisher-Yates shuffle, which draws j as next() mod (i+1)."""
        for i in range(len(x) - 1, 0, -1):
            j = self.next() % (i + 1)
            x[i], x[j] = x[j], x[i]


def bucket(ns: int) -> int:
    """Return the lower bound of the histogram bucket that holds ns. Below 16
    each bucket is 1 ns wide; within [2^k, 2^(k+1)) for k >= 4 each is
    2^(k-4) ns wide."""
    if ns < 16:
        return ns
    width = 1 << (ns.bit_length() - 5)
    return ns - ns % width


def write_outcomes(tally: Counter[Outcome]) -> None:
    for o, n in tally.items():
        print(f"OUTCOME {n} {o}")


def once(c: Caller, path: str) -> None:
    start = time.perf_counter_ns()
    o, paused = c.call(path, True)
    elapsed = time.perf_counter_ns() - start - paused
    write_outcomes(Counter([o]))
    print(f"TIME {elapsed}")


def race(c: Caller, path: str, seconds: float) -> None:
    tally: Counter[Outcome] = Counter()
    deadline = time.perf_counter_ns() + int(seconds * 1e9)
    while True:
        tally[c.call(path, True)[0]] += 1
        if time.perf_counter_ns() >= deadline:
            break
    write_outcomes(tally)


def time_passes(c: Caller, file: str, warmup: float, passes: int, seed: int, stop: bool) -> None:
    """Read the file of requests, each followed by a NUL, then make whole
    warm-up passes until warmup seconds have passed, then the measured passes.
    The warm-up shuffles a copy of the requests with a generator of its own,
    started from the seed's complement, so the measured passes make the same
    calls in the same order however many warm-up passes there were.

    With stop, the driver stops with SIGSTOP just before the first measured
    pass and just after the last. The process ID is read once, beforehand, so
    each stop is one kill call."""
    data = Path(file).read_bytes()
    if not data.endswith(b"\0"):
        usage("requests must be NUL-terminated, and there must be at least one")
    requests = [os.fsdecode(r) for r in data[:-1].split(b"\0")]

    warm, warm_rng, warm_passes = requests.copy(), SplitMix64(~seed & MASK), 0
    end = time.perf_counter_ns() + int(warmup * 1e9)
    while time.perf_counter_ns() < end:
        warm_rng.shuffle(warm)
        for r in warm:
            c.call(r, False)  # The warm-up's outcomes aren't counted.
        warm_passes += 1

    pid = os.getpid() if stop else None
    if stop:
        # The harness's strace attaches at the first stop. Yama, at the
        # ptrace_scope of 1 that Ubuntu sets, lets a process trace only its
        # descendants, and that strace is the driver's sibling. Naming the
        # parent with PR_SET_PTRACER lets the parent's descendants trace the
        # driver. Without Yama, prctl fails with EINVAL, and there is nothing
        # to allow.
        # ctypes is imported here, not at the top, because importing it opens a
        # descriptor for libffi that stays open until the driver exits, which
        # the correctness runner's valgrind mode would report as leaked.
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        args = (PR_SET_PTRACER, os.getppid(), 0, 0, 0)
        if libc.prctl(*map(ctypes.c_ulong, args)) != 0:
            err = ctypes.get_errno()
            if err != errno.EINVAL:
                raise OSError(err, os.strerror(err), "prctl")
    stop_if(pid)
    rng = SplitMix64(seed)
    tally: Counter[Outcome] = Counter()
    hists: defaultdict[Outcome, Counter[int]] = defaultdict(Counter)
    total = 0
    for _ in range(passes):
        rng.shuffle(requests)
        for r in requests:
            start = time.perf_counter_ns()
            o, _ = c.call(r, False)
            took = time.perf_counter_ns() - start
            total += took
            tally[o] += 1
            hists[o][bucket(took)] += 1
    stop_if(pid)

    write_outcomes(tally)
    print(f"TIME {total}")
    print(f"WARMUP {warm_passes}")
    for i, o in enumerate(tally):
        for lower, n in sorted(hists[o].items()):
            print(f"HIST {i} {lower} {n}")


def stop_if(pid: int | None) -> None:
    """Stop the driver with SIGSTOP, if pid is its process ID."""
    if pid is not None:
        os.kill(pid, signal.SIGSTOP)


def seconds(s: str) -> float:
    try:
        v = float(s)
    except ValueError:
        v = math.nan
    if not (math.isfinite(v) and v >= 0):
        usage("seconds must be a non-negative decimal number")
    return v


def count(s: str, why: str) -> int:
    """Parse a decimal integer: digits only, with no sign, spaces or
    underscores, which int alone would allow."""
    if not (s.isascii() and s.isdigit()) or int(s) > MASK:
        usage(why)
    return int(s)


def prepare(name: str, op_word: str, root: str, loop: bool) -> Caller:
    """Read the arguments every mode that makes calls ends with, and prepare
    the strategy for the root. A loop, which makes the same call many times,
    can't take newfile, whose second call would fail with EEXIST."""
    op = Op.parse(op_word)
    if op is None:
        usage("op must be read, newfile or write")
    if loop and op is Op.NEWFILE:
        usage("race and time do not take newfile")
    if not os.path.isabs(root):
        usage("root must be an absolute path")
    if name not in STRATEGIES:
        usage("unknown strategy")
    try:
        strategy = STRATEGIES[name](root)
    except OSError as e:
        sys.exit(f"{os.path.basename(sys.argv[0])}: preparing {name} for {root}: {e}")
    return Caller(strategy, op)


def main() -> None:
    # Created files get mode 0644 exactly. The built-in open takes no mode,
    # and creates files with 0666 less the umask.
    os.umask(0o022)
    args = sys.argv[1:]
    stop = args[:2] == ["time", STOP_FLAG]
    if stop:
        del args[1]  # so the positional arguments keep their places
    match args:
        case ["list"]:
            for name, s in STRATEGIES.items():
                print(f"STRATEGY {name} {s.semantics} {s.mechanism}")
        case ["once", name, op, root, path]:
            with prepare(name, op, root, loop=False) as c:
                once(c, path)
        case ["race", secs, name, op, root, path]:
            s = seconds(secs)
            with prepare(name, op, root, loop=True) as c:
                race(c, path, s)
        case ["time", warmup, passes, seed, name, op, root, requests]:
            w = seconds(warmup)
            p = count(passes, "passes must be a decimal integer, at least 1")
            if p == 0:
                usage("there must be at least one measured pass")
            sd = count(seed, "the seed must be a decimal integer below 2^64")
            with prepare(name, op, root, loop=True) as c:
                time_passes(c, requests, w, p, sd, stop)
        case ["list", *_]:
            usage("list takes no arguments")
        case ["once" | "race" | "time", *_]:
            usage("wrong number of arguments")
        case []:
            usage("no command")
        case _:
            usage("unknown command")


if __name__ == "__main__":
    main()
