"""Generate benchmark trees, and the request lists for working-set levels.

A tree is a stack of directory levels that branches as a shape says: every
directory at level k holds fanout[k] directories of the next level, each with
freshly drawn names, and every directory at the last level holds one target
file. At the levels the shape names, every directory also has a symlink to it
beside it. A request leads from the tree's root to one target file, and may
pass through some of those symlinks, or step into other directories and back
out with "..".

A session builds one tree for each depth and name length its cells need,
from its seed, sized for the largest working set any of those cells asks
for. A cell's working set is the set of distinct entries its requests
touch: every directory on every request's path, the target files, and the
links and detours its route takes. The working-set levels are sized from the
pinned CPU's caches, at about 256 bytes an entry (harness/trees.py), and each
level takes target files at random, from the seed, until its requests touch
that many entries. Entries no request touches stay out of the CPU's caches,
so cells that share a tree differ only in their requests.

The tree branches near its root, FANOUT ways at each branching level, so its
upper directories are shared by many paths, as in a real tree. Names are
drawn with the surveyed lengths of the Linux source (treegen/data), or all
of one length, such as the 200-byte names that take a path past PATH_MAX.
The sweeps of symlinks and ".." add a link beside each directory at the
levels they need; a ".." step goes into a directory beside the one on the
path and back out (e/../d), or into the one on the path itself (d/../d)
where the tree doesn't branch.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .names import NameGen
from .spec import Entry, SpecError, Tree

# The weights of each class of character in generated names, about 10% of
# them non-ASCII, so that strategies meet multi-byte names. punct is ._-.
DEFAULT_CHARS = {
    "lower": 60.0,
    "upper": 10.0,
    "digit": 10.0,
    "punct": 10.0,
    "latin": 4.0,
    "greek": 2.0,
    "cyrillic": 2.0,
    "cjk": 1.0,
    "emoji": 1.0,
}

# The surveyed source for name lengths, when a shape doesn't fix one.
SURVEY = "linux-7.3.4"


@dataclass(frozen=True)
class Shape:
    """How a tree branches. fanout[k] is how many directories each directory
    at level k holds, where level 0 is the tree's root, so fanout has one entry
    for each level of directories on a request's path. Each path ends with a
    target file below its last directory. names is a surveyed source of name
    lengths, or one byte length for every name. links lists the levels, counted
    from 0 at the top, whose directories each have a symlink beside them."""

    fanout: tuple[int, ...]
    names: str | int = SURVEY
    links: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if not self.fanout:
            raise SpecError("a shape needs at least one level of directories")
        if any(f < 1 for f in self.fanout):
            raise SpecError("every fan-out must be at least 1")
        if any(not 0 <= k < len(self.fanout) for k in self.links):
            raise SpecError("a shape's links must be at levels it has")

    @property
    def depth(self) -> int:
        """Return the number of directories on each request's path."""
        return len(self.fanout)

    @property
    def leaves(self) -> int:
        """Return how many target files, and so distinct requests, the tree has."""
        return math.prod(self.fanout)

    @property
    def entries(self) -> int:
        """Return how many entries the tree has below its root, leaving out the
        symlinks: every directory at every level, and the target files."""
        return sum(self._width(k) for k in range(self.depth)) + self.leaves

    @property
    def symlinks(self) -> int:
        """Return how many symlinks the tree has."""
        return sum(self._width(k) for k in self.links)

    def _width(self, level: int) -> int:
        """Return how many directories the tree has at level."""
        return math.prod(self.fanout[: level + 1])


# How many directories each branching level holds. 6 is the median number of
# entries per directory in the Linux 7.3.4 survey (tools/namesurvey.py),
# counting files too: real directories have far fewer subdirectories than
# that, since only about 6% of their entries are directories.
FANOUT = 6


def shape_for(depth: int, entries: int, names: str | int = SURVEY) -> Shape:
    """Return the smallest shape of depth that branches near its root and has
    at least entries entries. Levels branch FANOUT ways from the root down,
    the last branching level only as far as it needs to, and the rest don't
    branch. If FANOUT at every level isn't enough, the deepest level is as
    wide as it needs to be."""
    fanout = [1] * depth
    if Shape(tuple(fanout), names).entries >= entries:
        return Shape(tuple(fanout), names)
    for k in range(depth):
        for f in range(2, FANOUT + 1):
            fanout[k] = f
            if Shape(tuple(fanout), names).entries >= entries:
                return Shape(tuple(fanout), names)
    while Shape(tuple(fanout), names).entries < entries:
        fanout[-1] += 1
    return Shape(tuple(fanout), names)


