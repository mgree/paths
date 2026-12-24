"""This module times strategies on cold caches: each measured pass starts with
none of its tree's directories in the kernel's caches, so every lookup reads
from the block device. It writes the results to a JSONL file.

The trees live on an ext4 filesystem of their own, in the image file
build/cold.img, which this module makes at the start and deletes at the end.
tools/benchmode attaches the image to a loop device and mounts it at
build/cold (cold-on), remounts it (cold-remount), and unmounts and detaches it
(cold-off), all as root. Inside benchmode run --cold, this module asks the
helper that run starts for each of these, through the FIFOs it names in
BENCHMODE_COLD_HELPER; elsewhere, it runs benchmode through sudo. Unmounting a filesystem evicts its
dentries, inodes and cached blocks, so a remount makes its trees cold again,
and nothing else on the machine is disturbed.

By default the loop device uses direct I/O, so reads after a remount go to the
disk that holds the image. With --buffered, they come from the image file's
pages in the page cache instead, so a pass measures the kernel's work on a
miss without the disk's latency. Before each remount this module then reads
the whole image, so that its pages are all in memory, and it records the reads
the disk holding the image saw during each pass, which should then be none.

mkfs.ext4 makes the image with the settings in mke2fs.conf, not the
machine's, and with a fixed UUID and directory hash seed, so that the same
trees built in the same order get the same layout on any machine. The header
records a fingerprint of that layout, a hash of every directory's and file's
inode number, so two sessions can be checked to have run on the same layout.

Each depth gets a tree of chains: the request for chain c is
cNNNN/d/d/.../f, with depth directories in all, ending in a file. Chains share
no directory, so a pass, which makes one call for each chain, finds every
directory on every request's path cold. The trees are built in one go, so the
inodes of one chain sit next to each other in ext4's inode tables, and reading
one inode often brings in the next. That is the best case for a cold lookup: a
tree that grew over time would have its inodes further apart, and would read
more blocks per lookup. Every strategy reads the same blocks, so this changes
what a lookup costs, not how strategies compare.

Each round remounts the filesystem once for each depth and strategy, so a
strategy never finds blocks another strategy read. After a remount, it reads
the root directory, which every request starts in. Then it runs the strategy
twice in the protocol's time mode, one pass each and no warm-up: a cold pass,
then a warm one on the same requests. Each pass is a separate driver process,
which exits before the next remount, since a driver holds the root open. The
order of the strategies rotates from round to round.

Run it inside bench mode, as harness.bench is, or with --unpinned:

    tools/benchmode run --cold -- .venv/bin/python -m harness.cold

or let harness.session --cold turn bench mode on and off around it. Run with
--unpinned, outside bench mode, it uses sudo instead: it asks for sudo's
password at the start if sudo needs one, and keeps sudo's timestamp fresh
until it ends.

The file starts with a header and ends with an end record. Each pass gets one
record. The program exits with status 1 if any pass failed."""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, nullcontext
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import TextIO

from harness import results, system
from harness.bench import conditions, pin_to_one_cpu
from protocol import client

# tools/benchmode mounts the image at its path without .img.
IMAGE = client.REPO / "build" / "cold.img"
MOUNT = IMAGE.with_suffix("")
BENCHMODE = str(client.REPO / "tools" / "benchmode")
# Where benchmode run --cold says its helper's FIFOs are.
HELPER = "BENCHMODE_COLD_HELPER"
# The helper's name for each benchmode command this module needs.
HELPER_ACTIONS = {
    ("cold-on",): "on",
    ("cold-on", "--buffered"): "on-buffered",
    ("cold-remount",): "remount",
    ("cold-off",): "off",
}
# How long the helper may take to start, and to mount or unmount the image.
HELPER_TIMEOUT = timedelta(minutes=2)
# How often to look for a helper that hasn't started yet, in seconds.
HELPER_POLL = 0.05
IMAGE_BYTES = 1 << 30
MKE2FS_CONF = Path(__file__).with_name("mke2fs.conf")
# The image's UUID, which also seeds the hash ext4 orders directory entries
# by, and spreads top-level directories over block groups with.
FS_UUID = "8c1a5f0e-3b4d-4e7a-9f21-6d0c2b7a1e55"
DEPTHS = (4, 16, 64)
# How many chains each depth's tree has, and so how many calls a pass makes.
REQUESTS = 200
ROUNDS = 30

