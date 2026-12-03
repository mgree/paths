// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

// An outcome is what one call did: it opened a file, identified by its
// device and inode numbers when the mode asks for that, or it failed with an
// errno or, for an error without one, a label. Outcomes are comparable, so
// they can be map keys, and the error's name is formatted only when the
// outcome is printed, outside the timed calls.
type outcome struct {
	ok         bool
	identified bool
	dev, ino   uint64
	errno      syscall.Errno
	label      string
}

func failure(err error) outcome {
	if errno, ok := errors.AsType[syscall.Errno](err); ok {
		return outcome{errno: errno}
	}
	return outcome{label: label(err)}
}

// labels names the standard library's errors that have no errno. It makes
// them with errors.New and doesn't export them, so they can be told apart
// only by their messages.
var labels = map[string]string{
	"path escapes from parent":     "escape",         // os.Root
	"EvalSymlinks: too many links": "too-many-links", // filepath.EvalSymlinks
}

// label names an error without an errno. Labels are lowercase, which keeps
// them apart from errno names. An error the driver doesn't know is labeled
// by its message, with dashes for spaces.
func label(err error) string {
	switch {
	case errors.Is(err, errEscape):
		return "escape"
	case errors.Is(err, errors.ErrUnsupported):
		return "unsupported" // PROTOCOL.md reserves this label
	case errors.Is(err, fs.ErrInvalid):
		return "invalid" // an fs.FS refusing a name that fs.ValidPath rejects
	}
	if pe, ok := errors.AsType[*fs.PathError](err); ok {
		err = pe.Err
	}
	msg := err.Error()
	if l, ok := labels[msg]; ok {
		return l
	}
	return strings.ToLower(strings.Join(strings.Fields(msg), "-"))
}

// String gives the outcome as an OUTCOME line gives it, after the count.
func (o outcome) String() string {
	switch {
	case o.ok && o.identified:
		return fmt.Sprintf("ok %d %d", o.dev, o.ino)
	case o.ok:
		return "ok"
	case o.label != "":
		return "error " + o.label
	}
	if name := unix.ErrnoName(o.errno); name != "" {
		return "error " + name
	}
	return fmt.Sprintf("error E%d", int(o.errno))
}

// A tally counts calls by outcome, and keeps the outcomes in the order they
// first happened. In time mode it also keeps a histogram of each outcome's
// call times.
type tally struct {
	order   []outcome
	entries map[outcome]*entry
	hists   bool
}

type entry struct {
	n    uint64
	hist *[buckets]uint64 // nil unless the tally keeps histograms
}

func newTally(hists bool) *tally {
	return &tally{entries: make(map[outcome]*entry), hists: hists}
}

// add counts one call with outcome o, and returns its entry.
func (t *tally) add(o outcome) *entry {
	e, ok := t.entries[o]
	if !ok {
		e = &entry{}
		if t.hists {
			e.hist = new([buckets]uint64)
		}
		t.entries[o] = e
		t.order = append(t.order, o)
	}
	e.n++
	return e
}

// writeOutcomes writes one OUTCOME line for each distinct outcome.
func (t *tally) writeOutcomes(w io.Writer) {
	for _, o := range t.order {
		fmt.Fprintf(w, "OUTCOME %d %s\n", t.entries[o].n, o)
	}
}

// writeHists writes the HIST lines of each outcome, numbered in the order of
// the OUTCOME lines.
func (t *tally) writeHists(w io.Writer) {
	for i, o := range t.order {
		for b, n := range t.entries[o].hist {
			if n != 0 {
				fmt.Fprintf(w, "HIST %d %d %d\n", i, lower(b), n)
			}
		}
	}
}