def generate(shape: Shape, seed: int) -> tuple[Tree, list[str]]:
    """Return the tree that shape and seed determine, and the path of each of
    its target files, in the order they were drawn. The symlinks' names are
    drawn last, so a shape's directories and files are the same whichever
    levels have links."""
    names = NameGen(random.Random(seed), shape.names, DEFAULT_CHARS)
    level = [""]  # the directories at the current level, as paths from the root
    levels = []
    for f in shape.fanout:
        level = [
            f"{parent}/{name}" if parent else name
            for parent in level
            for name in (names.fresh(parent, "dir") for _ in range(f))
        ]
        levels.append(level)
    tree = Tree()
    files = []
    for directory in level:
        path = f"{directory}/{names.fresh(directory, 'file')}"
        tree.add(Entry(path, "file"))  # adds every directory above it too
        files.append(path)
    for k in shape.links:
        for directory in levels[k]:
            parent, slash, name = directory.rpartition("/")
            tree.add(Entry(parent + slash + names.fresh(parent, "dir"), "symlink", name))
    return tree, files


def links_of(tree: Tree) -> dict[str, str]:
    """Return the path of the symlink beside each directory of a generated tree
    that has one, by the directory's path."""
    out = {}
    for e in tree.entries.values():
        if e.kind == "symlink":
            parent, slash, _ = e.path.rpartition("/")
            out[parent + slash + e.link] = e.path
    return out


def spread(depth: int, n: int) -> list[int]:
    """Return n different levels spread evenly over a path of depth
    directories."""
    if not 0 <= n <= depth:
        raise SpecError(f"a path of {depth} directories can't have {n} of them chosen")
    return [(2 * i + 1) * depth // (2 * n) for i in range(n)]


def neighbors_of(tree: Tree) -> dict[str, str]:
    """Return, for each directory of a generated tree, the directory drawn
    after it in the same parent, and for the last one the first. A directory
    with no other beside it is its own neighbor."""
    beside: dict[str, list[str]] = defaultdict(list)
    for e in tree.entries.values():
        if e.kind == "dir":
            beside[e.path.rpartition("/")[0]].append(e.path)
    return {d: ds[(i + 1) % len(ds)] for ds in beside.values() for i, d in enumerate(ds)}


@dataclass(frozen=True)
class Route:
    """How requests reach a tree's files. symlinks of the directories on the way
    are named by the links beside them, and before dotdots of them the request
    enters the directory's neighbor and steps back out with "..". Where the
    tree doesn't branch, that neighbor is the directory itself. links and
    neighbors are the tree's, from links_of and neighbors_of."""

    links: Mapping[str, str]
    neighbors: Mapping[str, str]
    symlinks: int = 0
    dotdots: int = 0

    def _on(self, file: str, beside: Mapping[str, str], n: int) -> dict[int, str]:
        """Return what beside gives for n directories spread over file's path,
        by level."""
        dirs = file.split("/")[:-1]
        return {k: beside["/".join(dirs[: k + 1])] for k in spread(len(dirs), n)}

    def request(self, file: str) -> str:
        """Return the request that opens file."""
        *parts, name = file.split("/")
        for k, link in self._on(file, self.links, self.symlinks).items():
            parts[k] = link.rpartition("/")[2]
        detours = self._on(file, self.neighbors, self.dotdots)
        out = []
        for k, part in enumerate(parts):
            if k in detours:
                out += [detours[k].rpartition("/")[2], ".."]
            out.append(part)
        return "/".join([*out, name])

    def touches(self, file: str) -> set[str]:
        """Return every entry that a lookup of the request for file touches."""
        return (
            dentries_of([file])
            | set(self._on(file, self.links, self.symlinks).values())
            | set(self._on(file, self.neighbors, self.dotdots).values())
        )


def dentries_of(paths: Iterable[str]) -> set[str]:
    """Return every entry a lookup of each path touches: each of its prefixes,
    the path itself included. The paths must have no symlinks or .. in them."""
    touched: set[str] = set()
    for path in paths:
        parts = path.split("/")
        touched.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return touched


def working_set(
    files: list[str], dentries: int, seed: int, route: Route | None = None
) -> tuple[list[str], int]:
    """Return target files chosen at random from files, using seed, adding one
    at a time until the requests for them touch at least dentries distinct
    entries, and the exact number they touch. The requests take route, or, if
    it is None, the files' own paths. Raise SpecError if all of files touch
    fewer."""
    route = route or Route({}, {})
    order = list(files)
    random.Random(seed).shuffle(order)
    touched: set[str] = set()
    for n, path in enumerate(order, 1):
        touched |= route.touches(path)
        if len(touched) >= dentries:
            return order[:n], len(touched)
    raise SpecError(
        f"the tree's {len(files)} paths touch {len(touched)} entries, fewer than {dentries}"
    )
