"""This module builds every number and table the write-up quotes from the
stored sessions in results/sessions, so that the README, the blog post and
the paper all quote the same numbers, and none is typed by hand.

Before it builds anything, it checks that the stored files tell one story:

- Every benchmark session qualifies (harness.qualify), and all of them ran
  the same drivers on the same machine, set up the same way, as
  analysis.bootstrap requires of sessions it combines. Sessions that timed
  different cells, because they ran different sweeps, are grouped apart,
  but must still match in everything else.
- Every correctness check ran the same driver binaries on the same kernel,
  and wherever two checks judged the same strategy on the same fixture,
  they gave the same verdict. A check from before a fixture was added
  simply lacks it.
- Every benchmark session's own correctness check is among them.
- Every fixture a check judged still exists.

If any of these fails, it says what differs and where, and builds nothing.

It writes to build/writeup:

- numbers.json: every number, under a name such as
  ratio/depth+working-set/c/walk-beneath/tmpfs/depth-16-half-l3, with the
  text to print for it. A ratio's name starts with the sweeps its sessions
  ran, since two sets of sessions that time the same cell time it in
  different trees.
- numbers.tex: the same, for the paper: \\pn{<name>} prints a number's text.
- headline.md: the README's table of results.
- hazards.md: the README's table of hazards, from the fixtures alone.
- strategies.md: the README's table of each driver's strategies, by mechanism.
- SOURCES: every file it read, with its sha256.

With --readme, it also replaces the text between <!-- writeup:<name> -->
and <!-- /writeup:<name> --> in README.md with <name>.md, for each table.
With --check, it changes nothing and exits with an error if any of
README.md's tables is out of date.

    python -m analysis.writeup [--readme | --check] [--out DIR]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from analysis import bootstrap
from analysis.bootstrap import BASELINES, SESSIONS
from common.text import plural
from harness.qualify import cell_name, problems
from harness.trees import BYTES_PER_DENTRY, WorkingSet
from protocol.client import MECHANISMS, REPO
from runner.records import Verdict
from treegen.spec import THREATS, Fixture, Op, Threat, all_fixtures

OUT = REPO / "build" / "writeup"
README = REPO / "README.md"

# The sessions, cell and filesystem the headline table reports. Sessions are
# named by the sweeps they ran, joined with +.
HEADLINE_SWEEPS = "depth+working-set"
HEADLINE_CELL = "depth 16, half-L3"
HEADLINE_TARGET = "tmpfs"
# Draws and seed for the bootstrap, so that the numbers come out the same on
# every build. The published intervals are the t intervals, which need no
# draws; the bootstrap's are kept in numbers.json beside them.
DRAWS = 2_000
SEED = 0
# Mounts inside the root that can lead out of it. Fixtures with one are left
# out of every threat model here, since they describe how the host is set up,
# not what an attacker does.
LEAKY_MOUNTS = ("proc", "bind")


@dataclass(frozen=True)
class Model:
    """A threat model: what an attacker controls, and which operations the
    program makes. A fixture counts under it if its threat and its operation
    are among these."""

    title: str
    threats: tuple[Threat, ...]
    ops: tuple[Op, ...]


MODELS = {
    "static": Model("Hostile request, reads", ("benign", "request"), ("read",)),
    "tree": Model("Hostile tree", ("benign", "request", "tree"), ("read", "newfile", "write")),
    "all": Model(
        "Hostile tree, changed during lookup",
        ("benign", "request", "tree", "concurrent"),
        ("read", "newfile", "write"),
    ),
}


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- checks -------------------------------------------------------------------


def bench_differences(sessions: list[list[dict]], names: list[str]) -> list[str]:
    """Return a line for each part of the benchmark sessions' setup, other
    than their cells, that isn't the same in all of them."""
    setups = [{k: v for k, v in bootstrap.setup(r).items() if k != "cells"} for r in sessions]
    return bootstrap.fields_that_differ(setups, names)


def check_differences(headers: list[dict], names: list[str]) -> list[str]:
    """Return a line for each driver binary or kernel that isn't the same in
    every check."""
    setups = [
        {"kernel": h["kernel"]} | {f"{d} driver": v["sha256"] for d, v in h["drivers"].items()}
        for h in headers
    ]
    return bootstrap.fields_that_differ(setups, names)


