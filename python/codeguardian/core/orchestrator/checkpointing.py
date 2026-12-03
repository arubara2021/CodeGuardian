"""Checkpoint persistence, interrupt state, and targeted slot retry.

A checkpoint is the resumable state of a run at a phase boundary. The
loop writes one after each phase completes; a supervisor reads the
latest to build a resume plan; a crash between phases leaves the
last-written checkpoint intact so the next process can continue from
there.

Phase 13.5 extends checkpointing with two capabilities:

1. **Interrupt persistence (``PendingInterrupt``).** When a run pauses
   for human consent, approval, review, or input clarification, the
   active ``PendingInterrupt`` is serialized inside the checkpoint's
   ``state_json`` payload so a resumed process or query service can
   inspect and resolve the exact interrupt that suspended execution.

2. **Targeted slot retry (``prepare_slot_retry``).** Rewinds a run to a
   chosen target slot in either ``"clean_slate"`` mode (stripping prior
   outputs and failure state for the target and downstream slots) or
   ``"prior_attempt"`` mode (injecting structured ``PriorAttemptContext``
   diagnostics into the checkpoint state so the retried agent sees why
   the earlier attempt failed).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from codeguardian.core.errors import CodeGuardianError, ErrorCode

from ..storage.sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from .phase_graph import PhaseGraph

__all__ = [
    "Checkpoint",
    "InterruptKind",
    "PendingInterrupt",
    "PriorAttemptContext",
    "RetryMode",
    "SlotRetryPlan",
    "attach_interrupt",
    "extract_prior_attempt_context",
    "list_checkpoints",
    "prepare_slot_retry",
    "read_checkpoint",
    "read_checkpoint_by_id",
    "read_pending_interrupt",
    "resolve_checkpoint_interrupt",
    "touch_heartbeat",
    "write_checkpoint",
]


_DEFAULT_SCHEMA_VERSION = "1.0"

InterruptKind = Literal[
    "consent", "approval", "review", "input", "breakpoint", "custom"
]
RetryMode = Literal["clean_slate", "prior_attempt"]


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _heartbeat_supported(store: SQLiteStore) -> bool:
    """Return True when the checkpoints table has the heartbeat_at column."""
    try:
        rows = store.query("PRAGMA table_info(checkpoints)")
    except CodeGuardianError:
        return False
    for row in rows:
        try:
            if str(row["name"]) == "heartbeat_at":
                return True
        except (KeyError, TypeError):
            continue
    return False


@dataclass(frozen=True, slots=True)
class PendingInterrupt:
    """Structured human-in-the-loop interrupt persisted inside a checkpoint.

    Attributes:
        interrupt_id: Unique identifier for this interrupt instance.
        run_id: The run that suspended on this interrupt.
        slot_name: The slot/phase where execution paused.
        kind: Category of interrupt (consent, approval, review, input,
            breakpoint, custom).
        reason: Human-readable explanation of why intervention is
            required.
        payload: Structured metadata describing the pending decision
            (such as diff_hash, target_path, blast_recommendation).
        created_at: ISO 8601 UTC timestamp when the interrupt was
            raised.
        expires_at: Optional ISO 8601 UTC expiration timestamp.
        resolved: True once the interrupt has been answered.
        resolution: Optional structured response payload supplied on
            resume.
        resolved_at: ISO 8601 UTC timestamp when resolved, or None.
        resolved_by: Identity of the actor that resolved the interrupt,
            or None.
    """

    interrupt_id: str
    run_id: str
    slot_name: str
    kind: InterruptKind
    reason: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)
    expires_at: str | None = None
    resolved: bool = False
    resolution: Mapping[str, Any] | None = None
    resolved_at: str | None = None
    resolved_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this interrupt into a JSON-compatible dictionary."""
        return {
            "interrupt_id": self.interrupt_id,
            "run_id": self.run_id,
            "slot_name": self.slot_name,
            "kind": self.kind,
            "reason": self.reason,
            "payload": dict(self.payload),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "resolved": self.resolved,
            "resolution": dict(self.resolution)
            if self.resolution is not None
            else None,
            "resolved_at": self.resolved_at,
            "resolved_by": self.resolved_by,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PendingInterrupt:
        """Deserialize a ``PendingInterrupt`` from a checkpoint payload."""
        if not isinstance(data, Mapping):
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "pending_interrupt payload must be a mapping",
            )
        for required_key in ("interrupt_id", "run_id", "slot_name", "kind", "reason"):
            if not data.get(required_key):
                raise CodeGuardianError(
                    ErrorCode.SYS_INVARIANT_VIOLATED,
                    f"pending_interrupt missing required field {required_key!r}",
                    details={"field": required_key},
                )
        raw_payload = data.get("payload")
        raw_resolution = data.get("resolution")
        return cls(
            interrupt_id=str(data["interrupt_id"]),
            run_id=str(data["run_id"]),
            slot_name=str(data["slot_name"]),
            kind=str(data["kind"]),  # type: ignore[arg-type]
            reason=str(data["reason"]),
            payload=dict(raw_payload) if isinstance(raw_payload, Mapping) else {},
            created_at=str(data.get("created_at") or _now_iso()),
            expires_at=(
                str(data["expires_at"]) if data.get("expires_at") is not None else None
            ),
            resolved=bool(data.get("resolved", False)),
            resolution=(
                dict(raw_resolution) if isinstance(raw_resolution, Mapping) else None
            ),
            resolved_at=(
                str(data["resolved_at"])
                if data.get("resolved_at") is not None
                else None
            ),
            resolved_by=(
                str(data["resolved_by"])
                if data.get("resolved_by") is not None
                else None
            ),
        )

    def resolve(
        self,
        resolution: Mapping[str, Any] | None = None,
        *,
        resolved_by: str | None = None,
        resolved_at: str | None = None,
    ) -> PendingInterrupt:
        """Return a resolved copy of this ``PendingInterrupt``."""
        return PendingInterrupt(
            interrupt_id=self.interrupt_id,
            run_id=self.run_id,
            slot_name=self.slot_name,
            kind=self.kind,
            reason=self.reason,
            payload=dict(self.payload),
            created_at=self.created_at,
            expires_at=self.expires_at,
            resolved=True,
            resolution=dict(resolution) if resolution is not None else {},
            resolved_at=resolved_at or _now_iso(),
            resolved_by=resolved_by,
        )


