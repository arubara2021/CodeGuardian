"""Apply pending SQL migrations, or report them without touching the database.

A thin command surface over ``MigrationRunner``. The runner already sorts
``.sql`` files lexicographically, checks each against ``_schema_migrations``,
and applies only what is missing, so running it twice applies nothing the
second time. This script does not reimplement that logic; a second idea of
what "applied" means is exactly how a migration history drifts.

``--dry-run`` never writes. When the database does not exist it reports
every migration as pending without creating the file, because a dry run
that creates a database is not dry.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from codeguardian.core.errors import CodeGuardianError
from codeguardian.core.storage.migration_runner import MigrationRunner
from codeguardian.core.storage.sqlite_store import SQLiteStore

__all__ = ["build_parser", "main"]


def _default_db() -> Path:
    """Resolve the state database the daemon uses."""
    home = os.environ.get("CODEGUARDIAN_HOME", "").strip()
    base = Path(home).expanduser() if home else Path.home() / ".codeguardian"
    return base / "codeguardian.db"


def build_parser() -> argparse.ArgumentParser:
    """Construct the migration runner's argument parser."""
    parser = argparse.ArgumentParser(
        prog="codeguardian-migrate",
        description="Apply or report pending CodeGuardian schema migrations.",
    )
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--migrations-dir", type=Path, default=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report pending migrations without applying or creating anything.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Apply or report migrations and return a process exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    db_path = (args.db_path or _default_db()).expanduser()
    payload: dict[str, object] = {
        "db_path": str(db_path),
        "dry_run": bool(args.dry_run),
    }

    if args.dry_run and not db_path.is_file():
        directory = args.migrations_dir
        if directory is None:
            from codeguardian.core.storage import migration_runner as module

            directory = Path(module.__file__).parent / "migrations"
        versions = tuple(sorted(p.stem for p in Path(directory).glob("*.sql")))
        payload.update(
            ok=True,
            applied=[],
            skipped=[],
            pending=list(versions),
            note="database does not exist; nothing was created",
        )
        _emit(payload, args.as_json)
        return 0

    store = SQLiteStore(db_path)
    try:
        store.open()
        runner = MigrationRunner(store, args.migrations_dir)
        if args.dry_run:
            versions = runner.pending()
            payload.update(ok=True, applied=[], pending=list(versions))
            _emit(payload, args.as_json)
            return 0
        result = runner.run()
        payload.update(
            ok=True,
            applied=list(result.applied),
            skipped=list(result.skipped),
            pending=[],
        )
        _emit(payload, args.as_json)
        return 0
    except CodeGuardianError as exc:
        payload.update(ok=False, error=exc.code.value, detail=exc.message)
        _emit(payload, args.as_json)
        return 1
    finally:
        store.close()


def _emit(payload: dict[str, object], as_json: bool) -> None:
    """Write one result to stdout as JSON, or a human summary to stderr."""
    if as_json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return
    if not payload.get("ok"):
        sys.stderr.write(f"migrate: FAILED {payload.get('detail')}\n")
        return
    applied = payload.get("applied") or []
    pending = payload.get("pending") or []
    skipped = payload.get("skipped") or []
    if payload.get("dry_run"):
        sys.stderr.write(f"migrate: {len(pending)} pending, nothing applied\n")
        for version in pending:
            sys.stderr.write(f"  would apply {version}\n")
        return
    sys.stderr.write(
        f"migrate: {len(applied)} applied, {len(skipped)} already recorded\n"
    )
    for version in applied:
        sys.stderr.write(f"  applied {version}\n")


if __name__ == "__main__":
    raise SystemExit(main())
