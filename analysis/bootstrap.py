"""This module puts intervals on each strategy's time per call as a multiple
of its own language's join, the ratio the figures ratios-depth and
ratios-working-set draw, using one or more benchmark sessions.

A ratio from one session would come out a little different if the session
were run again. The module estimates how different by the bootstrap: it makes
many imaginary repeats of the study out of the runs it has, computes the
ratio in each, and reports the range that holds the middle 95% of them.

Each imaginary repeat draws sessions at random, with replacement, as many as
there are, and then, within each drawn session, draws run numbers the same
way. Run n of every strategy happens in the same round with the same seed
(harness.bench), so a drawn run number takes the strategy's run n and its
baseline's run n together. Whatever slowed a session or a round slows both,
and their ratio cancels it.

A run's time is the geometric mean of its calls. A ratio is the geometric
mean, over the drawn sessions, of each session's ratio, which is the geometric
mean, over the drawn runs, of each run's time over its baseline's. Every
session counts the same, however many runs it has.

With one session, the intervals show only how runs vary within a session.
Sessions vary more (a fresh forest, a fresh boot), and one session can't show
how much, so the module says so. With two or more, it also reports how much
the sessions' ratios spread, and, from that spread, how many sessions would
put each ratio within --precision of its true value, using Student's t on the
sessions' ratios. That count assumes the sessions seen so far spread as much
as future ones will, so it improves as sessions accumulate.

    python -m analysis.bootstrap [results/sessions/bench-<time>.jsonl ...]
        [--draws N] [--precision 0.05] [--seed N] [--out FILE]

With no sessions named, it uses every session in results/sessions. Sessions
that timed different cells, because they ran different sweeps, aren't
combined: their trees differ, even for a cell they share. Each set of cells
gets its own table.

Every session must qualify (harness.qualify), and all of them must have run
the same drivers, file for file, on the same machine set up the same way:
the same CPU speed limit, kernel and boot options, CPU, pinning and
caches, CPU driver and governor, and ASLR. A session that differs in any of
these measures different code or a different machine, and the module
refuses to mix it in rather than count the difference as spread between
sessions. Sessions from different commits mix if their drivers are the same.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

from harness.qualify import cell_name, geomean, problems, run_hist
from protocol.client import REPO

# Each driver's baseline: the plain join a program in that language writes
# when it doesn't think about escapes. The figures divide each of the
# driver's strategies by it, so that what the language itself costs (its
# runtime, how it makes system calls) cancels out.
BASELINES = {"c": "string-concat", "rust": "join", "go": "join", "python": "join"}
# Where finished sessions are kept.
SESSIONS = REPO / "results" / "sessions"

# Each ratio's key: its driver, target, cell and strategy.
Key = tuple[str, str, str, str]

LEVEL = 0.95
# Student's t at 97.5%, the bound of a 95% interval, by degrees of freedom
# (one fewer than the number of sessions). Past the table, the value is
# taken as 2.0, a little above where t settles.
T_975 = [
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
]  # fmt: skip
# The most sessions sessions_needed reports; past it, it reports None.
MOST_SESSIONS = 100


# The fields of a session header's machine record that should be the same in
# every session. The rest (the time, temperatures, load) change from session
# to session without changing the machine.
MACHINE_FIELDS = (
    "hostname",
    "platform",
    "cmdline",
    "cpu_model_name",
    "cpu_count",
    "cpu_affinity",
    "cpu_config",
    "aslr",
)


def t_975(df: int) -> float:
    return T_975[df - 1] if df <= len(T_975) else 2.0


def setup(records: list[dict]) -> dict:
    """Return what a qualifying session ran and how its machine was set up:
    its cells, the hash of each file each driver ran, the fields of
    MACHINE_FIELDS, the CPU and caches it was pinned to, and the speed that CPU
    was limited to, which is the same for every run of a qualifying session."""
    header = records[0]
    out: dict = {"cells": sorted(cell_name(c) for c in header["cells"])}
    out |= {f"{d['name']} driver": d["sha256"] for d in header["drivers"]}
    out |= {k: header["machine"].get(k) for k in MACHINE_FIELDS}
    out["pinned_to"] = header["pinned_to"]
    out["max_khz"] = next(
        (r["before"]["max_khz"] for r in records if r["kind"] == "run" and not r["failure"]), None
    )
    return out


def differences(sessions: list[list[dict]], names: list[str]) -> list[str]:
    """Return a line for each part of setup that isn't the same in every
    session, naming each value and the sessions that had it."""
    return fields_that_differ([setup(records) for records in sessions], names)


def fields_that_differ(setups: list[dict], names: list[str]) -> list[str]:
    """Return a line for each field that isn't the same in every setup,
    naming each value and the setups that had it. A field missing from a
    setup counts as null there."""
    found = []
    for field in dict.fromkeys(k for s in setups for k in s):
        by_value: dict[str, list[str]] = defaultdict(list)
        for name, s in zip(names, setups, strict=True):
            by_value[json.dumps(s.get(field), sort_keys=True)].append(name)
        if len(by_value) > 1:
            found.append(
                f"{field} differs: "
                + "; ".join(f"{v} in {', '.join(ns)}" for v, ns in by_value.items())
            )
    return found


def by_cells(sessions: list[list[dict]]) -> list[list[int]]:
    """Return the sessions' positions in the list, grouped by the cells they
    timed."""
    groups: dict[str, list[int]] = defaultdict(list)
    for i, records in enumerate(sessions):
        groups[json.dumps(setup(records)["cells"])].append(i)
    return list(groups.values())


def log_ratios(records: list[dict]) -> dict[Key, dict[int, float]]:
    """Return, for each strategy of each driver with a baseline in a session,
    on each target and cell, the log of each run's time over its baseline's
    run with the same number. A strategy is left out of a cell whose fixture
    it fails, and a run is left out if it or its baseline's run failed."""
    header = records[0]
    cells = {cell_name(c): c for c in header["cells"]}
    logs: dict[tuple[str, str, str, str], dict[int, float]] = defaultdict(dict)
    for r in records:
        if r["kind"] != "run" or r["driver"] not in BASELINES or r["failure"]:
            continue
        hist = run_hist(r)
        if not hist or run_hist(r, ok=False):
            continue
        name = cell_name(r["cell"])
        logs[r["driver"], r["target"], name, r["strategy"]][r["run"]] = math.log(geomean(hist))
    out: dict[Key, dict[int, float]] = {}
    for (driver, target, name, strategy), runs in logs.items():
        baseline = BASELINES[driver]
        if strategy == baseline or strategy in cells[name]["fails"][driver]:
            continue
        base = logs.get((driver, target, name, baseline), {})
        paired = {n: v - base[n] for n, v in runs.items() if n in base}
        if paired:
            out[driver, target, name, strategy] = paired
    return out


