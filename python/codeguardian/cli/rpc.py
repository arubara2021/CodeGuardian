"""Typed JSON-RPC 2.0 wire protocol and extensible 24-method control router.

Defines strict request, response, notification, and error envelopes for local
WebSocket clients (Rust TUI, VS Code extension, and CLI commands), enforces
idempotent command execution, and preserves structured remediation metadata
across every ``CodeGuardianError`` boundary.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from codeguardian.core.errors import (
    CodeGuardianError,
    ErrorCategory,
    ErrorCode,
    category_of,
    is_recoverable,
    suggested_action_of,
)

__all__ = [
    "DOMAIN_ERROR_CODE",
    "IDEMPOTENCY_CONFLICT_CODE",
    "INTERNAL_ERROR_CODE",
    "INVALID_PARAMS_CODE",
    "INVALID_REQUEST_CODE",
    "JSONRPC_VERSION",
    "METHOD_NOT_FOUND_CODE",
    "PARSE_ERROR_CODE",
    "UNAUTHORIZED_ERROR_CODE",
    "DaemonRuntimeProtocol",
    "MethodSpec",
    "RpcError",
    "RpcHandler",
    "RpcNotification",
    "RpcRequest",
    "RpcResponse",
    "RpcRouter",
    "RpcWireError",
    "parse_rpc_message",
    "serialize_domain_error",
    "serialize_notification",
    "serialize_response",
    "to_json_compatible",
]

JSONRPC_VERSION = "2.0"

PARSE_ERROR_CODE = -32700
INVALID_REQUEST_CODE = -32600
METHOD_NOT_FOUND_CODE = -32601
INVALID_PARAMS_CODE = -32602
INTERNAL_ERROR_CODE = -32603

DOMAIN_ERROR_CODE = -32001
IDEMPOTENCY_CONFLICT_CODE = -32002
UNAUTHORIZED_ERROR_CODE = -32003

JsonId = str | int | None
RpcHandler = Callable[
    [dict[str, Any], "RpcCallContext"], Awaitable[dict[str, Any]] | dict[str, Any]
]


def to_json_compatible(value: Any) -> Any:
    """Recursively normalize domain dataclasses, paths, enums, and dates into JSON types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return to_json_compatible(value.to_dict())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_json_compatible(getattr(value, f.name))
            for f in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(k): to_json_compatible(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json_compatible(item) for item in value]
    return str(value)


