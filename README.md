# What is the cost of correct path handling?

A Linux program has many options for how it works with and resolves paths.
What does it mean to be correct, and how do implementation choices in path handling affect performance?
Our analysis studies a variety of implementations in a variety of languages to determine their correctness and speed.

The path problem studied here is _request resolution relative to a fixed root_.
Web servers translate `https://example.com/path/to/file.html` to some `/var/www/path/to/file.html`;
containers translate `/path/to/file` to some `/var/lib/container/image/path/to/file`.
That is, the program has a designated, well-known root path (`/var/www`, `/var/lib/container/image`).
A _request_ asks for a path relative to that root (`/path/to/file.html`, `/path/to/file`).
It is the program's job to either (a) identify the file that request should resolve to or (b) refuse to resolve the path (e.g., because it would escape the root).

## Conclusions up front

1. **Correct path handling is the most performant.** The `openat2` syscall is (a) correct below `PATH_MAX` and (b) faster even than string concatenation (0.93x slowdown, i.e., 1.07x speedup).
2. **Standard libraries' default idioms are unsafe.** No language's standard library offers an `openat2`-based approach, though Rust's `cap-std` alternative standard library does. Languages that can't use `openat2` should fall back to [`libpathrs`](https://docs.rs/pathrs/latest/pathrs/).
3. **Userspace resolution is slower and scales worse.** The `realpath` libc call and similar approaches are slower relative to their baselines (4-6x slowdown; Python's `Path.resolve` 14x slowdown) and scale worse than `openat2`.
4. **Userspace walks are correct and support arbitrary path length, but scale linearly.** Chaining file-descriptors with `openat` to implement a userspace walk is correct---and avoids `ENAMETOOLONG`---but scales linearly. If you can accept `PATH_MAX` as a hard limit, do so.
5. **Symlinks are more expensive to resolve in userspace.** Allowing the kernel to dereference symlinks according to policy scales better with `openat2` (constant) than manually doing so in a userspace walk (linear).
6. **Performance differences are most visible when data are cached.** The cost of a cache miss outweighs most of the differences in these lookup strategies. The cost of going to storage raises it even higher. That said, cache hits should be the norm in most deployments.

One way to summarize all of this is: nice work on `openat2` and [`libpathrs`](https://docs.rs/pathrs/latest/pathrs/), [Aleksa](https://www.cyphar.com/)!

Another way to summarize this is with some bad news: modern filesystem libraries need to be redesigned to make safe usage even possible. But this bad news comes with some good news: a modern filesystem library based on `openat2` can be quite performant!

# How we compare request resolution strategies

We introduce [the five path resolution mechanisms and the strategies that implement them](#path-resolution-mechanisms-and-strategies), the [hazards they confront](#hazards-make-path-resolution-difficult), and [what correctness means](#correctness).
Finally, we [analyze their correctness and performance](#results).

## Path resolution mechanisms and strategies

There are five fundamental mechanisms for path resolution:
string concatenation (`concat`),
string manipulation of the path to remove `..` (`logical`),
component-by-component resolution of the path as a string (`resolve`),
component-by-component resolution of the path with file descriptors (`walk`),
and the `openat2` system call introduced in 2020 (`openat2`).
Finally, there is a sixth, hybrid mechanism, `openat2-walk`, which uses `openat2` when paths are under `PATH_MAX`, but falls back to `walk` when it encounters `ENAMETOOLONG`.

Given these fundamental mechanisms, we constructed _strategies_ in C, Rust, Go, and Python.

<!-- writeup:strategies -->
| Mechanism | c | rust | go | python |
|---|---|---|---|---|
| `concat` | `string-concat` | `join` |  | `join`, `pathlib` |
| `logical` | `logical` |  | `join`, `dir-fs` | `http-server` |
| `resolve` | `realpath` | `canonicalize` | `evalsymlinks`, `securejoin` | `realpath`, `resolve` |
| `walk` | `walk-beneath`, `walk-in-root` |  | `os-root`, `root-fs` | `walk-beneath`, `walk-in-root` |
| `openat2` | `openat2-beneath`, `openat2-in-root` | `cap-std`, `libpathrs` | `pathrs-lite` | `libpathrs` |
| `openat2-walk` | `openat2-walk-beneath`, `openat2-walk-in-root` |  |  |  |

- Source: each driver's list of its strategies, in the benchmark sessions.
<!-- /writeup:strategies -->

The C strategies correspond more-or-less exactly to the mechanisms.
The `openat2` strategy is split according to two policies `openat2` implements:
`openat2-beneath` passes `RESOLVE_BENEATH`, which causes path resolution to fail if any resolved component is not a descendant of the root;
`openat2-in-root` passes `RESOLVE_IN_ROOT`, which causes path resolution to act as if the process had `chroot`ed into the root, i.e., absolute paths are interpreted relative to the root and `..` at the root stays at the root.
The `openat2-walk` strategies implement a hybrid mechanism: they attempt `openat2`, but fall back to `walk` when paths are too long for `openat2` to handle alone.

The Rust strategies use [`std::path::Path::join`](https://doc.rust-lang.org/stable/std/path/struct.Path.html#method.join), [`std::fs::canonicalize`](https://doc.rust-lang.org/stable/std/fs/fn.canonicalize.html), and two libraries that use `openat2` behind the scenes ([`cap-std`](https://docs.rs/cap-std/4.0.3/cap_std/), a capability-based version of `std`; [`libpathrs`](https://docs.rs/pathrs/0.2.7/pathrs/), written by `openat2`'s author for container runtimes).

The Go strategies use [`filepath.Join`](https://pkg.go.dev/path/filepath#Join), [`filepath.EvalSymlinks`](https://pkg.go.dev/path/filepath#EvalSymlinks) (checking the result with [`filepath.Rel`](https://pkg.go.dev/path/filepath#Rel) and [`filepath.IsLocal`](https://pkg.go.dev/path/filepath#IsLocal)), and [`os.Root`](https://pkg.go.dev/os#Root), which walks the path one component at a time and was added in Go 1.24.
Go's [`io/fs`](https://pkg.go.dev/io/fs) interface gives two more: [`os.DirFS`](https://pkg.go.dev/os#DirFS), which checks each name and then opens the joined path, so the kernel follows symlinks out of the root; and the [`FS`](https://pkg.go.dev/os#Root.FS) method of an `os.Root`, which resolves as `os.Root` does.
Finally, we implement two strategies using [`filepath-securejoin`](https://github.com/cyphar/filepath-securejoin): one uses the original [`SecureJoin`](https://pkg.go.dev/github.com/cyphar/filepath-securejoin@v0.7.0#SecureJoin), which resolves symlinks itself and returns a path to open; another uses [`pathrs-lite`](https://pkg.go.dev/github.com/cyphar/filepath-securejoin@v0.7.0/pathrs-lite), a pure-Go subset of `libpathrs` that uses `openat2` with `RESOLVE_IN_ROOT` when the kernel has it.
Several of the Go strategies are read-only by design (`dir-fs`, `root-fs`) or due to restricted library scope (`pathrs-lite` supports file modifications, but not creation---we implement neither).

The Python strategies use `os.path` and `pathlib` to implement `concat` ([`os.path.join`](https://docs.python.org/3/library/os.path.html#os.path.join) and [`pathlib`](https://docs.python.org/3/library/pathlib.html)'s `/` operator) and `resolve` mechanisms ([`os.path.realpath`](https://docs.python.org/3/library/os.path.html#os.path.realpath) with [`os.path.commonpath`](https://docs.python.org/3/library/os.path.html#os.path.commonpath); [`Path.resolve`](https://docs.python.org/3/library/pathlib.html#pathlib.Path.resolve) with [`Path.is_relative_to`](https://docs.python.org/3/library/pathlib.html#pathlib.PurePath.is_relative_to)).
We also implement a strategy using [`http.server.SimpleHTTPRequestHandler`](https://docs.python.org/3/library/http.server.html#http.server.SimpleHTTPRequestHandler), which cleans the path with `posixpath.normpath`, drops every `..` that remains, and follows symlinks wherever they lead. Python's standard library has no way to open a path beneath a root, so `walk-beneath` and `walk-in-root` follow the C walk step for step, using `os.open`'s [`dir_fd`](https://docs.python.org/3/library/os.html#dir-fd).
Finally, [`pathrs`](https://pypi.org/project/pathrs/0.2.7/) gives Python bindings to `libpathrs`.

## Hazards make path resolution difficult

Any implementation must confront _hazards_ in the request (`../../../../etc/ssl/private/server.key`), in the tree (symlinks and magic links), in the system configuration (bind mounts, `/proc`), and in the kernel interface (paths longer than `PATH_MAX`).
The mechanisms above confront these hazards differently---some better than others.

We list the hazards below, and identify the testing _fixtures_ that offer up those hazards.
A `benign` fixture is one that can occur normally.
A `request` fixture is one where an attacker has control of a request.
A `tree` fixture is one where an attacker has control of the contents of the tree.
A `concurrent` fixture is one where an attacker races with the resolving process.

<!-- writeup:hazards -->
| Hazard | benign | request | tree | concurrent |
|---|---|---|---|---|
| Case and Unicode folding | `case-alias`, `case-alias-sensitive`, `unicode-alias`, `unicode-alias-sensitive` |  |  |  |
| Errors read as "missing" | `permission-mid-path` |  |  |  |
| Length limits | `over-long-path`, `over-long-path-dotdot` |  |  |  |
| Missing tail | `missing-tail-dotdot` |  |  |  |
| Mount points | `bind-mount`† |  |  |  |
| .. escape | `dotdot-inside` | `dotdot-escape` |  |  |
| Comparing paths as strings |  | `prefix-confusion` |  |  |
| Joining onto an absolute path |  | `absolute-input` |  |  |
| Dangling symlinks | `newfile-inside`, `write-new` |  | `dangling-relative-symlink-write`, `dangling-symlink-newfile`, `dangling-symlink-write` |  |
| Hard links |  |  | `hard-link-out`, `hard-link-out-write` |  |
| Magic links |  | `magic-link-exe`† | `magic-link`†, `magic-link-cwd`† |  |
| Special files |  |  | `fifo-as-directory`, `fifo-read`, `fifo-trailing-slash`, `fifo-write` |  |
| Symlink escape | `symlink-inside-absolute`, `symlink-inside-relative`, `write-existing`, `write-through-inside-link` |  | `dir-symlink-newfile-escape`, `dir-symlink-write-escape`, `relative-symlink-escape`, `symlink-escape`, `symlink-write-truncates-outside` |  |
| Symlink hop limit | `symlink-chain-40` |  | `symlink-chain-41` |  |
| Symlink loops |  |  | `symlink-loop`, `symlink-loop-mid-path` |  |
| TOCTOU |  |  |  | `swap-race-dir-out-of-root`, `swap-race-dotdot`, `swap-race-last-component` |

- Columns: the least an attacker must control for the fixture to matter.
- †: mounts proc or bind inside the root; not in the results table.
- Source: the 43 fixtures in treegen/fixtures.
<!-- /writeup:hazards -->

Fixtures range from innocent (`dotdot-inside` uses `..` while staying inside the root) to malicious (`symlink-escape` uses a symlink to escape the root) to perverse (`symlink-chain-40` traverses exactly 40 symlinks, which is the Linux kernel's limit before `ELOOP`).

Some of these hazards may be surprising: named FIFOs block on their first `open` (`fifo-*`); `/proc` entries that are "magic links" (e.g., `/proc/<PID>/fd/*`) can be accidentally traversed (`magic-link*`); racing renames can defeat strategies that make multiple system calls for a given path by name (the TOCTOU fixtures, `swap-*`).

## Correctness

A correct strategy satisfies five properties.

| Property | Description | Verdict (in code) | Failure in [results](#results) |
|---|---|---|---|
| **accurate** | resolves the correct file when possible | `I` | ⚠️ |
| **safe** | refuses when there would be an escape | `X` | 💥 |
| **diagnostic** | indicates the correct error (the one the kernel would give) | `E` | ⚠️ |
| **responsive** | does not block on a FIFO or otherwise time out | `B`, `T` | ⚠️ |
| **capable** | supports every operation | `U` | ⚠️ |

Violating any of these properties is undesirable, but escape is fatal: it means that the request was not properly contained under the root, and a file outside the root was read, modified, or created.

Since it is _possible_ to avoid `ENAMETOOLONG` (by walking manually), we count `ENAMETOOLONG` as a failure of the **diagnostic** property even though the kernel itself gives `ENAMETOOLONG`.

## Results

There are two axes on which to compare strategies: correctness and performance.
The following table summarizes both, normalizing each language to its baseline implementation---the ordinary way to open a file in that language.
One theme of these results is that Go zigs where others zag: while C, Rust, and Python have a `concat` default, Go's default strategy is `logical`.

Runtime is reported relative to each language's baseline with a 95% t-interval over the sessions that ran the tree depth and size sweeps.

We report correctness in terms of three settings:

- **Hostile request, reads**: the attacker controls the request, but requests are read only.
- **Hostile tree**: the attacker controls the request (which may attempt to write) and the tree.
- **Hostile tree, changed during lookup**: the attacker controls the tree and races with resolution.

These correspond to three different [threat models](#threat-models)---a web server need only worry about hostile requests, but containers must concern themselves with hostile trees.

Each strategy gets one of three grades in a setting: ✅ indicates complete correctness; ⚠️ indicates that one or more of the correctness properties failed---the wrong target, an inappropriate error, blocking, or an unsupported operation---but the root was not escaped; 💥 indicates that the request escaped the root.

<!-- writeup:headline -->
| Language | Strategy | Time vs baseline | Hostile request, reads | Hostile tree | Hostile tree, changed during lookup |
|---|---|---|---|---|---|
| c | `string-concat` | ×1 | 💥 10/15, 2 escapes | 💥 22/36, 9 escapes | 💥 23/39, 11 escapes |
| c | `logical` | ×1.14 (1.13–1.16) | ⚠️ 13/15 | 💥 24/36, 7 escapes | 💥 26/39, 8 escapes |
| c | `realpath` | ×4.40 (4.32–4.47) | ⚠️ 12/15 | 💥 29/36, 2 escapes | 💥 31/39, 3 escapes |
| c | `walk-in-root` | ×4.53 (4.45–4.61) | ✅ 15/15 | ✅ 36/36 | ✅ 39/39 |
| c | `openat2-in-root` | ×0.93 (0.92–0.95) | ⚠️ 13/15 | ⚠️ 34/36 | ⚠️ 37/39 |
| c | `openat2-walk-in-root` | ×0.94 (0.92–0.95) | ✅ 15/15 | ✅ 36/36 | ✅ 39/39 |
| rust | `join` | ×1 | 💥 10/15, 3 escapes | 💥 22/36, 10 escapes | 💥 23/39, 12 escapes |
| rust | `canonicalize` | ×4.37 (4.34–4.41) | ⚠️ 13/15 | 💥 30/36, 2 escapes | 💥 32/39, 3 escapes |
| rust | `cap-std` | ×0.91 (0.90–0.92) | ⚠️ 13/15 | ⚠️ 32/36 | ⚠️ 35/39 |
| rust | `libpathrs` | ×0.93 (0.92–0.93) | ⚠️ 13/15 | ⚠️ 29/36 | ⚠️ 32/39 |
| go | `join` | ×1 | 💥 10/15, 2 escapes | 💥 21/36, 9 escapes | 💥 23/39, 10 escapes |
| go | `evalsymlinks` | ×5.16 (5.12–5.19) | ⚠️ 12/15 | 💥 25/36, 2 escapes | 💥 27/39, 3 escapes |
| go | `os-root` | ×4.06 (4.02–4.09) | ⚠️ 14/15 | ⚠️ 33/36 | ⚠️ 36/39 |
| go | `dir-fs` | ×1.03 (1.02–1.04) | ⚠️ 11/15 | 💥 16/36, 2 escapes | 💥 18/39, 3 escapes |
| go | `root-fs` | ×4.16 (4.13–4.18) | ⚠️ 11/15 | ⚠️ 18/36 | ⚠️ 21/39 |
| go | `securejoin` | ×5.60 (5.56–5.64) | ⚠️ 12/15 | ⚠️ 28/36 | 💥 29/39, 1 escape |
| go | `pathrs-lite` | ×4.77 (4.74–4.80) | ⚠️ 13/15 | ⚠️ 21/36 | ⚠️ 24/39 |
| python | `join` | ×1 | 💥 10/15, 3 escapes | 💥 22/36, 10 escapes | 💥 23/39, 12 escapes |
| python | `pathlib` | ×1.83 (1.82–1.83) | 💥 10/15, 3 escapes | 💥 21/36, 10 escapes | 💥 22/39, 12 escapes |
| python | `realpath` | ×6.45 (6.41–6.49) | ⚠️ 13/15 | ⚠️ 29/36 | 💥 31/39, 1 escape |
| python | `resolve` | ×14.09 (14.01–14.17) | ⚠️ 13/15 | ⚠️ 29/36 | 💥 31/39, 1 escape |
| python | `http-server` | ×3.00 (2.98–3.02) | ⚠️ 13/15 | 💥 19/36, 2 escapes | 💥 21/39, 3 escapes |
| python | `walk-in-root` | ×4.18 (4.15–4.22) | ✅ 15/15 | ✅ 36/36 | ✅ 39/39 |
| python | `libpathrs` | ×1.34 (1.32–1.35) | ⚠️ 13/15 | ⚠️ 29/36 | ⚠️ 32/39 |

- Time: per call, at depth 16, half-L3 on tmpfs, as a multiple of the language's baseline (`string-concat` for c, `join` for rust, `join` for go, `join` for python), with a 95% t interval over the sessions that ran depth+working-set.
- depth 16, half-L3: each request's path has 16 directories; the 2,743–2,746 requests touch 36,866–36,874 distinct entries, about 0.5 × the pinned CPU's 18 MiB L3 at 256 bytes an entry.
- Correctness: fixtures passed / fixtures judged under each column's threat model, without fixtures that mount proc or bind inside the root.
- ✅ all passed; ⚠️ some failed, none escaped; 💥 some escaped the root.
- Sources, in results/sessions: 10 sessions (20261214T021617Z, 20261214T034251Z, 20261214T130153Z, 20261214T144441Z, 20261214T170815Z, 20261214T211616Z, 20261214T223425Z, 20261214T235708Z, 20261215T011733Z, 20261215T024213Z) and all 15 correctness checks.
<!-- /writeup:headline -->


The actual experiments we ran are in two primary "sweeps"---one varying path depth and one varying how many directory entries the requests touch---and two secondary ones---varying symlink and `..` presence in requests.
These results present a mid-point: paths of depth 16, where the directory entries touched by the requests cover about half of the benchmarking CPU's L3 cache (when we estimate 256 bytes per entry) and there are no symlinks or `..` in requests.

### Conclusions in depth

We re-tread our [conclusions](#conclusions-up-front) in greater depth.

**Correct path handling is the most performant.** The `openat2` syscall is (a) correct below `PATH_MAX` and (b) faster even than string concatenation. The `openat2-in-root` C strategy has a 0.93x slowdown relative to `string-concat`---that's a 1.07x speedup. This speedup decreases as we increase the depth of the request: `string-concat` resolves the whole root each time, but `openat2` saves the root resolution. As requests get deeper, this constant savings diminishes.

![slowdowns](figures/slowdowns.png)

**Standard libraries' default idioms are unsafe.** Even on read-only workloads, Go's `join` escapes, Rust's `join` escapes, and Python's `join` and `pathlib` both escape. No language's standard library offers an `openat2`-based approach, though Rust's `cap-std` alternative standard library does.

**Userspace resolution is slower and scales worse.** The `realpath` libc call and similar approaches (Rust `canonicalize`, Go `evalsymlinks` and `securejoin`, Python `realpath` and `resolve`) cost 4-6x their language's baselines and scale substantially worse than `openat2`.
Python's `Path.resolve` performs very poorly, with a 14x slowdown.
In C, `realpath` costs 2.7x to 8x what `openat2` does, growing with path depth.

![ratios-depth](figures/ratios-depth.png)

**Userspace walks are correct and support arbitrary path length, but scale linearly.** Chaining file-descriptors with `openat` to implement a userspace walk is correct---and avoids `ENAMETOOLONG`---but scales linearly. If you can accept `PATH_MAX` as a hard limit, do so.

![past-path-max](figures/past-path-max.png)

**Correct path handling can make no more syscalls than incorrect handling.** Strategies using `openat2` can make a constant number of system calls per request---and in C and Rust that constant can be 2 (`openat2` and `close`). Python's `libpathrs` makes only 4, just like Python's `join` (Python's file objects add an `fstat` and an `lseek`). Go's `pathrs-lite` makes many more calls (reopening through `/proc`), but a Go strategy that calls `openat2` directly could in principle match Go's `join`, which makes just 7 (every `os.File` needs to be set up for Go's `epoll` poller).

![syscalls](figures/syscalls.png)

**Symlinks are more expensive to resolve in userspace.** Allowing the kernel to dereference symlinks according to policy scales better with `openat2` (constant) than manually doing so in a userspace walk (linear). Note that Go shows the scaling much less well because of its high constant overheads.

![ratios-symlinks](figures/ratios-symlinks.png)

**There is no measurable difference between `-in-root` and `-beneath` semantics.** Some strategies offer a choice between `-in-root` and `-beneath` semantics.
We opt for `-in-root` when possible. We were not able to measure a performance difference between the two semantics.

![in-root-vs-beneath](figures/in-root-vs-beneath.png)

**Performance differences are most visible when data are cached.** The cost of a cache miss outweighs most of the differences in these lookup strategies. The cost of going to storage raises it even higher. That said, cache hits should be the norm in most deployments.

To show the cost of cache misses and going to storage, we created a 1 GiB ext4 filesystem as a file that we then mounted as a loop device.
To make caches cold, we unmounted and remounted the filesystem before each cold pass, which evicts cached dentries, inodes, and pages.
To separate the the cost of going to storage from the cost of merely missing, we mounted this loop device with direct I/O---requests go directly to the file on the SSD---or without direct I/O---requests go to the image of the ext4 filesystem, which we have forced into the cache.
The cost of a cache miss erases most of the differences between strategies, though strategies with many system calls (`resolve` mechanisms and Go's `pathrs-lite`) are still distinguishable when misses don't actually hit storage.

![cold-cache](figures/cold-cache.png)

## Threat models

The correctness results are awash with ⚠️ and 💥... does that mean only `walk-*` and `openat2-walk-*` strategies should be used? Not at all! While 💥 indicates a safety violation, a ⚠️ may or may not be a problem, depending on use case. Our core finding is that all use cases should prefer `openat2`, as it is the most correct and most performant. If you can restrict paths to `PATH_MAX`, you will avoid an expensive walk fallback.

Web servers might only concern themselves with reads, but containers may face hostile trees and even races.
The results table should be read column-by-column: strategies like `logical` and `realpath` might be suitable for a web server, which needn't worry about hostile trees or races. Even so, these strategies will perform worse than `openat2`.

There are some fixtures that need `/proc` or a bind mount inside the root; these are dependent on host configuration, and omitted from the table. Such fixtures are a central concern for containers, though! The solution is relatively simple: use `openat2` with `RESOLVE_NO_MAGICLINKS` (and, possibly, `RESOLVE_NO_XDEV`) to avoid these issues.

Go, as usual, has its own perspective on things.
Its `os.Root` stops symlink resolution after 8 hops, while the kernel will allow 40; `evalsymlinks` and `securejoin` go on _past_ the kernel limit.
Its `io/fs` interfaces (`os.DirFS` and `os.Root`'s `FS` method) are read-only---a design decision that leads to very low correctness numbers due to many unsupported operations (a failure of the **capable** property). Such a decision is perfectly suitable for a web server. (`os.DirFS` follows symlinks out of the root---which may or may not be acceptable.)
Go is also exceptional in that its `openat2` approach in `pathrs-lite` is not more performant than other Go strategies.

The libpathrs failures are mostly innocuous: it returns `ENAMETOOLONG` past `PATH_MAX`, blocks on FIFOs, and refuses to create or write through a symlink that is the last component (even if it points within the root).

# What's in this repo

This repository implements the experiments described here.

The various strategies are implemented in [`strategies/`](strategies/), sorted by language. Each language implements one driver (listed in [`protocol/drivers.toml`](protocol/drivers.toml)), which dispatches various strategies. Every driver follows the same [protocol](protocol/PROTOCOL.md).

The test fixtures are implemented in [`treegen/`](treegen/), with the fixtures defined in [`treegen/fixtures/`](treegen/fixtures) according to the [fixture format](treegen/FORMAT.md).

Correctness checks are implemented by [`runner/check.py`](runner/check.py); we additionally check the various strategy drivers with [`pytest` tests](runner/tests/). For hostile trees with races, we define the racer in [`runner/racer/`](runner/racer).

The benchmarking lives in [`harness/`](harness/). There are scripts for running an end-to-end session ([`harness/session.py`](harness/session.py)), as well as individual scripts for [counting syscalls](harness/syscalls.py), [measuring performance](harness/bench.py), and [running the cold-cache experiments](harness/cold.py).
There are "sweeps" files for [the main runs](harness/sweeps.toml), [quick one-off runs](harness/quick-sweeps.toml), and [deeper analysis of `..` and symlinks](harness/path-sweeps.toml).
These benchmark runs are supported by [`tools/benchmode`](tools/benchmode), which uses [`pyperf`](https://github.com/psf/pyperf/tree/5d1ee0dd5aaa825982401c617638a607c865d203) to configure benchmarking.
`tools/benchmode` also includes a helper that runs as root to mount and unmount the filesystem during cold-cache benchmarks. Nothing is setuid---`tools/benchmode` asks for root with `sudo`, and the helper only accepts a fixed set of actions.

Benchmarks store their results in [`results/`](results/); a [script qualifies benchmark runs for integrity and steadiness](harness/qualify.py);
figures and tables are generated by code in [`analysis/`](analysis/).

## How to run it yourself

You need Linux 5.6 or later (for `openat2`), Python 3.12 or later, a C compiler, Rust, Go (the version in `strategies/go/go.mod`), and `strace`.
The fixtures that mount `/proc` or a bind mount need unprivileged user namespaces that may mount; on Ubuntu, that means setting `kernel.apparmor_restrict_unprivileged_userns=0`.
`.github/actions/setup/action.yml` is a complete, working setup.

```sh
python3 -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install --group dev
source .venv/bin/activate            # the Python driver runs on the python3 on PATH
make -C strategies/python            # libpathrs and its Python bindings
```

Check every strategy's correctness (this builds the drivers first, and prints a summary):

```sh
python -m runner.check
```

Run a whole benchmark session: the correctness checks, the timing, and the system-call counts, all on one set of trees:

```sh
python -m harness.session [--seed N] [--sweeps harness/path-sweeps.toml]
```

A session takes hours, asks for `sudo` once (to put the machine in bench mode with `tools/benchmode`), and needs a clean git tree.
Its files go in `results/raw`; copy the ones worth keeping to `results/sessions`, then rebuild the README's tables and figures from everything stored there:

```sh
python -m analysis.writeup --readme
python -m analysis.figures --readme
```

`analysis.figures` draws every figure, not just the README's, into `build/figures`: each as an SVG, a PNG, and a Vega-Lite spec, with `build/figures/preview.html` showing them all on one page.
`analysis.writeup` writes every number the write-up quotes to `build/writeup/numbers.json`.
Without `--readme`, both write only to `build/`.

Run a cold-cache session, which times every strategy with cold caches and warm ones at depths 4, 16 and 64:

```sh
python -m harness.session --cold
```

A cold session takes about an hour on our testbed, and needs `mkfs.ext4`, `losetup`, and 1 GiB free in `build/`.
It asks for `sudo` once, like a benchmark session: `tools/benchmode` mounts the session's ext4 image on a loop device and remounts it before each cold pass, which evicts the kernel's cached dentries, inodes and pages.
It runs twice, writing two files: `cold-<time>.jsonl`, where misses read from the disk under the image (direct I/O), and `cold-buffered-<time>.jsonl`, where misses read the image from the page cache.
Copy both files of a session to `results/sessions`; `analysis.figures` draws the cold-cache figure from the newest such session and every other one set up the same way.

Some settings are particular to the laptop these results come from:

- The CPUs set aside for timing are the ones the kernel command line names in `rcu_nocbs=`; `tools/benchmode` explains how to set it.
- Bench mode fixes those CPUs at 2.6 GHz, a speed the testbed (a laptop) can always hold. Another machine needs another speed, in kHz, in `harness/BENCH_KHZ`.
- The ext4 trees are built in `build/bench`, so they land on whatever filesystem holds the repository (`TARGETS` in `harness/trees.py`).
- The working sets are sized from the caches of the CPU the timing runs on, which the session reads for itself.
- The cold session timings under direct I/O (where misses actually go to storage) will differ on different hardware.

# Open source carryover

Doing this work led to several contributions to open source software:

 - [A fix for a Linux kernel bug that led to spurious `ELOOP`s under mount contention](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=3b70f8e60547eda8f6198f10525964834d4e0481).
 - Several bugfixes in [pyperf](https://github.com/psf/pyperf):
   + [#280 Skip unwritable IRQs instead of failing](https://github.com/psf/pyperf/pull/280)
   + [#281 Drop Linux version check](https://github.com/psf/pyperf/pull/281)
   + [#282 Don't print systemctl's error when irqbalance isn't installed](https://github.com/psf/pyperf/pull/282)
 - [A fix for a file descriptor leak in filepath-securejoin](https://github.com/cyphar/filepath-securejoin/pull/105) (not yet merged).
 - [Faster and safer race checks in CPython's `shutil.rmtree()`](https://github.com/python/cpython/pull/164206) (not yet merged).

# AI disclosure

I used Claude Opus 5.5 extensively to write code, review designs, and draft text (especially the [instructions for running the code yourself](#how-to-run-it-yourself)).
While I could have done all of the core work myself, the [open source carryover](#open-source-carryover) would likely not have happened without Claude's assistance.

# License

This work is offered under your choice of MIT or Apache 2.0 license.

Some of our strategies use libraries with other licenses. We use [`libpathrs` 0.2.7](https://github.com/cyphar/libpathrs/tree/v0.2.7), taking it under the MPL-2.0. We use [`filepath-securejoin` 0.7.0](https://github.com/cyphar/filepath-securejoin/tree/v0.7.0), whose `pathrs-lite` is under MPL-2.0 and whose `SecureJoin` is under the BSD-3-Clause. If you distribute a built driver, you must point to those libraries' source.
