"""This module checks that a benchmark is running in bench mode, and describes
the machine for the results file.

tools/benchmode sets up bench mode, and `benchmode run` starts a command
inside the cgroup paths-bench, which can use only the CPUs benchmode set
aside. A process can be in that cgroup only if benchmode put it there, so
being in the cgroup is the check.

Like benchmode, this module works only on Linux."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

CGROUP_NAME = "paths-bench"

# The speed every session's CPU must run at, in kHz, kept in harness/BENCH_KHZ,
# which tools/benchmode reads too, to fix the CPUs at it. With turbo off, a CPU
# would otherwise run at the base frequency its firmware guarantees, and the
# firmware on the laptop this study runs on moves that between 3.2 and 2.6 GHz
# as the machine cools and heats up. Strategies' ratios to each other may
# depend on the speed, so sessions are only comparable at one. Another machine
# needs another value.
BENCH_KHZ = int(Path(__file__).with_name("BENCH_KHZ").read_text())

# The fields of pyperf's metadata that describe the machine a benchmark ran on.
# cpu_affinity appears only when this process may not use every CPU.
PYPERF_FIELDS = (
    "hostname",
    "platform",
    "cpu_model_name",
    "cpu_count",
    "cpu_affinity",
    "cpu_config",
    "cpu_freq",
    "cpu_temp",
    "load_avg_1min",
    "runnable_threads",
    "aslr",
)


def utc_now() -> str:
    """Return the time now in UTC, to the second, in ISO 8601 form, such as
    2026-11-23T20:56:06Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_bench_cgroup() -> bool:
    """Return whether this process is in the cgroup paths-bench."""
    try:
        cgroup = Path("/proc/self/cgroup").read_text().strip()
    except OSError:
        return False
    return cgroup == f"0::/{CGROUP_NAME}"


def cpu_list(text: str) -> list[int]:
    """Return the CPUs a kernel CPU list such as "4-5,10-11" names."""
    cpus = []
    for part in text.strip().split(","):
        lo, _, hi = part.partition("-")
        cpus += range(int(lo), int(hi or lo) + 1)
    return cpus


def bench_cpu() -> int:
    """Return the CPU a benchmark in bench mode pins itself to: the lowest of
    the CPUs bench mode set aside for the cgroup paths-bench. Bench mode must
    be on."""
    path = Path("/sys/fs/cgroup") / CGROUP_NAME / "cpuset.cpus.effective"
    return min(cpu_list(path.read_text()))


def platform_profile() -> str | None:
    """Return the firmware's power profile, such as "balanced", or None if
    this machine doesn't have one."""
    try:
        return Path("/sys/firmware/acpi/platform_profile").read_text().strip()
    except OSError:
        return None


def wrong_speed(conditions: dict) -> str | None:
    """Return why a CPU in conditions, as harness.bench reads them, doesn't
    run at BENCH_KHZ, or None if it does. It does if its limit is BENCH_KHZ
    and the firmware guarantees at least that."""
    limit, base = conditions["max_khz"], conditions["base_khz"]
    if limit is None or base is None:
        return "this machine doesn't report the CPU's limit and base frequency"
    if limit != BENCH_KHZ:
        return f"the CPU's limit is {limit / 1e6:g} GHz, not {BENCH_KHZ / 1e6:g} GHz"
    if base < BENCH_KHZ:
        return f"the firmware guarantees only {base / 1e6:g} GHz, not {BENCH_KHZ / 1e6:g} GHz"
    return None


def _pyperf_commit() -> dict:
    """Return the repository and commit pyperf was installed from. pyperf's own
    metadata gives only its version number, which doesn't change between
    releases. Return an empty dictionary if pyperf wasn't installed from git."""
    direct = importlib.metadata.distribution("pyperf").read_text("direct_url.json")
    url = json.loads(direct) if direct else {}
    if "vcs_info" not in url:
        return {}
    return {"url": url["url"], "commit": url["vcs_info"]["commit_id"]}


# The units Linux uses for cache sizes in sysfs.
_SIZE_UNITS = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}


def caches(cpu: int) -> dict[str, dict]:
    """Return the data caches a CPU uses, by name (L1d, L2, L3), each with its
    size in bytes and the CPUs that share it. A CPU uses only its own slice of
    a split L3, and sysfs gives that slice. Return an empty dictionary if
    sysfs doesn't describe the CPU's caches."""
    out = {}
    for index in sorted(Path(f"/sys/devices/system/cpu/cpu{cpu}/cache").glob("index[0-9]*")):
        try:
            level = int((index / "level").read_text())
            kind = (index / "type").read_text().strip()
            size = (index / "size").read_text().strip()
            shared = (index / "shared_cpu_list").read_text().strip()
        except (OSError, ValueError):
            continue
        if kind == "Instruction":
            continue
        unit = _SIZE_UNITS.get(size[-1:], 1)
        number = size[:-1] if size[-1:] in _SIZE_UNITS else size
        name = f"L{level}d" if kind == "Data" else f"L{level}"
        out[name] = {"bytes": int(number) * unit, "shared_with": shared}
    return out


def describe(pinned: bool) -> dict:
    """Describe the machine for the results file. Pass pinned=True only when
    the run is in bench mode.

    Most of the description comes from pyperf's collect_metadata, for the CPUs
    this process may run on, keeping only the fields in PYPERF_FIELDS. To that
    it adds the time, whether the run was pinned, the kernel command line,
    which shows the rcu_nocbs= setting bench mode depends on, and the commit
    pyperf came from."""
    time = utc_now()
    cpus = ",".join(map(str, sorted(os.sched_getaffinity(0))))
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "metadata.json"
        subprocess.run(
            [sys.executable, "-m", "pyperf", "collect_metadata", "--affinity", cpus, "-o", out],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        metadata = json.loads(out.read_text())["metadata"]
    return {
        "time": time,
        "pinned": pinned,
        "cmdline": Path("/proc/cmdline").read_text().strip(),
        "pyperf": _pyperf_commit(),
        **{field: metadata[field] for field in PYPERF_FIELDS if field in metadata},
    }


def require_bench_mode(unpinned: bool) -> dict:
    """Stop the run, and explain why, if this process isn't in bench mode. An
    unpinned run goes ahead anyway. Either way, return the description of the
    machine for the results file."""
    if unpinned:
        return describe(pinned=False)
    if not in_bench_cgroup():
        raise SystemExit(
            f"This process isn't in the cgroup {CGROUP_NAME}, so it isn't in bench mode. "
            "Start bench mode with 'tools/benchmode on' and run under "
            "'tools/benchmode run -- ...', or pass --unpinned to time anyway "
            "and mark the results as unpinned."
        )
    return describe(pinned=True)
