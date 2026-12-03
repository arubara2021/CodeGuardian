"""Storage facade for CodeGuardian.

This package holds every layer that persists data beyond a single
process: the SQLite metadata index, the filesystem artifact store, the
binary Code Property Graph file, the cache, the skill library, the
run query / control-plane store, and the migration runner. Later
modules import from this package rather than from the individual files,
so the internal layout stays free to change.

The exports below are flat re-exports. A caller writes
``from codeguardian.core.storage import SQLiteStore`` and does not need
to know that the implementation lives in ``sqlite_store.py``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from .cache import Cache
from .cleanup import CleanupSummary, run_cleanup
from .filesystem_store import FilesystemStore
from .graph_store import CPGHeader, GraphStore
from .migration_runner import MigrationResult, MigrationRunner
from .skill_store import SkillStore
from .sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from .run_queries import (
        IdempotencyConflictError,
        IdempotencyRecord,
        IdempotencyResult,
        RunNotFoundError,
        RunQueryService,
    )

_LAZY_RUN_QUERY_EXPORTS: frozenset[str] = frozenset(
    {
        "IdempotencyConflictError",
        "IdempotencyRecord",
        "IdempotencyResult",
        "RunNotFoundError",
        "RunQueryService",
    }
)

__all__ = [
    "CPGHeader",
    "Cache",
    "CleanupSummary",
    "FilesystemStore",
    "GraphStore",
    "IdempotencyConflictError",
    "IdempotencyRecord",
    "IdempotencyResult",
    "MigrationResult",
    "MigrationRunner",
    "RunNotFoundError",
    "RunQueryService",
    "SQLiteStore",
    "SkillStore",
    "run_cleanup",
]


def __getattr__(name: str) -> Any:
    """Lazily resolve ``run_queries`` exports to avoid storage/orchestrator import cycles."""
    if name in _LAZY_RUN_QUERY_EXPORTS:
        module = importlib.import_module(".run_queries", __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Expose both eager and lazy re-exports to ``dir()`` and interactive tooling."""
    return sorted(set(globals()) | set(__all__))