# A cold call reads a block or two for each directory on its path, which takes
# tens of microseconds each on an SSD; this allows far more.
TIMEOUT_PER_CALL = timedelta(milliseconds=50)
TIMEOUT_MARGIN = timedelta(seconds=30)
ONCE_TIMEOUT = timedelta(seconds=30)
NO_WARMUP = timedelta(0)

# How much of the image to read at a time when bringing it into memory.
READ_CHUNK = 1 << 24


def chain_request(chain: int, depth: int) -> str:
    """Return the request for chain: depth directories, then the file f."""
    return "/".join([f"c{chain:04d}", *["d"] * (depth - 1), "f"])


def build_chains(root: Path, depth: int, chains: int) -> list[str]:
    """Make chains of depth directories each in root, which must not exist
    yet, one chain after another, and return their requests."""
    root.mkdir(parents=True)
    requests = [chain_request(c, depth) for c in range(chains)]
    for request in requests:
        file = root / request
        file.parent.mkdir(parents=True)
        file.write_bytes(b"x")
    return requests


def fingerprint(trees: dict[int, tuple[Path, list[str]]]) -> str:
    """Return a hash of where each tree's entries are: the inode number of
    every directory and file on every request's path, by depth and request.
    The same trees with the same layout give the same hash, wherever they are
    mounted."""
    h = hashlib.sha256()
    for depth, (root, requests) in sorted(trees.items()):
        for request in requests:
            parts = request.split("/")
            inodes = [(root / "/".join(parts[: i + 1])).lstat().st_ino for i in range(len(parts))]
            h.update(f"{depth} {request} {' '.join(map(str, inodes))}\n".encode())
    return h.hexdigest()


