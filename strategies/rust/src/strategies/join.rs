// SPDX-License-Identifier: MIT OR Apache-2.0

//! join: the everyday idiom. It joins the request to the root with
//! `Path::join` and opens the result. `Path::join` replaces the root when the
//! request is absolute, so an absolute request opens whatever it names, and
//! nothing stops a `..` or a symlink from leaving the root.

use std::fs::File;
use std::io;
use std::path::{Path, PathBuf};

use super::{Failure, Mechanism, Op, Semantics, Strategy};

pub struct Join {
    root: PathBuf,
}

impl Strategy for Join {
    const NAME: &'static str = "join";
    const SEMANTICS: Semantics = Semantics::Beneath;
    const MECHANISM: Mechanism = Mechanism::Concat;

    fn prepare(root: &Path) -> io::Result<Self> {
        Ok(Join {
            root: root.to_path_buf(),
        })
    }

    fn open(&self, path: &Path, op: Op) -> Result<File, Failure> {
        Ok(op.options().open(self.root.join(path))?)
    }
}
