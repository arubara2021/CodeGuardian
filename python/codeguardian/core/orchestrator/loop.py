"""The deterministic graph walker.

The loop walks a ``PhaseGraph`` once per call. It reads the entry
point, resolves the slot against the registry, invokes the agent the
slot resolves to, runs the entry and exit gates around the invocation,
writes a checkpoint after each successful phase, writes one audit entry
per phase regardless of outcome, and advances to the next slot by
following the graph's transition table.

The loop does not branch on mode. It does not name any agent class.
It reads the graph and dispatches. Adding an agent, a slot, or a new
graph does not touch this file.

Four concerns are handled per phase:

1. **Gates.** The slot names a gate; ``get_gate`` yields an entry/exit
   pair. The entry gate runs before the agent; the exit gate runs
   after. A failing gate is a phase failure.

2. **Side-effect guard.** A slot in ``side_effect_slots`` has the
   ``side_effect_guard`` context set around its agent invocation. A
   fallback model call inside the phase will not retry because the
   guard is active; the orchestrator has decided the phase's side
   effects are irreversible.

3. **Checkpoint.** After a successful phase, ``write_checkpoint``
   records the phase name, completed and pending phases, and any
   caller-supplied artifacts. A checkpoint is not written when a phase
   fails; the last successful checkpoint remains the resume point.

4. **Audit.** Every phase writes one audit entry, success or failure.
   The entry carries the phase, the agent name, the result status, the
   checkpoint id (when one was just written), and any error message.

The loop stops cleanly on four signals: a completed graph, a paused
run, a context-budget refusal, or a phase failure. The
``LoopResult.stop_reason`` names which.

Hot evidence is not pushed by the loop itself. The loop hands the
``EvidenceBus`` to the context it exposes to input factories and
observers; those callers decide what to push and when. The loop drains
the bus after each phase and includes the drained events on the phase's
``SlotExecution``. That way the observer sees the events per phase and
the orchestrator can persist them.

Phase 13.5 attaches a live ``CostLedger``, a lightweight
``RunProjection`` with incremental ``StateDelta`` emission, and an
ordered ``ActivityStream`` so downstream clients render intra-phase
activity, live spend, and state patches in real time without polling.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.storage.sqlite_store import SQLiteStore

from .activity import ActivityEvent, ActivityListener, ActivityStream
from .cancellation import CancellationRequested
from .checkpoint_supervisor import CheckpointSupervisor
from .checkpointing import write_checkpoint
from .cost_ledger import CostLedger
from .evidence import EvidenceBus, HotEvent
from .phase_gates import PhaseContext, get_gate
from .phase_graph import PhaseGraph
from .projection import (
    CostProjection,
    ProgressProjection,
    ProjectionTracker,
    RunProjection,
    RunStatus,
    SlotProjection,
    StateDelta,
    sanitize_projection_value,
)
from .registry import AgentRegistry, SlotResolution, SlotResolver
from .runtime_wiring import PhaseOutcome, PhaseRuntime, RuntimeWiring

__all__ = [
    "AuditWriter",
    "DeltaListener",
    "LoopContext",
    "LoopObserver",
    "LoopResult",
    "SlotExecution",
    "SlotInputFactory",
    "StopReason",
    "run_loop",
]


StopReason = Literal["completed", "paused", "context_overflow", "failed"]


AuditWriter = Callable[[dict[str, Any]], str]
"""Write one audit entry and return its entry_hash."""

DeltaListener = Callable[[StateDelta, RunProjection], None]
"""Called whenever ``RunProjection`` advances by one sequence step."""


class SlotInputFactory(Protocol):
    """Builds the input object an agent expects.

    The loop does not know what input type each agent declares. The
    caller supplies a factory that inspects the slot name and the
    accumulated context and returns the correct input. A ``KeyError``
    from the factory is treated as a phase failure.
    """

    def build(self, slot_name: str, context: LoopContext) -> Any:
        """Return the input object for the given slot."""
        ...


LoopObserver = Callable[[str, "SlotExecution", "LoopContext"], None]
"""Called after each phase. Failures inside the observer are swallowed."""


@dataclass(frozen=True, slots=True)
class LoopContext:
    """The context handed to input factories and observers.

    Attributes:
        run_id: The current run identifier.
        graph_name: The name of the graph being walked.
        repo_url: The repository URL.
        commit_hash: The repository commit.
        clone_root: The clone root path.
        results: Every slot's output so far, keyed by slot name. The
            current slot is not included until after its agent returns.
        current_slot: The slot the loop is about to invoke.
        evidence_bus: The hot-tier event accumulator. Callers may push
            events; the loop drains them at the phase boundary.
        context_budget: The per-run context budget, or None when no
            budget was supplied.
        cost_ledger: Live monotonic cost and token accounting ledger.
        projection: Latest lightweight ``RunProjection`` snapshot.
        activity_stream: Ordered intra-phase ``ActivityStream``.
    """

    run_id: str
    graph_name: str
    repo_url: str
    commit_hash: str
    clone_root: Path
    results: Mapping[str, Any] = field(default_factory=dict)
    current_slot: str = ""
    evidence_bus: EvidenceBus | None = None
    context_budget: Any | None = None
    cost_ledger: CostLedger | None = None
    projection: RunProjection | None = None
    activity_stream: ActivityStream | None = None

    def result(self, slot_name: str, default: Any = None) -> Any:
        """Return the output of ``slot_name`` or ``default``."""
        return self.results.get(slot_name, default)


@dataclass(frozen=True, slots=True)
class SlotExecution:
    """One phase's execution record.

    Attributes:
        slot_name: The slot that ran.
        agent_name: The name of the agent that filled the slot.
        started_at: ISO 8601 timestamp of when the phase began.
        finished_at: ISO 8601 timestamp of when the phase ended.
        ok: True when the agent returned and the exit gate passed.
        output: The agent's return value. ``None`` when the agent did
            not return.
        error: The error that ended the phase, or None on success.
        events: The hot events drained at the phase boundary.
        checkpoint_id: The checkpoint written for this phase, or None.
        audit_hash: The audit entry hash for this phase, or None.
        activity_events: Fine-grained intra-phase activity events
            emitted during this slot execution.
    """

    slot_name: str
    agent_name: str
    started_at: str
    finished_at: str
    ok: bool
    output: Any = None
    error: CodeGuardianError | None = None
    events: tuple[HotEvent, ...] = ()
    checkpoint_id: str | None = None
    audit_hash: str | None = None
    activity_events: tuple[ActivityEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class LoopResult:
    """The complete outcome of one walk.

    Attributes:
        run_id: The run identifier.
        graph_name: The graph name.
        completed_phases: Names of every phase that completed cleanly,
            in order.
        slot_executions: One record per phase that ran, in order.
        checkpoint_ids: Every checkpoint id written this walk, in
            order.
        audit_hashes: Every audit entry hash written this walk, in
            order.
        hot_events: Every event drained across all phases, in order.
        failed: True when the walk stopped because a phase failed.
        error: The error that stopped the walk, or None.
        stop_reason: Why the walk stopped.
        projection: Final lightweight ``RunProjection`` snapshot.
        cost_ledger: Live ``CostLedger`` accumulated during the walk.
        activity_events: Every intra-phase ``ActivityEvent`` emitted
            during the walk, in order.
    """

    run_id: str
    graph_name: str
    completed_phases: tuple[str, ...]
    slot_executions: tuple[SlotExecution, ...]
    checkpoint_ids: tuple[str, ...]
    audit_hashes: tuple[str, ...]
    hot_events: tuple[HotEvent, ...]
    failed: bool
    error: CodeGuardianError | None
    stop_reason: StopReason
    projection: RunProjection | None = None
    cost_ledger: CostLedger | None = None
    activity_events: tuple[ActivityEvent, ...] = ()


_AUDIT_PHASE_MAP: Mapping[str, str] = {
    "recon": "reconnaissance",
    "blast": "blast_radius",
    "analyst": "context",
    "tester": "safety_net",
    "writer": "refactor",
    "sandbox_verify": "sandbox_verify",
    "verifier_correctness": "independent_verify",
    "verifier_security": "independent_verify",
    "verifier_contract": "independent_verify",
    "skill_curator": "output",
    "project_test_suite": "output",
}


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _duration_ms(started_at: str, finished_at: str) -> int:
    """Return elapsed wall-clock milliseconds between two ISO timestamps."""
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        return max(0, int((end - start).total_seconds() * 1000))
    except (ValueError, AttributeError):
        return 0


def _audit_phase_for(slot_name: str) -> str:
    """Return the schema-valid audit phase name for a slot.

    The audit schema ``phase`` field is an enum with eleven fixed
    values. A slot not named in ``_AUDIT_PHASE_MAP`` falls back to
    ``"output"``, the schema's generic phase. The agent name, by
    contrast, is recorded verbatim (see ``_build_audit_entry``); it
    is validated at registration time and is not schema-constrained
    to a fixed enum.
    """
    return _AUDIT_PHASE_MAP.get(slot_name, "output")


def _choose_next(
    graph: PhaseGraph,
    current: str,
    resolved: Mapping[str, Any],
) -> str | None:
    """Return the next slot after ``current``, or None to terminate.

    Every non-None destination that has a resolved agent wins. If
    every destination is either ``None`` or unresolved, the walk
    terminates. This is what makes an optional terminal slot
    (``project_test_suite``) skipped when no agent is registered for it.
    """
    dests = graph.transitions.get(current, (None,))
    for dest in dests:
        if dest is None:
            continue
        if dest in resolved:
            return dest
    return None


def _pending_after(
    graph: PhaseGraph,
    current: str,
    completed: Sequence[str] = (),
) -> tuple[str, ...]:
    """Return every slot reachable from ``current`` but not yet done.

    Uses graph reachability, not declaration-order suffix, so a
    branched graph reports only the slots that can actually still run
    from the current position. The result preserves the slot
    declaration order for a stable presentation.
    """
    reachable: set[str] = set()
    stack: list[str] = [
        dst for dst in graph.transitions.get(current, ()) if dst is not None
    ]
    while stack:
        node = stack.pop()
        if node in reachable:
            continue
        reachable.add(node)
        for dst in graph.transitions.get(node, ()):
            if dst is not None and dst not in reachable:
                stack.append(dst)
    completed_set = set(completed)
    return tuple(
        name
        for name in graph.slot_names()
        if name in reachable and name not in completed_set
    )


def _is_paused(store: SQLiteStore, run_id: str) -> bool:
    """Return True when ``runs.status`` for ``run_id`` is 'paused'."""
    try:
        rows = store.query(
            "SELECT status FROM runs WHERE run_id = ? LIMIT 1",
            (run_id,),
        )
    except CodeGuardianError:
        return False
    if not rows:
        return False
    try:
        return str(rows[0]["status"]) == "paused"
    except (KeyError, IndexError):
        return False


def _build_audit_entry(
    *,
    run_id: str,
    slot_name: str,
    agent_name: str,
    execution: SlotExecution,
    checkpoint_id: str | None,
    outcome: PhaseOutcome | None = None,
) -> dict[str, Any]:
    """Compose the schema-shaped audit entry for one phase.

    The agent name is recorded verbatim. It is validated at
    ``AgentSpec`` registration time by the registry pattern, so this
    function does not re-validate it. A new agent registered after
    Phase 13 appears in the audit trail with its actual name, not a
    fallback.
    """
    result: dict[str, Any] = {
        "status": "success" if execution.ok else "failure",
    }
    if execution.error is not None:
        result["error"] = execution.error.message[:500]
    if outcome is not None and outcome.rolled_back:
        result["rolled_back"] = list(outcome.rolled_back)
    if outcome is not None and outcome.rollback_refused:
        result["rollback_refused"] = [
            {"path": ref.rel_path, "reason": ref.reason}
            for ref in outcome.rollback_refused
        ]
    return {
        "run_id": run_id,
        "phase": _audit_phase_for(slot_name),
        "agent": agent_name,
        "result": result,
        "checkpoint_id": checkpoint_id,
    }


_AUDIT_AGENT_NAMES = frozenset(
    {
        "recon",
        "blast",
        "analyst",
        "tester",
        "writer",
        "sandbox_verify",
        "correctness_verifier",
        "security_verifier",
        "contract_verifier",
        "skill_curator",
        "orchestrator",
        "cli",
    }
)


_WIRING_AUTO: Any = object()


def _seed_registered_agents(
    store: SQLiteStore,
    resolution: SlotResolution,
) -> None:
    """Seed the registered_agents table from the slot resolution."""
    registered_at = _now_iso()
    for spec in resolution.resolved.values():
        capabilities_json = json.dumps(sorted(spec.capability_tags))
        try:
            store.execute(
                """
                INSERT OR IGNORE INTO registered_agents
                    (name, capabilities, backend, registered_at)
                VALUES (?, ?, ?, ?)
                """,
                (spec.name, capabilities_json, spec.backend, registered_at),
            )
        except CodeGuardianError:
            return


def _build_progress_projection(
    completed_count: int,
    total_count: int,
    *,
    phase_elapsed_ms: int = 0,
    phase_estimated_ms: int | None = None,
) -> ProgressProjection:
    """Build an honest ``ProgressProjection`` from completed and total slot counts."""
    if total_count <= 0:
        return ProgressProjection(
            completed_units=0,
            total_units=0,
            unit_label="phases",
            percent=None,
            phase_elapsed_ms=phase_elapsed_ms,
            phase_estimated_ms=phase_estimated_ms,
            estimating=True,
        )
    bounded_completed = min(max(0, completed_count), total_count)
    percent = round((bounded_completed / total_count) * 100.0, 2)
    return ProgressProjection(
        completed_units=bounded_completed,
        total_units=total_count,
        unit_label="phases",
        percent=percent,
        phase_elapsed_ms=phase_elapsed_ms,
        phase_estimated_ms=phase_estimated_ms,
        estimating=False,
    )


def _initial_slot_projections(
    graph: PhaseGraph,
    completed: Sequence[str],
) -> tuple[SlotProjection, ...]:
    """Build initial ordered ``SlotProjection`` tuples for every slot in ``graph``."""
    completed_set = set(completed)
    projections: list[SlotProjection] = []
    for name in graph.slot_names():
        slot_obj = graph.slot(name)
        group = str(getattr(slot_obj, "group", "default") or "default")
        is_done = name in completed_set
        projections.append(
            SlotProjection(
                name=name,
                group=group,
                status="completed" if is_done else "pending",
                attempt=1 if is_done else 0,
            )
        )
    return tuple(projections)


def _update_slot_projection(
    slots: tuple[SlotProjection, ...],
    slot_name: str,
    *,
    status: Literal[
        "pending", "running", "completed", "failed", "skipped", "cancelled"
    ],
    attempt: int | None = None,
    started_at: str | None | object = ...,
    finished_at: str | None | object = ...,
    duration_ms: int | None | object = ...,
    summary: str | None = None,
    error_code: str | None | object = ...,
    suggested_action: str | None | object = ...,
) -> tuple[SlotProjection, ...]:
    """Return an updated tuple of ``SlotProjection`` entries with ``slot_name`` updated."""
    updated: list[SlotProjection] = []
    for item in slots:
        if item.name != slot_name:
            updated.append(item)
            continue
        updated.append(
            SlotProjection(
                name=item.name,
                group=item.group,
                status=status,
                attempt=item.attempt if attempt is None else attempt,
                started_at=item.started_at if started_at is ... else started_at,  # type: ignore[arg-type]
                finished_at=item.finished_at if finished_at is ... else finished_at,  # type: ignore[arg-type]
                duration_ms=item.duration_ms if duration_ms is ... else duration_ms,  # type: ignore[arg-type]
                summary=item.summary if summary is None else summary,
                error_code=item.error_code if error_code is ... else error_code,  # type: ignore[arg-type]
                suggested_action=(
                    item.suggested_action
                    if suggested_action is ...
                    else suggested_action  # type: ignore[arg-type]
                ),
            )
        )
    return tuple(updated)


def _serialize_error_for_projection(
    error: CodeGuardianError | None,
) -> dict[str, Any] | None:
    """Convert a ``CodeGuardianError`` into a sanitized projection dictionary."""
    if error is None:
        return None
    if hasattr(error, "to_dict"):
        raw = error.to_dict()
    else:
        raw = {
            "code": getattr(error.code, "value", str(error.code)),
            "message": error.message,
            "details": dict(getattr(error, "details", {}) or {}),
        }
    suggested = getattr(error, "suggested_action", None)
    if suggested and "suggested_action" not in raw:
        raw["suggested_action"] = str(suggested)
    return sanitize_projection_value(raw)


def _terminal_run_status(stop_reason: StopReason) -> RunStatus:
    """Map loop ``StopReason`` to ``RunProjection.status``."""
    if stop_reason == "completed":
        return "completed"
    if stop_reason == "paused":
        return "paused"
    return "failed"


async def run_loop(
    *,
    graph: PhaseGraph,
    registry: AgentRegistry,
    resolver: SlotResolver,
    store: SQLiteStore,
    supervisor: CheckpointSupervisor,
    audit_writer: AuditWriter,
    input_factory: SlotInputFactory,
    run_id: str,
    repo_url: str,
    commit_hash: str,
    clone_root: Path,
    repo_root: Path | None = None,
    config_home: Path | None = None,
    context_budget: Any | None = None,
    side_effect_slots: frozenset[str] = frozenset({"sandbox_verify"}),
    observer: LoopObserver | None = None,
    resume_after: str | None = None,
    initial_results: Mapping[str, Any] | None = None,
    initial_completed: tuple[str, ...] = (),
    wiring: Any = _WIRING_AUTO,
    cost_ledger: CostLedger | None = None,
    projection_tracker: ProjectionTracker | None = None,
    activity_stream: ActivityStream | None = None,
    on_delta: DeltaListener | None = None,
    on_activity: ActivityListener | None = None,
) -> LoopResult:
    """Walk ``graph`` once.

    Args:
        graph: The PhaseGraph to walk.
        registry: The agent registry to resolve slots against.
        resolver: The slot resolver.
        store: An open SQLiteStore. Used for checkpoints and the pause
            check.
        supervisor: The checkpoint supervisor, used for heartbeats.
        audit_writer: Called with a dict-shaped audit entry per phase.
            Must return the entry's hash.
        input_factory: Builds each agent's input from the slot name
            and the accumulated context.
        run_id: The run identifier. The ``runs`` row must exist.
        repo_url: The repository URL.
        commit_hash: The repository commit.
        clone_root: The clone root path.
        repo_root: Optional repository or installation root granted as a
            trusted read-only path outside ``clone_root``.
        config_home: Optional configuration home directory granted as a
            trusted read-only path outside ``clone_root``.
        context_budget: Optional per-run context budget. When the
            budget reports REFUSE after a phase, the walk stops with
            ``stop_reason="context_overflow"``.
        side_effect_slots: Slot names whose agent invocation must be
            wrapped in the router's side-effect guard.
        observer: Optional per-phase callback. If the observer also
            exposes ``on_activity`` or ``on_delta`` callables, intra-phase
            ``ActivityEvent`` milestones and ``StateDelta`` patches are
            forwarded automatically. Observer exceptions never stop the
            walk.
        resume_after: When set, the walk starts at the transition from
            this slot rather than the graph's entry. ``initial_results``
            must contain every prior slot's output.
        initial_results: Prior slot outputs, for resume.
        initial_completed: Prior completed phase names, for resume.
        wiring: A ``RuntimeWiring`` that connects the loop to the
            verifier stack, deterministic gate, context engine,
            capability attenuation, consent gate, telemetry, workspace
            snapshot, and audit anchor.
        cost_ledger: Optional live ``CostLedger``. Created automatically
            for ``run_id`` when omitted.
        projection_tracker: Optional ``ProjectionTracker``. Initialized
            from ``graph`` and ``cost_ledger`` when omitted.
        activity_stream: Optional ``ActivityStream``. Created
            automatically for ``run_id`` when omitted.
        on_delta: Optional listener invoked with ``(delta, projection)``
            on every projection state transition.
        on_activity: Optional listener invoked with each ``ActivityEvent``
            emitted during execution.

    Returns:
        A ``LoopResult``. Never raises on a phase failure; the failure
        is recorded on the result. Raises only on a graph-start error
        (missing required slot, ambiguous resolution).
    """
    from codeguardian.core.providers.fallback_router import side_effect_guard

    if wiring is _WIRING_AUTO:
        wiring = RuntimeWiring(
            store=store,
            run_id=run_id,
            repo_root=repo_root,
            config_home=config_home,
            audit_writer=audit_writer,
        )

    resolution = resolver.resolve(graph)
    resolved = resolution.resolved

    _seed_registered_agents(store, resolution)

    ledger = cost_ledger if cost_ledger is not None else CostLedger(run_id=run_id)
    stream = (
        activity_stream
        if activity_stream is not None
        else ActivityStream(run_id=run_id)
    )

    total_slots = len(graph.slot_names())
    if projection_tracker is not None:
        tracker = projection_tracker
    else:
        initial_slots = _initial_slot_projections(graph, initial_completed)
        initial_progress = _build_progress_projection(
            len(initial_completed), total_slots
        )
        tracker = ProjectionTracker(
            RunProjection(
                run_id=run_id,
                seq=0,
                status="idle",
                active_slot=None,
                slots=initial_slots,
                cost=ledger.to_projection(),
                progress=initial_progress,
                updated_at=_now_iso(),
            )
        )

    if wiring is not None and hasattr(wiring, "attach_observability"):
        with contextlib.suppress(Exception):
            wiring.attach_observability(
                cost_ledger=ledger,
                activity_stream=stream,
                projection_tracker=tracker,
            )

    projection_lock = threading.RLock()
    all_activity_events: list[ActivityEvent] = []
    phase_activity_events: list[ActivityEvent] = []

    observer_on_activity = (
        getattr(observer, "on_activity", None) if observer is not None else None
    )
    observer_on_delta = (
        getattr(observer, "on_delta", None) if observer is not None else None
    )

    def _emit_delta(delta: StateDelta, proj: RunProjection) -> None:
        if on_delta is not None:
            with contextlib.suppress(Exception):
                on_delta(delta, proj)
        if callable(observer_on_delta):
            with contextlib.suppress(Exception):
                observer_on_delta(delta, proj)

    def _advance_projection(**kwargs: Any) -> RunProjection:
        with projection_lock:
            proj, delta = tracker.advance(**kwargs)
        _emit_delta(delta, proj)
        return proj

    def _handle_activity(event: ActivityEvent) -> None:
        all_activity_events.append(event)
        phase_activity_events.append(event)
        if on_activity is not None:
            with contextlib.suppress(Exception):
                on_activity(event)
        if callable(observer_on_activity):
            with contextlib.suppress(Exception):
                observer_on_activity(event)

    def _handle_cost_update(cost_proj: CostProjection) -> None:
        with projection_lock:
            if tracker.current.cost == cost_proj:
                return
            proj, delta = tracker.advance(cost=cost_proj, updated_at=_now_iso())
        _emit_delta(delta, proj)

    unsub_activity = stream.subscribe(_handle_activity)
    unsub_cost = ledger.subscribe(_handle_cost_update)

    bus = EvidenceBus()

    results: dict[str, Any] = dict(initial_results or {})
    completed: list[str] = list(initial_completed)
    executions: list[SlotExecution] = []
    checkpoint_ids: list[str] = []
    audit_hashes: list[str] = []
    all_events: list[HotEvent] = []
    entries_for_anchor: list[dict[str, Any]] = []

    if resume_after is not None:
        current = _choose_next(graph, resume_after, resolved)
    else:
        current = graph.entry

    stop_reason: StopReason = "completed"
    final_error: CodeGuardianError | None = None
    cancelled_exception: asyncio.CancelledError | None = None

    try:
        while current is not None:
            if _is_paused(store, run_id):
                stop_reason = "paused"
                break

            if wiring is not None:
                token = getattr(wiring, "_cancellation_token", None)
                if token is not None and token.is_set():
                    stop_reason = "paused"
                    break

            if context_budget is not None:
                try:
                    if context_budget.check() == "refuse":
                        snapshot = context_budget.snapshot(role="orchestrator")
                        from .evidence import ContextBudgetExceeded

                        bus.push(
                            ContextBudgetExceeded(
                                role="orchestrator",
                                fill_percent=float(snapshot.get("fill_percent", 0.0)),
                                snapshot=dict(snapshot),
                            )
                        )
                        final_error = CodeGuardianError(
                            ErrorCode.SYS_INTERNAL,
                            "context budget refused further execution",
                            details={"slot": current},
                        )
                        stop_reason = "context_overflow"
                        break
                except Exception:
                    pass

            slot = graph.slot(current)
            agent_spec = resolved[current]
            gate_pair = get_gate(slot.gate)

            with contextlib.suppress(Exception):
                supervisor.heartbeat(run_id)

            started_at = _now_iso()
            phase_activity_events.clear()

            with projection_lock:
                prev_slot = next(
                    (item for item in tracker.current.slots if item.name == current),
                    None,
                )
                next_attempt = (prev_slot.attempt + 1) if prev_slot is not None else 1
                running_slots = _update_slot_projection(
                    tracker.current.slots,
                    current,
                    status="running",
                    attempt=next_attempt,
                    started_at=started_at,
                    finished_at=None,
                    duration_ms=None,
                    error_code=None,
                    suggested_action=None,
                )
            running_proj = _advance_projection(
                status="running",
                active_slot=current,
                slots=running_slots,
                cost=ledger.to_projection(),
                progress=_build_progress_projection(len(completed), total_slots),
                updated_at=started_at,
            )

            output: Any = None
            phase_error: CodeGuardianError | None = None
            ok = True
            cancelled = False

            entry_context = LoopContext(
                run_id=run_id,
                graph_name=graph.name,
                repo_url=repo_url,
                commit_hash=commit_hash,
                clone_root=clone_root,
                results=dict(results),
                current_slot=current,
                evidence_bus=bus,
                context_budget=context_budget,
                cost_ledger=ledger,
                projection=running_proj,
                activity_stream=stream,
            )

            runtime = PhaseRuntime(slot=slot)
            if wiring is not None:
                runtime = wiring.before_phase(slot, entry_context)
                if runtime.context_refused:
                    final_error = CodeGuardianError(
                        ErrorCode.SYS_INTERNAL,
                        f"context engine refused slot {current!r}",
                        details={"slot": current},
                    )
                    stop_reason = "context_overflow"
                    break

            try:
                gate_pair.entry(
                    PhaseContext(
                        run_id=run_id,
                        repo_url=repo_url,
                        commit_hash=commit_hash,
                        clone_root=clone_root,
                        results=dict(results),
                        evidence=bus.peek(),
                    )
                )

                agent_input = input_factory.build(current, entry_context)

                if wiring is not None:
                    if current in side_effect_slots:
                        with side_effect_guard():
                            output = await wiring.around_agent(
                                slot, agent_spec, agent_input, runtime, entry_context
                            )
                    else:
                        output = await wiring.around_agent(
                            slot, agent_spec, agent_input, runtime, entry_context
                        )
                else:
                    if current in side_effect_slots:
                        with side_effect_guard():
                            output = await agent_spec.agent.run(agent_input)
                    else:
                        output = await agent_spec.agent.run(agent_input)

                results[current] = output

                gate_pair.exit(
                    PhaseContext(
                        run_id=run_id,
                        repo_url=repo_url,
                        commit_hash=commit_hash,
                        clone_root=clone_root,
                        results=dict(results),
                        evidence=bus.peek(),
                    )
                )
            except CancellationRequested as exc:
                ok = False
                cancelled = True
                phase_error = CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"phase {current!r} cancelled: {exc.reason}",
                    details={"slot": current, "reason": exc.reason},
                )
            except asyncio.CancelledError as exc:
                ok = False
                cancelled = True
                cancelled_exception = exc
                phase_error = CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"phase {current!r} cancelled",
                    details={"slot": current},
                )
            except CodeGuardianError as exc:
                ok = False
                phase_error = exc
            except Exception as exc:
                ok = False
                phase_error = CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"agent {agent_spec.name!r} raised {type(exc).__name__}: {exc}",
                    details={"slot": current},
                )

            finished_at = _now_iso()
            drained = bus.drain()
            all_events.extend(drained)

            checkpoint_id: str | None = None
            if ok:
                try:
                    checkpoint_id = write_checkpoint(
                        store,
                        run_id=run_id,
                        phase=current,
                        state={},
                        artifacts={},
                        completed_phases=(*completed, current),
                        pending_phases=_pending_after(
                            graph, current, (*completed, current)
                        ),
                        retries=0,
                    )
                    checkpoint_ids.append(checkpoint_id)
                except CodeGuardianError as exc:
                    ok = False
                    phase_error = exc

            slot_status: Literal["completed", "failed", "cancelled"]
            if ok:
                slot_status = "completed"
            elif cancelled:
                slot_status = "cancelled"
            else:
                slot_status = "failed"

            elapsed_ms = _duration_ms(started_at, finished_at)
            err_code_str = (
                getattr(phase_error.code, "value", str(phase_error.code))
                if phase_error is not None
                else None
            )
            suggested_action = (
                getattr(phase_error, "suggested_action", None)
                if phase_error is not None
                else None
            )
            slot_summary = (
                f"{agent_spec.name} completed"
                if ok
                else (
                    phase_error.message[:200] if phase_error is not None else "failed"
                )
            )

            with projection_lock:
                post_slot_list = _update_slot_projection(
                    tracker.current.slots,
                    current,
                    status=slot_status,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=elapsed_ms,
                    summary=slot_summary,
                    error_code=err_code_str,
                    suggested_action=suggested_action,
                )
            completed_so_far = len(completed) + (1 if ok else 0)
            post_proj = _advance_projection(
                slots=post_slot_list,
                cost=ledger.to_projection(),
                progress=_build_progress_projection(
                    completed_so_far,
                    total_slots,
                    phase_elapsed_ms=elapsed_ms,
                ),
                error=_serialize_error_for_projection(phase_error) if not ok else None,
                updated_at=finished_at,
            )

            post_context = replace(
                entry_context,
                results=dict(results),
                projection=post_proj,
            )

            execution = SlotExecution(
                slot_name=current,
                agent_name=agent_spec.name,
                started_at=started_at,
                finished_at=finished_at,
                ok=ok,
                output=output,
                error=phase_error,
                events=drained,
                checkpoint_id=checkpoint_id,
                activity_events=tuple(phase_activity_events),
            )

            if observer is not None:
                with contextlib.suppress(Exception):
                    observer(current, execution, post_context)

            post_observer = bus.drain()
            if post_observer:
                all_events.extend(post_observer)
                execution = replace(
                    execution,
                    events=drained + post_observer,
                    activity_events=tuple(phase_activity_events),
                )
            elif len(phase_activity_events) != len(execution.activity_events):
                execution = replace(
                    execution,
                    activity_events=tuple(phase_activity_events),
                )

            outcome = PhaseOutcome()
            if wiring is not None:
                try:
                    outcome = await wiring.after_phase(
                        slot, execution, runtime, post_context
                    )
                except Exception as exc:
                    executions.append(execution)
                    final_error = CodeGuardianError(
                        ErrorCode.SYS_INTERNAL,
                        f"wiring.after_phase failed: {exc}",
                        details={"slot": current},
                    )
                    stop_reason = "failed"
                    break

            if ok:
                completed.append(current)

            audit_hash: str | None = None
            try:
                audit_entry = _build_audit_entry(
                    run_id=run_id,
                    slot_name=current,
                    agent_name=agent_spec.name,
                    execution=execution,
                    checkpoint_id=checkpoint_id,
                    outcome=outcome,
                )
                audit_hash = audit_writer(audit_entry)
                audit_hashes.append(audit_hash)
                entries_for_anchor.append({**audit_entry, "entry_hash": audit_hash})
            except CodeGuardianError as exc:
                execution = replace(execution, audit_hash=None)
                executions.append(execution)
                final_error = exc
                stop_reason = "failed"
                break
            except Exception as exc:
                execution = replace(execution, audit_hash=None)
                executions.append(execution)
                final_error = CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"audit write failed: {exc}",
                    details={"slot": current},
                )
                stop_reason = "failed"
                break

            execution = replace(execution, audit_hash=audit_hash)
            executions.append(execution)

            if not ok:
                stop_reason = "paused" if cancelled else "failed"
                final_error = phase_error
                break

            current = _choose_next(graph, current, resolved)

        final_proj = _advance_projection(
            status=_terminal_run_status(stop_reason),
            active_slot=None,
            cost=ledger.to_projection(),
            progress=_build_progress_projection(len(completed), total_slots),
            audit_head=audit_hashes[-1] if audit_hashes else tracker.current.audit_head,
            error=_serialize_error_for_projection(final_error),
            updated_at=_now_iso(),
        )

        loop_result = LoopResult(
            run_id=run_id,
            graph_name=graph.name,
            completed_phases=tuple(completed),
            slot_executions=tuple(executions),
            checkpoint_ids=tuple(checkpoint_ids),
            audit_hashes=tuple(audit_hashes),
            hot_events=tuple(all_events),
            failed=(stop_reason == "failed"),
            error=final_error,
            stop_reason=stop_reason,
            projection=final_proj,
            cost_ledger=ledger,
            activity_events=tuple(all_activity_events),
        )

        if wiring is not None:
            await wiring.after_run(loop_result, entries_for_anchor)

        if cancelled_exception is not None:
            raise cancelled_exception

        return loop_result
    finally:
        unsub_activity()
        unsub_cost()
