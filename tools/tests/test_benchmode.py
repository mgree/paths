"""Tests for tools/benchmode, run with --dry-run against a fake kernel command
line and /sys tree, so they need no root and change nothing. They check how
benchmode chooses the CPUs to set aside and limits their speed; only a real run
shows that on, run and off work."""

import os
import pwd
import re
import subprocess
from pathlib import Path

import pytest
from harness import system

BENCHMODE = Path(__file__).resolve().parents[1] / "benchmode"


def fake_sys(root: Path, cores: int = 6, online: str | None = None) -> Path:
    """A /sys tree for a machine with two hyperthreads per core, numbered as
    this project's laptop numbers them: core c has CPUs c and c + cores."""
    sys_ = root / "sys"
    cpu_dir = sys_ / "devices" / "system" / "cpu"
    cpu_dir.mkdir(parents=True)
    (cpu_dir / "online").write_text((online or f"0-{2 * cores - 1}") + "\n")
    for cpu in range(2 * cores):
        core = cpu % cores
        topology = cpu_dir / f"cpu{cpu}" / "topology"
        topology.mkdir(parents=True)
        (topology / "thread_siblings_list").write_text(f"{core},{core + cores}\n")
    cgroup = sys_ / "fs" / "cgroup"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.subtree_control").write_text("cpu memory pids\n")
    return sys_


def benchmode(tmp_path: Path, cmdline: str, *args: str, **env: str):
    sys_ = tmp_path / "sys" if (tmp_path / "sys").exists() else fake_sys(tmp_path)
    (tmp_path / "cmdline").write_text(cmdline + "\n")
    return subprocess.run(
        [str(BENCHMODE), "--dry-run", *args],
        env={
            **os.environ,
            "BENCHMODE_CMDLINE": str(tmp_path / "cmdline"),
            "BENCHMODE_SYS": str(sys_),
            "PYTHON": "python",
            **env,
        },
        capture_output=True,
        text=True,
    )


BOOT = "BOOT_IMAGE=/boot/vmlinuz root=UUID=x ro quiet"


def set_aside(r: subprocess.CompletedProcess[str]) -> str:
    """The CPUs a dry run of on says it sets aside."""
    match = re.search(r"CPUs (\S+) are set aside", r.stdout)
    assert match, r.stdout + r.stderr
    return match.group(1)


@pytest.mark.parametrize("cpus", ["4,5,10,11", "4-5,10-11", "10-11,4,5"])
def test_every_spelling_of_a_cpu_list_sets_aside_the_same_cpus(tmp_path, cpus):
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs={cpus}", "on")
    assert r.returncode == 0, r.stderr
    assert set_aside(r) == "4,5,10,11"
    assert r.stderr == ""


def test_the_last_rcu_nocbs_wins(tmp_path):
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=0-1 rcu_nocbs=5,11", "on")
    assert r.returncode == 0, r.stderr
    assert set_aside(r) == "5,11"


def test_without_rcu_nocbs_on_explains_the_fix(tmp_path):
    r = benchmode(tmp_path, BOOT, "on")
    assert r.returncode == 1
    assert "has no rcu_nocbs=" in r.stderr
    # It suggests both hyperthreads of the two highest-numbered cores.
    assert "rcu_nocbs=4,5,10,11" in r.stderr
    assert "/etc/default/grub.d/rcu-nocbs.cfg" in r.stderr
    assert "--unpinned" in r.stderr
    assert r.stdout == ""


@pytest.mark.parametrize("word", ["rcu_nocbs", "rcu_nocbs=", "rcu_nocbs=all"])
def test_every_cpu_leaves_none_for_the_rest(tmp_path, word):
    r = benchmode(tmp_path, f"{BOOT} {word}", "on")
    assert r.returncode == 1
    assert "every CPU" in r.stderr


def test_naming_every_online_cpu_leaves_none_for_the_rest(tmp_path):
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=0-11", "on")
    assert r.returncode == 1
    assert "every online CPU" in r.stderr


def test_a_split_core_is_a_warning(tmp_path):
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=4,5", "on")
    assert r.returncode == 0, r.stderr
    assert "its hyperthread sibling, CPU 10, is not" in r.stderr
    assert "its hyperthread sibling, CPU 11, is not" in r.stderr
    assert set_aside(r) == "4,5"


def test_an_offline_cpu_is_an_error(tmp_path):
    fake_sys(tmp_path, online="0-9")
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=4,5,10,11", "on")
    assert r.returncode == 1
    assert "CPU 10, which is not online" in r.stderr


@pytest.mark.parametrize("cpus", ["4-x", "5-4", "4:2"])
def test_an_unreadable_cpu_list_is_an_error(tmp_path, cpus):
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs={cpus}", "on")
    assert r.returncode == 1
    assert "cannot read CPU list" in r.stderr


def fake_sudo(tmp_path: Path) -> Path:
    """A directory holding a sudo that prints its arguments, one per line,
    instead of running them."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    sudo = bin_ / "sudo"
    sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    sudo.chmod(0o755)
    return bin_


@pytest.mark.skipif(os.geteuid() == 0, reason="benchmode runs itself with sudo only without root")
def test_without_root_run_passes_its_path_through_sudo(tmp_path):
    """sudo replaces PATH, so run passes along the PATH it was started with,
    and CMD finds what it would find without benchmode."""
    path = f"{fake_sudo(tmp_path)}:/usr/bin:/bin:/home/someone/.cargo/bin"
    r = subprocess.run(
        [str(BENCHMODE), "run", "--", "make", "x"],
        env={**os.environ, "PATH": path},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    args = r.stdout.splitlines()
    assert args[args.index("--path") + 1] == path
    assert args[-3:] == ["--", "make", "x"]


def test_run_gives_cmd_the_users_home_and_the_path_passed(tmp_path):
    """CMD gets the home directory of the user it runs as, not root's, which
    sudo sets, and the PATH run was given."""
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=4,5", "run", "--path", "/a:/b", "--", "make")
    assert r.returncode == 0, r.stderr
    assert f"env HOME={pwd.getpwuid(os.getuid()).pw_dir} " in r.stdout
    assert r.stdout.rstrip().endswith("PATH=/a:/b make")


def test_on_fixes_the_set_aside_cpus_at_the_speed_bench_requires(tmp_path):
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=5,11", "on")
    limits = re.findall(r"cpu(\d+)/cpufreq/scaling_max_freq <- (\d+)", r.stdout)
    assert limits == [("5", str(system.BENCH_KHZ)), ("11", str(system.BENCH_KHZ))]


def test_off_frees_the_cpus_on_limited_and_no_others(tmp_path):
    cpus = fake_sys(tmp_path) / "devices" / "system" / "cpu"
    for cpu, limit in ((4, 4_000_000), (5, system.BENCH_KHZ)):
        freq = cpus / f"cpu{cpu}" / "cpufreq"
        freq.mkdir()
        (freq / "scaling_max_freq").write_text(f"{limit}\n")
        (freq / "cpuinfo_max_freq").write_text("4900000\n")
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=5,11", "off")
    assert r.returncode == 0, r.stderr
    freed = re.findall(r"cpu(\d+)/cpufreq/scaling_max_freq <- (\d+)", r.stdout)
    assert freed == [("5", "4900000")]
