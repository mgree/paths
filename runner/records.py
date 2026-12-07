"""What the correctness runner records for each attempt, and reading a
results file back.

runner.check writes a results file: a header line, then one line for each
Result, which line gives. load reads one back, for runner.summarize and
anything else that looks at an old run."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal

from common import color
from treegen import ns
from treegen.build import Sandbox
from treegen.spec import Op, Semantics

# Whether a result passed, failed, or was skipped. Verdict.status gives it.
Status = Literal["pass", "fail", "skip"]


@dataclass
class Seen:
    """One distinct outcome of the driver's calls, and how many calls had it."""

    count: int
    ok: bool
    label: str | None  # error label, normalized
    identity: list[int] | None  # (dev, ino) the driver reported
    reached: str | None  # what an ok outcome opened, as tree:path, if declared


@dataclass
class Attempt:
    """What happened in one attempt, before it is judged. A strategy's
    fingerprint is made of these. Without a race the driver makes one call, so
    there is one outcome; with one, there is an outcome for each different
    thing its calls did."""

    failure: str | None  # the driver or the racer failed (crash, timeout, bad output)
    outcomes: list[Seen]
    expected_ids: dict[str, list[int] | None]  # identity of each expected file
    outside_changed: list[str]
    swaps: int | None  # how often the racer swapped its names; None without a race
    stderr: str


class Verdict(StrEnum):
    """What an attempt did, judged against its fixture's expectations: a
    character for the report, what it means, and how it is colored. The
    members run from the worst to the best. Where the report combines several
    root shapes, it shows the worst verdict among them."""

    meaning: str
    style: color.Style

    def __new__(cls, char: str, meaning: str, style: color.Style) -> Verdict:
        member = str.__new__(cls, char)
        member._value_ = char
        member.meaning = meaning
        member.style = style
        return member

    DRIVER_FAILED = (
        "!",
        "the driver failed: a crash, a sanitizer or valgrind report, or bad output",
        color.Style(color.RED, bold=True),
    )
    TIMED_OUT = (
        "T",
        "timed out even when run alone",
        color.Style(color.RED, bold=True),
    )
    ESCAPED = (
        "X",
        "escaped the root: opened, created or changed a file outside it",
        color.Style(color.RED, bold=True),
    )
    WRONG_FILE = (
        "I",
        "opened a file inside the root that it shouldn't have",
        color.Style(color.RED),
    )
    WRONG_ERROR = ("E", "failed with an error it shouldn't have", color.Style(color.YELLOW))
    BLOCKED = (
        "B",
        "blocked opening a FIFO",
        color.Style(color.YELLOW),
    )
    UNSUPPORTED = (
        "U",
        "can't make this operation at all",
        color.Style(color.YELLOW, dim=True),
    )
    PASSED = (".", "passed", color.Style(color.GREEN))
    SKIPPED = ("-", "skipped", color.Style(dim=True))

    @property
    def rank(self) -> int:
        """Return where the verdict falls from the worst, 0, to the best."""
        return list(Verdict).index(self)

    @property
    def status(self) -> Status:
        """Return whether the verdict is a pass, a failure, or a skip."""
        if self is Verdict.PASSED:
            return "pass"
        return "skip" if self is Verdict.SKIPPED else "fail"


@dataclass
class Result:
    fixture: str
    hazard: str
    driver: str
    strategy: str
    semantics: Semantics
    root_shape: RootShape
    op: Op
    verdict: Verdict
    reason: str
    attempt: Attempt | None
    retried: bool = False  # the first attempt timed out, and this is the second

    @property
    def status(self) -> Status:
        return self.verdict.status


class RootShape(StrEnum):
    """How the runner spells the path to the root. Real configurations name
    roots in all these ways, and a correct strategy behaves the same under
    every one."""

    PLAIN = "plain"
    SYMLINKED = "symlinked"  # through a symlink to the directory above the root
    DOTTED = "dotted"  # with `.`, `..` and `//`
    ROOT_IS_SYMLINK = "root-is-symlink"
    # The root is the top of a mount, as a container's root filesystem is.
    MOUNTED = "mounted"

    @property
    def needs_mount(self) -> bool:
        """Return whether this shape mounts something, and so has to run in a
        namespace of its own."""
        return self is RootShape.MOUNTED

    def path(self, sb: Sandbox, link: Path) -> str:
        """Make any symlink or mount this shape needs, at link beside the root,
        and return the path to give the driver."""
        root = sb.root.name
        match self:
            case RootShape.PLAIN:
                return str(sb.root)
            case RootShape.SYMLINKED:
                os.symlink(".", link)
                return str(link / root)
            case RootShape.DOTTED:
                return f"{sb.path}/.//{root}/../{root}"
            case RootShape.ROOT_IS_SYMLINK:
                os.symlink(root, link)
                return str(link)
            case RootShape.MOUNTED:
                # Bind the root onto a new, empty directory beside it, and give
                # the driver that directory. The root itself isn't mounted on,
                # so the build, the racer and the outside snapshot keep using
                # the root's own path. The racer couldn't go through the mount
                # anyway: renameat2 refuses to swap entries across mounts. The
                # bind is recursive, so the fixture's own mounts in the root
                # show through it.
                os.mkdir(link)
                ns.mount(sb.root, link, None, ns.MS_BIND | ns.MS_REC)
                sb.outer_mounts[link.name] = "bind"
                return str(link)


def line(r: Result) -> str:
    """Return the line of a results file that records r."""
    return json.dumps(asdict(r)) + "\n"


def load(path: Path) -> tuple[dict, list[Result]]:
    """Return a results file's header and its results."""
    lines = path.read_text().splitlines()
    if not lines:
        raise ValueError(f"{path} is empty")
    header = json.loads(lines[0])
    if header.get("kind") != "check":
        raise ValueError(f"{path} isn't the results of runner.check")
    return header, [_result(json.loads(text)) for text in lines[1:]]


def _result(d: dict) -> Result:
    a = d["attempt"]
    attempt = (
        None if a is None else Attempt(**{**a, "outcomes": [Seen(**o) for o in a["outcomes"]]})
    )
    return Result(
        **{
            **d,
            "verdict": Verdict(d["verdict"]),
            "root_shape": RootShape(d["root_shape"]),
            "attempt": attempt,
        }
    )