VerdictKey = tuple[str, str, str, str]  # driver, strategy, fixture, root shape


def verdicts(checks: list[list[dict]], names: list[str]) -> tuple[dict[VerdictKey, str], list[str]]:
    """Return every verdict the checks give, by driver, strategy, fixture and
    root shape, and a line for each one that two checks disagree on."""
    seen: dict[VerdictKey, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for name, records in zip(names, checks, strict=True):
        for r in records[1:]:
            key = (r["driver"], r["strategy"], r["fixture"], r["root_shape"])
            seen[key][r["verdict"]].append(name)
    out, found = {}, []
    for key, by_verdict in seen.items():
        if len(by_verdict) > 1:
            found.append(
                f"{'/'.join(key)}: "
                + "; ".join(f"{v} in {', '.join(ns)}" for v, ns in by_verdict.items())
            )
        out[key] = next(iter(by_verdict))
    return out, found


# --- numbers -------------------------------------------------------------------


def slug(text: str) -> str:
    """Return text as a name part: lowercase, .. spelled dotdots, and runs of
    anything but letters and digits turned into one hyphen."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower().replace("..", "dotdots")).strip("-")


def sweeps(session: list[dict]) -> str:
    """Return the name of the sweeps a session ran: their names, joined with +."""
    return "+".join(session[0]["sweeps"])


def ratio_numbers(rows: list[dict], ran: str) -> dict[str, dict]:
    """Return, for each bootstrap row from sessions that ran the sweeps ran,
    its ratio and the ends of its 95% t interval, named
    ratio/<ran>/<driver>/<strategy>/<target>/<cell>, and the bootstrap's own
    interval beside them."""
    out = {}
    for r in rows:
        name = f"ratio/{ran}/{r['driver']}/{r['strategy']}/{r['target']}/{slug(r['cell'])}"
        out[name] = {"value": r["ratio"], "text": f"{r['ratio']:.2f}"}
        out[name + "/low"] = {"value": r["t_low"], "text": f"{r['t_low']:.2f}"}
        out[name + "/high"] = {"value": r["t_high"], "text": f"{r['t_high']:.2f}"}
        out[name + "/boot-low"] = {"value": r["low"], "text": f"{r['low']:.2f}"}
        out[name + "/boot-high"] = {"value": r["high"], "text": f"{r['high']:.2f}"}
        out[name + "/sessions"] = {"value": r["sessions"], "text": str(r["sessions"])}
    return out


def counts(found: dict[VerdictKey, str], fixtures: list[Fixture], model: Model) -> dict:
    """Return, for each driver's strategy, how many of the fixtures that count
    under model it passed, how many it was judged on, how many it escaped
    the root on, and how many it opened the wrong file inside the root on,
    all on the plain root. A skipped fixture isn't counted."""
    counted = {
        f.name
        for f in fixtures
        if f.threat in model.threats and f.request.op in model.ops and not leaky(f)
    }
    out: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"passed": 0, "judged": 0, "escaped": 0, "wrong_file": 0}
    )
    for (driver, strategy, fixture, shape), v in found.items():
        verdict = Verdict(v)
        if shape != "plain" or fixture not in counted or verdict is Verdict.SKIPPED:
            continue
        c = out[driver, strategy]
        c["judged"] += 1
        c["passed"] += verdict is Verdict.PASSED
        c["escaped"] += verdict is Verdict.ESCAPED
        c["wrong_file"] += verdict is Verdict.WRONG_FILE
    return dict(out)


def correctness_numbers(found: dict[VerdictKey, str], fixtures: list[Fixture]) -> dict[str, dict]:
    out = {}
    for m, model in MODELS.items():
        for (driver, strategy), c in counts(found, fixtures, model).items():
            for k, v in c.items():
                out[f"correct/{m}/{driver}/{strategy}/{k}"] = {"value": v, "text": str(v)}
    return out


