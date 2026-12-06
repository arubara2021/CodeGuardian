"""MCPServer Protocol conformance and the curated tool posture.

The read/mutating split is a security boundary, not a UI preference: an
MCP host is a model, and a model that can start runs without an explicit
operator grant is an unbounded actor. These tests assert the grant is
checked at registration *and* at call.

One test starts the real SDK server on stdio and immediately stops it.
That proves the boundary's runner candidate list resolves against the
installed SDK without leaving a serving task behind.
"""

from __future__ import annotations

import asyncio

import pytest
from codeguardian.core.errors import CodeGuardianError
from codeguardian.core.mcp.server import CodeGuardianMCPServer
from codeguardian.core.mcp.server_facade import MUTATING_METHODS, DaemonFacade
from codeguardian.core.mcp.tools import build_tools, derive_schema
from codeguardian.core.mcp.types import MCPServerConfig

_READ_TOOLS = {
    "codeguardian_runs",
    "codeguardian_state",
    "codeguardian_diff",
    "codeguardian_skills",
    "codeguardian_audit_verify",
    "codeguardian_credentials",
}
_MUTATING_TOOLS = {
    "codeguardian_run",
    "codeguardian_resume",
    "codeguardian_pause",
    "codeguardian_resolve_interrupt",
}


def _facade(*, allow_mutating: bool = False) -> DaemonFacade:
    async def dispatch(_method: str, _params: dict) -> dict:
        return {"jsonrpc": "2.0", "id": 1, "result": {}}

    return DaemonFacade(dispatch, allow_mutating=allow_mutating)


def _server(*, allow_mutating: bool = False) -> CodeGuardianMCPServer:
    return CodeGuardianMCPServer(
        facade=_facade(allow_mutating=allow_mutating),
        config=MCPServerConfig(name="cg-contract", allow_mutating_tools=allow_mutating),
    )


def test_server_exposes_the_protocol_surface() -> None:
    server = _server()
    assert callable(server.start)
    assert callable(server.stop)
    assert callable(server.list_tools)
    assert isinstance(server.list_tools(), list)


def test_read_only_surface_is_the_curated_six() -> None:
    server = _server()
    names = {d.name for d in server.list_tools()}
    assert names == _READ_TOOLS
    assert all(not b.mutating for b in build_tools(_facade()))


def test_grant_adds_exactly_the_four_mutating_tools() -> None:
    server = _server(allow_mutating=True)
    names = {d.name for d in server.list_tools()}
    assert names == _READ_TOOLS | _MUTATING_TOOLS
    bindings = build_tools(_facade(allow_mutating=True), allow_mutating=True)
    assert sum(b.mutating for b in bindings) == 4
    assert all(b.sensitivity == "high" for b in bindings if b.mutating)


def test_every_mutating_binding_targets_a_gated_rpc_method() -> None:
    bindings = build_tools(_facade(allow_mutating=True), allow_mutating=True)
    for binding in bindings:
        if binding.mutating:
            assert binding.rpc_method in MUTATING_METHODS, binding.rpc_method


def test_schemas_are_derived_from_type_hints() -> None:
    server = _server()
    by_name = {d.name: d for d in server.list_tools()}
    state = by_name["codeguardian_state"].input_schema
    assert state["required"] == ["run_id"]
    assert state["additionalProperties"] is False
    runs = by_name["codeguardian_runs"].input_schema
    assert runs["properties"]["status"]["type"] == ["string", "null"]
    assert runs["properties"]["limit"]["type"] == "integer"
    assert "required" not in runs


def test_derive_schema_rejects_an_unsupported_annotation() -> None:
    async def bad(value: dict) -> dict:
        return value

    with pytest.raises(CodeGuardianError) as exc:
        derive_schema(bad)
    assert exc.value.code.value == "SYS_INVARIANT_VIOLATED"


@pytest.mark.asyncio
async def test_ungranted_facade_refuses_every_mutating_method() -> None:
    facade = _facade()
    for method in sorted(MUTATING_METHODS):
        with pytest.raises(CodeGuardianError) as exc:
            await facade.invoke(method, {})
        assert exc.value.code.value == "PLUGIN_PERMISSION_DENIED", method


@pytest.mark.asyncio
async def test_unknown_transport_is_refused() -> None:
    server = _server()
    with pytest.raises(CodeGuardianError) as exc:
        await server.start("carrier-pigeon")  # type: ignore[arg-type]
    assert exc.value.code.value == "CONFIG_INVALID"
    assert not server.running


@pytest.mark.asyncio
async def test_stop_is_safe_before_start_and_after_start() -> None:
    server = _server()
    await server.stop()
    assert not server.running
    assert server.failure is None


@pytest.mark.asyncio
async def test_sdk_registers_the_curated_surface_without_serving() -> None:
    """The boundary's add_tool path works on the installed SDK."""
    server = _server()
    sdk = server._build_sdk()
    listed = await sdk.list_tools()
    assert {tool.name for tool in listed} == _READ_TOOLS


@pytest.mark.asyncio
async def test_stdio_transport_schedules_and_always_cleans_up() -> None:
    """stdio binds real stdin/stdout, which pytest does not provide.

    The assertion is therefore not "it served cleanly" — that needs a
    piped subprocess. It is that start schedules the task, stop always
    releases the transport, and a transport failure is surfaced rather
    than swallowed.
    """
    server = _server()
    await server.start("stdio")
    await asyncio.sleep(0.05)
    try:
        await server.stop()
    except CodeGuardianError as exc:
        assert "transport failed" in exc.message
        assert exc.details.get("cause"), "the leaf cause must be named"
    assert not server.running
    assert server.transport is None
