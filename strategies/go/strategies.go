// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import (
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
)

// An opener resolves a request under the root it was prepared for, and opens
// it. Close releases what the strategy keeps, once the calls are done. The
// methods have the signatures of (*os.Root).OpenFile and (*os.Root).Close, so
// an *os.Root is an opener as it is.
type opener interface {
	OpenFile(name string, flag int, perm fs.FileMode) (*os.File, error)
	io.Closer
}

// A strategy has a name, the semantics that judge it, the mechanism by which
// it finds the file (see the protocol's list), and a function that prepares
// it for a root.
type strategy struct {
	name      string
	semantics string
	mechanism string
	prepare   func(root string) (opener, error)
}

var strategies = []strategy{
	{"join", "beneath", "logical", newJoin},
	{"evalsymlinks", "beneath", "resolve", newEvalSymlinks},
	{"os-root", "beneath", "walk", newOSRoot},
	{"dir-fs", "beneath", "logical", newDirFS},
	{"root-fs", "beneath", "walk", newRootFS},
	{"securejoin", "in_root", "resolve", newSecureJoin},
	{"pathrs-lite", "in_root", "openat2", newPathrsLite},
}

func lookup(name string) (strategy, bool) {
	for _, s := range strategies {
		if s.name == name {
			return s, true
		}
	}
	return strategy{}, false
}

// errEscape is a strategy's own refusal of a path that would leave the root.
var errEscape = errors.New("escape")

// join opens filepath.Join(root, name). Join cleans the result lexically, so
// "a/../.." leaves the root before any lookup, and "link/.." removes the link
// without following it.
type join struct{ root string }

func newJoin(root string) (opener, error) { return join{root}, nil }

func (j join) OpenFile(name string, flag int, perm fs.FileMode) (*os.File, error) {
	return os.OpenFile(filepath.Join(j.root, name), flag, perm)
}

// Close does nothing: join keeps only a string.
func (join) Close() error { return nil }

// evalSymlinks resolves, then checks. It joins the request to the root,
// resolves symlinks with filepath.EvalSymlinks, checks with filepath.Rel and
// filepath.IsLocal that the result is the root or below it, and opens it.
// When the file doesn't exist yet and the call may create it, EvalSymlinks
// fails, so it resolves the directory and appends the file's name, as such
// code usually does. The check and the open are separate lookups, so anything
// that changes in between is not caught.
//
// The root is resolved once, so that it can be compared directly with what
// EvalSymlinks returns for each request.
type evalSymlinks struct{ root string }

func newEvalSymlinks(root string) (opener, error) {
	r, err := filepath.EvalSymlinks(root)
	return evalSymlinks{r}, err
}

func (e evalSymlinks) OpenFile(name string, flag int, perm fs.FileMode) (*os.File, error) {
	full := filepath.Join(e.root, name)
	resolved, err := filepath.EvalSymlinks(full)
	if errors.Is(err, fs.ErrNotExist) && flag&os.O_CREATE != 0 {
		var dir string
		dir, err = filepath.EvalSymlinks(filepath.Dir(full))
		resolved = filepath.Join(dir, filepath.Base(full))
	}
	if err != nil {
		return nil, err
	}
	rel, err := filepath.Rel(e.root, resolved)
	if err != nil || !filepath.IsLocal(rel) {
		return nil, errEscape
	}
	return os.OpenFile(resolved, flag, perm)
}

// Close does nothing: evalSymlinks keeps only a string.
func (evalSymlinks) Close() error { return nil }

// newOSRoot opens the root as an os.Root, which resolves each request one
// component at a time with openat and O_NOFOLLOW, following symlinks itself
// and refusing any path that would leave the root.
//
// We don't have to define OpenFile or Close, because *os.Root already has
// them.
func newOSRoot(root string) (opener, error) {
	r, err := os.OpenRoot(root)
	if err != nil {
		return nil, err
	}
	return r, nil
}

// fsOpener opens requests through an fs.FS, the standard library's interface
// for a tree of files that can only be read. An fs.FS refuses any name that
// fs.ValidPath rejects (absolute, with "." or ".." components, empty
// components or a trailing slash) before it looks anything up. Asked to
// create or write, fsOpener refuses with errors.ErrUnsupported, since fs.FS
// has no way to.
type fsOpener struct {
	fsys fs.FS
	root *os.Root // what fsys reads through, for root-fs; nil for dir-fs
}

// newDirFS opens requests through os.DirFS, which checks each name, then
// opens root + "/" + name with os.Open, so the kernel follows symlinks out of
// the root.
func newDirFS(root string) (opener, error) { return fsOpener{fsys: os.DirFS(root)}, nil }

// newRootFS opens requests through an os.Root's FS method, which checks each
// name, then resolves it as os-root does.
func newRootFS(root string) (opener, error) {
	r, err := os.OpenRoot(root)
	if err != nil {
		return nil, err
	}
	return fsOpener{fsys: r.FS(), root: r}, nil
}

func (o fsOpener) OpenFile(name string, flag int, perm fs.FileMode) (*os.File, error) {
	if flag != os.O_RDONLY {
		return nil, errors.ErrUnsupported
	}
	f, err := o.fsys.Open(name)
	if err != nil {
		return nil, err
	}
	// Both os.DirFS and an os.Root's FS open files as *os.File.
	return f.(*os.File), nil
}

func (o fsOpener) Close() error {
	if o.root == nil {
		return nil
	}
	return o.root.Close()
}
