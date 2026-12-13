"""The runner's side of PROTOCOL.md: the driver registry, invoking a driver,
and parsing what it prints.

Parsing is strict. Anything a driver prints that the protocol does not allow,
and any exit status but 0, is a driver failure, never an outcome.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Callable, Literal, cast, get_args

from treegen.spec import SEMANTICS, Op, Semantics

REPO = Path(__file__).resolve().parents[1]
REGISTRY = Path(__file__).with_name("drivers.toml")

# The sys.platform values that Python documents. On other Unix systems, and on
# FreeBSD before Python 3.14, the value has the OS's major version appended, so
# hosts are matched by prefix. https://docs.python.org/3/library/sys.html#sys.platform
PLATFORMS = (
    "aix",
    "android",
    "cygwin",
    "darwin",
    "emscripten",
    "freebsd",
    "ios",
    "linux",
    "wasi",
    "win32",
)


def environment() -> dict[str, str]:
    """Return the environment that drivers and their builds run in: this
    process's, with the directory of the Python running it first on PATH. The
    Python driver, and the build that installs its packages, run on the first
    python3 on PATH, so they get the same Python, and the same packages, as the
    harness and the runner. That holds whatever is on PATH, even when the
    venv isn't activated, or under sudo, which replaces PATH with its own."""
    path = os.environ.get("PATH", os.defpath)
    return {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{path}"}


class ProtocolError(Exception):
    """A driver printed something the protocol does not allow."""


@dataclass(frozen=True)
class Driver:
    name: str
    build: tuple[tuple[str, ...], ...]  # commands, run in order
    command: tuple[str, ...]  # for timing
    check_command: tuple[str, ...]  # for correctness
    platforms: tuple[str, ...]
    valgrind_command: tuple[str, ...]  # for the correctness runner's valgrind mode
    memcheck: bool  # whether that mode checks memory as well as descriptors
    sources: tuple[str, ...] = ()  # patterns of other files the driver runs

    def runs_here(self) -> bool:
        return any(sys.platform.startswith(p) for p in self.platforms)


def load_drivers(path: Path = REGISTRY) -> list[Driver]:
    with path.open("rb") as f:
        data = tomllib.load(f)
    drivers = []
    for name, t in data.items():
        if "platforms" not in t:
            raise ValueError(f"{path}: [{name}] has no platforms")
        for platform in t["platforms"]:
            if platform not in PLATFORMS:
                raise ValueError(
                    f"{path}: [{name}] platform {platform!r} is not a sys.platform value"
                    f" (one of {', '.join(PLATFORMS)})"
                )
        build = t.get("build", [])
        if not all(isinstance(c, list) and all(isinstance(a, str) for a in c) for c in build):
            raise ValueError(
                f"{path}: [{name}] build must be a list of commands, each a list of strings"
            )
        command = tuple(t["command"])
        valgrind = t.get("valgrind", {})
        sources = t.get("sources", [])
        if not all(isinstance(s, str) for s in sources):
            raise ValueError(f"{path}: [{name}] sources must be a list of strings")
        drivers.append(
            Driver(
                name=name,
                build=tuple(tuple(c) for c in build),
                command=command,
                check_command=tuple(t.get("check_command", command)),
                platforms=tuple(t["platforms"]),
                valgrind_command=tuple(valgrind.get("command", command)),
                memcheck=valgrind.get("memcheck", True),
                sources=tuple(sources),
            )
        )
    return drivers


class BuildError(RuntimeError):
    pass


def run_build(command: list[str] | tuple[str, ...]) -> None:
    """Run a build command from the repository root, quietly. If it fails,
    raise BuildError with everything it printed, so the compiler's messages
    aren't lost."""
    r = subprocess.run(
        command,
        cwd=REPO,
        env=environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if r.returncode != 0:
        raise BuildError(f"{' '.join(command)} failed (exit status {r.returncode}):\n{r.stdout}")


def build(driver: Driver) -> None:
    for command in driver.build:
        run_build(command)


def hashes(command: tuple[str, ...], sources: tuple[str, ...] = ()) -> dict[str, str]:
    """Return the SHA-256 of each file a driver runs, by absolute path: each
    file named in command; each file matching one of sources, patterns
    relative to the repository root; the interpreter a script names in its
    #! line, found on the drivers' PATH; and the shared libraries each binary
    among these loads at startup, such as libc. A result can then be traced to
    exactly the code that produced it. Libraries a program opens later, such
    as a Python extension module, aren't included. Raise ValueError if a
    pattern matches no file, since a mistyped pattern would otherwise leave
    files out silently."""
    files = [Path(a) for a in absolute(command) if os.path.isfile(a)]
    for pattern in sources:
        matched = sorted(p for p in REPO.glob(pattern) if p.is_file())
        if not matched:
            raise ValueError(f"the source pattern {pattern} matches no file")
        files += matched
    files += [i for f in files if (i := _interpreter(f))]
    files += [lib for f in files for lib in _shared_libraries(f)]
    return {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in files}


def _interpreter(script: Path) -> Path | None:
    """Return the file that runs script, from its #! line, or None if it has
    none. A line that runs env names a program to find on the drivers' PATH."""
    with script.open("rb") as f:
        first = f.readline()
    if not first.startswith(b"#!"):
        return None
    words = first[2:].decode().split()
    if Path(words[0]).name == "env" and len(words) > 1:
        found = shutil.which(words[1], path=environment()["PATH"])
        return Path(found).resolve() if found else None
    return Path(words[0]).resolve()


def _shared_libraries(binary: Path) -> list[Path]:
    """Return the shared libraries the dynamic loader loads for binary, as ldd
    lists them, or none if binary isn't a dynamically linked executable."""
    with binary.open("rb") as f:
        if f.read(4) != b"\x7fELF":
            return []
    r = subprocess.run(["ldd", str(binary)], capture_output=True, text=True)
    if r.returncode != 0:
        return []  # a static binary, such as Go's
    libs = []
    for line in r.stdout.splitlines():
        # Lines look like "libc.so.6 => /usr/lib/.../libc.so.6 (0x...)" or, for
        # the loader itself, "/lib64/ld-linux-x86-64.so.2 (0x...)". The vDSO
        # has no file.
        path = line.split("=>")[-1].split("(")[0].strip()
        if path.startswith("/"):
            libs.append(Path(path))
    return libs


def absolute(command: tuple[str, ...]) -> list[str]:
    """The command with its program resolved against the repository root."""
    program = Path(command[0])
    if not program.is_absolute() and "/" in command[0]:
        program = REPO / program
    return [str(program), *command[1:]]


# --- what drivers print --------------------------------------------------------


# How a strategy finds the file: see PROTOCOL.md.
Mechanism = Literal["concat", "logical", "resolve", "walk", "openat2", "openat2-walk"]
MECHANISMS: tuple[Mechanism, ...] = get_args(Mechanism)


@dataclass(frozen=True)
class StrategyInfo:
    name: str
    semantics: Semantics
    mechanism: Mechanism
    unavailable: str | None = None  # why this host cannot run it
    how: str | None = None  # how it runs on this host, if that depends on the host


@dataclass(frozen=True)
class Outcome:
    ok: bool
    count: int
    dev: int | None = None  # set for ok outcomes from once and race, which fstat the file
    ino: int | None = None
    label: str | None = None  # error, normalized (see normalize_label)
    hist: tuple[tuple[int, int], ...] = ()  # from time: (bucket lower bound, count)

    @property
    def identity(self) -> tuple[int, int] | None:
        return None if self.dev is None or self.ino is None else (self.dev, self.ino)


@dataclass(frozen=True)
class Run:
    """Output from a driver invocation: either a failure, or outcomes."""

    failure: str | None = None  # e.g. "timeout", "exit status 2", "bad output: ..."
    outcomes: tuple[Outcome, ...] = ()
    time_ns: int | None = None
    warmup_passes: int | None = None  # from time: the warm-up passes the driver made
    stderr: str = field(default="", compare=False)


def normalize_label(label: str) -> str:
    """Return one name for each errno on this host, so that aliases such as
    EWOULDBLOCK and EAGAIN compare equal. A label like E11 gets its name if the
    host has one. Other labels are returned unchanged."""
    value = getattr(errno, label, None) if label.startswith("E") else None
    m = re.fullmatch(r"E(\d+)", label)
    if m:
        value = int(m.group(1))
    if isinstance(value, int) and value in errno.errorcode:
        return errno.errorcode[value]
    return label


def same_error(label: str, expected: str) -> bool:
    return normalize_label(label) == normalize_label(expected)


_NUM = r"(0|[1-9][0-9]*)"
_OK_ID = re.compile(rf"OUTCOME {_NUM} ok {_NUM} {_NUM}")
_OK = re.compile(rf"OUTCOME {_NUM} ok")
_ERROR = re.compile(rf"OUTCOME {_NUM} error (\S+)")
_TIME = re.compile(rf"TIME {_NUM}")
_WARMUP = re.compile(rf"WARMUP {_NUM}")
_HIST = re.compile(rf"HIST {_NUM} {_NUM} {_NUM}")
_SEMANTICS = "|".join(SEMANTICS)
_MECHANISM = "|".join(MECHANISMS)
_STRATEGY = re.compile(rf"STRATEGY ([a-z0-9-]+) ({_SEMANTICS}) ({_MECHANISM})(?: (.+))?")
_UNAVAILABLE = re.compile(rf"UNAVAILABLE ([a-z0-9-]+) ({_SEMANTICS}) ({_MECHANISM}) (.+)")


def parse_run(stdout: str, mode: str) -> Run:
    """Parse the output of once, race or time. Raise ProtocolError if the
    output breaks the protocol."""
    outcomes: list[Outcome] = []
    time_ns, warmup_passes, hist = None, None, []  # hist: (outcome, bucket lower bound, count)
    for line in stdout.splitlines():
        if m := _OK_ID.fullmatch(line):
            outcomes.append(Outcome(True, int(m[1]), dev=int(m[2]), ino=int(m[3])))
        elif m := _OK.fullmatch(line):
            outcomes.append(Outcome(True, int(m[1])))
        elif m := _ERROR.fullmatch(line):
            outcomes.append(Outcome(False, int(m[1]), label=normalize_label(m[2])))
        elif (m := _TIME.fullmatch(line)) and time_ns is None:
            time_ns = int(m[1])
        elif (m := _WARMUP.fullmatch(line)) and warmup_passes is None:
            warmup_passes = int(m[1])
        elif m := _HIST.fullmatch(line):
            hist.append((int(m[1]), int(m[2]), int(m[3])))
        else:
            raise ProtocolError(f"unexpected line {line!r}")
    if not outcomes or any(o.count == 0 for o in outcomes):
        raise ProtocolError("no outcome")
    identified = mode in ("once", "race")
    for o in outcomes:
        if o.ok and (o.identity is not None) != identified:
            raise ProtocolError(
                f"{mode}: ok outcomes {'need' if identified else 'take no'} dev ino"
            )
    calls = sum(o.count for o in outcomes)
    if mode == "once" and calls != 1:
        raise ProtocolError("once makes exactly one call")
    if (time_ns is None) != (mode == "race"):
        raise ProtocolError(f"{mode}: TIME is {'not ' if mode == 'race' else ''}expected")
    if (warmup_passes is None) == (mode == "time"):
        raise ProtocolError(f"{mode}: WARMUP is {'' if mode == 'time' else 'not '}expected")
    if bool(hist) != (mode == "time"):
        raise ProtocolError(f"{mode}: HIST lines are {'' if mode == 'time' else 'not '}expected")
    if mode == "time":
        if [h[:2] for h in hist] != sorted(set(h[:2] for h in hist)):
            raise ProtocolError("HIST lines are out of order or repeated")
        if any(i >= len(outcomes) for i, _, _ in hist):
            raise ProtocolError("HIST names an outcome that isn't there")
        outcomes = [
            replace(o, hist=tuple((lower, c) for j, lower, c in hist if j == i))
            for i, o in enumerate(outcomes)
        ]
        if any(sum(c for _, c in o.hist) != o.count for o in outcomes):
            raise ProtocolError("an outcome's HIST counts do not add up to its count")
    return Run(outcomes=tuple(outcomes), time_ns=time_ns, warmup_passes=warmup_passes)


def parse_list(stdout: str) -> list[StrategyInfo]:
    """Parse the output of list. Raise ProtocolError if the output breaks the
    protocol."""
    out = []
    for line in stdout.splitlines():
        if m := _STRATEGY.fullmatch(line):
            out.append(StrategyInfo(m[1], cast(Semantics, m[2]), cast(Mechanism, m[3]), how=m[4]))
        elif m := _UNAVAILABLE.fullmatch(line):
            out.append(
                StrategyInfo(m[1], cast(Semantics, m[2]), cast(Mechanism, m[3]), unavailable=m[4])
            )
        else:
            raise ProtocolError(f"unexpected line {line!r}")
    names = [s.name for s in out]
    if len(set(names)) != len(names):
        raise ProtocolError("a strategy is listed twice")
    return out


# --- invoking drivers ----------------------------------------------------------


def list_strategies(
    command: tuple[str, ...], timeout: timedelta = timedelta(seconds=30)
) -> list[StrategyInfo]:
    r = subprocess.run(
        [*absolute(command), "list"],
        env=environment(),
        capture_output=True,
        text=True,
        timeout=timeout.total_seconds(),
        stdin=subprocess.DEVNULL,
    )
    if r.returncode != 0:
        raise ProtocolError(f"list: exit status {r.returncode}: {r.stderr.strip()}")
    return parse_list(r.stdout)


# The failure for a driver that waits in open(2) for a FIFO's other end. With
# no other end coming, the wait would last forever.
FIFO_BLOCKED = "blocked opening a FIFO"

# What /proc/<pid>/task/<tid>/wchan names for a thread in that wait. The kernel
# waits in wait_for_partner, called from fifo_open, which shows if the compiler
# put one inside the other.
FIFO_WAITS = {"wait_for_partner", "fifo_open"}

# How often, in seconds, the client looks for that wait.
FIFO_POLL = 0.02

# The flag that makes time mode stop the driver around its measured passes.
STOP_AROUND_PASSES = "--stop-around-passes"

# How often, in seconds, the client looks for a driver that has stopped.
STOP_POLL = 0.001

# What runs while a driver started with STOP_AROUND_PASSES is stopped: given
# the driver's process ID and the run's deadline, a time.monotonic() value, it
# must continue the driver from each of its stops.
AroundPasses = Callable[[int, float], None]


class NoStop(Exception):
    """A driver started with STOP_AROUND_PASSES didn't stop when it should."""


def wait_until_stopped(pid: int, deadline: float, when: str) -> None:
    """Wait until the driver with process ID pid stops, as a driver started
    with STOP_AROUND_PASSES does before its measured passes and after them.
    pid must be a child of this process. when says which stop this is, for
    the message, such as "before its measured passes".

    Raise NoStop if the driver exits instead, or at deadline. WNOWAIT leaves
    an exited driver for Popen to collect. A stop is reported only while the
    driver is stopped, so once it is continued, the next call waits for the
    next stop."""
    while monotonic() < deadline:
        info = os.waitid(os.P_PID, pid, os.WSTOPPED | os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if info is None:
            sleep(STOP_POLL)
        elif info.si_code == os.CLD_STOPPED:
            return
        elif info.si_code == os.CLD_EXITED:
            raise NoStop(
                f"the driver exited with status {info.si_status} instead of stopping {when}"
            )
        else:
            name = signal.Signals(info.si_status).name
            raise NoStop(f"the driver was killed by {name} instead of stopping {when}")
    raise NoStop(f"the driver didn't stop {when} before the timeout")


def _children(pid: int | str) -> list[int]:
    """Return the children of every thread of pid, as /proc numbers them."""
    found = []
    for task in Path(f"/proc/{pid}/task").glob("*"):
        try:
            found += map(int, (task / "children").read_text().split())
        except OSError:  # the thread has exited
            pass
    return found


def _proc_pid(pid: int) -> int | None:
    """Return the number /proc gives our child pid, or None if it has gone. In
    a fixture with mounts, the runner runs in a PID namespace of its own, so
    pid is that namespace's number for the child, while /proc is the host's.
    The last field of NSpid is the child's number in its own namespace."""
    for child in _children("self"):
        try:
            status = Path(f"/proc/{child}/status").read_text()
        except OSError:
            continue
        nspid = next((line for line in status.splitlines() if line.startswith("NSpid:")), "")
        if nspid.split()[-1:] == [str(pid)]:
            return child
    return None


def _waiting_on_fifo(pid: int) -> bool:
    """Whether any thread of pid, or of its descendants, waits in open(2) for
    a FIFO's other end."""
    todo = [pid]
    while todo:
        p = todo.pop()
        for task in Path(f"/proc/{p}/task").glob("*"):
            try:
                if (task / "wchan").read_text() in FIFO_WAITS:
                    return True
                todo += map(int, (task / "children").read_text().split())
            except OSError:  # the thread has exited
                pass
    return False


def invoke(
    command: tuple[str, ...],
    mode: str,
    args: list[str],
    *,
    cwd: Path,
    timeout: timedelta,
    watch_fifos: bool = False,
    around_passes: AroundPasses | None = None,
) -> Run:
    """Run one driver command. Failures and crashes return Run(failure=...).

    With watch_fifos, the client looks in /proc every FIFO_POLL seconds for a
    thread of the driver that waits to open a FIFO, and stops the driver as
    soon as one does, instead of waiting for the timeout.

    around_passes, for a driver started with STOP_AROUND_PASSES, runs as soon
    as the driver starts. If it raises an exception, the driver is killed and
    the run fails."""
    deadline = monotonic() + timeout.total_seconds()
    with subprocess.Popen(
        [*absolute(command), mode, *args],
        env=environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        # In a process group of its own, so that stopping the driver stops
        # anything it started, which would otherwise hold its output open.
        start_new_session=True,
    ) as p:
        if around_passes is not None:
            try:
                around_passes(p.pid, deadline)
            except Exception as e:
                os.killpg(p.pid, signal.SIGKILL)
                _, err = p.communicate()
                return Run(failure=str(e), stderr=_text(err))
        proc_pid = None
        while True:
            left = max(deadline - monotonic(), 0)
            try:
                out, err = p.communicate(timeout=min(left, FIFO_POLL) if watch_fifos else left)
                break
            except subprocess.TimeoutExpired:
                failure = None
                if monotonic() >= deadline:
                    failure = "timeout"
                elif watch_fifos:
                    proc_pid = proc_pid or _proc_pid(p.pid)
                    if proc_pid is not None and _waiting_on_fifo(proc_pid):
                        failure = FIFO_BLOCKED
                if failure:
                    os.killpg(p.pid, signal.SIGKILL)
                    _, err = p.communicate()
                    return Run(failure=failure, stderr=_text(err))
    stderr = _text(err)
    if p.returncode < 0:
        return Run(failure=f"signal {-p.returncode}", stderr=stderr)
    if p.returncode != 0:
        return Run(failure=f"exit status {p.returncode}", stderr=stderr)
    try:
        run = parse_run(_text(out), mode)
    except ProtocolError as e:
        return Run(failure=f"bad output: {e}", stderr=stderr)
    return replace(run, stderr=stderr)


def once(
    command: tuple[str, ...],
    strategy: str,
    op: Op,
    root: str,  # passed as spelled: a Path would drop `.` and `//`
    path: str,
    *,
    cwd: Path,
    timeout: timedelta,
    watch_fifos: bool = False,
) -> Run:
    args = [strategy, op, root, path]
    return invoke(command, "once", args, cwd=cwd, timeout=timeout, watch_fifos=watch_fifos)


def race(
    command: tuple[str, ...],
    length: timedelta,
    strategy: str,
    op: Op,
    root: str,  # passed as spelled, as for once
    path: str,
    *,
    cwd: Path,
    timeout: timedelta,
    watch_fifos: bool = False,
) -> Run:
    args = [f"{length.total_seconds():g}", strategy, op, root, path]
    return invoke(command, "race", args, cwd=cwd, timeout=timeout, watch_fifos=watch_fifos)


def time(
    command: tuple[str, ...],
    warmup: timedelta,
    passes: int,
    seed: int,
    strategy: str,
    op: Op,
    root: str,  # passed as spelled, as for once
    requests: Path,  # a file of NUL-terminated requests
    *,
    cwd: Path,
    timeout: timedelta,
    around_passes: AroundPasses | None = None,
) -> Run:
    """Run the time mode. A run must make exactly one measured call for each
    request in each pass, so a run whose outcomes add up to anything else is
    a driver failure. The driver warms up for at least warmup, in whole
    passes.

    With around_passes, the driver stops itself just before its first
    measured pass and just after its last, and around_passes runs while it
    does: see invoke."""
    flags = [STOP_AROUND_PASSES] if around_passes is not None else []
    args = [
        *flags,
        f"{warmup.total_seconds():g}",
        str(passes),
        str(seed),
        strategy,
        op,
        root,
        str(requests),
    ]
    run = invoke(command, "time", args, cwd=cwd, timeout=timeout, around_passes=around_passes)
    if run.failure:
        return run
    n = requests.read_bytes().count(b"\0")
    calls = sum(o.count for o in run.outcomes)
    if calls != passes * n:
        return Run(
            failure=f"bad output: {calls} calls, not {passes} × {n} requests = {passes * n}",
            stderr=run.stderr,
        )
    return run


def write_requests(path: Path, requests: list[str]) -> None:
    """Write requests to path in the format the time mode reads: each one's
    bytes, then a NUL."""
    if not requests:
        raise ValueError("a request file needs at least one request")
    if any("\0" in r for r in requests):
        raise ValueError("a request can't contain NUL")
    path.write_bytes(b"".join(os.fsencode(r) + b"\0" for r in requests))


def _text(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode(errors="replace")
