"""This module draws the figures for one qualified benchmark session.

Each figure is one Vega-Lite spec, written with Altair, so that the paper and
the blog post draw the same chart: the paper includes its SVG, and the blog
embeds its spec. For each figure, the module writes <name>.svg, <name>.png
and <name>.vl.json to the output directory.

Times are per call, and all are read from the session's histograms, so each
is within a bucket of the true value. A median alone hides the long tails, so
the figures show whole distributions as quantile dots, or show P50 with P99
and the slowest call beside it. Every figure shows both filesystems together,
told apart by shape (or, in the CDF, by dashes), since they behave the same.

The main figures show one strategy of each family: the -beneath strategy of
each pair that differs only in semantics. The supplementary figure
in-root-vs-beneath shows that each -in-root strategy costs what its -beneath
twin does.

The figure syscalls plots every driver's strategies' median time per call
against the system calls they make per call, counted by harness.syscalls,
with color for each strategy's mechanism, as its driver's list gives it, and
shape for its language. It needs counts from the same driver binaries as the
benchmark session: the newest such file in results/raw or results/sessions,
or one named with --syscalls. Without one, the module leaves the figure out
and says so. The figures ratios-depth and ratios-working-set draw every
driver with an entry in BASELINES: each strategy's time per call as a
multiple of its own language's plain join, one panel per language. They
draw from every session in results/sessions that analysis.bootstrap would
combine with the one named, and give each ratio's 95% confidence interval
in its tooltip. The figures ratios-symlinks and ratios-dotdots draw the
same way, from the sweeps of path-sweeps.toml, which run in sessions of
their own: the newest such session in results/sessions, and every session
that analysis.bootstrap would combine with it. The other figures draw one
session and one driver, named with --driver. The figure cold-cache draws
each strategy's time per call with a warm cache and with a cold one, from
the sessions of harness.cold in results/sessions: the newest, and every
other set up the same way.

With no session named, the module draws the newest one in results/sessions
with the depth sweep.

The README shows some of the figures as PNGs kept in figures/, with the
sha256 of each one's spec in figures/SPECS. With --readme, the module also
writes those there. With --check, it writes nothing, and exits with an error
if a spec the stored sessions give now has another hash. It compares specs,
not pictures, since how a picture is drawn depends on the fonts a machine
has.

    python -m analysis.figures [results/sessions/bench-<time>.jsonl] [--syscalls FILE] [--out DIR]
    python -m analysis.figures --readme | --check
"""

from __future__ import annotations

import argparse
import hashlib
import html
import itertools
import json
import math
import random
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import altair as alt
import vl_convert as vlc

from analysis import bootstrap
from analysis.bootstrap import BASELINES, SESSIONS
from common.text import plural
from harness.qualify import bucket_width, cell_name, figures, geomean, merged, problems, quantile
from protocol.client import REPO

OUT = REPO / "build" / "figures"
# The figures the README shows, and where they are kept.
README_FIGURES = (
    "slowdowns",
    "ratios-depth",
    "past-path-max",
    "syscalls",
    "ratios-symlinks",
    "in-root-vs-beneath",
    "cold-cache",
)
KEPT = REPO / "figures"
# Where to look for counts. Sessions come first, so that where both hold a
# file of the same name, the figures name the copy kept with the sessions.
COUNTS_DIRS = [SESSIONS, REPO / "results" / "raw"]

# Each family's color, in the fixed order the categorical palette assigns
# them. The order is the one that passes the palette checks for lines, which
# a later family must not change: a family keeps its color in every figure.
FAMILIES = {
    "string-concat": "#257de0",
    "logical": "#f47230",
    "realpath": "#00b894",
    "walk": "#f2a600",
    "openat2": "#ee7fac",
    "openat2-walk": "#008a17",
}
# Each mechanism's color: the color of the C family that uses it, so the
# figure that compares languages colors C's strategies as C's own figures do.
MECHANISMS = {
    "concat": FAMILIES["string-concat"],
    "logical": FAMILIES["logical"],
    "resolve": FAMILIES["realpath"],
    "walk": FAMILIES["walk"],
    "openat2": FAMILIES["openat2"],
    "openat2-walk": FAMILIES["openat2-walk"],
}
# The order targets appear in: tmpfs first, as the one with no storage under it.
TARGETS = ["tmpfs", "ext4"]
# Each target's shape, wherever a figure shows both.
TARGET_SHAPES = ["circle", "square"]

INK = "#191919"
SECONDARY_INK = "#666666"
GRID = "#e7e7e7"
# Axis lines, and the reference rules drawn across a plot.
RULE_INK = "#c2c2c2"
# The fill of a key's box, which hides the grid behind it.
BOX_FILL = "#ffffff"
# The ink for a label that names an error: the palette's critical red, dark
# enough to read on the pale red background.
ERROR_INK = "#dc3c3d"
# The background behind results that are failures: the pale red the
# palette's surfaces allow, which a label always accompanies.
FAIL_BACKGROUND = "#fbebeb"
# About how wide one character is, in pixels: of a 13-point bold title, of an
# 11-point key's words, and of a 10-point inset key's words.
TITLE_CHAR_WIDTH = 7.5
KEY_CHAR_WIDTH = 6.2
KEY_SMALL_CHAR_WIDTH = 5.6


# --- the session's data ------------------------------------------------------


def family(strategy: str) -> tuple[str, str]:
    """Return a strategy's family and the semantics its name gives: the walk,
    openat2 and openat2-walk families come in -beneath and -in-root pairs."""
    for suffix in ("-beneath", "-in-root"):
        if strategy.endswith(suffix):
            return strategy.removesuffix(suffix), suffix[1:]
    return strategy, "beneath"


def rows(records: list[dict], driver: str) -> list[dict]:
    """Return a row for each of driver's strategies on each target and cell in
    a session: its settings, its family, whether its calls open the file or
    fail the cell's fixture, its P50, P99, slowest call and geometric mean over
    all its runs, and the histogram they come from."""
    header = records[0]
    cells = {cell_name(c): c for c in header["cells"]}
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for r in records:
        if r["kind"] == "run" and r["driver"] == driver:
            groups[r["target"], cell_name(r["cell"]), r["strategy"]].append(r)
    out = []
    for (target, name, strategy), runs in groups.items():
        cell = cells[name]
        ok = strategy not in cell["fails"][driver]
        hist = merged(runs, ok)
        (p50, _), (p99, _), (slowest, _) = figures(hist)
        fam, semantics = family(strategy)
        out.append(
            {
                "target": target,
                "cell": name,
                "depth": cell["depth"],
                "working_set": cell["working_set"],
                "names": cell["names"],
                # Sessions from before the sweeps of symlinks and .. don't have these.
                "symlinks": cell.get("symlinks", 0),
                "dotdots": cell.get("dotdots", 0),
                "entries": cell["entries"],
                "sweeps": cell["sweeps"],
                "strategy": strategy,
                "family": fam,
                "semantics": semantics,
                "outcome": "opens the file" if ok else "fails",
                "p50": p50,
                "p99": p99,
                "max": slowest,
                "geomean": geomean(hist),
                "hist": hist,
            }
        )
    return out


def _geometric_mean(values: list[float]) -> float:
    return math.exp(sum(math.log(v) for v in values) / len(values))


def values(picked: list[dict]) -> alt.Data:
    """Return picked rows as a chart's data, without their histograms, which
    would make every spec far bigger."""
    return alt.Data(values=[{k: v for k, v in r.items() if k != "hist"} for r in picked])


def _with_slowdowns(picked: list[dict]) -> list[dict]:
    """Return picked with each row's slowdown: its geometric mean over
    string-concat's, on the same target in the same cell, with a label such as
    "×2.4" for it; how many nanoseconds longer its geometric mean is than
    string-concat's; and its slowdown at P99, its P99 over string-concat's."""
    base = {(r["target"], r["cell"]): r for r in picked if r["family"] == "string-concat"}
    out = []
    for r in picked:
        b = base[r["target"], r["cell"]]
        slowdown = r["geomean"] / b["geomean"]
        label = "×1" if r["family"] == "string-concat" else f"×{slowdown:.1f}"
        out.append(
            {
                **r,
                "slowdown": slowdown,
                "added_ns": r["geomean"] - b["geomean"],
                "p99_slowdown": r["p99"] / b["p99"],
                "label": label,
            }
        )
    return out


@dataclass(frozen=True)
class Sweep:
    """One sweep's rows, ready to draw: the -beneath strategies' rows in its
    cells; each row's level, whose name may hold a line break, marked by "|";
    the levels in order; what the levels are, for an axis; the sweep's name,
    for a title; and the settings it holds fixed."""

    rows: list[dict]
    level: Callable[[dict], str]
    levels: list[str]
    measure: str
    name: str
    fixed: str


def depth_sweep(data: list[dict]) -> Sweep:
    """Return the depth sweep, without its level past PATH_MAX, whose long
    names make it a different kind of cell."""
    picked = [
        r for r in data
        if "depth" in r["sweeps"] and r["names"] is None and r["semantics"] == "beneath"
    ]  # fmt: skip

    def level(r: dict) -> str:
        return str(r["depth"])

    levels = [str(d) for d in sorted({r["depth"] for r in picked})]
    return Sweep(
        picked, level, levels, "directories on the path", "depth", "working set half the L3"
    )


def working_set_sweep(data: list[dict]) -> Sweep:
    """Return the working-set sweep, smallest working set first."""
    picked = [r for r in data if "working-set" in r["sweeps"] and r["semantics"] == "beneath"]

    def level(r: dict) -> str:
        return f"{r['working_set']}|{r['entries']:,}"

    levels = list(dict.fromkeys(level(r) for r in sorted(picked, key=lambda r: r["entries"])))
    return Sweep(picked, level, levels, "working set (entries)", "working set", "depth 16")


def symlinks_sweep(data: list[dict]) -> Sweep:
    """Return the sweep of symlinks on the path, fewest first."""
    return _path_sweep(data, "symlinks", "symlinks on the path")


def dotdots_sweep(data: list[dict]) -> Sweep:
    """Return the sweep of ".." steps on the path, fewest first."""
    return _path_sweep(data, "dotdots", "steps into a directory and back out with ..")


def _path_sweep(data: list[dict], setting: str, measure: str) -> Sweep:
    """Return the sweep named setting, which path-sweeps.toml names after the
    setting it varies."""
    picked = [r for r in data if setting in r["sweeps"] and r["semantics"] == "beneath"]

    def level(r: dict) -> str:
        return str(r[setting])

    levels = [str(n) for n in sorted({r[setting] for r in picked})]
    names = {"symlinks": "symlinks", "dotdots": ".. steps"}
    return Sweep(
        picked, level, levels, measure, names[setting], "depth 16, working set half the L3"
    )


# A label expression that breaks a level's name into lines at each "|".
LINE_BREAKS = "split(datum.label, '|')"


# --- scales, encodings and legends -------------------------------------------


def _family_color(legend: alt.Legend | None = None) -> alt.Color:
    """Return the color encoding for families, with legend, or with none. A
    legend should list only the families a chart shows (its values), but every
    family keeps its color."""
    return alt.Color(
        "family:N",
        scale=alt.Scale(domain=list(FAMILIES), range=list(FAMILIES.values())),
        legend=legend,
    )


def _target_shape(legend: alt.Legend | None = None) -> alt.Shape:
    """Return the shape encoding for targets, with legend, or with none."""
    return alt.Shape(
        "target:N", scale=alt.Scale(domain=TARGETS, range=TARGET_SHAPES), legend=legend
    )


def _boxed_legend(**options: Any) -> alt.Legend:
    """Return an untitled legend on a white box with a hairline border, so the
    grid doesn't show through behind it, placed as options say."""
    return alt.Legend(
        title=None, fillColor=BOX_FILL, strokeColor=GRID, padding=6, cornerRadius=2, **options
    )


def _shown(rows: list[dict]) -> list[str]:
    """Return the families in rows, in the order they appear."""
    return list(dict.fromkeys(r["family"] for r in rows))


def _log_domain(values: list[float]) -> list[float]:
    """Return a log scale's domain from a little below the lowest of values to
    a little above the highest, rather than out to whole powers of ten."""
    return [min(values) / 1.25, max(values) * 1.25]


