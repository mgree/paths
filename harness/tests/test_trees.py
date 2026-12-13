"""Tests of the manifest that lets harness.bench and harness.syscalls run on
trees harness.session built: they get back the trees that were written, and
refuse trees that aren't the ones they would have built, or that changed
since."""

from pathlib import Path

import pytest
from harness import trees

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
        "tmpfs", CELL, str(root), cwd, FILES[0], (st.st_dev, st.st_ino), requests, len(FILES)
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
    first = Path(built.root) / built.request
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
