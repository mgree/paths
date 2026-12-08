// SPDX-License-Identifier: MIT OR Apache-2.0
//
// openat2-beneath, openat2-in-root: one openat2(2) call relative to the root,
// with RESOLVE_BENEATH or RESOLVE_IN_ROOT (plus RESOLVE_NO_MAGICLINKS, which
// both imply today), keeping the result only if it is a regular file. Where
// the kernel offers OPENAT2_REGULAR, the call itself refuses anything else,
// before opening it, with EFTYPE; otherwise the strategy opens with
// O_NONBLOCK, so a FIFO can't block it, and checks the descriptor afterwards,
// refusing with not-regular. The
// kernel takes at most PATH_MAX bytes of path, and has no way to scope a
// lookup to one directory while starting from another, so past PATH_MAX these
// return ENAMETOOLONG.
//
// openat2-walk-beneath, openat2-walk-in-root: the same, but past PATH_MAX they
// fall back to the userspace walk (walk.c), which has no length limit.
//
// State: a struct openat2_state, a struct root (the root's descriptor, opened
// once, and the semantics), whether to fall back to the walk, and whether the
// kernel offers OPENAT2_REGULAR.

#define _GNU_SOURCE // for O_PATH and syscall

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/openat2.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

#include "strategy.h"

// Kernels before OPENAT2_REGULAR reject it as an unknown flag, with EINVAL, so
// building against older headers is safe. EFTYPE is its error for a file that
// isn't regular; 134 is its value in the generic errno numbering that x86 and
// arm64 use.
#ifndef OPENAT2_REGULAR
#define OPENAT2_REGULAR ((__u64)1 << 32)
#endif
#ifndef EFTYPE
#define EFTYPE 134
#endif

// The kernel fails a scoped lookup with EAGAIN when a rename or mount anywhere
// on the system races with a `..` step, and the caller may retry, up to
// MAX_RETRIES times. filepath-securejoin also retries EXDEV, which a race can
// cause when a directory on the path is moved out of the root mid-lookup. We
// deliberately don't, so the race fixtures can measure the difference.

struct openat2_state {
    struct root root;
    bool fallback; // walk past PATH_MAX, for the openat2-walk strategies
    bool regular;  // the kernel offers OPENAT2_REGULAR
};

static long sys_openat2(int dirfd, const char *path, struct open_how *how) {
    return syscall(SYS_openat2, dirfd, path, how, sizeof *how);
}

static const char *unavailable(void) {
    struct open_how how = {.flags = O_PATH | O_CLOEXEC};
    long fd = sys_openat2(AT_FDCWD, "/", &how);
    if (fd >= 0) {
        close((int)fd);
        return NULL;
    }
    return errno == ENOSYS ? "this kernel has no openat2" : "openat2 is blocked on this host";
}

// Whether the kernel offers OPENAT2_REGULAR. Ask for / as a regular file: a
// kernel that offers the flag refuses it with EFTYPE, and one that doesn't
// rejects the flag with EINVAL.
static bool has_regular(void) {
    struct open_how how = {.flags = O_RDONLY | O_CLOEXEC | OPENAT2_REGULAR};
    long fd = sys_openat2(AT_FDCWD, "/", &how);
    if (fd >= 0) {
        close((int)fd);
        return false;
    }
    return errno == EFTYPE;
}

static const char *how(void) {
    return has_regular() ? "openat2 with OPENAT2_REGULAR"
                         : "openat2 with O_NONBLOCK, then fstat (no OPENAT2_REGULAR)";
}

static void *prepare(const char *path, enum semantics semantics, bool fallback) {
    struct openat2_state *st = malloc(sizeof *st);
    if (st == NULL) {
        return NULL;
    }
    if (root_open(&st->root, path, semantics) < 0) {
        int e = errno;
        free(st);
        errno = e;
        return NULL;
    }
    st->fallback = fallback;
    st->regular = has_regular();
    return st;
}

static void release(void *state) {
    struct openat2_state *st = state;
    close(st->root.fd);
    free(st);
}

// The openat2 resolve flag that gives the semantics. The switch has no
// default, so a new semantics without a case here fails the build.
static __u64 resolve_flag(enum semantics semantics) {
    switch (semantics) {
    case BENEATH:
        return RESOLVE_BENEATH;
    case IN_ROOT:
        return RESOLVE_IN_ROOT;
    }
    abort(); // not a value of the enum
}

static int open_openat2(void *state, const char *path, int flags, const char **label) {
    struct openat2_state *st = state;
    if (st->fallback && strlen(path) >= PATH_MAX) {
        return walk_open(&st->root, path, flags, label);
    }
    __u64 base = (unsigned)flags; // never sign-extended into the upper bits
    struct open_how how = {
        .flags = st->regular ? base | OPENAT2_REGULAR : base | O_NONBLOCK | O_NOCTTY,
        .mode = (flags & O_CREAT) ? OPEN_MODE : 0, // rejects non-zero mode without O_CREAT
        .resolve = resolve_flag(st->root.semantics) | RESOLVE_NO_MAGICLINKS,
    };
    long fd;
    int tries = 0;
    do {
        fd = sys_openat2(st->root.fd, path, &how);
    } while (fd < 0 && errno == EAGAIN && tries++ < MAX_RETRIES);
    if (fd < 0) {
        return -1;
    }
    return st->regular ? (int)fd : keep_regular((int)fd, flags, label);
}

static void *prepare_beneath(const char *path) {
    return prepare(path, BENEATH, false);
}

static void *prepare_in_root(const char *path) {
    return prepare(path, IN_ROOT, false);
}

static void *prepare_walk_beneath(const char *path) {
    return prepare(path, BENEATH, true);
}

static void *prepare_walk_in_root(const char *path) {
    return prepare(path, IN_ROOT, true);
}

const struct strategy openat2_beneath = {
    .name = "openat2-beneath",
    .semantics = BENEATH,
    .mechanism = OPENAT2,
    .unavailable = unavailable,
    .how = how,
    .prepare = prepare_beneath,
    .open = open_openat2,
    .release = release,
};

const struct strategy openat2_in_root = {
    .name = "openat2-in-root",
    .semantics = IN_ROOT,
    .mechanism = OPENAT2,
    .unavailable = unavailable,
    .how = how,
    .prepare = prepare_in_root,
    .open = open_openat2,
    .release = release,
};

const struct strategy openat2_walk_beneath = {
    .name = "openat2-walk-beneath",
    .semantics = BENEATH,
    .mechanism = OPENAT2_WALK,
    .unavailable = unavailable,
    .how = how,
    .prepare = prepare_walk_beneath,
    .open = open_openat2,
    .release = release,
};

const struct strategy openat2_walk_in_root = {
    .name = "openat2-walk-in-root",
    .semantics = IN_ROOT,
    .mechanism = OPENAT2_WALK,
    .unavailable = unavailable,
    .how = how,
    .prepare = prepare_walk_in_root,
    .open = open_openat2,
    .release = release,
};
