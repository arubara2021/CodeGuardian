"""The one execution path from an MCP tool call to the CodeGuardian daemon.

**The invariant.** Every exposed tool executes through the daemon's RPC
surface. This module never constructs an orchestrator, never opens a
SQLite connection, and never writes an audit entry of its own. A second
engine would mean a second writer and a split audit chain — exactly the
split-brain Phase 14 STEP 9 removed.

The dispatcher is injected rather than imported. ``core.mcp`` must not
depend on ``codeguardian.cli``; the caller supplies a callable that
performs one RPC and returns the **full JSON-RPC 2.0 response envelope**.
Wiring it to ``RpcRouter.dispatch`` gives an MCP call the same
idempotency enforcement, parameter validation, and typed error
translation a WebSocket client receives. Nothing is bypassed.

Two failure classes stay distinct. A JSON-RPC error envelope becomes a
typed ``CodeGuardianError`` carrying the engine's own domain code — the
call did not succeed. A successful envelope carrying a pending interrupt
is *not* a failure; the interrupt bridge renders it as an operator gate.

Mutating methods are refused unless the operator granted them, and each
one carries an idempotency key so a replayed request cannot start a
second run.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Protocol

from codeguardian.core.errors import CodeGuardianError, ErrorCode

__all__ = ["MUTATING_METHODS", "DaemonFacade", "RpcDispatch"]

MUTATING_METHODS: frozenset[str] = frozenset(
    {
        "run.start",
        "run.resume",
        "run.pause",
        "run.cancel_slot",
        "run.cancel_group",
        "run.retry_checkpoint",
        "interrupt.resolve",
        "skill.promote",
        "skill.retire",
        "daemon.shutdown",
    }
)
"""RPC methods that change state and therefore require an explicit grant.

``mcp.dispatch`` is deliberately absent: its own ``call`` action is
gated by the client's egress scope, and admitting a tool here would let
an MCP host reach an external server through CodeGuardian.
"""


class RpcDispatch(Protocol):
    """Perform one JSON-RPC 2.0 request and return its response envelope."""

    async def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Return ``{"jsonrpc", "id", "result" | "error"}`` for one call."""
        ...


def _domain_error(error: Mapping[str, Any]) -> CodeGuardianError:
    """Rebuild a typed error from a JSON-RPC error object.

    The daemon's ``serialize_domain_error`` puts the engine's code and
    category in ``data``. Preserving them means an MCP caller sees
    ``MODEL_AUTH_FAILED`` rather than a generic internal failure.
    """
    data = error.get("data")
    payload = data if isinstance(data, Mapping) else {}
    raw_code = str(payload.get("error_code") or "")
    try:
        code = ErrorCode(raw_code)
    except ValueError:
        code = ErrorCode.SYS_INTERNAL
    message = str(error.get("message") or "daemon RPC failed")
    evidence = payload.get("evidence")
    details = dict(evidence) if isinstance(evidence, Mapping) else {}
    details.setdefault("rpc_code", error.get("code"))
    details.setdefault("category", payload.get("category", "system"))
    return CodeGuardianError(code, message, details=details)


class DaemonFacade:
    """Route curated MCP tool calls through the daemon's RPC surface.

    Args:
        dispatch: Performs one RPC and returns the response envelope.
        allow_mutating: When false, every state-changing method is
            refused before dispatch. The operator opts in explicitly.
        client_id: Identifier recorded on the RPC call context so the
            daemon's audit and subscription bookkeeping can attribute
            actions to the MCP surface.
    """

    def __init__(
        self,
        dispatch: RpcDispatch,
        *,
        allow_mutating: bool = False,
        client_id: str = "mcp",
    ) -> None:
        self._dispatch = dispatch
        self._allow_mutating = bool(allow_mutating)
        self._client_id = client_id

    @property
    def allow_mutating(self) -> bool:
        """Return whether state-changing methods are permitted."""
        return self._allow_mutating

    @property
    def client_id(self) -> str:
        """Return the RPC client identifier this facade attributes to."""
        return self._client_id

    def assert_permitted(self, method: str) -> None:
        """Refuse a mutating method when the operator has not granted it.

        Raises:
            CodeGuardianError: ``PLUGIN_PERMISSION_DENIED`` naming the
                method and the grant that would enable it.
        """
        if method in MUTATING_METHODS and not self._allow_mutating:
            raise CodeGuardianError(
                ErrorCode.PLUGIN_PERMISSION_DENIED,
                f"RPC method {method!r} changes state and the MCP server "
                "was started without a mutating-tool grant",
                details={"method": method, "grant": "allow_mutating_tools"},
            )

    async def invoke(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Execute one RPC and return its result mapping.

        A mutating call carries an idempotency key so the daemon replays
        a duplicate rather than performing the action twice. A caller
        that needs cross-retry replay supplies its own stable key.

        Raises:
            CodeGuardianError: The engine's typed error when the envelope
                carries one, or ``PLUGIN_PERMISSION_DENIED`` when the
                method is mutating and ungranted.
        """
        self.assert_permitted(method)
        payload: dict[str, Any] = dict(params or {})
        if method in MUTATING_METHODS:
            supplied = str(payload.get("idempotency_key") or "").strip()
            key = supplied or idempotency_key or f"mcp-{uuid.uuid4().hex[:16]}"
            payload["idempotency_key"] = key
        envelope = await self._dispatch(method, payload)
        if not isinstance(envelope, Mapping):
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"dispatcher for {method!r} returned "
                f"{type(envelope).__name__}, expected a JSON-RPC envelope",
            )
        error = envelope.get("error")
        if isinstance(error, Mapping):
            raise _domain_error(error)
        result = envelope.get("result")
        return dict(result) if isinstance(result, Mapping) else {}
