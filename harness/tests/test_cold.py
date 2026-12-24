"""Tests of the cold-cache harness's trees and image, and of how it reads the
mount table and the block devices' counts. Mounting the image needs root, so
the tests leave that to CI, which runs the harness itself."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from harness import cold


def directories_on_path(root: Path, request: str) -> list[tuple[int, int]]:
    """Return the device and inode of each directory request goes through
    below root."""
    parts = request.split("/")[:-1]
    return [
        ((st := (root / "/".join(parts[: i + 1])).stat()).st_dev, st.st_ino)
        for i in range(len(parts))
    ]


def test_each_request_goes_through_depth_directories_to_a_file(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    requests = cold.build_chains(root, 5, 3)
    assert len(requests) == 3
    for request in requests:
        assert (root / request).is_file()
        assert len(directories_on_path(root, request)) == 5


def test_chains_share_no_directory(tmp_path: Path) -> None:
    # If two chains shared a directory, the second to look it up in a pass
    # would find it cached, and that lookup wouldn't be cold.
    root = tmp_path / "tree"
    requests = cold.build_chains(root, 4, 10)
    seen: set[tuple[int, int]] = set()
    for request in requests:
        mine = set(directories_on_path(root, request))
        assert not mine & seen
        seen |= mine


def test_the_fingerprint_changes_when_any_entry_moves(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    requests = cold.build_chains(root, 3, 4)
    trees = {3: (root, requests)}
    before = cold.fingerprint(trees)
    assert cold.fingerprint(trees) == before
    # Rebuilding the last chain's last directory gives it a new inode.
    last = root / requests[-1]
    last.unlink()
    last.parent.rmdir()
    (tmp_path / "elsewhere").mkdir()  # so the new directory can't reuse the inode
    last.parent.mkdir()
    last.write_bytes(b"x")
    assert cold.fingerprint(trees) != before


DUMPE2FS = shutil.which("dumpe2fs", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin")


def superblock(image: Path) -> dict[str, str]:
    assert DUMPE2FS
    out = subprocess.run([DUMPE2FS, "-h", str(image)], capture_output=True, text=True).stdout
    return dict(line.split(":", 1) for line in out.splitlines() if ":" in line)


@pytest.mark.skipif(DUMPE2FS is None, reason="e2fsprogs isn't installed")
def test_the_image_takes_its_settings_from_the_repository_not_the_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A machine's own settings, which the image must not pick up.
    machine = tmp_path / "machine.conf"
    machine.write_text("[defaults]\n\tinode_size = 128\n\thash_alg = tea\n")
    monkeypatch.setenv("MKE2FS_CONFIG", str(machine))
    image = tmp_path / "cold.img"
    cold.make_image(image)
    sb = {k: v.strip() for k, v in superblock(image).items()}
    conf = cold.MKE2FS_CONF.read_text()
    features = conf.split("features = ")[-1].split()[0].split(",")
    base = conf.split("base_features = ")[1].split()[0].split(",")
    assert set(sb["Filesystem features"].split()) == set(features + base)
    assert sb["Inode size"] == "256"
    assert sb["Default directory hash"] == "half_md4"
    assert sb["Filesystem UUID"] == sb["Directory Hash Seed"] == cold.FS_UUID
    assert sb["Filesystem state"] == "clean"


MOUNTINFO = (
    "22 1 259:6 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p6 rw,errors=remount-ro\n"
    "36 22 7:0 / /mnt/paths-cold rw,nosuid,nodev,noexec,noatime shared:300 - ext4 /dev/loop0 rw\n"
    "37 36 7:0 / /mnt/paths-cold rw,nosuid,nodev,noexec,noatime shared:301 - ext4 /dev/loop0 rw\n"
)


def test_stacked_mounts_are_each_listed() -> None:
    found = cold.mounts_at(MOUNTINFO, "/mnt/paths-cold")
    assert len(found) == 2
    assert {m["device"] for m in found} == {"7:0"}


def test_read_counts_are_the_reads_and_sectors_fields() -> None:
    # The first fields of a block device's stat file: reads completed, reads
    # merged, sectors read, then the time spent reading and the writes.
    line = "   17542        3   140336     9645   120334   ...\n"
    assert cold.read_counts(line.replace("...", "0 0 0 0 0 0 0 0 0 0 0 0")) == {
        "ios": 17542,
        "sectors": 140336,
    }
