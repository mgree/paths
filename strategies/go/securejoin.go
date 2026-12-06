// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"

	securejoin "github.com/cyphar/filepath-securejoin"
	pathrs "github.com/cyphar/filepath-securejoin/pathrs-lite"
	"golang.org/x/sys/unix"
)

// secureJoin is filepath-securejoin's original interface, which runc and
// Kubernetes used before pathrs-lite. securejoin.SecureJoin resolves the
// request's symlinks itself, as if the root were "/", and returns a path
// under the root, which the strategy then opens. A missing component is kept
// as it is, so a file about to be created needs no special case. The
// resolution and the open are separate lookups, so anything that changes in
// between is not caught; the library's README says the interface is unsafe
// for that reason.
//
// SecureJoin returns an error for a root that isn't filepath.Clean, and its
// documentation asks for a fully resolved root, so the root is resolved once
// with filepath.EvalSymlinks.
type secureJoin struct{ root string }

func newSecureJoin(root string) (opener, error) {
	r, err := filepath.EvalSymlinks(root)
	return secureJoin{r}, err
}

func (s secureJoin) OpenFile(name string, flag int, perm fs.FileMode) (*os.File, error) {
	path, err := securejoin.SecureJoin(s.root, name)
	if err != nil {
		return nil, err
	}
	return os.OpenFile(path, flag, perm)
}

// Close does nothing: secureJoin keeps only a string.
func (secureJoin) Close() error { return nil }

// pathrsLite is filepath-securejoin's newer interface, a pure-Go subset of
// libpathrs. pathrs.OpenatInRoot resolves the request as if the root were
// "/", with openat2(RESOLVE_IN_ROOT | RESOLVE_NO_MAGICLINKS) where the kernel
// has it and its own walk otherwise, and returns an O_PATH handle;
// pathrs.Reopen then opens that handle for I/O through /proc/self/fd.
// pathrs-lite can't create a file, so asked to create or write, pathrsLite
// refuses with errors.ErrUnsupported.
//
// State: an O_PATH descriptor for the root, which OpenatInRoot takes in place
// of a path.
type pathrsLite struct{ root *os.File }

func newPathrsLite(root string) (opener, error) {
	r, err := os.OpenFile(root, unix.O_PATH|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	return pathrsLite{r}, nil
}

func (p pathrsLite) OpenFile(name string, flag int, perm fs.FileMode) (*os.File, error) {
	if flag != os.O_RDONLY {
		return nil, errors.ErrUnsupported
	}
	handle, err := pathrs.OpenatInRoot(p.root, name)
	if err != nil {
		return nil, err
	}
	defer handle.Close()
	return pathrs.Reopen(handle, flag)
}

func (p pathrsLite) Close() error { return p.root.Close() }
