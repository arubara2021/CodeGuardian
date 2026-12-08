# Benchmarks

`scripts/benchmark.py` records timings and compares them against a baseline
**only when the baseline was recorded on the same machine**. That restriction
is the whole design, and it is not a convenience.

## Why the fingerprint gate exists

A committed baseline measures the hardware as much as the code. Two CI runners
with the same operating system and interpreter label can differ by a factor of
two. A gate that compares across them reports regressions that are really
runner drift, and a gate that cries wolf gets ignored — at which point it
protects nothing.

So every baseline stores a fingerprint alongside its numbers:

| Field | Source |
|---|---|
| `system` | `platform.system()` |
| `machine` | `platform.machine()` |
| `cpu` | `model name` from `/proc/cpuinfo`, else `platform.processor()` |
| `cores` | `os.cpu_count()` |
| `python` | implementation and version |

## Three behaviours

| Situation | What happens | Exit |
|---|---|---|
| No baseline for this operation | Records one. Prints the numbers and states **no regression claim**. | 0 |
| Baseline exists, fingerprint **differs** | Prints both. **Refuses the comparison.** Reports `incomparable`. | 0 |
| Baseline exists, fingerprint **matches** | Compares medians, reports `delta_pct`. | 0, or 1 with `--fail-on-regression` |

A differing fingerprint is not a failure. It is an environment fact, and
treating it as a regression would be the false signal this design avoids.

## What is measured

| Operation | What it does |
|---|---|
| `storage_migrate` | Open a fresh SQLite database and apply every migration |
| `plugins_discover` | Discover every bundled plugin through the fault barrier |
| `mcp_catalog_admit` | Admit one tool into a fresh MCP catalog |

**These are startup-cost measurements, not pipeline throughput.** No operation
calls a model, opens a socket, or parses a real repository. A number here says
nothing about how long a refactor takes. Reading it as one would be a category
error, and the honest framing is worth more than a bigger-looking number.

## Method, and its limit

Median of **7 rounds** after **2 warmup rounds**, timed with
`time.perf_counter()`.

There is **no calibration loop**. `pytest-benchmark` calibrates the timer to
the operation's magnitude; this script does not, because it adds a dependency
and the operations here are millisecond-scale where median-of-7 is defensible.
The consequence is stated rather than hidden: **sub-millisecond operations
would be reported with a precision this method does not have.** If a future
operation lands in that range, adopt a calibrated timer before trusting it.

## Running

```sh
just benchmark                                    # all three
python scripts/benchmark.py --only storage_migrate
python scripts/benchmark.py --record              # overwrite this machine's baseline
python scripts/benchmark.py --fail-on-regression 15
python scripts/benchmark.py --json
```

`--fail-on-regression PCT` exits 1 when a same-fingerprint median is slower
by more than PCT. It never fires on an incomparable baseline, because there is
nothing to compare.

## Baselines are per-machine and not committed

`benchmarks/baselines/*.json` is gitignored. Each machine records its own;
`.gitkeep` keeps the directory present on a fresh checkout. Committing one
machine's numbers would invite exactly the cross-machine comparison the
fingerprint gate refuses.

## Fixtures

`benchmarks/fixtures/` is a placeholder. The current operations generate their
own temporary databases and do not read it.

## Adding an operation

Add a zero-argument callable to `_OPERATIONS` in `scripts/benchmark.py`. It
must be self-contained: create its own temporary state, clean up, and touch
no network. An operation that depends on a developer's real `~/.codeguardian`
would produce numbers that vary with their history rather than with the code.