def _canonical_fingerprint(operation: str, params: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for idempotent request validation."""
    filtered = {k: v for k, v in params.items() if k != "idempotency_key"}
    canonical = json.dumps(
        {"operation": operation, "params": to_json_compatible(filtered)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def serialize_domain_error(error: CodeGuardianError) -> dict[str, Any]:
    """Serialize a ``CodeGuardianError`` into a structured JSON-RPC error payload."""
    code_obj = getattr(error, "code", ErrorCode.SYS_INTERNAL)
    code_str = code_obj.value if isinstance(code_obj, Enum) else str(code_obj)

    category_obj = getattr(error, "category", None)
    if category_obj is None and isinstance(code_obj, ErrorCode):
        category_obj = category_of(code_obj)
    if isinstance(category_obj, ErrorCategory):
        category_str = category_obj.value
    elif category_obj is not None:
        category_str = str(category_obj)
    else:
        category_str = "system"

    suggested = getattr(error, "suggested_action", None)
    if not suggested and isinstance(code_obj, ErrorCode):
        suggested = suggested_action_of(code_obj)
    suggested_str = str(suggested or "Inspect run diagnostics and retry the operation.")

    recoverable_flag = getattr(error, "recoverable", None)
    if recoverable_flag is None and isinstance(code_obj, ErrorCode):
        recoverable_flag = is_recoverable(code_obj)

    details = getattr(error, "details", None)
    evidence: Any = None
    if isinstance(details, Mapping):
        evidence = details.get("evidence") or to_json_compatible(dict(details))

    data: dict[str, Any] = {
        "error_code": code_str,
        "category": category_str,
        "suggested_action": suggested_str,
        "recoverable": bool(recoverable_flag),
    }
    if evidence is not None and evidence != {}:
        data["evidence"] = evidence

    return {
        "code": DOMAIN_ERROR_CODE,
        "message": f"[{code_str}] {error.message}",
        "data": data,
    }


class RpcWireError(Exception):
    """Protocol-level JSON-RPC 2.0 error carrying wire code and optional diagnostic data."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        """Render the JSON-RPC error object."""
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.data is not None:
            payload["data"] = to_json_compatible(self.data)
        return payload


@dataclass(frozen=True, slots=True)
class RpcRequest:
    """Validated JSON-RPC 2.0 request or client notification."""

    method: str
    params: dict[str, Any] = field(default_factory=dict)
    id: JsonId = None
    jsonrpc: str = JSONRPC_VERSION

    @property
    def is_notification(self) -> bool:
        """Return True when the message omits a request identifier."""
        return self.id is None


@dataclass(frozen=True, slots=True)
class RpcError:
    """Structured JSON-RPC 2.0 error payload."""

    code: int
    message: str
    data: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Render the wire dictionary representation."""
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.data is not None:
            payload["data"] = to_json_compatible(self.data)
        return payload


@dataclass(frozen=True, slots=True)
class RpcResponse:
    """JSON-RPC 2.0 response envelope carrying either ``result`` or ``error``."""

    id: JsonId
    result: dict[str, Any] | None = None
    error: RpcError | dict[str, Any] | None = None
    jsonrpc: str = JSONRPC_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Render a spec-compliant JSON-RPC 2.0 response dictionary."""
        envelope: dict[str, Any] = {
            "jsonrpc": self.jsonrpc,
            "id": self.id,
        }
        if self.error is not None:
            envelope["error"] = (
                self.error.to_dict()
                if isinstance(self.error, RpcError)
                else dict(self.error)
            )
        else:
            envelope["result"] = to_json_compatible(self.result or {})
        return envelope


@dataclass(frozen=True, slots=True)
class RpcNotification:
    """Server-to-client JSON-RPC 2.0 notification envelope."""

    method: str
    params: dict[str, Any]
    jsonrpc: str = JSONRPC_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Render a spec-compliant JSON-RPC 2.0 notification dictionary."""
        return {
            "jsonrpc": self.jsonrpc,
            "method": self.method,
            "params": to_json_compatible(self.params),
        }


@dataclass(frozen=True, slots=True)
class MethodSpec:
    """Metadata descriptor for one registered JSON-RPC method."""

    name: str
    handler: RpcHandler
    idempotent: bool = False
    description: str = ""


@dataclass(slots=True)
class RpcCallContext:
    """Per-request execution context passed to RPC handlers."""

    client_id: str
    runtime: DaemonRuntimeProtocol
    request_id: JsonId = None


class DaemonRuntimeProtocol(Protocol):
    """Control-plane operations exposed by the daemon to the RPC layer."""

    async def ping(self) -> dict[str, Any]: ...

    async def request_shutdown(self, *, force: bool = False) -> dict[str, Any]: ...

    async def start_run(
        self,
        *,
        repo: str,
        target: str,
        directive: str,
        band_override: str | None = None,
        budget_usd: float | None = None,
        mode: str = "legacy",
        verify: bool = False,
        apply: bool = False,
    ) -> dict[str, Any]: ...

    async def get_run_projection(self, *, run_id: str) -> dict[str, Any]: ...

    async def get_diff_excerpt(
        self, *, run_id: str, max_lines: int = 12
    ) -> dict[str, Any]: ...

    async def list_runs(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    async def subscribe_run(
        self,
        *,
        client_id: str,
        run_id: str,
        last_seq: int | None = None,
        since_event_id: int | None = None,
    ) -> dict[str, Any]: ...

    async def unsubscribe_run(
        self,
        *,
        client_id: str,
        run_id: str,
    ) -> dict[str, Any]: ...

    async def pause_run(
        self,
        *,
        run_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]: ...

    async def resume_run(self, *, run_id: str) -> dict[str, Any]: ...

    async def cancel_slot(
        self,
        *,
        run_id: str,
        slot: str,
        reason: str | None = None,
    ) -> dict[str, Any]: ...

    async def cancel_group(
        self,
        *,
        run_id: str,
        group: str,
        reason: str | None = None,
    ) -> dict[str, Any]: ...

    async def retry_checkpoint(
        self,
        *,
        run_id: str,
        checkpoint_id: str,
        slot: str,
        mode: str,
        feedback: str | None = None,
    ) -> dict[str, Any]: ...

    async def resolve_interrupt(
        self,
        *,
        run_id: str,
        interrupt_id: str,
        decision: str,
        payload: dict[str, Any] | None = None,
        decided_by: str | None = None,
    ) -> dict[str, Any]: ...

    async def verify_audit(
        self,
        *,
        run_id: str | None = None,
        audit_path: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_skills(
        self,
        *,
        state: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]: ...

    async def show_skill(self, *, name: str) -> dict[str, Any]: ...

    async def promote_skill(
        self,
        *,
        name: str,
        target_state: str | None = None,
    ) -> dict[str, Any]: ...

    async def retire_skill(
        self,
        *,
        name: str,
        reason: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_rejected_skills(self, *, limit: int = 100) -> dict[str, Any]: ...

    async def get_skill_graph(self, *, root: str | None = None) -> dict[str, Any]: ...

    async def dispatch_config(self, **kwargs: Any) -> dict[str, Any]: ...

    async def dispatch_account(self, **kwargs: Any) -> dict[str, Any]: ...

    async def dispatch_mcp(self, **kwargs: Any) -> dict[str, Any]: ...

    async def execute_idempotent(
        self,
        *,
        idempotency_key: str,
        operation: str,
        run_id: str | None,
        request_hash: str,
        action: Callable[[], Awaitable[dict[str, Any]]],
    ) -> tuple[dict[str, Any], bool]: ...


def parse_rpc_message(
    raw: str | bytes | Mapping[str, Any],
) -> RpcRequest | list[RpcRequest]:
    """Parse and validate a raw JSON-RPC 2.0 payload into typed request models."""
    if isinstance(raw, (str, bytes)):
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise RpcWireError(
                PARSE_ERROR_CODE, f"Malformed JSON payload: {exc}"
            ) from exc
    elif isinstance(raw, Mapping):
        decoded = dict(raw)
    else:
        raise RpcWireError(
            INVALID_REQUEST_CODE, "JSON-RPC payload must be an object or array"
        )

    if isinstance(decoded, list):
        if not decoded:
            raise RpcWireError(
                INVALID_REQUEST_CODE, "JSON-RPC batch array must not be empty"
            )
        return [_parse_single_request(item) for item in decoded]

    if not isinstance(decoded, Mapping):
        raise RpcWireError(
            INVALID_REQUEST_CODE, "JSON-RPC request must be a JSON object"
        )

    return _parse_single_request(decoded)


def _parse_single_request(obj: Any) -> RpcRequest:
    """Validate one JSON-RPC 2.0 request dictionary."""
    if not isinstance(obj, Mapping):
        raise RpcWireError(
            INVALID_REQUEST_CODE, "JSON-RPC request item must be an object"
        )

    version = obj.get("jsonrpc")
    if version != JSONRPC_VERSION:
        raise RpcWireError(
            INVALID_REQUEST_CODE,
            f"Unsupported jsonrpc version {version!r}; expected '2.0'",
        )

    method = obj.get("method")
    if not isinstance(method, str) or not method.strip():
        raise RpcWireError(
            INVALID_REQUEST_CODE, "Field 'method' must be a non-empty string"
        )

    req_id = obj.get("id")
    if req_id is not None and not isinstance(req_id, (str, int)):
        raise RpcWireError(
            INVALID_REQUEST_CODE, "Field 'id' must be a string, integer, or null"
        )

    raw_params = obj.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, Mapping):
        params = dict(raw_params)
    else:
        raise RpcWireError(
            INVALID_PARAMS_CODE, "Field 'params' must be an object when provided"
        )

    return RpcRequest(
        method=method.strip(),
        params=params,
        id=req_id,
        jsonrpc=JSONRPC_VERSION,
    )


def serialize_response(response: RpcResponse) -> str:
    """Encode an ``RpcResponse`` into a compact UTF-8 JSON string."""
    return json.dumps(response.to_dict(), separators=(",", ":"), ensure_ascii=False)


def serialize_notification(notification: RpcNotification) -> str:
    """Encode an ``RpcNotification`` into a compact UTF-8 JSON string."""
    return json.dumps(notification.to_dict(), separators=(",", ":"), ensure_ascii=False)


def _require_str(params: Mapping[str, Any], key: str) -> str:
    """Extract a required non-empty string parameter or raise ``INVALID_PARAMS_CODE``."""
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RpcWireError(
            INVALID_PARAMS_CODE, f"Parameter {key!r} must be a non-empty string"
        )
    return value.strip()


def _optional_str(params: Mapping[str, Any], key: str) -> str | None:
    """Extract an optional string parameter."""
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise RpcWireError(INVALID_PARAMS_CODE, f"Parameter {key!r} must be a string")
    stripped = value.strip()
    return stripped if stripped else None


def _optional_int(params: Mapping[str, Any], key: str) -> int | None:
    """Extract an optional integer parameter."""
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise RpcWireError(INVALID_PARAMS_CODE, f"Parameter {key!r} must be an integer")
    return value


def _optional_float(params: Mapping[str, Any], key: str) -> float | None:
    """Extract an optional numeric parameter as float."""
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RpcWireError(INVALID_PARAMS_CODE, f"Parameter {key!r} must be a number")
    return float(value)


def _optional_bool(params: Mapping[str, Any], key: str, default: bool = False) -> bool:
    """Extract an optional boolean parameter."""
    value = params.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise RpcWireError(INVALID_PARAMS_CODE, f"Parameter {key!r} must be a boolean")
    return value


def _optional_dict(params: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    """Extract an optional dictionary parameter."""
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise RpcWireError(INVALID_PARAMS_CODE, f"Parameter {key!r} must be an object")
    return dict(value)


class RpcRouter:
    """Extensible JSON-RPC 2.0 method dispatcher with built-in idempotency enforcement."""

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._methods: dict[str, MethodSpec] = {}
        self._fallback_idempotency: dict[str, tuple[str, dict[str, Any]]] = {}
        if register_builtins:
            self._register_builtin_methods()

    def register(
        self,
        name: str,
        handler: RpcHandler,
        *,
        idempotent: bool = False,
        description: str = "",
    ) -> None:
        """Register or override a JSON-RPC method handler."""
        if not name or not name.strip():
            raise ValueError("Method name must be non-empty")
        normalized = name.strip()
        self._methods[normalized] = MethodSpec(
            name=normalized,
            handler=handler,
            idempotent=idempotent,
            description=description,
        )

    def has_method(self, name: str) -> bool:
        """Return True when ``name`` is registered."""
        return name in self._methods

    def list_methods(self) -> tuple[str, ...]:
        """Return all registered method names in sorted order."""
        return tuple(sorted(self._methods.keys()))

    async def dispatch_raw(
        self,
        raw: str | bytes | Mapping[str, Any],
        *,
        runtime: DaemonRuntimeProtocol,
        client_id: str = "anonymous",
    ) -> str | None:
        """Parse, dispatch, and serialize a raw JSON-RPC message or batch."""
        try:
            parsed = parse_rpc_message(raw)
        except RpcWireError as exc:
            return serialize_response(RpcResponse(id=None, error=exc.to_dict()))

        if isinstance(parsed, list):
            responses: list[dict[str, Any]] = []
            for item in parsed:
                resp = await self.dispatch(item, runtime=runtime, client_id=client_id)
                if resp is not None:
                    responses.append(resp.to_dict())
            if not responses:
                return None
            return json.dumps(responses, separators=(",", ":"), ensure_ascii=False)

        single = await self.dispatch(parsed, runtime=runtime, client_id=client_id)
        if single is None:
            return None
        return serialize_response(single)

    async def dispatch(
        self,
        request: RpcRequest,
        *,
        runtime: DaemonRuntimeProtocol,
        client_id: str = "anonymous",
    ) -> RpcResponse | None:
        """Execute one validated ``RpcRequest`` and return an ``RpcResponse`` or ``None``."""
        spec = self._methods.get(request.method)
        if spec is None:
            if request.is_notification:
                return None
            return RpcResponse(
                id=request.id,
                error=RpcError(
                    code=METHOD_NOT_FOUND_CODE,
                    message=f"Method {request.method!r} is not supported",
                ),
            )

        ctx = RpcCallContext(
            client_id=client_id,
            runtime=runtime,
            request_id=request.id,
        )

        try:
            if spec.idempotent:
                result = await self._dispatch_idempotent(spec, request.params, ctx)
            else:
                outcome = spec.handler(request.params, ctx)
                result = await outcome if inspect.isawaitable(outcome) else outcome
        except RpcWireError as exc:
            if request.is_notification:
                return None
            return RpcResponse(id=request.id, error=exc.to_dict())
        except CodeGuardianError as exc:
            if request.is_notification:
                return None
            return RpcResponse(id=request.id, error=serialize_domain_error(exc))
        except Exception as exc:
            if request.is_notification:
                return None
            return RpcResponse(
                id=request.id,
                error=RpcError(
                    code=INTERNAL_ERROR_CODE,
                    message=f"Internal RPC execution failure: {type(exc).__name__}: {exc}",
                ),
            )

        if request.is_notification:
            return None
        return RpcResponse(id=request.id, result=to_json_compatible(result))

    async def _dispatch_idempotent(
        self,
        spec: MethodSpec,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        """Enforce idempotency keys across state-mutating control-plane commands."""
        idem_key = _require_str(params, "idempotency_key")
        run_id = _optional_str(params, "run_id")
        fingerprint = _canonical_fingerprint(spec.name, params)

        async def _invoke() -> dict[str, Any]:
            raw_res = spec.handler(params, ctx)
            resolved = await raw_res if inspect.isawaitable(raw_res) else raw_res
            payload = dict(to_json_compatible(resolved))
            payload.setdefault("action_id", f"act-{uuid.uuid4().hex[:12]}")
            return payload

        if hasattr(ctx.runtime, "execute_idempotent") and callable(
            ctx.runtime.execute_idempotent
        ):
            result, replayed = await ctx.runtime.execute_idempotent(
                idempotency_key=idem_key,
                operation=spec.name,
                run_id=run_id,
                request_hash=fingerprint,
                action=_invoke,
            )
            normalized = dict(to_json_compatible(result))
            normalized["replayed"] = bool(replayed)
            return normalized

        existing = self._fallback_idempotency.get(idem_key)
        if existing is not None:
            saved_hash, saved_payload = existing
            if saved_hash != fingerprint:
                raise RpcWireError(
                    IDEMPOTENCY_CONFLICT_CODE,
                    f"Idempotency key {idem_key!r} was already used with different parameters",
                )
            replayed_payload = dict(saved_payload)
            replayed_payload["replayed"] = True
            return replayed_payload

        fresh = await _invoke()
        self._fallback_idempotency[idem_key] = (fingerprint, dict(fresh))
        fresh["replayed"] = False
        return fresh

    def _register_builtin_methods(self) -> None:
        """Bind all 24 core daemon control-plane and query RPC methods."""
        self.register(
            "daemon.ping",
            self._handle_daemon_ping,
            description="Check daemon liveness, PID, version, and active run identifiers.",
        )
        self.register(
            "daemon.shutdown",
            self._handle_daemon_shutdown,
            description="Request graceful or forced daemon shutdown.",
        )
        self.register(
            "run.start",
            self._handle_run_start,
            idempotent=True,
            description="Start a new orchestrated run.",
        )
        self.register(
            "run.projection",
            self._handle_run_projection,
            description="Fetch the current or historical RunProjection snapshot.",
        )
        self.register(
            "run.diff_excerpt",
            self._handle_run_diff_excerpt,
            description="Fetch a bounded unified-diff excerpt for a run.",
        )
        self.register(
            "run.list",
            self._handle_run_list,
            description="List persisted and live runs filtered by optional status.",
        )
        self.register(
            "run.subscribe",
            self._handle_run_subscribe,
            description="Subscribe to live run updates with cursor-based event replay.",
        )
        self.register(
            "run.unsubscribe",
            self._handle_run_unsubscribe,
            description="Unsubscribe the current client from run notifications.",
        )
        self.register(
            "run.pause",
            self._handle_run_pause,
            idempotent=True,
            description="Pause an active run after the current phase boundary.",
        )
        self.register(
            "run.resume",
            self._handle_run_resume,
            idempotent=True,
            description="Resume a paused run from its latest checkpoint.",
        )
        self.register(
            "run.cancel_slot",
            self._handle_run_cancel_slot,
            idempotent=True,
            description="Cancel a single slot and roll back its uncommitted workspace changes.",
        )
        self.register(
            "run.cancel_group",
            self._handle_run_cancel_group,
            idempotent=True,
            description="Cancel all active slots in a parallel phase group.",
        )
        self.register(
            "run.retry_checkpoint",
            self._handle_run_retry_checkpoint,
            idempotent=True,
            description="Retry a slot from a checkpoint in clean_slate or prior_attempt mode.",
        )
        self.register(
            "interrupt.resolve",
            self._handle_interrupt_resolve,
            idempotent=True,
            description="Resolve a pending human-in-the-loop approval or clarification interrupt.",
        )
        self.register(
            "audit.verify",
            self._handle_audit_verify,
            description="Verify the cryptographic SHA-256 hash chain of an audit log.",
        )
        self.register(
            "skill.list",
            self._handle_skill_list,
            description="List procedural skills filtered by lifecycle state.",
        )
        self.register(
            "skill.show",
            self._handle_skill_show,
            description="Inspect a skill record, provenance pin, and negative knowledge history.",
        )
        self.register(
            "skill.promote",
            self._handle_skill_promote,
            idempotent=True,
            description="Promote a skill to a higher lifecycle state.",
        )
        self.register(
            "skill.retire",
            self._handle_skill_retire,
            idempotent=True,
            description="Retire an active or candidate skill.",
        )
        self.register(
            "skill.rejected",
            self._handle_skill_rejected,
            description="List rejected skill candidates and negative knowledge entries.",
        )
        self.register(
            "skill.graph",
            self._handle_skill_graph,
            description="Retrieve skill dependency graph nodes and typed edges.",
        )
        self.register(
            "config.dispatch",
            self._handle_config_dispatch,
            description="Initialize, inspect, update, and diagnose CodeGuardian configuration.",
        )
        self.register(
            "account.dispatch",
            self._handle_account_dispatch,
            description="Probe provider credential validity and account balance.",
        )
        # Not idempotent at the router: an external tool may side-effect,
        # so replaying a cached response would be a correctness bug.
        # Admission is naturally idempotent by content hash.
        self.register(
            "mcp.dispatch",
            self._handle_mcp_dispatch,
            description="Discover, admit, select, and call external MCP tools.",
        )

    async def _handle_daemon_ping(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        del params
        return await ctx.runtime.ping()

    async def _handle_daemon_shutdown(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        force = _optional_bool(params, "force", default=False)
        return await ctx.runtime.request_shutdown(force=force)

    async def _handle_run_start(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        repo = _require_str(params, "repo")
        target = _require_str(params, "target")
        directive = _require_str(params, "directive")
        band_override = _optional_str(params, "band_override")
        if band_override is not None and band_override not in {
            "proceed",
            "review",
            "block",
        }:
            raise RpcWireError(
                INVALID_PARAMS_CODE,
                "Parameter 'band_override' must be one of: proceed, review, block",
            )
        budget_usd = _optional_float(params, "budget_usd")
        if budget_usd is not None and budget_usd <= 0:
            raise RpcWireError(
                INVALID_PARAMS_CODE, "Parameter 'budget_usd' must be positive"
            )
        mode = _optional_str(params, "mode") or "legacy"
        if mode not in {"legacy", "greenfield"}:
            raise RpcWireError(
                INVALID_PARAMS_CODE, "Parameter 'mode' must be 'legacy' or 'greenfield'"
            )
        verify = _optional_bool(params, "verify", default=False)
        apply = _optional_bool(params, "apply", default=False)
        return await ctx.runtime.start_run(
            repo=repo,
            target=target,
            directive=directive,
            band_override=band_override,
            budget_usd=budget_usd,
            mode=mode,
            verify=verify,
            apply=apply,
        )

    async def _handle_run_projection(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        return await ctx.runtime.get_run_projection(run_id=run_id)

    async def _handle_run_diff_excerpt(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        max_lines = _optional_int(params, "max_lines")
        resolved = 12 if max_lines is None else max_lines
        if resolved <= 0:
            raise RpcWireError(
                INVALID_PARAMS_CODE, "Parameter 'max_lines' must be positive"
            )
        return await ctx.runtime.get_diff_excerpt(
            run_id=run_id, max_lines=min(resolved, 200)
        )

    async def _handle_run_list(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        status = _optional_str(params, "status")
        limit = _optional_int(params, "limit")
        resolved_limit = 50 if limit is None else limit
        if resolved_limit <= 0:
            raise RpcWireError(
                INVALID_PARAMS_CODE, "Parameter 'limit' must be positive"
            )
        return await ctx.runtime.list_runs(status=status, limit=resolved_limit)

    async def _handle_run_subscribe(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        last_seq = _optional_int(params, "last_seq")
        since_event_id = _optional_int(params, "since_event_id")
        return await ctx.runtime.subscribe_run(
            client_id=ctx.client_id,
            run_id=run_id,
            last_seq=last_seq,
            since_event_id=since_event_id,
        )

    async def _handle_run_unsubscribe(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        return await ctx.runtime.unsubscribe_run(client_id=ctx.client_id, run_id=run_id)

    async def _handle_run_pause(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        reason = _optional_str(params, "reason")
        return await ctx.runtime.pause_run(run_id=run_id, reason=reason)

    async def _handle_run_resume(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        return await ctx.runtime.resume_run(run_id=run_id)

    async def _handle_run_cancel_slot(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        slot = _require_str(params, "slot")
        reason = _optional_str(params, "reason")
        return await ctx.runtime.cancel_slot(run_id=run_id, slot=slot, reason=reason)

    async def _handle_run_cancel_group(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        group = _require_str(params, "group")
        reason = _optional_str(params, "reason")
        return await ctx.runtime.cancel_group(run_id=run_id, group=group, reason=reason)

    async def _handle_run_retry_checkpoint(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        checkpoint_id = _require_str(params, "checkpoint_id")
        slot = _require_str(params, "slot")
        mode = _require_str(params, "mode")
        if mode not in {"clean_slate", "prior_attempt"}:
            raise RpcWireError(
                INVALID_PARAMS_CODE,
                "Parameter 'mode' must be 'clean_slate' or 'prior_attempt'",
            )
        feedback = _optional_str(params, "feedback")
        return await ctx.runtime.retry_checkpoint(
            run_id=run_id,
            checkpoint_id=checkpoint_id,
            slot=slot,
            mode=mode,
            feedback=feedback,
        )

    async def _handle_interrupt_resolve(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _require_str(params, "run_id")
        interrupt_id = _require_str(params, "interrupt_id")
        decision = _require_str(params, "decision")
        payload = _optional_dict(params, "payload")
        decided_by = _optional_str(params, "decided_by")
        return await ctx.runtime.resolve_interrupt(
            run_id=run_id,
            interrupt_id=interrupt_id,
            decision=decision,
            payload=payload,
            decided_by=decided_by,
        )

    async def _handle_audit_verify(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        run_id = _optional_str(params, "run_id")
        audit_path = _optional_str(params, "audit_path")
        return await ctx.runtime.verify_audit(run_id=run_id, audit_path=audit_path)

    async def _handle_skill_list(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        state = _optional_str(params, "state")
        limit = _optional_int(params, "limit")
        resolved_limit = 100 if limit is None else limit
        if resolved_limit <= 0:
            raise RpcWireError(
                INVALID_PARAMS_CODE, "Parameter 'limit' must be positive"
            )
        return await ctx.runtime.list_skills(state=state, limit=resolved_limit)

    async def _handle_skill_show(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        name = _require_str(params, "name")
        return await ctx.runtime.show_skill(name=name)

    async def _handle_skill_promote(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        name = _require_str(params, "name")
        target_state = _optional_str(params, "target_state")
        return await ctx.runtime.promote_skill(name=name, target_state=target_state)

    async def _handle_skill_retire(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        name = _require_str(params, "name")
        reason = _optional_str(params, "reason")
        return await ctx.runtime.retire_skill(name=name, reason=reason)

    async def _handle_skill_rejected(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        limit = _optional_int(params, "limit")
        resolved_limit = 100 if limit is None else limit
        if resolved_limit <= 0:
            raise RpcWireError(
                INVALID_PARAMS_CODE, "Parameter 'limit' must be positive"
            )
        return await ctx.runtime.list_rejected_skills(limit=resolved_limit)

    async def _handle_skill_graph(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        root = _optional_str(params, "root")
        return await ctx.runtime.get_skill_graph(root=root)

    async def _handle_config_dispatch(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        return await ctx.runtime.dispatch_config(**params)

    async def _handle_account_dispatch(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        return await ctx.runtime.dispatch_account(**params)

    async def _handle_mcp_dispatch(
        self,
        params: dict[str, Any],
        ctx: RpcCallContext,
    ) -> dict[str, Any]:
        return await ctx.runtime.dispatch_mcp(**params)
