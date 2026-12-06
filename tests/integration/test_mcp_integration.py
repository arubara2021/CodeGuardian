"""An MCP host drives a run through the one daemon execution path.

BUILD_ORDER §20's gate is "a third-party MCP client calls CodeGuardian's
refactor tool and receives a valid response". Here the host is the
``DaemonFacade`` an MCP tool handler uses, wired to the real
``RpcRouter`` and a real ``DaemonServer``. Nothing is stubbed above the
RPC boundary.

The run executor is replaced with a deterministic publisher so the test
needs no model key and no orchestrator. Everything the assertions check
— the runs row, the hash-chained audit log, idempotent replay, interrupt
resolution — is produced by the daemon's own code.

Two limits are recorded rather than hidden. A full ``cg resume`` of an
MCP-raised interrupt needs the orchestrator, which this test does not
wire; the assertion is that the resolution is recorded on the daemon's
own interrupt manager and is queryable, which is what a resume reads.
And the MCP server's HTTP host/port are not forwarded to the SDK on the
v2 constructor path, so an HTTP bind uses the SDK default.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from codeguardian.cli.daemon import DaemonConfig, DaemonServer
from codeguardian.cli.rpc import RpcRequest, RpcRouter
from codeguardian.core.errors import CodeGuardianError
from codeguardian.core.mcp.interrupt_bridge import detect_interrupt
from codeguardian.core.mcp.server_facade import DaemonFacade
from codeguardian.core.orchestrator.interrupts import (
    create_clarification_interrupt,
)
from codeguardian.core.storage.migration_runner import MigrationRunner
from codeguardian.core.storage.sqlite_store import SQLiteStore


async def _fake_executor(*, session, daemon) -> None:
    """Publish a terminal projection through the daemon's own path."""
    slots = tuple(
        replace(slot, status="completed", attempt=1)
        for slot in session.projection.slots
    )
    await daemon.publish_projection_update(
        replace(
            session.projection,
            seq=session.projection.seq + 1,
            status="completed",
            active_slot=None,
            slots=slots,
        )
    )
    daemon._update_run_row_status(session.run_id, "completed")
    daemon._append_run_audit(
        run_id=session.run_id,
        event_type="run_completed",
        payload={"status": "completed"},
    )


@pytest.fixture
async def daemon(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(home))
    store = SQLiteStore(tmp_path / "cg.db")
    store.open()
    MigrationRunner(store).run()
    server = DaemonServer(
        DaemonConfig(
            port=0,
            db_path=tmp_path / "cg.db",
            lockfile_path=home / "daemon.json",
        ),
        store=store,
        run_executor=_fake_executor,
    )
    await server.start()
    try:
        yield server
    finally:
        await server.stop()
        store.close()


def _facade(daemon, *, allow_mutating: bool = True) -> DaemonFacade:
    router = RpcRouter()

    async def dispatch(method: str, params: dict) -> dict:
        response = await router.dispatch(
            RpcRequest(method=method, params=params, id=1),
            runtime=daemon,
            client_id="mcp-host",
        )
        return response.to_dict() if response is not None else {}

    return DaemonFacade(dispatch, allow_mutating=allow_mutating, client_id="mcp-host")


async def _settled(daemon, run_id: str) -> None:
    session = daemon.get_session(run_id)
    assert session is not None
    if session.task is not None:
        await asyncio.wait_for(session.task, timeout=10.0)


@pytest.mark.asyncio
async def test_mcp_host_starts_a_run_through_the_router(daemon, tmp_path) -> None:
    facade = _facade(daemon)
    result = await facade.invoke(
        "run.start",
        {"repo": str(tmp_path), "target": "a.py", "directive": "add a hint"},
    )
    run_id = result["run_id"]
    assert run_id.startswith("run-")
    await _settled(daemon, run_id)
    projection = await facade.invoke("run.projection", {"run_id": run_id})
    assert projection["projection"]["status"] == "completed"


