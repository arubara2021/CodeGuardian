"""The outbound MCP client: pool, catalog, egress, and quarantine composed.

Implements the Phase 4 ``MCPClient`` Protocol. The composition order is
the security argument:

    pool -> catalog -> egress -> SDK call -> quarantine -> outcome

A session is reused, never spawned per call. A tool is callable only if
the catalog holds an admitted pin for its ``server:tool`` identity. The
call runs inside a host-allowlisted scope whose authority is the lattice
meet of the caller's authority and the server's declaration. The result
is bounded and scanned before any caller may read it.

Two failure classes are kept distinct. A transport, permission, or
configuration failure raises a typed ``CodeGuardianError`` — the call did
not happen. A tool-reported error or a quarantined payload returns
``is_error=True`` — the call happened and its outcome is untrustworthy.
Collapsing those would let a caller retry a poisoned result as if it were
a network blip.

``call_tool`` satisfies the Protocol's two-field ``ToolResult``.
``call_tool_detailed`` returns the full ``ToolCallOutcome`` with the
provenance pin and scan verdict, which is what an audit consumer needs.

Two limits are recorded rather than hidden. The session pool binds to
one event loop, so this client is not usable from the orchestrator's
worker thread without a bridge. And a call uses the approval pinned at
admission time; ``reverify_after_s`` optionally re-lists before calling
when that pin is stale, at the cost of one extra round-trip.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Self

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.plugins.permissions import PluginPermissions
from codeguardian.interfaces.mcp_client import ToolResult
from codeguardian.interfaces.tool import ToolDescriptor

from . import boundary
from .catalog import AdmissionOutcome, ToolCatalog, ToolObservation
from .egress import mcp_dispatch, permissions_from_mapping
from .quarantine import QuarantinePolicy, screen_result
from .session_pool import SessionPool
from .transports import effective_allowed_hosts
from .types import ServerConfig, ToolCallOutcome, ToolIdentity

__all__ = ["OPERATOR_PERMISSIONS", "MCPClientImpl", "servers_from_config"]

OPERATOR_PERMISSIONS = PluginPermissions(
    filesystem="read_only",
    network=True,
    process_spawn=False,
    env_read=(),
)
"""Authority for an operator-initiated tool call.

Reads and network, no workspace writes, no spawns. A run-scoped caller
passes its own attenuated set instead, which can only narrow this one.
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _age_seconds(stamp: str) -> float:
    """Return the age of an ISO timestamp, or infinity when unparseable."""
    try:
        parsed = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return float("inf")
    return max(0.0, (datetime.now(UTC) - parsed).total_seconds())


def servers_from_config(mcp: Any) -> dict[str, ServerConfig]:
    """Translate the validated ``[mcp]`` config into transport configs.

    The transport is inferred from the declared shape, which the config
    validator already constrains to exactly one of command or url. No
    new required config field is introduced.
    """
    result: dict[str, ServerConfig] = {}
    for entry in getattr(mcp, "servers", ()) or ():
        transport = "stdio" if entry.command else "http"
        result[entry.name] = ServerConfig(
            name=entry.name,
            transport=transport,
            command=entry.command,
            args=tuple(entry.args),
            url=entry.url,
            allowed_hosts=frozenset(entry.allowed_hosts),
            enabled=bool(entry.enabled),
            declared_permissions={
                "filesystem": entry.filesystem,
                "network": bool(entry.network),
                "process_spawn": bool(entry.process_spawn),
                "env_read": list(entry.env_read),
            },
            connect_timeout_s=float(mcp.connect_timeout_s),
            call_timeout_s=float(mcp.call_timeout_s),
        )
    return result


@dataclass(frozen=True, slots=True)
class ClientPolicy:
    """Client-side bounds that are not transport configuration."""

    quarantine: QuarantinePolicy = field(default_factory=QuarantinePolicy)
    reverify_after_s: float = 0.0

    def __post_init__(self) -> None:
        if self.reverify_after_s < 0:
            raise ValueError("reverify_after_s must be non-negative")