def _log_ticks(domain: list[float]) -> list[float]:
    """Return 1, 2 and 5 times each power of ten inside domain, for a log
    axis's labels and gridlines."""
    ticks, power = [], 10.0 ** math.floor(math.log10(domain[0]))
    while power <= domain[1]:
        ticks += [m * power for m in (1, 2, 5) if domain[0] <= m * power <= domain[1]]
        power *= 10
    return ticks


def _log_scale(values: list[float]) -> tuple[alt.Scale, alt.Axis]:
    """Return a log scale fitted to values, and an axis with gridlines at 1, 2
    and 5 times each power of ten."""
    domain = _log_domain(values)
    return alt.Scale(type="log", domain=domain, nice=False), alt.Axis(values=_log_ticks(domain))


# --- keys and headings -------------------------------------------------------

# A function that places marks at (x, y) points in a key.
Placer = Callable[[list[tuple[float, float]]], alt.Chart]
# A glyph in a key: given a placer, the glyph's left edge and its width,
# return the marks that draw it.
Glyph = Callable[[Placer, float, float], list[alt.Chart]]


def _point_glyph(
    size: float = 60, filled: bool = True, shape: str = "circle", color: str = SECONDARY_INK
) -> Glyph:
    """Return a glyph that is one point in the middle of its width."""

    def draw(at: Placer, x: float, w: float) -> list[alt.Chart]:
        point = at([(x + w / 2, 0.5)]).mark_point(
            filled=filled, size=size, shape=shape, strokeWidth=1.5, color=color, opacity=1
        )
        return [point]

    return draw


def _line_glyph(width: float, dash: list[int] | None = None, point: Glyph | None = None) -> Glyph:
    """Return a glyph that is a line across its width, with point, if given,
    on top of it."""

    def draw(at: Placer, x: float, w: float) -> list[alt.Chart]:
        line = at([(x, 0.5), (x + w, 0.5)]).mark_line(
            strokeWidth=width, strokeDash=dash or [1, 0], color=SECONDARY_INK
        )
        return [line] + (point(at, x, w) if point else [])

    return draw


def _tick_glyph(at: Placer, x: float, w: float) -> list[alt.Chart]:
    """Draw a black tick, as at a geometric mean."""
    return [at([(x + w / 2, 0.5)]).mark_tick(orient="vertical", size=12, thickness=2, color=INK)]


def key_row(
    entries: list[tuple[Glyph, str]], columns: int | None = None
) -> alt.LayerChart | alt.FacetChart:
    """Return a key: each entry's glyph, then its words. Entries run in one
    row, or, with columns, fill a grid of that many columns row by row, each
    column as wide as its longest entry. Entries are spaced by the length of
    their words, so short ones leave no wide gaps. Glyphs are gray, so the key
    doesn't suggest a family."""
    glyph, gap, row_height = 30, 18, 18
    columns = columns or len(entries)
    rows = math.ceil(len(entries) / columns)

    def entry_width(w: str) -> float:
        return glyph + 6 + KEY_CHAR_WIDTH * len(w)

    widths = [max(entry_width(w) for _, w in entries[c::columns]) for c in range(columns)]
    column_starts = [sum(widths[:c]) + gap * c for c in range(columns)]
    width = sum(widths) + gap * (columns - 1)
    height = row_height * rows
    x = alt.X("x:Q", scale=alt.Scale(domain=[0, width]), axis=None)
    y = alt.Y("y:Q", scale=alt.Scale(domain=[0, rows]), axis=None)

    def placer(row: int) -> Placer:
        """Return a placer for row, where a glyph's y runs from 0 at the row's
        bottom to 1 at its top."""
        bottom = rows - 1 - row

        def at(points: list[tuple[float, float]]) -> alt.Chart:
            values = [{"x": a, "y": bottom + b} for a, b in points]
            return alt.Chart(alt.Data(values=values)).encode(x=x, y=y)

        return at

    marks, words = [], []
    for i, (draw, w) in enumerate(entries):
        row, column = divmod(i, columns)
        start = column_starts[column]
        marks += draw(placer(row), start, glyph)
        words.append({"x": start + glyph + 6, "y": rows - 1 - row + 0.5, "text": w})
    text = (
        alt.Chart(alt.Data(values=words))
        .mark_text(align="left", baseline="middle", fontSize=11, color=SECONDARY_INK)
        .encode(x=x, y=y, text="text:N")
    )
    return alt.layer(*marks, text, width=width, height=height)


def _target_entries(size: float) -> list[tuple[Glyph, str]]:
    """Return a key's entries for the targets' shapes, drawn at size."""
    return [(_point_glyph(size, shape=s), t) for s, t in zip(TARGET_SHAPES, TARGETS, strict=True)]


def headed(
    title: str,
    legend: alt.LayerChart | alt.FacetChart,
    body: alt.LayerChart | alt.FacetChart,
    subtitle: str | None = None,
) -> alt.VConcatChart:
    """Return body below title, and subtitle if there is one, with legend to
    the title's right. A Vega-Lite title can't share its row with a chart, so
    the title is drawn as text, in the size and weight of a chart's title, and
    the subtitle in the size and color of a chart's subtitle."""
    heading = (
        alt.Chart(alt.Data(values=[{}]))
        .mark_text(align="left", baseline="middle", fontSize=13, fontWeight="bold", color=INK)
        .encode(x=alt.value(0), y=alt.value(9), text=alt.value(title))
        .properties(width=TITLE_CHAR_WIDTH * len(title), height=18)
    )
    if subtitle is not None:
        below = (
            alt.Chart(alt.Data(values=[{}]))
            .mark_text(align="left", baseline="middle", fontSize=11, color=SECONDARY_INK)
            .encode(x=alt.value(0), y=alt.value(27), text=alt.value(subtitle))
        )
        heading = alt.layer(heading, below).properties(height=36)
    return alt.vconcat(alt.hconcat(heading, legend, spacing=40), body)


# A glyph in an inset key: the mark to draw ("point" or "tick") and its
# options, such as filled, shape and size.
InsetGlyph = tuple[str, dict]


def _inset_diameter(g: InsetGlyph) -> float:
    mark, opts = g
    return 16 if mark == "tick" else 2 * math.sqrt(opts.get("size", 60) / math.pi)


def _inset_item_width(g: InsetGlyph, words: str) -> float:
    return max(14, _inset_diameter(g)) + 4 + KEY_SMALL_CHAR_WIDTH * len(words)


def _inset_layout(
    rows: list[tuple[str | None, list[tuple[InsetGlyph, str]]]],
) -> tuple[float, float, list[float], list[float]]:
    """Return an inset key's width and height, in pixels, each row's height,
    and the widths of the columns its untitled rows line up in."""
    pad, gap = 8, 12
    diameter, item_width = _inset_diameter, _inset_item_width
    heights = [max(16, *(diameter(g) + 4 for g, _ in items)) for _, items in rows]
    # The entries of rows without a title line up in columns, each as wide as
    # its widest entry.
    untitled = [items for title, items in rows if title is None]
    columns = max((len(items) for items in untitled), default=0)
    column_widths = [
        max(item_width(*items[i]) for items in untitled if i < len(items)) for i in range(columns)
    ]
    widths = []
    for title, items in rows:
        if title is None:
            widths.append(sum(column_widths[: len(items)]) + gap * (len(items) - 1))
        else:
            widths.append(
                KEY_SMALL_CHAR_WIDTH * len(title)
                + 6
                + sum(item_width(*i) + gap for i in items)
                - gap
            )
    return max(widths) + 2 * pad, sum(heights) + 2 * pad, heights, column_widths


def inset_key(
    rows: list[tuple[str | None, list[tuple[InsetGlyph, str]]]],
    right: float,
    bottom: float,
) -> list[alt.Chart]:
    """Return the marks of a key drawn inside a plot, in a white box with a
    hairline border whose bottom-right corner is at (right, bottom), in
    pixels from the plot's top-left. Each row has an optional title, then
    glyphs, each followed by its words. Everything is placed in pixels, so the
    key doesn't touch the plot's scales."""
    pad, gap, font = 8, 12, 10
    box_w, box_h, heights, column_widths = _inset_layout(rows)
    left, top = right - box_w, bottom - box_h

    def at(x: float, y: float) -> alt.Chart:
        return alt.Chart(alt.Data(values=[{}])).encode(x=alt.value(x), y=alt.value(y))

    box = (
        alt.Chart(alt.Data(values=[{}]))
        .mark_rect(fill=BOX_FILL, stroke=GRID, cornerRadius=2)
        .encode(x=alt.value(left), x2=alt.value(right), y=alt.value(top), y2=alt.value(bottom))
    )
    marks: list[alt.Chart] = [box]
    y = top + pad
    for (title, items), h in zip(rows, heights, strict=True):
        middle = y + h / 2
        x = left + pad
        if title:
            marks.append(
                at(x, middle).mark_text(
                    text=title, align="left", baseline="middle", fontSize=font, color=SECONDARY_INK
                )
            )
            x += KEY_SMALL_CHAR_WIDTH * len(title) + 6
        for i, ((mark, opts), words) in enumerate(items):
            start = x
            w = max(14, _inset_diameter((mark, opts)))
            if mark == "tick":
                marks.append(at(x + w / 2, middle).mark_tick(orient="vertical", size=14, **opts))
            else:
                marks.append(at(x + w / 2, middle).mark_point(**opts))
            marks.append(
                at(x + w + 4, middle).mark_text(
                    text=words, align="left", baseline="middle", fontSize=font, color=SECONDARY_INK
                )
            )
            step = column_widths[i] if title is None else _inset_item_width((mark, opts), words)
            x = start + step + gap
        y += h
    return marks


# --- slowdowns -----------------------------------------------------------------

SLOWDOWNS_WIDTH = 560
# Tall enough that a row's label below its ticks and the next row's label
# above its own don't meet.
SLOWDOWNS_HEIGHT = 300
# The area of the dots for each depth, smallest at the shallowest.
DEPTH_SIZES = (8, 30, 90, 220)


