// SPDX-License-Identifier: MIT OR Apache-2.0

//! libpathrs: opens through a `pathrs::Root`, which resolves every path as if
//! the root were `/`, so `..` and absolute paths and symlinks stay inside it.
//! An existing file is opened with `Root::open_subpath`. A file the call may
//! create goes through `Root::create_file`, the library's create-or-open: it
//! resolves the parent safely, then opens the last component with
//! `O_CREAT | O_NOFOLLOW`, so it refuses a final symlink with `ELOOP`, even
//! one that resolves inside the root.
//! On a kernel with `openat2`, libpathrs resolves with
//! `RESOLVE_IN_ROOT | RESOLVE_NO_MAGICLINKS`; its own walk is used only where
//! `openat2` is missing, and its public API can't ask for that walk.
//!
//! libpathrs's own errors have a kind and no errno. A safety violation is
//! reported as a refusal, `safety-violation`; the others as the standard
//! library's error of the closest kind, such as `InvalidInput`.
//!
//! State: the root's `Root` handle. `Root::open` requires a fully resolved
//! path, and opens it with `O_NOFOLLOW`, so the root is canonicalized first,
//! as the documentation asks.

use std::fs::{self, File, Permissions};
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use pathrs::Root;
use pathrs::error::{Error, ErrorKind};
use pathrs::flags::OpenFlags;

use super::{Failure, Mechanism, Op, Refusal, Semantics, Strategy};

pub struct Libpathrs {
    root: Root,
}

impl From<Error> for Failure {
    /// A system call's error keeps its errno. A safety violation is
    /// libpathrs refusing the request. Its other errors have no errno, so
    /// they become the standard library's error of the closest kind, which
    /// the driver labels by kind.
    fn from(e: Error) -> Self {
        let kind = match e.kind() {
            ErrorKind::OsError(Some(n)) => return Failure::Io(io::Error::from_raw_os_error(n)),
            ErrorKind::SafetyViolation => return Failure::Refused(Refusal::SafetyViolation),
            ErrorKind::InvalidArgument => io::ErrorKind::InvalidInput,
            ErrorKind::NotImplemented | ErrorKind::NotSupported => io::ErrorKind::Unsupported,
            // An internal error, a system error without an errno, or a kind
            // added after this was written (ErrorKind is non_exhaustive).
            _ => io::ErrorKind::Other,
        };
        Failure::Io(io::Error::new(kind, e))
    }
}

impl Strategy for Libpathrs {
    const NAME: &'static str = "libpathrs";
    const SEMANTICS: Semantics = Semantics::InRoot;
    const MECHANISM: Mechanism = Mechanism::Openat2;

    fn prepare(root: &Path) -> io::Result<Self> {
        Ok(Libpathrs {
            root: Root::open(fs::canonicalize(root)?).map_err(io::Error::other)?,
        })
    }

    fn open(&self, path: &Path, op: Op) -> Result<File, Failure> {
        let perm = Permissions::from_mode(0o644);
        Ok(match op {
            Op::Read => self.root.open_subpath(path, OpenFlags::O_RDONLY)?,
            Op::NewFile => {
                self.root
                    .create_file(path, OpenFlags::O_WRONLY | OpenFlags::O_EXCL, &perm)?
            }
            Op::Write => {
                self.root
                    .create_file(path, OpenFlags::O_WRONLY | OpenFlags::O_TRUNC, &perm)?
            }
        })
    }
}
