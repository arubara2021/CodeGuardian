"""Value types for the MCP subsystem.

Nothing here imports the MCP SDK. Every type is a CodeGuardian shape so
that an SDK major version cannot ripple past ``boundary.py``.

The identity rule is the important one. A tool is ``server:tool``, never
a bare name. Aggregating servers into a flat namespace lets one server
shadow another's tool names; that is a shipped vulnerability class, not
a naming inconvenience. ``ToolIdentity`` refuses a colon in either
component so the qualified form always parses back unambiguously.

Retrieval values are reused rather than duplicated. ``RetrievalItem`` and
``RetrievalBundle`` from the skills module are skill-agnostic: a name, a
score, a reason, an optional body, and a stage log. Forking them here
would fork the retrieval contract for no gain.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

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

TransportKind = Literal["stdio", "http"]
SessionState = Literal["cold", "live", "backoff", "degraded"]


def description_digest(text: str) -> str:
    """Return the SHA-256 of a tool description.

    The catalog pins this at admission. A server that later serves a
    different description for the same tool name has changed what the
    model is being told; the pin is what makes that change detectable.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _frozen_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return an immutable copy of ``value``."""
    return MappingProxyType(dict(value))


@dataclass(frozen=True, slots=True)
class ToolIdentity:
    """A tool's namespaced identity.

    Attributes:
        server: The configured server name. Must not contain ``:``.
        tool: The tool name as the server reports it. Must not contain ``:``.
    """

    server: str
    tool: str

    def __post_init__(self) -> None:
        for label, value in (("server", self.server), ("tool", self.tool)):
            if not value.strip():
                raise ValueError(f"ToolIdentity.{label} must be non-empty")
            if ":" in value:
                raise ValueError(
                    f"ToolIdentity.{label} must not contain ':'; "
                    "the qualified form is 'server:tool'"
                )

    @property
    def qualified(self) -> str:
        """Return ``server:tool``, the only form a caller may address."""
        return f"{self.server}:{self.tool}"

    @classmethod
    def parse(cls, qualified: str) -> ToolIdentity:
        """Split a qualified identifier back into its two components."""
        server, separator, tool = qualified.partition(":")
        if not separator:
            raise ValueError(
                f"{qualified!r} is not a qualified tool id; expected 'server:tool'"
            )
        return cls(server=server, tool=tool)

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "tool": self.tool,
            "qualified": self.qualified,
        }


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """One outbound MCP server the client may connect to.

    ``allowed_hosts`` is the egress allowlist. When empty it is derived
    from ``url`` so an HTTP server cannot be reached at a host the
    operator did not name. A stdio server declares no hosts: it reaches
    no network itself, and whatever the spawned process does is outside
    this process's audit hook.

    ``cwd`` is recorded for the operator and for a future spawn path. It
    is not forwarded to the SDK today; the stdio parameter surface differs
    across SDK generations and guessing a keyword would break one of them.
    """

    name: str
    transport: TransportKind = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    allowed_hosts: frozenset[str] = frozenset()
    enabled: bool = True
    declared_permissions: Mapping[str, Any] = field(default_factory=dict)
    connect_timeout_s: float = 10.0
    call_timeout_s: float = 60.0

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("ServerConfig.name must be non-empty")
        if ":" in self.name:
            raise ValueError("ServerConfig.name must not contain ':'")
        if self.transport == "stdio":
            if not (self.command or "").strip():
                raise ValueError("a stdio server requires 'command'")
            if self.url:
                raise ValueError("a stdio server must not declare 'url'")
        elif self.transport == "http":
            if not (self.url or "").strip():
                raise ValueError("an http server requires 'url'")
            if self.command:
                raise ValueError("an http server must not declare 'command'")
        else:
            raise ValueError(f"unknown transport {self.transport!r}")
        if self.connect_timeout_s <= 0 or self.call_timeout_s <= 0:
            raise ValueError("timeouts must be positive")
        object.__setattr__(self, "args", tuple(self.args))
        object.__setattr__(self, "env", _frozen_mapping(self.env))
        object.__setattr__(self, "headers", _frozen_mapping(self.headers))
        object.__setattr__(
            self, "declared_permissions", _frozen_mapping(self.declared_permissions)
        )
        object.__setattr__(self, "allowed_hosts", frozenset(self.allowed_hosts))

    def to_dict(self) -> dict[str, Any]:
        """Serialize without secret-bearing header values."""
        return {
            "name": self.name,
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "cwd": self.cwd,
            "url": self.url,
            "header_names": sorted(self.headers),
            "allowed_hosts": sorted(self.allowed_hosts),
            "enabled": self.enabled,
            "connect_timeout_s": self.connect_timeout_s,
            "call_timeout_s": self.call_timeout_s,
        }


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One discovered tool and its admission state.

    An unadmitted entry is never returned to a caller and never offered
    to a model. ``description_hash`` is the pin that makes a changed
    description detectable on the next discovery.
    """

    identity: ToolIdentity
    description: str
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    description_hash: str = ""
    schema_hash: str = ""
    admitted: bool = False
    scan_reason: str = ""
    first_seen: str = ""
    last_seen: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_schema", _frozen_mapping(self.input_schema))
        object.__setattr__(self, "output_schema", _frozen_mapping(self.output_schema))
        if not self.description_hash:
            object.__setattr__(
                self, "description_hash", description_digest(self.description)
            )
        if not self.schema_hash:
            object.__setattr__(
                self,
                "schema_hash",
                description_digest(
                    repr(sorted(self.input_schema.items(), key=lambda kv: kv[0]))
                ),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "description": self.description,
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "description_hash": self.description_hash,
            "schema_hash": self.schema_hash,
            "admitted": self.admitted,
            "scan_reason": self.scan_reason,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
        }


@dataclass(frozen=True, slots=True)
class ToolCallOutcome:
    """The result of one tool call, after quarantine.

    ``content`` is what a caller may read. A quarantined result carries
    ``is_error=True`` and the finding in ``detail``; the offending text is
    not placed in ``content``, because content is what reaches a prompt.
    """

    identity: ToolIdentity
    content: str
    is_error: bool = False
    detail: str = ""
    truncated: bool = False
    scan_reason: str = ""
    duration_ms: int = 0
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "provenance", _frozen_mapping(self.provenance))

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "content": self.content,
            "is_error": self.is_error,
            "detail": self.detail,
            "truncated": self.truncated,
            "scan_reason": self.scan_reason,
            "duration_ms": self.duration_ms,
            "provenance": dict(self.provenance),
        }


@dataclass(frozen=True, slots=True)
class SessionHealth:
    """Observable connection state for one server.

    ``state`` is ``degraded`` once the consecutive-failure threshold is
    reached. Selection skips a degraded server so a broken endpoint costs
    nothing per run; the pool still attempts recovery after the backoff
    window, so degradation is not a permanent sentence.
    """

    server: str
    state: SessionState = "cold"
    consecutive_failures: int = 0
    last_error: str = ""
    last_used: str = ""
    opened_at: str = ""
    next_attempt_in_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "state": self.state,
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "last_used": self.last_used,
            "opened_at": self.opened_at,
            "next_attempt_in_ms": self.next_attempt_in_ms,
        }


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """Configuration for the server CodeGuardian exposes to other hosts."""

    name: str = "codeguardian"
    transport: TransportKind = "stdio"
    host: str = "127.0.0.1"
    port: int = 0
    allow_mutating_tools: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("MCPServerConfig.name must be non-empty")
        if not 0 <= self.port <= 65535:
            raise ValueError("port must be between 0 and 65535")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "allow_mutating_tools": self.allow_mutating_tools,
        }
