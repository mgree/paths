# Driver protocol

A *driver* runs one language's path-handling strategies and reports what
happened. The correctness runner and the benchmark harness build the trees,
invoke drivers, and judge and record the results. Drivers know nothing about
fixtures, expectations or statistics.

## Commands

A given driver command `DRIVER` takes the following command-line arguments:

```
DRIVER list
DRIVER once                                  <strategy> <op> <root> <path>
DRIVER race                        <seconds> <strategy> <op> <root> <path>
DRIVER time [--stop-around-passes]
            <warmup-seconds> <passes> <seed> <strategy> <op> <root> <requests>
```

There are four modes:

- `list` names the driver's strategies.
- `once` makes one call: correctness checks, and cold-cache timing.
- `race` makes calls until `<seconds>` have passed; this mode is used when the
  runner changes the tree underneath.
- `time` makes passes through a list of requests: unmeasured warm-up passes
  until `<warmup-seconds>` have passed, then `<passes>` passes measured; this
  mode is used for benchmarking. The warm-up makes whole passes only: the
  driver checks the time between passes, never inside one, so the warm-up
  lasts at least `<warmup-seconds>` and makes no passes when that is 0.

  With `--stop-around-passes`, which can only come straight after `time`,
  the driver stops itself with `SIGSTOP` just before its first measured pass
  and again just after its last, before it writes anything, and carries on
  when it is sent `SIGCONT`. The harness counts system calls this way: it
  attaches strace at the first stop and detaches it at the second, so it
  counts the measured passes alone. So that it counts nothing else:
  + each stop is exactly one `kill(pid, SIGSTOP)` system call, with the
    process ID read once, before the first stop;
  + the measured passes run on the main thread, the one whose thread ID is
    the process ID, which is the thread strace attaches to.

  Before the first stop, the driver also calls
  `prctl(PR_SET_PTRACER, <its parent's process ID>)`, which lets its parent's
  descendants trace it. (This is necessary when `ptrace_scope` is 1 in Yama,
  the default in Ubuntu.) On a kernel without Yama the call fails with
  `EINVAL`, which the driver ignores.

Arguments:

- `<strategy>` is one of the implemented strategies (i.e., from
  `driver list`).
- `<op>` is the operation, as in fixtures.
  + `read`: `O_RDONLY`.
  + `newfile`: `O_WRONLY|O_CREAT|O_EXCL`.
  + `write`: `O_WRONLY|O_CREAT|O_TRUNC`.

  Created files should get mode `0644` exactly.
  `race` and `time` do not take `newfile`, whose second call would fail with
  `EEXIST`.
- `<root>` is the absolute path of the root. It need not be canonical: it may
  pass through symlinks or contain `.`, `..` and `//`, as real configurations
  do. Before the first call, the driver prepares whatever the strategy keeps
  (a root descriptor, a string).
- `<path>` (in `once` and `race`) is the request, raw bytes, handed to the
  strategy unchanged. It is always the last argument and never parsed as an
  option, so it may be empty, begin with `-`, or be absolute. The requests in
  a `time` file are handed over the same way.
- `<seconds>` and `<warmup-seconds>` are decimal, and may have a fractional
  part.
- `<requests>` names a file of requests, each one raw bytes followed by a NUL
  byte. A request may be empty or hold any byte but NUL; the file has one NUL
  per request, ends with a NUL, and holds at least one request. The driver
  reads the whole file before the first call, and makes one call per request
  in each pass.
- `<passes>` is a decimal integer, at least 1. `<seed>` is a decimal integer from 0 to 2^64 - 1.

## A single call

The strategy does just one `op` request per _call_: resolve `<path>` under the
root, open it with the `op`'s flags, and close the descriptor. In `once` mode
the driver makes one call, and the `race` mode repeats it. The `time` mode
makes one call for each request in its file, once per pass.

## The order of requests in `time`

Every driver makes the same measured calls in the same order for the same
`<seed>`, so runs in different languages see the same sequence. The driver
shuffles its list of requests at the start of every pass. The measured passes
draw from one generator that starts from `<seed>` and is never reset. The
warm-up passes draw from a second generator, started from `<seed>`'s bitwise
complement (`<seed>` XOR 2^64 - 1), so the measured calls don't depend on how
many warm-up passes there were. The warm-up shuffles a copy of the list, so
the first measured pass starts from the list in the file's order. That pass
shuffles too, so no pass makes its calls in the file's order.