def slowdowns(data: list[dict]) -> alt.LayerChart | alt.FacetChart:
    """Return each family's slowdown against string-concat at every depth on
    every target, one dot each: too few values for a box or a violin, so
    every one is shown. Filled dots are slowdowns in the geometric mean of
    the calls, and hollow ones slowdowns at P99. Ticks mark each row's
    geometric mean of each kind, the summary for ratios, whose answer doesn't
    depend on which strategy is ×1."""
    picked = [r for r in _with_slowdowns(depth_sweep(data).rows) if r["family"] != "string-concat"]
    families = [f for f in FAMILIES if f != "string-concat"]
    depths = sorted({r["depth"] for r in picked})
    means = []
    for f in families:
        mine = [r for r in picked if r["family"] == f]
        g = _geometric_mean([r["slowdown"] for r in mine])
        g99 = _geometric_mean([r["p99_slowdown"] for r in mine])
        means.append(
            {
                "family": f,
                "slowdown": g,
                "p99_slowdown": g99,
                "label": f"×{g:.1f}",
                "p99_label": f"×{g99:.1f}",
            }
        )
    domain = _log_domain([1.0] + [r[k] for r in picked for k in ("slowdown", "p99_slowdown")])
    scale = alt.Scale(type="log", domain=domain, nice=False)
    ticks_at = [t for t in (1, 1.5, 2, 3, 5, 8, 12) if domain[0] <= t <= domain[1]]
    x_axis = alt.Axis(values=ticks_at, format="~g", labelExpr="'×' + datum.label")
    y = alt.Y("family:N", sort=families, title=None, axis=alt.Axis(labelColor=INK))
    # Each dot's area comes from DEPTH_SIZES, drawn as is. A size scale
    # would be a point scale here, which spreads the depths between the first
    # two areas and ignores the rest, so the dots wouldn't match the key.
    area = dict(zip(depths, DEPTH_SIZES, strict=True))
    for r in picked:
        r["dot_size"] = area[r["depth"]]
    size = alt.Size("dot_size:Q", scale=None, legend=None)
    tooltip = [
        "strategy:N",
        "target:N",
        "depth:Q",
        alt.Tooltip("slowdown:Q", format=".2f", title="slowdown in geometric mean"),
        alt.Tooltip("p99_slowdown:Q", format=".2f", title="slowdown at P99"),
    ]
    cells = alt.Chart(values(picked)).encode(
        y=y, color=_family_color(), shape=_target_shape(), size=size, tooltip=tooltip
    )
    filled = cells.mark_point(filled=True, opacity=0.7).encode(
        x=alt.X(
            "slowdown:Q",
            scale=scale,
            axis=x_axis,
            title="time per call as a multiple of string-concat's",
        )
    )
    hollow = cells.mark_point(filled=False, opacity=0.8, strokeWidth=1.5).encode(
        x=alt.X("p99_slowdown:Q", scale=scale)
    )
    summary = alt.Chart(alt.Data(values=means)).encode(y=y)
    at_mean = alt.X("slowdown:Q", scale=scale)
    at_p99 = alt.X("p99_slowdown:Q", scale=scale)
    tick = summary.mark_tick(color=INK, thickness=2, size=22).encode(x=at_mean)
    hollow_tick = summary.mark_tick(
        color=INK, filled=False, thickness=4, size=22, strokeWidth=1.2
    ).encode(x=at_p99)
    # Each row's geometric mean is written above its filled tick, and its
    # geometric mean at P99 below its hollow one, so the two stay apart even
    # where the ticks almost meet.
    labels = summary.mark_text(baseline="bottom", dy=-12, fontSize=9, color=INK).encode(
        x=at_mean, text="label:N"
    )
    p99_labels = summary.mark_text(baseline="top", dy=12, fontSize=9, color=INK).encode(
        x=at_p99, text="p99_label:N"
    )
    one = alt.Chart(alt.Data(values=[{"slowdown": 1.0}])).encode(x=at_mean)
    rule = one.mark_rule(color=RULE_INK, strokeWidth=1)
    # The rule is string-concat's own row, at ×1, so it's labeled with its
    # name, just above the plot.
    rule_label = one.mark_text(baseline="bottom", dy=-4, fontSize=10, color=SECONDARY_INK).encode(
        y=alt.value(0), text=alt.value("string-concat")
    )
    # The key goes inside the plot, in its bottom-right corner, which is empty:
    # the bottom rows' dots end well short of it, and the walk's row is above.
    gray = SECONDARY_INK
    inset = inset_key(
        [
            (None, [(("point", {"filled": True, "size": 60, "color": gray}),
                      "typical slowdown (at geomean)"),
                     (("point", {"filled": False, "size": 60, "color": gray, "strokeWidth": 1.5}),
                      "worst-case slowdown (at P99)")]),
            (None, [(("tick", {"thickness": 2, "color": INK}), "row mean, typical"),
                     (("tick", {"filled": False, "thickness": 4, "strokeWidth": 1.2, "color": INK}),
                      "row mean, P99")]),
            ("depth", [(("point", {"filled": True, "size": a, "color": gray}), str(d))
                       for a, d in zip(DEPTH_SIZES, depths, strict=True)]),
            ("filesystem", [(("point", {"filled": True, "size": 60, "color": gray, "shape": s}), t)
                            for s, t in zip(TARGET_SHAPES, TARGETS, strict=True)]),
        ],
        right=SLOWDOWNS_WIDTH - 6,
        bottom=SLOWDOWNS_HEIGHT - 6,
    )  # fmt: skip
    return alt.layer(
        rule, rule_label, hollow, filled, hollow_tick, tick, labels, p99_labels, *inset
    ).properties(
        width=SLOWDOWNS_WIDTH,
        height=SLOWDOWNS_HEIGHT,
        title=alt.Title(
            "Slowdown against C's string-concat at every depth and on both filesystems",
            subtitle="dots: one depth on one filesystem, against string-concat's same call; "
            "ticks: geometric mean of a row's eight dots",
            anchor="start",
            offset=20,
        ),
    )


# --- quantile dots -------------------------------------------------------------

# How many quantile dots each family has on each target in each cell: each
# stands for an equal share of the calls.
DOTS = 200
DOTS_WIDTH = 560
DOTS_HEIGHT = 230
# The width of the column of slowdowns to the right of each panel, and of
# the column of added times to the right of that.
DOTS_LABEL_WIDTH = 40
DOTS_ADDED_WIDTH = 60


def _added(r: dict) -> str:
    """Return how much longer r's geometric mean is than string-concat's, in
    microseconds, signed with a typographic minus when it is shorter."""
    us = r["added_ns"] / 1000
    return f"{'+' if us >= 0 else '−'}{abs(us):.1f} µs"


def quantile_dots(sweep: Sweep, added: bool = False) -> alt.VConcatChart:
    """Return a quantile dot plot for each family in each of a sweep's cells:
    DOTS dots at evenly spaced quantiles of its calls, so that they crowd
    where calls are common and thin out in the tail, as one dot per call
    would. Each level is a panel, with a row per family. Both targets share a
    row: the first target's dots, as circles, fill its top half, and the
    second's, as squares, its bottom half, so the two compare directly. Each
    half marks its geometric mean with a black tick and gives its slowdown
    against string-concat to the right of the panel, and with added, also how
    many microseconds longer its geometric mean is than string-concat's.
    Every panel shares one log scale for time, so levels compare directly."""
    picked = [
        {**r, "added": _added(r) if added and r["family"] != "string-concat" else ""}
        for r in _with_slowdowns(sweep.rows)
    ]
    # Where each target's half of a row is centered, as a share of the row.
    center = dict(zip(TARGETS, (-0.22, 0.22), strict=True))
    # A fixed vertical jitter for each dot, the same in every row and every
    # drawing, so the figure doesn't change from one drawing to the next.
    jitter = random.Random(0)
    offsets = [jitter.uniform(-0.18, 0.18) for _ in range(DOTS)]
    # One dataset holds the dots and each half row's mean, told apart by kind:
    # a faceted chart's layers must share their data.
    dots = []
    for r in picked:
        for i, offset in enumerate(offsets):
            # Rounded, since thousands of dots go into the spec.
            dots.append(
                {
                    "kind": "dot",
                    "target": r["target"],
                    "level": sweep.level(r),
                    "family": r["family"],
                    "ns": round(quantile(r["hist"], (i + 0.5) / DOTS)),
                    "offset": round(center[r["target"]] + offset, 3),
                }
            )
    means = [
        {
            "kind": "mean",
            "level": sweep.level(r),
            "offset": center[r["target"]],
            **{
                k: r[k]
                for k in ("target", "family", "strategy", "geomean", "slowdown", "label", "added")
            },
        }
        for r in picked
    ]
    # The dots stop at the 99.75th percentile, so the scale fits them alone.
    scale, axis = _log_scale([d["ns"] for d in dots])
    y = alt.Y(
        "family:N",
        sort=list(FAMILIES),
        title=None,
        axis=alt.Axis(labelColor=INK),
        scale=alt.Scale(paddingInner=0.1),
    )
    y_offset = alt.YOffset("offset:Q", scale=alt.Scale(domain=[-0.5, 0.5]), title=None)
    points = (
        alt.Chart()
        .transform_filter(alt.datum.kind == "dot")
        .mark_point(filled=True, size=14, opacity=0.35)
        .encode(
            x=alt.X("ns:Q", scale=scale, axis=axis, title="time per call (ns)"),
            y=y,
            yOffset=y_offset,
            shape=_target_shape(),
            color=_family_color(),
        )
    )
    halves = alt.Chart().transform_filter(alt.datum.kind == "mean").encode(y=y, yOffset=y_offset)
    ticks = halves.mark_tick(color=INK, thickness=2, size=9).encode(
        x=alt.X("geomean:Q", scale=scale),
        tooltip=[
            "strategy:N",
            "target:N",
            "level:N",
            alt.Tooltip("geomean:Q", format=",.0f", title="geometric mean (ns)"),
            alt.Tooltip("slowdown:Q", format=".2f"),
        ],
    )
    # Each column is right-aligned at its own edge, so its figures line up.
    text = halves.mark_text(align="right", baseline="middle", fontSize=10, color=INK)
    labels = [text.encode(x=alt.value(DOTS_WIDTH + DOTS_LABEL_WIDTH), text="label:N")]
    if added:
        right = DOTS_WIDTH + DOTS_LABEL_WIDTH + DOTS_ADDED_WIDTH
        labels.append(text.encode(x=alt.value(right), text="added:N"))
    key = key_row(
        [
            (_point_glyph(40, shape=TARGET_SHAPES[0]), f"{TARGETS[0]}, top half of each row"),
            (_point_glyph(40, shape=TARGET_SHAPES[1]), f"{TARGETS[1]}, bottom half"),
            (_tick_glyph, "geometric mean"),
        ]
    )
    panels = (
        alt.layer(points, ticks, *labels, data=alt.Data(values=dots + means))
        .properties(width=DOTS_WIDTH, height=DOTS_HEIGHT)
        .facet(
            row=alt.Row(
                "level:N",
                sort=sweep.levels,
                title=sweep.measure,
                header=alt.Header(
                    labelColor=INK, labelAngle=-90, labelAlign="center", labelExpr=LINE_BREAKS
                ),
            )
        )
    )
    return alt.vconcat(key, panels).properties(
        title=alt.Title(
            f"Time per call at each {sweep.name} ({sweep.fixed})",
            subtitle="every dot is 0.5% of one filesystem's calls; at right: each half row's "
            + (
                "slowdown against string-concat and the time it adds to string-concat's"
                if added
                else "slowdown against string-concat"
            )
            + "; openat2 and openat2-walk coincide",
            offset=12,
        )
    )


def depth_dots(data: list[dict]) -> alt.VConcatChart:
    return quantile_dots(depth_sweep(data))


def working_set_dots(data: list[dict]) -> alt.VConcatChart:
    """Return the working-set sweep's quantile dots, with the time each
    family adds to string-concat beside its slowdown: string-concat itself
    slows as the working set grows, so slowdowns shrink while the time a
    family adds stays about the same."""
    return quantile_dots(working_set_sweep(data), added=True)


# --- scaling -------------------------------------------------------------------

# The statistics a scaling figure draws for each strategy, with the dashes of
# the line that joins each one across levels. The figures leave out the
# geometric mean, since it falls on P50 throughout.
SCALING_STATS = {"p50": [1, 0], "p99": [4, 3], "max": [1, 3]}
SCALING_WIDTH = 200
SCALING_HEIGHT = 170


def scaling(sweep: Sweep) -> alt.VConcatChart:
    """Return a panel for each family showing how its time per call changes
    across a sweep's levels: its P50, P99 and slowest call at each level, on
    each target, with each statistic joined across levels. P50 is filled and
    the others hollow. The two targets sit a few pixels apart within each
    level. Every panel shares one log scale for time, so families compare
    directly."""
    points = [
        {
            "family": r["family"],
            "target": r["target"],
            "level": sweep.level(r),
            "stat": stat,
            "ns": r[stat],
        }
        for r in sweep.rows
        for stat in SCALING_STATS
    ]
    scale, axis = _log_scale([p["ns"] for p in points])
    x = alt.X(
        "level:N",
        sort=sweep.levels,
        title=sweep.measure,
        # Each level's band is a quarter of the space a level gets, so the two
        # targets, which split the band between them, sit a few pixels apart.
        scale=alt.Scale(paddingInner=0.75, paddingOuter=0.375),
        axis=alt.Axis(labelAngle=0, labelExpr=LINE_BREAKS, labelColor=INK),
    )
    base = alt.Chart().encode(
        x=x,
        xOffset=alt.XOffset("target:N", sort=TARGETS),
        y=alt.Y("ns:Q", scale=scale, axis=axis, title="time per call (ns)"),
        color=_family_color(),
    )
    layers = []
    for stat, dash in SCALING_STATS.items():
        one = base.transform_filter(alt.datum.stat == stat)
        filled = stat == "p50"
        layers.append(
            one.mark_line(strokeWidth=2 if filled else 1, strokeDash=dash).encode(detail="target:N")
        )
        layers.append(
            one.mark_point(filled=filled, size=40, strokeWidth=1.5, opacity=1).encode(
                shape=_target_shape(),
                tooltip=[
                    "family:N",
                    "target:N",
                    "level:N",
                    "stat:N",
                    alt.Tooltip("ns:Q", format=",.0f"),
                ],
            )
        )
    panels = (
        alt.layer(*layers, data=alt.Data(values=points))
        .properties(width=SCALING_WIDTH, height=SCALING_HEIGHT)
        .facet(
            facet=alt.Facet(
                "family:N",
                sort=list(FAMILIES),
                title=None,
                header=alt.Header(labelColor=INK, labelFontSize=11),
            ),
            columns=3,
        )
    )
    key = key_row(
        [
            (_line_glyph(2, SCALING_STATS["p50"], _point_glyph(40)), "P50"),
            (_line_glyph(1, SCALING_STATS["p99"], _point_glyph(40, filled=False)), "P99"),
            (
                _line_glyph(1, SCALING_STATS["max"], _point_glyph(40, filled=False)),
                "slowest call (PMAX)",
            ),
            *_target_entries(40),
        ],
        columns=3,
    )
    return headed(f"Time per call against {sweep.name} ({sweep.fixed})", key, panels)


