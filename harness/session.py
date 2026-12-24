"""This module makes a whole benchmark session with one command: it checks
the strategies' correctness, times them, counts their system calls, and says
whether the timing qualifies. Its files share one timestamp:

    results/raw/check-<time>.jsonl     runner.check
    results/raw/trees-<time>.json      the trees, as trees.write_manifest describes them
    results/raw/bench-<time>.jsonl     harness.bench, using that check and those trees
    results/raw/syscalls-<time>.jsonl  harness.syscalls, on the same trees

    python -m harness.session [--runs N] [--seed N] [--sweeps FILE]

It times and counts the cells of sweeps.toml, unless --sweeps names another
file, such as harness/path-sweeps.toml.

With --cold, it times strategies on cold caches instead, with harness.cold,
which makes its own trees and needs no correctness checks. It runs it twice:
with the image read from the disk, and then with it read from the page cache,
which measures the kernel's work on a miss without the disk's latency:

    results/raw/cold-<time>.jsonl           harness.cold
    results/raw/cold-buffered-<time>.jsonl  harness.cold --buffered

It asks for sudo's password once, at the start, and renews sudo's timestamp
every minute until it ends, so that bench mode can be turned on and off, and
the timing started in it, without asking again hours later. sudo keeps a
timestamp for each terminal, so the session must stay in the one it started
in.

It turns bench mode on first, and turns it off at the end, even if a step
failed, including turning it on, which can fail partway. If turning it off
fails, the session fails. The correctness checks run outside bench mode's cgroup, on the CPUs it
leaves to everything else, and so does the counting, which needs no quiet
machine. Only the timing runs inside. It refuses to start if bench mode is
already on, since it would then turn off bench mode that someone else turned
on.

The session builds the trees itself, once, after the correctness checks, and
gives them to both the timing and the counting, so they run on the same
trees and requests, and ext4's trees are written only once. It sizes them
for the caches of the CPU the timing pins itself to, and removes them at the
end. Each session builds its trees from its own seed, chosen at random unless
--seed gives one, so that sessions together cover more than one tree. The
headers record the seed.

harness.bench stops as soon as the CPU isn't at the speed bench mode fixes it
at, which ends the session: it could no longer qualify.

The tree must be clean, because harness.bench marks a session from a dirty
tree, and its results can't be traced to a commit. The files go in
results/raw; copy the ones worth keeping to results/sessions."""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
import threading
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path

from harness import results, system, trees
from protocol import client

BENCHMODE = str(client.REPO / "tools" / "benchmode")
CGROUP = Path("/sys/fs/cgroup") / system.CGROUP_NAME
# How often to renew sudo's timestamp, well within its shortest usual timeout.
RENEW_SECONDS = 60

Run = Callable[[list[str]], int]
Trees = Callable[[Path, int, Path], AbstractContextManager[None]]


def run(command: list[str]) -> int:
    """Run command from the repository root and return its exit status."""
    print(f"$ {' '.join(command)}", file=sys.stderr)
    return subprocess.run(command, cwd=client.REPO).returncode


@contextmanager
def shared_trees(manifest: Path, seed: int, sweeps_file: Path) -> Generator[None]:
    """Build the trees of every cell of the sweeps in sweeps_file on every
    target, from seed, sized for the caches of the CPU bench mode pins the
    timing to, and describe them in manifest. Remove them on leaving."""
    sweeps = trees.load_sweeps(sweeps_file)
    cells = list(dict.fromkeys(c for cs in sweeps.values() for c in cs))
    targets = list(trees.TARGETS)
    caches = system.caches(system.bench_cpu())
    with ExitStack() as stack:
        built, described = trees.build(cells, targets, caches, seed, stack)
        trees.write_manifest(manifest, seed, targets, caches, cells, built, described)
        yield


@contextmanager
def sudo_kept_alive() -> Generator[None]:
    """Ask for sudo's password now, then renew its timestamp every
    RENEW_SECONDS until leaving."""
    if subprocess.run(["sudo", "-v"]).returncode != 0:
        sys.exit("sudo didn't accept the password.")
    stop = threading.Event()

    def renew() -> None:
        while not stop.wait(RENEW_SECONDS):
            subprocess.run(["sudo", "-n", "-v"], stdin=subprocess.DEVNULL, capture_output=True)

    renewer = threading.Thread(target=renew, daemon=True)
    renewer.start()
    try:
        yield
    finally:
        stop.set()
        renewer.join()


