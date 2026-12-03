// SPDX-License-Identifier: MIT OR Apache-2.0

//! What calls did, tallied and written as protocol/PROTOCOL.md's `OUTCOME`
//! lines.

use std::fmt;

use crate::hist::BUCKETS;
use crate::strategies::FailureLabel;

/// A file's identity: its device and inode numbers.
pub type FileId = (u64, u64);

/// What one call did: it opened a file, identified when the mode asks for
/// that, or it failed, with a label naming the error.
pub type Outcome = Result<Option<FileId>, FailureLabel>;

/// How many calls had one outcome, with a histogram of their times when the
/// mode keeps one: `time` does, and the other modes don't.
pub struct Tally {
    pub outcome: Outcome,
    pub count: u64,
    pub hist: Option<Box<[u64; BUCKETS]>>,
}

impl fmt::Display for Tally {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        let n = self.count;
        match &self.outcome {
            Ok(Some((dev, ino))) => write!(f, "OUTCOME {n} ok {dev} {ino}"),
            Ok(None) => write!(f, "OUTCOME {n} ok"),
            Err(label) => write!(f, "OUTCOME {n} error {label}"),
        }
    }
}

/// The distinct outcomes of a run, in the order they first happened.
pub struct Outcomes {
    pub tallies: Vec<Tally>,
    with_hist: bool,
}

impl Outcomes {
    pub fn new(with_hist: bool) -> Self {
        Outcomes {
            tallies: Vec::new(),
            with_hist,
        }
    }

    /// Add one outcome, and return its tally. The search is linear, which is
    /// fine for the few distinct outcomes a run has.
    pub fn count(&mut self, outcome: Outcome) -> &mut Tally {
        let i = match self.tallies.iter().position(|t| t.outcome == outcome) {
            Some(i) => i,
            None => {
                self.tallies.push(Tally {
                    outcome,
                    count: 0,
                    hist: self.with_hist.then(|| Box::new([0; BUCKETS])),
                });
                self.tallies.len() - 1
            }
        };
        let t = &mut self.tallies[i];
        t.count += 1;
        t
    }
}

impl fmt::Display for Outcomes {
    /// One `OUTCOME` line for each distinct outcome.
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        for t in &self.tallies {
            writeln!(f, "{t}")?;
        }
        Ok(())
    }
}