@dataclass(frozen=True, slots=True)
class PriorAttemptContext:
    """Structured failure/output context injected into a targeted slot retry."""

    slot_name: str
    attempt: int
    mode: RetryMode
    error_code: str | None = None
    error_message: str | None = None
    suggested_action: str | None = None
    prior_output: Any = None
    operator_guidance: str | None = None
    recorded_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this prior-attempt context into a JSON-safe dictionary."""
        return {
            "slot_name": self.slot_name,
            "attempt": self.attempt,
            "mode": self.mode,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "suggested_action": self.suggested_action,
            "prior_output": self.prior_output,
            "operator_guidance": self.operator_guidance,
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PriorAttemptContext:
        """Deserialize a ``PriorAttemptContext`` from checkpoint state."""
        return cls(
            slot_name=str(data.get("slot_name", "")),
            attempt=max(1, int(data.get("attempt", 1) or 1)),
            mode="prior_attempt"
            if data.get("mode") == "prior_attempt"
            else "clean_slate",
            error_code=(
                str(data["error_code"]) if data.get("error_code") is not None else None
            ),
            error_message=(
                str(data["error_message"])
                if data.get("error_message") is not None
                else None
            ),
            suggested_action=(
                str(data["suggested_action"])
                if data.get("suggested_action") is not None
                else None
            ),
            prior_output=data.get("prior_output"),
            operator_guidance=(
                str(data["operator_guidance"])
                if data.get("operator_guidance") is not None
                else None
            ),
            recorded_at=str(data.get("recorded_at") or _now_iso()),
        )

    def format_prompt_context(self) -> str:
        """Render a concise diagnostic block for prompt/context injection."""
        lines = [
            f"Prior attempt #{self.attempt} for slot '{self.slot_name}' did not succeed."
        ]
        if self.error_code:
            lines.append(f"Error code: {self.error_code}")
        if self.error_message:
            lines.append(f"Failure detail: {self.error_message}")
        if self.suggested_action:
            lines.append(f"Suggested remediation: {self.suggested_action}")
        if self.operator_guidance:
            lines.append(f"Operator guidance: {self.operator_guidance}")
        if self.prior_output is not None:
            rendered = (
                json.dumps(self.prior_output, sort_keys=True, default=str)
                if not isinstance(self.prior_output, str)
                else self.prior_output
            )
            lines.append(f"Previous output excerpt: {rendered[:1500]}")
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class SlotRetryPlan:
    """Execution plan produced by ``prepare_slot_retry``."""

    run_id: str
    target_slot: str
    mode: RetryMode
    attempt: int
    resume_after_phase: str | None
    completed_phases: tuple[str, ...]
    pending_phases: tuple[str, ...]
    checkpoint_id: str | None
    checkpoint: Checkpoint | None
    prior_attempts: tuple[PriorAttemptContext, ...] = ()
    injected_context: str | None = None
    state: Mapping[str, Any] = field(default_factory=dict)
    artifacts: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A persisted checkpoint.

    Attributes:
        schema_version: The checkpoint schema version. Always ``"1.0"``
            for checkpoints written by this module.
        checkpoint_id: The unique identifier.
        run_id: The run this checkpoint belongs to.
        phase: The name of the phase that just completed.
        created_at: ISO 8601 timestamp of when the checkpoint was
            written.
        heartbeat_at: The most recent liveness timestamp, or ``None``
            when the heartbeat column is not present or has never been
            touched.
        completed_phases: Every phase completed up to and including
            ``phase``.
        pending_phases: Every phase still waiting to run.
        retries: The retry count accumulated at this checkpoint.
        state: Phase-specific state, opaque to this module.
        artifacts: A name-to-path map of the artifacts produced so far.
        pending_interrupt: Optional ``PendingInterrupt`` persisted at
            this checkpoint boundary.
    """

    schema_version: str
    checkpoint_id: str
    run_id: str
    phase: str
    created_at: str
    heartbeat_at: str | None
    completed_phases: tuple[str, ...]
    pending_phases: tuple[str, ...]
    retries: int
    state: Mapping[str, Any] = field(default_factory=dict)
    artifacts: Mapping[str, str] = field(default_factory=dict)
    pending_interrupt: PendingInterrupt | None = None


