"""This module times every driver's strategies on the cells of the benchmark's
sweeps, and writes the results to a JSONL file. One invocation is a session, and writes
one file. sweeps.toml lists the sweeps: each changes one setting of a baseline
cell, the depth of the requests or their working set. A session makes several
runs of each strategy on each cell and target, and each run is one driver
process.

Run it inside bench mode, so that it and every driver it starts are in the
cgroup paths-bench:

    tools/benchmode on
    tools/benchmode run -- .venv/bin/python -m harness.bench
    tools/benchmode off

harness.session does this, along with the correctness checks before it and
the system-call counts after it, giving all three files one timestamp.

Outside bench mode it refuses to run, unless it is given --unpinned, which
marks the results as unpinned.

Each run is a fresh driver process in the protocol's time mode. The driver
goes through the tree's list of requests in passes, shuffled afresh each pass
from the run's seed: passes that aren't measured until WARMUP has passed,
then enough measured passes to make at least --calls calls, each timed into
its outcome's histogram. Run n of every strategy uses seed n, so the same run
of different strategies sees the same sequence of requests. The runs happen
one at a time, so no two drivers compete for a core, its caches, or the
directories they all walk. The harness pins itself, and so every driver, to
one CPU, and leaves that CPU's hyperthread sibling idle. It runs the first run
of every driver's every strategy, then the second of each, and so on, so a
slow drift in the machine is spread over all of them instead of landing on
one.

Before timing anything, the session builds the trees and requests of every
cell from its seed (harness.trees), and removes them when it ends. Given
--trees, it runs on trees another process built and described in a
manifest, such as harness.session, and leaves them for that process to
remove; it refuses them unless they are the trees it would have built.

The file starts with a header and ends with an end record. A file without
the end record is from a session that didn't finish."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from contextlib import ExitStack
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import TextIO

from harness import results, system, trees
from protocol import client
from runner import records

# How many times to try a run whose guaranteed frequency keeps changing.
TRIES = 3

# How many measured calls a run makes, at least: enough that a run's P50 and
# P99 are stable to within a histogram bucket. Earlier sessions' runs of
# 50,000 calls already agreed that closely; a sweep over this number should
# settle it.
CALLS = 100_000
# How long each run warms up for, at least, in whole passes over its requests.
# When the warm-up was one pass, runs whose pass took well under a millisecond
# often had a single call of 70 to 115 µs among their measured calls, and runs
# with longer passes never did.
WARMUP = timedelta(milliseconds=25)

# A run's timeout allows this long per call, which is far longer than any
# strategy takes, plus a margin for starting the driver and reading its
# requests.
TIMEOUT_PER_CALL = timedelta(milliseconds=1)
TIMEOUT_MARGIN = timedelta(seconds=30)
# The timeout of the one call each strategy makes before timing.
ONCE_TIMEOUT = timedelta(seconds=30)


def find_check(commit: str) -> Path | None:
    """Return the newest correctness results file from commit with a clean
    tree, or None if there isn't one."""
    for path in sorted(results.RESULTS.glob("check-*.jsonl"), reverse=True):
        with path.open() as f:
            header = json.loads(f.readline())
        if header["commit"] == commit and not header["dirty"]:
            return path
    return None


def read_check(path: Path) -> tuple[dict, dict[tuple[str, str, str], records.Result]]:
    """Return a record of the correctness results in path for the header, and
    each result there under the plain root shape, by driver, strategy and
    fixture."""
    header, verdicts = records.load(path)
    record = {
        "file": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "commit": header["commit"],
        "dirty": header["dirty"],
    }
    plain = {
        (r.driver, r.strategy, r.fixture): r
        for r in verdicts
        if r.root_shape is records.RootShape.PLAIN
    }
    return record, plain


def failing(
    cells: list[trees.Cell],
    strategies: dict[str, list[client.StrategyInfo]],
    verdicts: dict[tuple[str, str, str], records.Result],
) -> dict[trees.Cell, dict[str, dict[str, str]]]:
    """Return, for each cell and driver, the driver's strategies that fail the
    cell's correctness fixture, with why. Stop the session if the results
    don't cover a strategy and a fixture a cell needs."""
    out: dict[trees.Cell, dict[str, dict[str, str]]] = {}
    missing = []
    for c in cells:
        out[c] = {d: {} for d in strategies}
        if c.fixture is None:
            continue
        for d, ss in strategies.items():
            for s in ss:
                r = verdicts.get((d, s.name, c.fixture))
                if r is None:
                    missing.append(f"{d}/{s.name} on {c.fixture}")
                elif r.verdict is not records.Verdict.PASSED:
                    out[c][d][s.name] = f"{c.fixture} ({r.reason})"
    if missing:
        raise SystemExit(f"The correctness results have no verdict for {', '.join(missing)}.")
    return out


