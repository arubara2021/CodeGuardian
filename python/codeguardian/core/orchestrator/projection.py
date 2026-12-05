"""Lightweight run projections and incremental RFC 6902 state deltas."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

__all__ = [
    "CostProjection",
    "PatchOp",
    "ProgressProjection",
    "ProjectionTracker",
    "RunProjection",
    "RunStatus",
    "SlotProjection",
    "SlotStatus",
    "StateDelta",
    "VerifierAttemptProjection",
    "apply_state_delta",
    "compute_state_delta",
    "sanitize_projection_value",
]

RunStatus = Literal[
    "idle",
    "running",
    "paused",
    "interrupted",
    "completed",
    "failed",
    "stopped",
]

SlotStatus = Literal[
    "pending",
    "running",
    "completed",
    "failed",
    "skipped",
    "cancelled",
]

PatchOperation = Literal["add", "remove", "replace"]

_FORBIDDEN_BLOB_KEYS: frozenset[str] = frozenset(
    {
        "cpg_bytes",
        "raw_bytes",
        "ast_bytes",
        "graph_bytes",
        "binary_payload",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _assert_no_binary_blobs(value: Any, path: str = "$") -> None:
    """Reject raw bytes or forbidden graph-blob keys from projections."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(f"Binary payload is forbidden in RunProjection at {path}")
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            if key_str in _FORBIDDEN_BLOB_KEYS:
                raise ValueError(f"Forbidden heavy artifact key '{key_str}' at {path}")
            _assert_no_binary_blobs(v, f"{path}.{key_str}")
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for idx, item in enumerate(value):
            _assert_no_binary_blobs(item, f"{path}[{idx}]")


