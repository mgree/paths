"""This module decides whether one benchmark session can be used, and, if it
can, describes its times.

A session is one invocation of harness.bench, and it writes one results
file. A run is one driver process within it: a warm-up, then a measured
stretch. A session makes several runs of each cell (a driver's strategy on a
target), each a fresh process on the same tree. This module looks at one
session on its own. It doesn't compare sessions with each other.

A session qualifies when all of these hold:

  - It finished, so the file ends with an end record.
  - It ran in bench mode, so the header says it was pinned.
  - Every run each strategy was meant to make is in the file and didn't
    fail.
  - Every timed call reached the file.
  - The pinned CPU was at system.BENCH_KHZ, the one speed every session must
    run at, before and after every run. A session split between two speeds
    would make the change of speed look like a difference between strategies,
    and sessions at different speeds can't be compared.
  - The hardware didn't throttle the pinned CPU's core or package during any
    run, and every run recorded the throttle counters.

If the session doesn't qualify, this module prints every reason and nothing
else, and exits with status 1. If it qualifies, it prints the frequency the
session ran at and a line for each cell, and exits with status 0. A cell's
line describes all of its runs' calls together: their median, their 99th
percentile, and the slowest call. Beside each figure is how far apart the
runs are on it: the standard deviation of the runs' own figures. With --runs
it also prints each run's own figures.

The figures are read from histograms, which only say which bucket each call
fell in. The protocol fixes the buckets, so the runs' histograms add up to
the cell's. The median and 99th percentile assume the calls in their bucket
are spread evenly across it. The slowest call is shown as the top of its
bucket, so the true slowest time is at most the figure shown. A bucket is at
most 1/16 as wide as its lower bound, so each figure is within about 6% of
the true one.

So the runs' figures can't be told apart more finely than their buckets. If
their standard deviation is less than half the width of the widest bucket
they fall in, the histograms can't distinguish it from zero, and the module
prints that half-width as a bound instead: "±<512" means the runs agree to
within the buckets, which are 1024 ns wide there."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from common.color import RED, fade, paint, use_color
from common.text import plural
from harness import system

THROTTLE_MS = ("core_throttle_ms", "package_throttle_ms")


def bucket_width(lower: int) -> int:
    """Return the width of the protocol's histogram bucket that starts at
    lower: 1 ns below 16 ns, and 1/16 of the power of two below it above."""
    if lower < 16:
        return 1
    return 1 << (lower.bit_length() - 1 - 4)


def quantile(hist: list[list[int]], q: float) -> float:
    """Return quantile q of the calls in hist, in nanoseconds, assuming the
    calls in each bucket are spread evenly across it."""
    n = sum(count for _, count in hist)
    rank = q * (n - 1)
    seen = 0
    for lower, count in hist:
        if rank < seen + count:
            return lower + bucket_width(lower) * (rank - seen + 0.5) / count
        seen += count
    raise ValueError("the histogram is empty")


def geomean(hist: list[list[int]]) -> float:
    """Return the geometric mean of the calls in hist, in nanoseconds. The
    histogram doesn't record each call's time, so, as the quantiles do, the
    calls in each bucket are taken to be spread evenly across it, from a to b.
    The mean of ln t over that spread is (b ln b - a ln a) / (b - a) - 1."""
    total = sum(count for _, count in hist)
    logs = 0.0
    for lower, count in hist:
        a, b = lower, lower + bucket_width(lower)
        # A bucket below 1 ns would start at 0, where ln is undefined; none
        # holds a real call, but the formula must not fail on one.
        mean_log = math.log(b) - 1 if a == 0 else (b * math.log(b) - a * math.log(a)) / (b - a) - 1
        logs += count * mean_log
    return math.exp(logs / total)


def throttled_ms(run: dict) -> int | None:
    """Return how many milliseconds the hardware throttled the pinned CPU's
    core or package while the run went on, or None if the machine doesn't
    report the counters."""
    total = 0
    for k in THROTTLE_MS:
        b, a = run["before"][k], run["after"][k]
        if b is None or a is None:
            return None
        total += a - b
    return total


def cell_name(cell: dict) -> str:
    """Return a cell's settings as a short name, such as "depth 16, half-L3"."""
    name = f"depth {cell['depth']}, {cell['working_set']}"
    if cell["names"]:
        name += f", {cell['names']}-byte names"
    # Sessions from before the sweeps of symlinks and .. don't have these.
    if cell.get("symlinks"):
        name += f", {plural(cell['symlinks'], 'symlink')}"
    if cell.get("dotdots"):
        name += f", {cell['dotdots']} .."
    return name


