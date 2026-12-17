"""Tests of the manifest that lets harness.bench and harness.syscalls run on
trees harness.session built: they get back the trees that were written, and
refuse trees that aren't the ones they would have built, or that changed
since. Also, that the requests of cells with symlinks and ".."s, on trees
really built, have them and open their files."""

import os
from contextlib import ExitStack
from pathlib import Path

import pytest
from harness import trees
from treegen import forest

FILES = ["a/b/f", "a/c/g"]
CELL = trees.Cell(2, trees.WorkingSet.HALF_L2)
OTHER_CELL = trees.Cell(4, trees.WorkingSet.HALF_L2)
CACHES = {
    "L2": {"bytes": 1 << 20, "shared_with": "4,10"},
    "L3": {"bytes": 1 << 24, "shared_with": "0-11"},
}
DESCRIBED = {CELL: {"tree_entries": 6, "requests": len(FILES)}}


def tree(base: Path) -> trees.Built:
    root = base / "root"
    for f in FILES:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).touch()
    cwd = base / "cwd"
    cwd.mkdir()
    requests = base / "requests"
    requests.write_text("\n".join(FILES))
    st = (root / FILES[0]).stat()
    return trees.Built(
        "tmpfs",
        CELL,
        str(root),
        cwd,
        FILES[0],
        FILES[0],
        (st.st_dev, st.st_ino),
        requests,
        len(FILES),
    )


@pytest.fixture
def manifest(tmp_path: Path) -> tuple[Path, trees.Built]:
    built = tree(tmp_path)
    path = tmp_path / "trees.json"
    trees.write_manifest(path, 7, ["tmpfs"], CACHES, [CELL], [built], DESCRIBED)
    return path, built


def test_the_trees_read_back_as_they_were_written(manifest: tuple[Path, trees.Built]) -> None:
    path, built = manifest
    assert trees.read_manifest(path, 7, ["tmpfs"], CACHES, [CELL]) == ([built], DESCRIBED)


@pytest.mark.parametrize(
    "seed, targets, caches, cells, why",
    [
        (8, ["tmpfs"], CACHES, [CELL], "seed 7, not 8"),
        (
            7,
            ["tmpfs"],
            {**CACHES, "L2": {"bytes": 1 << 21, "shared_with": "4,10"}},
            [CELL],
            "caches",
        ),
        (7, ["tmpfs"], CACHES, [CELL, OTHER_CELL], "other cells"),
    ],
)
def test_trees_built_differently_are_refused(
    manifest: tuple[Path, trees.Built],
    seed: int,
    targets: list[str],
    caches: dict,
    cells: list[trees.Cell],
    why: str,
) -> None:
    path, _ = manifest
    with pytest.raises(SystemExit, match=why):
        trees.read_manifest(path, seed, targets, caches, cells)


def test_a_tree_rebuilt_since_is_refused(manifest: tuple[Path, trees.Built]) -> None:
    path, built = manifest
    first = Path(built.root) / built.file
    # The same name, but a new file. It is made before the old one goes, so it
    # can't get the old one's inode number.
    replacement = first.with_name("new")
    replacement.touch()
    replacement.replace(first)
    with pytest.raises(SystemExit, match="no longer reaches"):
        trees.read_manifest(path, 7, ["tmpfs"], CACHES, [CELL])


def test_trees_sized_on_another_cpu_with_caches_of_the_same_size_are_accepted(
    manifest: tuple[Path, trees.Built],
) -> None:
    # The session reads the caches of the CPU bench pins to, and syscalls, run
    # outside bench mode, those of another CPU. Only the CPUs sharing each
    # cache differ.
    path, built = manifest
    elsewhere = {name: {**cache, "shared_with": "0,6"} for name, cache in CACHES.items()}
    assert trees.read_manifest(path, 7, ["tmpfs"], elsewhere, [CELL]) == ([built], DESCRIBED)


def test_cells_with_symlinks_and_dotdots_share_a_tree_and_open_their_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(trees.TARGETS, "tmpfs", tmp_path)
    plain = trees.Cell(6, trees.WorkingSet.HALF_L2)
    linked = trees.Cell(6, trees.WorkingSet.HALF_L2, symlinks=3)
    back = trees.Cell(6, trees.WorkingSet.HALF_L2, dotdots=2)
    caches = {"L2": {"bytes": 200 * trees.BYTES_PER_DENTRY}}
    with ExitStack() as stack:
        built, _ = trees.build([plain, linked, back], ["tmpfs"], caches, 1, stack)
        assert len({b.root for b in built}) == 1
        for b in built:
            requests = b.requests.read_bytes().decode().split("\0")[:-1]
            assert len(requests) == b.n_requests and requests[0] == b.request
            st = os.stat(f"{b.root}/{b.request}")
            assert (st.st_dev, st.st_ino) == b.expected
            for r in requests:
                parts = r.split("/")
                prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
                links = sum(os.path.islink(f"{b.root}/{p}") for p in prefixes)
                assert (links, parts.count("..")) == (b.cell.symlinks, b.cell.dotdots)


@pytest.mark.parametrize(
    "wrong, why",
    [
        # Every request asks for the same file.
        (lambda request, files: lambda self, file: request(self, files[0]), "doesn't reach"),
        # Each request asks for its own file, by its plain path.
        (lambda request, files: lambda self, file: file, "goes through 0 symlinks"),
    ],
)
def test_a_request_that_isnt_what_its_cell_says_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wrong, why: str
) -> None:
    monkeypatch.setitem(trees.TARGETS, "tmpfs", tmp_path)
    caches = {"L2": {"bytes": 200 * trees.BYTES_PER_DENTRY}}
    cell = trees.Cell(6, trees.WorkingSet.HALF_L2, symlinks=3)
    shape = forest.shape_for(6, cell.entries(caches))
    _, files = forest.generate(shape, 1)
    monkeypatch.setattr(forest.Route, "request", wrong(forest.Route.request, files))
    with ExitStack() as stack, pytest.raises(SystemExit, match=why):
        trees.build([cell], ["tmpfs"], caches, 1, stack)
