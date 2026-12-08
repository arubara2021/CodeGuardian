"""End-to-end pipeline gate on a fixture repository, with no network and no key.

The daemon is the production one: ``build_default_daemon`` assembles the real
engine, the real orchestrator, the real agent registry, and the real SQLite
writer. Two things are substituted, both test-scoped: the model router, so
seven LLM slots resolve deterministically without a credential; and the
sandbox opener, so the run needs neither ``codeguardian-rpcd`` nor bubblewrap.

**What this proves.** A directive becomes a run row, the orchestrator walks
the graph to a terminal state, the slot list matches the graph exactly, the
audit chain seals and verifies, and the reporter layer renders a schema-valid
summary and a PR body from the files the engine wrote. One run, one writer,
one chain.

**What it does not yet prove.** That a *successful* writer produces a valid
diff. The writer parses its model output into a typed candidate and that
format lives in the agent and its prompt. A stub returning prose makes the
analyst refuse. Asserting "a diff or a refusal" would be a test that cannot
fail, so the success-path assertion is recorded as pending the verified
response bodies rather than faked here.

Every assertion in this file is unconditional. An earlier draft carried a
tautology (``isinstance(sorted(...), list)``) and a dead ``if False`` branch;
both are gone, and the reason is recorded so the next reader does not
reintroduce them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.models import routing_router
from tests.fixtures.repositories import build_repo, spec_by_name
from tests.fixtures.sandboxes import fake_sandbox_scope

_TERMINAL = frozenset({"completed", "failed", "paused", "stopped", "interrupted"})
# The runs table's CHECK vocabulary, not the projection's. Translation
# happens at the storage boundary in the daemon.
_RUNS_VOCABULARY = frozenset({"running", "paused", "success", "failure", "stopped"})
_SLOT_VOCABULARY = frozenset(
    {"pending", "running", "completed", "failed", "cancelled", "skipped"}
)


@pytest.fixture
async def pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A fully wired daemon over a fixture repo, with keyless models."""
    from codeguardian.cli import wiring
    from codeguardian.cli.daemon import DaemonConfig, build_default_daemon

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(home))
    monkeypatch.setenv("GROQ_API_KEY", "e2e-fixture-key-never-sent")

    repo = build_repo(spec_by_name("chain"), tmp_path)
    router, provider = routing_router()

    monkeypatch.setattr(
        wiring, "FallbackModelProvider", lambda *_a, **_k: router, raising=True
    )
    # raising=True is deliberate. An earlier draft used raising=False, which
    # turns a wrong attribute name into a silent no-op and lets the test pass
    # without the substitution it claims to make.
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
        yield daemon, repo, provider
    finally:
        await daemon.stop()


async def _settle(daemon: Any, run_id: str, timeout: float = 120.0) -> dict[str, Any]:
    """Wait for the run task, then return its final projection.

    A timeout propagates and fails the test. A cancelled task is a real
    terminal outcome the projection records, so only that is suppressed.
    """
    session = daemon.get_session(run_id)
    if session is not None and session.task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(session.task), timeout=timeout)
    envelope = await daemon.get_run_projection(run_id=run_id)
    return dict(envelope["projection"])


async def _start(daemon: Any, repo: Any, directive: str, **kwargs: Any) -> str:
    started = await daemon.start_run(
        repo=str(repo.root),
        target=repo.target,
        directive=directive,
        mode="legacy",
        apply=False,
        **kwargs,
    )
    return str(started["run_id"])


def _run_result(
    run_id: str, projection: dict[str, Any], artifact_dir: Path | None, home: Path
) -> Any:
    """Adapt a daemon projection into the shape the reporters consume."""
    from types import SimpleNamespace

    def _find(name: str) -> Path | None:
        if artifact_dir is None:
            return None
        for candidate in artifact_dir.rglob(name):
            if candidate.is_file():
                return candidate
        return None

    status = str(projection.get("status", "failed"))
    mapped = {"completed": "success", "failed": "failure"}.get(status, "stopped")
    audit = home / "runs" / run_id / "audit.jsonl"
    return SimpleNamespace(
        run_id=run_id,
        status=mapped,
        started_at=None,
        finished_at=None,
        artifact_dir=artifact_dir,
        diff_path=_find("diff.patch"),
        blast_radius_path=_find("blast_radius.json"),
        verification_path=_find("verification.json"),
        audit_path=audit if audit.is_file() else None,
        error=json.dumps(projection["error"]) if projection.get("error") else None,
    )


@pytest.mark.asyncio
async def test_run_reaches_terminal_state_with_one_row(pipeline) -> None:
    daemon, repo, _provider = pipeline
    run_id = await _start(daemon, repo, "Add a return annotation.", verify=True)
    projection = await _settle(daemon, run_id)
    assert projection["status"] in _TERMINAL, projection["status"]
    rows = daemon._store.query("SELECT run_id, status FROM runs")
    assert len(rows) == 1, [dict(r) for r in rows]
    assert str(rows[0]["status"]) in _RUNS_VOCABULARY, dict(rows[0])