def driver_strategy(run: dict) -> str:
    """Return the name of a run's strategy, after its driver's."""
    return f"{run['driver']}/{run['strategy']}"


def problems(records: list[dict]) -> list[str]:
    """Return every reason the session can't be used. The session qualifies
    if there are none."""
    header = records[0]
    runs = [r for r in records if r["kind"] == "run"]
    found = []

    if records[-1]["kind"] != "end":
        found.append("the session didn't finish: the file has no end record")
    if not header["machine"]["pinned"]:
        found.append("the session ran unpinned, outside bench mode")
    if header["dirty"]:
        found.append("the session ran with uncommitted changes, so no commit has its code")
    check = header["correctness"]
    if check and (check["commit"] != header["commit"] or check["dirty"]):
        found.append(
            f"the strategies were divided by correctness results from commit "
            f"{(check['commit'] or '?')[:12]}{' with a dirty tree' if check['dirty'] else ''}, "
            f"not this session's commit with a clean tree ({check['file']})"
        )

    options = header["options"]
    made = defaultdict(set)
    for r in runs:
        made[r["target"], cell_name(r["cell"]), driver_strategy(r)].add(r["run"])
    cells = [cell_name(c) for c in header["cells"]]
    # The strategies that fail each cell's correctness fixture. Their calls are
    # expected to fail, so their errors aren't problems.
    fails = {cell_name(c): c["fails"] for c in header["cells"]}
    strategies = [f"{d['name']}/{s}" for d in header["drivers"] for s in d["strategies"]]
    for target in options["targets"]:
        for cell in cells:
            for strategy in strategies:
                missing = set(range(1, options["runs"] + 1)) - made[target, cell, strategy]
                if missing:
                    numbers = ", ".join(map(str, sorted(missing)))
                    found.append(
                        f"{target} {cell} {strategy}: run {numbers} is missing"
                        if len(missing) == 1
                        else f"{target} {cell} {strategy}: runs {numbers} are missing"
                    )

    wrong_speeds: dict[str, int] = defaultdict(int)
    for r in runs:
        where = f"{r['target']} {cell_name(r['cell'])} run {r['run']} {driver_strategy(r)}"
        if r["failure"]:
            found.append(f"{where}: failed: {r['failure']}")
            continue
        errors = [o for o in r["outcomes"] if not o["ok"]]
        if errors and r["strategy"] not in fails[cell_name(r["cell"])][r["driver"]]:
            found.append(
                f"{where}: {sum(o['count'] for o in errors)} calls failed "
                f"({', '.join(o['label'] for o in errors)})"
            )
        why = system.wrong_speed(r["before"]) or system.wrong_speed(r["after"])
        if why:
            wrong_speeds[why] += 1
        ms = throttled_ms(r)
        if ms is None:
            found.append(f"{where}: the throttle counters aren't recorded")
        elif ms:
            found.append(f"{where}: throttled for {ms} ms")
    # A session at the wrong speed is usually wrong in every run, so give each
    # reason once.
    found += [f"in {plural(n, 'run')}, {why}" for why, n in wrong_speeds.items()]
    return found