def depth_scaling(data: list[dict]) -> alt.VConcatChart:
    return scaling(depth_sweep(data))


def working_set_scaling(data: list[dict]) -> alt.VConcatChart:
    return scaling(working_set_sweep(data))


# --- past PATH_MAX -------------------------------------------------------------

PATH_MAX_WIDTH = 560
# The height of each family's row.
PATH_MAX_ROW = 44


def past_path_max(data: list[dict]) -> alt.VConcatChart:
    """Return the times past PATH_MAX, one row per family: first those that
    open the file, then, on a pale red band, those that fail with
    ENAMETOOLONG, whose times are times to fail. Within each group, families
    come in the order every figure gives them. Both targets share a row,
    the first above the second, each in its own shape, with a filled mark at
    P50, a line to P99, and a hollow mark at the slowest call."""
    picked = [r for r in data if r["names"] is not None and r["semantics"] == "beneath"]
    order = list(FAMILIES)
    picked.sort(key=lambda r: (r["outcome"] != "opens the file", order.index(r["family"])))
    times = [r[k] for r in picked for k in ("p50", "p99", "max")]
    scale, axis = _log_scale(times)
    lo, hi = _log_domain(times)
    families = _shown(picked)
    # No padding between rows, so the failing rows' backgrounds join into one
    # band.
    y = alt.Y(
        "family:N",
        sort=families,
        scale=alt.Scale(paddingInner=0),
        title=None,
        axis=alt.Axis(labelColor=INK),
    )
    x = alt.X("p50:Q", scale=scale, axis=axis, title="time per call (ns)")
    base = alt.Chart().encode(y=y)
    band = (
        base.transform_filter(alt.datum.outcome == "fails")
        .mark_rect(color=FAIL_BACKGROUND)
        .encode(x=alt.datum(lo), x2=alt.datum(hi))
    )
    # The band's label goes in its bottom-right corner, on the bottom row, so
    # the color isn't the only thing that says these calls fail. The label
    # assumes that row's marks end well short of the right edge, as those of
    # openat2, which fails fastest, do.
    bottom_row = families[-1]
    label = (
        base.transform_filter(alt.datum.family == bottom_row)
        .transform_aggregate(rows="count()", groupby=["family"])
        .mark_text(
            align="right",
            baseline="bottom",
            dx=-4,
            dy=PATH_MAX_ROW / 2 - 2,
            fontSize=10,
            fontWeight="bold",
        )
        .encode(x=alt.datum(hi), text=alt.value("ENAMETOOLONG"), color=alt.value(ERROR_INK))
    )
    # The targets sit a little above and below the middle of each row.
    marks = base.encode(
        yOffset=alt.YOffset("target:N", sort=TARGETS, scale=alt.Scale(paddingOuter=1)),
        color=_family_color(),
    )
    whisker = marks.mark_rule(strokeWidth=1).encode(x=x, x2="p99:Q")
    p50 = marks.mark_point(filled=True, size=60, opacity=1).encode(
        x=x,
        shape=_target_shape(),
        tooltip=["strategy:N", "target:N", "outcome:N", "p50:Q", "p99:Q", "max:Q"],
    )
    slowest = marks.mark_point(filled=False, size=50, strokeWidth=1.5, opacity=1).encode(
        x=alt.X("max:Q", scale=scale), shape=_target_shape()
    )
    chart = alt.layer(band, label, whisker, p50, slowest, data=values(picked)).properties(
        width=PATH_MAX_WIDTH, height=PATH_MAX_ROW * len(families)
    )
    key = key_row(
        [
            (_point_glyph(60), "P50"),
            (_line_glyph(1), "P50 to P99"),
            (_point_glyph(50, filled=False), "slowest call (PMAX)"),
            *_target_entries(60),
        ],
        columns=3,
    )
    return headed(
        "Performance past PATH_MAX (paths of 5,024 bytes)",
        key,
        chart,
        subtitle="C strategies only. Walks are expensive but correct.",
    )


# --- in-root-vs-beneath --------------------------------------------------------

IN_ROOT_SIZE = 420


def in_root(data: list[dict]) -> alt.LayerChart | alt.FacetChart:
    """Return a quantile-quantile plot of each -in-root strategy against its
    -beneath twin, in every cell and on every target: for each percentile
    from the 1st to the 99th, the -beneath strategy's time at that percentile
    against the -in-root strategy's. Two strategies' buckets can't be paired
    call by call, but their quantiles can. Points on the diagonal mean the two
    distributions match, tails included, not just their medians."""
    by_key = {(r["target"], r["cell"], r["family"], r["semantics"]): r for r in data}
    points = []
    for (t, c, f, s), r in by_key.items():
        twin = by_key.get((t, c, f, "in-root"))
        if s != "beneath" or twin is None:
            continue
        for pct in range(1, 100):
            points.append(
                {
                    "target": t,
                    "cell": c,
                    "family": f,
                    "percentile": pct,
                    "beneath": round(quantile(r["hist"], pct / 100)),
                    "in_root": round(quantile(twin["hist"], pct / 100)),
                }
            )
    scale, axis = _log_scale([p[k] for p in points for k in ("beneath", "in_root")])
    base = alt.Chart(alt.Data(values=points))
    # Both legends go in the top-left corner, which is empty because the
    # points lie along the diagonal.
    corner = {"orient": "top-left", "offset": 12}
    dots = base.mark_point(filled=True, size=16, opacity=0.35).encode(
        x=alt.X("beneath:Q", scale=scale, axis=axis, title="-beneath time per call (ns)"),
        y=alt.Y("in_root:Q", scale=scale, axis=axis, title="-in-root time per call (ns)"),
        color=_family_color(_boxed_legend(values=_shown(points), **corner)),
        shape=_target_shape(
            _boxed_legend(symbolFillColor=SECONDARY_INK, symbolStrokeColor=SECONDARY_INK, **corner)
        ),
        tooltip=["family:N", "target:N", "cell:N", "percentile:Q", "beneath:Q", "in_root:Q"],
    )
    # The diagonal, drawn through each point's x at y = x.
    diagonal = base.mark_line(color=SECONDARY_INK, strokeWidth=1).encode(
        x=alt.X("beneath:Q", scale=scale), y=alt.Y("beneath:Q", scale=scale)
    )
    return alt.layer(diagonal, dots).properties(
        width=IN_ROOT_SIZE,
        height=IN_ROOT_SIZE,
        title=alt.Title(
            "C -in-root and -beneath strategies behave the same, quantile by quantile",
            subtitle="one dot per percentile, 1st to 99th, in every cell, on both filesystems",
        ),
    )


# --- CDF -----------------------------------------------------------------------

# The cell the CDF shows: the baseline, depth 16 at half the L3.
BASELINE = {"depth": 16, "working_set": "half-L3", "names": None}
CDF_WIDTH = 620
CDF_HEIGHT = 400
# Where the CDF's keys go: CDF_KEY_X and CDF_KEY_Y pixels from the plot's left
# and top edges, with CDF_KEY_ROW pixels for each family in the first.
CDF_KEY_X = 6
CDF_KEY_Y = 16
CDF_KEY_ROW = 13


def cdf(data: list[dict]) -> alt.LayerChart | alt.FacetChart:
    """Return, for each family in the baseline cell, the share of calls that
    took each time or less, on both targets in one plot: a solid line for the
    first target and a dashed one for the second. Each bucket's top edge gets
    the share of calls up to and including that bucket, joined by straight
    lines: the calls in a bucket are taken to be spread evenly across it, as
    the quantiles do."""
    picked = [
        r for r in data
        if all(r[k] == v for k, v in BASELINE.items()) and r["semantics"] == "beneath"
    ]  # fmt: skip
    points = []
    for r in picked:
        total = sum(count for _, count in r["hist"])
        seen = 0
        common = {"family": r["family"], "target": r["target"], "strategy": r["strategy"]}
        points.append({**common, "ns": r["hist"][0][0], "share": 0.0})
        for lower, count in r["hist"]:
            seen += count
            points.append({**common, "ns": lower + bucket_width(lower), "share": seen / total})
    scale, axis = _log_scale([p["ns"] for p in points])
    right_edge = _log_domain([p["ns"] for p in points])[1]
    families = _shown(picked)
    # The keys go in the top-left corner, which is empty: above about 80%,
    # every curve is already well to the right. They sit below the 100% line,
    # the families' colors first and the targets' dashes under them.
    families_key = _boxed_legend(
        orient="none", legendX=CDF_KEY_X, legendY=CDF_KEY_Y, values=families
    )
    targets_key = _boxed_legend(
        orient="none",
        legendX=CDF_KEY_X,
        legendY=CDF_KEY_Y + CDF_KEY_ROW * len(families) + 16,
        symbolStrokeColor=SECONDARY_INK,
    )
    lines = (
        alt.Chart()
        .mark_line(strokeWidth=2)
        .encode(
            x=alt.X("ns:Q", scale=scale, axis=axis, title="time per call (ns)"),
            y=alt.Y(
                "share:Q",
                scale=alt.Scale(domain=[0, 1]),
                axis=alt.Axis(format="%", values=[0, 0.25, 0.5, 0.75, 1]),
                title="calls taking this long or less",
            ),
            color=_family_color(families_key),
            strokeDash=alt.StrokeDash(
                "target:N",
                scale=alt.Scale(domain=TARGETS, range=[[1, 0], [5, 3]]),
                legend=targets_key,
            ),
            detail="strategy:N",
            tooltip=["strategy:N", "target:N", "ns:Q", alt.Tooltip("share:Q", format=".1%")],
        )
    )
    # Faint rules at the median and P99 tie the curves to the other figures.
    # Each rule is labeled at its right end, rather than on the axis, where a
    # label at 99% would sit on top of the one at 100%. The chart's data would
    # draw a rule and a label for every one of its rows, so each is drawn from
    # those rows counted into one.
    rules = []
    once = alt.Chart().transform_aggregate(rows="count()")
    for share, name in ((0.5, "P50"), (0.99, "P99")):
        rules.append(once.mark_rule(color=RULE_INK, strokeWidth=1).encode(y=alt.datum(share)))
        rules.append(
            once.mark_text(align="right", baseline="bottom", dx=-2, dy=-2, fontSize=10).encode(
                x=alt.datum(right_edge),
                y=alt.datum(share),
                text=alt.datum(name),
                color=alt.value(SECONDARY_INK),
            )
        )
    return alt.layer(*rules, lines, data=alt.Data(values=points)).properties(
        width=CDF_WIDTH,
        height=CDF_HEIGHT,
        title=alt.Title(
            "Share of calls taking each time or less (depth 16, working set half the L3)",
            subtitle="openat2 and openat2-walk coincide",
            anchor="start",
        ),
    )


# --- system calls ------------------------------------------------------------

CALLS_WIDTH = 480
CALLS_HEIGHT = 360
# The one target the figure shows: on ext4 the times have the same shape, and
# only realpath's counts differ, by the depth of the root's own path.
CALLS_TARGET = "tmpfs"
# How far apart, in pixels, the strategies that make the same calls at every
# depth are drawn, so their points don't hide one another.
CALLS_NUDGE = 5
# How far right of the plot the mechanisms' key sits, in pixels.
CALLS_KEY_OFFSET = 16
# Each driver's shape, in the order the session lists the drivers.
DRIVER_SHAPES = ["circle", "square", "triangle-up", "diamond", "cross", "triangle-down"]
# The area of the points for each depth. The smallest is large enough for its
# shape to be seen.
CALLS_DEPTH_SIZES = (30, 60, 120, 220)
# Points closer than this, in pixels, share one label.
CALLS_LABEL_GAP = 14