def _validate_payload(
    *,
    phase: str,
    completed_phases: tuple[str, ...],
    pending_phases: tuple[str, ...],
    retries: int,
) -> None:
    """Reject a checkpoint payload that violates the schema invariants."""
    if phase not in completed_phases:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint phase {phase!r} is not in completed_phases {list(completed_phases)!r}",
            details={
                "phase": phase,
                "completed_phases": list(completed_phases),
            },
        )
    overlap = set(completed_phases) & set(pending_phases)
    if overlap:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint has phases in both completed and pending: {sorted(overlap)}",
            details={
                "completed_phases": list(completed_phases),
                "pending_phases": list(pending_phases),
                "overlap": sorted(overlap),
            },
        )
    if retries < 0:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint retries must be non-negative; got {retries}",
            details={"retries": retries},
        )
    if len(completed_phases) != len(set(completed_phases)):
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            "checkpoint completed_phases contains duplicate phase names",
            details={"completed_phases": list(completed_phases)},
        )


def write_checkpoint(
    store: SQLiteStore,
    *,
    run_id: str,
    phase: str,
    state: Mapping[str, Any] | None = None,
    artifacts: Mapping[str, str] | None = None,
    completed_phases: tuple[str, ...] = (),
    pending_phases: tuple[str, ...] = (),
    retries: int = 0,
    schema_version: str = _DEFAULT_SCHEMA_VERSION,
    pending_interrupt: PendingInterrupt | None = None,
) -> str:
    """Write one checkpoint row and return its checkpoint_id.

    Args:
        store: An open SQLiteStore.
        run_id: The run this checkpoint belongs to.
        phase: The phase that just completed.
        state: Arbitrary per-phase state. Serialized to ``state_json``.
        artifacts: A name-to-path mapping of artifacts produced so far.
        completed_phases: Every phase completed up to and including
            ``phase``.
        pending_phases: Every phase still waiting to run.
        retries: The retry count accumulated so far.
        schema_version: The checkpoint schema version.
        pending_interrupt: Optional ``PendingInterrupt`` to persist in
            the checkpoint payload.

    Returns:
        The checkpoint_id that was written.
    """
    checkpoint_id = str(uuid.uuid4())
    created_at = _now_iso()

    _validate_payload(
        phase=phase,
        completed_phases=completed_phases,
        pending_phases=pending_phases,
        retries=int(retries),
    )

    if pending_interrupt is not None and pending_interrupt.run_id != run_id:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"pending_interrupt run_id {pending_interrupt.run_id!r} does not match "
            f"checkpoint run_id {run_id!r}",
            details={
                "run_id": run_id,
                "interrupt_run_id": pending_interrupt.run_id,
                "interrupt_id": pending_interrupt.interrupt_id,
            },
        )

    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "completed_phases": list(completed_phases),
        "pending_phases": list(pending_phases),
        "retries": int(retries),
        "state": dict(state or {}),
        "artifacts": dict(artifacts or {}),
    }
    if pending_interrupt is not None:
        payload["pending_interrupt"] = pending_interrupt.to_dict()

    state_json = json.dumps(payload, sort_keys=True, default=str)

    if _heartbeat_supported(store):
        store.execute(
            """
            INSERT INTO checkpoints
                (checkpoint_id, run_id, phase, state_json,
                 created_at, heartbeat_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                checkpoint_id,
                run_id,
                phase,
                state_json,
                created_at,
                created_at,
            ),
        )
    else:
        store.execute(
            """
            INSERT INTO checkpoints
                (checkpoint_id, run_id, phase, state_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (checkpoint_id, run_id, phase, state_json, created_at),
        )

    return checkpoint_id


def read_checkpoint(
    store: SQLiteStore,
    run_id: str,
) -> Checkpoint | None:
    """Return the most recent checkpoint for ``run_id``, or ``None``."""
    rows = _read_rows(store, run_id, limit=1)
    if not rows:
        return None
    return _row_to_checkpoint(rows[0])


def read_checkpoint_by_id(
    store: SQLiteStore,
    checkpoint_id: str,
) -> Checkpoint | None:
    """Return the specific checkpoint identified by ``checkpoint_id``, or ``None``."""
    if _heartbeat_supported(store):
        rows = store.query(
            """
            SELECT checkpoint_id, run_id, phase, state_json,
                   created_at, heartbeat_at
            FROM checkpoints
            WHERE checkpoint_id = ?
            LIMIT 1
            """,
            (checkpoint_id,),
        )
    else:
        rows = store.query(
            """
            SELECT checkpoint_id, run_id, phase, state_json,
                   created_at, NULL AS heartbeat_at
            FROM checkpoints
            WHERE checkpoint_id = ?
            LIMIT 1
            """,
            (checkpoint_id,),
        )
    if not rows:
        return None
    return _row_to_checkpoint(rows[0])


def list_checkpoints(
    store: SQLiteStore,
    run_id: str,
    *,
    limit: int = 100,
) -> tuple[Checkpoint, ...]:
    """Return every checkpoint for ``run_id``, newest first."""
    rows = _read_rows(store, run_id, limit=limit)
    return tuple(_row_to_checkpoint(row) for row in rows)


def touch_heartbeat(store: SQLiteStore, run_id: str) -> bool:
    """Update the most recent checkpoint's heartbeat_at to now."""
    if not _heartbeat_supported(store):
        return False

    now = _now_iso()
    cursor = store.execute(
        """
        UPDATE checkpoints
        SET heartbeat_at = ?
        WHERE checkpoint_id = (
            SELECT checkpoint_id
            FROM checkpoints
            WHERE run_id = ?
            ORDER BY created_at DESC, checkpoint_id DESC
            LIMIT 1
        )
        """,
        (now, run_id),
    )
    return cursor.rowcount > 0


def attach_interrupt(
    store: SQLiteStore,
    *,
    run_id: str,
    interrupt: PendingInterrupt,
    checkpoint_id: str | None = None,
    pending_phases: tuple[str, ...] = (),
) -> str:
    """Persist ``interrupt`` onto the run's checkpoint history.

    When a checkpoint already exists for ``run_id`` (or ``checkpoint_id``
    is supplied), a new checkpoint snapshot preserving the prior
    completed/pending phases, state, and artifacts is written with
    ``pending_interrupt=interrupt``. When no checkpoint exists yet (for
    example an interrupt raised before the first slot completes), an
    initial boundary checkpoint is recorded for ``interrupt.slot_name``.
    """
    if interrupt.run_id != run_id:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"interrupt run_id {interrupt.run_id!r} does not match {run_id!r}",
            details={"run_id": run_id, "interrupt_run_id": interrupt.run_id},
        )

    base = (
        read_checkpoint_by_id(store, checkpoint_id)
        if checkpoint_id is not None
        else read_checkpoint(store, run_id)
    )
    if checkpoint_id is not None and base is None:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint {checkpoint_id!r} does not exist",
            details={"checkpoint_id": checkpoint_id, "run_id": run_id},
        )

    if base is not None:
        return write_checkpoint(
            store,
            run_id=run_id,
            phase=base.phase,
            state=base.state,
            artifacts=base.artifacts,
            completed_phases=base.completed_phases,
            pending_phases=base.pending_phases,
            retries=base.retries,
            schema_version=base.schema_version,
            pending_interrupt=interrupt,
        )

    filtered_pending = tuple(p for p in pending_phases if p != interrupt.slot_name)
    return write_checkpoint(
        store,
        run_id=run_id,
        phase=interrupt.slot_name,
        state={},
        artifacts={},
        completed_phases=(interrupt.slot_name,),
        pending_phases=filtered_pending,
        retries=0,
        pending_interrupt=interrupt,
    )


