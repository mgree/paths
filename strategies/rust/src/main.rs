// SPDX-License-Identifier: MIT OR Apache-2.0

//! The Rust driver: runs the strategies in strategies/ as protocol/PROTOCOL.md
//! specifies.
//!
//! ```text
//! driver list
//! driver once                                  <strategy> <op> <root> <path>
//! driver race                        <seconds> <strategy> <op> <root> <path>
//! driver time <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>
//! ```
//!
//! Exit status: 0 when the command ran (a strategy's errors are outcomes); 2
//! for bad arguments; 1 for anything else that stops the driver.

mod args;
mod hist;
mod modes;
mod order;
mod outcome;
mod strategies;

use std::ffi::OsString;
use std::io;
use std::path::Path;
use std::process;
use std::sync::OnceLock;

use rustix::fs::Mode;
use rustix::process::umask;

use args::Command;
use strategies::STRATEGIES;

use crate::strategies::StrategyEntry;

/// The name the driver was run as, for messages.
static NAME: OnceLock<String> = OnceLock::new();

fn program_name() -> &'static str {
    NAME.get().map_or("driver", String::as_str)
}

/// Report bad arguments and stop.
fn usage(why: &str) -> ! {
    let n = program_name();
    eprintln!(
        "{n}: {why}\n\
         usage: {n} list\n       \
         {n} once                                  <strategy> <op> <root> <path>\n       \
         {n} race                        <seconds> <strategy> <op> <root> <path>\n       \
         {n} time [--stop-around-passes]\n                \
         <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>"
    );
    process::exit(2);
}

/// Report a failed system call and stop.
fn die(what: &str, e: &io::Error) -> ! {
    eprintln!("{}: {what}: {e}", program_name());
    process::exit(1);
}

fn main() {
    let args: Vec<OsString> = std::env::args_os().collect();
    if let Some(n) = args.first().and_then(|a| Path::new(a).file_name()) {
        let _ = NAME.set(n.to_string_lossy().into_owned());
    }
    match Command::parse(&args).unwrap_or_else(|why| usage(why)) {
        Command::List => {
            for StrategyEntry {
                name,
                semantics,
                mechanism,
                ..
            } in STRATEGIES
            {
                println!("STRATEGY {name} {semantics} {mechanism}");
            }
        }
        Command::Run(cmd) => {
            umask(Mode::empty());
            let run = cmd.strategy.run;
            run(&cmd);
        }
    }
}