def pin_to_one_cpu() -> dict:
    """Pin this process, and so every driver it starts, to the lowest CPU it
    may use. Return that CPU, its hyperthread siblings, and the data caches it
    uses. In bench mode nothing else runs on the partition's CPUs, so the
    siblings stay idle."""
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    siblings = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
    try:
        sibling_list = siblings.read_text().strip()
    except OSError:
        sibling_list = None
    return {"cpu": cpu, "thread_siblings": sibling_list, "caches": system.caches(cpu)}


def conditions(cpu: int) -> dict:
    """Return what can change the pinned CPU's speed between runs.

    base_khz is the frequency the firmware currently guarantees, and with
    turbo off, intel_pstate caps the CPU there (max_khz). Under some laptop
    power profiles the firmware moves the guarantee between levels on its
    own, which changes every strategy's time by the same ratio (more or
    less). The throttle counters count, since boot, how often and for how
    long the hardware slowed the CPU's core and its package for heat or
    power. The harness reads all of this before and after each run, so the
    analysis can group runs by the state they ran in. Any value this machine
    doesn't offer is None."""

    def read(path: Path) -> int | None:
        try:
            return int(path.read_text())
        except (OSError, ValueError):
            return None

    freq = Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq")
    throttle = Path(f"/sys/devices/system/cpu/cpu{cpu}/thermal_throttle")
    return {
        "base_khz": read(freq / "base_frequency"),
        "max_khz": read(freq / "scaling_max_freq"),
        **{
            f"{part}_throttle_{what}": read(throttle / f"{part}_throttle_{name}")
            for part in ("core", "package")
            for what, name in (("count", "count"), ("ms", "total_time_ms"))
        },
    }


def check(
    drivers: list[client.Driver],
    strategies: dict[trees.Cell, dict[str, list[client.StrategyInfo]]],
    built: list[trees.Built],
) -> list[str]:
    """Make one call with each driver's strategies that a cell names on each
    cell and target, using the binary that will be timed. Return a line for
    each call that didn't open the file."""
    failed = []
    for b in built:
        for d in drivers:
            for s in strategies[b.cell][d.name]:
                run = client.once(
                    d.command, s.name, "read", b.root, b.request, cwd=b.cwd, timeout=ONCE_TIMEOUT
                )
                where = f"{b.target} {b.cell} {d.name}/{s.name}"
                if run.failure:
                    failed.append(f"{where}: {run.failure}")
                elif [(o.ok, o.dev, o.ino) for o in run.outcomes] != [(True, *b.expected)]:
                    failed.append(f"{where}: reached {run.outcomes}, not {b.expected}")
    return failed


def bench(
    drivers: list[client.Driver],
    strategies: dict[str, list[client.StrategyInfo]],
    built: list[trees.Built],
    runs: int,
    calls: int,
    cpu: int,
    out: TextIO,
) -> None:
    """Time each driver's strategies on each cell and target, and write a
    record for each run. Each run makes at least calls measured calls. cpu is
    the CPU the runs are pinned to. Run n of every driver's every strategy
    comes before run n + 1 of any, so a slow drift in the machine is spread
    over all of them."""
    total = len(built) * runs * sum(len(strategies[d.name]) for d in drivers)
    done = 0
    for t in built:
        passes = max(1, math.ceil(calls / t.n_requests))
        # The warm-up can run one pass past WARMUP, since it stops only
        # between passes.
        made = (passes + 1) * t.n_requests
        timeout = WARMUP + made * TIMEOUT_PER_CALL + TIMEOUT_MARGIN
        for n in range(1, runs + 1):
            for d in drivers:
                for s in strategies[d.name]:
                    run, discarded, before, after = _timed_run(d, s, t, n, passes, timeout, cpu)
                    results.write_record(
                        out,
                        {
                            "kind": "run",
                            "driver": d.name,
                            "target": t.target,
                            "cell": asdict(t.cell),
                            "strategy": s.name,
                            "semantics": s.semantics,
                            "run": n,
                            "seed": n,
                            "requests": t.n_requests,
                            "warmup_passes": run.warmup_passes,
                            "passes": passes,
                            "discarded": discarded,
                            "failure": run.failure,
                            "outcomes": [
                                {
                                    "ok": o.ok,
                                    "label": o.label,
                                    "count": o.count,
                                    "hist": [list(b) for b in o.hist],
                                }
                                for o in run.outcomes
                            ],
                            "time_ns": run.time_ns,
                            "before": before,
                            "after": after,
                        },
                    )
                    made = sum(o.count for o in run.outcomes)
                    mean = f"{run.time_ns / made:.0f} ns mean" if made and run.time_ns else ""
                    done += 1
                    print(
                        f"[{done}/{total}] {t.target} {t.cell} run {n} {d.name}/{s.name}: "
                        f"{run.failure or f'{made} calls, {mean}'}",
                        file=sys.stderr,
                    )