def session(
    stamp: str,
    runs: int,
    seed: int,
    sweeps_file: Path,
    run: Run = run,
    build_trees: Trees = shared_trees,
) -> int:
    """Make the session whose files are named with stamp, of the sweeps in
    sweeps_file, on trees built from seed, and return the exit status: 0 if
    every step succeeded and the timing qualifies."""
    python = sys.executable
    check = results.RESULTS / f"check-{stamp}.jsonl"
    manifest = results.RESULTS / f"trees-{stamp}.json"
    timed = results.RESULTS / f"bench-{stamp}.jsonl"
    counts = results.RESULTS / f"syscalls-{stamp}.jsonl"
    on_trees = [
        "--no-build", "--seed", str(seed), "--sweeps", str(sweeps_file), "--trees", str(manifest),
    ]  # fmt: skip
    steps = [
        [
            BENCHMODE, "run", "--",
            python, "-m", "harness.bench", *on_trees, "--runs", str(runs),
            "--check", str(check), "--out", str(timed),
        ],
        [python, "-m", "harness.syscalls", *on_trees, "--out", str(counts)],
    ]  # fmt: skip
    ok = False
    # benchmode on can fail after it has changed some of the machine's
    # settings, so off runs even then, and undoes whatever on did.
    try:
        if (
            run([BENCHMODE, "on"]) == 0
            and run([python, "-m", "runner.check", "--out", str(check)]) == 0
        ):
            with build_trees(manifest, seed, sweeps_file):
                ok = all(run(command) == 0 for command in steps)
    finally:
        if run([BENCHMODE, "off"]) != 0:
            print(
                "Bench mode may still be on; turn it off with 'tools/benchmode off'.",
                file=sys.stderr,
            )
            ok = False
    if not ok:
        return 1
    return run([python, "-m", "harness.qualify", str(timed)])


def cold_session(stamp: str, run: Run = run) -> int:
    """Make the cold-cache session whose files are named with stamp, and
    return the exit status: 0 if every step succeeded."""
    cold = [sys.executable, "-m", "harness.cold"]
    steps = [
        [
            BENCHMODE, "run", "--cold", "--",
            *cold, "--out", str(results.RESULTS / f"cold-{stamp}.jsonl"),
        ],
        [
            BENCHMODE, "run", "--cold", "--", *cold, "--buffered",
            "--out", str(results.RESULTS / f"cold-buffered-{stamp}.jsonl"),
        ],
    ]  # fmt: skip
    ok = False
    # As in session, off runs even if on failed, and undoes whatever on did;
    # it also unmounts harness.cold's image if harness.cold couldn't.
    try:
        ok = run([BENCHMODE, "on"]) == 0 and all(run(command) == 0 for command in steps)
    finally:
        if run([BENCHMODE, "off"]) != 0:
            print(
                "Bench mode may still be on; turn it off with 'tools/benchmode off'.",
                file=sys.stderr,
            )
            ok = False
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description="Check, time and count every strategy, with one timestamp for all the files."
    )
    p.add_argument("--runs", type=int, default=3, help="runs per strategy, cell and target")
    p.add_argument(
        "--seed", type=int, help="the seed the trees are built from (default: chosen at random)"
    )
    p.add_argument(
        "--sweeps",
        type=Path,
        default=trees.SWEEPS,
        help=f"the sweeps to run (default {trees.SWEEPS})",
    )
    p.add_argument(
        "--cold", action="store_true", help="time strategies on cold caches (harness.cold) instead"
    )
    args = p.parse_args(argv)
    # The steps run from the repository root, so they need the full path. A
    # mistake in the file should stop the session now, not after the checks.
    sweeps_file = args.sweeps.resolve()
    trees.load_sweeps(sweeps_file)
    if results.git("status", "--porcelain"):
        sys.exit("The tree has uncommitted changes; commit them first.")
    if CGROUP.exists():
        sys.exit("Bench mode is already on; turn it off with 'tools/benchmode off' first.")
    seed = args.seed if args.seed is not None else random.randrange(1, 1_000_000)
    stamp = system.utc_now().replace("-", "").replace(":", "")
    if args.cold:
        print(f"cold session {stamp}", file=sys.stderr)
    else:
        print(f"session {stamp}, trees from seed {seed}", file=sys.stderr)
    results.RESULTS.mkdir(parents=True, exist_ok=True)
    with sudo_kept_alive():
        if args.cold:
            status = cold_session(stamp)
        else:
            status = session(stamp, args.runs, seed, sweeps_file)
    sys.exit(status)


if __name__ == "__main__":
    main()
