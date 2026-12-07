// SPDX-License-Identifier: MIT OR Apache-2.0

//! Parsing a command line as protocol/PROTOCOL.md specifies it. Every argument
//! has a fixed place, and the last one, a request or a file of requests, is
//! data: it may be empty, begin with `-`, or be `--`. We don't bother with clap
//! or even `--` because things are simple and we want raw `OsStr`s.

use std::ffi::{OsStr, OsString};
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use std::time::Duration;

use crate::strategies::{Op, STRATEGIES, StrategyEntry};

/// How a command makes its calls.
pub enum Mode {
    Once,
    Race(Duration),
    Time {
        warmup: Duration,
        passes: u64,
        seed: u64,
        /// Stop with SIGSTOP just before the first measured pass and just
        /// after the last, so a tracer can attach for the passes alone.
        stop_around_passes: bool,
    },
}

/// A command that makes calls: the mode, the strategy, the operation, the
/// root, and the last argument, which is the request for `once` and `race` and
/// the file of requests for `time`.
pub struct Run<'a> {
    pub mode: Mode,
    pub strategy: &'static StrategyEntry,
    pub op: Op,
    pub root: &'a Path,
    pub last: &'a Path,
}

pub enum Command<'a> {
    List,
    Run(Run<'a>),
}

impl<'a> Command<'a> {
    /// Parse the program's arguments, or return why they are wrong.
    pub fn parse(args: &'a [OsString]) -> Result<Self, &'static str> {
        let (mode, rest) = match args {
            [] | [_] => return Err("no command"),
            [_, cmd] if *cmd == "list" => return Ok(Command::List),
            [_, cmd, ..] if *cmd == "list" => return Err("list takes no arguments"),
            [_, cmd, rest @ ..] if *cmd == "once" => (Mode::Once, rest),
            [_, cmd, seconds, rest @ ..] if *cmd == "race" => {
                (Mode::Race(parse_seconds(seconds)?), rest)
            }
            [_, cmd, rest @ ..] if *cmd == "time" => {
                let (stop_around_passes, rest) = match rest {
                    [flag, rest @ ..] if *flag == "--stop-around-passes" => (true, rest),
                    _ => (false, rest),
                };
                let [warmup, passes, seed, rest @ ..] = rest else {
                    return Err("wrong number of arguments");
                };
                let mode = Mode::Time {
                    warmup: parse_seconds(warmup)?,
                    passes: parse_count(passes).ok_or("passes must be a decimal integer")?,
                    seed: parse_count(seed)
                        .ok_or("the seed must be a decimal integer below 2^64")?,
                    stop_around_passes,
                };
                (mode, rest)
            }
            [_, cmd, ..] if *cmd == "race" => {
                return Err("wrong number of arguments");
            }
            [_, _, ..] => return Err("unknown command"),
        };
        let [strategy, op, root, last] = rest else {
            return Err("wrong number of arguments");
        };
        let op = Op::parse(op).ok_or("op must be read, newfile or write")?;
        if matches!(mode, Mode::Time { passes: 0, .. }) {
            return Err("there must be at least one measured pass");
        }
        if op == Op::NewFile && !matches!(mode, Mode::Once) {
            return Err("race and time do not take newfile");
        }
        let root = Path::new(root);
        if !root.is_absolute() {
            return Err("root must be an absolute path");
        }
        let strategy = STRATEGIES
            .iter()
            .find(|s| *strategy == *s.name)
            .ok_or("unknown strategy")?;
        Ok(Command::Run(Run {
            mode,
            strategy,
            op,
            root,
            last: Path::new(last),
        }))
    }
}

fn parse_seconds(s: &OsStr) -> Result<Duration, &'static str> {
    s.to_str()
        .and_then(|s| s.parse::<f64>().ok())
        .filter(|v| v.is_finite())
        .and_then(|v| Duration::try_from_secs_f64(v).ok())
        .ok_or("seconds must be a non-negative decimal number")
}

/// Parse a decimal integer from 0 to 2^64 - 1: digits only, with no sign or
/// spaces, which `str::parse` alone would allow.
fn parse_count(s: &OsStr) -> Option<u64> {
    let b = s.as_bytes();
    if b.is_empty() || !b.iter().all(u8::is_ascii_digit) {
        return None;
    }
    s.to_str()?.parse().ok()
}