def count_rows(records: list[dict], driver: str) -> dict[tuple[str, int, str], dict]:
    """Return driver's counts in a session of harness.syscalls's depth sweep,
    leaving out its level past PATH_MAX, by target, depth and strategy: the
    system calls per call, in all and by name."""
    header = records[0]
    cells = [c for c in header["sweeps"]["depth"] if c["names"] is None]
    out = {}
    for r in records:
        if r["kind"] != "count" or r["driver"] != driver:
            continue
        if r["cell"] not in cells or r["failure"]:
            continue
        n = r["requests"]
        by_name = sorted(r["syscalls"].items(), key=lambda kv: (-kv[1]["calls"], kv[0]))
        out[r["target"], r["cell"]["depth"], r["strategy"]] = {
            "per_call": sum(v["calls"] for _, v in by_name) / n,
            "calls": ", ".join(f"{name} {v['calls'] / n:g}" for name, v in by_name),
        }
    return out


# A box in pixels from a plot's top-left: left, top, right, bottom.
Box = tuple[float, float, float, float]
# How tall a 10-point label is, in pixels.
CALLS_LABEL_HEIGHT = 12


def _segment_hits_box(p: tuple[float, float], q: tuple[float, float], box: Box) -> bool:
    """Return whether the segment from p to q passes through box, by clipping
    it to the box's four sides in turn (the Liang-Barsky method)."""
    left, top, right, bottom = box
    dx, dy = q[0] - p[0], q[1] - p[1]
    lo, hi = 0.0, 1.0
    for edge_p, edge_q in (
        (-dx, p[0] - left),
        (dx, right - p[0]),
        (-dy, p[1] - top),
        (dy, bottom - p[1]),
    ):
        if edge_p == 0:
            if edge_q < 0:
                return False
            continue
        t = edge_q / edge_p
        if edge_p < 0:
            lo = max(lo, t)
        else:
            hi = min(hi, t)
        if lo > hi:
            return False
    return True