@pytest.mark.asyncio
async def test_slot_list_matches_the_graph_exactly(pipeline) -> None:
    """Catches graph drift: a renamed, added, or dropped slot fails here."""
    from codeguardian.core.orchestrator.phase_graphs import LEGACY_GRAPH

    daemon, repo, _provider = pipeline
    run_id = await _start(daemon, repo, "Map the chain.", verify=False)
    projection = await _settle(daemon, run_id)
    assert [slot["name"] for slot in projection["slots"]] == [
        slot.name for slot in LEGACY_GRAPH.slots
    ]
    for slot in projection["slots"]:
        assert slot["status"] in _SLOT_VOCABULARY, slot


@pytest.mark.asyncio
async def test_audit_chain_seals_and_verifies(pipeline) -> None:
    daemon, repo, _provider = pipeline
    run_id = await _start(daemon, repo, "Audit slugify.", verify=True)
    await _settle(daemon, run_id)
    verified = await daemon.verify_audit(run_id=run_id)
    assert verified["valid"] is True, verified
    assert verified["entries_checked"] >= 1, verified
    assert verified["head_hash"] != "GENESIS", verified


@pytest.mark.asyncio
async def test_artifact_directory_is_recorded_and_real(pipeline) -> None:
    daemon, repo, _provider = pipeline
    run_id = await _start(daemon, repo, "Map the caller chain.", verify=False)
    await _settle(daemon, run_id)
    artifact_dir = daemon._artifact_dir_for(run_id)
    assert artifact_dir is not None, "no artifact_dir recorded on the runs row"
    assert artifact_dir.is_dir(), artifact_dir
    assert artifact_dir.name == run_id, artifact_dir


@pytest.mark.asyncio
async def test_reporters_render_from_the_real_run(pipeline) -> None:
    """The reporter layer reads what the engine wrote, not a mock."""
    from codeguardian.core.reporting import build_pr_description, build_run_summary

    daemon, repo, _provider = pipeline
    run_id = await _start(daemon, repo, "Describe the change.", verify=True)
    projection = await _settle(daemon, run_id)
    result = _run_result(
        run_id, projection, daemon._artifact_dir_for(run_id), daemon._home
    )
    summary = build_run_summary(result, directive="Describe the change.")
    assert summary.document["schema_version"] == "1.1"
    assert summary.document["run_id"] == run_id
    assert summary.document["key_findings"], "summary carried no findings"
    body = build_pr_description(result, directive="Describe the change.")
    assert "## CodeGuardian run" in body.markdown
    assert run_id in body.markdown


@pytest.mark.asyncio
async def test_concurrent_hosts_share_one_writer(pipeline) -> None:
    daemon, repo, _provider = pipeline
    params = {
        "repo": str(repo.root),
        "target": repo.target,
        "directive": "Shared idempotency key.",
        "verify": False,
        "apply": False,
    }
    key = "e2e-shared-key"
    first = await daemon.execute_idempotent(
        idempotency_key=key,
        operation="run.start",
        run_id=None,
        request_hash="e2e-fixed-hash",
        action=lambda: daemon.start_run(**params),
    )
    second = await daemon.execute_idempotent(
        idempotency_key=key,
        operation="run.start",
        run_id=None,
        request_hash="e2e-fixed-hash",
        action=lambda: daemon.start_run(**params),
    )
    assert first[0]["run_id"] == second[0]["run_id"]
    assert second[1] is True, "the second call must replay, not start"
    await _settle(daemon, first[0]["run_id"])
    rows = daemon._store.query("SELECT run_id FROM runs")
    assert len(rows) == 1, [dict(r) for r in rows]


# The success-path gate.
#
# Recipe bodies below are derived from the prompt output contracts:
#   analyst -> one JSON object, files[].path + files[].reason, no fences
#   tester  -> a full ast.parse-able file, `import pytest`, Python literals
#   writer  -> the modified function alone, first character 'd', and it must
#              DIFFER from the input (a byte-identical output is a refusal)
#
# The fake sandbox reports exit_code=0 without executing anything, so a
# "test passed" signal from it proves the walk REACHED that stage, not that
# pytest ran. sandtest/ proves the latter against a real sandbox.


_ANALYST_BODY = (
    '{"files": ['
    '{"path": "service.py", "reason": "target"},'
    '{"path": "naming.py", "reason": "direct caller passes title positionally"},'
    '{"path": "test_service.py", "reason": "characterizes slugify behavior"}'
    '], "reason": "Target plus its direct caller and characterization test."}'
)

_TESTER_BODY = """import pytest

from service import slugify


def test_slugify_lowercases_and_hyphenates():
    assert slugify("Hello World") == "hello-world"


def test_slugify_trims_surrounding_whitespace():
    assert slugify("  Padded  ") == "padded"


def test_slugify_empty_string_returns_empty():
    assert slugify("") == ""
"""

_WRITER_BODY = '''def slugify(text: str) -> str:
    """Return a lowercase, hyphen-separated slug for ``text``."""
    cleaned = normalize(text)
    return cleaned.lower().replace(" ", "-")
'''