def _timed_run(
    driver: client.Driver,
    s: client.StrategyInfo,
    t: trees.Built,
    n: int,
    passes: int,
    timeout: timedelta,
    cpu: int,
) -> tuple[client.Run, int, dict, dict]:
    """Make run n of strategy s on t. Return the run, how many tries were
    thrown away, and the CPU's conditions before and after the run that was
    kept. A run during which the firmware changed the CPU's guaranteed
    frequency mixes two speeds, so it is thrown away and made again, up to
    TRIES times."""
    discarded = 0
    before: dict = {}
    after: dict = {}
    while discarded < TRIES:
        before = conditions(cpu)
        run = client.time(
            driver.command, WARMUP, passes, n, s.name, "read", t.root, t.requests,
            cwd=t.cwd, timeout=timeout,
        )  # fmt: skip
        after = conditions(cpu)
        if before["base_khz"] == after["base_khz"]:
            return run, discarded, before, after
        discarded += 1
        print(
            f"{t.target} {t.cell} run {n} {driver.name}/{s.name}: guaranteed frequency changed "
            f"from {before['base_khz']} to {after['base_khz']} kHz; running it again",
            file=sys.stderr,
        )
    failure = f"the guaranteed frequency changed during all {TRIES} tries"
    return client.Run(failure=failure), discarded, before, after


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Time every strategy on the benchmark's sweeps.")
    p.add_argument("--unpinned", action="store_true", help="run outside bench mode")
    p.add_argument("--strategy", action="append", help="time only this strategy (repeatable)")
    p.add_argument("--target", action="append", choices=list(trees.TARGETS), help="(repeatable)")
    p.add_argument("--runs", type=int, default=3, help="runs per strategy, cell and target")
    p.add_argument("--seed", type=int, default=1, help="the seed the trees are built from")
    p.add_argument("--sweeps", type=Path, default=trees.SWEEPS, help="the sweeps to time")
    p.add_argument(
        "--driver", action="append", help="time only this driver (repeatable; default: all)"
    )
    p.add_argument(
        "--check",
        type=Path,
        help="correctness results that say which strategies fail a cell's fixture (default: the newest from this "
        "commit with a clean tree); a session using results from another commit or a dirty "
        "tree doesn't qualify",
    )
    p.add_argument(
        "--calls",
        type=int,
        default=CALLS,
        help=f"measured calls per run, at least (default {CALLS})",
    )
    p.add_argument(
        "--out", type=Path, help="results file (default: results/raw/bench-<time>.jsonl)"
    )
    p.add_argument("--no-build", action="store_true", help="do not build the drivers first")
    p.add_argument(
        "--trees",
        type=Path,
        help="run on the trees this manifest names (trees.write_manifest), instead of building them; "
        "they must be the trees this session would build",
    )
    args = p.parse_args(argv)

    # One time for the whole run: it names the file and goes in the header.
    started = system.utc_now()
    machine = system.require_bench_mode(args.unpinned)
    pinned_to = pin_to_one_cpu()

    here = {d.name: d for d in client.load_drivers() if d.runs_here()}
    unknown = sorted(set(args.driver or ()) - set(here))
    if unknown:
        p.error(f"no driver {', '.join(unknown)} runs here (known: {', '.join(sorted(here))})")
    drivers = [d for name, d in here.items() if not args.driver or name in args.driver]
    offered: dict[str, list[client.StrategyInfo]] = {}
    for d in drivers:
        if not args.no_build:
            client.build(d)
        offered[d.name] = client.list_strategies(d.command)
    unknown = sorted(set(args.strategy or ()) - {s.name for ss in offered.values() for s in ss})
    if unknown:
        p.error(f"no driver offers strategy {', '.join(unknown)}")
    strategies = {
        d.name: [
            s for s in offered[d.name]
            if not s.unavailable and (not args.strategy or s.name in args.strategy)
        ]
        for d in drivers
    }  # fmt: skip
    targets = args.target or list(trees.TARGETS)
    sweeps = trees.load_sweeps(args.sweeps)
    # Every cell once, in the order the sweeps first list it, with the sweeps
    # it belongs to.
    member: dict[trees.Cell, list[str]] = {}
    for name, sweep_cells in sweeps.items():
        for c in sweep_cells:
            member.setdefault(c, []).append(name)
    cells = list(member)

    # Every strategy is timed on every cell. A cell that names a correctness
    # fixture divides its strategies by the correctness results for this
    # commit: those that pass the fixture open the cell's files, and those that
    # fail it get the outcome the results report, which the session times too.
    commit = results.git("rev-parse", "HEAD")
    correctness = None
    fails: dict[trees.Cell, dict[str, dict[str, str]]] = {
        c: {d.name: {} for d in drivers} for c in cells
    }
    if any(c.fixture for c in cells):
        path = args.check or find_check(commit)
        if path is None:
            raise SystemExit(
                f"There are no correctness results from commit {commit[:12]} with a clean tree, "
                "so the harness can't tell which strategies fail each cell's fixture. Commit, "
                "then run 'python -m runner.check', or name a results file with --check."
            )
        correctness, verdicts = read_check(path)
        correctness["named"] = args.check is not None
        fails = failing(cells, strategies, verdicts)
    passing = {
        c: {d: [s for s in ss if s.name not in fails[c][d]] for d, ss in strategies.items()}
        for c in cells
    }

    stamp = started.replace("-", "").replace(":", "")
    out_path = args.out or results.RESULTS / f"bench-{stamp}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        if args.trees:
            built, described = trees.read_manifest(
                args.trees, args.seed, targets, pinned_to["caches"], cells
            )
        else:
            built, described = trees.build(cells, targets, pinned_to["caches"], args.seed, stack)
        # Every strategy that passes a cell's fixture must open the file on the
        # cell's tree. If one doesn't, stop before timing anything, and write
        # no results file.
        failed = check(drivers, passing, built)
        if failed:
            for line in failed:
                print(line, file=sys.stderr)
            sys.exit("A strategy didn't open the benchmark file, so nothing was timed.")
        # Write the trees out now, so the kernel isn't writing them back to
        # disk in the middle of a measured run.
        os.sync()
        out = stack.enter_context(open(out_path, "x"))
        results.write_record(
            out,
            {
                "kind": "header",
                "started": started,
                "commit": commit,
                "dirty": bool(results.git("status", "--porcelain")),
                "machine": machine,
                "pinned_to": pinned_to,
                "drivers": [
                    results.driver_entry(d, offered[d.name], strategies[d.name]) for d in drivers
                ],
                "options": {
                    "runs": args.runs,
                    "calls": args.calls,
                    "warmup_s": WARMUP.total_seconds(),
                    "targets": targets,
                    "seed": args.seed,
                    "bytes_per_dentry": trees.BYTES_PER_DENTRY,
                },
                "correctness": correctness,
                "trees": str(args.trees) if args.trees else None,
                "cells": [
                    {**asdict(c), "sweeps": member[c], **described[c], "fails": fails[c]}
                    for c in cells
                ],
                # Each sweep's cells, in the order sweeps.toml lists them.
                "sweeps": {name: [asdict(c) for c in cs] for name, cs in sweeps.items()},
            },
        )
        bench(drivers, strategies, built, args.runs, args.calls, pinned_to["cpu"], out)
        results.write_record(out, {"kind": "end", "finished": system.utc_now()})
    print(out_path)


if __name__ == "__main__":
    main()