def estimate(sessions: list[list[float]]) -> float:
    """Return the log ratio of sessions, each a list of its runs' log ratios:
    the mean over sessions of each session's mean over its runs."""
    return sum(sum(runs) / len(runs) for runs in sessions) / len(sessions)


def bootstrap(sessions: list[list[float]], draws: int, rng: random.Random) -> list[float]:
    """Return draws log ratios, each from drawing sessions, then each drawn
    session's runs, at random with replacement."""
    out = []
    for _ in range(draws):
        drawn = [rng.choice(sessions) for _ in sessions]
        out.append(estimate([[rng.choice(runs) for _ in runs] for runs in drawn]))
    return out


def percentile_interval(values: list[float], level: float = LEVEL) -> tuple[float, float]:
    """Return the range holding the middle level of values."""
    ordered = sorted(values)
    tail = (1 - level) / 2
    lo = ordered[int(tail * (len(ordered) - 1))]
    hi = ordered[math.ceil((1 - tail) * (len(ordered) - 1))]
    return lo, hi


def sessions_needed(sd: float, precision: float) -> int | None:
    """Return how many sessions put a log ratio within precision of its true
    value, at 95%, if sessions' log ratios have standard deviation sd: the
    fewest n, at least 2, with t(n - 1) sd / sqrt(n) at most precision. Return
    None if that takes more than MOST_SESSIONS."""
    for n in range(2, MOST_SESSIONS + 1):
        if t_975(n - 1) * sd / math.sqrt(n) <= precision:
            return n
    return None


