# Path handling: correctness and cost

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
