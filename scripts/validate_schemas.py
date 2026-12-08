"""Validate every published schema against the draft 2020-12 meta-schema.

This checks that each schema is itself a valid schema. It does **not**
validate artifact instances against schemas — that is what the contract
tests do. The distinction matters: a schema can be well-formed and still
not describe the artifact a phase produces.

The previous version of this file was zero bytes. An empty Python file
exits zero, so ``just validate-schemas`` reported success while validating
nothing. This version exits non-zero on any failure, and reports the
count it actually checked so a silent zero is visible.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from cgbuild import BuildError, Environment
from jsonschema import Draft202012Validator, SchemaError

__all__ = ["build_parser", "main", "validate_directory"]

_DRAFT = "https://json-schema.org/draft/2020-12/schema"


def build_parser() -> argparse.ArgumentParser:
    """Construct the schema validator's argument parser."""
    parser = argparse.ArgumentParser(
        prog="codeguardian-validate-schemas",
        description="Validate every schemas/*.json against draft 2020-12.",
    )
    parser.add_argument("--schemas-dir", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def validate_directory(directory: Path) -> dict[str, object]:
    """Check every schema in ``directory`` and return a typed summary."""
    if not directory.is_dir():
        return {
            "ok": False,
            "checked": 0,
            "failures": [f"no schemas directory at {directory}"],
            "schemas": [],
        }
    paths = sorted(directory.glob("*.json"))
    failures: list[str] = []
    checked: list[str] = []
    for path in paths:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            failures.append(f"{path.name}: unreadable or invalid JSON: {exc}")
            continue
        if not isinstance(document, dict):
            failures.append(f"{path.name}: top level is not an object")
            continue
        declared = document.get("$schema")
        if declared != _DRAFT:
            failures.append(
                f"{path.name}: $schema is {declared!r}, expected draft 2020-12"
            )
            continue
        try:
            Draft202012Validator.check_schema(document)
        except SchemaError as exc:
            failures.append(f"{path.name}: {exc.message}")
            continue
        checked.append(path.stem)
    return {
        "ok": not failures and bool(checked),
        "checked": len(checked),
        "failures": failures,
        "schemas": checked,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the schema directory and return a process exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    directory = args.schemas_dir
    if directory is None:
        try:
            directory = Environment.detect().repo_root / "schemas"
        except BuildError as exc:
            sys.stderr.write(f"validate-schemas: {exc}\n")
            return 2
    result = validate_directory(Path(directory))
    if args.as_json:
        sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    else:
        for failure in result["failures"]:
            sys.stderr.write(f"  FAIL {failure}\n")
        sys.stderr.write(
            f"validate-schemas: {result['checked']} schemas checked, "
            f"{len(result['failures'])} failures\n"
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