def read_pending_interrupt(
    store: SQLiteStore,
    run_id: str,
) -> PendingInterrupt | None:
    """Return the active unresolved ``PendingInterrupt`` for ``run_id``, or ``None``."""
    checkpoint = read_checkpoint(store, run_id)
    if checkpoint is None or checkpoint.pending_interrupt is None:
        return None
    if checkpoint.pending_interrupt.resolved:
        return None
    return checkpoint.pending_interrupt


def resolve_checkpoint_interrupt(
    store: SQLiteStore,
    run_id: str,
    *,
    interrupt_id: str | None = None,
    resolution: Mapping[str, Any] | None = None,
    resolved_by: str | None = None,
) -> Checkpoint:
    """Resolve the active ``PendingInterrupt`` on ``run_id`` and persist a checkpoint.

    Raises:
        CodeGuardianError: With ``SYS_INVARIANT_VIOLATED`` when no
            unresolved interrupt exists or ``interrupt_id`` does not
            match the active interrupt.
    """
    checkpoint = read_checkpoint(store, run_id)
    if checkpoint is None or checkpoint.pending_interrupt is None:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"run {run_id!r} has no pending interrupt to resolve",
            details={"run_id": run_id},
        )
    active = checkpoint.pending_interrupt
    if active.resolved:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"interrupt {active.interrupt_id!r} for run {run_id!r} is already resolved",
            details={"run_id": run_id, "interrupt_id": active.interrupt_id},
        )
    if interrupt_id is not None and active.interrupt_id != interrupt_id:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"interrupt_id {interrupt_id!r} does not match active interrupt "
            f"{active.interrupt_id!r}",
            details={
                "run_id": run_id,
                "expected_interrupt_id": active.interrupt_id,
                "actual_interrupt_id": interrupt_id,
            },
        )

    resolved_interrupt = active.resolve(resolution, resolved_by=resolved_by)
    updated_state = dict(checkpoint.state)
    updated_state["_last_resolved_interrupt"] = resolved_interrupt.to_dict()

    new_id = write_checkpoint(
        store,
        run_id=run_id,
        phase=checkpoint.phase,
        state=updated_state,
        artifacts=checkpoint.artifacts,
        completed_phases=checkpoint.completed_phases,
        pending_phases=checkpoint.pending_phases,
        retries=checkpoint.retries,
        schema_version=checkpoint.schema_version,
        pending_interrupt=resolved_interrupt,
    )
    persisted = read_checkpoint_by_id(store, new_id)
    assert persisted is not None
    return persisted