def mkfs() -> str:
    """Return the path of mkfs.ext4, which is in sbin, which a user's PATH may
    not include."""
    found = shutil.which("mkfs.ext4", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin")
    if found is None:
        raise SystemExit("mkfs.ext4 isn't installed; it comes with e2fsprogs.")
    return found


def make_image(path: Path) -> dict:
    """Make an empty ext4 filesystem in a new image file at path, owned by
    this user, and return a description of how it was made for the header."""
    with open(path, "wb") as f:
        f.truncate(IMAGE_BYTES)
    command = [
        mkfs(), "-q", "-F", "-t", "ext4", "-U", FS_UUID,
        "-E", f"root_owner={os.getuid()}:{os.getgid()},hash_seed={FS_UUID}", str(path),
    ]  # fmt: skip
    env = {**os.environ, "MKE2FS_CONFIG": str(MKE2FS_CONF)}
    done = subprocess.run(command, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"mkfs.ext4 failed: {done.stderr.strip()}")
    # mkfs.ext4 -V prints its version on standard error.
    version = subprocess.run([command[0], "-V"], capture_output=True, text=True).stderr
    return {
        "bytes": IMAGE_BYTES,
        "uuid": FS_UUID,
        "mkfs": version.splitlines()[0] if version else None,
        "command": command[1:-1],
        "config_sha256": hashlib.sha256(MKE2FS_CONF.read_bytes()).hexdigest(),
    }


def benchmode(*args: str) -> None:
    """Run tools/benchmode with args as root: through the helper of benchmode
    run --cold, if this process runs inside one, or else through sudo, without
    letting sudo ask for a password. Stop the program if it fails."""
    helper = os.environ.get(HELPER)
    if helper:
        reply = ask_helper(Path(helper), HELPER_ACTIONS[args], HELPER_TIMEOUT)
        if reply != "ok":
            raise SystemExit(f"benchmode {' '.join(args)} failed: {reply}")
        return
    done = subprocess.run(["sudo", "-n", BENCHMODE, *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"benchmode {' '.join(args)} failed: {done.stderr.strip()}")


def ask_helper(directory: Path, action: str, timeout: timedelta) -> str:
    """Ask the helper serving the FIFOs in directory to do action, and return
    its reply: ok, or error and why. Stop the program if the helper isn't
    there, or doesn't reply within timeout."""
    deadline = monotonic() + timeout.total_seconds()
    # The reply FIFO is open before the request goes, so the helper never
    # waits for a reader. Opening it without blocking succeeds at once.
    reply = os.open(directory / "reply", os.O_RDONLY | os.O_NONBLOCK)
    try:
        # The helper holds the request FIFO open while it runs, so opening it
        # without blocking fails with ENXIO only until the helper has started,
        # which benchmode doesn't wait for, or once it has gone.
        while True:
            try:
                request = os.open(directory / "request", os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as e:
                if e.errno != errno.ENXIO or monotonic() > deadline:
                    raise SystemExit(
                        f"benchmode's cold helper isn't running: {e.strerror}"
                    ) from None
                time.sleep(HELPER_POLL)
        try:
            os.write(request, f"{action}\n".encode())
        finally:
            os.close(request)
        poller = select.poll()
        poller.register(reply, select.POLLIN)
        data = b""
        while not data.endswith(b"\n"):
            left = deadline - monotonic()
            if left <= 0 or not poller.poll(left * 1000):
                raise SystemExit(f"benchmode's cold helper didn't answer {action} in time")
            chunk = os.read(reply, 4096)
            if not chunk:  # the helper closed the reply without finishing it
                break
            data += chunk
    finally:
        os.close(reply)
    return data.decode(errors="replace").strip()


_OCTAL = re.compile(r"\\([0-7]{3})")


def _unescape(field: str) -> str:
    """Return a path from /proc/self/mountinfo, where a space, tab, newline
    or backslash is written as a backslash and three octal digits."""
    return _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), field)


def mounts_at(mountinfo: str, mountpoint: str) -> list[dict]:
    """Return each mount at mountpoint, in the order mountinfo lists them.
    More than one means mounts stacked on each other."""
    found = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 10 or _unescape(fields[4]) != mountpoint:
            continue
        dash = fields.index("-", 6)
        found.append(
            {
                "device": fields[2],
                "options": fields[5],
                "fstype": fields[dash + 1],
                "source": _unescape(fields[dash + 2]),
                "superoptions": fields[dash + 3],
            }
        )
    return found


def read_counts(stat_line: str) -> dict[str, int]:
    """Return the reads a block device has completed and the sectors they
    read, from its stat file in sysfs."""
    fields = stat_line.split()
    return {"ios": int(fields[0]), "sectors": int(fields[2])}


def device_reads(device: str) -> dict[str, int]:
    """Return read_counts for the block device numbered device (major:minor)."""
    return read_counts(Path(f"/sys/dev/block/{device}/stat").read_text())


def difference(after: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    return {k: after[k] - before[k] for k in after}


def _device_number(st: os.stat_result) -> str:
    return f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"


class ColdFilesystem:
    """The filesystem the trees live on, mounted at mountpoint by benchmode
    cold-on: it remounts it, and reads the counts of the devices a pass reads
    from."""

    def __init__(self, mountpoint: Path) -> None:
        self.mountpoint = mountpoint
        self.mount = self._only_mount()
        self.device = self.mount["device"]
        loop = Path(f"/sys/dev/block/{self.device}/loop")
        self.image: Path | None = None
        self.direct_io: bool | None = None
        # The device that holds a loop device's image.
        self.outer: str | None = None
        if loop.exists():
            self.image = Path((loop / "backing_file").read_text().strip())
            self.direct_io = (loop / "dio").read_text().strip() == "1"
            self.outer = _device_number(self.image.stat())

    def _only_mount(self) -> dict:
        target = os.path.realpath(self.mountpoint)
        found = mounts_at(Path("/proc/self/mountinfo").read_text(), target)
        if len(found) != 1:
            # With mounts stacked, unmounting removes only the top one, and
            # the filesystem stays alive under it, so nothing would be evicted.
            raise SystemExit(f"{target} has {len(found)} filesystems mounted, not 1.")
        return found[0]

    def describe(self) -> dict:
        """Return a description of the filesystem for the header."""
        name = Path(f"/sys/dev/block/{self.device}").resolve().name
        readahead = Path(f"/sys/fs/ext4/{name}/inode_readahead_blks")
        loop = None
        if self.image is not None:
            loop = {
                "image": str(self.image),
                "image_bytes": self.image.stat().st_size,
                "direct_io": self.direct_io,
                "outer_device": self.outer,
            }
        return {
            "mountpoint": str(self.mountpoint),
            **self.mount,
            "kernel_name": name,
            "inode_readahead_blks": (int(readahead.read_text()) if readahead.exists() else None),
            "loop": loop,
        }

    def remount(self) -> float:
        """Make the filesystem cold: bring a buffered loop device's image into
        memory, then unmount and mount the filesystem. Return how long the
        unmount and mount took, in seconds."""
        if self.image is not None and not self.direct_io:
            with open(self.image, "rb", buffering=0) as f:
                while f.read(READ_CHUNK):
                    pass
        start = time.perf_counter()
        benchmode("cold-remount")
        took = time.perf_counter() - start
        self._only_mount()
        return took

    def reads(self) -> tuple[dict[str, int], dict[str, int] | None]:
        """Return read_counts for the filesystem's device, and for the device
        holding its image if it is a loop device."""
        return device_reads(self.device), device_reads(self.outer) if self.outer else None


def check(
    drivers: list[client.Driver],
    strategies: dict[str, list[client.StrategyInfo]],
    roots: dict[int, Path],
    requests: dict[int, list[str]],
    cwd: Path,
) -> list[str]:
    """Make one call with each strategy on each depth's first request.
    Return a line for each call that didn't open that request's file."""
    failed = []
    for depth, root in roots.items():
        st = (root / requests[depth][0]).stat()
        for d in drivers:
            for s in strategies[d.name]:
                run = client.once(
                    d.command, s.name, "read", str(root), requests[depth][0],
                    cwd=cwd, timeout=ONCE_TIMEOUT,
                )  # fmt: skip
                where = f"depth {depth} {d.name}/{s.name}"
                if run.failure:
                    failed.append(f"{where}: {run.failure}")
                elif [(o.ok, o.dev, o.ino) for o in run.outcomes] != [(True, st.st_dev, st.st_ino)]:
                    failed.append(f"{where}: reached {run.outcomes}")
    return failed


def time_cold(
    fs: ColdFilesystem,
    drivers: list[client.Driver],
    strategies: dict[str, list[client.StrategyInfo]],
    roots: dict[int, Path],
    files: dict[int, Path],
    rounds: int,
    cpu: int,
    cwd: Path,
    out: TextIO,
    *,
    any_speed: bool = False,
) -> list[str]:
    """Make rounds rounds. In each, for each depth and strategy, remount fs,
    read the root directory, and make a cold pass and then a warm one, writing
    a record for each. Return a line for each pass that failed. Unless
    any_speed is true, stop the program if the CPU isn't at system.BENCH_KHZ
    before or after a pass."""
    failed = []
    everyone = [(d, s) for d in drivers for s in strategies[d.name]]
    total = rounds * len(roots) * len(everyone) * 2
    done = 0
    for r in range(rounds):
        # The first strategy after a remount is no different from the others,
        # since each has its own remount, but rotating them spreads any drift
        # in the machine within a round evenly too.
        k = r % len(everyone)
        order = everyone[k:] + everyone[:k]
        for depth, root in roots.items():
            n = files[depth].read_bytes().count(b"\0")
            timeout = n * TIMEOUT_PER_CALL + TIMEOUT_MARGIN
            for d, s in order:
                remount_s = fs.remount()
                # Every request starts in the root directory, as a server's
                # requests start in a root it has open, so its blocks are
                # warm for every strategy alike.
                os.listdir(root)
                for cache in ("cold", "warm"):
                    before = conditions(cpu)
                    if not any_speed:
                        _stop_at_wrong_speed(before, done, total)
                    device_before, outer_before = fs.reads()
                    run = client.time(
                        d.command, NO_WARMUP, 1, r + 1, s.name, "read", str(root), files[depth],
                        cwd=cwd, timeout=timeout,
                    )  # fmt: skip
                    device_after, outer_after = fs.reads()
                    after = conditions(cpu)
                    if not any_speed:
                        _stop_at_wrong_speed(after, done, total)
                    reads = {
                        "device": difference(device_after, device_before),
                        "outer": (
                            difference(outer_after, outer_before)
                            if outer_after is not None and outer_before is not None
                            else None
                        ),
                    }
                    results.write_record(
                        out,
                        {
                            "kind": "pass",
                            "round": r,
                            "depth": depth,
                            "driver": d.name,
                            "strategy": s.name,
                            "semantics": s.semantics,
                            "cache": cache,
                            "seed": r + 1,
                            "requests": n,
                            "remount_s": remount_s if cache == "cold" else None,
                            "failure": run.failure,
                            "outcomes": [
                                {
                                    "ok": o.ok,
                                    "label": o.label,
                                    "count": o.count,
                                    "hist": [list(b) for b in o.hist],
                                }
                                for o in run.outcomes
                            ],
                            "time_ns": run.time_ns,
                            "reads": reads,
                            "before": before,
                            "after": after,
                        },
                    )
                    done += 1
                    what = f"round {r} depth {depth} {d.name}/{s.name} {cache}"
                    if run.failure:
                        failed.append(f"{what}: {run.failure}")
                    print(
                        f"[{done}/{total}] {what}: " + (run.failure or _describe(run, reads, n)),
                        file=sys.stderr,
                    )
                    outer = reads["outer"]
                    if fs.direct_io is False and outer and outer["ios"]:
                        print(
                            f"  the disk holding {fs.image} saw {outer['ios']} reads, so the "
                            "pass didn't run on the image's pages in memory alone",
                            file=sys.stderr,
                        )
    return failed


def _describe(run: client.Run, reads: dict, n: int) -> str:
    mean = (run.time_ns or 0) / n / 1e3
    line = f"{mean:.2f} us mean, {reads['device']['ios'] / n:.2f} reads per call"
    if reads["outer"] is not None:
        line += f", {reads['outer']['ios']} on the disk holding the image"
    return line


def _stop_at_wrong_speed(now: dict, done: int, total: int) -> None:
    """Stop the program if the CPU, in conditions now, isn't at
    system.BENCH_KHZ. The records of the passes already made are in the
    results file."""
    why = system.wrong_speed(now)
    if why:
        sys.exit(f"Stopped after {done} of {total} passes: {why}.")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Time every strategy on cold caches.")
    p.add_argument("--unpinned", action="store_true", help="run outside bench mode")
    p.add_argument(
        "--buffered", action="store_true",
        help="serve the image from the page cache, not the disk, so a pass measures misses alone",
    )  # fmt: skip
    p.add_argument("--depth", type=int, action="append", help=f"(repeatable; default {DEPTHS})")
    p.add_argument(
        "--requests", type=int, default=REQUESTS,
        help=f"calls per pass, one for each chain (default {REQUESTS})",
    )  # fmt: skip
    p.add_argument("--rounds", type=int, default=ROUNDS, help=f"(default {ROUNDS})")
    p.add_argument(
        "--driver", action="append", help="time only this driver (repeatable; default: all)"
    )
    p.add_argument("--strategy", action="append", help="time only this strategy (repeatable)")
    p.add_argument("--out", type=Path, help="results file (default: results/raw/cold-<time>.jsonl)")
    p.add_argument("--no-build", action="store_true", help="do not build the drivers first")
    args = p.parse_args(argv)

    started = system.utc_now()
    machine = system.require_bench_mode(args.unpinned)
    pinned_to = pin_to_one_cpu()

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
    strategies = {
        d.name: [
            s for s in offered[d.name]
            if not s.unavailable and (not args.strategy or s.name in args.strategy)
        ]
        for d in drivers
    }  # fmt: skip
    depths = args.depth or list(DEPTHS)

    stamp = started.replace("-", "").replace(":", "")
    out_path = args.out or results.RESULTS / f"cold-{stamp}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Imported here, since harness.session runs this module.
    from harness.session import sudo_kept_alive

    # Inside benchmode run --cold, its helper does what needs root, and sudo
    # isn't wanted: it would ask for the password again.
    needs_sudo = HELPER not in os.environ
    with sudo_kept_alive() if needs_sudo else nullcontext(), ExitStack() as stack:
        # A run that was stopped can leave the image mounted.
        benchmode("cold-off")
        made = make_image(IMAGE)
        stack.callback(remove_image)
        benchmode("cold-on", *(["--buffered"] if args.buffered else []))
        fs = ColdFilesystem(MOUNT)
        roots = {depth: MOUNT / f"depth-{depth}" for depth in depths}
        requests = {depth: build_chains(roots[depth], depth, args.requests) for depth in depths}
        layout = fingerprint({depth: (roots[depth], requests[depth]) for depth in depths})
        # Write the trees out now, so the kernel isn't writing them back to
        # disk in the middle of a pass.
        os.sync()
        # The drivers run from a directory off the cold filesystem, and read
        # their requests from files there too, so that nothing holds the cold
        # filesystem open while it is remounted.
        cwd = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="paths-cold-")))
        files = {}
        for depth in depths:
            files[depth] = cwd / f"requests-depth-{depth}"
            client.write_requests(files[depth], requests[depth])
        failed = check(drivers, strategies, roots, requests, cwd)
        if failed:
            for line in failed:
                print(line, file=sys.stderr)
            sys.exit("A strategy didn't open a tree's file, so nothing was timed.")
        out = stack.enter_context(open(out_path, "x"))
        results.write_record(
            out,
            {
                "kind": "header",
                "started": started,
                "commit": results.git("rev-parse", "HEAD"),
                "dirty": bool(results.git("status", "--porcelain")),
                "machine": machine,
                "pinned_to": pinned_to,
                "image": {**made, "layout": layout},
                "filesystem": fs.describe(),
                "drivers": [
                    results.driver_entry(d, offered[d.name], strategies[d.name]) for d in drivers
                ],
                "options": {"depths": depths, "requests": args.requests, "rounds": args.rounds},
                "trees": {
                    str(depth): {"root": str(roots[depth]), "first": requests[depth][0]}
                    for depth in depths
                },
            },
        )
        failed = time_cold(
            fs, drivers, strategies, roots, files, args.rounds, pinned_to["cpu"], cwd, out,
            any_speed=args.unpinned,
        )  # fmt: skip
        results.write_record(out, {"kind": "end", "finished": system.utc_now()})
    print(out_path)
    if failed:
        print(f"\n{len(failed)} passes failed:", file=sys.stderr)
        for line in failed:
            print(f"  {line}", file=sys.stderr)
        sys.exit(1)


def remove_image() -> None:
    """Unmount the image and detach its loop device, then delete it. If it
    can't be unmounted, keep it, since a loop device would go on holding a
    deleted image, out of sight; benchmode off or cold-off removes it later."""
    benchmode("cold-off")
    IMAGE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