def intervals(
    sessions: list[list[dict]], draws: int, precision: float, seed: int
) -> tuple[list[dict], list[Key]]:
    """Return a row for each ratio found in every session, with its estimate
    and bootstrap interval, and, with two or more sessions, the standard
    deviation of the sessions' log ratios, a t interval from them, and how
    many sessions would put it within precision; and the keys left out
    because some session lacks them."""
    per_session = [log_ratios(records) for records in sessions]
    keys = set().union(*per_session)
    shared = sorted(k for k in keys if all(k in s for s in per_session))
    missing = sorted(keys - set(shared))
    rng = random.Random(seed)
    rows = []
    for key in shared:
        runs = [list(s[key].values()) for s in per_session]
        lo, hi = percentile_interval(bootstrap(runs, draws, rng))
        row = {
            "driver": key[0],
            "target": key[1],
            "cell": key[2],
            "strategy": key[3],
            "baseline": BASELINES[key[0]],
            "sessions": len(runs),
            "runs": sum(len(r) for r in runs),
            "ratio": math.exp(estimate(runs)),
            "low": math.exp(lo),
            "high": math.exp(hi),
        }
        if len(runs) >= 2:
            means = [sum(r) / len(r) for r in runs]
            m = sum(means) / len(means)
            sd = math.sqrt(sum((v - m) ** 2 for v in means) / (len(means) - 1))
            half = t_975(len(means) - 1) * sd / math.sqrt(len(means))
            row |= {
                "session_sd": sd,
                "t_low": math.exp(m - half),
                "t_high": math.exp(m + half),
                "sessions_needed": sessions_needed(sd, precision),
            }
        rows.append(row)
    return rows, missing


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description="Bootstrap intervals for each strategy's ratio to its join."
    )
    p.add_argument("sessions", type=Path, nargs="*", help=f"(default: every session in {SESSIONS})")
    p.add_argument("--draws", type=int, default=10_000, help="imaginary repeats (default 10,000)")
    p.add_argument(
        "--precision",
        type=float,
        default=0.05,
        help="how close to its true value each ratio should be, as a fraction (default 0.05,"
        " within about 5%%), for the count of sessions needed",
    )
    p.add_argument("--seed", type=int, default=0, help="seed for the draws (default 0)")
    p.add_argument("--out", type=Path, help="also write the rows as JSON Lines to this file")
    args = p.parse_args(argv)
    files = args.sessions or sorted(SESSIONS.glob("bench-*.jsonl"))
    if not files:
        p.error(f"no sessions in {SESSIONS}; name some")
    sessions = []
    for f in files:
        records = [json.loads(line) for line in f.read_text().splitlines()]
        found = problems(records)
        if found:
            raise SystemExit(f"{f} doesn't qualify:\n" + "\n".join(f"  {why}" for why in found))
        sessions.append(records)
    groups = by_cells(sessions)
    rows = []
    for n, group in enumerate(groups):
        if n:
            print()
        rows += report(
            [files[i] for i in group],
            [sessions[i] for i in group],
            args.draws,
            args.precision,
            args.seed,
        )
    if args.out:
        args.out.write_text("".join(json.dumps(r) + "\n" for r in rows))


def report(
    files: list[Path], sessions: list[list[dict]], draws: int, precision: float, seed: int
) -> list[dict]:
    """Print a table of the ratios of sessions that timed the same cells, read
    from files, and return its rows. Stop the program if the sessions' setups
    differ."""
    found = differences(sessions, [f.name for f in files])
    if found:
        raise SystemExit(
            "The sessions didn't run the same drivers on the same machine setup:\n"
            + "\n".join(f"  {why}" for why in found)
        )
    print(f"{len(files)} session(s): " + ", ".join(f.name for f in files), file=sys.stderr)
    if len(sessions) == 1:
        print(
            "One session: the intervals show only how runs vary within it, not how sessions vary.",
            file=sys.stderr,
        )
    # A precision p on the ratio is a precision of log(1 + p) on its log.
    rows, missing = intervals(sessions, draws, math.log1p(precision), seed)
    for key in missing:
        print(f"left out, not in every session: {' / '.join(key)}", file=sys.stderr)
    several = len(sessions) >= 2
    head = (
        f"{'driver':7} {'target':6} {'cell':34} {'strategy':22} {'ratio':>6}  {'bootstrap 95%':>15}"
    )
    if several:
        head += f"  {'t 95%':>15} {'sd':>6} {'need':>5}"
    print(head)
    for r in rows:
        line = (
            f"{r['driver']:7} {r['target']:6} {r['cell']:34} {r['strategy']:22}"
            f" {r['ratio']:6.2f}  {r['low']:7.2f}–{r['high']:<7.2f}"
        )
        if several:
            need = r["sessions_needed"]
            line += (
                f"  {r['t_low']:7.2f}–{r['t_high']:<7.2f} {r['session_sd'] * 100:5.1f}%"
                f" {need if need is not None else f'>{MOST_SESSIONS}':>5}"
            )
        print(line)
    return rows


if __name__ == "__main__":
    main()
