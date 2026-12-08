// SPDX-License-Identifier: MIT OR Apache-2.0

// Command driver runs the Go strategies as protocol/PROTOCOL.md specifies.
//
// Usage:
//
//	driver list
//	driver once                                  <strategy> <op> <root> <path>
//	driver race                        <seconds> <strategy> <op> <root> <path>
//	driver time [--stop-around-passes]
//	            <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>
//
// Every argument has a fixed place, and the last one is data that may begin
// with "-", so the driver reads os.Args by position instead of using the flag
// package. time's one flag can only come straight after time.
//
// The exit status is 0 when the command ran (a strategy's errors are
// outcomes), 2 for bad arguments, and 1 for anything else that stops the
// driver.
package main

import (
	"bufio"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"syscall"
	"time"
)

// ops maps each operation to the flags it opens with.
var ops = map[string]int{
	"read":    os.O_RDONLY,
	"newfile": os.O_WRONLY | os.O_CREATE | os.O_EXCL,
	"write":   os.O_WRONLY | os.O_CREATE | os.O_TRUNC,
}

func usage(why string) {
	name := filepath.Base(os.Args[0])
	fmt.Fprintf(os.Stderr, `%[1]s: %[2]s
usage: %[1]s list
       %[1]s once                                  <strategy> <op> <root> <path>
       %[1]s race                        <seconds> <strategy> <op> <root> <path>
       %[1]s time [--stop-around-passes]
                <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>
`, name, why)
	os.Exit(2)
}

// stopFlag makes time stop the driver around its measured passes, so that the
// harness can trace them alone. It traces only the main thread, the one whose
// thread ID is the process ID.
const stopFlag = "--stop-around-passes"

// The main goroutine runs on the main thread until init returns, and locking
// it here keeps it there, as --stop-around-passes needs. Other modes leave it
// free to move, as Go programs usually do.
func init() {
	if len(os.Args) > 2 && os.Args[1] == "time" && os.Args[2] == stopFlag {
		runtime.LockOSThread()
	}
}

func main() {
	log.SetFlags(0)
	log.SetPrefix(filepath.Base(os.Args[0]) + ": ")

	if len(os.Args) < 2 {
		usage("no command")
	}
	cmd, args := os.Args[1], os.Args[2:]

	out := bufio.NewWriter(os.Stdout)
	defer out.Flush()

	switch cmd {
	case "list":
		if len(args) != 0 {
			usage("list takes no arguments")
		}
		for _, s := range strategies {
			fmt.Fprintf(out, "STRATEGY %s %s %s\n", s.name, s.semantics, s.mechanism)
		}
	case "once":
		c, path := newCaller(args, false)
		defer c.close()
		once(out, c, path)
	case "race":
		if len(args) != 5 {
			usage("wrong number of arguments")
		}
		seconds := parseSeconds(args[0])
		c, path := newCaller(args[1:], true)
		defer c.close()
		race(out, c, path, seconds)
	case "time":
		stop := len(args) > 0 && args[0] == stopFlag
		if stop {
			args = args[1:]
		}
		if len(args) != 7 {
			usage("wrong number of arguments")
		}
		warmup := parseSeconds(args[0])
		passes, err := strconv.ParseUint(args[1], 10, 64)
		if err != nil || passes == 0 {
			usage("passes must be a decimal integer, at least 1")
		}
		seed, err := strconv.ParseUint(args[2], 10, 64)
		if err != nil {
			usage("the seed must be a decimal integer below 2^64")
		}
		c, requests := newCaller(args[3:], true)
		defer c.close()
		timePasses(out, c, requests, warmup, passes, seed, stop)
	default:
		usage("unknown command")
	}
}

// newCaller reads the arguments every mode that makes calls ends with,
// <strategy> <op> <root> <last>. It prepares the strategy for the root, and
// returns a caller for it with the last argument, which is the request for
// once and race and the file of requests for time. A loop, which makes the
// same call many times, can't take newfile, whose second call would fail
// with EEXIST.
func newCaller(args []string, loop bool) (caller, string) {
	if len(args) != 4 {
		usage("wrong number of arguments")
	}
	name, op, root, last := args[0], args[1], args[2], args[3]
	flag, ok := ops[op]
	if !ok {
		usage("op must be read, newfile or write")
	}
	if loop && op == "newfile" {
		usage("race and time do not take newfile")
	}
	if !filepath.IsAbs(root) {
		usage("root must be an absolute path")
	}
	s, ok := lookup(name)
	if !ok {
		usage("unknown strategy")
	}

	// Created files get mode 0644 exactly.
	syscall.Umask(0)
	o, err := s.prepare(root)
	if err != nil {
		log.Fatalf("preparing %s for %s: %v", name, root, err)
	}
	return caller{o, flag}, last
}

// parseSeconds parses a non-negative decimal number of seconds.
func parseSeconds(s string) time.Duration {
	v, err := strconv.ParseFloat(s, 64)
	// Written this way round, the check also refuses NaN, which ParseFloat
	// accepts.
	if err != nil || !(v >= 0 && v <= (1<<63-1)/1e9) {
		usage("seconds must be a non-negative decimal number")
	}
	return time.Duration(v * float64(time.Second))
}
