// SPDX-License-Identifier: MIT OR Apache-2.0

//! The strategies the driver offers. Each one is prepared once with the root,
//! then opens requests under it.

mod canonicalize;
mod cap_std;
mod join;
mod libpathrs;

use std::ffi::OsStr;
use std::fmt;
use std::fs::{File, OpenOptions};
use std::io;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

use nix::errno::Errno;

use crate::args::Run;
use crate::modes;
use canonicalize::Canonicalize;
use cap_std::CapStd;
use join::Join;
use libpathrs::Libpathrs;

/// The operation a call makes, as in the fixtures.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Op {
    /// `O_RDONLY`.
    Read,
    /// `O_WRONLY | O_CREAT | O_EXCL`.
    NewFile,
    /// `O_WRONLY | O_CREAT | O_TRUNC`.
    Write,
}

impl Op {
    pub fn parse(s: &OsStr) -> Option<Op> {
        match s.as_encoded_bytes() {
            b"read" => Some(Op::Read),
            b"newfile" => Some(Op::NewFile),
            b"write" => Some(Op::Write),
            _ => None,
        }
    }

    /// Return options that open a file for this operation. Created files get
    /// mode 0644, which the driver's umask of 0 leaves as it is. The standard
    /// library adds `O_CLOEXEC` itself.
    pub fn options(self) -> OpenOptions {
        let mut o = OpenOptions::new();
        match self {
            Op::Read => o.read(true),
            Op::NewFile => o.write(true).create_new(true),
            Op::Write => o.write(true).create(true).truncate(true),
        };
        o.mode(0o644);
        o
    }

    /// Whether the operation may create the file.
    pub fn creates(self) -> bool {
        self != Op::Read
    }
}

/// Why a call failed: an error from the system, or the strategy's own refusal.
pub enum Failure {
    Io(io::Error),
    Refused(Refusal),
}

/// A reason a strategy, or the library it uses, refuses a request itself,
/// rather than the kernel refusing it. Each one is reported as a lowercase
/// label, which keeps it apart from errno names.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Refusal {
    /// The path would leave the root.
    Escape,
    /// libpathrs saw something it couldn't make safe.
    SafetyViolation,
}

impl fmt::Display for Refusal {
    /// Write the refusal's label.
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str(match self {
            Refusal::Escape => "escape",
            Refusal::SafetyViolation => "safety-violation",
        })
    }
}

/// The label a failure is reported with, kept as the values it is written
/// from: counting outcomes then compares and copies numbers, and the name is
/// formatted only when the outcome is printed, outside the timed calls.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum FailureLabel {
    Errno(i32),
    Kind(io::ErrorKind),
    Refused(Refusal),
}

impl From<&Failure> for FailureLabel {
    fn from(f: &Failure) -> Self {
        match f {
            Failure::Refused(r) => FailureLabel::Refused(*r),
            Failure::Io(e) => match e.raw_os_error() {
                Some(n) => FailureLabel::Errno(n),
                None => FailureLabel::Kind(e.kind()),
            },
        }
    }
}

impl fmt::Display for FailureLabel {
    /// Write the label: the errno's name, or `E<number>` for one nix can't
    /// name; the error's kind, which is the standard library's own name for
    /// an error without an errno; or the refusal's label.
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        match self {
            FailureLabel::Errno(n) => match Errno::from_raw(*n) {
                Errno::UnknownErrno => write!(f, "E{n}"),
                errno => write!(f, "{errno:?}"),
            },
            FailureLabel::Kind(kind) => write!(f, "{kind:?}"),
            FailureLabel::Refused(r) => write!(f, "{r}"),
        }
    }
}

impl From<io::Error> for Failure {
    fn from(e: io::Error) -> Self {
        Failure::Io(e)
    }
}

/// A path-handling strategy: its name and semantics, how to prepare it for a
/// root, and how it opens requests under that root.
pub trait Strategy: Sized {
    const NAME: &'static str;
    const SEMANTICS: Semantics;
    const MECHANISM: Mechanism;

    /// Prepare whatever the strategy keeps for `root`, before the first call.
    fn prepare(root: &Path) -> io::Result<Self>;

    /// Resolve `path` under the root and open it for `op`.
    fn open(&self, path: &Path, op: Op) -> Result<File, Failure>;
}

/// Which expectations judge a strategy: `Beneath` refuses a path that would
/// leave the root, as `RESOLVE_BENEATH` does, and `InRoot` resolves paths as
/// if the root were `/`, as `RESOLVE_IN_ROOT` does.
#[derive(Clone, Copy)]
pub enum Semantics {
    Beneath,
    InRoot,
}

impl fmt::Display for Semantics {
    /// Write the semantics' name, as `list` gives it.
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str(match self {
            Semantics::Beneath => "beneath",
            Semantics::InRoot => "in_root",
        })
    }
}

/// How a strategy finds the file, so that strategies in different languages
/// can be compared: see the protocol's `list`. Only the mechanisms this
/// driver's strategies use are here.
#[derive(Clone, Copy)]
pub enum Mechanism {
    Concat,
    Resolve,
    Openat2,
}

impl fmt::Display for Mechanism {
    /// Write the mechanism's name, as `list` gives it.
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str(match self {
            Mechanism::Concat => "concat",
            Mechanism::Resolve => "resolve",
            Mechanism::Openat2 => "openat2",
        })
    }
}

/// A strategy the driver offers: its name, semantics and mechanism, for `list` and for
/// finding it by name, and the function that runs a command with it. That
/// function is `modes::run` compiled for the strategy's type, so the timed
/// calls aren't dispatched through a vtable.
pub struct StrategyEntry {
    pub name: &'static str,
    pub semantics: Semantics,
    pub mechanism: Mechanism,
    pub run: fn(&Run),
}

impl StrategyEntry {
    const fn of<S: Strategy>() -> StrategyEntry {
        StrategyEntry {
            name: S::NAME,
            semantics: S::SEMANTICS,
            mechanism: S::MECHANISM,
            run: modes::run::<S>,
        }
    }
}

pub const STRATEGIES: &[StrategyEntry] = &[
    StrategyEntry::of::<Join>(),
    StrategyEntry::of::<Canonicalize>(),
    StrategyEntry::of::<CapStd>(),
    StrategyEntry::of::<Libpathrs>(),
];
