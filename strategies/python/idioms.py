# SPDX-License-Identifier: MIT OR Apache-2.0

"""The ways ordinary Python code opens a file under a root, using only the
standard library."""

import os
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from typing import IO

from strategy import Op, Refused, Strategy, Unsupported


class Join(Strategy):
    """join: open(os.path.join(root, path)). os.path.join discards the root
    when the request is absolute."""

    name, semantics, mechanism = "join", "beneath", "concat"

    def __init__(self, root: str):
        self.root = root

    def open(self, path: str, op: Op) -> IO[bytes]:
        return open(os.path.join(self.root, path), op.mode)


class Pathlib(Strategy):
    """pathlib: (Path(root) / path).open(). The / operator discards the root
    when the request is absolute, as os.path.join does. A Path also drops "."
    components, repeated slashes and a trailing slash, but keeps "..", which
    can't be removed without looking at the tree."""

    name, semantics, mechanism = "pathlib", "beneath", "concat"

    def __init__(self, root: str):
        self.root = Path(root)

    def open(self, path: str, op: Op) -> IO[bytes]:
        return (self.root / path).open(op.mode)


class Realpath(Strategy):
    """realpath: resolve, then check. It joins the request to the root,
    resolves symlinks with os.path.realpath, checks with os.path.commonpath
    that the result is the root or below it, and opens it. realpath doesn't
    fail on a component that doesn't exist; it keeps the rest of the path as
    it is, so a file about to be created needs no special case. The check and
    the open are separate lookups, so anything that changes in between is not
    caught.

    The root is resolved once, so that it can be compared directly with what
    realpath returns for each request."""

    name, semantics, mechanism = "realpath", "beneath", "resolve"

    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def open(self, path: str, op: Op) -> IO[bytes]:
        resolved = os.path.realpath(os.path.join(self.root, path))
        if os.path.commonpath([self.root, resolved]) != self.root:
            raise Refused("escape")
        return open(resolved, op.mode)


class Resolve(Strategy):
    """resolve: realpath's pathlib form. It resolves (Path(root) / path) with
    Path.resolve, checks Path.is_relative_to the resolved root, and opens it.

    Before Python 3.13, Path.resolve turns the kernel's ELOOP into a
    RuntimeError raised from the OSError, so the strategy raises that OSError
    again, as later versions do."""

    name, semantics, mechanism = "resolve", "beneath", "resolve"

    def __init__(self, root: str):
        self.root = Path(root).resolve()

    def open(self, path: str, op: Op) -> IO[bytes]:
        try:
            resolved = (self.root / path).resolve()
        except RuntimeError as e:
            if isinstance(e.__context__, OSError):
                raise e.__context__ from None
            raise
        if not resolved.is_relative_to(self.root):
            raise Refused("escape")
        return resolved.open(op.mode)


class HttpServer(Strategy):
    """http-server: how http.server's SimpleHTTPRequestHandler maps a request
    to a file, then opens it as the handler does. It calls the handler's own
    translate_path, which percent-decodes the request, cleans it with
    posixpath.normpath, drops every ".", ".." and empty component that is
    left, and joins the rest to the served directory. So ".." and absolute
    paths stay inside the root, which is in_root semantics, but symlinks are
    followed wherever they lead. The handler only reads.

    translate_path needs only the handler's directory, so the strategy makes a
    handler without a request: __init__ would start serving one."""

    name, semantics, mechanism = "http-server", "in_root", "logical"

    def __init__(self, root: str):
        self.handler = SimpleHTTPRequestHandler.__new__(SimpleHTTPRequestHandler)
        self.handler.directory = root

    def open(self, path: str, op: Op) -> IO[bytes]:
        if op is not Op.READ:
            raise Unsupported()
        return open(self.handler.translate_path(path), "rb")