The generator is splitmix64. Its `state` is 64 bits, and starts as `<seed>`,
or as its complement for the warm-up.
Each call to `next` does this, with arithmetic modulo 2^64:

```
state += 0x9E3779B97F4A7C15
z = state
z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9
z = (z ^ (z >> 27)) * 0x94D049BB133111EB
return z ^ (z >> 31)
```

The shuffle is Fisher-Yates, over the `n` requests as they stand after the
previous pass:

```
for i from n - 1 down to 1:
    j = next() mod (i + 1)
    swap requests i and j
```

The modulo makes some `j` slightly likelier than others, by less than one part
in 10^12 for any list under a million requests. The timed region is the calls
alone: shuffling happens between calls.

In `once` and `race` modes the driver also runs `fstat` on the descriptor
before closing it, to identify the file reached. `time` mode skips the
`fstat`, which would otherwise be measured; `once` mode stops its clock for
it.

## Output

Standard output carries only these lines. Standard error is free text (error
messages, etc.): the runner records it but never parses it.

```
OUTCOME <count> ok <dev> <ino>
OUTCOME <count> ok
OUTCOME <count> error <label>
TIME <nanoseconds>
WARMUP <passes>
HIST <outcome> <lower> <count>
```

- One `OUTCOME` line per distinct outcome. The counts add up to the number of
  measured calls; `once` prints a single line with count 1.
  + `ok <dev> <ino>`: the open succeeded. `<dev>` and `<ino>` are the opened
    file's `st_dev` and `st_ino`, in decimal.
  + `ok` alone: the open succeeded, in `time`, which does not `fstat`.
  + `error <label>`: the strategy failed. `<label>` names the error, without
    spaces. It is the errno's name (`ENOENT`) whenever the language exposes
    an errno, even one wrapped inside another error; otherwise it is the
    language's own stable identifier, such as the Java exception
    `NoSuchFileException`.
  + A strategy that decides an error itself reports an errno when it
    reproduces what the kernel would say for that lookup (`ELOOP` after too
    many symlinks, `ENOTDIR` for a file used as a directory), and a lowercase
    label when it refuses for its own reasons (`escape` for a path that would
    leave the root, `not-regular` for a FIFO opened as a file). Lowercase
    keeps such labels apart from errno names.
  + `unsupported` is reserved for a strategy that can't make the operation
    at all, such as one built on an interface that can only read, asked to
    write. The runner records the fixture as unsupported for that strategy,
    not as a refusal, as long as every call reported it and nothing outside
    the root changed. Unsupported counts as a failure.
  + Any of an errno's names will do where it has several (`EAGAIN` and
    `EWOULDBLOCK`, say): the runner compares errno labels by their value on
    the host. An errno the driver cannot name is `E<number>`, such as `E133`.
- `TIME` (from `once` and `time`) is the total time of the measured calls, in
  nanoseconds, measured by the driver around the calls alone. The arithmetic
  mean is `TIME` divided by the `OUTCOME` counts' sum.
- `WARMUP` (from `time` only) is the number of warm-up passes the driver made.
- `HIST` (from `time` only) describes the distribution of each outcome's
  calls: `time` reads the clock around every call, and prints one line per
  nonempty bucket of each outcome. `<outcome>` is the index, from 0, of an
  `OUTCOME` line in the order printed, and `<count>` is the number of that
  outcome's calls in the bucket. Lines come in increasing order of
  `<outcome>`, then of `<lower>`, and each outcome's counts add up to its
  `OUTCOME` count.
  + Buckets are fixed by the protocol, so histograms from any driver can be
    compared and merged. Below 16 ns each bucket is 1 ns wide; within
    `[2^k, 2^(k+1))` for k >= 4 each is `2^(k-4)` ns wide, 16 to a power of
    two, so a bucket is at most 1/16 as wide as its lower bound.
  + A call taking `v` ns falls in the bucket whose `<lower>` is `v` rounded
    down to a multiple of its width.

`list` prints one line per strategy, in one of the following formats:

```
STRATEGY <name> <semantics> <mechanism>
STRATEGY <name> <semantics> <mechanism> <how>
UNAVAILABLE <name> <semantics> <mechanism> <reason>
```

The first strategy listed is the language's plain idiom, such as joining the
root and the request with the standard library's join. The figures measure
the language's other strategies against it.

