# SPDX-License-Identifier: MIT OR Apache-2.0

"""libpathrs through pathrs, its Python bindings, which call the library's C
functions. The Makefile builds the library and installs the bindings."""

import os
from typing import IO

try:
    import pathrs
except ModuleNotFoundError as e:
    raise ModuleNotFoundError(
        "pathrs isn't installed for this python3: run make -C strategies/python with it on PATH"
    ) from e

from strategy import Op, Strategy


class Libpathrs(Strategy):
    """libpathrs: open through a pathrs.Root, which keeps every lookup inside
    the root, as in_root semantics asks. A read is Root.open, and a write or
    a new file is Root.creat, the library's create-or-open, with O_EXCL for a
    new file.

    pathrs raises pathrs.PathrsError, which is not an OSError. Each error from
    the C library carries an errno, and the strategy raises an OSError with
    it. The library reports its own refusal of an unsafe lookup as EXDEV, so
    that can't be told apart from the kernel's EXDEV. An error without an
    errno, which only an internal error in the library would be, is raised as
    it is.

    The library opens the root with O_NOFOLLOW, so it fails on a root whose
    last component is a symlink. The strategy resolves the root first, as the
    Rust driver's libpathrs strategy does."""

    name, semantics, mechanism = "libpathrs", "in_root", "openat2"

    def __init__(self, root: str):
        self.root = pathrs.Root(os.path.realpath(root))

    def open(self, path: str, op: Op) -> IO[bytes]:
        try:
            match op:
                case Op.READ:
                    return self.root.open(path, "rb")
                case Op.NEWFILE:
                    return self.root.creat(path, "wb", 0o666, extra_flags=os.O_EXCL)
                case Op.WRITE:
                    # open doesn't accept O_CREAT
                    return self.root.creat(path, "wb", 0o666)
        except pathrs.PathrsError as e:
            if e.errno is None:
                raise
            raise OSError(e.errno, e.message) from None

    def close(self) -> None:
        self.root.close()