def sanitize_projection_value(value: Any) -> Any:
    """Recursively strip forbidden heavy artifact keys and binary payloads."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str in _FORBIDDEN_BLOB_KEYS:
                continue
            if isinstance(v, (bytes, bytearray, memoryview)):
                continue
            cleaned[key_str] = sanitize_projection_value(v)
        return cleaned
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            sanitize_projection_value(item)
            for item in value
            if not isinstance(item, (bytes, bytearray, memoryview))
        ]
    return value


@dataclass(frozen=True, slots=True)
class SlotProjection:
    """Serializable summary of a single pipeline slot."""

    name: str
    group: str = "default"
    status: SlotStatus = "pending"
    attempt: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    summary: str = ""
    error_code: str | None = None
    suggested_action: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "group": self.group,
            "status": self.status,
            "attempt": self.attempt,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "summary": self.summary,
            "error_code": self.error_code,
            "suggested_action": self.suggested_action,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SlotProjection:
        return cls(
            name=str(data["name"]),
            group=str(data.get("group", "default")),
            status=data.get("status", "pending"),
            attempt=int(data.get("attempt", 0)),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            duration_ms=int(data["duration_ms"])
            if data.get("duration_ms") is not None
            else None,
            summary=str(data.get("summary", "")),
            error_code=data.get("error_code"),
            suggested_action=data.get("suggested_action"),
        )


@dataclass(frozen=True, slots=True)
class VerifierAttemptProjection:
    """Single verifier verdict record preserved across all retry attempts."""

    attempt: int
    verifier: str
    verdict: str
    reason: str = ""
    timestamp: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "verifier": self.verifier,
            "verdict": self.verdict,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerifierAttemptProjection:
        return cls(
            attempt=int(data["attempt"]),
            verifier=str(data["verifier"]),
            verdict=str(data["verdict"]),
            reason=str(data.get("reason", "")),
            timestamp=str(data.get("timestamp", _utc_now_iso())),
        )


@dataclass(frozen=True, slots=True)
class CostProjection:
    """Live cost projection distinguishing pending spend from settled zero."""

    status: Literal["pending", "settled"] = "pending"
    total_cost_usd: float | None = None
    by_role: dict[str, float] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    budget_usd: float | None = None
    budget_remaining_usd: float | None = None
    # Call counts travel with the projection so a client can tell a run that
    # is still in flight from a run whose model calls carry no price. Without
    # them, "pending" is the only available word for both, and an unpriced
    # local run would have to be rendered as a fabricated $0.00.
    settled_calls: int = 0
    unpriced_calls: int = 0

    def __post_init__(self) -> None:
        if self.settled_calls < 0 or self.unpriced_calls < 0:
            raise ValueError("CostProjection call counts must be non-negative")
        if self.status == "pending" and self.total_cost_usd is not None:
            raise ValueError(
                "CostProjection with status='pending' must have total_cost_usd=None"
            )
        if self.status == "settled" and self.total_cost_usd is None:
            raise ValueError(
                "CostProjection with status='settled' requires total_cost_usd"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "total_cost_usd": self.total_cost_usd,
            "by_role": dict(self.by_role),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "budget_usd": self.budget_usd,
            "budget_remaining_usd": self.budget_remaining_usd,
            "settled_calls": self.settled_calls,
            "unpriced_calls": self.unpriced_calls,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CostProjection:
        status: Literal["pending", "settled"] = data.get("status", "pending")
        raw_total = data.get("total_cost_usd")
        total = float(raw_total) if raw_total is not None else None
        raw_budget = data.get("budget_usd")
        budget = float(raw_budget) if raw_budget is not None else None
        raw_rem = data.get("budget_remaining_usd")
        remaining = float(raw_rem) if raw_rem is not None else None
        by_role_raw = data.get("by_role") or {}
        by_role = {str(k): float(v) for k, v in by_role_raw.items()}
        return cls(
            status=status,
            total_cost_usd=total,
            by_role=by_role,
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            cached_tokens=int(data.get("cached_tokens", 0)),
            budget_usd=budget,
            budget_remaining_usd=remaining,
            settled_calls=int(data.get("settled_calls", 0)),
            unpriced_calls=int(data.get("unpriced_calls", 0)),
        )


@dataclass(frozen=True, slots=True)
class ProgressProjection:
    """Honest progress metrics with explicit 100% denominator and estimation flag."""

    completed_units: int = 0
    total_units: int = 0
    unit_label: str = "phases"
    percent: float | None = None
    phase_elapsed_ms: int = 0
    phase_estimated_ms: int | None = None
    estimating: bool = True

    def __post_init__(self) -> None:
        if self.completed_units < 0 or self.total_units < 0:
            raise ValueError("Progress units must be non-negative")
        if self.estimating and self.percent is not None:
            raise ValueError(
                "ProgressProjection with estimating=True must have percent=None"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "completed_units": self.completed_units,
            "total_units": self.total_units,
            "unit_label": self.unit_label,
            "percent": self.percent,
            "phase_elapsed_ms": self.phase_elapsed_ms,
            "phase_estimated_ms": self.phase_estimated_ms,
            "estimating": self.estimating,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProgressProjection:
        estimating = bool(data.get("estimating", True))
        raw_pct = data.get("percent")
        percent = None if estimating or raw_pct is None else float(raw_pct)
        raw_est = data.get("phase_estimated_ms")
        estimated_ms = int(raw_est) if raw_est is not None else None
        return cls(
            completed_units=int(data.get("completed_units", 0)),
            total_units=int(data.get("total_units", 0)),
            unit_label=str(data.get("unit_label", "phases")),
            percent=percent,
            phase_elapsed_ms=int(data.get("phase_elapsed_ms", 0)),
            phase_estimated_ms=estimated_ms,
            estimating=estimating,
        )


@dataclass(frozen=True, slots=True)
class RunProjection:
    """Self-contained, lightweight run state snapshot excluding heavy binary artifacts."""

    run_id: str
    seq: int = 0
    status: RunStatus = "idle"
    active_slot: str | None = None
    slots: tuple[SlotProjection, ...] = ()
    verifier_history: tuple[VerifierAttemptProjection, ...] = ()
    pending_interrupt: dict[str, Any] | None = None
    cost: CostProjection = field(default_factory=CostProjection)
    progress: ProgressProjection = field(default_factory=ProgressProjection)
    audit_head: str | None = None
    audit_verified: bool = True
    audit_warning: str | None = None
    error: dict[str, Any] | None = None
    updated_at: str = field(default_factory=_utc_now_iso)

    def __post_init__(self) -> None:
        if self.seq < 0:
            raise ValueError("RunProjection.seq must be non-negative")
        if self.pending_interrupt is not None:
            _assert_no_binary_blobs(self.pending_interrupt, "$.pending_interrupt")
        if self.error is not None:
            _assert_no_binary_blobs(self.error, "$.error")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "seq": self.seq,
            "status": self.status,
            "active_slot": self.active_slot,
            "slots": [slot.to_dict() for slot in self.slots],
            "verifier_history": [item.to_dict() for item in self.verifier_history],
            "pending_interrupt": copy.deepcopy(self.pending_interrupt),
            "cost": self.cost.to_dict(),
            "progress": self.progress.to_dict(),
            "audit_head": self.audit_head,
            "audit_verified": self.audit_verified,
            "audit_warning": self.audit_warning,
            "error": copy.deepcopy(self.error),
            "updated_at": self.updated_at,
        }
        _assert_no_binary_blobs(payload)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunProjection:
        _assert_no_binary_blobs(data)
        slots = tuple(SlotProjection.from_dict(item) for item in data.get("slots", ()))
        verifiers = tuple(
            VerifierAttemptProjection.from_dict(item)
            for item in data.get("verifier_history", ())
        )
        cost_data = data.get("cost")
        cost = (
            CostProjection.from_dict(cost_data)
            if cost_data is not None
            else CostProjection()
        )
        progress_data = data.get("progress")
        progress = (
            ProgressProjection.from_dict(progress_data)
            if progress_data is not None
            else ProgressProjection()
        )
        pending = data.get("pending_interrupt")
        err = data.get("error")
        return cls(
            run_id=str(data["run_id"]),
            seq=int(data.get("seq", 0)),
            status=data.get("status", "idle"),
            active_slot=data.get("active_slot"),
            slots=slots,
            verifier_history=verifiers,
            pending_interrupt=copy.deepcopy(dict(pending))
            if pending is not None
            else None,
            cost=cost,
            progress=progress,
            audit_head=data.get("audit_head"),
            audit_verified=bool(data.get("audit_verified", True)),
            audit_warning=data.get("audit_warning"),
            error=copy.deepcopy(dict(err)) if err is not None else None,
            updated_at=str(data.get("updated_at", _utc_now_iso())),
        )


@dataclass(frozen=True, slots=True)
class PatchOp:
    """Single RFC 6902 JSON Patch operation."""

    op: PatchOperation
    path: str
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        if self.op == "remove":
            return {"op": self.op, "path": self.path}
        return {"op": self.op, "path": self.path, "value": copy.deepcopy(self.value)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PatchOp:
        op: PatchOperation = data["op"]
        return cls(
            op=op,
            path=str(data["path"]),
            value=copy.deepcopy(data.get("value")),
        )


@dataclass(frozen=True, slots=True)
class StateDelta:
    """Ordered incremental patch transitioning a RunProjection from ``from_seq`` to ``to_seq``."""

    run_id: str
    from_seq: int
    to_seq: int
    ops: tuple[PatchOp, ...]
    timestamp: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "from_seq": self.from_seq,
            "to_seq": self.to_seq,
            "ops": [op.to_dict() for op in self.ops],
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StateDelta:
        return cls(
            run_id=str(data["run_id"]),
            from_seq=int(data["from_seq"]),
            to_seq=int(data["to_seq"]),
            ops=tuple(PatchOp.from_dict(item) for item in data.get("ops", ())),
            timestamp=str(data.get("timestamp", _utc_now_iso())),
        )


def _escape_pointer(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _unescape_pointer(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _diff_values(old: Any, new: Any, path: str, ops: list[PatchOp]) -> None:
    if type(old) is not type(new):
        ops.append(PatchOp(op="replace", path=path, value=copy.deepcopy(new)))
        return

    if isinstance(old, Mapping):
        old_keys = set(old.keys())
        new_keys = set(new.keys())
        for key in sorted(old_keys - new_keys):
            ops.append(PatchOp(op="remove", path=f"{path}/{_escape_pointer(str(key))}"))
        for key in sorted(new_keys - old_keys):
            ops.append(
                PatchOp(
                    op="add",
                    path=f"{path}/{_escape_pointer(str(key))}",
                    value=copy.deepcopy(new[key]),
                )
            )
        for key in sorted(old_keys & new_keys):
            _diff_values(old[key], new[key], f"{path}/{_escape_pointer(str(key))}", ops)
        return

    if isinstance(old, list):
        if len(old) != len(new):
            ops.append(PatchOp(op="replace", path=path, value=copy.deepcopy(new)))
            return
        for idx, (old_item, new_item) in enumerate(zip(old, new, strict=True)):
            _diff_values(old_item, new_item, f"{path}/{idx}", ops)
        return

    if old != new:
        ops.append(PatchOp(op="replace", path=path, value=copy.deepcopy(new)))


def compute_state_delta(previous: RunProjection, current: RunProjection) -> StateDelta:
    """Compute an RFC 6902 ``StateDelta`` from ``previous`` to ``current``."""
    if previous.run_id != current.run_id:
        raise ValueError(
            f"Cannot diff projections across runs: {previous.run_id!r} != {current.run_id!r}"
        )
    if current.seq != previous.seq + 1:
        raise ValueError(
            f"StateDelta requires monotonic +1 seq transition: {previous.seq} -> {current.seq}"
        )

    old_doc = previous.to_dict()
    new_doc = current.to_dict()
    ops: list[PatchOp] = []
    _diff_values(old_doc, new_doc, "", ops)
    return StateDelta(
        run_id=current.run_id,
        from_seq=previous.seq,
        to_seq=current.seq,
        ops=tuple(ops),
        timestamp=current.updated_at,
    )


def _apply_patch_op(doc: dict[str, Any], op: PatchOp) -> None:
    if not op.path.startswith("/"):
        raise ValueError(f"Invalid JSON pointer path: {op.path!r}")
    parts = [_unescape_pointer(part) for part in op.path.lstrip("/").split("/")]
    target: Any = doc
    for part in parts[:-1]:
        if isinstance(target, list):
            target = target[int(part)]
        else:
            target = target[part]

    leaf = parts[-1]
    if isinstance(target, list):
        idx = int(leaf)
        if op.op == "remove":
            target.pop(idx)
        elif op.op == "add":
            target.insert(idx, copy.deepcopy(op.value))
        else:
            target[idx] = copy.deepcopy(op.value)
        return

    if op.op == "remove":
        del target[leaf]
    else:
        target[leaf] = copy.deepcopy(op.value)


def apply_state_delta(projection: RunProjection, delta: StateDelta) -> RunProjection:
    """Apply an ordered ``StateDelta`` to ``projection`` and return the updated snapshot."""
    if projection.run_id != delta.run_id:
        raise ValueError(
            f"StateDelta run_id {delta.run_id!r} does not match projection {projection.run_id!r}"
        )
    if projection.seq != delta.from_seq:
        raise ValueError(
            f"StateDelta sequence mismatch: expected from_seq={projection.seq}, got {delta.from_seq}"
        )
    doc = projection.to_dict()
    for op in delta.ops:
        _apply_patch_op(doc, op)
    updated = RunProjection.from_dict(doc)
    if updated.seq != delta.to_seq:
        raise ValueError(
            f"Resulting projection seq {updated.seq} does not match delta.to_seq {delta.to_seq}"
        )
    return updated


class ProjectionTracker:
    """Stateful helper managing monotonic ``RunProjection`` snapshots and ``StateDelta`` history."""

    def __init__(self, initial: RunProjection, *, max_deltas: int = 512) -> None:
        if max_deltas < 1:
            raise ValueError("max_deltas must be >= 1")
        self._current = initial
        self._max_deltas = max_deltas
        self._deltas: list[StateDelta] = []

    @property
    def current(self) -> RunProjection:
        return self._current

    @property
    def deltas(self) -> tuple[StateDelta, ...]:
        return tuple(self._deltas)

    def advance(
        self,
        *,
        status: RunStatus | None = None,
        active_slot: str | None | object = ...,
        slots: tuple[SlotProjection, ...] | None = None,
        verifier_history: tuple[VerifierAttemptProjection, ...] | None = None,
        pending_interrupt: dict[str, Any] | None | object = ...,
        cost: CostProjection | None = None,
        progress: ProgressProjection | None = None,
        audit_head: str | None | object = ...,
        audit_verified: bool | None = None,
        audit_warning: str | None | object = ...,
        error: dict[str, Any] | None | object = ...,
        updated_at: str | None = None,
    ) -> tuple[RunProjection, StateDelta]:
        """Advance state by one sequence step and return ``(next_projection, delta)``."""
        prev = self._current
        next_proj = RunProjection(
            run_id=prev.run_id,
            seq=prev.seq + 1,
            status=prev.status if status is None else status,
            active_slot=prev.active_slot if active_slot is ... else active_slot,  # type: ignore[arg-type]
            slots=prev.slots if slots is None else slots,
            verifier_history=(
                prev.verifier_history if verifier_history is None else verifier_history
            ),
            pending_interrupt=(
                prev.pending_interrupt
                if pending_interrupt is ...
                else pending_interrupt  # type: ignore[arg-type]
            ),
            cost=prev.cost if cost is None else cost,
            progress=prev.progress if progress is None else progress,
            audit_head=prev.audit_head if audit_head is ... else audit_head,  # type: ignore[arg-type]
            audit_verified=prev.audit_verified
            if audit_verified is None
            else audit_verified,
            audit_warning=(
                prev.audit_warning if audit_warning is ... else audit_warning  # type: ignore[arg-type]
            ),
            error=prev.error if error is ... else error,  # type: ignore[arg-type]
            updated_at=_utc_now_iso() if updated_at is None else updated_at,
        )
        delta = compute_state_delta(prev, next_proj)
        self._current = next_proj
        self._deltas.append(delta)
        if len(self._deltas) > self._max_deltas:
            del self._deltas[: len(self._deltas) - self._max_deltas]
        return next_proj, delta

    def deltas_since(self, since_seq: int) -> tuple[StateDelta, ...]:
        """Return buffered deltas with ``to_seq > since_seq`` in ascending order."""
        return tuple(d for d in self._deltas if d.to_seq > since_seq)
