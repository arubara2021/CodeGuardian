"""Shared fixtures for the CodeGuardian test suite.

Every fixture here is opt-in. Nothing is autouse, nothing changes the
asyncio mode, and nothing runs at import. A suite of two thousand tests
already passes against the per-file fixtures its authors wrote; a global
conftest that altered environment or event-loop policy would change all
of them at once, which is the wrong blast radius for a helper module.

Three things are provided:

* ``cg_home`` — an isolated ``CODEGUARDIAN_HOME`` so a test that writes
  artifacts, an audit log, or a lockfile never touches the developer's
  real state directory;
* ``cg_store`` — an opened, fully migrated SQLite store on a temporary
  database, closed on teardown;
* ``requires_native`` — a marker that skips a test when the compiled
  extension cannot be imported, so a pure-Python checkout reports an
  honest skip rather than an ImportError traceback.

The marker is registered rather than merely used, so ``--strict-markers``
does not reject it.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Register the markers this suite defines."""
    config.addinivalue_line(
        "markers",
        "requires_native: skip when the compiled CodeGuardian extension "
        "is unavailable in this interpreter",
    )


def _native_available() -> bool:
    """Return whether the compiled extension imports in this interpreter."""
    try:
        from codeguardian import _native
    except ImportError:
        return False
    return callable(getattr(_native, "build_graph", None))


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip ``requires_native`` tests when the extension is absent."""
    del config
    if _native_available():
        return
    skip = pytest.mark.skip(
        reason="codeguardian._native is unavailable; run scripts/build_pyo3.py"
    )
    for item in items:
        if "requires_native" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def cg_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``CODEGUARDIAN_HOME`` at an isolated temporary directory.

    The daemon, the audit writer, and the artifact store all resolve
    their state directory from this variable. Redirecting it keeps a
    test's writes out of ``~/.codeguardian`` and makes two tests running
    in the same session independent.
    """
    home = tmp_path / "cg-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(home))
    return home


@pytest.fixture
def cg_store(tmp_path: Path) -> Iterator[object]:
    """Yield an opened, fully migrated store on a temporary database."""
    from codeguardian.core.storage.migration_runner import MigrationRunner
    from codeguardian.core.storage.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / "cg-test.db")
    store.open()
    MigrationRunner(store).run()
    try:
        yield store
    finally:
        store.close()
