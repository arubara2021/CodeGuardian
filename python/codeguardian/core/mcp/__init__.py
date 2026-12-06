"""MCP interoperability: outbound tool client and inbound capability server.

The package root imports value types only. It deliberately does not
re-export the client, the pool, or the boundary, because importing any of
those pulls the MCP SDK into the process. A daemon that never touches MCP
should not pay that import cost, and a test of the identity rules should
not need the SDK installed.

Callers import the submodule they need::

    from codeguardian.core.mcp.session_pool import SessionPool
    from codeguardian.core.mcp.types import ServerConfig

Unlike ``core.providers``, this package does not auto-discover its
modules. Auto-discovery would defeat the laziness above by importing
every submodule, including the one that imports the SDK.
"""

from __future__ import annotations

from .types import (
    CatalogEntry,
    MCPServerConfig,
    ServerConfig,
    SessionHealth,
    SessionState,
    ToolCallOutcome,
    ToolIdentity,
    TransportKind,
    description_digest,
)

__all__ = [
    "CatalogEntry",
    "MCPServerConfig",
    "ServerConfig",
    "SessionHealth",
    "SessionState",
    "ToolCallOutcome",
    "ToolIdentity",
    "TransportKind",
    "description_digest",
]
