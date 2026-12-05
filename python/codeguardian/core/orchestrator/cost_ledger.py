"""Live monotonic cost and token accounting ledger for CodeGuardian runs."""

from __future__ import annotations

import copy
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from codeguardian.core.orchestrator.projection import CostProjection

__all__ = [
    "CostEntry",
    "CostLedger",
    "CostListener",
    "RoleCostBreakdown",
]

CostListener = Callable[[CostProjection], None]

_USD_QUANTUM = Decimal("0.00000001")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _to_decimal_usd(value: float | Decimal, *, label: str) -> Decimal:
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise ValueError(f"{label} must be finite, got {value!r}")
        dec = Decimal(str(value))
    else:
        raise TypeError(f"{label} must be a float or Decimal, got {type(value)!r}")

    if dec < Decimal(0):
        raise ValueError(f"{label} must be non-negative, got {dec}")
    return dec


def _to_float_usd(value: Decimal) -> float:
    return float(value.quantize(_USD_QUANTUM, rounding=ROUND_HALF_UP))


def _validate_non_negative_int(value: int, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an int, got {type(value)!r}")
    if value < 0:
        raise ValueError(f"{label} must be non-negative, got {value}")
    return value


@dataclass(frozen=True, slots=True)
class CostEntry:
    """Immutable accounting record for a single model invocation."""

    entry_id: int
    run_id: str
    role: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    call_id: str | None = None
    timestamp: str = field(default_factory=_utc_now_iso)

    def __post_init__(self) -> None:
        if self.entry_id < 1:
            raise ValueError("CostEntry.entry_id must be >= 1")
        if not self.role.strip():
            raise ValueError("CostEntry.role must be non-empty")
        _validate_non_negative_int(self.input_tokens, label="input_tokens")
        _validate_non_negative_int(self.output_tokens, label="output_tokens")
        _validate_non_negative_int(self.cached_tokens, label="cached_tokens")
        if self.cost_usd is not None:
            _to_decimal_usd(self.cost_usd, label="cost_usd")

    @property
    def is_settled(self) -> bool:
        return self.cost_usd is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "run_id": self.run_id,
            "role": self.role,
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": self.cost_usd,
            "call_id": self.call_id,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CostEntry:
        raw_cost = data.get("cost_usd")
        return cls(
            entry_id=int(data["entry_id"]),
            run_id=str(data["run_id"]),
            role=str(data["role"]),
            provider=str(data.get("provider", "")),
            model=str(data.get("model", "")),
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            cached_tokens=int(data.get("cached_tokens", 0)),
            cost_usd=float(raw_cost) if raw_cost is not None else None,
            call_id=str(data["call_id"]) if data.get("call_id") is not None else None,
            timestamp=str(data.get("timestamp", _utc_now_iso())),
        )


@dataclass(frozen=True, slots=True)
class RoleCostBreakdown:
    """Aggregated token and USD spend metrics for a single agent role."""

    role: str
    settled_calls: int = 0
    unpriced_calls: int = 0
    settled_cost_usd: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "settled_calls": self.settled_calls,
            "unpriced_calls": self.unpriced_calls,
            "settled_cost_usd": self.settled_cost_usd,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleCostBreakdown:
        raw_cost = data.get("settled_cost_usd")
        return cls(
            role=str(data["role"]),
            settled_calls=int(data.get("settled_calls", 0)),
            unpriced_calls=int(data.get("unpriced_calls", 0)),
            settled_cost_usd=float(raw_cost) if raw_cost is not None else None,
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            cached_tokens=int(data.get("cached_tokens", 0)),
        )


@dataclass(slots=True)
class _RoleAccumulator:
    settled_calls: int = 0
    unpriced_calls: int = 0
    settled_usd: Decimal = field(default_factory=lambda: Decimal(0))
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


class CostLedger:
    """Thread-safe live cost ledger distinguishing pending spend from settled USD."""

    def __init__(
        self,
        run_id: str,
        *,
        budget_usd: float | Decimal | None = None,
    ) -> None:
        if not run_id.strip():
            raise ValueError("CostLedger.run_id must be non-empty")
        self._run_id = run_id
        self._budget_usd: Decimal | None = (
            _to_decimal_usd(budget_usd, label="budget_usd")
            if budget_usd is not None
            else None
        )
        self._lock = threading.RLock()
        self._entries: list[CostEntry] = []
        self._by_call_id: dict[str, CostEntry] = {}
        self._in_flight_calls: dict[str, str] = {}
        self._anonymous_in_flight = 0
        self._settled_calls = 0
        self._unpriced_calls = 0
        self._total_usd = Decimal(0)
        self._input_tokens = 0
        self._output_tokens = 0
        self._cached_tokens = 0
        self._roles: dict[str, _RoleAccumulator] = {}
        self._listeners: list[CostListener] = []

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def status(self) -> Literal["pending", "settled"]:
        with self._lock:
            return "settled" if self._settled_calls > 0 else "pending"

    @property
    def total_cost_usd(self) -> float | None:
        with self._lock:
            if self._settled_calls == 0:
                return None
            return _to_float_usd(self._total_usd)

    @property
    def budget_usd(self) -> float | None:
        with self._lock:
            return (
                _to_float_usd(self._budget_usd)
                if self._budget_usd is not None
                else None
            )

    @property
    def budget_remaining_usd(self) -> float | None:
        with self._lock:
            if self._budget_usd is None:
                return None
            spent = self._total_usd if self._settled_calls > 0 else Decimal(0)
            return _to_float_usd(self._budget_usd - spent)

    @property
    def is_over_budget(self) -> bool:
        with self._lock:
            if self._budget_usd is None or self._settled_calls == 0:
                return False
            return self._total_usd > self._budget_usd

    @property
    def in_flight_count(self) -> int:
        with self._lock:
            return len(self._in_flight_calls) + self._anonymous_in_flight

    @property
    def settled_call_count(self) -> int:
        with self._lock:
            return self._settled_calls

    @property
    def unpriced_call_count(self) -> int:
        with self._lock:
            return self._unpriced_calls

    @property
    def entries(self) -> tuple[CostEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def subscribe(self, listener: CostListener) -> Callable[[], None]:
        """Register a synchronous listener notified after every settled or recorded call."""
        with self._lock:
            self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return _unsubscribe

    def set_budget(self, budget_usd: float | Decimal | None) -> CostProjection:
        """Update the run budget ceiling and return the updated projection."""
        new_budget = (
            _to_decimal_usd(budget_usd, label="budget_usd")
            if budget_usd is not None
            else None
        )
        with self._lock:
            self._budget_usd = new_budget
            projection = self.to_projection()
            listeners = tuple(self._listeners)
        for listener in listeners:
            listener(projection)
        return projection

    def begin_call(self, *, role: str, call_id: str | None = None) -> None:
        """Mark an active model invocation as in flight prior to telemetry settlement."""
        if not role.strip():
            raise ValueError("role must be non-empty")
        with self._lock:
            if call_id is not None:
                if call_id in self._by_call_id or call_id in self._in_flight_calls:
                    return
                self._in_flight_calls[call_id] = role
            else:
                self._anonymous_in_flight += 1

    def cancel_in_flight(self, call_id: str | None = None) -> None:
        """Clear an in-flight model call that failed or cancelled before producing telemetry."""
        with self._lock:
            if call_id is not None:
                self._in_flight_calls.pop(call_id, None)
            elif self._anonymous_in_flight > 0:
                self._anonymous_in_flight -= 1

    def record_call(
        self,
        *,
        role: str,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        cost_usd: float | Decimal | None = None,
        call_id: str | None = None,
        timestamp: str | None = None,
    ) -> CostEntry:
        """Record model usage and settle cost atomically; idempotent by ``call_id``."""
        if not role.strip():
            raise ValueError("role must be non-empty")
        in_tok = _validate_non_negative_int(input_tokens, label="input_tokens")
        out_tok = _validate_non_negative_int(output_tokens, label="output_tokens")
        cache_tok = _validate_non_negative_int(cached_tokens, label="cached_tokens")
        dec_cost = (
            _to_decimal_usd(cost_usd, label="cost_usd")
            if cost_usd is not None
            else None
        )

        with self._lock:
            if call_id is not None and call_id in self._by_call_id:
                return self._by_call_id[call_id]

            if call_id is not None:
                self._in_flight_calls.pop(call_id, None)
            elif self._anonymous_in_flight > 0:
                self._anonymous_in_flight -= 1

            entry = CostEntry(
                entry_id=len(self._entries) + 1,
                run_id=self._run_id,
                role=role,
                provider=provider,
                model=model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_tokens=cache_tok,
                cost_usd=_to_float_usd(dec_cost) if dec_cost is not None else None,
                call_id=call_id,
                timestamp=_utc_now_iso() if timestamp is None else timestamp,
            )
            self._entries.append(entry)
            if call_id is not None:
                self._by_call_id[call_id] = entry

            self._input_tokens += in_tok
            self._output_tokens += out_tok
            self._cached_tokens += cache_tok

            acc = self._roles.setdefault(role, _RoleAccumulator())
            acc.input_tokens += in_tok
            acc.output_tokens += out_tok
            acc.cached_tokens += cache_tok

            if dec_cost is not None:
                self._settled_calls += 1
                self._total_usd += dec_cost
                acc.settled_calls += 1
                acc.settled_usd += dec_cost
            else:
                self._unpriced_calls += 1
                acc.unpriced_calls += 1

            projection = self.to_projection()
            listeners = tuple(self._listeners)

        for listener in listeners:
            listener(projection)
        return entry

    def role_breakdowns(self) -> dict[str, RoleCostBreakdown]:
        """Return per-role token and settled USD cost summaries."""
        with self._lock:
            result: dict[str, RoleCostBreakdown] = {}
            for role, acc in sorted(self._roles.items()):
                settled_cost = (
                    _to_float_usd(acc.settled_usd) if acc.settled_calls > 0 else None
                )
                result[role] = RoleCostBreakdown(
                    role=role,
                    settled_calls=acc.settled_calls,
                    unpriced_calls=acc.unpriced_calls,
                    settled_cost_usd=settled_cost,
                    input_tokens=acc.input_tokens,
                    output_tokens=acc.output_tokens,
                    cached_tokens=acc.cached_tokens,
                )
            return result

    def to_projection(self) -> CostProjection:
        """Build an invariant-compliant ``CostProjection`` snapshot."""
        with self._lock:
            if self._settled_calls == 0:
                budget = (
                    _to_float_usd(self._budget_usd)
                    if self._budget_usd is not None
                    else None
                )
                return CostProjection(
                    status="pending",
                    total_cost_usd=None,
                    by_role={},
                    input_tokens=self._input_tokens,
                    output_tokens=self._output_tokens,
                    cached_tokens=self._cached_tokens,
                    budget_usd=budget,
                    budget_remaining_usd=budget,
                    settled_calls=0,
                    unpriced_calls=self._unpriced_calls,
                )

            by_role = {
                role: _to_float_usd(acc.settled_usd)
                for role, acc in sorted(self._roles.items())
                if acc.settled_calls > 0
            }
            budget = (
                _to_float_usd(self._budget_usd)
                if self._budget_usd is not None
                else None
            )
            remaining = (
                _to_float_usd(self._budget_usd - self._total_usd)
                if self._budget_usd is not None
                else None
            )
            return CostProjection(
                status="settled",
                total_cost_usd=_to_float_usd(self._total_usd),
                by_role=by_role,
                input_tokens=self._input_tokens,
                output_tokens=self._output_tokens,
                cached_tokens=self._cached_tokens,
                budget_usd=budget,
                budget_remaining_usd=remaining,
                settled_calls=self._settled_calls,
                unpriced_calls=self._unpriced_calls,
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize full ledger state and entries for checkpoint or query storage."""
        with self._lock:
            return {
                "run_id": self._run_id,
                "budget_usd": (
                    _to_float_usd(self._budget_usd)
                    if self._budget_usd is not None
                    else None
                ),
                "projection": self.to_projection().to_dict(),
                "roles": {
                    role: breakdown.to_dict()
                    for role, breakdown in self.role_breakdowns().items()
                },
                "entries": [entry.to_dict() for entry in self._entries],
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CostLedger:
        """Reconstruct a ``CostLedger`` deterministically from serialized state."""
        raw_budget = data.get("budget_usd")
        ledger = cls(
            run_id=str(data["run_id"]),
            budget_usd=float(raw_budget) if raw_budget is not None else None,
        )
        entries_raw = copy.deepcopy(list(data.get("entries", ())))
        for item in entries_raw:
            entry = CostEntry.from_dict(item)
            ledger.record_call(
                role=entry.role,
                provider=entry.provider,
                model=entry.model,
                input_tokens=entry.input_tokens,
                output_tokens=entry.output_tokens,
                cached_tokens=entry.cached_tokens,
                cost_usd=entry.cost_usd,
                call_id=entry.call_id,
                timestamp=entry.timestamp,
            )
        return ledger
