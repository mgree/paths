"""This module says what the benchmark measures, and builds the trees it
measures on. harness.bench times strategies on these trees, harness.syscalls
counts their system calls on them, and harness.session builds them once for
both.

A cell holds fixed the settings of one measurement: the depth of the
requests, their working set, the length of the tree's names, and how many
symlinks and ".."s each request has. sweeps.toml lists the sweeps: each
changes one setting of a baseline cell. path-sweeps.toml lists the sweeps of
symlinks and "..", which are run in sessions of their own.

build makes one tree for each depth and name length on each target, from
treegen.forest and a seed, sized for the largest working set any cell of
that depth needs. Each cell's requests are a random subset of its tree's
paths, enough to touch the cell's working set: its share of the pinned CPU's
caches, at BYTES_PER_DENTRY each. Cells whose requests have symlinks or ".."s
share their tree with the cells whose requests don't: they ask for files in
the same tree by other paths.

write_manifest describes built trees in a file, so that another process can
run on them with read_manifest instead of building its own. read_manifest
refuses them unless they are the trees that process would have built, so a
session can't time one set of trees and count calls on another."""

from __future__ import annotations

import json
import os
import stat
import tomllib
from contextlib import ExitStack
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from pathlib import Path

from common.progress import Progress
from common.text import plural
from protocol import client
from treegen import forest
from treegen.build import DIR_FLAGS, build_fixture, free_name, opened, working_dir
from treegen.spec import Expect, Fixture, Request, Tree, all_fixtures

# Where each target puts its trees. tmpfs keeps everything in memory, and ext4
# is the main local filesystem on the machine this study runs on.
TARGETS = {
    "tmpfs": Path("/dev/shm"),
    "ext4": client.REPO / "build" / "bench",
}


SWEEPS = Path(__file__).with_name("sweeps.toml")


class WorkingSet(StrEnum):
    """How many distinct entries a cell's requests touch, as a multiple of one
    of the pinned CPU's caches. sweeps.toml names them by their values."""

    cache: str
    times: float

    def __new__(cls, name: str, cache: str, times: float) -> WorkingSet:
        member = str.__new__(cls, name)
        member._value_ = name
        member.cache = cache
        member.times = times
        return member

    HALF_L2 = ("half-L2", "L2", 0.5)
    HALF_L3 = ("half-L3", "L3", 0.5)
    TWICE_L3 = ("twice-L3", "L3", 2.0)


# About how much cache one lookup's step through an entry uses: its hash
# bucket, its dentry and its inode, about four cache lines.
BYTES_PER_DENTRY = 256


@dataclass(frozen=True)
class Cell:
    """The settings one benchmark cell holds fixed. Each sweep in sweeps.toml
    changes one of them."""

    depth: int
    working_set: WorkingSet
    # One byte length for every name in the cell's tree, or None for the
    # surveyed lengths.
    names: int | None = None
    # The correctness fixture whose tree has the cell's shape. A strategy that
    # fails it is left out of the cell, and the results say so.
    fixture: str | None = None
    # How many of the request's directories it reaches through a symlink.
    symlinks: int = 0
    # How many times it steps into a directory and back out with "..".
    dotdots: int = 0

    def __str__(self) -> str:
        parts = [f"depth {self.depth}", str(self.working_set)]
        if self.names is not None:
            parts.append(f"{self.names}-byte names")
        if self.symlinks:
            parts.append(plural(self.symlinks, "symlink"))
        if self.dotdots:
            parts.append(f"{self.dotdots} ..")
        return ", ".join(parts)

    def entries(self, caches: dict[str, dict]) -> int:
        """Return how many distinct entries the cell's requests touch, given
        the pinned CPU's caches."""
        ws = self.working_set
        return int(caches[ws.cache]["bytes"] * ws.times / BYTES_PER_DENTRY)


def load_sweeps(path: Path = SWEEPS) -> dict[str, list[Cell]]:
    """Return each sweep in path by name, with its cells in the order path
    lists them. A cell can belong to several sweeps."""
    with path.open("rb") as f:
        data = tomllib.load(f)
    baseline = data["baseline"]
    fixtures = {fx.name for fx in all_fixtures()}
    sweeps: dict[str, list[Cell]] = {}
    for sweep in data["sweep"]:
        cells = sweeps.setdefault(sweep["name"], [])
        for level in sweep["levels"]:
            settings = {**baseline, **level}
            unknown = sorted(set(settings) - {f.name for f in fields(Cell)})
            if unknown:
                raise SystemExit(f"{path}: unknown settings {', '.join(unknown)}")
            if settings.get("fixture") not in (None, *fixtures):
                raise SystemExit(f"{path}: no correctness fixture {settings['fixture']!r}")
            try:
                working_set = WorkingSet(settings["working_set"])
            except ValueError:
                known = ", ".join(WorkingSet)
                raise SystemExit(
                    f"{path}: unknown working set {settings['working_set']!r} (known: {known})"
                ) from None
            for what in ("symlinks", "dotdots"):
                if not 0 <= settings.get(what, 0) <= settings["depth"]:
                    raise SystemExit(
                        f"{path}: a path of {settings['depth']} directories can't have "
                        f"{settings[what]} {what}"
                    )
            cells.append(Cell(**{**settings, "working_set": working_set}))
    return sweeps


