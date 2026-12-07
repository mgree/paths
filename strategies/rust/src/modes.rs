// SPDX-License-Identifier: MIT OR Apache-2.0

//! The modes that make calls: `once`, `race` and `time`. Output goes through
//! `println!`: standard output is line-buffered, so each line is one write,
//! and nothing is written while calls are being timed.

use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process;
use std::time::{Duration, Instant};

use rustix::io::Errno;
use rustix::process::{PTracer, Pid, Signal, getpid, getppid, kill_process, set_ptracer};

use crate::args::{Mode, Run};
use crate::hist;
use crate::order::SplitMix64;
use crate::outcome::{Outcome, Outcomes};
use crate::strategies::{FailureLabel, Op, Strategy};
use crate::{die, program_name, usage};

struct Call<S> {
    strategy: S,
    op: Op,
}

impl<S: Strategy> Call<S> {
    /// Make one call and close what it opened. If `identify`, fstat the result
    /// first, to identify the file, and return how long that took, because
    /// that time isn't the strategy's.
    fn make(&self, path: &Path, identify: bool) -> (Outcome, Duration) {
        match self.strategy.open(path, self.op) {
            Err(f) => (Err(FailureLabel::from(&f)), Duration::ZERO),
            Ok(file) if identify => {
                let t0 = Instant::now();
                let m = file.metadata().unwrap_or_else(|e| die("fstat", &e));
                (Ok(Some((m.dev(), m.ino()))), t0.elapsed())
            }
            Ok(_) => (Ok(None), Duration::ZERO),
        }
    }
}

/// Prepare strategy `S` for the command's root, and run the command's mode
/// with it.
pub fn run<S: Strategy>(run: &Run) {
    let strategy = S::prepare(run.root).unwrap_or_else(|e| {
        let root = run.root.display();
        eprintln!("{}: preparing {} for {root}: {e}", program_name(), S::NAME);
        process::exit(1);
    });
    let c = Call {
        strategy,
        op: run.op,
    };
    match run.mode {
        Mode::Once => once(&c, run.last),
        Mode::Race(seconds) => race(&c, run.last, seconds),
        Mode::Time {
            warmup,
            passes,
            seed,
            stop_around_passes,
        } => time(&c, run.last, warmup, passes, seed, stop_around_passes),
    }
}

fn once<S: Strategy>(c: &Call<S>, path: &Path) {
    let t0 = Instant::now();
    let (outcome, paused) = c.make(path, true);
    let elapsed = t0.elapsed() - paused;
    let mut os = Outcomes::new(false);
    os.count(outcome);
    print!("{os}");
    println!("TIME {}", elapsed.as_nanos());
}

fn race<S: Strategy>(c: &Call<S>, path: &Path, seconds: Duration) {
    let deadline = Instant::now()
        .checked_add(seconds)
        .unwrap_or_else(|| usage("the race is too long"));
    let mut os = Outcomes::new(false);
    loop {
        os.count(c.make(path, true).0);
        if Instant::now() >= deadline {
            break;
        }
    }
    print!("{os}");
}

/// Read the file of requests at `path`, each followed by a NUL, then make
/// whole warm-up passes until `warmup` has passed, then the measured passes.
/// The warm-up shuffles a copy of the requests with a generator of its own,
/// started from the seed's complement, so the measured passes make the same
/// calls in the same order however many warm-up passes there were.
///
/// With `stop_around_passes`, the driver stops with SIGSTOP just before the
/// first measured pass and just after the last, so that the harness can trace
/// the measured passes alone. The process ID is read once, beforehand, so each
/// stop is one `kill` call.
fn time<S: Strategy>(
    c: &Call<S>,
    path: &Path,
    warmup: Duration,
    passes: u64,
    seed: u64,
    stop_around_passes: bool,
) {
    // The requests stay in the one buffer the file is read into, and each
    // Path borrows its bytes from it.
    let requests = std::fs::read(path).unwrap_or_else(|e| die(&path.display().to_string(), &e));
    let Some((&0, requests)) = requests.split_last() else {
        usage("requests must be NUL-terminated, and there must be at least one");
    };
    // With the last NUL split off, splitting at each NUL gives one request
    // per NUL.
    let mut order: Vec<&Path> = requests
        .split(|b| *b == 0)
        .map(|r| Path::new(OsStr::from_bytes(r)))
        .collect();

    // warm up passes
    let mut warmup_order = order.clone();
    let mut warmup_rng = SplitMix64::new(!seed);
    let mut warmup_passes: u64 = 0;
    let warmup_end = Instant::now()
        .checked_add(warmup)
        .unwrap_or_else(|| usage("the warm-up is too long"));
    while Instant::now() < warmup_end {
        warmup_rng.shuffle(&mut warmup_order);
        for r in &warmup_order {
            // The warm-up's outcomes aren't counted.
            let _ = c.make(r, false);
        }
        warmup_passes += 1;
    }
    drop(warmup_order);
    let me = stop_around_passes.then(getpid);
    // The harness's strace attaches at the first stop. Yama, at the
    // ptrace_scope of 1 that Ubuntu sets, lets a process trace only its
    // descendants, and that strace is the driver's sibling. Naming the parent
    // with PR_SET_PTRACER lets the parent's descendants trace the driver.
    // Without Yama, prctl fails with EINVAL, and there is nothing to allow.
    // getppid gives None only when the parent is in another PID namespace,
    // where no harness could trace from.
    if stop_around_passes && let Some(parent) = getppid() {
        match set_ptracer(PTracer::ProcessID(parent)) {
            Ok(()) | Err(Errno::INVAL) => {}
            Err(e) => die("prctl", &e.into()),
        }
    }
    stop(me);

    // actual passes
    let mut rng = SplitMix64::new(seed);
    let mut os = Outcomes::new(true);
    let mut total: u128 = 0;
    for _ in 0..passes {
        rng.shuffle(&mut order);
        for r in &order {
            let t0 = Instant::now();
            let (outcome, _) = c.make(r, false);
            let took = t0.elapsed().as_nanos();
            total += took;
            let ns = u64::try_from(took).unwrap_or(u64::MAX);
            let counts = os.count(outcome).hist.as_mut();
            counts.expect("time keeps histograms")[hist::bucket(ns)] += 1;
        }
    }
    stop(me);

    // outcomes
    print!("{os}");
    println!("TIME {total}");
    println!("WARMUP {warmup_passes}");
    for (o, t) in os.tallies.iter().enumerate() {
        let Some(hist) = &t.hist else { continue };
        for (i, &n) in hist.iter().enumerate() {
            if n != 0 {
                println!("HIST {o} {} {n}", hist::lower(i));
            }
        }
    }
}

/// Stop the driver with SIGSTOP, if `me` holds its process ID.
fn stop(me: Option<Pid>) {
    if let Some(me) = me {
        kill_process(me, Signal::STOP).unwrap_or_else(|e| die("kill", &e.into()));
    }
}
