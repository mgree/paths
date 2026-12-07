// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"slices"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// A caller makes calls with one strategy and one operation.
type caller struct {
	opener opener
	flag   int
}

// close releases what the strategy keeps, such as an os.Root's descriptor, so
// that a check for leaked descriptors finds only what the calls left open.
func (c caller) close() {
	if err := c.opener.Close(); err != nil {
		log.Fatal(err)
	}
}

// call makes one call and closes what it opened. If identify, it fstats the
// file first, to identify it, and returns how long that took, because that
// time isn't the strategy's.
func (c caller) call(name string, identify bool) (outcome, time.Duration) {
	f, err := c.opener.OpenFile(name, c.flag, 0o644)
	if err != nil {
		return failure(err), 0
	}
	defer f.Close()
	if !identify {
		return outcome{ok: true}, 0
	}
	start := time.Now()
	fi, err := f.Stat()
	if err != nil {
		log.Fatalf("fstat: %v", err)
	}
	st := fi.Sys().(*syscall.Stat_t)
	o := outcome{ok: true, identified: true, dev: uint64(st.Dev), ino: st.Ino}
	return o, time.Since(start)
}

func once(w io.Writer, c caller, name string) {
	start := time.Now()
	o, paused := c.call(name, true)
	elapsed := time.Since(start) - paused

	t := newTally(false)
	t.add(o)
	t.writeOutcomes(w)
	fmt.Fprintf(w, "TIME %d\n", elapsed.Nanoseconds())
}

func race(w io.Writer, c caller, name string, d time.Duration) {
	t := newTally(false)
	deadline := time.Now().Add(d)
	for {
		o, _ := c.call(name, true)
		t.add(o)
		if !time.Now().Before(deadline) {
			break
		}
	}
	t.writeOutcomes(w)
}

// timePasses reads the file of requests, each followed by a NUL, then makes
// whole warm-up passes until warmup has passed, then the measured passes.
// The warm-up shuffles a copy of the requests with a generator of its own,
// started from the seed's complement, so the measured passes make the same
// calls in the same order however many warm-up passes there were.
//
// With stop, the driver stops with SIGSTOP just before the first measured
// pass and just after the last. The process ID is read once, beforehand, so
// each stop is one kill call.
func timePasses(w io.Writer, c caller, file string, warmup time.Duration, passes, seed uint64, stop bool) {
	data, err := os.ReadFile(file)
	if err != nil {
		log.Fatal(err)
	}
	data, ok := bytes.CutSuffix(data, []byte{0})
	if !ok {
		usage("requests must be NUL-terminated, and there must be at least one")
	}
	requests := strings.Split(string(data), "\x00")

	warm := slices.Clone(requests)
	warmRNG := splitMix64(^seed)
	warmPasses := 0
	for end := time.Now().Add(warmup); time.Now().Before(end); warmPasses++ {
		warmRNG.shuffle(warm)
		for _, r := range warm {
			c.call(r, false) // The warm-up's outcomes aren't counted.
		}
	}

	pid := 0
	if stop {
		pid = syscall.Getpid()
		// The harness's strace attaches at the first stop. Yama, at the
		// ptrace_scope of 1 that Ubuntu sets, lets a process trace only its
		// descendants, and that strace is the driver's sibling. Naming the
		// parent with PR_SET_PTRACER lets the parent's descendants trace the
		// driver. Without Yama, prctl fails with EINVAL, and there is nothing
		// to allow.
		err := unix.Prctl(unix.PR_SET_PTRACER, uintptr(os.Getppid()), 0, 0, 0)
		if err != nil && !errors.Is(err, unix.EINVAL) {
			log.Fatal(err)
		}
	}
	stopIf(pid)
	rng := splitMix64(seed)
	t := newTally(true)
	var total time.Duration
	for range passes {
		rng.shuffle(requests)
		for _, r := range requests {
			start := time.Now()
			o, _ := c.call(r, false)
			took := time.Since(start)
			total += took
			t.add(o).hist[bucket(uint64(took))]++
		}
	}
	stopIf(pid)

	t.writeOutcomes(w)
	fmt.Fprintf(w, "TIME %d\n", total.Nanoseconds())
	fmt.Fprintf(w, "WARMUP %d\n", warmPasses)
	t.writeHists(w)
}

// stopIf stops the driver with SIGSTOP, if pid is its process ID, not 0.
func stopIf(pid int) {
	if pid != 0 {
		if err := syscall.Kill(pid, syscall.SIGSTOP); err != nil {
			log.Fatal(err)
		}
	}
}