def run_hist(run: dict, ok: bool = True) -> list[list[int]]:
    """Return one histogram of a run's successful calls, or, if ok is false, of
    its failed ones."""
    counts: dict[int, int] = defaultdict(int)
    for o in run["outcomes"]:
        if o["ok"] == ok:
            for lower, count in o["hist"]:
                counts[lower] += count
    return [[lower, counts[lower]] for lower in sorted(counts)]


def slowest_ns(hist: list[list[int]]) -> int:
    """Return the top of the slowest call's bucket. The slowest call took at
    most that long."""
    lower = hist[-1][0]
    return lower + bucket_width(lower)


def merged(runs: list[dict], ok: bool = True) -> list[list[int]]:
    """Return one histogram of all the successful calls in runs, or, if ok is
    false, of all the failed ones."""
    counts: dict[int, int] = defaultdict(int)
    for r in runs:
        for lower, count in run_hist(r, ok):
            counts[lower] += count
    return [[lower, counts[lower]] for lower in sorted(counts)]


def figures(hist: list[list[int]]) -> list[tuple[float, int]]:
    """Return a histogram's median, 99th percentile and slowest call, each with
    the width of the bucket it comes from."""
    p50, p99 = quantile(hist, 0.5), quantile(hist, 0.99)
    return [
        (p50, bucket_width(int(p50))),
        (p99, bucket_width(int(p99))),
        (slowest_ns(hist), bucket_width(hist[-1][0])),
    ]


def spread(values: list[float], widths: list[int]) -> str:
    """Return the standard deviation of the runs' values, or, if it is less
    than half the widest of their buckets, that half-width as a bound."""
    if len(values) < 2:
        return "±-"
    half = max(widths) / 2
    sd = statistics.stdev(values)
    return f"±<{half:.0f}" if sd < half else f"±{sd:.0f}"


# How a section's heading names each setting of a cell.
SETTING_NAMES = {
    "depth": "depth",
    "working_set": "working set",
    "names": "name length",
    "symlinks": "symlinks",
    "dotdots": "..",
}


def setting(key: str, value: object) -> str:
    """Return one setting of a cell as words, such as "depth 16"."""
    return f"{SETTING_NAMES[key]} {value}"


def print_block(
    title: str,
    rows: dict[str, list[dict]],
    each_run: bool,
    colored: bool,
    fails: dict[str, str],
) -> None:
    """Print a block headed by title, with a line for each strategy in rows:
    the median, 99th percentile and slowest of all its runs' calls, each
    beside how far apart its runs are on it. If colored is true, each figure
    is colored from green to red against the same column's figures in this
    block only. If each_run is true, follow each strategy's line with its runs'
    own figures.

    fails maps each strategy that fails the cell's correctness fixture to why.
    Those strategies' figures are the time they take to fail, from their failed
    calls, and they follow the others, apart and uncolored: a time to fail
    isn't comparable with a time to succeed."""
    print()
    print(paint(title, colored, bold=True))
    _print_rows({s: g for s, g in rows.items() if s not in fails}, True, each_run, colored)
    failing = {s: g for s, g in rows.items() if s in fails}
    if failing:
        reasons = sorted(set(fails[s] for s in failing))
        print(
            paint(f"failing {'; '.join(reasons)}, so these are times to fail:", colored, dim=True)
        )
        _print_rows(failing, False, each_run, False)


def _print_rows(rows: dict[str, list[dict]], ok: bool, each_run: bool, colored: bool) -> None:
    """Print a line for each strategy in rows, from its successful calls, or,
    if ok is false, from its failed ones."""
    if not rows:
        return
    totals = {strategy: figures(merged(group, ok)) for strategy, group in rows.items()}
    bounds = [
        (min(t[i][0] for t in totals.values()), max(t[i][0] for t in totals.values()))
        for i in range(3)
    ]
    for strategy, group in rows.items():
        each = [figures(run_hist(r, ok)) for r in group]
        shown = []
        for i, (value, _) in enumerate(totals[strategy]):
            number = fade(f"{value:6.0f}", colored, value, *bounds[i])
            sd = spread([e[i][0] for e in each], [e[i][1] for e in each])
            shown.append(f"{number} {sd:<6}")
        print(f"{strategy:22} {' '.join(shown)}".rstrip())
        if each_run:
            for r, e in zip(group, each, strict=True):
                values = " ".join(f"{value:6.0f} {'':6}" for value, _ in e).rstrip()
                print(f"  run {r['run']:<18} {values}")


