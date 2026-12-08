# SPDX-License-Identifier: MIT OR Apache-2.0

"""What every strategy has in common: the operations, the refusals a strategy
makes for its own reasons, and the class each strategy subclasses."""

import abc
import enum
import os
from typing import IO, ClassVar, Literal

Semantics = Literal["beneath", "in_root"]
# How a strategy finds the file: see the protocol's list.
Mechanism = Literal["concat", "logical", "resolve", "walk", "openat2"]


class Op(enum.Enum):
    """The operation a call makes, as in the fixtures. Each has the mode the
    built-in open takes for it, and the flags os.open takes."""

    READ = "read", "rb", os.O_RDONLY
    NEWFILE = "newfile", "xb", os.O_WRONLY | os.O_CREAT | os.O_EXCL
    WRITE = "write", "wb", os.O_WRONLY | os.O_CREAT | os.O_TRUNC

    def __init__(self, word: str, mode: str, flags: int):
        self.word = word
        self.mode = mode
        self.flags = flags

    @classmethod
    def parse(cls, word: str) -> "Op | None":
        return next((op for op in cls if op.word == word), None)


class Refused(Exception):
    """A strategy's refusal of a request for its own reasons, with the
    lowercase label the driver reports it with."""

    def __init__(self, label: str):
        super().__init__(label)
        self.label = label


class Unsupported(Refused):
    """The strategy can't make this operation at all. PROTOCOL.md reserves
    the label."""

    def __init__(self):
        super().__init__("unsupported")


class Strategy(abc.ABC):
    """A path-handling strategy. Making one prepares it for a root; open
    resolves a request under that root and opens it; close releases what the
    strategy keeps. A strategy is a context manager, so a with statement
    closes it."""

    name: ClassVar[str]
    semantics: ClassVar[Semantics]
    mechanism: ClassVar[Mechanism]

    @abc.abstractmethod
    def __init__(self, root: str) -> None:
        """Prepare whatever the strategy keeps for root, before the first call."""

    @abc.abstractmethod
    def open(self, path: str, op: Op) -> IO[bytes]: ...

    def close(self) -> None:  # noqa: B027, doing nothing is the default on purpose
        """Release what the strategy keeps. Most keep only strings."""

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