_CHAIN_RECIPES = {
    "analyst": _ANALYST_BODY,
    "tester": _TESTER_BODY,
    "writer": _WRITER_BODY,
}


def test_recipe_bodies_satisfy_their_output_contracts() -> None:
    """The recipes themselves are checked before any pipeline runs.

    A malformed recipe would surface as an agent refusal deep inside a
    run, which is a far worse diagnostic than a failure here.
    """
    import ast
    import json

    spec = json.loads(_ANALYST_BODY)
    assert spec["files"], "analyst recipe declares no files"
    for entry in spec["files"]:
        assert entry["path"] and entry["reason"], entry
    assert not _ANALYST_BODY.lstrip().startswith("```")

    ast.parse(_TESTER_BODY)
    assert "import pytest" in _TESTER_BODY
    assert not _TESTER_BODY.startswith("REFUSED:")

    ast.parse(_WRITER_BODY)
    assert _WRITER_BODY.startswith("def "), "writer output must begin with def"
    assert ": str" in _WRITER_BODY and "-> str" in _WRITER_BODY
    assert not _WRITER_BODY.startswith("REFUSED:")


def test_recipe_discriminates_roles_by_prompt() -> None:
    """FIX-3a: the mechanism the earlier draft never exercised."""
    from tests.fixtures.models import role_from_prompt

    assert role_from_prompt("# Analyst Role\nYou decide...") == "analyst"
    assert role_from_prompt("# Tester Role\n...") == "tester"
    assert role_from_prompt("# Writer Role\n...") == "writer"
    assert role_from_prompt("an unrecognised prompt") == ""


@pytest.mark.asyncio
async def test_recipes_reach_the_named_roles(tmp_path) -> None:
    """The router delivers each body to the role that asked for it."""
    from codeguardian.interfaces.model import ModelOptions

    from tests.fixtures.models import routing_router

    router, provider = routing_router(responses=_CHAIN_RECIPES)
    for role, header in (
        ("analyst", "# Analyst Role"),
        ("tester", "# Tester Role"),
        ("writer", "# Writer Role"),
    ):
        response = await router.complete(
            f"{header}\nTarget: service.py:slugify", role, ModelOptions()
        )
        assert response.text == _CHAIN_RECIPES[role], (role, response.text[:60])
    assert provider.roles_called() == ("analyst", "tester", "writer")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "G-35: the analyst slot cannot read prompts/_base/v1.0.0.md under "
        "build_default_daemon — the active plugin scope reports 'open outside "
        "sandbox' and no filesystem permission, so the model is never called "
        "(roles_called == ()). The recipe mechanism is proven by the three "
        "tests above; the success-path diff needs the prompt-read permission "
        "scope in cli/wiring.py resolved. Strict so a fix flips this to XPASS."
    ),
)
@pytest.mark.asyncio
async def test_writer_candidate_produces_a_diff_artifact(tmp_path, monkeypatch) -> None:
    """§21's gate: the pipeline produces a real, non-empty diff.

    This assertion is unconditional. If the walk stops before a diff is
    written, the test fails and its message names every slot's status, so
    the failure points at the stage that stopped rather than saying
    "no diff".
    """
    from codeguardian.cli import wiring
    from codeguardian.cli.daemon import DaemonConfig, build_default_daemon

    from tests.fixtures.models import routing_router
    from tests.fixtures.repositories import build_repo, spec_by_name
    from tests.fixtures.sandboxes import fake_sandbox_scope

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(home))
    monkeypatch.setenv("GROQ_API_KEY", "e2e-fixture-key-never-sent")

    repo = build_repo(spec_by_name("chain"), tmp_path)
    original = repo.read("service.py")
    router, provider = routing_router(responses=_CHAIN_RECIPES)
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
        started = await daemon.start_run(
            repo=str(repo.root),
            target=repo.target,
            directive="Add type hints to slugify.",
            mode="legacy",
            verify=True,
            apply=False,
        )
        run_id = started["run_id"]
        projection = await _settle(daemon, run_id)
        walk = {s["name"]: s["status"] for s in projection["slots"]}

        assert walk.get("writer") == "completed", (
            f"writer did not complete: {walk}; "
            f"run error={projection.get('error')}; "
            f"roles called={provider.roles_called()}"
        )
        assert "analyst" in provider.roles_called(), provider.roles_called()
        assert "writer" in provider.roles_called(), provider.roles_called()

        artifact_dir = daemon._artifact_dir_for(run_id)
        assert artifact_dir is not None, f"no artifact dir: {walk}"
        candidates = [
            p
            for p in artifact_dir.rglob("*")
            if p.is_file() and p.suffix in {".patch", ".diff"}
        ]
        assert candidates, (
            f"no diff artifact was written; walk={walk}; "
            f"files={sorted(p.name for p in artifact_dir.rglob('*') if p.is_file())}"
        )
        diff = candidates[0].read_text(encoding="utf-8")
        assert diff.strip(), f"diff artifact is empty: {candidates[0]}"
        assert "slugify" in diff, diff[:400]
        assert repo.read("service.py") == original, (
            "apply=False must leave the workspace untouched"
        )
    finally:
        await daemon.stop()