def tex(numbers: dict[str, dict]) -> str:
    """Return numbers as LaTeX: \\pn{<name>} prints a number's text."""
    lines = [
        "% Written by analysis.writeup; don't edit.",
        "\\providecommand{\\pn}[1]{\\ifcsname pn@#1\\endcsname\\csname pn@#1\\endcsname"
        "\\else\\textbf{??#1??}\\fi}",
    ]
    lines += [
        f"\\expandafter\\def\\csname pn@{k}\\endcsname{{{v['text']}}}" for k, v in numbers.items()
    ]
    return "\n".join(lines) + "\n"


# --- the headline table --------------------------------------------------------


def span(values: list[int]) -> str:
    """Return values as one number, or as the range they cover, with commas."""
    lo, hi = min(values), max(values)
    return f"{lo:,}" if lo == hi else f"{lo:,}–{hi:,}"


def cell_legend(headers: list[dict]) -> str:
    """Return what the headline cell's depth and working set mean, from the
    cell as the sessions with these headers built it."""
    cells = [
        c for h in headers for c in h["cells"] if cell_name(c) == HEADLINE_CELL and not c["fixture"]
    ]
    ws = WorkingSet(cells[0]["working_set"])
    cache = {h["pinned_to"]["caches"][ws.cache]["bytes"] for h in headers}
    mib = span([b // 2**20 for b in cache])
    return (
        f"- {HEADLINE_CELL}: each request's path has {cells[0]['depth']} directories;"
        f" the {span([c['requests'] for c in cells])} requests touch"
        f" {span([c['entries'] for c in cells])} distinct entries, about {ws.times:g} × the pinned"
        f" CPU's {mib} MiB {ws.cache} at {BYTES_PER_DENTRY} bytes an entry."
    )


def headline(
    numbers: dict[str, dict],
    drivers: list[dict],
    timed: list[Path],
    checked: list[Path],
    headers: list[dict],
) -> str:
    """Return the README's table: each driver's strategies, with each one's
    time per call as a multiple of its language's baseline in the headline cell,
    and its correctness under each threat model. Where a strategy comes in
    -beneath and -in-root forms, only the -in-root form is shown: the two
    differ only in whether an escape is refused or kept to the root.
    Under the table is a legend that records how the
    table was made and what its marks mean, and nothing more: the README's
    own text explains it."""
    cell = slug(HEADLINE_CELL)
    n = numbers
    head = ["Language", "Strategy", "Time vs baseline"] + [m.title for m in MODELS.values()]
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for d in drivers:
        name = d["name"]
        if name not in BASELINES:
            continue
        for strategy in d["strategies"]:
            if strategy.endswith("-beneath"):
                continue
            key = f"ratio/{HEADLINE_SWEEPS}/{name}/{strategy}/{HEADLINE_TARGET}/{cell}"
            if strategy == BASELINES[name]:
                time = "×1"
            elif key in n:
                time = f"×{n[key]['text']} ({n[key + '/low']['text']}–{n[key + '/high']['text']})"
            else:
                time = "fails"
            row = [name, f"`{strategy}`", time]
            for m in MODELS:
                c = f"correct/{m}/{name}/{strategy}"
                passed, judged, escaped = (
                    numbers[f"{c}/{k}"]["value"] for k in ("passed", "judged", "escaped")
                )
                mark = "💥" if escaped else "✅" if passed == judged else "⚠️"
                row.append(
                    f"{mark} {passed}/{judged}"
                    + (f", {plural(escaped, 'escape')}" if escaped else "")
                )
            out.append("| " + " | ".join(row) + " |")
    stamps = ", ".join(f.stem.removeprefix("bench-") for f in timed)
    baselines = ", ".join(
        f"`{BASELINES[d['name']]}` for {d['name']}" for d in drivers if d["name"] in BASELINES
    )
    out += [
        "",
        f"- Time: per call, at {HEADLINE_CELL} on {HEADLINE_TARGET}, as a multiple of the"
        f" language's baseline ({baselines}), with a 95% t interval over the sessions that ran"
        f" {HEADLINE_SWEEPS}.",
        cell_legend(headers),
        f"- Correctness: fixtures passed / fixtures judged under each column's threat model,"
        f" without fixtures that mount {' or '.join(LEAKY_MOUNTS)} inside the root.",
        "- ✅ all passed; ⚠️ some failed, none escaped; 💥 some escaped the root.",
        f"- Sources, in results/sessions: {len(timed)} sessions ({stamps}) and all"
        f" {len(checked)} correctness checks.",
    ]
    return "\n".join(out) + "\n"


def leaky(f: Fixture) -> bool:
    return any(m.type in LEAKY_MOUNTS for m in f.mounts)


def hazard_numbers(fixtures: list[Fixture]) -> dict[str, dict]:
    """Return how many hazards and fixtures there are, and how many fixtures
    each hazard and each threat has."""
    out = {"hazards": len({f.hazard for f in fixtures}), "fixtures": len(fixtures)}
    for f in fixtures:
        for k in (f"fixtures/hazard/{slug(f.hazard)}", f"fixtures/threat/{f.threat}"):
            out[k] = out.get(k, 0) + 1
    return {k: {"value": v, "text": str(v)} for k, v in out.items()}


def hazards(fixtures: list[Fixture]) -> str:
    """Return the README's table of hazards: a row for each hazard the
    fixtures name, and a column for each threat, holding the hazard's
    fixtures with that threat. Rows go from the hazards whose worst fixture
    needs the least control to those that need the most, then by name."""
    by: dict[str, dict[Threat, list[str]]] = defaultdict(lambda: defaultdict(list))
    for f in sorted(fixtures, key=lambda f: f.name):
        by[f.hazard][f.threat].append(f"`{f.name}`" + ("†" if leaky(f) else ""))

    def worst(h: str) -> int:
        return max(THREATS.index(t) for t in by[h])

    head = ["Hazard", *THREATS]
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for h in sorted(by, key=lambda h: (worst(h), h)):
        out.append("| " + " | ".join([h, *(", ".join(by[h][t]) for t in THREATS)]) + " |")
    out += [
        "",
        "- Columns: the least an attacker must control for the fixture to matter.",
        f"- †: mounts {' or '.join(LEAKY_MOUNTS)} inside the root; not in the results table.",
        f"- Source: the {len(fixtures)} fixtures in treegen/fixtures.",
    ]
    return "\n".join(out) + "\n"


def strategies(drivers: list[dict]) -> str:
    """Return the README's table of strategies: a row for each mechanism and a
    column for each driver, holding the driver's strategies that use it, as
    the driver itself lists them."""
    head = ["Mechanism", *(d["name"] for d in drivers)]
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for m in MECHANISMS:
        cells = [
            ", ".join(f"`{s}`" for s in d["strategies"] if d["mechanisms"][s] == m) for d in drivers
        ]
        out.append("| " + " | ".join([f"`{m}`", *cells]) + " |")
    out += ["", "- Source: each driver's list of its strategies, in the benchmark sessions."]
    return "\n".join(out) + "\n"


def splice(text: str, name: str, body: str) -> str:
    """Return text with what lies between its writeup markers for name
    replaced by body. Raise ValueError if the markers aren't there once each,
    in order."""
    start, end = f"<!-- writeup:{name} -->\n", f"<!-- /writeup:{name} -->"
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError(f"expected one {start.strip()} before one {end}")
    before, rest = text.split(start)
    after = rest.split(end)[1]
    return before + start + body + end + after


# --- main ----------------------------------------------------------------------


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def disagreements(
    benches: dict[str, list[dict]],
    checks: dict[str, list[dict]],
    stored: set[str],
    fixtures: set[str],
) -> tuple[dict[VerdictKey, str], list[str]]:
    """Return every verdict the checks give, and a line for each way the
    files disagree with each other. Benchmark sessions and checks are keyed
    by file name; stored holds the sha256 of every stored check, and
    fixtures the name of every fixture that exists."""
    found = bench_differences(list(benches.values()), list(benches))
    found += check_differences([c[0] for c in checks.values()], list(checks))
    judged, disagree = verdicts(list(checks.values()), list(checks))
    found += disagree
    for name, records in benches.items():
        if records[0]["correctness"]["sha256"] not in stored:
            found.append(f"{name}: its correctness check isn't in {SESSIONS}")
    gone = sorted({k[2] for k in judged} - fixtures)
    if gone:
        found.append(f"checks judge fixtures that no longer exist: {', '.join(gone)}")
    sessions = list(benches.values())
    headline_sessions = [r for r in sessions if sweeps(r) == HEADLINE_SWEEPS]
    if not any(HEADLINE_CELL in {cell_name(c) for c in r[0]["cells"]} for r in headline_sessions):
        found.append(f"no session that ran {HEADLINE_SWEEPS} timed {HEADLINE_CELL}")
    groups = bootstrap.by_cells(sessions)
    for group in groups:
        ran = {sweeps(sessions[i]) for i in group}
        if len(ran) > 1:
            found.append(f"sessions that timed the same cells name their sweeps {sorted(ran)}")
    if len({sweeps(sessions[g[0]]) for g in groups}) < len(groups):
        found.append("sessions that timed different cells give their sweeps the same names")
    return judged, found


def gather() -> tuple[
    dict[str, dict], list[dict], list[Path], list[Path], list[Path], list[Fixture]
]:
    """Check the stored files, and return the numbers, the drivers the
    benchmark sessions ran, the files read, the sessions the headline table's
    times come from, the correctness checks and the fixtures. Stop the program, saying why,
    if the files don't tell one story."""
    bench_files = sorted(SESSIONS.glob("bench-*.jsonl"))
    check_files = sorted(SESSIONS.glob("check-*.jsonl"))
    if not bench_files or not check_files:
        raise SystemExit(f"{SESSIONS} needs benchmark sessions and correctness checks")
    benches = [read_jsonl(f) for f in bench_files]
    checks = [read_jsonl(f) for f in check_files]
    found = []
    for f, records in zip(bench_files, benches, strict=True):
        found += [f"{f.name}: {why}" for why in problems(records)]
    fixtures = all_fixtures()
    judged, disagree = disagreements(
        {f.name: r for f, r in zip(bench_files, benches, strict=True)},
        {f.name: r for f, r in zip(check_files, checks, strict=True)},
        {sha256(f) for f in check_files},
        {f.name for f in fixtures},
    )
    found += disagree
    if found:
        raise SystemExit("The stored sessions don't agree:\n" + "\n".join(f"  {w}" for w in found))

    numbers: dict[str, dict] = {}
    for group in bootstrap.by_cells(benches):
        ran = sweeps(benches[group[0]])
        rows, _ = bootstrap.intervals([benches[i] for i in group], DRAWS, 0.05, SEED)
        numbers |= ratio_numbers(rows, ran)
        numbers[f"sessions/{ran}"] = {"value": len(group), "text": str(len(group))}
    numbers |= correctness_numbers(judged, fixtures)
    numbers |= hazard_numbers(fixtures)
    timed = [f for f, r in zip(bench_files, benches, strict=True) if sweeps(r) == HEADLINE_SWEEPS]
    files = bench_files + check_files
    return numbers, benches[-1][0]["drivers"], files, timed, check_files, fixtures


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Build the write-up's numbers and tables.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--readme", action="store_true", help="also update README.md's tables")
    mode.add_argument("--check", action="store_true", help="fail if README.md's tables are stale")
    p.add_argument("--out", type=Path, default=OUT, help=f"where to write them (default {OUT})")
    args = p.parse_args(argv)
    numbers, drivers, files, timed, checked, fixtures = gather()
    tables = {
        "headline": headline(
            numbers, drivers, timed, checked, [json.loads(f.open().readline()) for f in timed]
        ),
        "hazards": hazards(fixtures),
        "strategies": strategies(drivers),
    }
    if args.check or args.readme:
        text = README.read_text()
        updated = text
        for name, table in tables.items():
            updated = splice(updated, name, table)
        if args.check:
            if updated != text:
                raise SystemExit(
                    "README.md's tables are out of date: run python -m analysis.writeup --readme"
                )
            return
        README.write_text(updated)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "numbers.json").write_text(json.dumps(numbers, indent=1, sort_keys=True) + "\n")
    (args.out / "numbers.tex").write_text(tex(numbers))
    for name, table in tables.items():
        (args.out / f"{name}.md").write_text(table)
    (args.out / "SOURCES").write_text(
        "".join(f"{sha256(f)}  {f.relative_to(REPO)}\n" for f in files)
    )
    print(f"wrote {len(numbers)} numbers and {len(tables)} tables to {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
