"""Fine-grained intra-phase activity events and cursor-resumable event streams."""

from __future__ import annotations

import copy
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

__all__ = [
    "ActivityEvent",
    "ActivityKind",
    "ActivityListener",
    "ActivityPhase",
    "ActivityStream",
    "HeartbeatPayload",
    "LlmCallPayload",
    "SandboxExecPayload",
    "ToolCallPayload",
    "VerifierPassPayload",
]

ActivityKind = Literal[
    "llm_call",
    "tool_call",
    "sandbox_exec",
    "verifier_pass",
    "heartbeat",
]

ActivityPhase = Literal[
    "started",
    "progress",
    "completed",
    "failed",
]

ActivityListener = Callable[["ActivityEvent"], None]

_MAX_EXCERPT_CHARS = 1024


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _truncate_text(text: str, limit: int = _MAX_EXCERPT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: limit - 3]}..."


def _validate_json_payload(value: Any, path: str = "$") -> None:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(f"Binary payload is forbidden in ActivityEvent at {path}")
    if isinstance(value, Mapping):
        for k, v in value.items():
            _validate_json_payload(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_json_payload(item, f"{path}[{idx}]")


@dataclass(frozen=True, slots=True)
class LlmCallPayload:
    """Structured telemetry for a single model invocation inside a slot."""

    role: str
    provider: str
    model: str
    phase: ActivityPhase
    latency_ms: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "provider": self.provider,
            "model": self.model,
            "phase": self.phase,
            "latency_ms": self.latency_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": self.cost_usd,
            "error_code": self.error_code,
        }


@dataclass(frozen=True, slots=True)
class ToolCallPayload:
    """Structured telemetry for an intra-phase tool execution."""

    role: str
    tool_name: str
    target_summary: str
    step_index: int
    phase: ActivityPhase
    total_steps: int | None = None
    duration_ms: int | None = None
    outcome: str = ""

    def __post_init__(self) -> None:
        if self.step_index < 1:
            raise ValueError("ToolCallPayload.step_index must be >= 1")
        if self.total_steps is not None and self.total_steps < self.step_index:
            raise ValueError(
                "ToolCallPayload.total_steps cannot be less than step_index"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "tool_name": self.tool_name,
            "target_summary": _truncate_text(self.target_summary, 256),
            "step_index": self.step_index,
            "total_steps": self.total_steps,
            "phase": self.phase,
            "duration_ms": self.duration_ms,
            "outcome": _truncate_text(self.outcome, 256),
        }


@dataclass(frozen=True, slots=True)
class SandboxExecPayload:
    """Structured telemetry for isolated sandbox test or build execution."""

    slot: str
    command_summary: str
    phase: ActivityPhase
    passed_count: int = 0
    failed_count: int = 0
    duration_ms: int | None = None
    output_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "command_summary": _truncate_text(self.command_summary, 256),
            "phase": self.phase,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "duration_ms": self.duration_ms,
            "output_excerpt": _truncate_text(self.output_excerpt, _MAX_EXCERPT_CHARS),
        }


@dataclass(frozen=True, slots=True)
class VerifierPassPayload:
    """Structured telemetry for a verifier pass evaluation."""

    slot: str
    verifier: str
    attempt: int
    verdict: str
    reason: str = ""
    duration_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "verifier": self.verifier,
            "attempt": self.attempt,
            "verdict": self.verdict,
            "reason": _truncate_text(self.reason, 512),
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class HeartbeatPayload:
    """Periodic liveness and progress explanation during long deterministic work."""

    slot: str
    message: str
    elapsed_ms: int
    estimated_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "message": _truncate_text(self.message, 256),
            "elapsed_ms": self.elapsed_ms,
            "estimated_ms": self.estimated_ms,
        }


