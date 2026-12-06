"""Configuration translation for MCP transports.

This module contains no protocol code. Framing, session negotiation,
streamable-HTTP resumability, and protocol-version selection belong to
the SDK and stay there; reimplementing them would mean chasing a moving
specification with a worse implementation.

What lives here is the operator's configuration becoming SDK parameters,
and the egress allowlist being derived rather than assumed.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.plugins.permissions import extract_hosts_from_url

from . import boundary
from .types import ServerConfig

__all__ = ["effective_allowed_hosts", "open_session", "stdio_parameters"]


def effective_allowed_hosts(config: ServerConfig) -> frozenset[str]:
    """Return the hosts this server may reach.

    An explicit allowlist wins. Otherwise an HTTP server's hosts are
    derived from its URL, so reaching an unnamed host is impossible by
    default. A stdio server declares no hosts: the spawned process is a
    separate OS process and this process's audit hook does not govern it.
    That limit is recorded, not hidden.
    """
    if config.allowed_hosts:
        return frozenset(config.allowed_hosts)
    if config.transport == "http":
        return extract_hosts_from_url(config.url)
    return frozenset()


def stdio_parameters(config: ServerConfig) -> Any:
    """Build the SDK's stdio parameters from a server configuration."""
    if config.transport != "stdio":
        raise CodeGuardianError(
            ErrorCode.CONFIG_INVALID,
            f"server {config.name!r} is {config.transport!r}, not stdio",
        )
    surface = boundary.sdk_surface()
    return surface.stdio_parameters(
        command=config.command,
        args=list(config.args),
        env=dict(config.env) or None,
    )


@asynccontextmanager
async def open_session(config: ServerConfig) -> AsyncIterator[Any]:
    """Open one initialized MCP session for ``config``.

    The session and its transport are entered on one exit stack so a
    failure during initialization unwinds the transport too. Leaking a
    half-open stdio transport leaks a subprocess.
    """
    from contextlib import AsyncExitStack

    surface = boundary.sdk_surface()
    hosts = effective_allowed_hosts(config)
    if config.transport == "http" and not hosts:
        raise CodeGuardianError(
            ErrorCode.CONFIG_INVALID,
            f"server {config.name!r} has no resolvable host allowlist",
            details={"url": config.url},
        )
    stack = AsyncExitStack()
    try:
        if config.transport == "stdio":
            streams = await stack.enter_async_context(
                boundary.open_transport(stdio=stdio_parameters(config))
            )
        else:
            streams = await stack.enter_async_context(
                boundary.open_transport(url=config.url, headers=config.headers)
            )
        read, write = streams
        session = await stack.enter_async_context(surface.client_session(read, write))
        await session.initialize()
    except CodeGuardianError:
        await _close_quietly(stack)
        raise
    except Exception as exc:
        await _close_quietly(stack)
        raise boundary.translate_sdk_error(
            exc, where=f"mcp session {config.name!r}"
        ) from exc
    try:
        yield session
    finally:
        await _close_quietly(stack)


async def _close_quietly(stack: Any) -> None:
    """Unwind an exit stack without masking the failure that caused it."""
    with contextlib.suppress(Exception):
        await stack.aclose()
