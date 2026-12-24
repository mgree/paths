"""Tests for tools/benchmode, run with --dry-run against a fake kernel command
line and /sys tree, so they need no root and change nothing. They check how
benchmode chooses the CPUs to set aside and limits their speed; only a real run
shows that on, run and off work."""

import os
import pwd
import re
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from harness import cold, system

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


# rcu_nocbs with no list, or with all, names every CPU, as does a list of
# every online one.
@pytest.mark.parametrize("word", ["rcu_nocbs", "rcu_nocbs=", "rcu_nocbs=all", "rcu_nocbs=0-11"])
def test_setting_aside_every_cpu_is_an_error(tmp_path, word):
    r = benchmode(tmp_path, f"{BOOT} {word}", "on")
    assert r.returncode == 1
    assert "none would be left for everything else" in r.stderr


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


def cold_dry_run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """A dry run of a cold command, on an image in tmp_path."""
    path = tmp_path / "cold.img"
    path.write_bytes(b"")
    return benchmode(tmp_path, BOOT, *args, BENCHMODE_COLD=str(path))


def test_cold_off_with_nothing_mounted_changes_nothing(tmp_path):
    r = cold_dry_run(tmp_path, "cold-off")
    assert r.returncode == 0, r.stderr
    assert not [line for line in r.stdout.splitlines() if line.startswith("run: ")]


@contextmanager
def helper(tmp_path: Path, directory: Path) -> Generator[subprocess.Popen[str]]:
    """Run benchmode's cold helper as a dry run, serving the FIFOs in
    directory, for an image in tmp_path, until leaving."""
    image = tmp_path / "cold.img"
    image.write_bytes(b"")
    proc = subprocess.Popen(
        [str(BENCHMODE), "--dry-run", "cold-serve", str(directory)],
        env={**os.environ, "BENCHMODE_COLD": str(image)},
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def fifos(directory: Path) -> Path:
    directory.mkdir(mode=0o700)
    for name in ("request", "reply"):
        os.mkfifo(directory / name, 0o600)
    return directory


def ask(directory: Path, action: str) -> str:
    return cold.ask_helper(directory, action, timedelta(seconds=10))


def test_the_cold_helper_does_only_the_actions_it_names(tmp_path):
    channel = fifos(tmp_path / "channel")
    with helper(tmp_path, channel):
        assert ask(channel, "off") == "ok"
        # A line that isn't an action is refused whole: nothing in it runs.
        marker = tmp_path / "ran"
        assert ask(channel, f"off; touch {marker}") == "error: there is no such action"
        assert ask(channel, "on --buffered") == "error: there is no such action"
        assert not marker.exists()


def test_the_cold_helper_reports_a_failed_action_as_an_error(tmp_path):
    # Nothing is mounted, so a remount fails, and the reply must say so
    # rather than ok.
    channel = fifos(tmp_path / "channel")
    with helper(tmp_path, channel):
        assert ask(channel, "remount").startswith("error: ")


@pytest.mark.parametrize("unsafe", ["others may write", "reply is a link"])
def test_the_cold_helper_refuses_a_channel_others_could_change(tmp_path, unsafe):
    channel = fifos(tmp_path / "channel")
    if unsafe == "others may write":
        channel.chmod(0o777)
    else:
        (channel / "reply").unlink()
        os.mkfifo(tmp_path / "elsewhere", 0o600)
        (channel / "reply").symlink_to(tmp_path / "elsewhere")
    with helper(tmp_path, channel) as proc:
        assert proc.wait(timeout=10) == 1
        assert proc.stderr is not None
        assert "benchmode:" in proc.stderr.read()


def test_asking_a_helper_that_isnt_running_fails_instead_of_waiting(tmp_path):
    channel = fifos(tmp_path / "channel")
    with pytest.raises(SystemExit, match="isn't running"):
        cold.ask_helper(channel, "off", timedelta(seconds=0.5))


def test_run_cold_starts_the_helper_outside_the_cgroup_and_tells_cmd_where_it_is(tmp_path):
    # The helper's mounts would otherwise run on the CPUs set aside for timing.
    r = benchmode(tmp_path, f"{BOOT} rcu_nocbs=4,5", "run", "--cold", "--", "make")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    serve = next(i for i, line in enumerate(lines) if "serve cold requests" in line)
    join = next(i for i, line in enumerate(lines) if "cgroup.procs" in line)
    assert serve < join
    assert "BENCHMODE_COLD_HELPER=" in lines[-1]