def extract_prior_attempt_context(
    source: Checkpoint | Mapping[str, Any] | None,
    slot_name: str,
) -> tuple[PriorAttemptContext, ...]:
    """Extract stored ``PriorAttemptContext`` records for ``slot_name``."""
    if source is None:
        return ()
    state = source.state if isinstance(source, Checkpoint) else source
    if not isinstance(state, Mapping):
        return ()
    raw_map = state.get("_prior_attempts")
    if not isinstance(raw_map, Mapping):
        return ()
    entries = raw_map.get(slot_name)
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return ()
    result: list[PriorAttemptContext] = []
    for item in entries:
        if isinstance(item, Mapping):
            result.append(PriorAttemptContext.from_dict(item))
    return tuple(result)


def prepare_slot_retry(
    store: SQLiteStore,
    *,
    run_id: str,
    slot_name: str,
    mode: RetryMode = "clean_slate",
    graph: PhaseGraph | None = None,
    checkpoint_id: str | None = None,
    prior_output: Any = None,
    prior_error: CodeGuardianError | str | None = None,
    operator_guidance: str | None = None,
    persist: bool = True,
) -> SlotRetryPlan:
    """Build (and optionally persist) a targeted retry plan for ``slot_name``.

    Rewinds the checkpoint boundary so every phase strictly preceding
    ``slot_name`` remains in ``completed_phases`` while ``slot_name``
    and all subsequent phases become ``pending_phases``.

    * ``mode="clean_slate"`` removes any cached state, prior outputs,
      and previous retry diagnostics for ``slot_name`` and downstream
      phases so the slot executes fresh from upstream outputs.
    * ``mode="prior_attempt"`` preserves prior-attempt history for
      ``slot_name``, appends a new ``PriorAttemptContext`` capturing the
      error code, failure message, ``suggested_action``, previous output,
      and operator guidance, and attaches formatted prompt context to
      the returned ``SlotRetryPlan`` and checkpoint state.

    Args:
        store: An open SQLiteStore.
        run_id: The run identifier.
        slot_name: The target slot to retry.
        mode: Either ``"clean_slate"`` or ``"prior_attempt"``.
        graph: Optional ``PhaseGraph`` defining the canonical slot order.
        checkpoint_id: Optional checkpoint ID to rewind from. Defaults
            to the latest checkpoint for ``run_id``.
        prior_output: Optional output from the failed attempt.
        prior_error: Optional ``CodeGuardianError`` or error string from
            the failed attempt.
        operator_guidance: Optional human/supervisor guidance string.
        persist: When True (default) and at least one upstream phase
            remains completed, writes the rewound checkpoint row to
            ``store``.

    Returns:
        A ``SlotRetryPlan`` ready to feed into ``run_loop``.

    Raises:
        CodeGuardianError: With ``SYS_INVARIANT_VIOLATED`` when no
            checkpoint exists, ``mode`` is invalid, or ``slot_name`` is
            unknown to the graph/checkpoint.
    """
    if mode not in ("clean_slate", "prior_attempt"):
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"unsupported slot retry mode {mode!r}; expected 'clean_slate' or 'prior_attempt'",
            details={"run_id": run_id, "slot_name": slot_name, "mode": mode},
        )

    base = (
        read_checkpoint_by_id(store, checkpoint_id)
        if checkpoint_id is not None
        else read_checkpoint(store, run_id)
    )
    if base is None:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"cannot prepare retry for run {run_id!r}: no checkpoint exists",
            details={"run_id": run_id, "slot_name": slot_name},
        )
    if base.run_id != run_id:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint {base.checkpoint_id!r} belongs to run {base.run_id!r}, not {run_id!r}",
            details={"run_id": run_id, "checkpoint_id": base.checkpoint_id},
        )

    if graph is not None:
        ordered_slots = graph.slot_names()
    else:
        ordered_slots = tuple(
            dict.fromkeys((*base.completed_phases, *base.pending_phases))
        )

    if slot_name not in ordered_slots:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"cannot retry unknown slot {slot_name!r} for run {run_id!r}",
            details={
                "run_id": run_id,
                "slot_name": slot_name,
                "known_slots": list(ordered_slots),
            },
        )

    target_idx = ordered_slots.index(slot_name)
    upstream_slots = set(ordered_slots[:target_idx])
    affected_slots = set(ordered_slots[target_idx:])

    new_completed = tuple(p for p in base.completed_phases if p in upstream_slots)
    new_pending = tuple(p for p in ordered_slots[target_idx:] if p not in new_completed)
    resume_after = new_completed[-1] if new_completed else None

    existing_attempts = extract_prior_attempt_context(base, slot_name)
    next_attempt = max(base.retries + 1, len(existing_attempts) + 1)

    next_state: dict[str, Any] = {
        key: value for key, value in base.state.items() if key not in affected_slots
    }

    raw_prior_map = next_state.get("_prior_attempts")
    prior_map: dict[str, list[dict[str, Any]]] = {}
    if isinstance(raw_prior_map, Mapping):
        for k, v in raw_prior_map.items():
            if (
                k not in affected_slots
                and isinstance(v, Sequence)
                and not isinstance(v, (str, bytes))
            ):
                prior_map[str(k)] = [
                    dict(item) for item in v if isinstance(item, Mapping)
                ]

    if mode == "clean_slate":
        if prior_map:
            next_state["_prior_attempts"] = prior_map
        else:
            next_state.pop("_prior_attempts", None)
        next_state["_retry"] = {
            "target_slot": slot_name,
            "mode": "clean_slate",
            "attempt": next_attempt,
            "rewound_from_checkpoint": base.checkpoint_id,
            "recorded_at": _now_iso(),
        }
        prior_attempts: tuple[PriorAttemptContext, ...] = ()
        injected_context: str | None = None
    else:
        err_code: str | None = None
        err_msg: str | None = None
        suggested: str | None = None
        if isinstance(prior_error, CodeGuardianError):
            err_code = getattr(prior_error.code, "value", str(prior_error.code))
            err_msg = prior_error.message
            suggested = getattr(prior_error, "suggested_action", None)
        elif prior_error is not None:
            err_msg = str(prior_error)

        ctx_record = PriorAttemptContext(
            slot_name=slot_name,
            attempt=len(existing_attempts) + 1,
            mode="prior_attempt",
            error_code=err_code,
            error_message=err_msg,
            suggested_action=suggested,
            prior_output=prior_output,
            operator_guidance=operator_guidance,
        )
        prior_attempts = (*existing_attempts, ctx_record)
        prior_map[slot_name] = [item.to_dict() for item in prior_attempts]
        next_state["_prior_attempts"] = prior_map
        injected_context = "\n\n".join(
            item.format_prompt_context() for item in prior_attempts
        )
        next_state["_retry"] = {
            "target_slot": slot_name,
            "mode": "prior_attempt",
            "attempt": next_attempt,
            "rewound_from_checkpoint": base.checkpoint_id,
            "prior_attempt": ctx_record.to_dict(),
            "injected_context": injected_context,
            "recorded_at": _now_iso(),
        }

    new_checkpoint_id: str | None = None
    persisted_checkpoint: Checkpoint | None = None
    if persist and new_completed:
        new_checkpoint_id = write_checkpoint(
            store,
            run_id=run_id,
            phase=new_completed[-1],
            state=next_state,
            artifacts=base.artifacts,
            completed_phases=new_completed,
            pending_phases=new_pending,
            retries=next_attempt,
            schema_version=base.schema_version,
            pending_interrupt=None,
        )
        persisted_checkpoint = read_checkpoint_by_id(store, new_checkpoint_id)

    return SlotRetryPlan(
        run_id=run_id,
        target_slot=slot_name,
        mode=mode,
        attempt=next_attempt,
        resume_after_phase=resume_after,
        completed_phases=new_completed,
        pending_phases=new_pending,
        checkpoint_id=new_checkpoint_id,
        checkpoint=persisted_checkpoint,
        prior_attempts=prior_attempts,
        injected_context=injected_context,
        state=next_state,
        artifacts=dict(base.artifacts),
    )