@dataclass(frozen=True)
class Built:
    """One cell on one target: its tree, as the driver is given it, and its
    requests."""

    target: str
    cell: Cell
    root: str
    cwd: Path
    request: str  # the request the check before timing makes
    file: str  # the path of the file it must open, with no symlinks or ..
    expected: tuple[int, int]  # that file's device and inode
    requests: Path  # the file of requests the time mode goes through
    n_requests: int


def _walk(root: Path, request: str) -> tuple[os.stat_result, int, int]:
    """Follow request from root a component at a time, since it can be longer
    than PATH_MAX, reading each symlink here instead of letting the kernel
    follow it. Return the stat of the entry it ends at, and how many symlinks
    and how many ".."s it went through."""
    links = dotdots = 0
    todo = request.split("/")[::-1]  # the next component is the last
    with opened(root, DIR_FLAGS) as top:
        dirs = [top]
        try:
            while True:
                name = todo.pop()
                if name == "..":
                    if len(dirs) == 1:
                        raise ValueError(f"{request} climbs out of the tree")
                    os.close(dirs.pop())
                    dotdots += 1
                    continue
                st = os.stat(name, dir_fd=dirs[-1], follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    todo += os.readlink(name, dir_fd=dirs[-1]).split("/")[::-1]
                    links += 1
                elif todo:
                    dirs.append(os.open(name, DIR_FLAGS, dir_fd=dirs[-1]))
                else:
                    return st, links, dotdots
        finally:
            for fd in dirs[1:]:
                os.close(fd)


def _check_requests(root: Path, cell: Cell, requests: list[str], files: list[str]) -> None:
    """Stop the program unless each of cell's requests reaches its file in the
    tree at root, through as many symlinks and ".."s as the cell says. The
    drivers don't check this: they report only whether each open succeeded."""
    for request, file in zip(requests, files, strict=True):
        want, *plain = _walk(root, file)
        if plain != [0, 0]:
            raise SystemExit(f"{cell}: {file} isn't a path without symlinks or ..")
        st, links, dotdots = _walk(root, request)
        if (st.st_dev, st.st_ino) != (want.st_dev, want.st_ino):
            raise SystemExit(f"{cell}: the request {request} doesn't reach {file}")
        if (links, dotdots) != (cell.symlinks, cell.dotdots):
            raise SystemExit(
                f"{cell}: the request {request} goes through {plural(links, 'symlink')} "
                f"and {dotdots} .."
            )


def build(
    cells: list[Cell], targets: list[str], caches: dict[str, dict], seed: int, stack: ExitStack
) -> tuple[list[Built], dict[Cell, dict]]:
    """Build a tree for each depth and name length on each target, and write
    each cell's requests beside it. stack removes the trees when it closes.
    Return what each cell runs on, and a description of each cell for the
    header: its tree's shape, and how many entries its requests touch."""
    built, described = [], {}
    # Each depth and name length gets one tree, which its cells share.
    trees: dict[tuple[int, int | None], tuple[forest.Shape, list[Cell]]] = {}
    for depth, names in dict.fromkeys((c.depth, c.names) for c in cells):
        mine = [c for c in cells if (c.depth, c.names) == (depth, names)]
        lengths = forest.SURVEY if names is None else names
        shape = forest.shape_for(depth, max(c.entries(caches) for c in mine), lengths)
        # A link beside each directory that some cell reaches through one.
        levels = sorted({k for c in mine for k in forest.spread(depth, c.symlinks)})
        trees[depth, names] = replace(shape, links=tuple(levels)), mine
    # Generating a tree and building it on each target each take time in
    # proportion to its entries, so progress is counted in entries.
    sizes = {key: shape.entries + shape.symlinks for key, (shape, _) in trees.items()}
    work = sum(sizes.values()) * (1 + len(targets))
    with Progress(work, "building trees") as progress:
        for (depth, names), (shape, mine) in trees.items():
            tree, files = forest.generate(shape, seed)
            links, neighbors = forest.links_of(tree), forest.neighbors_of(tree)
            progress.advance(sizes[depth, names])
            chosen, routes = {}, {}
            for c in mine:
                routes[c] = forest.Route(links, neighbors, c.symlinks, c.dotdots)
                paths, touched = forest.working_set(files, c.entries(caches), seed, routes[c])
                chosen[c] = paths
                described[c] = {
                    "fanout": list(shape.fanout),
                    "tree_entries": sizes[depth, names],
                    "entries_wanted": c.entries(caches),
                    "entries": touched,
                    "requests": len(paths),
                }
            fx = Fixture(
                name=f"bench-depth{depth}" + (f"-names{names}" if names else ""),
                hazard="none",
                threat="benign",
                about="A benchmark tree.",
                root_name="root",
                requires=(),
                root=tree,
                outside=Tree(),
                request=Request("read", files[0]),
                expect=(Expect("ok", file=files[0]),),
                expect_in_root=(Expect("ok", file=files[0]),),
            )
            for target in targets:
                base = TARGETS[target]
                base.mkdir(parents=True, exist_ok=True)
                sb = stack.enter_context(build_fixture(fx, base))
                progress.advance(sizes[depth, names])
                cwd = working_dir(fx, sb)
                for i, c in enumerate(mine):
                    # The request file goes beside the root, so no request can reach it.
                    requests = sb.path / free_name(fx, f"requests-{i}")
                    paths = [routes[c].request(f) for f in chosen[c]]
                    _check_requests(sb.root, c, paths, chosen[c])
                    client.write_requests(requests, paths)
                    first = chosen[c][0]
                    st, _, _ = _walk(sb.root, first)
                    built.append(
                        Built(
                            target, c, str(sb.root), cwd, paths[0], first,
                            (st.st_dev, st.st_ino), requests, len(paths),
                        )
                    )  # fmt: skip
    return built, described


def write_manifest(
    path: Path,
    seed: int,
    targets: list[str],
    caches: dict[str, dict],
    cells: list[Cell],
    built: list[Built],
    described: dict[Cell, dict],
) -> None:
    """Write a manifest of the trees that build made, so that another process
    can run on them with read_manifest instead of building its own. It records
    what the trees were built from, so read_manifest can tell whether they are
    the trees that process would have built."""
    manifest = {
        "kind": "trees",
        "seed": seed,
        "targets": targets,
        "caches": caches,
        "bytes_per_dentry": BYTES_PER_DENTRY,
        "cells": [{**asdict(c), "described": described[c]} for c in cells],
        "built": [{**asdict(b), "cwd": str(b.cwd), "requests": str(b.requests)} for b in built],
    }
    path.write_text(json.dumps(manifest) + "\n")


def _cell(d: dict) -> Cell:
    """Return the cell that asdict made d from."""
    return Cell(
        depth=d["depth"],
        working_set=WorkingSet(d["working_set"]),
        names=d["names"],
        fixture=d["fixture"],
        symlinks=d["symlinks"],
        dotdots=d["dotdots"],
    )


def _sizes(caches: dict[str, dict]) -> dict[str, int]:
    """Return the size in bytes of each cache in a record from system.caches."""
    return {name: cache["bytes"] for name, cache in caches.items()}


def read_manifest(
    path: Path, seed: int, targets: list[str], caches: dict[str, dict], cells: list[Cell]
) -> tuple[list[Built], dict[Cell, dict]]:
    """Return the trees of the manifest in path, as build would: those on
    targets, for cells. Stop the program, saying why, unless they are the
    trees build would have built: from the same seed, cells, cache sizes
    and bytes per entry, on at least these targets, and with each cell's first
    request still reaching the file it reached when the trees were built. A
    tree's size depends on every cell that shares it, so the cells must be the
    same, not just include these."""
    manifest = json.loads(path.read_text())
    found = []
    if manifest["seed"] != seed:
        found.append(f"they were built from seed {manifest['seed']}, not {seed}")
    # Only the caches' sizes shape the trees. Which CPUs share each cache
    # differs from CPU to CPU, and the process that built the trees may have
    # read another CPU's caches than this one.
    theirs_bytes, ours_bytes = _sizes(manifest["caches"]), _sizes(caches)
    if theirs_bytes != ours_bytes:
        found.append(f"they were sized for caches of {theirs_bytes} bytes, not {ours_bytes}")
    if manifest["bytes_per_dentry"] != BYTES_PER_DENTRY:
        found.append(
            f"they were sized at {manifest['bytes_per_dentry']} bytes per entry, "
            f"not {BYTES_PER_DENTRY}"
        )
    theirs = [_cell(c) for c in manifest["cells"]]
    if set(theirs) != set(cells):
        found.append("they were built for other cells: " + "; ".join(map(str, theirs)))
    missing = sorted(set(targets) - set(manifest["targets"]))
    if missing:
        found.append(f"they aren't on {', '.join(missing)}")
    built = []
    for b in manifest["built"]:
        if b["target"] not in targets:
            continue
        t = Built(
            b["target"], _cell(b["cell"]), b["root"], Path(b["cwd"]), b["request"], b["file"],
            (b["expected"][0], b["expected"][1]), Path(b["requests"]), b["n_requests"],
        )  # fmt: skip
        try:
            st, _, _ = _walk(Path(t.root), t.file)
            reached = (st.st_dev, st.st_ino)
        except OSError as e:
            reached = e.strerror
        if reached != t.expected:
            found.append(f"{t.target} {t.cell}: {t.file} no longer reaches the file it did")
        built.append(t)
    if found:
        raise SystemExit(
            f"The trees in {path} aren't the ones this would build:\n"
            + "\n".join(f"  {why}" for why in found)
        )
    described = {_cell(c): c["described"] for c in manifest["cells"]}
    return built, described
