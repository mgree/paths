"""The summary of a correctness run: a table of the fixtures some strategy
didn't pass, the attempts that timed out and ran again, and the ones where the
driver failed. runner.check prints it at the end of each run; this module
prints it for a results file from any run.

    python -m runner.summarize [results/raw/check-<start>.jsonl] [--details]

With no file named, it summarizes the newest one in results/raw. It exits 1
if any attempt broke the driver, as runner.check does."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from common import color
from common.text import plural
from protocol import client
from runner.records import Result, RootShape, Verdict, load

RESULTS = client.REPO / "results" / "raw"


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


def show(results: list[Result], path: Path, *, with_details: bool = False) -> int:
    """Print the summary of results, which came from path. Return 1 if any
    attempt broke the driver, and 0 otherwise."""
    print(report(results, color.use_color()))
    if with_details:
        print()
        print(details(results))
    print(f"\nresults: {path}")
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("results", type=Path, nargs="?", help="results file (default: the newest)")
    p.add_argument(
        "--details", action="store_true", help="also list each failure with what happened"
    )
    args = p.parse_args(argv)
    path = args.results or max(RESULTS.glob("check-*.jsonl"), default=None)
    if path is None:
        p.error(f"no results in {RESULTS}")
    _, results = load(path)
    return show(results, path, with_details=args.details)


if __name__ == "__main__":
    sys.exit(main())
