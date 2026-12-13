"""This module counts the system calls each strategy makes per call, on the
cells of the benchmark's sweeps, and writes the counts to a JSONL file. It
builds the same trees and requests as harness.bench, from the same seed
(harness.trees), or, given --trees, uses trees another process built, as
bench does. It counts each driver's strategies on each cell and target with
strace.

Counts don't depend on timing, so this needs no bench mode, and the counts
run at once, one for each CPU this process may use. Each strategy runs
once in the protocol's time mode, with the flag that makes the driver stop
itself just before its measured pass and just after it. strace attaches at
the first stop and detaches at the second, so it counts that pass alone, not
the driver's start or exit, which vary from run to run in languages with a
runtime. A warm-up pass comes first, so that work done only on the first call,
such as a runtime setting up for its first open, isn't counted either.

strace attaches to the driver's main thread only, which makes the calls, so a
runtime's background threads, such as Go's garbage collector, aren't counted.
We do count work a runtime does on the main thread during the pass, however.

The file starts with a header and ends with an end record. Each driver,
strategy, cell and target gets one record, holding the counts for one pass
by system call and the outcomes of that pass's calls."""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

from common.text import plural
from harness import results, system, trees
from protocol import client

# Under strace a call takes far longer than when timed, so the timeout allows
# more per call than harness/bench.py does.
TIMEOUT_PER_CALL = timedelta(milliseconds=10)
TIMEOUT_MARGIN = timedelta(seconds=30)

# The request order doesn't change the counts, since every pass makes one call
# for each request; any seed will do.
ORDER_SEED = 1

# Any warm-up longer than 0 makes at least one whole pass.
WARMUP = timedelta(microseconds=1)

STRACE = ["strace", "--summary-only", "--summary-columns=name,calls,errors"]

# The driver's second stop is one call of this, made while strace is attached,
# which count takes off.
STOP_CALL = "kill"
# The header strace gives those columns.
SUMMARY_HEADER = ["syscall", "calls", "errors"]

# One system call's count: how many calls, and how many of them failed.
Counts = dict[str, tuple[int, int]]


def parse_summary(text: str) -> Counts:
    """Return the counts in a summary that strace writes with the columns
    name, calls and errors. A call that never failed has an empty errors
    column. The total line is left out. Raise ValueError if the summary
    doesn't have exactly those columns, so a change in strace's output can't
    be misread."""
    lines = text.splitlines()
    if not lines or lines[0].split() != SUMMARY_HEADER:
        raise ValueError(f"strace's summary has columns {lines[:1]}, not {SUMMARY_HEADER}")
    counts = {}
    for line in lines[1:]:
        fields = line.split()
        if not fields or set(fields[0]) == {"-"} or fields[0] == "total":
            continue
        name, calls, *errors = fields
        if len(errors) > 1:
            raise ValueError(f"strace's summary has an extra column: {line!r}")
        counts[name] = (int(calls), int(errors[0]) if errors else 0)
    return counts


def count(driver: client.Driver, strategy: str, built: trees.Built) -> tuple[client.Run, Counts]:
    """Run strategy on built's requests, making one warm-up pass and one
    measured pass, and count the measured pass's system calls. Return the run
    and the counts."""
    with tempfile.TemporaryDirectory() as tmp:
        summary = Path(tmp) / "summary"
        timeout = 2 * built.n_requests * TIMEOUT_PER_CALL + TIMEOUT_MARGIN
        run = client.time(
            driver.command, WARMUP, 1, ORDER_SEED, strategy, "read", built.root,
            built.requests, cwd=built.cwd, timeout=timeout, around_passes=trace_passes(summary),
        )  # fmt: skip
        if run.failure:
            return run, {}
        counts = parse_summary(summary.read_text())
    calls, errors = counts.pop(STOP_CALL, (0, 0))
    if calls == 0:
        raise ValueError(f"strace counted no {STOP_CALL} call, which stopped the driver")
    if calls > 1 or errors:
        counts[STOP_CALL] = (calls - 1, errors)
    return run, counts


def trace_passes(summary: Path) -> client.AroundPasses:
    """Return what to run around a driver's measured passes: at its first stop,
    attach strace to it, writing a summary to summary, and continue it; at its
    second stop, detach strace, and continue it again."""

    def around(pid: int, deadline: float) -> None:
        client.wait_until_stopped(pid, deadline, "before its measured passes")
        strace = subprocess.Popen(
            [*STRACE, "--output", str(summary), "-p", str(pid)],
            stderr=subprocess.PIPE,
            text=True,
        )
        assert strace.stderr is not None
        try:
            # strace says when it has attached; continuing the driver before
            # then would miss its first calls.
            said = strace.stderr.readline()
            if "attached" not in said:
                raise RuntimeError(
                    f"strace didn't attach to the driver: {said.strip() or 'it said nothing'}"
                )
            os.kill(pid, signal.SIGCONT)
            client.wait_until_stopped(pid, deadline, "after its measured passes")
        finally:
            # On SIGINT strace detaches, writes the summary and exits.
            strace.send_signal(signal.SIGINT)
            strace.communicate()
        os.kill(pid, signal.SIGCONT)

    return around