@dataclass(frozen=True, slots=True)
class ActivityEvent:
    """Ordered, idempotent intra-phase activity record with monotonic per-run cursor."""

    event_id: int
    run_id: str
    slot: str
    kind: ActivityKind
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=_utc_now_iso)
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if self.event_id < 1:
            raise ValueError("ActivityEvent.event_id must be >= 1")
        if not self.summary.strip():
            raise ValueError("ActivityEvent.summary must be non-empty")
        _validate_json_payload(self.payload)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "run_id": self.run_id,
            "slot": self.slot,
            "kind": self.kind,
            "summary": self.summary,
            "payload": copy.deepcopy(self.payload),
            "timestamp": self.timestamp,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ActivityEvent:
        raw_payload = data.get("payload") or {}
        _validate_json_payload(raw_payload)
        return cls(
            event_id=int(data["event_id"]),
            run_id=str(data["run_id"]),
            slot=str(data["slot"]),
            kind=data["kind"],
            summary=str(data["summary"]),
            payload=copy.deepcopy(dict(raw_payload)),
            timestamp=str(data.get("timestamp", _utc_now_iso())),
            idempotency_key=data.get("idempotency_key"),
        )


class ActivityStream:
    """In-memory per-run ordered activity stream supporting idempotent emit and cursor replay."""

    def __init__(self, run_id: str, *, max_events: int = 2048) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        self._run_id = run_id
        self._max_events = max_events
        self._next_id = 1
        self._events: list[ActivityEvent] = []
        self._by_key: dict[str, ActivityEvent] = {}
        self._dropped_count = 0
        self._listeners: list[ActivityListener] = []

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def last_event_id(self) -> int:
        return self._next_id - 1

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    def subscribe(self, listener: ActivityListener) -> Callable[[], None]:
        """Register a synchronous listener and return an unsubscribe callback."""
        self._listeners.append(listener)

        def _unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _unsubscribe

    def emit(
        self,
        *,
        slot: str,
        kind: ActivityKind,
        summary: str,
        payload: Mapping[str, Any] | Any = None,
        idempotency_key: str | None = None,
        timestamp: str | None = None,
    ) -> ActivityEvent:
        """Append and broadcast an ``ActivityEvent``; idempotent when ``idempotency_key`` is set."""
        if idempotency_key is not None and idempotency_key in self._by_key:
            return self._by_key[idempotency_key]

        if payload is None:
            payload_dict: dict[str, Any] = {}
        elif hasattr(payload, "to_dict"):
            payload_dict = dict(payload.to_dict())
        elif isinstance(payload, Mapping):
            payload_dict = copy.deepcopy(dict(payload))
        else:
            raise TypeError(
                f"Unsupported ActivityEvent payload type: {type(payload)!r}"
            )

        event = ActivityEvent(
            event_id=self._next_id,
            run_id=self._run_id,
            slot=slot,
            kind=kind,
            summary=summary,
            payload=payload_dict,
            timestamp=_utc_now_iso() if timestamp is None else timestamp,
            idempotency_key=idempotency_key,
        )
        self._next_id += 1
        self._events.append(event)
        if idempotency_key is not None:
            self._by_key[idempotency_key] = event

        if len(self._events) > self._max_events:
            overflow = len(self._events) - self._max_events
            evicted = self._events[:overflow]
            del self._events[:overflow]
            self._dropped_count += overflow
            for old in evicted:
                if old.idempotency_key is not None:
                    self._by_key.pop(old.idempotency_key, None)

        for listener in tuple(self._listeners):
            listener(event)

        return event

    def since(
        self,
        since_event_id: int = 0,
        *,
        kinds: Collection[ActivityKind] | None = None,
        limit: int | None = None,
    ) -> tuple[ActivityEvent, ...]:
        """Return ordered events strictly after ``since_event_id`` with optional kind filter."""
        if since_event_id < 0:
            raise ValueError("since_event_id must be >= 0")
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1 when provided")

        kind_set = set(kinds) if kinds is not None else None
        results: list[ActivityEvent] = []
        for event in self._events:
            if event.event_id <= since_event_id:
                continue
            if kind_set is not None and event.kind not in kind_set:
                continue
            results.append(event)
            if limit is not None and len(results) >= limit:
                break
        return tuple(results)