@pytest.mark.asyncio
async def test_exactly_one_runs_row_and_one_verified_audit_chain(
    daemon, tmp_path
) -> None:
    facade = _facade(daemon)
    result = await facade.invoke(
        "run.start",
        {"repo": str(tmp_path), "target": "a.py", "directive": "one run"},
    )
    run_id = result["run_id"]
    await _settled(daemon, run_id)

    rows = daemon._store.query("SELECT run_id FROM runs")
    assert len(rows) == 1, [dict(r) for r in rows]

    verified = await facade.invoke("audit.verify", {"run_id": run_id})
    assert verified["valid"] is True
    assert verified["entries_checked"] >= 1

    logs = list((tmp_path / "home" / "runs").glob("*/audit.jsonl"))
    assert len(logs) == 1, logs


@pytest.mark.asyncio
async def test_concurrent_hosts_cannot_create_a_second_writer(daemon, tmp_path) -> None:
    """Two hosts sharing one idempotency key produce one run, not two."""
    first = _facade(daemon)
    second = _facade(daemon)
    params = {
        "repo": str(tmp_path),
        "target": "a.py",
        "directive": "shared key",
        "idempotency_key": "mcp-shared-key-1",
    }
    a, b = await asyncio.gather(
        first.invoke("run.start", dict(params)),
        second.invoke("run.start", dict(params)),
    )
    assert a["run_id"] == b["run_id"]
    await _settled(daemon, a["run_id"])
    rows = daemon._store.query("SELECT run_id FROM runs")
    assert len(rows) == 1, [dict(r) for r in rows]


@pytest.mark.asyncio
async def test_read_only_host_cannot_start_a_run(daemon, tmp_path) -> None:
    facade = _facade(daemon, allow_mutating=False)
    with pytest.raises(CodeGuardianError) as exc:
        await facade.invoke(
            "run.start",
            {"repo": str(tmp_path), "target": "a.py", "directive": "no grant"},
        )
    assert exc.value.code.value == "PLUGIN_PERMISSION_DENIED"
    assert daemon._store.query("SELECT run_id FROM runs") == []


@pytest.mark.asyncio
async def test_mcp_raised_interrupt_is_resolvable_and_recorded(daemon) -> None:
    facade = _facade(daemon)
    started = await facade.invoke(
        "run.start",
        {"repo": ".", "target": "a.py", "directive": "needs clarification"},
    )
    run_id = started["run_id"]
    session = daemon.get_session(run_id)
    assert session is not None
    if session.task is not None:
        session.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session.task

    interrupt = create_clarification_interrupt(
        run_id=run_id,
        slot="analyst",
        question="Which module should change?",
        rationale="The analyst requires operator clarification.",
        context={"options": ["clarify", "abort"], "default": "abort"},
    )
    # RunInterruptBridge registers on the session's manager before it
    # publishes; publish alone leaves the daemon unable to resolve.
    session.interrupt_manager.raise_interrupt(interrupt)
    await daemon.publish_pending_interrupt(run_id, interrupt)

    projection = (await facade.invoke("run.projection", {"run_id": run_id}))[
        "projection"
    ]
    notice = detect_interrupt(projection)
    assert notice is not None
    assert notice.interrupt_id == interrupt.interrupt_id
    assert notice.options == ("clarify", "abort")
    assert notice.to_dict()["resolve_with"]["tool"] == (
        "codeguardian_resolve_interrupt"
    )

    resolved = await facade.invoke(
        "interrupt.resolve",
        {
            "run_id": run_id,
            "interrupt_id": interrupt.interrupt_id,
            "decision": "clarify",
            "payload": {"answer": "the parser module"},
            "decided_by": "mcp_host",
        },
    )
    assert resolved["status"] == "resolved"
    assert resolved["interrupt_id"] == interrupt.interrupt_id


@pytest.mark.asyncio
async def test_unadmitted_mcp_tool_never_reaches_the_daemon(daemon) -> None:
    """The client-side catalog gate holds even with a live daemon."""
    from codeguardian.core.mcp.catalog import ToolCatalog
    from codeguardian.core.mcp.client import MCPClientImpl
    from codeguardian.core.mcp.types import ServerConfig

    client = MCPClientImpl(
        servers={"fs": ServerConfig(name="fs", command="fake")},
        catalog=ToolCatalog(daemon._store),
    )
    try:
        with pytest.raises(CodeGuardianError) as exc:
            await client.call_tool("fs", "read_file", {})
        assert exc.value.code.value == "PLUGIN_PERMISSION_DENIED"
    finally:
        await client.close()
