"""One dispatcher for the build subsystem: rust, native, wheel, docs, all.

The nine scripts named in the build order are thin entry points over this
package. This module is the real surface, so a decision about argument
names, exit codes, or output shape is stated once.

**stdout is a payload channel.** Every progress line a tool emits goes to
stderr. ``--json`` writes one machine-readable object to stdout, so a
caller can pipe it without cargo's progress lines corrupting the parse.

``all`` runs native, wheel, docs. It does not run ``rust`` separately:
the native step already builds the workspace through maturin or cargo,
and a second full workspace build would double the cost for no new
information.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from .docs import build_docs
from .env import BuildError, Environment
from .native import install_native
from .rust import build_workspace
from .wheel import build_wheel

__all__ = ["build_parser", "main"]

_TARGETS = ("rust", "native", "wheel", "docs", "all")


def _jsonable(value: Any) -> Any:
    """Convert dataclasses and paths into JSON-serializable values."""
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def build_parser() -> argparse.ArgumentParser:
    """Construct the build dispatcher's argument parser."""
    parser = argparse.ArgumentParser(
        prog="cgbuild",
        description="CodeGuardian build subsystem: one contract, several strategies.",
    )
    parser.add_argument("target", choices=_TARGETS, help="What to build.")
    parser.add_argument(
        "--strategy",
        choices=("auto", "maturin", "cargo"),
        default="auto",
        help="Native build strategy. auto tries maturin, then cargo.",
    )
    parser.add_argument(
        "--profile",
        choices=("release", "dev"),
        default="release",
        help="Cargo profile for the rust target.",
    )
    parser.add_argument(
        "--locked",
        action="store_true",
        help="Pass --locked to cargo so a stale Cargo.lock fails loudly.",
    )
    parser.add_argument(
        "--pure",
        action="store_true",
        help="Build the hatchling py3-none-any wheel instead of the platform wheel.",
    )
    parser.add_argument(
        "--no-prove",
        action="store_true",
        help="Skip the clean-venv install-and-import proof. Not a pass.",
    )
    parser.add_argument(
        "--with-deps",
        action="store_true",
        help="Install the full dependency tree during the wheel proof.",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Pass --clean to mkdocs so a renamed page cannot survive.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit one machine-readable result on stdout.",
    )
    return parser


def _run_target(
    target: str, args: argparse.Namespace, env: Environment
) -> dict[str, Any]:
    """Execute one target and return its typed result as a mapping."""
    if target == "rust":
        result = build_workspace(env, locked=args.locked, profile=args.profile)
        return {"target": target, "ok": result.ok, "result": _jsonable(result)}
    if target == "native":
        outcome = install_native(env, strategy=args.strategy, locked=args.locked)
        return {"target": target, "ok": outcome.ok, "result": _jsonable(outcome)}
    if target == "wheel":
        built = build_wheel(
            env,
            pure=args.pure,
            prove=not args.no_prove,
            with_deps=args.with_deps,
        )
        return {"target": target, "ok": built.ok, "result": _jsonable(built)}
    built_docs = build_docs(env, clean=args.clean)
    return {"target": target, "ok": built_docs.ok, "result": _jsonable(built_docs)}


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch a build target and return a process exit code.

    Exit 0 means every requested step verified. Exit 1 means a step
    failed. Exit 2 means the environment could not be resolved, which is
    a usage condition rather than a build failure.
    """
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        env = Environment.detect()
    except BuildError as exc:
        sys.stderr.write(f"cgbuild: {exc}\n")
        return 2
    sys.stderr.write(f"cgbuild: {env.describe()}\n")
    targets = ("native", "wheel", "docs") if args.target == "all" else (args.target,)
    results: list[dict[str, Any]] = []
    failed = False
    for target in targets:
        payload = _run_target(target, args, env)
        results.append(payload)
        if not payload["ok"]:
            failed = True
            sys.stderr.write(f"cgbuild: {target} FAILED\n")
            break
        sys.stderr.write(f"cgbuild: {target} ok\n")
    if args.as_json:
        document = {
            "ok": not failed,
            "root": str(env.repo_root),
            "steps": results,
        }
        sys.stdout.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return 1 if failed else 0