def _read_rows(
    store: SQLiteStore,
    run_id: str,
    *,
    limit: int,
) -> list[Any]:
    """Return checkpoint rows for ``run_id`` newest first."""
    if _heartbeat_supported(store):
        return store.query(
            """
            SELECT checkpoint_id, run_id, phase, state_json,
                   created_at, heartbeat_at
            FROM checkpoints
            WHERE run_id = ?
            ORDER BY created_at DESC, checkpoint_id DESC
            LIMIT ?
            """,
            (run_id, limit),
        )
    return store.query(
        """
        SELECT checkpoint_id, run_id, phase, state_json,
               created_at, NULL AS heartbeat_at
        FROM checkpoints
        WHERE run_id = ?
        ORDER BY created_at DESC, checkpoint_id DESC
        LIMIT ?
        """,
        (run_id, limit),
    )


def _row_to_checkpoint(row: Any) -> Checkpoint:
    """Convert one checkpoint row into a ``Checkpoint`` dataclass."""
    try:
        state_dict = json.loads(row["state_json"])
    except (json.JSONDecodeError, TypeError) as exc:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint {row['checkpoint_id']!r} has an unparseable state_json: {exc}",
            details={"checkpoint_id": row["checkpoint_id"]},
        ) from exc

    if not isinstance(state_dict, dict):
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint {row['checkpoint_id']!r} state_json is not a JSON object",
            details={"checkpoint_id": row["checkpoint_id"]},
        )

    schema_version = str(state_dict.get("schema_version", "1.0"))
    if schema_version != _DEFAULT_SCHEMA_VERSION:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"checkpoint {row['checkpoint_id']!r} declares "
            f"unsupported schema_version {schema_version!r}; "
            f"this module reads {_DEFAULT_SCHEMA_VERSION!r}",
            details={
                "checkpoint_id": row["checkpoint_id"],
                "schema_version": schema_version,
            },
        )

    completed = tuple(str(p) for p in (state_dict.get("completed_phases") or ()))
    pending = tuple(str(p) for p in (state_dict.get("pending_phases") or ()))
    retries = int(state_dict.get("retries", 0) or 0)
    state_payload = state_dict.get("state") or {}
    artifacts_payload = state_dict.get("artifacts") or {}
    raw_interrupt = state_dict.get("pending_interrupt")

    _validate_payload(
        phase=str(row["phase"]),
        completed_phases=completed,
        pending_phases=pending,
        retries=retries,
    )

    pending_interrupt = (
        PendingInterrupt.from_dict(raw_interrupt) if raw_interrupt is not None else None
    )

    return Checkpoint(
        schema_version=schema_version,
        checkpoint_id=str(row["checkpoint_id"]),
        run_id=str(row["run_id"]),
        phase=str(row["phase"]),
        created_at=str(row["created_at"]),
        heartbeat_at=(
            str(row["heartbeat_at"]) if row["heartbeat_at"] is not None else None
        ),
        completed_phases=completed,
        pending_phases=pending,
        retries=retries,
        state=dict(state_payload) if isinstance(state_payload, dict) else {},
        artifacts=(
            {str(k): str(v) for k, v in artifacts_payload.items()}
            if isinstance(artifacts_payload, dict)
            else {}
        ),
        pending_interrupt=pending_interrupt,
    )