def describe(header: dict, runs: list[dict], each_run: bool, colored: bool) -> None:
    """Print the session's figures sweep by sweep. Each sweep's section is
    headed by the settings it holds fixed, and has a block for each target and
    cell in the sweep, headed by the setting it varies and how many entries
    its requests touch. A cell that two sweeps share appears in both. Times
    from different targets or cells aren't comparable, so each block is
    colored on its own. Files without sweeps in their header get one block
    for each target and cell."""
    blocks: dict[tuple[str, str], dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for r in runs:
        blocks[r["target"], cell_name(r["cell"])][driver_strategy(r)].append(r)
    targets = list(dict.fromkeys(target for target, _ in blocks))
    heads = " ".join(f"{h:>6} {'':6}" for h in ("p50 ns", "p99 ns", "max ns"))
    print(paint(f"{'strategy':22} {heads}".rstrip(), colored, bold=True))

    by_name = {cell_name(c): c for c in header["cells"]}
    # The header lists each sweep's cells in the order sweeps.toml does.
    sweeps = {
        name: [by_name[cell_name(c)] for c in members] for name, members in header["sweeps"].items()
    }
    for name, members in sweeps.items():
        varied = [k for k in SETTING_NAMES if len({c.get(k) for c in members}) > 1]
        fixed = [k for k in SETTING_NAMES if k not in varied]
        # A setting a cell doesn't set, such as names, is left out of the words.
        where = ", ".join(setting(k, members[0][k]) for k in fixed if members[0].get(k))
        title = f"{name[:1].upper()}{name[1:]} sweep" + (f" ({where})" if where else "")
        print()
        print(paint(title, colored, bold=True))
        for target in targets:
            for c in members:
                label = ", ".join(setting(k, c[k]) for k in varied if c.get(k) is not None)
                rows = blocks.get((target, cell_name(c)))
                if rows:
                    title = f"{target}, {label}, {c['entries']:,} entries"
                    fails = {
                        f"{d}/{s}": why for d, ss in c["fails"].items() for s, why in ss.items()
                    }
                    print_block(title, rows, each_run, colored, fails)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Decide whether a benchmark session can be used.")
    p.add_argument("--runs", action="store_true", help="also show each run's figures")
    p.add_argument("results", type=Path)
    args = p.parse_args(argv)

    records = [json.loads(line) for line in args.results.read_text().splitlines()]
    found = problems(records)
    if found:
        print(args.results.name)
        print("This session doesn't qualify:")
        colored = use_color()
        for why in found:
            print(f"  {paint(why, colored, RED, bold=True)}")
        sys.exit(1)

    # The session qualified, so every run succeeded at
    # system.BENCH_KHZ.
    header = records[0]
    runs = [r for r in records if r["kind"] == "run"]
    cells = len({cell_name(r["cell"]) for r in runs})
    targets = len({r["target"] for r in runs})
    strategies = len({driver_strategy(r) for r in runs})
    drivers = len({r["driver"] for r in runs})
    print(args.results.name)
    print(
        f"This session qualifies: {system.BENCH_KHZ // 1000} MHz, {plural(header['options']['runs'], 'run')} of "
        f"{plural(strategies, 'strategy', 'strategies')} from {plural(drivers, 'driver')} "
        f"on {plural(cells, 'cell')} "
        f"and {plural(targets, 'target')}, "
        f"started {header['started']}"
    )
    print()
    describe(header, runs, args.runs, use_color())


if __name__ == "__main__":
    main()
