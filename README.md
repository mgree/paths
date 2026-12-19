# What is the cost of correct path handling?

A Linux program has many options for how it works with and resolves paths.
What does it mean to be correct, and how do implementation choices in path handling affect performance?
Our analysis studies a variety of implementations in a variety of languages to determine their correctness and speed.

We introduce [the five path resolution mechanisms](#path-resolution-mechanisms), the [hazards they confront](#hazards-make-path-resolution-difficult), and how correctly these strategies behave.
Finally, we analyze their performance.

## Path resolution mechanisms

The core mechanism studied here is _path resolution relative to a root_.
This is a problem found in web servers---translate `https://domain.com/path/to/file.html` to some `/var/www/path/to/file.html`---and containers---translate `/path/to/file` to some `/var/lib/container/image/path/to/file`.
That is, the program has a designated, well known root path (`/var/www`, `/var/lib/container/image`).
A _request_ asks for a path relative to that root (`/path/to/file.html`, `/path/to/file`).
It is the program's job to either (a) identify the file that request should resolve to or (b) refuse to resolve the path (e.g., because it would escape the root).

There are five fundamental mechanisms for path resolution:
string concatenation (`concat`), 
string manipulation of the path to a canonical form (`logical`),
component-by-component resolution of the path (`resolve`),
walking the path explicitly with file descriptors (`walk`),
and the `openat2` system call introduced in 2020 (`openat2`).
Finally, there is a hybrid sixth strategy, `openat2-walk`, which uses `openat2` when paths are under `PATH_MAX`, but falls back to `walk` when it encounters `ENAMETOOLONG`.

## Hazards make path resolution difficult

Any implementation must confront _hazards_ in the request (`../../../../etc/ssl/private/server.key`), in the tree (symlinks and magic links, paths longer than `PATH_MAX`), and in the system configuration (bind mounts, `/proc`).
The mechanisms above confront these hazards differently---some better than others.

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

## Results

<!-- writeup:headline -->
| Language | Strategy | Time vs join | Hostile request, reads | Hostile tree | Hostile tree, changed during lookup |
|---|---|---|---|---|---|
| c | `string-concat` | ×1 | 💥 10/15, 2 escapes | 💥 22/36, 9 escapes | 💥 23/39, 11 escapes |
| c | `logical` | ×1.14 (1.13–1.16) | ⚠️ 13/15 | 💥 24/36, 7 escapes | 💥 26/39, 8 escapes |
| c | `realpath` | ×4.40 (4.32–4.47) | ⚠️ 12/15 | 💥 29/36, 2 escapes | 💥 31/39, 3 escapes |
| c | `walk-beneath` | ×4.53 (4.45–4.61) | ✅ 15/15 | ✅ 36/36 | ✅ 39/39 |
| c | `openat2-beneath` | ×0.94 (0.92–0.95) | ⚠️ 13/15 | ⚠️ 34/36 | ⚠️ 37/39 |
| c | `openat2-walk-beneath` | ×0.94 (0.93–0.96) | ✅ 15/15 | ✅ 36/36 | ✅ 39/39 |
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
| python | `walk-beneath` | ×4.18 (4.14–4.22) | ✅ 15/15 | ✅ 36/36 | ✅ 39/39 |
| python | `libpathrs` | ×1.34 (1.32–1.35) | ⚠️ 13/15 | ⚠️ 29/36 | ⚠️ 32/39 |

- Time: per call, at depth 16, half-L3 on tmpfs, with a 95% t interval over the sessions that ran depth+working-set.
- Correctness: fixtures passed / fixtures judged under each column's threat model, without fixtures that mount proc or bind inside the root.
- ✅ all passed; ⚠️ some failed, none escaped; 💥 some escaped the root.
- Sources, in results/sessions: 10 sessions (20261214T021617Z, 20261214T034251Z, 20261214T130153Z, 20261214T144441Z, 20261214T170815Z, 20261214T211616Z, 20261214T223425Z, 20261214T235708Z, 20261215T011733Z, 20261215T024213Z) and all 15 correctness checks.
<!-- /writeup:headline -->

There are some fixtures that need `/proc` or a bind mount inside the root; these are dependent on host configuration, and omitted from the table.
C's `walk-beneath`, `openat2-beneath`, and `openat2-walk-beneath` strategies and Python's `walk-beneath` strategy make a policy choice: `-beneath` (shown above) refuses requests that escape; `-in-root` (omitted) re-roots escaping paths as if the root were `/` instead of refusing them.


## Threat models

## What's here

## Running it

## License