@dataclass(frozen=True, slots=True)
class TargetedRetryConfig:
    """Configuration for retrying a specific checkpointed slot."""

    checkpoint_id: str
    slot: str
    include_prior_attempt: bool = False
    feedback: str | None = None
    attempt_number: int = 2

    def __post_init__(self) -> None:
        if not self.checkpoint_id.strip():
            raise ValueError("checkpoint_id must be non-empty")
        if not self.slot.strip():
            raise ValueError("slot must be non-empty")
        if self.attempt_number < 2:
            raise ValueError("attempt_number must be >= 2 for a retry attempt")


def build_targeted_retry_context(
    config: TargetedRetryConfig,
    *,
    prior_summary: str | None = None,
    prior_error: str | None = None,
    verifier_verdicts: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """Build retry execution context for ``config`` in clean-slate or prior-attempt mode."""
    include_prior = bool(config.include_prior_attempt)
    return {
        "checkpoint_id": config.checkpoint_id,
        "slot": config.slot,
        "attempt_number": config.attempt_number,
        "prior_attempt_included": include_prior,
        "prior_summary": prior_summary if include_prior else None,
        "prior_error": prior_error if include_prior else None,
        "verifier_verdicts": [dict(v) for v in verifier_verdicts]
        if include_prior
        else [],
        "operator_feedback": config.feedback,
    }
