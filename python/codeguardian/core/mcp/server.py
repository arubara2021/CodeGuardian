"""The outbound MCP server: CodeGuardian's capabilities as typed tools.

Implements the Phase 4 ``MCPServer`` Protocol over the official SDK. The
SDK owns framing, transport, and protocol negotiation; this module owns
which tools exist, what posture each carries, and the lifetime of the
serving task.

Every tool call goes through ``DaemonFacade``. This module never
constructs an orchestrator and never opens a store — the daemon is the
only writer, and an MCP host is one more frontend onto it.

``list_tools`` works before ``start``. Descriptors are derived from the
tool callables' type hints, so a host can inspect the surface without a
transport being bound.

A transport failure is recorded, not swallowed. ``start`` returns once
the serving task is scheduled; ``failure`` exposes any exception it
raised, and ``stop`` re-raises it so a caller cannot mistake a dead
server for a running one.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Self

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.interfaces.mcp_server import MCPTransport
from codeguardian.interfaces.tool import ToolDescriptor

from . import boundary
from .server_facade import DaemonFacade
from .tools import ToolBinding, build_tools
from .types import MCPServerConfig

__all__ = ["CodeGuardianMCPServer"]


class CodeGuardianMCPServer:
    """Serve the curated CodeGuardian tool set over stdio or streamable HTTP.

    Args:
        facade: The one RPC path to the daemon.
        config: Server identity, bind address, and the mutating grant.
        bindings: Optional pre-built tool set, for tests.
    """

    def __init__(
        self,
        *,
        facade: DaemonFacade,
        config: MCPServerConfig | None = None,
        bindings: tuple[ToolBinding, ...] | None = None,
    ) -> None:
        self._facade = facade
        self._config = config or MCPServerConfig()
        self._bindings = (
            bindings
            if bindings is not None
            else build_tools(facade, allow_mutating=self._config.allow_mutating_tools)
        )
        self._sdk: Any | None = None
        self._task: asyncio.Task[None] | None = None
        self._failure: BaseException | None = None
        self._transport: MCPTransport | None = None

    @property
    def config(self) -> MCPServerConfig:
        """Return the server configuration."""
        return self._config

    @property
    def running(self) -> bool:
        """Return whether the serving task is alive."""
        return self._task is not None and not self._task.done()

    @property
    def failure(self) -> BaseException | None:
        """Return the exception the serving task raised, if any."""
        return self._failure

    @property
    def transport(self) -> MCPTransport | None:
        """Return the transport the server was started on."""
        return self._transport

    def list_tools(self) -> list[ToolDescriptor]:
        """Return the descriptors this server exposes, sorted by name."""
        return [binding.descriptor for binding in self._bindings]

    def tool_names(self) -> tuple[str, ...]:
        """Return the exposed tool names in registration order."""
        return tuple(binding.name for binding in self._bindings)

    def _build_sdk(self) -> Any:
        """Construct the SDK server and register every curated tool."""
        surface = boundary.sdk_surface()
        server = surface.server_class(self._config.name)
        for binding in self._bindings:
            boundary.register_tool(
                server,
                binding.handler,
                name=binding.name,
                description=binding.descriptor.description,
            )
        return server

    async def start(self, transport: MCPTransport) -> None:
        """Bind ``transport`` and begin serving in a background task.

        Idempotent: a second call while running is a no-op. A previously
        recorded failure is cleared so a restart is a genuine retry.

        Raises:
            CodeGuardianError: ``CONFIG_INVALID`` for an unknown transport.
        """
        if transport not in ("stdio", "http"):
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID,
                f"unknown MCP transport {transport!r}; expected 'stdio' or 'http'",
            )
        if self.running:
            return
        self._failure = None
        self._sdk = self._build_sdk()
        self._transport = transport
        self._task = asyncio.create_task(
            boundary.run_server(
                self._sdk,
                transport,
                host=self._config.host,
                port=self._config.port,
            ),
            name=f"mcp-server-{transport}",
        )
        self._task.add_done_callback(self._record_outcome)

    def _record_outcome(self, task: asyncio.Task[None]) -> None:
        """Record a transport failure so ``stop`` can surface it."""
        if task.cancelled():
            return
        with contextlib.suppress(asyncio.CancelledError):
            exception = task.exception()
            if exception is not None:
                self._failure = exception

    async def stop(self) -> None:
        """Cancel the serving task and release the transport.

        Raises:
            CodeGuardianError: ``SYS_INTERNAL`` wrapping a recorded
                transport failure, so a caller cannot read a silent stop
                as a clean shutdown.
        """
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            # A cancelled stdio/HTTP transport unwinds through an anyio
            # TaskGroup, which surfaces the reader's OSError as a
            # BaseExceptionGroup rather than a bare CancelledError. That is
            # expected shutdown noise, not a failure. A genuine transport
            # failure is recorded separately by _record_outcome and raised
            # below, so suppressing the cancelled task's exception here does
            # not hide a real fault.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._sdk = None
        self._transport = None
        failure = self._failure
        self._failure = None
        if failure is not None:
            # anyio wraps transport faults in an ExceptionGroup whose own
            # message is "unhandled errors in a TaskGroup". Unwrap to the
            # leaf so the operator sees the cause, not the wrapper.
            cause: BaseException = failure
            while isinstance(cause, BaseExceptionGroup) and cause.exceptions:
                cause = cause.exceptions[0]
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"MCP server transport failed: {type(cause).__name__}: {cause}",
                details={
                    "exception": type(failure).__name__,
                    "cause": type(cause).__name__,
                },
            )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        with contextlib.suppress(CodeGuardianError):
            await self.stop()