- `<name>` uses `a-z`, `0-9` and `-`, and is unique within the driver.
- `<semantics>` picks the expectations that judge the strategy: `beneath`
  (a fixture's `[expect]`) or `in_root` (`[expect.in_root]`).
- `<mechanism>` says how the strategy finds the file, so that strategies in
  different languages can be compared. It is one of these:
  + `concat`: join the root and the request as strings, and open the result.
  + `logical`: the same, but first clean up or refuse `.` and `..` as text,
    without looking at the filesystem.
  + `resolve`: resolve symlinks in the process, asking the kernel about each
    component in turn (with `readlink` or `lstat`), check the result, and
    open it by its path.
  + `walk`: open each component in turn with `openat`, relative to the
    directory opened before, and follow symlinks in the process.
  + `openat2`: make one `openat2` call, with `RESOLVE_BENEATH` or
    `RESOLVE_IN_ROOT`, so the kernel resolves the whole request.
  + `openat2-walk`: `openat2`, but `walk` for a request longer than
    `PATH_MAX`.

  A library that picks its way of working when it starts reports the one it
  picked on this host.
- `<how>` (optional) says how the strategy runs on this host, for a strategy
  that picks between ways of working when it starts (`openat2` with or without
  `OPENAT2_REGULAR`, say); it is the rest of the line. Results record it, so
  runs on different hosts can be told apart, but never parse it.
- `UNAVAILABLE` marks a strategy this host cannot run (no `openat2`, io_uring
  switched off); `<reason>` is the rest of the line.

## Exit status

- 0: the command ran, and standard output holds its result. A strategy's
  errors are outcomes, not failures.
- Anything else, including death by a signal or a timeout: a driver failure
  (bad arguments, an unavailable strategy, a crash). The runner records a
  failure, never an outcome, so a strategy that crashes cannot pass a fixture
  that accepts `refused`.

## Environment

- Drivers run with an empty working directory directly inside the sandbox,
  outside the root, so a strategy that ignores `<root>` fails the controls,
  and anything it creates shows up as a change outside the root.
- For fixtures with mounts, the runner starts the driver inside the fixture's
  namespace. Nothing changes for the driver.

## Registering a driver

The runner and the harness find drivers in `protocol/drivers.toml`, which has
one table per driver, named after its language:

```toml
[c]
build = [["make", "-C", "strategies/c"]]
command = ["strategies/c/build/driver"]
check_command = ["strategies/c/build/driver-check"]
platforms = ["linux"]
```

- `command` is the `DRIVER` command that the benchmark harness times. A
  program written with a `/` is relative to the repository root. A bare name,
  such as `python3`, is looked up on `PATH`.
- `check_command` (optional) is the command the correctness runner uses. It is
  meant for a build with extra checking, such as sanitizers, and defaults to
  `command`. Both commands must follow this protocol.
- `build` (optional) is a list of commands, run in order from the repository
  root before the driver is used. Each command should do nothing when its build
  is up to date, because the runner and the tests run them often.
- `sources` (optional) is a list of patterns, relative to the repository
  root, naming other files the driver runs, such as the modules a script
  imports or a library it opens while it runs. The runner and the harness
  record a hash of each matching file, each file in the command, the
  interpreter a script's `#!` line names, and the shared libraries each
  binary loads at startup, such as libc, so a result can be traced to
  exactly the code that produced it. A compiled driver needs none, since its
  binary and the libraries it loads at startup hold its code.
- `valgrind` (optional) is a table that says how the correctness runner's
  valgrind mode runs the driver. That mode always checks for leaked
  descriptors.
  + `command` is the command it runs, and defaults to `command`. Go's names
    a build with `-tags=valgrind`, whose runtime tells valgrind where each
    goroutine's stack is, so that valgrind can say where a descriptor was
    opened.
  + `memcheck` (default `true`) says whether it also checks memory. Set it
    to `false` for a runtime that memcheck misreads, such as Go's.
- `platforms` lists the values of Python's
  [`sys.platform`](https://docs.python.org/3/library/sys.html#sys.platform)
  that the driver runs on, such as `linux` or `darwin`. On any other host, the
  driver is skipped.
  + A name must be one in that table: a driver listing `macos` or `windows`
    would never run, so the runner rejects it.
  + A host matches a name if its `sys.platform` starts with that name,
    because some systems append their major version (FreeBSD reports
    `freebsd14` before Python 3.14).

## Not yet specified

Threads, retry counts (`openat2`'s `EAGAIN`), `newfile` in loops, and requests
containing NUL bytes.