def describe(counts: Counts, requests: int) -> str:
    """Return a line giving the system calls per call, most frequent first."""
    if not counts:
        return "none"
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1][0], kv[0]))
    parts = []
    for name, (calls, errors) in ranked:
        part = f"{name} {calls / requests:g}"
        if errors:
            part += f" ({errors / requests:g} failing)"
        parts.append(part)
    total = sum(c for c, _ in counts.values()) / requests
    return f"{total:g}: " + ", ".join(parts)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Count each strategy's system calls per call.")
    p.add_argument(
        "--driver", action="append", help="count only this driver (repeatable; default: all)"
    )
    p.add_argument("--strategy", action="append", help="count only this strategy (repeatable)")
    p.add_argument("--target", action="append", choices=list(trees.TARGETS), help="(repeatable)")
    p.add_argument("--seed", type=int, default=1, help="the seed the trees are built from")
    p.add_argument("--sweeps", type=Path, default=trees.SWEEPS, help="the sweeps to count")
    p.add_argument(
        "--out", type=Path, help="results file (default: results/raw/syscalls-<time>.jsonl)"
    )
    p.add_argument("--no-build", action="store_true", help="do not build the drivers first")
    p.add_argument(
        "--trees",
        type=Path,
        help="count on the trees this manifest names (trees.write_manifest), instead of building "
        "them; they must be the trees this would build",
    )
    args = p.parse_args(argv)

    if shutil.which("strace") is None:
        p.error("strace isn't installed")
    started = system.utc_now()
    machine = system.describe(pinned=False)
    # The trees are sized from the caches of the lowest CPU this process may
    # use: this builds its trees from them, or, given --trees, checks that the
    # trees it is given are sized for caches of the same size. Inside bench
    # mode's cgroup, that CPU is the one harness.bench pins to. Outside it, as
    # when harness.session runs this, it is another CPU, whose caches are the
    # same size on a machine whose cores are alike.
    cpu = min(os.sched_getaffinity(0))
    caches = system.caches(cpu)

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
    chosen = {
        d.name: [
            s for s in offered[d.name]
            if not s.unavailable and (not args.strategy or s.name in args.strategy)
        ]
        for d in drivers
    }  # fmt: skip
    targets = args.target or list(trees.TARGETS)
    sweeps = trees.load_sweeps(args.sweeps)
    cells = list(dict.fromkeys(c for cs in sweeps.values() for c in cs))
    strace_version = subprocess.run(
        ["strace", "--version"], capture_output=True, text=True, check=True
    ).stdout.splitlines()[0]

    stamp = started.replace("-", "").replace(":", "")
    out_path = args.out or results.RESULTS / f"syscalls-{stamp}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    failed: list[tuple[str, client.Run]] = []
    with ExitStack() as stack:
        if args.trees:
            built, described = trees.read_manifest(args.trees, args.seed, targets, caches, cells)
        else:
            built, described = trees.build(cells, targets, caches, args.seed, stack)
        out = stack.enter_context(open(out_path, "x"))
        results.write_record(
            out,
            {
                "kind": "header",
                "started": started,
                "commit": results.git("rev-parse", "HEAD"),
                "dirty": bool(results.git("status", "--porcelain")),
                "machine": machine,
                "caches": caches,
                "trees": str(args.trees) if args.trees else None,
                "strace": strace_version,
                "drivers": [
                    results.driver_entry(d, offered[d.name], chosen[d.name]) for d in drivers
                ],
                "options": {
                    "targets": targets,
                    "seed": args.seed,
                    "bytes_per_dentry": trees.BYTES_PER_DENTRY,
                },
                "cells": [{**asdict(c), **described[c]} for c in cells],
                "sweeps": {name: [asdict(c) for c in cs] for name, cs in sweeps.items()},
            },
        )
        jobs = [(b, d, s) for b in built for d in drivers for s in chosen[d.name]]
        # map gives the results in the jobs' order, so the file's order
        # doesn't depend on which run finishes first.
        with ThreadPoolExecutor(max_workers=len(os.sched_getaffinity(0))) as pool:
            counted = pool.map(lambda job: count(job[1], job[2].name, job[0]), jobs)
            for i, ((b, d, s), (run, counts)) in enumerate(zip(jobs, counted, strict=True), 1):
                what = f"{b.target} {b.cell} {d.name} {s.name}"
                if run.failure:
                    failed.append((what, run))
                results.write_record(
                    out,
                    {
                        "kind": "count",
                        "driver": d.name,
                        "target": b.target,
                        "cell": asdict(b.cell),
                        "strategy": s.name,
                        "semantics": s.semantics,
                        "requests": b.n_requests,
                        "failure": run.failure,
                        "outcomes": [
                            {"ok": o.ok, "label": o.label, "count": o.count} for o in run.outcomes
                        ],
                        "syscalls": {
                            name: {"calls": c, "errors": e} for name, (c, e) in counts.items()
                        },
                    },
                )
                outcome = ", ".join("ok" if o.ok else f"error {o.label}" for o in run.outcomes)
                if outcome:
                    outcome = f" ({outcome})"
                print(
                    f"[{i}/{len(jobs)}] {what}{outcome}: "
                    f"{run.failure or describe(counts, b.n_requests)}",
                    file=sys.stderr,
                )
        results.write_record(out, {"kind": "end", "finished": system.utc_now()})
    print(out_path)
    if failed:
        print(f"\n{plural(len(failed), 'run')} failed:", file=sys.stderr)
        for what, run in failed:
            print(f"  {what}: {run.failure}", file=sys.stderr)
            for line in run.stderr.strip().splitlines()[:20]:
                print(f"      {line}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