class MCPClientImpl:
    """Concrete ``MCPClient`` over the bounded session pool and catalog.

    Args:
        servers: Configured servers keyed by name.
        catalog: The admitted-tool catalog, backed by the daemon's store.
        pool: Session pool. Constructed when omitted.
        agent_permissions: The caller's authority. Defaults to the
            operator set; a run-scoped caller passes its attenuated set.
        policy: Quarantine bounds and the optional re-verification window.
        audit_writer: Optional audit sink receiving one entry per dispatch.
        run_id: Run identifier recorded on audit entries.
    """

    def __init__(
        self,
        *,
        servers: Mapping[str, ServerConfig],
        catalog: ToolCatalog,
        pool: SessionPool | None = None,
        agent_permissions: PluginPermissions | None = None,
        policy: ClientPolicy | None = None,
        audit_writer: Any | None = None,
        run_id: str | None = None,
    ) -> None:
        self._servers = dict(servers)
        self._catalog = catalog
        self._pool = pool or SessionPool()
        self._agent = agent_permissions or OPERATOR_PERMISSIONS
        self._policy = policy or ClientPolicy()
        self._audit_writer = audit_writer
        self._run_id = run_id

    @property
    def catalog(self) -> ToolCatalog:
        """Return the catalog this client admits into and reads from."""
        return self._catalog

    @property
    def pool(self) -> SessionPool:
        """Return the session pool backing this client."""
        return self._pool

    def list_servers(self) -> list[str]:
        """Return every configured server name in sorted order."""
        return sorted(self._servers)

    def _config(self, server_name: str) -> ServerConfig:
        config = self._servers.get(server_name)
        if config is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"MCP server {server_name!r} is not configured",
                details={"server": server_name, "known": self.list_servers()},
            )
        return config

    async def admit(self, server_name: str) -> tuple[AdmissionOutcome, ...]:
        """Refresh the catalog from a live server and return every decision.

        Naturally idempotent: identical tool content produces identical
        hashes and identical admission decisions, so no idempotency key
        is required or honoured.
        """
        config = self._config(server_name)
        self._catalog.register_server(
            server_name=config.name,
            transport=config.transport,
            endpoint=config.url or config.command,
            enabled=config.enabled,
            declared_permissions=dict(config.declared_permissions),
            allowed_hosts=tuple(sorted(effective_allowed_hosts(config))),
        )
        async with self._pool.acquire(config) as session:
            listed = await asyncio.wait_for(
                session.list_tools(), timeout=config.connect_timeout_s
            )
        observations: list[ToolObservation] = []
        for tool in getattr(listed, "tools", None) or []:
            name, description, input_schema, output_schema = boundary.tool_fields(tool)
            if not name:
                continue
            observations.append(
                ToolObservation(
                    identity=ToolIdentity(server_name, name),
                    description=description,
                    input_schema=input_schema,
                    output_schema=output_schema,
                )
            )
        outcomes = self._catalog.observe_many(tuple(observations))
        self._catalog.prune_server(
            server_name, tuple(item.identity.tool for item in observations)
        )
        return outcomes

    async def discover_tools(self, server_name: str) -> list[ToolDescriptor]:
        """Refresh admission and return only the admitted descriptors.

        An unadmitted tool is never offered, so a poisoned description
        cannot reach a model through discovery.
        """
        await self.admit(server_name)
        return [
            ToolDescriptor(
                name=entry.identity.qualified,
                description=entry.description,
                input_schema=dict(entry.input_schema),
                output_schema=dict(entry.output_schema),
            )
            for entry in self._catalog.list_admitted(server_name)
        ]

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        input: dict[str, object],
    ) -> ToolResult:
        """Call an admitted tool and return the Protocol's two-field result."""
        outcome = await self.call_tool_detailed(server_name, tool_name, dict(input))
        return ToolResult(content=outcome.content, is_error=outcome.is_error)

    async def call_tool_detailed(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> ToolCallOutcome:
        """Call an admitted tool and return the full evidenced outcome.

        Raises:
            CodeGuardianError: ``PLUGIN_PERMISSION_DENIED`` when the tool
                has no admitted pin, or the egress scope refuses the
                target. ``FILE_NOT_FOUND`` for an unknown server.
                Transport and timeout failures carry their own codes.
        """
        config = self._config(server_name)
        bare = tool_name.rsplit(":", 1)[-1]
        identity = ToolIdentity(server_name, bare)
        entry = self._catalog.get(identity)
        if entry is None or not entry.admitted:
            raise CodeGuardianError(
                ErrorCode.PLUGIN_PERMISSION_DENIED,
                f"tool {identity.qualified!r} has no admitted catalog pin; "
                "run admission before calling it",
                details={"tool": identity.qualified, "server": server_name},
            )
        if (
            self._policy.reverify_after_s > 0
            and _age_seconds(entry.last_seen) > self._policy.reverify_after_s
        ):
            await self.admit(server_name)
            refreshed = self._catalog.get(identity)
            if refreshed is None or not refreshed.admitted:
                raise CodeGuardianError(
                    ErrorCode.PLUGIN_PERMISSION_DENIED,
                    f"tool {identity.qualified!r} lost admission on re-verification",
                    details={"tool": identity.qualified},
                )
            entry = refreshed

        hosts = effective_allowed_hosts(config)
        server_perms = permissions_from_mapping(config.declared_permissions)
        started = asyncio.get_running_loop().time()
        with mcp_dispatch(
            server_name=server_name,
            identity=identity,
            agent_permissions=self._agent,
            server_permissions=server_perms,
            allowed_hosts=hosts,
            transport=config.transport,
            audit_writer=self._audit_writer,
            run_id=self._run_id,
        ):
            async with self._pool.acquire(config) as session:
                raw = await asyncio.wait_for(
                    session.call_tool(bare, arguments),
                    timeout=config.call_timeout_s,
                )
        elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        text, is_error, detail = boundary.normalize_result(
            identity, raw, duration_ms=elapsed_ms
        )
        if is_error:
            return ToolCallOutcome(
                identity=identity,
                content=text,
                is_error=True,
                detail=detail or "the tool reported an error",
                duration_ms=elapsed_ms,
                provenance={
                    "server": server_name,
                    "tool": bare,
                    "qualified": identity.qualified,
                    "catalog_hash": entry.description_hash,
                    "reported_at": _now_iso(),
                    "source": "tool_reported_error",
                },
            )
        return screen_result(
            identity,
            text,
            catalog_hash=entry.description_hash,
            policy=self._policy.quarantine,
            duration_ms=elapsed_ms,
        )

    async def close(self) -> None:
        """Close every pooled session deterministically."""
        await self._pool.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
