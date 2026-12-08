"""Legacy-mode safety invariants on a fixture repository.

These assertions are about what the pipeline must **never** do, which is the
half of the gate provable without a successful writer: a run started with
``apply=False`` must leave the workspace byte-identical, an unresolvable
target must not conjure a file, and every persisted status must be inside the
runs table's legal vocabulary.

A safety invariant that holds on the refusal path is still a safety
invariant. It is not a substitute for the success-path diff assertion, and it
is not presented as one.

An earlier draft carried two assertions that could not fail: a literal
``... or True``, and a query for ``status = 'applied'`` — a value the runs
table's CHECK constraint forbids, so the result was always empty. Both are
replaced with assertions on the vocabulary the schema actually permits.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.models import routing_router
from tests.fixtures.repositories import build_repo, spec_by_name
from tests.fixtures.sandboxes import fake_sandbox_scope

_TERMINAL = frozenset({"completed", "failed", "paused", "stopped", "interrupted"})
_RUNS_VOCABULARY = frozenset({"running", "paused", "success", "failure", "stopped"})


def _tree_digest(root: Path) -> str:
    """Hash every source file's path and bytes, deterministically."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        digest.update(str(path.relative_to(root)).encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _file_count(root: Path) -> int:
    """Count source files, excluding git metadata."""
    return sum(1 for p in root.rglob("*") if p.is_file() and ".git" not in p.parts)


@pytest.fixture
async def legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from codeguardian.cli import wiring
    from codeguardian.cli.daemon import DaemonConfig, build_default_daemon

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(home))
    monkeypatch.setenv("GROQ_API_KEY", "e2e-fixture-key-never-sent")
    repo = build_repo(spec_by_name("chain"), tmp_path)
    router, _provider = routing_router()
    monkeypatch.setattr(
        wiring, "FallbackModelProvider", lambda *_a, **_k: router, raising=True
    )
    monkeypatch.setattr(
        wiring,
        "open_sandbox",
        lambda root, *_a, **_k: fake_sandbox_scope(Path(root)),
        raising=True,
    )
    daemon = build_default_daemon(
        DaemonConfig(
            port=0,
            db_path=tmp_path / "cg.db",
            lockfile_path=home / "daemon.json",
            repo_root=repo.root,
        )
    )
    await daemon.start()
    try:
        yield daemon, repo
    finally:
        await daemon.stop()


async def _settle(daemon: Any, run_id: str) -> dict[str, Any]:
    session = daemon.get_session(run_id)
    if session is not None and session.task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(session.task), timeout=120.0)
    envelope = await daemon.get_run_projection(run_id=run_id)
    return dict(envelope["projection"])


@pytest.mark.asyncio
async def test_apply_false_never_writes_the_workspace(legacy) -> None:
    """The load-bearing safety invariant: no apply, no mutation."""
    daemon, repo = legacy
    before = _tree_digest(repo.root)
    started = await daemon.start_run(
        repo=str(repo.root),
        target=repo.target,
        directive="Refactor slugify to use a compiled pattern.",
        mode="legacy",
        verify=True,
        apply=False,
    )
    projection = await _settle(daemon, started["run_id"])
    assert projection["status"] in _TERMINAL
    assert _tree_digest(repo.root) == before, (
        "a run with apply=False modified the workspace"
    )


@pytest.mark.asyncio
async def test_persisted_status_is_inside_the_legal_vocabulary(legacy) -> None:
    """Catches a projection status leaking past the storage translation."""
    daemon, repo = legacy
    started = await daemon.start_run(
        repo=str(repo.root),
        target=repo.target,
        directive="Audit only.",
        mode="legacy",
        verify=True,
        apply=False,
    )
    await _settle(daemon, started["run_id"])
    rows = daemon._store.query(
        "SELECT run_id, status FROM runs WHERE run_id = ?", (started["run_id"],)
    )
    assert len(rows) == 1, [dict(r) for r in rows]
    persisted = str(rows[0]["status"])
    assert persisted in _RUNS_VOCABULARY, persisted


@pytest.mark.asyncio
async def test_unresolvable_target_creates_nothing(legacy) -> None:
    """A target naming nothing must not conjure a file into the workspace."""
    daemon, repo = legacy
    before_digest = _tree_digest(repo.root)
    before_count = _file_count(repo.root)
    started = await daemon.start_run(
        repo=str(repo.root),
        target="does_not_exist.py:no_such_symbol",
        directive="Refactor a symbol that is not there.",
        mode="legacy",
        verify=True,
        apply=False,
    )
    projection = await _settle(daemon, started["run_id"])
    assert projection["status"] in _TERMINAL
    assert _tree_digest(repo.root) == before_digest
    assert _file_count(repo.root) == before_count
    assert not (repo.root / "does_not_exist.py").exists()


@pytest.mark.asyncio
async def test_a_failed_run_always_carries_a_typed_error(legacy) -> None:
    """A failure without a typed error is an unactionable failure."""
    daemon, repo = legacy
    started = await daemon.start_run(
        repo=str(repo.root),
        target="does_not_exist.py:no_such_symbol",
        directive="Force a failure.",
        mode="legacy",
        verify=True,
        apply=False,
    )
    projection = await _settle(daemon, started["run_id"])
    if projection["status"] != "failed":
        pytest.skip(
            f"run reached {projection['status']!r}, not 'failed'; "
            "the error-carrying invariant is only meaningful on a failure"
        )
    error = projection.get("error")
    assert error, "a failed run carried no error object"
    assert str(error.get("error_code") or error.get("code")), error


@pytest.mark.asyncio
async def test_leaf_target_runs_without_a_caller_chain(legacy, tmp_path) -> None:
    """The control for blast radius: zero callers must still reach terminal.

    A pipeline that only ever sees a target with callers cannot distinguish
    "computed zero" from "failed to compute".
    """
    from codeguardian.core.orchestrator.phase_graphs import LEGACY_GRAPH

    daemon, _repo = legacy
    leaf = build_repo(spec_by_name("leaf"), tmp_path)
    before = _tree_digest(leaf.root)
    started = await daemon.start_run(
        repo=str(leaf.root),
        target=leaf.target,
        directive="Annotate normalize.",
        mode="legacy",
        verify=False,
        apply=False,
    )
    projection = await _settle(daemon, started["run_id"])
    assert projection["status"] in _TERMINAL
    assert len(projection["slots"]) == len(LEGACY_GRAPH.slots)
    assert _tree_digest(leaf.root) == before
