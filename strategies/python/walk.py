# SPDX-License-Identifier: MIT OR Apache-2.0

"""walk-beneath, walk-in-root: the C driver's walk (strategies/c/walk.c),
written with os.open's dir_fd. Python's standard library has no function that
opens a path beneath a root, and no one way of doing it with dir_fd that code
commonly uses, so this follows the C strategy step for step.

The walk resolves the path one component at a time, holding a descriptor for
every directory on the way, so nothing is looked up by a path string longer
than one component.

- Directories are opened with O_PATH | O_DIRECTORY | O_NOFOLLOW, so the walk
  needs no read permission and never opens anything for I/O on the way. The
  kernel gives ENOTDIR for a symlink too, so only then does the walk open the
  component again, without O_DIRECTORY, to tell which it is.
- ".." pops the walk's own stack of descriptors; it never asks the kernel, so
  a directory renamed during the walk can't carry it out of the root.
- Symlinks are read and their text resolved in place, at most MAX_HOPS of
  them. Leaving the root (".." at the root, an absolute link or request) is
  refused under beneath semantics, and kept to the root under in_root
  semantics, as RESOLVE_BENEATH and RESOLVE_IN_ROOT do.
- The last component is opened with O_NOFOLLOW (a symlink there is read and
  followed like any other, except by newfile, whose O_EXCL never follows),
  and kept only if it is a regular file.
"""

import abc
import errno
import fcntl
import itertools
import os
import stat
from typing import IO

from strategy import Op, Refused, Strategy

# The kernel's limit on symlinks followed in one lookup (MAXSYMLINKS).
MAX_HOPS = 40

# How many times the walk retries a lookup that a race spoiled, after the
# first attempt, before giving up with EAGAIN. The C strategies use the same
# number, which is filepath-securejoin's.
MAX_RETRIES = 128


def error(code: int) -> OSError:
    """Return the error the kernel would raise for code: OSError picks the
    subclass, such as NotADirectoryError for ENOTDIR."""
    return OSError(code, os.strerror(code))


def keep_regular(fd: int, flags: int) -> int:
    """Keep fd only if it is a regular file, and set its file status flags
    back to flags, without O_NONBLOCK. Otherwise close it and refuse it."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused("not-regular")
        # F_SETFL changes only the file status flags and ignores the access
        # mode and creation flags in flags, so there is no need to read the
        # current flags first.
        fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_last(name: str, flags: int, dir_fd: int) -> int | str:
    """Open the last component, and return its descriptor if it is a regular
    file. If it is a symlink, return the link's text instead."""
    for tries in itertools.count():
        try:
            fd = os.open(
                name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, 0o644, dir_fd=dir_fd
            )
            return keep_regular(fd, flags)
        except OSError as e:
            if e.errno != errno.ELOOP or name == ".":
                raise
        # ELOOP: the name is a symlink, so read it. EINVAL means it has
        # stopped being one since the open: look it up again.
        try:
            return os.readlink(name, dir_fd=dir_fd)
        except OSError as e:
            if e.errno != errno.EINVAL:
                raise
        if tries == MAX_RETRIES:
            raise error(errno.EAGAIN)
    raise AssertionError("unreachable")


class Walk(Strategy):
    def __init__(self, root: str):
        # os.open makes descriptors close-on-exec itself.
        self.root = os.open(root, os.O_PATH | os.O_DIRECTORY)

    def close(self) -> None:
        os.close(self.root)

    def open(self, path: str, op: Op) -> IO[bytes]:
        fd = self.walk(path, op.flags)
        # The descriptor already has the operation's flags, so wrapping it
        # needs only to say whether the file is read or written.
        return open(fd, "rb" if op is Op.READ else "wb")

    @abc.abstractmethod
    def leave_root(self) -> None:
        """Handle a step above the root: ".." at the root, or an absolute
        request or link. Return to stay at the root, or raise to refuse."""

    def walk(self, path: str, flags: int) -> int:
        dirs = [self.root]  # the directories walked so far; the root isn't ours
        rest = path  # what is left to resolve
        hops = 0
        segment_start = True  # at the start of the request or of a link's text
        try:
            while True:
                if segment_start and rest.startswith("/"):
                    self.leave_root()
                    while len(dirs) > 1:
                        os.close(dirs.pop())
                segment_start = False
                # The next component, and whether it is the last. A path that
                # ends in "/", "." or ".." ends at a directory, opened as ".".
                name, sep, rest = rest.lstrip("/").partition("/")
                last = not sep
                name = name or "."

                if name == "..":
                    if len(dirs) > 1:
                        os.close(dirs.pop())
                    else:
                        self.leave_root()
                    if not last:
                        continue
                    name = "."
                elif name == "." and not last:
                    continue

                if not last:
                    try:
                        dirs.append(
                            os.open(
                                name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dirs[-1]
                            )
                        )
                        continue
                    except NotADirectoryError:
                        pass
                    # The component is a symlink or something else that isn't
                    # a directory. Open it as it is, and look at what it is.
                    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dirs[-1])
                    try:
                        mode = os.fstat(fd).st_mode
                    except BaseException:
                        os.close(fd)
                        raise
                    # It may have become a directory since the first open.
                    if stat.S_ISDIR(mode):
                        dirs.append(fd)
                        continue
                    try:
                        if not stat.S_ISLNK(mode):
                            # What the kernel says for a file used as a directory.
                            raise error(errno.ENOTDIR)
                        hops += 1
                        if hops > MAX_HOPS:
                            raise error(errno.ELOOP)
                        link = os.readlink("", dir_fd=fd)
                    finally:
                        os.close(fd)
                else:
                    opened = open_last(name, flags, dirs[-1])
                    if isinstance(opened, int):
                        return opened
                    link = opened
                    hops += 1
                    if hops > MAX_HOPS:
                        raise error(errno.ELOOP)

                # The link's text replaces the link's own component.
                rest = link + sep + rest
                segment_start = True
        finally:
            for fd in dirs[1:]:
                os.close(fd)


class WalkBeneath(Walk):
    name, semantics, mechanism = "walk-beneath", "beneath", "walk"

    def leave_root(self) -> None:
        """Refuse the request, as RESOLVE_BENEATH does."""
        raise Refused("escape")


class WalkInRoot(Walk):
    name, semantics, mechanism = "walk-in-root", "in_root", "walk"

    def leave_root(self) -> None:
        """Stay at the root, as RESOLVE_IN_ROOT does."""