def _boxes_overlap(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _calls_labels(
    picked: list[dict],
    x_domain: list[float],
    y_domain: list[float],
    segments: list[tuple[tuple[float, float], tuple[float, float]]],
    obstacles: list[Box],
) -> list[dict]:
    """Return the labels for time_against_calls: where a language has more
    than one strategy of a mechanism, each is named at its deepest point.
    Points closer than CALLS_LABEL_GAP pixels share one label, since one hides
    the other.

    Each label tries eight places around its point: right, left, above,
    below, then the four corners. It stays inside the plot, off obstacles
    (the boxes of the plot's key and its other text) and off labels already
    placed. Among the places that do, it takes the one that covers the fewest
    points, then crosses the fewest lines. segments are extra lines to avoid,
    in pixels, beside the strategies' own."""
    x_decades = math.log10(x_domain[1] / x_domain[0])
    y_decades = math.log10(y_domain[1] / y_domain[0])

    def pixels(r: dict) -> tuple[float, float]:
        return (
            math.log10(r["x"] / x_domain[0]) / x_decades * CALLS_WIDTH,
            CALLS_HEIGHT - math.log10(r["ns"] / y_domain[0]) / y_decades * CALLS_HEIGHT,
        )

    def radius(r: dict) -> float:
        return math.sqrt(r["dot_size"] / math.pi)

    by_line: dict[str, list[dict]] = defaultdict(list)
    for r in picked:
        by_line[r["line"]].append(r)
    lines = [sorted(rs, key=lambda r: r["depth"]) for rs in by_line.values()]
    segments = segments + [
        (pixels(a), pixels(b)) for rs in lines for a, b in itertools.pairwise(rs)
    ]
    dots = []
    for r in picked:
        (px, py), d = pixels(r), radius(r)
        dots.append((px - d, py - d, px + d, py + d))

    deepest = {rs[0]["line"]: rs[-1] for rs in lines}
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in deepest.values():
        groups[r["driver"], r["mechanism"]].append(r)
    clusters: list[list[dict]] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        mine: list[list[dict]] = []
        for r in group:
            near = next(
                (c for c in mine if math.dist(pixels(c[0]), pixels(r)) < CALLS_LABEL_GAP), None
            )
            if near is None:
                mine.append([r])
            else:
                near.append(r)
        clusters += mine

    placed: list[Box] = []
    labels = []
    for c in sorted(clusters, key=lambda c: pixels(c[0])[1]):
        anchor = max(c, key=lambda r: r["x"])
        (px, py), gap = pixels(anchor), radius(anchor) + 4
        text = ", ".join(r["strategy"] for r in c)
        w, h = KEY_SMALL_CHAR_WIDTH * len(text), CALLS_LABEL_HEIGHT
        # Each place is the label's left edge and its middle.
        diagonal = gap * 0.7
        places = [
            (px + gap, py),
            (px - gap - w, py),
            (px - w / 2, py - gap - h / 2),
            (px - w / 2, py + gap + h / 2),
            (px + diagonal, py - diagonal - h / 2),
            (px + diagonal, py + diagonal + h / 2),
            (px - diagonal - w, py - diagonal - h / 2),
            (px - diagonal - w, py + diagonal + h / 2),
        ]

        def cost(i: int, places: list[tuple[float, float]] = places, w: float = w) -> float:
            lx, ly = places[i]
            box = (lx, ly - CALLS_LABEL_HEIGHT / 2, lx + w, ly + CALLS_LABEL_HEIGHT / 2)
            inside = (
                box[0] >= 0 and box[1] >= 0 and box[2] <= CALLS_WIDTH and box[3] <= CALLS_HEIGHT
            )
            return (
                (0 if inside else 1000)
                + 100 * sum(_boxes_overlap(box, b) for b in placed + obstacles)
                + 10 * sum(_segment_hits_box(p, q, box) for p, q in segments)
                + 50 * sum(_boxes_overlap(box, d) for d in dots)
                + i  # earlier places win ties
            )

        lx, ly = places[min(range(len(places)), key=cost)]
        placed.append((lx, ly - h / 2, lx + w, ly + h / 2))
        labels.append(
            {
                "x": x_domain[0] * 10 ** (lx / CALLS_WIDTH * x_decades),
                "ns": y_domain[0] * 10 ** ((CALLS_HEIGHT - ly) / CALLS_HEIGHT * y_decades),
                "text": text,
            }
        )
    return labels


def time_against_calls(records: list[dict], counts: list[dict]) -> alt.LayerChart | alt.FacetChart:
    """Return every driver's strategies' median time per call against the
    system calls they make per call, at each depth of the depth sweep, joined
    from shallowest to deepest. Color gives the mechanism and shape the
    language. Strategies that make the same calls at every depth are drawn a
    few pixels apart. Where a language has more than one strategy of a
    mechanism, each is labeled at its deepest point.

    A dashed line marks a fixed cost per system call, fitted to C's walk, so a
    strategy whose time grows only with its calls runs along it. A -in-root strategy is
    left out where the driver has its -beneath twin, which costs the same, and
    openat2-walk is left out, since below PATH_MAX it runs the same code as
    openat2."""
    header = records[0]
    drivers = [d["name"] for d in header["drivers"]]
    picked = []
    for d in header["drivers"]:
        counted = count_rows(counts, d["name"])
        for r in depth_sweep(rows(records, d["name"])).rows:
            key = (r["target"], r["depth"], r["strategy"])
            mechanism = d["mechanisms"][r["strategy"]]
            if r["target"] != CALLS_TARGET or mechanism == "openat2-walk" or key not in counted:
                continue
            picked.append(
                {
                    "driver": d["name"],
                    "strategy": r["strategy"],
                    "line": f"{d['name']}/{r['strategy']}",
                    "mechanism": mechanism,
                    "depth": r["depth"],
                    "ns": r["p50"],
                    **counted[key],
                }
            )
    lines_shown = list(dict.fromkeys(r["line"] for r in picked))
    mechanisms = [m for m in MECHANISMS if any(r["mechanism"] == m for r in picked)]
    depths = sorted({r["depth"] for r in picked})

    def series(line: str) -> tuple:
        return tuple(sorted((r["depth"], r["per_call"]) for r in picked if r["line"] == line))

    # Strategies whose counts match at every depth share an x position, so
    # they are spread around it.
    alike: dict[tuple, list[str]] = defaultdict(list)
    for line in lines_shown:
        alike[series(line)].append(line)
    nudge = {}
    for group in alike.values():
        for i, line in enumerate(group):
            nudge[line] = (i - (len(group) - 1) / 2) * CALLS_NUDGE
    x_domain = _log_domain([r["per_call"] for r in picked])
    # On a log axis, moving a point a fixed number of pixels multiplies its
    # value by a fixed factor. Each point is drawn at x, its count times its
    # strategy's factor; the tooltip gives the count itself.
    decades_per_pixel = math.log10(x_domain[1] / x_domain[0]) / CALLS_WIDTH
    area = dict(zip(depths, CALLS_DEPTH_SIZES, strict=True))
    for r in picked:
        r["x"] = r["per_call"] * 10 ** (nudge[r["line"]] * decades_per_pixel)
        r["dot_size"] = area[r["depth"]]

    # C's walk's cost per system call: the geometric mean over depths of its
    # time over its calls, which is the least-squares fit of time = c calls on
    # log axes.
    walk = [r for r in picked if r["driver"] == "c" and r["mechanism"] == "walk"]
    per_syscall = _geometric_mean([r["ns"] / r["per_call"] for r in walk]) if walk else None

    y_scale, y_axis = _log_scale([r["ns"] for r in picked])
    y_domain = y_scale.domain
    assert isinstance(y_domain, list)

    def pixels(x: float, ns: float) -> tuple[float, float]:
        return (
            math.log10(x / x_domain[0]) / math.log10(x_domain[1] / x_domain[0]) * CALLS_WIDTH,
            CALLS_HEIGHT
            - math.log10(ns / y_domain[0]) / math.log10(y_domain[1] / y_domain[0]) * CALLS_HEIGHT,
        )

    key_rows: list[tuple[str | None, list[tuple[InsetGlyph, str]]]] = [
        ("depth", [(("point", {"filled": True, "size": a, "color": SECONDARY_INK}), str(d))
                   for d, a in area.items()]),
    ]  # fmt: skip
    key_w, key_h, _, _ = _inset_layout(key_rows)
    obstacles: list[Box] = [
        (CALLS_WIDTH - 6 - key_w, CALLS_HEIGHT - 6 - key_h, CALLS_WIDTH - 6, CALLS_HEIGHT - 6)
    ]
    segments = []
    # The reference line's ends and where its label goes, in calls.
    walk_line: tuple[float, float, float, str] | None = None
    if per_syscall is not None:
        # The line runs across the part of the plot where it stays inside the
        # time axis. Its label sits below it, just after its lower end, where
        # the plot is empty.
        lo = max(x_domain[0], y_domain[0] / per_syscall)
        hi = min(x_domain[1], y_domain[1] / per_syscall)
        walk_text = f"C's walk: {per_syscall:.0f} ns per system call"
        walk_at = 2 * lo
        segments.append((pixels(lo, lo * per_syscall), pixels(hi, hi * per_syscall)))
        wx, wy = pixels(walk_at, walk_at * per_syscall)
        obstacles.append(
            (wx + 8, wy, wx + 8 + KEY_SMALL_CHAR_WIDTH * len(walk_text), wy + CALLS_LABEL_HEIGHT)
        )
        walk_line = (lo, hi, walk_at, walk_text)
    labels = _calls_labels(picked, x_domain, y_domain, segments, obstacles)
    x = alt.X(
        "x:Q",
        scale=alt.Scale(type="log", domain=x_domain, nice=False),
        axis=alt.Axis(values=_log_ticks(x_domain), format="~g"),
        title="system calls per call (counted with strace)",
    )
    y = alt.Y("ns:Q", scale=y_scale, axis=y_axis, title="median time per call (ns)")
    color = alt.Color(
        "mechanism:N",
        scale=alt.Scale(domain=list(MECHANISMS), range=list(MECHANISMS.values())),
        legend=alt.Legend(title="mechanism", values=mechanisms, offset=CALLS_KEY_OFFSET),
    )
    shape = alt.Shape(
        "driver:N",
        scale=alt.Scale(domain=drivers, range=DRIVER_SHAPES[: len(drivers)]),
        legend=alt.Legend(title="language", offset=CALLS_KEY_OFFSET),
    )
    base = alt.Chart(alt.Data(values=picked)).encode(x=x, y=y, color=color)
    lines = base.mark_line(strokeWidth=1.5).encode(detail="line:N", order="depth:Q")
    points = base.mark_point(filled=True, opacity=1).encode(
        shape=shape,
        size=alt.Size("dot_size:Q", scale=None, legend=None),
        tooltip=[
            "driver:N",
            "strategy:N",
            "mechanism:N",
            "depth:Q",
            alt.Tooltip("per_call:Q", format="g", title="system calls per call"),
            "calls:N",
            alt.Tooltip("ns:Q", format=",.0f", title="median (ns)"),
        ],
    )
    layers: list[alt.Chart] = []
    if per_syscall is not None and walk_line is not None:
        lo, hi, walk_at, walk_text = walk_line
        reference = alt.Chart(
            alt.Data(values=[{"x": c, "ns": c * per_syscall} for c in (lo, hi)])
        ).encode(x=x, y=y)
        layers.append(reference.mark_line(color=RULE_INK, strokeWidth=1, strokeDash=[4, 3]))
        layers.append(
            alt.Chart(alt.Data(values=[{"x": walk_at, "ns": walk_at * per_syscall}]))
            .mark_text(align="left", baseline="top", dx=8, fontSize=10,
                       color=SECONDARY_INK, text=walk_text)
            .encode(x=x, y=y)
        )  # fmt: skip
    # Each label's x and ns are its left edge and its middle. A white outline
    # under each label's text keeps lines that pass behind it from cutting
    # through its letters.
    label_at = alt.Chart(alt.Data(values=labels)).encode(x=x, y=y, text="text:N")
    texts = alt.layer(
        label_at.mark_text(
            align="left",
            baseline="middle",
            fontSize=10,
            stroke=BOX_FILL,
            strokeWidth=3,
            strokeJoin="round",
        ),
        label_at.mark_text(align="left", baseline="middle", fontSize=10, color=SECONDARY_INK),
    )
    inset = inset_key(key_rows, right=CALLS_WIDTH - 6, bottom=CALLS_HEIGHT - 6)
    subtitle = [
        f"one point per depth, {CALLS_TARGET}, working set half the L3;"
        " strategies that make the same calls are drawn a few pixels apart",
        "-in-root and openat2-walk are left out: below PATH_MAX they cost the same as -beneath and openat2",
    ]
    return alt.layer(*layers, lines, points, texts, *inset).properties(
        width=CALLS_WIDTH,
        height=CALLS_HEIGHT,
        title=alt.Title(
            "Median time against system calls per call", subtitle=subtitle, anchor="start"
        ),
    )


def entry(header: dict, driver: str) -> dict | None:
    """Return driver's entry in the header of a session of harness.bench or
    harness.syscalls, or None if the session didn't run it."""
    return next((d for d in header["drivers"] if d["name"] == driver), None)


def find_counts(session: Path, header: dict) -> Path | None:
    """Return the finished file of counts that best fits the bench session in
    session, whose header is header, or None. The counts must be from the
    session's driver binaries. Of those, it prefers the counts harness.session
    made alongside the session, which share its timestamp; then the newest
    counts from the session's seed, which counted the same requests; then the
    newest of any."""
    stamp = session.name.removeprefix("bench-")
    fitting = []
    for f in sorted(
        (f for d in COUNTS_DIRS for f in d.glob("syscalls-*.jsonl")),
        key=lambda f: f.name,
        reverse=True,
    ):
        lines = f.read_text().splitlines()
        if not lines or json.loads(lines[-1])["kind"] != "end":
            continue
        counted = json.loads(lines[0])
        if all(same_binary(counted, d) for d in header["drivers"]):
            fitting.append((f, counted))
    for fits in (
        lambda f, _: f.name == f"syscalls-{stamp}",
        lambda _, c: c["options"]["seed"] == header["options"]["seed"],
        lambda _, __: True,
    ):
        for f, counted in fitting:
            if fits(f, counted):
                return f
    return None


def same_binary(header: dict, driver: dict) -> bool:
    """Return whether the session with header ran the same binary as driver,
    an entry in another session's header."""
    counted = entry(header, driver["name"])
    return counted is not None and counted["sha256"] == driver["sha256"]


def find_correctness(header: dict) -> str:
    """Return where the correctness results the session used are: the copy
    in results/sessions with the same name and contents, if there is one,
    else the path the session recorded, saying if it no longer has the
    same contents. The session's own record names the file it read, which
    is usually in results/raw."""
    check = header["correctness"]
    if check is None:
        return "none (no cell names a fixture)"
    recorded = Path(check["file"])

    def same(path: Path) -> bool:
        return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == check["sha256"]

    copy = SESSIONS / recorded.name
    if same(copy):
        return str(copy)
    if same(recorded):
        return str(recorded)
    return f"{recorded} (missing, or changed since the session read it)"


# --- each language against its own join --------------------------------------

RATIOS_PANEL_WIDTH = 170
RATIOS_HEIGHT = 300
# The room to the right of each panel for its lines' labels, in pixels.
RATIOS_LABEL_ROOM = 96
# Room between rows of panels, for the lower row's titles.
RATIOS_ROW_GAP = 30
# Labels closer than this, in pixels, are moved apart.
RATIOS_LABEL_GAP = 11
RATIOS_POINT_SIZE = 28


def ratio_rows(
    records: list[dict],
    sweep_of: Callable[[list[dict]], Sweep],
    intervals: dict[bootstrap.Key, dict],
) -> list[dict]:
    """Return a row for each strategy of each driver with a baseline, on each
    target at each level of the sweep that sweep_of picks: its ratio to its
    baseline on the same target in the same cell, and the 95% interval
    around it, both from intervals, the bootstrap's rows by key. A -in-root
    strategy is left out, as sweep_of leaves it out, and so is openat2-walk,
    which below PATH_MAX runs the same code as openat2. A strategy the
    bootstrap has no row for, because it fails the cell's fixture or some
    session lacks it, is left out too."""
    out = []
    for d in records[0]["drivers"]:
        baseline = BASELINES.get(d["name"])
        if baseline is None:
            continue
        sweep = sweep_of(rows(records, d["name"]))
        for r in sweep.rows:
            mechanism = d["mechanisms"][r["strategy"]]
            found = intervals.get((d["name"], r["target"], r["cell"], r["strategy"]))
            if r["strategy"] == baseline or mechanism == "openat2-walk" or found is None:
                continue
            out.append(
                {
                    "driver": d["name"],
                    "baseline": baseline,
                    "strategy": r["strategy"],
                    "mechanism": mechanism,
                    "target": r["target"],
                    "level": sweep.level(r),
                    "levels": sweep.levels,
                    "measure": sweep.measure,
                    "name": sweep.name,
                    "fixed": sweep.fixed,
                    "outcome": r["outcome"],
                    "ratio": found["ratio"],
                    "low": found["low"],
                    "high": found["high"],
                }
            )
    return out


def _ratio_labels(lines: dict[str, float], domain: list[float]) -> list[dict]:
    """Return a label for each line, given its ratio at the sweep's last
    level: at that height, unless it would overlap the label above it, in
    which case it moves down."""

    def py(v: float) -> float:
        return RATIOS_HEIGHT * (1 - math.log(v / domain[0]) / math.log(domain[1] / domain[0]))

    labels = sorted(({"text": s, "py": py(v)} for s, v in lines.items()), key=lambda t: t["py"])
    for above, t in itertools.pairwise(labels):
        t["py"] = max(t["py"], above["py"] + RATIOS_LABEL_GAP)
    return labels


def language_ratios(
    records: list[dict],
    sweep_of: Callable[[list[dict]], Sweep],
    intervals: dict[bootstrap.Key, dict],
    sessions: int,
) -> alt.VConcatChart:
    """Return a panel for each language: each of its strategies' time per
    call, as a multiple of its own baseline's, at each level of a sweep,
    over sessions sessions, with intervals giving each ratio. A point marks
    each target's ratio, and a line joins the geometric mean of the two
    targets' ratios at each level; the targets' ratios differ by a few
    percent at most. Color gives the mechanism, as in the syscalls figure.
    Every panel shares one log scale, so panels compare directly. Each
    ratio's 95% confidence interval is too short to see on this scale, at a
    few pixels or less, so it shows only in the point's tooltip. A strategy
    without a ratio at every level, because it fails some level's fixture, is
    left out, and the subtitle names it."""
    picked = ratio_rows(records, sweep_of, intervals)
    levels, measure, name, fixed = (picked[0][k] for k in ("levels", "measure", "name", "fixed"))
    at = _group(picked, ("driver", "strategy"))
    partial_strategies = [
        f"{d}/{s}" for (d, s), rs in at.items() if {r["level"] for r in rs} != set(levels)
    ]
    picked = [r for r in picked if f"{r['driver']}/{r['strategy']}" not in partial_strategies]
    lines = [
        {**group[0], "ratio": _geometric_mean([r["ratio"] for r in group])}
        for group in _group(picked, ("driver", "strategy", "level")).values()
    ]
    domain = _log_domain([1.0] + [r["ratio"] for r in picked])
    ticks = [
        t for t in (0.5, 0.8, 1, 1.5, 2, 3, 5, 8, 12, 20, 30, 50) if domain[0] <= t <= domain[1]
    ]
    y_scale = alt.Scale(type="log", domain=domain, nice=False)

    def y_for(title: str | None) -> alt.Y:
        axis = alt.Axis(values=ticks, format="~g", labelExpr="'×' + datum.label", title=title)
        return alt.Y("ratio:Q", scale=y_scale, axis=axis)

    x = alt.X(
        "level:N",
        sort=levels,
        scale=alt.Scale(domain=levels, padding=0.3),
        axis=alt.Axis(labelExpr=LINE_BREAKS, labelAngle=0),
        title=measure,
    )
    mechanisms = [m for m in MECHANISMS if any(r["mechanism"] == m for r in picked)]
    color = alt.Color(
        "mechanism:N",
        scale=alt.Scale(domain=list(MECHANISMS), range=list(MECHANISMS.values())),
        legend=alt.Legend(title="mechanism", values=mechanisms),
    )
    shape = alt.Shape(
        "target:N",
        scale=alt.Scale(domain=TARGETS, range=TARGET_SHAPES),
        legend=alt.Legend(title="filesystem"),
    )
    tooltip = [
        "driver:N",
        "strategy:N",
        "mechanism:N",
        "target:N",
        "level:N",
        alt.Tooltip("ratio:Q", format=".2f", title="multiple of the baseline"),
        alt.Tooltip("low:Q", format=".2f", title="95% confidence interval from"),
        alt.Tooltip("high:Q", format=".2f", title="to"),
    ]
    panels = []
    for i, driver in enumerate(dict.fromkeys(r["driver"] for r in picked)):
        # Only the first panel names the shared axis.
        y = y_for("time per call as a multiple of the language's join" if i == 0 else None)
        mine = [r for r in lines if r["driver"] == driver]
        baseline = mine[0]["baseline"]
        last = {r["strategy"]: r["ratio"] for r in mine if r["level"] == levels[-1]}
        labels = _ratio_labels({f"{baseline} (×1)": 1.0, **last}, domain)
        for t in labels:
            t["ratio"] = domain[0] * (domain[1] / domain[0]) ** (1 - t["py"] / RATIOS_HEIGHT)
            t["level"] = levels[-1]
        rule = (
            alt.Chart(alt.Data(values=[{"ratio": 1.0}]))
            .mark_rule(color=RULE_INK, strokeWidth=1.5)
            .encode(y=y)
        )
        line = (
            alt.Chart(alt.Data(values=mine))
            .mark_line(strokeWidth=1.5)
            .encode(x=x, y=y, color=color, detail="strategy:N")
        )
        points = (
            alt.Chart(alt.Data(values=[r for r in picked if r["driver"] == driver]))
            .mark_point(filled=True, opacity=1, size=RATIOS_POINT_SIZE)
            .encode(x=x, y=y, color=color, shape=shape, tooltip=tooltip)
        )
        text = (
            alt.Chart(alt.Data(values=labels))
            .mark_text(align="left", baseline="middle", dx=10, fontSize=10, color=SECONDARY_INK)
            .encode(x=x, y=y, text="text:N")
        )
        panels.append(
            alt.layer(rule, line, points, text).properties(
                width=RATIOS_PANEL_WIDTH,
                height=RATIOS_HEIGHT,
                title=alt.Title(driver, subtitle=f"×1: {baseline}", anchor="start"),
            )
        )
    # Two languages to a row, so the figure stays narrow enough to read where
    # it is shrunk to fit a page, as GitHub does to a README's pictures.
    rows = [
        alt.hconcat(*panels[i : i + 2], spacing=RATIOS_LABEL_ROOM) for i in range(0, len(panels), 2)
    ]
    return (
        alt.vconcat(*rows, spacing=RATIOS_ROW_GAP)
        .resolve_scale(y="shared")
        .properties(
            title=alt.Title(
                f"Each strategy against its own language's join, by {name}",
                subtitle=[
                    f"{fixed}; time per call is the geometric mean of the calls",
                    "the line joins the mean of the two filesystems;"
                    f" each ratio is pooled over {plural(sessions, 'session')}",
                    "-in-root and openat2-walk are left out: below PATH_MAX they cost the same as -beneath and openat2",
                    *(
                        [
                            f"{', '.join(partial_strategies)} fail some levels' correctness"
                            " fixture, so they are left out"
                        ]
                        if partial_strategies
                        else []
                    ),
                ],
                anchor="start",
            )
        )
    )


# How many imaginary repeats the ratio figures' intervals draw. Fewer than
# analysis.bootstrap's default, since the figures are drawn often and a 95%
# interval's ends move by well under a pixel past a couple of thousand.
RATIO_DRAWS = 2_000


# --- cold caches ---------------------------------------------------------------

# The states a call's cache can be in, from the cheapest to the dearest: every
# dentry, inode and page cached; nothing cached, with misses served from the
# loop image's pages in the page cache; and nothing cached, with misses read
# from the disk.
CACHE_STATES = ["warm", "cold, buffered", "cold, direct I/O"]
# The cache states' colors: orange for warm, and two blues for cold, the
# lighter for buffered and the darker for direct I/O, which costs more.
CACHE_COLORS = ["#f47230", "#6aabf1", "#1757ac"]
COLD_DEPTH_SIZES = (12, 30, 64)
COLD_WIDTH = 560
# The height of one depth's sub-row, in pixels, and the gap between
# strategies, as a fraction of a strategy's row.
COLD_SUBROW = 9
COLD_ROW_GAP = 0.35


def cold_rows(sessions: list[tuple[list[dict], list[dict]]]) -> list[dict]:
    """Return a row for each strategy at each depth in each cache state, from
    sessions of harness.cold, each a pair of its direct I/O run and its
    buffered run: the geometric mean of the calls in each session, pooled
    as the geometric mean of the sessions', with a 95% t interval over the
    sessions. Warm calls come from both runs of a session, since a warm pass
    never reaches the loop device. A -in-root strategy with a -beneath twin
    is left out, as is openat2-walk, as in the ratio figures."""
    per_session = []
    for direct, buffered in sessions:
        logs: dict[tuple, list[tuple[float, int]]] = defaultdict(list)
        for records, cold in ((direct, "cold, direct I/O"), (buffered, "cold, buffered")):
            for r in records:
                if r["kind"] != "pass" or r["failure"]:
                    continue
                hist = [b for o in r["outcomes"] for b in o["hist"]]
                state = "warm" if r["cache"] == "warm" else cold
                calls = sum(n for _, n in hist)
                key = (r["driver"], r["strategy"], r["depth"], state)
                logs[key].append((math.log(geomean(hist)), calls))
        per_session.append(
            {k: sum(m * n for m, n in v) / sum(n for _, n in v) for k, v in logs.items()}
        )
    shared = set.intersection(*(set(s) for s in per_session))
    strategies = {(d, s) for d, s, _, _ in shared}
    out = []
    for driver, strategy, depth, state in sorted(shared):
        twin = strategy.removesuffix("-in-root") + "-beneath"
        if strategy.startswith("openat2-walk") or (
            strategy.endswith("-in-root") and (driver, twin) in strategies
        ):
            continue
        means = [s[(driver, strategy, depth, state)] for s in per_session]
        m = sum(means) / len(means)
        half = 0.0
        if len(means) >= 2:
            sd = math.sqrt(sum((v - m) ** 2 for v in means) / (len(means) - 1))
            half = bootstrap.t_975(len(means) - 1) * sd / math.sqrt(len(means))
        out.append(
            {
                "driver": driver,
                "strategy": strategy,
                "depth": depth,
                "state": state,
                "us": math.exp(m) / 1000,
                "low": math.exp(m - half) / 1000,
                "high": math.exp(m + half) / 1000,
            }
        )
    return out


def cold_ladders(sessions: list[tuple[list[dict], list[dict]]]) -> alt.VConcatChart:
    """Return each strategy's time per call with a warm cache and with a cold
    one, buffered and direct I/O, at each depth, from sessions of
    harness.cold. Each strategy has a row, split into a sub-row per depth;
    color gives the cache state and size the depth. A thin line joins each
    sub-row's warm time to its direct I/O time, and each point's whisker is
    its 95% t interval over the sessions. Every language's panel shares one
    log scale, and its strategies run from the fastest warm at depth 16."""
    picked = cold_rows(sessions)
    depths = sorted({r["depth"] for r in picked})
    scale, axis = _log_scale([r["low"] for r in picked] + [r["high"] for r in picked])
    color = alt.Color(
        "state:N",
        scale=alt.Scale(domain=CACHE_STATES, range=CACHE_COLORS),
        legend=alt.Legend(title="cache", orient="top", direction="horizontal"),
    )
    size = alt.Size(
        "depth:O",
        scale=alt.Scale(domain=depths, range=list(COLD_DEPTH_SIZES)),
        legend=alt.Legend(title="depth", orient="top", direction="horizontal"),
    )
    y_offset = alt.YOffset("depth:O", scale=alt.Scale(domain=depths))
    tooltip = [
        "driver:N",
        "strategy:N",
        "depth:O",
        "state:N",
        alt.Tooltip("us:Q", format=".3~r", title="µs per call"),
        alt.Tooltip("low:Q", format=".3~r", title="95% t interval from"),
        alt.Tooltip("high:Q", format=".3~r", title="to"),
    ]
    middle = depths[len(depths) // 2]
    panels = []
    drivers = [d for d in BASELINES if any(r["driver"] == d for r in picked)]
    for i, driver in enumerate(drivers):
        mine = [r for r in picked if r["driver"] == driver]
        order = sorted(
            {r["strategy"] for r in mine},
            key=lambda s: next(
                r["us"]
                for r in mine
                if r["strategy"] == s and r["depth"] == middle and r["state"] == "warm"
            ),
        )
        y = alt.Y(
            "strategy:N",
            sort=order,
            scale=alt.Scale(paddingInner=COLD_ROW_GAP),
            title=None,
            axis=alt.Axis(grid=False),
        )
        last = i == len(drivers) - 1
        # Only the bottom panel labels the shared axis. The error bars give it
        # the same title, since a layer's own title would be added to it.
        x_title = "time per call (µs)" if last else None
        x = alt.X(
            "us:Q",
            scale=scale,
            axis=alt.Axis(values=axis.values, format="~s", labels=last, ticks=last),
            title=x_title,
        )
        spans = [
            {
                "strategy": s,
                "depth": d,
                "us": min(r["us"] for r in rs),
                "top": max(r["us"] for r in rs),
            }
            for (s, d), rs in _group(mine, ("strategy", "depth")).items()
        ]
        join = (
            alt.Chart(alt.Data(values=spans))
            .mark_rule(color=RULE_INK, strokeWidth=1)
            .encode(x=x, x2="top:Q", y=y, yOffset=y_offset)
        )
        whiskers = (
            alt.Chart(alt.Data(values=mine))
            .mark_errorbar(ticks=alt.MarkConfig(size=6), thickness=1.2)
            .encode(
                x=alt.X("low:Q", scale=scale, title=x_title),
                x2="high:Q",
                y=y,
                yOffset=y_offset,
                color=color,
            )
        )
        points = (
            alt.Chart(alt.Data(values=mine))
            .mark_point(filled=True, opacity=1, stroke=BOX_FILL, strokeWidth=0.5)
            .encode(x=x, y=y, yOffset=y_offset, color=color, size=size, tooltip=tooltip)
        )
        panels.append(
            alt.layer(join, whiskers, points).properties(
                width=COLD_WIDTH,
                height=alt.Step(COLD_SUBROW),
                title=alt.Title(driver, anchor="start"),
            )
        )
    return (
        alt.vconcat(*panels, spacing=14)
        .resolve_scale(x="shared")
        .properties(
            title=alt.Title(
                "Each strategy's time per call across different cache states and depths",
                subtitle=[
                    "ext4 in a loop image, remounted before each cold pass; time per call is"
                    " the geometric mean of the calls",
                    f"whiskers are 95% t intervals over {plural(len(sessions), 'session')};"
                    " -in-root twins and openat2-walk are left out",
                ],
                anchor="start",
            )
        )
    )


def cold_problems(records: list[dict], direct_io: bool) -> list[str]:
    """Return what keeps a run of harness.cold, in the loop mode direct_io
    names, out of the figure: a dirty or unpinned run, one that stopped
    early, the wrong loop mode, a failed pass, or, in a buffered run, a pass
    that read from the disk under the image."""
    header = records[0]
    found = []
    if header["dirty"]:
        found.append("it ran from a tree with uncommitted changes")
    if not header["machine"].get("pinned"):
        found.append("it ran without bench mode's pinning")
    if records[-1]["kind"] != "end":
        found.append("it stopped before its end record")
    if header["filesystem"]["loop"]["direct_io"] != direct_io:
        found.append(f"its loop device has direct I/O {'off' if direct_io else 'on'}")
    passes = [r for r in records if r["kind"] == "pass"]
    failed = sum(1 for r in passes if r["failure"])
    if failed:
        found.append(f"{plural(failed, 'pass')} failed")
    if not direct_io:
        disk = sum(1 for r in passes if r["reads"]["outer"]["ios"])
        if disk:
            found.append(f"{plural(disk, 'pass')} read from the disk under the image")
    return found


def cold_setup(records: list[dict]) -> dict:
    """Return what a run of harness.cold timed and how its machine and image
    were set up, as bootstrap.setup does for a benchmark session. Of the
    mount options, only noatime counts: the others a run mounts with
    (nosuid, nodev, noexec) don't change how a path is looked up."""
    header = records[0]
    out: dict = {f"{d['name']} driver": d["sha256"] for d in header["drivers"]}
    out |= {k: header["machine"].get(k) for k in bootstrap.MACHINE_FIELDS}
    out["pinned_to"] = header["pinned_to"]
    out["max_khz"] = next(
        (r["before"]["max_khz"] for r in records if r["kind"] == "pass" and not r["failure"]),
        None,
    )
    out["image"] = header["image"]
    fs = header["filesystem"]
    out["fstype"] = fs["fstype"]
    out["noatime"] = "noatime" in fs["options"].split(",")
    out["inode_readahead_blks"] = fs["inode_readahead_blks"]
    out["options"] = header["options"]
    return out


# A run of harness.cold with direct I/O, and its buffered twin from the same
# session.
COLD_DIRECT = "cold-2*.jsonl"


def buffered_twin(direct: Path) -> Path:
    return direct.with_name(direct.name.replace("cold-", "cold-buffered-", 1))


def cold_sessions() -> tuple[list[tuple[list[dict], list[dict]]], list[str]]:
    """Return the newest session of harness.cold in SESSIONS, and every other
    set up the same way, as pairs of their direct I/O and buffered runs, with
    the sessions' names. Exit if a run in one of them doesn't qualify or has
    no twin."""
    found: list[tuple[str, list[dict], list[dict]]] = []
    for direct in sorted(SESSIONS.glob(COLD_DIRECT)):
        buffered = buffered_twin(direct)
        if not buffered.exists():
            raise SystemExit(f"{direct} has no buffered twin, {buffered.name}")
        pair = []
        for f, direct_io in ((direct, True), (buffered, False)):
            records = [json.loads(line) for line in f.read_text().splitlines()]
            why = cold_problems(records, direct_io)
            if why:
                raise SystemExit(f"{f} doesn't qualify:\n" + "\n".join(f"  {line}" for line in why))
            pair.append(records)
        found.append((direct.name.removeprefix("cold-").removesuffix(".jsonl"), *pair))
    if not found:
        return [], []
    newest = found[-1]
    same = [
        s
        for s in found
        if not bootstrap.fields_that_differ(
            [cold_setup(newest[1]), cold_setup(s[1]), cold_setup(s[2])], ["a", "b", "c"]
        )
    ]
    return [(d, b) for _, d, b in same], [name for name, _, _ in same]


def has_depth_sweep(session: Path) -> bool:
    """Return whether session timed the depth sweep, which most figures draw."""
    with session.open() as f:
        return "depth" in json.loads(f.readline())["sweeps"]


def has_path_sweeps(session: Path) -> bool:
    """Return whether session timed the sweeps of path-sweeps.toml."""
    with session.open() as f:
        return "symlinks" in json.loads(f.readline())["sweeps"]


def pooled(session: Path, records: list[dict]) -> list[tuple[Path, list[dict]]]:
    """Return session, then every other qualifying session in SESSIONS that
    ran the same drivers on the same machine setup, as analysis.bootstrap
    requires of sessions it combines, each with its records."""
    out = [(session, records)]
    for f in sorted(SESSIONS.glob("bench-*.jsonl")):
        if f.resolve() == session.resolve():
            continue
        other = [json.loads(line) for line in f.read_text().splitlines()]
        if not problems(other) and not bootstrap.differences([records, other], ["a", "b"]):
            out.append((f, other))
    return out


def _group(rows: list[dict], keys: tuple[str, ...]) -> dict[tuple, list[dict]]:
    """Return rows grouped by their values of keys, in the order they first appear."""
    out: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        out[tuple(r[k] for k in keys)].append(r)
    return out


# --- output --------------------------------------------------------------------

# The figures drawn from a benchmark session, in the order the preview shows
# them: the headline results first, then the sweeps, then the supplementary
# in-root-vs-beneath check. The syscalls figure, drawn from counts, follows the depth
# sweep's figures.
FIGURES = {
    "slowdowns": slowdowns,
    "cdf": cdf,
    "depth-dots": depth_dots,
    "depth-scaling": depth_scaling,
    "working-set": working_set_dots,
    "working-set-scaling": working_set_scaling,
    "past-path-max": past_path_max,
    "in-root-vs-beneath": in_root,
}


def write(chart: alt.TopLevelMixin, out: Path, name: str) -> str:
    """Write chart as name.svg, name.png and name.vl.json in out, and return
    its spec."""
    spec = chart.to_json()
    (out / f"{name}.vl.json").write_text(spec)
    (out / f"{name}.svg").write_text(vlc.vegalite_to_svg(spec))
    (out / f"{name}.png").write_bytes(vlc.vegalite_to_png(spec, scale=2))
    return spec


def _rounded(value: Any) -> Any:
    """Return value with every float in it rounded to 6 significant digits."""
    if isinstance(value, float):
        return float(f"{value:.6g}")
    if isinstance(value, list):
        return [_rounded(v) for v in value]
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    return value


def spec_hashes(specs: dict[str, str]) -> str:
    """Return the sha256 of each README figure's spec, one line each, as
    figures/SPECS keeps them. Floats are rounded first, since another
    machine's maths library can differ from this one's in the last bit."""
    lines = []
    for name in README_FIGURES:
        spec = json.dumps(_rounded(json.loads(specs[name])), sort_keys=True)
        lines.append(f"{hashlib.sha256(spec.encode()).hexdigest()}  {name}\n")
    return "".join(lines)


def stale(specs: dict[str, str], kept: str) -> list[str]:
    """Return the README figures whose spec has a hash other than the one
    kept, a figures/SPECS file's text, gives it."""
    now = spec_hashes(specs).splitlines()
    before = set(kept.splitlines())
    return [line.split()[1] for line in now if line not in before]


def preview_page(session: str, names: list[str], sources: dict[str, str]) -> str:
    """Return a page that shows every figure's SVG, in order, each under its
    name, for looking at the figures together, below the files the figures
    come from."""
    sources_html = "\n".join(
        f"<li>{html.escape(what)}: <code>{html.escape(where)}</code></li>"
        for what, where in sources.items()
    )
    figures_html = "\n".join(
        f'<section id="{n}"><h2><a href="#{n}">{n}</a></h2><img src="{n}.svg" alt="{n}"></section>'
        for n in names
    )
    contents = " · ".join(f'<a href="#{n}">{n}</a>' for n in names)
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Figures: {html.escape(session)}</title>
<style>
  body {{ margin: 0 auto; padding: 1rem; max-width: 100rem; background: #fff; color: {INK};
         font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
  h1 {{ font-size: 1.1rem; }}
  h2 {{ font-size: 1rem; margin: 2rem 0 0.5rem; }}
  a {{ color: inherit; }}
  img {{ max-width: 100%; height: auto; border: 1px solid {GRID}; }}
</style>
<h1>Figures from {html.escape(session)}</h1>
<ul>{sources_html}</ul>
<nav>{contents}</nav>
{figures_html}
</html>
"""


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Draw the figures for a qualified benchmark session.")
    p.add_argument(
        "session",
        type=Path,
        nargs="?",
        help=f"(default: the newest session in {SESSIONS} with the depth sweep)",
    )
    p.add_argument(
        "--syscalls",
        type=Path,
        help="counts from harness.syscalls (default: the newest from the same driver binaries)",
    )
    p.add_argument(
        "--driver",
        default="c",
        help="the driver to draw (default: c); the figures compare strategies with C's families,"
        " such as string-concat, so only C's draw for now",
    )
    p.add_argument("--out", type=Path, default=OUT, help=f"where to write them (default {OUT})")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--readme", action="store_true", help=f"also write the README's figures to {KEPT}"
    )
    mode.add_argument(
        "--check", action="store_true", help=f"fail if the specs in {KEPT} are out of date"
    )
    args = p.parse_args(argv)
    if (args.readme or args.check) and (args.session or args.syscalls):
        p.error("the README's figures come from the default session and counts")
    if args.session is None:
        # Session files are named by the time they started, so the last name
        # is the newest.
        sessions = [f for f in sorted(SESSIONS.glob("bench-*.jsonl")) if has_depth_sweep(f)]
        if not sessions:
            p.error(f"no sessions with the depth sweep in {SESSIONS}; name one")
        args.session = sessions[-1]

    records = [json.loads(line) for line in args.session.read_text().splitlines()]
    found = problems(records)
    if found:
        raise SystemExit(
            f"{args.session} doesn't qualify, so it has no figures:\n"
            + "\n".join(f"  {why}" for why in found)
        )
    timed = entry(records[0], args.driver)
    if timed is None:
        raise SystemExit(f"{args.session} has no runs of the {args.driver} driver.")
    data = rows(records, args.driver)
    sources = {
        "session": str(args.session),
        "correctness results": find_correctness(records[0]),
    }
    charts: dict[str, Callable[[], alt.TopLevelMixin]] = {}
    for name, draw in FIGURES.items():
        charts[name] = partial(draw, data)
        if name == "depth-scaling":
            counts_file = args.syscalls or find_counts(args.session, records[0])
            if counts_file is None:
                sources["system-call counts"] = "none from this session's driver binaries"
                continue
            sources["system-call counts"] = str(counts_file)
            counts = [json.loads(line) for line in counts_file.read_text().splitlines()]
            for d in records[0]["drivers"]:
                if not same_binary(counts[0], d):
                    print(
                        f"{counts_file} has no counts from the session's {d['name']} driver binary.",
                        file=sys.stderr,
                    )
            charts["syscalls"] = partial(time_against_calls, records, counts)
    together = pooled(args.session, records)
    sources["sessions for the ratios"] = (
        f"{plural(len(together), 'session')} with the same setup: "
        + ", ".join(f.name for f, _ in together)
    )
    interval_rows, _ = bootstrap.intervals(
        [r for _, r in together], RATIO_DRAWS, math.log1p(0.05), seed=0
    )
    found = {(r["driver"], r["target"], r["cell"], r["strategy"]): r for r in interval_rows}
    for name, sweep_of in (
        ("ratios-depth", depth_sweep),
        ("ratios-working-set", working_set_sweep),
    ):
        charts[name] = partial(language_ratios, records, sweep_of, found, len(together))
    path_sessions = [f for f in sorted(SESSIONS.glob("bench-*.jsonl")) if has_path_sweeps(f)]
    if not path_sessions:
        sources["sessions for symlinks and .."] = f"none in {SESSIONS}"
    else:
        newest = path_sessions[-1]
        path_records = [json.loads(line) for line in newest.read_text().splitlines()]
        found_problems = problems(path_records)
        if found_problems:
            raise SystemExit(
                f"{newest} doesn't qualify:\n" + "\n".join(f"  {why}" for why in found_problems)
            )
        path_together = pooled(newest, path_records)
        sources["sessions for symlinks and .."] = (
            f"{plural(len(path_together), 'session')} with the same setup: "
            + ", ".join(f.name for f, _ in path_together)
        )
        path_rows, _ = bootstrap.intervals(
            [r for _, r in path_together], RATIO_DRAWS, math.log1p(0.05), seed=0
        )
        path_found = {(r["driver"], r["target"], r["cell"], r["strategy"]): r for r in path_rows}
        for name, sweep_of in (
            ("ratios-symlinks", symlinks_sweep),
            ("ratios-dotdots", dotdots_sweep),
        ):
            charts[name] = partial(
                language_ratios, path_records, sweep_of, path_found, len(path_together)
            )
    cold, cold_names = cold_sessions()
    if not cold:
        sources["sessions for cold caches"] = f"none in {SESSIONS}"
    else:
        sources["sessions for cold caches"] = (
            f"{plural(len(cold), 'session')} with the same setup: " + ", ".join(cold_names)
        )
        charts["cold-cache"] = partial(cold_ladders, cold)
    # The names are right-aligned, so the paths after them line up.
    width = max(len(what) for what in sources) + 1
    for what, where in sources.items():
        print(f"{what:>{width}}: {where}", file=sys.stderr)
    # Every chart is drawn, in the same order, in every mode: Altair numbers
    # the parameters in a spec as it draws them, so drawing only some would
    # number them differently.
    drawn = {
        name: draw()
        .configure_view(stroke=None)
        # Every title starts at the figure's left edge, as headed's do.
        .configure_title(anchor="start", frame="bounds")
        .configure_axis(
            gridColor=GRID,
            domainColor=RULE_INK,
            labelColor=SECONDARY_INK,
            titleColor=SECONDARY_INK,
        )
        for name, draw in charts.items()
    }
    if args.check:
        missing = [n for n in README_FIGURES if n not in drawn]
        if missing:
            raise SystemExit(f"the stored sessions don't give {', '.join(missing)}")
        # Altair also names views as it writes specs, so every spec is
        # written, in order, as the other modes write them.
        specs = {name: chart.to_json() for name, chart in drawn.items()}
        hashes = KEPT / "SPECS"
        out_of_date = stale(specs, hashes.read_text() if hashes.exists() else "")
        if out_of_date:
            raise SystemExit(
                f"{', '.join(out_of_date)} in {KEPT} out of date:"
                " run python -m analysis.figures --readme"
            )
        return
    args.out.mkdir(parents=True, exist_ok=True)
    specs = {}
    for name, chart in drawn.items():
        specs[name] = write(chart, args.out, name)
        print(args.out / f"{name}.svg")
    if args.readme:
        KEPT.mkdir(exist_ok=True)
        for name in README_FIGURES:
            (KEPT / f"{name}.png").write_bytes((args.out / f"{name}.png").read_bytes())
        (KEPT / "SPECS").write_text(spec_hashes(specs))
    preview = args.out / "preview.html"
    preview.write_text(preview_page(args.session.name, list(charts), sources))
    print(preview)


if __name__ == "__main__":
    main()
