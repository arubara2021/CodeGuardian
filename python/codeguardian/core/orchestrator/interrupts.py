"""Unified human-in-the-loop interrupt and resume decision state machine."""

from __future__ import annotations

import copy
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from codeguardian.core.orchestrator.projection import sanitize_projection_value

__all__ = [
    "InterruptAlreadyResolvedError",
    "InterruptError",
    "InterruptExpiredError",
    "InterruptKind",
    "InterruptListener",
    "InterruptManager",
    "InterruptOption",
    "InterruptStatus",
    "InvalidInterruptDecisionError",
    "PendingInterrupt",
    "ResumeDecision",
    "create_clarification_interrupt",
    "create_patch_consent_interrupt",
    "create_risk_approval_interrupt",
]

InterruptKind = Literal[
    "clarification",
    "risk_approval",
    "patch_consent",
]

InterruptStatus = Literal[
    "pending",
    "resolved",
    "expired",
    "cancelled",
]

InterruptListener = Callable[["PendingInterrupt"], None]

_FORBIDDEN_BLOB_KEYS: frozenset[str] = frozenset(
    {
        "cpg_bytes",
        "raw_bytes",
        "ast_bytes",
        "graph_bytes",
        "binary_payload",
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_iso_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _assert_clean_payload(value: Any, path: str = "$") -> None:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(f"Binary payload is forbidden in interrupt data at {path}")
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            if key_str in _FORBIDDEN_BLOB_KEYS:
                raise ValueError(f"Forbidden heavy artifact key '{key_str}' at {path}")
            _assert_clean_payload(v, f"{path}.{key_str}")
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for idx, item in enumerate(value):
            _assert_clean_payload(item, f"{path}[{idx}]")


class InterruptError(ValueError):
    """Base domain error for invalid interrupt lifecycle or resolution operations."""


class InterruptNotFoundError(InterruptError):
    """Raised when referencing an unknown ``interrupt_id``."""


class InterruptAlreadyResolvedError(InterruptError):
    """Raised when attempting to resolve an interrupt that is no longer pending."""


class InterruptExpiredError(InterruptError):
    """Raised when attempting to resolve an interrupt past its ``expires_at`` deadline."""


class InvalidInterruptDecisionError(InterruptError):
    """Raised when a ``ResumeDecision`` violates option constraints or input requirements."""


@dataclass(frozen=True, slots=True)
class InterruptOption:
    """Declarative operator action choice rendered uniformly across all clients."""

    id: str
    label: str
    description: str = ""
    requires_input: bool = False
    is_destructive: bool = False

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise ValueError("InterruptOption.id must be non-empty")
        if not self.label.strip():
            raise ValueError("InterruptOption.label must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "requires_input": self.requires_input,
            "is_destructive": self.is_destructive,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InterruptOption:
        return cls(
            id=str(data["id"]),
            label=str(data["label"]),
            description=str(data.get("description", "")),
            requires_input=bool(data.get("requires_input", False)),
            is_destructive=bool(data.get("is_destructive", False)),
        )


@dataclass(frozen=True, slots=True)
class ResumeDecision:
    """Correlated operator response resolving an active ``PendingInterrupt``."""

    interrupt_id: str
    decision: str
    payload: dict[str, Any] = field(default_factory=dict)
    decided_by: str = "user"
    decided_at: str = field(default_factory=_utc_now_iso)
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if not self.interrupt_id.strip():
            raise ValueError("ResumeDecision.interrupt_id must be non-empty")
        if not self.decision.strip():
            raise ValueError("ResumeDecision.decision must be non-empty")
        if not self.decided_by.strip():
            raise ValueError("ResumeDecision.decided_by must be non-empty")
        _assert_clean_payload(self.payload, "$.payload")

    def to_dict(self) -> dict[str, Any]:
        return {
            "interrupt_id": self.interrupt_id,
            "decision": self.decision,
            "payload": copy.deepcopy(self.payload),
            "decided_by": self.decided_by,
            "decided_at": self.decided_at,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ResumeDecision:
        raw_payload = data.get("payload") or {}
        _assert_clean_payload(raw_payload, "$.payload")
        return cls(
            interrupt_id=str(data["interrupt_id"]),
            decision=str(data["decision"]),
            payload=copy.deepcopy(dict(raw_payload)),
            decided_by=str(data.get("decided_by", "user")),
            decided_at=str(data.get("decided_at", _utc_now_iso())),
            idempotency_key=(
                str(data["idempotency_key"])
                if data.get("idempotency_key") is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class PendingInterrupt:
    """Unified human-in-the-loop pause descriptor embedded in ``RunProjection``."""

    interrupt_id: str
    run_id: str
    slot: str
    kind: InterruptKind
    title: str
    summary: str
    options: tuple[InterruptOption, ...]
    payload: dict[str, Any] = field(default_factory=dict)
    default_action: str | None = None
    status: InterruptStatus = "pending"
    created_at: str = field(default_factory=_utc_now_iso)
    expires_at: str | None = None
    resolution: ResumeDecision | None = None

    def __post_init__(self) -> None:
        if not self.interrupt_id.strip():
            raise ValueError("PendingInterrupt.interrupt_id must be non-empty")
        if not self.run_id.strip():
            raise ValueError("PendingInterrupt.run_id must be non-empty")
        if not self.slot.strip():
            raise ValueError("PendingInterrupt.slot must be non-empty")
        if not self.title.strip():
            raise ValueError("PendingInterrupt.title must be non-empty")
        if not self.summary.strip():
            raise ValueError("PendingInterrupt.summary must be non-empty")
        if not self.options:
            raise ValueError(
                "PendingInterrupt.options must contain at least one option"
            )

        option_ids = [opt.id for opt in self.options]
        if len(set(option_ids)) != len(option_ids):
            raise ValueError("PendingInterrupt.options must have unique option IDs")
        if self.default_action is not None and self.default_action not in option_ids:
            raise ValueError(
                f"default_action {self.default_action!r} is not in options {option_ids!r}"
            )
        if self.expires_at is not None:
            _parse_iso_utc(self.expires_at)
        _assert_clean_payload(self.payload, "$.payload")

    def option_map(self) -> dict[str, InterruptOption]:
        return {opt.id: opt for opt in self.options}

    def is_expired(self, *, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        ref = _utc_now() if now is None else now
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)
        return ref >= _parse_iso_utc(self.expires_at)

    def to_projection_dict(self) -> dict[str, Any]:
        """Serialize compactly for embedding into ``RunProjection.pending_interrupt``."""
        return {
            "interrupt_id": self.interrupt_id,
            "run_id": self.run_id,
            "slot": self.slot,
            "kind": self.kind,
            "title": self.title,
            "summary": self.summary,
            "payload": copy.deepcopy(self.payload),
            "options": [opt.to_dict() for opt in self.options],
            "default_action": self.default_action,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.to_projection_dict()
        data["resolution"] = (
            self.resolution.to_dict() if self.resolution is not None else None
        )
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PendingInterrupt:
        raw_payload = data.get("payload") or {}
        _assert_clean_payload(raw_payload, "$.payload")
        options = tuple(
            InterruptOption.from_dict(item) for item in data.get("options", ())
        )
        res_raw = data.get("resolution")
        resolution = ResumeDecision.from_dict(res_raw) if res_raw is not None else None
        return cls(
            interrupt_id=str(data["interrupt_id"]),
            run_id=str(data["run_id"]),
            slot=str(data["slot"]),
            kind=data["kind"],
            title=str(data["title"]),
            summary=str(data["summary"]),
            options=options,
            payload=copy.deepcopy(dict(raw_payload)),
            default_action=(
                str(data["default_action"])
                if data.get("default_action") is not None
                else None
            ),
            status=data.get("status", "pending"),
            created_at=str(data.get("created_at", _utc_now_iso())),
            expires_at=str(data["expires_at"])
            if data.get("expires_at") is not None
            else None,
            resolution=resolution,
        )


def create_clarification_interrupt(
    *,
    run_id: str,
    slot: str = "analyst",
    question: str,
    rationale: str,
    choices: Sequence[InterruptOption] | None = None,
    context: Mapping[str, Any] | None = None,
    interrupt_id: str | None = None,
    expires_at: str | None = None,
) -> PendingInterrupt:
    """Build a standardized clarification interrupt (replacing ad-hoc ``needs_input``)."""
    resolved_options = (
        tuple(choices)
        if choices
        else (
            InterruptOption(
                id="clarify",
                label="Provide Clarification",
                description="Answer the question in payload.answer and continue analysis.",
                requires_input=True,
            ),
            InterruptOption(
                id="abort",
                label="Abort Run",
                description="Stop the run without modifying workspace files.",
                is_destructive=True,
            ),
        )
    )
    clean_ctx = sanitize_projection_value(dict(context or {}))
    clean_ctx["question"] = question
    return PendingInterrupt(
        interrupt_id=interrupt_id or f"int-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        slot=slot,
        kind="clarification",
        title=question,
        summary=rationale,
        options=resolved_options,
        payload=clean_ctx,
        default_action="abort",
        expires_at=expires_at,
    )


def create_risk_approval_interrupt(
    *,
    run_id: str,
    slot: str,
    target_symbol: str,
    risk_band: str,
    rationale: str,
    blast_radius: Mapping[str, Any] | None = None,
    interrupt_id: str | None = None,
    expires_at: str | None = None,
) -> PendingInterrupt:
    """Build a standardized risk-gate approval interrupt (for ``block``-band operations)."""
    clean_payload = sanitize_projection_value(
        {
            "target_symbol": target_symbol,
            "risk_band": risk_band,
            "blast_radius": dict(blast_radius or {}),
        }
    )
    return PendingInterrupt(
        interrupt_id=interrupt_id or f"int-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        slot=slot,
        kind="risk_approval",
        title=f"Approve {risk_band}-band operation on {target_symbol}",
        summary=rationale,
        options=(
            InterruptOption(
                id="approve",
                label="Approve & Continue",
                description="Authorize execution for this risk-gated target.",
            ),
            InterruptOption(
                id="reject",
                label="Reject & Roll Back",
                description="Deny execution and leave workspace untouched.",
                is_destructive=True,
            ),
        ),
        payload=clean_payload,
        default_action="reject",
        expires_at=expires_at,
    )


def create_patch_consent_interrupt(
    *,
    run_id: str,
    slot: str = "apply",
    files_changed: Sequence[str],
    diff_summary: str,
    diff_preview: str = "",
    interrupt_id: str | None = None,
    expires_at: str | None = None,
) -> PendingInterrupt:
    """Build a standardized workspace patch consent interrupt before writing files."""
    clean_payload = sanitize_projection_value(
        {
            "files_changed": [str(path) for path in files_changed],
            "diff_summary": diff_summary,
            "diff_preview": diff_preview,
        }
    )
    return PendingInterrupt(
        interrupt_id=interrupt_id or f"int-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        slot=slot,
        kind="patch_consent",
        title=f"Apply verified patch to {len(files_changed)} file(s)",
        summary=diff_summary,
        options=(
            InterruptOption(
                id="apply",
                label="Apply Patch",
                description="Write verified changes to the target workspace.",
            ),
            InterruptOption(
                id="decline",
                label="Decline Patch",
                description="Keep verified diff in history without modifying workspace.",
            ),
        ),
        payload=clean_payload,
        default_action="decline",
        expires_at=expires_at,
    )


class InterruptManager:
    """Thread-safe cooperative interrupt state machine with single-resolution safety."""

    def __init__(self, run_id: str) -> None:
        if not run_id.strip():
            raise ValueError("InterruptManager.run_id must be non-empty")
        self._run_id = run_id
        self._lock = threading.RLock()
        self._history: list[PendingInterrupt] = []
        self._by_id: dict[str, int] = {}
        self._active_id: str | None = None
        self._decisions_by_key: dict[str, ResumeDecision] = {}
        self._listeners: list[InterruptListener] = []

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def active(self) -> PendingInterrupt | None:
        with self._lock:
            if self._active_id is None:
                return None
            return self._history[self._by_id[self._active_id]]

    @property
    def history(self) -> tuple[PendingInterrupt, ...]:
        with self._lock:
            return tuple(self._history)

    def subscribe(self, listener: InterruptListener) -> Callable[[], None]:
        """Register a synchronous listener notified on interrupt creation or transition."""
        with self._lock:
            self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return _unsubscribe

    def get(self, interrupt_id: str) -> PendingInterrupt:
        with self._lock:
            idx = self._by_id.get(interrupt_id)
            if idx is None:
                raise InterruptNotFoundError(f"Unknown interrupt_id: {interrupt_id!r}")
            return self._history[idx]

    def raise_interrupt(self, interrupt: PendingInterrupt) -> PendingInterrupt:
        """Activate a new ``PendingInterrupt``; rejects concurrent pending interrupts."""
        if interrupt.run_id != self._run_id:
            raise InterruptError(
                f"Interrupt run_id {interrupt.run_id!r} does not match manager {self._run_id!r}"
            )
        if interrupt.status != "pending":
            raise InterruptError(
                f"New interrupt must start with status='pending', got {interrupt.status!r}"
            )

        with self._lock:
            if self._active_id is not None:
                raise InterruptError(
                    f"Cannot raise interrupt {interrupt.interrupt_id!r} while "
                    f"{self._active_id!r} is still pending"
                )
            if interrupt.interrupt_id in self._by_id:
                raise InterruptError(
                    f"Duplicate interrupt_id: {interrupt.interrupt_id!r}"
                )

            idx = len(self._history)
            self._history.append(interrupt)
            self._by_id[interrupt.interrupt_id] = idx
            self._active_id = interrupt.interrupt_id
            listeners = tuple(self._listeners)

        for listener in listeners:
            listener(interrupt)
        return interrupt

    def resolve(
        self,
        decision: ResumeDecision,
        *,
        now: datetime | None = None,
    ) -> PendingInterrupt:
        """Resolve an active ``PendingInterrupt`` once; enforces option and expiry rules."""
        with self._lock:
            if (
                decision.idempotency_key is not None
                and decision.idempotency_key in self._decisions_by_key
            ):
                prior = self._decisions_by_key[decision.idempotency_key]
                if prior.interrupt_id == decision.interrupt_id:
                    return self.get(decision.interrupt_id)

            idx = self._by_id.get(decision.interrupt_id)
            if idx is None:
                raise InterruptNotFoundError(
                    f"Unknown interrupt_id: {decision.interrupt_id!r}"
                )

            current = self._history[idx]
            if current.status != "pending":
                raise InterruptAlreadyResolvedError(
                    f"Interrupt {current.interrupt_id!r} is already {current.status!r}"
                )

            if current.is_expired(now=now):
                expired = PendingInterrupt(
                    interrupt_id=current.interrupt_id,
                    run_id=current.run_id,
                    slot=current.slot,
                    kind=current.kind,
                    title=current.title,
                    summary=current.summary,
                    options=current.options,
                    payload=current.payload,
                    default_action=current.default_action,
                    status="expired",
                    created_at=current.created_at,
                    expires_at=current.expires_at,
                    resolution=None,
                )
                self._history[idx] = expired
                if self._active_id == current.interrupt_id:
                    self._active_id = None
                raise InterruptExpiredError(
                    f"Interrupt {current.interrupt_id!r} expired at {current.expires_at}"
                )

            options = current.option_map()
            chosen = options.get(decision.decision)
            if chosen is None:
                raise InvalidInterruptDecisionError(
                    f"Decision {decision.decision!r} is not valid for interrupt "
                    f"{current.interrupt_id!r}; expected one of {sorted(options)}"
                )

            if chosen.requires_input and not decision.payload:
                raise InvalidInterruptDecisionError(
                    f"Decision {decision.decision!r} requires non-empty input payload"
                )

            resolved = PendingInterrupt(
                interrupt_id=current.interrupt_id,
                run_id=current.run_id,
                slot=current.slot,
                kind=current.kind,
                title=current.title,
                summary=current.summary,
                options=current.options,
                payload=current.payload,
                default_action=current.default_action,
                status="resolved",
                created_at=current.created_at,
                expires_at=current.expires_at,
                resolution=decision,
            )
            self._history[idx] = resolved
            if self._active_id == current.interrupt_id:
                self._active_id = None
            if decision.idempotency_key is not None:
                self._decisions_by_key[decision.idempotency_key] = decision
            listeners = tuple(self._listeners)

        for listener in listeners:
            listener(resolved)
        return resolved

    def expire_due(self, *, now: datetime | None = None) -> PendingInterrupt | None:
        """Transition the active interrupt to ``expired`` if past its ``expires_at`` deadline."""
        with self._lock:
            if self._active_id is None:
                return None
            idx = self._by_id[self._active_id]
            current = self._history[idx]
            if not current.is_expired(now=now):
                return None
            expired = PendingInterrupt(
                interrupt_id=current.interrupt_id,
                run_id=current.run_id,
                slot=current.slot,
                kind=current.kind,
                title=current.title,
                summary=current.summary,
                options=current.options,
                payload=current.payload,
                default_action=current.default_action,
                status="expired",
                created_at=current.created_at,
                expires_at=current.expires_at,
                resolution=None,
            )
            self._history[idx] = expired
            self._active_id = None
            listeners = tuple(self._listeners)

        for listener in listeners:
            listener(expired)
        return expired

    def cancel_active(self, *, reason: str = "cancelled") -> PendingInterrupt | None:
        """Cancel the active pending interrupt when its slot or run is cancelled."""
        with self._lock:
            if self._active_id is None:
                return None
            idx = self._by_id[self._active_id]
            current = self._history[idx]
            updated_payload = dict(current.payload)
            updated_payload["cancel_reason"] = reason
            cancelled = PendingInterrupt(
                interrupt_id=current.interrupt_id,
                run_id=current.run_id,
                slot=current.slot,
                kind=current.kind,
                title=current.title,
                summary=current.summary,
                options=current.options,
                payload=updated_payload,
                default_action=current.default_action,
                status="cancelled",
                created_at=current.created_at,
                expires_at=current.expires_at,
                resolution=None,
            )
            self._history[idx] = cancelled
            self._active_id = None
            listeners = tuple(self._listeners)

        for listener in listeners:
            listener(cancelled)
        return cancelled

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "run_id": self._run_id,
                "active_id": self._active_id,
                "history": [item.to_dict() for item in self._history],
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InterruptManager:
        manager = cls(run_id=str(data["run_id"]))
        for item in data.get("history", ()):
            interrupt = PendingInterrupt.from_dict(item)
            idx = len(manager._history)
            manager._history.append(interrupt)
            manager._by_id[interrupt.interrupt_id] = idx
            if interrupt.status == "pending":
                manager._active_id = interrupt.interrupt_id
            if (
                interrupt.resolution is not None
                and interrupt.resolution.idempotency_key is not None
            ):
                manager._decisions_by_key[interrupt.resolution.idempotency_key] = (
                    interrupt.resolution
                )
        return manager
