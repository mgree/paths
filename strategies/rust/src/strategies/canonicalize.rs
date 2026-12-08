// SPDX-License-Identifier: MIT OR Apache-2.0

//! canonicalize: resolve, then check. It joins the request to the root,
//! resolves the result with `fs::canonicalize` (realpath(3)), checks with
//! `Path::starts_with` that it is the root or below it (comparing whole
//! components), and opens it. When the file doesn't exist yet and the call
//! may create it, `canonicalize` fails with `NotFound`, so the parent is
//! resolved and the last component appended, as such code usually does. The
//! check and the open are separate lookups, so anything that changes in
//! between is not caught.
//!
//! State: the root's canonical path, resolved once, so that it can be compared
//! directly with what `canonicalize` returns for each request.

use std::fs::{self, File};
use std::io::{self, ErrorKind};
use std::path::{Path, PathBuf};

use super::{Failure, Mechanism, Op, Refusal, Semantics, Strategy};

pub struct Canonicalize {
    root: PathBuf,
}

impl Strategy for Canonicalize {
    const NAME: &'static str = "canonicalize";
    const SEMANTICS: Semantics = Semantics::Beneath;
    const MECHANISM: Mechanism = Mechanism::Resolve;

    fn prepare(root: &Path) -> io::Result<Self> {
        Ok(Canonicalize {
            root: fs::canonicalize(root)?,
        })
    }

    fn open(&self, path: &Path, op: Op) -> Result<File, Failure> {
        let full = self.root.join(path);
        let resolved = match fs::canonicalize(&full) {
            Ok(p) => p,
            Err(e) if e.kind() == ErrorKind::NotFound && op.creates() => {
                // A path that ends in `..` or names `/` has no last component
                // to append, so the error stands.
                let (Some(parent), Some(name)) = (full.parent(), full.file_name()) else {
                    return Err(e.into());
                };
                fs::canonicalize(parent)?.join(name)
            }
            Err(e) => return Err(e.into()),
        };
        if !resolved.starts_with(&self.root) {
            return Err(Failure::Refused(Refusal::Escape));
        }
        Ok(op.options().open(resolved)?)
    }
}
