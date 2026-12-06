"""Authority narrowing and host-allowlisted egress for one MCP tool call.

An outbound MCP call is a network operation against an endpoint the model
chose to use. Two things must be true before it runs.

**Authority only narrows.** The effective permission set is the lattice
meet of the calling agent's authority and the server's declared authority,
computed by ``capability_attenuation.meet_permissions``. Filesystem access
is additionally capped at ``read_only``: an MCP tool call reads and reaches
the network; it does not write the workspace. A spawn requested during the
call is refused outright.

**Egress is host-allowlisted.** ``plugin_active`` leaves the network scope
unset, which permits every host. Only ``mcp_client_scope`` binds the
allowlist, so a hostile tool result cannot redirect the client at an
arbitrary endpoint.

The scope wraps the *call*, never the session open. A stdio server's
subprocess is spawned by the session pool outside this scope, because that
spawn is an operator-configured action. Wrapping it would deny a legitimate
transport; not wrapping the call would permit an escape.

One audit entry is written per dispatch, naming the server, the tool, the
effective set, and every dimension that narrowed. The skill module's
``skill_scope`` is deliberately not used: it installs a second audit hook
with its own context variable, and two hooks in force at once would leave
two permission sets governing the same syscall.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.orchestrator.capability_attenuation import (
    meet_filesystem,
    meet_permissions,
)
from codeguardian.core.plugins.permissions import (
    PluginPermissions,
    mcp_client_scope,
)

from .types import ToolIdentity

__all__ = [
    "McpDispatchRecord",
    "mcp_dispatch",
    "permissions_from_mapping",
]

AuditWriter = Callable[[dict[str, Any]], str]


def permissions_from_mapping(raw: Mapping[str, Any]) -> PluginPermissions:
    """Parse a declared permission mapping into the typed lattice value.

    Absent fields take the most restrictive value, so an under-declared
    server is constrained rather than privileged.
    """
    filesystem = str(raw.get("filesystem", "none"))
    if filesystem not in ("none", "sandbox_only", "read_only", "full"):
        raise CodeGuardianError(
            ErrorCode.CONFIG_INVALID,
            f"unknown filesystem level {filesystem!r} in MCP server declaration",
            details={"filesystem": filesystem},
        )
    env_read = raw.get("env_read") or ()
    return PluginPermissions(
        filesystem=filesystem,  # type: ignore[arg-type]
        network=bool(raw.get("network", False)),
        process_spawn=bool(raw.get("process_spawn", False)),
        env_read=tuple(sorted({str(key) for key in env_read})),
    )


@dataclass(frozen=True, slots=True)
class McpDispatchRecord:
    """What authority was actually in force for one tool call."""

    server: str
    identity: ToolIdentity
    effective: PluginPermissions
    narrowed: tuple[str, ...]
    audit_hash: str | None

    def describe(self) -> str:
        return (
            f"{self.identity.qualified}: "
            f"filesystem={self.effective.filesystem}, "
            f"network={self.effective.network}, "
            f"process_spawn={self.effective.process_spawn}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "identity": self.identity.to_dict(),
            "effective": {
                "filesystem": self.effective.filesystem,
                "network": self.effective.network,
                "process_spawn": self.effective.process_spawn,
                "env_read": list(self.effective.env_read),
            },
            "narrowed": list(self.narrowed),
            "audit_hash": self.audit_hash,
        }


def _narrowed(
    agent: PluginPermissions, effective: PluginPermissions
) -> tuple[str, ...]:
    """Name every dimension the meet reduced below the agent's authority."""
    notes: list[str] = []
    if effective.filesystem != agent.filesystem:
        notes.append(f"filesystem {agent.filesystem} -> {effective.filesystem}")
    if effective.network != agent.network:
        notes.append(f"network {agent.network} -> {effective.network}")
    if effective.process_spawn != agent.process_spawn:
        notes.append(
            f"process_spawn {agent.process_spawn} -> {effective.process_spawn}"
        )
    dropped = sorted(set(agent.env_read) - set(effective.env_read))
    if dropped:
        notes.append(f"env_read dropped {', '.join(dropped)}")
    return tuple(notes)


@contextmanager
def mcp_dispatch(
    *,
    server_name: str,
    identity: ToolIdentity,
    agent_permissions: PluginPermissions,
    server_permissions: PluginPermissions,
    allowed_hosts: frozenset[str],
    transport: str = "http",
    audit_writer: AuditWriter | None = None,
    run_id: str | None = None,
) -> Iterator[McpDispatchRecord]:
    """Bind narrowed authority and a host allowlist around one tool call.

    Raises:
        CodeGuardianError: ``CONFIG_INVALID`` when the meet denies network,
            because an MCP call cannot proceed without it and a socket-level
            refusal would be a worse diagnostic. ``PLUGIN_PERMISSION_DENIED``
            when no host is allowlisted, because an unbounded egress target
            is exactly what this scope exists to prevent.
    """
    met = meet_permissions(agent_permissions, server_permissions)
    if transport == "stdio":
        # A stdio call writes to the subprocess's already-open pipe. It
        # opens no socket, so an empty allowlist is correct rather than a
        # missing grant, and network=False is a narrowing. If a future
        # transport does reach a socket here, the audit hook refuses it
        # loudly instead of silently trusting an unapproved host.
        effective_network = False
    else:
        if not allowed_hosts:
            raise CodeGuardianError(
                ErrorCode.PLUGIN_PERMISSION_DENIED,
                f"MCP server {server_name!r} has no allowlisted host; "
                "refusing an unbounded egress target",
                details={"server": server_name, "tool": identity.qualified},
            )
        if not met.network:
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID,
                f"MCP server {server_name!r} cannot be reached: the meet of "
                "the agent's authority and the server's declaration denies "
                "network",
                details={
                    "server": server_name,
                    "tool": identity.qualified,
                    "agent_network": agent_permissions.network,
                    "server_network": server_permissions.network,
                },
            )
        effective_network = True
    effective = PluginPermissions(
        filesystem=meet_filesystem(met.filesystem, "read_only"),
        network=effective_network,
        process_spawn=False,
        env_read=met.env_read,
    )

    narrowed = _narrowed(agent_permissions, effective)
    audit_hash: str | None = None
    if audit_writer is not None:
        audit_hash = audit_writer(
            {
                "run_id": run_id or "",
                "phase": "context",
                "agent": "orchestrator",
                "result": {
                    "status": "success",
                    "mcp_dispatch": {
                        "server": server_name,
                        "tool": identity.qualified,
                        "transport": transport,
                        "allowed_hosts": sorted(allowed_hosts),
                        "effective": {
                            "filesystem": effective.filesystem,
                            "network": effective.network,
                            "process_spawn": effective.process_spawn,
                            "env_read": list(effective.env_read),
                        },
                        "narrowed": list(narrowed),
                    },
                },
            }
        )

    record = McpDispatchRecord(
        server=server_name,
        identity=identity,
        effective=effective,
        narrowed=narrowed,
        audit_hash=audit_hash,
    )
    with mcp_client_scope(allowed_hosts, effective, server_name=server_name):
        yield record
