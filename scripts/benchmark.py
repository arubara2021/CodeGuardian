"""Record and compare timings, with a machine fingerprint that gates comparison.

A committed baseline measures the machine as much as the code. Two runners
with the same operating system and interpreter label can differ by a factor
of two, and a gate that compares across them reports regressions that are
really hardware drift. So every baseline stores a fingerprint, and a
comparison across different fingerprints is **refused**, not reported.

Three behaviours, and the third is the point:

* no baseline           → record, print numbers, state that no regression
                          claim is made;
* different fingerprint → print both, refuse the comparison, exit zero;
* same fingerprint      → compare medians, optionally fail on a threshold.

Measurements are median-of-N with warmup. There is no calibration loop, so
sub-millisecond operations are reported with that caveat rather than
presented as precise. The operations here are millisecond-scale, where
median-of-N is defensible.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from cgbuild import BuildError, Environment

__all__ = ["build_parser", "fingerprint", "main"]

_ROUNDS = 7
_WARMUP = 2


def _cpu_model() -> str:
    """Return the processor model string, or a platform fallback."""
    info = Path("/proc/cpuinfo")
    if info.is_file():
        try:
            for line in info.read_text(encoding="utf-8").splitlines()[:64]:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def fingerprint() -> dict[str, object]:
    """Return the environment identity a baseline is valid for."""
    return {
        "system": platform.system(),
        "machine": platform.machine(),
        "cpu": _cpu_model(),
        "cores": os.cpu_count() or 0,
        "python": f"{platform.python_implementation()}-{platform.python_version()}",
    }


def _commit(root: Path) -> str:
    """Return the short HEAD commit, or ``unknown`` outside a repository."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _bench_storage() -> None:
    """Open a database and apply every migration."""
    from codeguardian.core.storage.migration_runner import MigrationRunner
    from codeguardian.core.storage.sqlite_store import SQLiteStore

    with tempfile.TemporaryDirectory(prefix="cgbench-") as tmp:
        store = SQLiteStore(Path(tmp) / "bench.db")
        store.open()
        try:
            MigrationRunner(store).run()
        finally:
            store.close()


def _bench_plugins() -> None:
    """Discover every bundled plugin through the fault barrier."""
    from codeguardian.core.plugins import PluginRegistry

    PluginRegistry.discover_bundled()


def _bench_catalog() -> None:
    """Admit one tool into a fresh MCP catalog."""
    from codeguardian.core.mcp.catalog import ToolCatalog, ToolObservation
    from codeguardian.core.mcp.types import ToolIdentity
    from codeguardian.core.storage.migration_runner import MigrationRunner
    from codeguardian.core.storage.sqlite_store import SQLiteStore

    with tempfile.TemporaryDirectory(prefix="cgbench-") as tmp:
        store = SQLiteStore(Path(tmp) / "bench.db")
        store.open()
        try:
            MigrationRunner(store).run()
            catalog = ToolCatalog(store)
            catalog.observe(
                ToolObservation(ToolIdentity("bench", "read_file"), "Read a file.")
            )
        finally:
            store.close()


_OPERATIONS: dict[str, Callable[[], None]] = {
    "storage_migrate": _bench_storage,
    "plugins_discover": _bench_plugins,
    "mcp_catalog_admit": _bench_catalog,
}


def _measure(fn: Callable[[], None]) -> dict[str, object]:
    """Return median and spread for one operation, in milliseconds."""
    for _ in range(_WARMUP):
        fn()
    samples: list[float] = []
    for _ in range(_ROUNDS):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000.0)
    return {
        "median_ms": round(statistics.median(samples), 3),
        "min_ms": round(min(samples), 3),
        "max_ms": round(max(samples), 3),
        "rounds": _ROUNDS,
        "warmup": _WARMUP,
    }


def build_parser() -> argparse.ArgumentParser:
    """Construct the benchmark runner's argument parser."""
    parser = argparse.ArgumentParser(
        prog="codeguardian-benchmark",
        description="Record and compare timings against a fingerprinted baseline.",
    )
    parser.add_argument("--only", default=None, help="Run one named operation.")
    parser.add_argument(
        "--record", action="store_true", help="Overwrite the baseline for this machine."
    )
    parser.add_argument(
        "--fail-on-regression",
        type=float,
        default=None,
        metavar="PCT",
        help="Exit 1 when a same-fingerprint median is slower by this percent.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Measure, record, or compare, and return a process exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        root = Environment.detect().repo_root
    except BuildError as exc:
        sys.stderr.write(f"benchmark: {exc}\n")
        return 2
    baseline_dir = root / "benchmarks" / "baselines"
    baseline_dir.mkdir(parents=True, exist_ok=True)
    current = fingerprint()
    names = [args.only] if args.only else sorted(_OPERATIONS)
    if args.only and args.only not in _OPERATIONS:
        sys.stderr.write(
            f"benchmark: unknown operation {args.only!r}; "
            f"known: {', '.join(sorted(_OPERATIONS))}\n"
        )
        return 2
    results: list[dict[str, object]] = []
    regressed = False
    for name in names:
        measured = _measure(_OPERATIONS[name])
        path = baseline_dir / f"{name}.json"
        entry: dict[str, object] = {"name": name, **measured}
        prior: dict[str, object] | None = None
        if path.is_file():
            try:
                prior = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prior = None
        if prior is None or args.record:
            path.write_text(
                json.dumps(
                    {
                        "fingerprint": current,
                        "commit": _commit(root),
                        "recorded_at": time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                        ),
                        **measured,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            entry["verdict"] = "recorded"
            entry["note"] = "no baseline comparison; no regression claim"
        elif prior.get("fingerprint") != current:
            entry["verdict"] = "incomparable"
            entry["note"] = (
                "baseline recorded on different hardware; comparison refused"
            )
            entry["baseline_fingerprint"] = prior.get("fingerprint")
        else:
            before = float(prior.get("median_ms", 0.0))
            after = float(measured["median_ms"])
            delta = ((after - before) / before * 100.0) if before > 0 else 0.0
            entry["verdict"] = "compared"
            entry["baseline_median_ms"] = before
            entry["delta_pct"] = round(delta, 2)
            if args.fail_on_regression is not None and delta > args.fail_on_regression:
                entry["regressed"] = True
                regressed = True
        results.append(entry)
    payload = {"ok": not regressed, "fingerprint": current, "results": results}
    if args.as_json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        for item in results:
            sys.stderr.write(
                f"  {item['name']:<20} {item['median_ms']:>9} ms  {item['verdict']}\n"
            )
            if item.get("note"):
                sys.stderr.write(f"      {item['note']}\n")
            if item.get("delta_pct") is not None:
                sys.stderr.write(f"      delta {item['delta_pct']:+.2f}%\n")
    return 1 if regressed else 0


if __name__ == "__main__":
    raise SystemExit(main())
