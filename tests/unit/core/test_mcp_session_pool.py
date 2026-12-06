"""Session lifecycle, backoff, and the SDK import boundary.

The regression these tests lock shut is spawn-per-call: a new client
session for every tool invocation means a subprocess per call for a stdio
server. The pool's contract is one reused session per server, and the
first test asserts the transport opened exactly once across many calls.

A fake session factory stands in for the SDK transport, so no test opens
a socket, spawns a process, or imports the MCP SDK.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from codeguardian.core.errors import CodeGuardianError
from codeguardian.core.mcp.session_pool import SessionPool
from codeguardian.core.mcp.types import ServerConfig


class _FakeSession:
    """Minimal stand-in for an initialized MCP client session."""

    def __init__(self, server: str) -> None:
        self.server = server
        self.calls = 0

    async def ping(self) -> str:
        self.calls += 1
        return "ok"


def _factory(opened: list[str], closed: list[str]):
    @asynccontextmanager
    async def make(config: ServerConfig):
        opened.append(config.name)
        try:
            yield _FakeSession(config.name)
        finally:
            closed.append(config.name)

    return make


def _server(name: str, *, enabled: bool = True) -> ServerConfig:
    return ServerConfig(name=name, command="npx", enabled=enabled)


@pytest.mark.asyncio
async def test_one_session_per_server_across_many_calls() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(session_factory=_factory(opened, closed)) as pool:
        for _ in range(8):
            async with pool.acquire(_server("fs")) as session:
                assert await session.ping() == "ok"
    assert opened == ["fs"], f"spawn-per-call regression: {opened}"
    assert closed == ["fs"]


@pytest.mark.asyncio
async def test_each_server_gets_its_own_session() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(session_factory=_factory(opened, closed)) as pool:
        async with pool.acquire(_server("fs")):
            pass
        async with pool.acquire(_server("other")):
            pass
    assert opened == ["fs", "other"]
    assert sorted(closed) == ["fs", "other"]


@pytest.mark.asyncio
async def test_failure_evicts_the_session_and_arms_backoff() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(session_factory=_factory(opened, closed)) as pool:
        with pytest.raises(RuntimeError, match="wire died"):
            async with pool.acquire(_server("fs")):
                raise RuntimeError("wire died")
        assert closed == ["fs"]
        health = pool.health("fs")
        assert health.consecutive_failures == 1
        assert health.next_attempt_in_ms > 0
        assert health.state == "backoff"


@pytest.mark.asyncio
async def test_backoff_refuses_an_immediate_retry() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(session_factory=_factory(opened, closed)) as pool:
        with pytest.raises(RuntimeError):
            async with pool.acquire(_server("fs")):
                raise RuntimeError("boom")
        with pytest.raises(CodeGuardianError, match="backing off"):
            async with pool.acquire(_server("fs")):
                pass
    assert opened == ["fs"], "backoff must not open a second transport"


@pytest.mark.asyncio
async def test_idle_eviction_closes_and_reopens() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(
        idle_timeout_s=0.01, session_factory=_factory(opened, closed)
    ) as pool:
        async with pool.acquire(_server("fs")):
            pass
        await asyncio.sleep(0.05)
        evicted = await pool.evict_idle()
        assert evicted == ("fs",)
        assert closed == ["fs"]
        async with pool.acquire(_server("fs")):
            pass
    assert opened == ["fs", "fs"]


@pytest.mark.asyncio
async def test_in_use_session_is_not_evicted() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(
        idle_timeout_s=0.01, session_factory=_factory(opened, closed)
    ) as pool:
        async with pool.acquire(_server("fs")):
            await asyncio.sleep(0.05)
            assert await pool.evict_idle() == ()
        assert closed == []


@pytest.mark.asyncio
async def test_close_closes_every_open_session() -> None:
    opened: list[str] = []
    closed: list[str] = []
    pool = SessionPool(session_factory=_factory(opened, closed))
    for name in ("a", "b", "c"):
        async with pool.acquire(_server(name)):
            pass
    await pool.close()
    assert sorted(closed) == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_closed_pool_refuses_further_use() -> None:
    pool = SessionPool(session_factory=_factory([], []))
    await pool.close()
    with pytest.raises(CodeGuardianError, match="SessionPool is closed"):
        async with pool.acquire(_server("fs")):
            pass


@pytest.mark.asyncio
async def test_full_pool_evicts_the_least_recently_used() -> None:
    opened: list[str] = []
    closed: list[str] = []
    async with SessionPool(
        max_sessions=1, session_factory=_factory(opened, closed)
    ) as pool:
        async with pool.acquire(_server("a")):
            pass
        async with pool.acquire(_server("b")):
            pass
    assert opened == ["a", "b"]
    assert closed == ["a", "b"]


@pytest.mark.asyncio
async def test_full_pool_with_every_session_in_use_is_refused() -> None:
    async with SessionPool(max_sessions=1, session_factory=_factory([], [])) as pool:
        async with pool.acquire(_server("a")):
            with pytest.raises(CodeGuardianError, match="are in use"):
                async with pool.acquire(_server("b")):
                    pass
        assert pool.health("a").state == "live"


@pytest.mark.asyncio
async def test_disabled_server_is_refused_before_any_transport() -> None:
    opened: list[str] = []
    async with SessionPool(session_factory=_factory(opened, [])) as pool:
        with pytest.raises(CodeGuardianError, match="is disabled"):
            async with pool.acquire(_server("fs", enabled=False)):
                pass
    assert opened == []


@pytest.mark.asyncio
async def test_repeated_failure_marks_the_server_degraded() -> None:
    async with SessionPool(session_factory=_factory([], [])) as pool:
        for delay in (0.0, 0.35, 0.6):
            if delay:
                await asyncio.sleep(delay)
            with pytest.raises(RuntimeError):
                async with pool.acquire(_server("fs")):
                    raise RuntimeError("still down")
        health = pool.health("fs")
        assert health.consecutive_failures == 3
        assert health.state == "degraded"
        assert health.last_error


@pytest.mark.asyncio
async def test_pool_refuses_a_different_event_loop() -> None:
    """An SDK session owns cancel scopes; cross-loop reuse corrupts it."""
    async with SessionPool(session_factory=_factory([], [])) as pool:
        async with pool.acquire(_server("fs")):
            pass
        # Simulate a second loop without spinning one up inside this one.
        pool._loop = object()
        with pytest.raises(CodeGuardianError, match="different event loop"):
            async with pool.acquire(_server("fs")):
                pass


def test_sdk_import_is_confined_to_the_boundary_module() -> None:
    """Exactly one module may reach the MCP SDK, directly or dynamically."""
    root = Path(__file__).resolve().parents[3] / "python" / "codeguardian"
    assert root.is_dir(), f"package root not found: {root}"
    direct = re.compile(
        r"^\s*(?:import\s+mcp(?:[\s.]|$)|from\s+mcp[\s.])", re.MULTILINE
    )
    dynamic = re.compile(r"""import_module\(\s*["']mcp["'.]""")

    boundary = root / "core" / "mcp" / "boundary.py"
    assert boundary.is_file(), f"boundary module missing: {boundary}"
    boundary_text = boundary.read_text(encoding="utf-8")
    assert dynamic.search(boundary_text) or direct.search(boundary_text), (
        "boundary.py must be the SDK entry point; the scan would be vacuous"
    )

    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path == boundary:
            continue
        text = path.read_text(encoding="utf-8")
        if direct.search(text) or dynamic.search(text):
            offenders.append(str(path.relative_to(root)))
    assert not offenders, f"SDK reached outside boundary.py: {offenders}"
