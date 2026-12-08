// SPDX-License-Identifier: MIT OR Apache-2.0

//! cap-std: opens through a `cap_std::fs::Dir`, a handle on the root that
//! every path is resolved beneath. `Dir::open_with` refuses a path that would
//! leave the root, by `..`, an absolute path or a symlink, with a
//! `PermissionDenied` error that has no errno. On Linux it resolves with one
//! `openat2(RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS)`, retrying `EAGAIN` four
//! times, and falls back to its own walk only where `openat2` is missing or a
//! seccomp filter refuses it, so this strategy measures the `openat2` path.
//!
//! State: the root's `Dir`, opened once with ambient authority, which is how
//! cap-std code gets its first handle.

use std::io;
use std::path::Path;

use cap_std::ambient_authority;
use cap_std::fs::{Dir, OpenOptions, OpenOptionsExt};

use super::{Failure, Mechanism, Op, Semantics, Strategy};

pub struct CapStd {
    root: Dir,
}

/// Return cap-std's options for `op`, set as `Op::options` sets the standard
/// library's.
fn options(op: Op) -> OpenOptions {
    let mut o = OpenOptions::new();
    match op {
        Op::Read => o.read(true),
        Op::NewFile => o.write(true).create_new(true),
        Op::Write => o.write(true).create(true).truncate(true),
    };
    o.mode(0o644);
    o
}

impl Strategy for CapStd {
    const NAME: &'static str = "cap-std";
    const SEMANTICS: Semantics = Semantics::Beneath;
    const MECHANISM: Mechanism = Mechanism::Openat2;

    fn prepare(root: &Path) -> io::Result<Self> {
        Ok(CapStd {
            root: Dir::open_ambient_dir(root, ambient_authority())?,
        })
    }

    fn open(&self, path: &Path, op: Op) -> Result<std::fs::File, Failure> {
        Ok(self.root.open_with(path, &options(op))?.into_std())
    }
}
