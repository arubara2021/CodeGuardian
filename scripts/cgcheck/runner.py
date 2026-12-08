"""Ordered section sweep with a fault barrier and a machine-readable result.

The runner is a fault barrier by design. One section that raises must be
recorded as a failure and the sweep must continue, because a verification
run that dies at the first broken phase tells you about one phase instead
of sixteen. That is why this module carries a ``BLE001`` ignore, exactly
as ``scripts/preflight.py`` does.

Exit codes distinguish three outcomes. Zero means every section that ran
passed. One means at least one failed, or — under ``--strict`` — at least
one skipped. Two means the sweep could not be assembled at all.

A skip is never silently a pass. The summary prints the skip count, and
``--strict`` promotes skips to failures for a CI job that must not accept
an unexercised check.

``scripts/`` is not an installed package, so the supported invocations are
``python scripts/integration_phase.py`` and
``PYTHONPATH=scripts python -m cgcheck.runner``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from collections.abc import Sequence
from typing import Any

from .registry import Section, SectionResult, discover, select

__all__ = ["build_parser", "main", "run_sections"]

_TAIL_LINES = 6


def build_parser() -> argparse.ArgumentParser:
    """Construct the sweep's argument parser."""
    parser = argparse.ArgumentParser(
        prog="cgcheck",
        description="Cross-phase public-API verification for CodeGuardian.",
    )
    parser.add_argument(
        "--through",
        type=int,
        default=None,
        metavar="N",
        help="Run sections for phases 0..N only.",
    )
    parser.add_argument(
        "--only",
        default=None,
        metavar="KEY",
        help="Run one section by key (p07-engines) or name (engines).",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_only",
        help="List the registered sections and exit without running them.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit one machine-readable result on stdout.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat a skipped section as a failure.",
    )
    return parser


def _tail(exc: BaseException) -> str:
    """Return the last lines of an exception's traceback."""
    lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
    joined = "".join(lines).strip().splitlines()
    return "\n".join(joined[-_TAIL_LINES:])


def run_sections(chosen: Sequence[Section]) -> tuple[SectionResult, ...]:
    """Execute each section, converting a raise into a recorded failure."""
    results: list[SectionResult] = []
    for item in chosen:
        started = time.monotonic()
        try:
            outcome = item.fn()
            status = outcome.status
            detail = outcome.detail
            evidence = dict(outcome.evidence)
        except Exception as exc:
            status = "fail"
            detail = f"{type(exc).__name__}: {exc}"
            evidence = {"traceback_tail": _tail(exc)}
        results.append(
            SectionResult(
                phase=item.phase,
                name=item.name,
                description=item.description,
                status=status,
                detail=detail,
                evidence=evidence,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        )
        if not sys.stderr.isatty():
            sys.stderr.write(f"cgcheck: {item.key} {status}\n")
        else:
            sys.stderr.write(f"cgcheck: {item.key:<22} {status:<4}  {detail}\n")
    return tuple(results)


def _summary(results: Sequence[SectionResult]) -> dict[str, Any]:
    """Aggregate counts and the failing keys."""
    counts = {"pass": 0, "fail": 0, "skip": 0}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    return {
        "total": len(results),
        "passed": counts["pass"],
        "failed": counts["fail"],
        "skipped": counts["skip"],
        "failures": [item.key for item in results if item.status == "fail"],
        "skips": [item.key for item in results if item.status == "skip"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the sweep and return a process exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        available = discover()
    except Exception as exc:
        sys.stderr.write(f"cgcheck: section discovery failed: {exc}\n")
        return 2
    chosen = select(available, through=args.through, only=args.only)
    if args.list_only:
        for item in chosen:
            sys.stdout.write(f"{item.key:<22} {item.description}\n")
        return 0
    if not chosen:
        sys.stderr.write("cgcheck: no sections matched the selection\n")
        return 2
    results = run_sections(chosen)
    summary = _summary(results)
    if args.as_json:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": summary["failed"] == 0
                    and (not args.strict or summary["skipped"] == 0),
                    "summary": summary,
                    "sections": [item.to_dict() for item in results],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        sys.stderr.write(
            f"\ncgcheck: {summary['passed']} passed, {summary['failed']} failed, "
            f"{summary['skipped']} skipped of {summary['total']}\n"
        )
        for item in results:
            if item.status != "pass":
                sys.stderr.write(
                    f"  {item.status.upper():<4} {item.key}: {item.detail}\n"
                )
    if summary["failed"]:
        return 1
    if args.strict and summary["skipped"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
