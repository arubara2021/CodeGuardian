"""Runtime integration layer for the orchestration loop.

The loop walks the phase graph. The Phase 13 modules (verifier stack,
deterministic gate, context engine, capability attenuation, consent,
telemetry) each do one thing well. The runtime wiring layer is the
place that knows which module is called when.

``RuntimeWiring`` exposes five primary lifecycle methods plus
``attach_observability`` for Phase 13.5 live telemetry:

``before_phase`` compiles the run's context block for the slot,
snapshots the workspace paths the slot may write, opens a trace span,
and returns a ``PhaseRuntime``.

``around_agent`` binds the attenuated permission set, asserts the
audit hook is active, checks the cancellation token, bridges live
``EvidenceBus`` events, emits periodic heartbeat ticks during long
executions, records sandbox execution boundaries, and awaits the agent
under an optional wall-clock timeout. Deterministic agents are exempt
from attenuation: they do not call an LLM and therefore cannot be
prompt-injected, while their deterministic work requires trusted
writes outside the clone (for example, the recon agent's CPG output
directory, which lives as a sibling of the clone). The
``capability_tags`` on the agent spec carry the signal: agents tagged
``"deterministic"`` run unattenuated, all others run under the
attenuated permission set.

``after_phase`` flushes remaining ``EvidenceBus`` tool/verifier events
into the ordered ``ActivityStream``, restores the workspace when the
phase failed, writes one cold-tier row to ``agent_calls``, records
phase metrics, and closes the trace span.

``before_apply`` requests apply consent and returns whether the apply
is authorized.

``after_run`` writes the audit chain's head to the external anchor.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from codeguardian.core.agents.telemetry import record_call
from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.orchestrator.activity import (
    ActivityEvent,
    ActivityPhase,
    ActivityStream,
    HeartbeatPayload,
    LlmCallPayload,
    SandboxExecPayload,
    ToolCallPayload,
    VerifierPassPayload,
)
from codeguardian.core.orchestrator.audit_anchor import AuditAnchor
from codeguardian.core.orchestrator.cancellation import (
    CancellationToken,
    wait_with_cancellation,
)
from codeguardian.core.orchestrator.capability_attenuation import (
    AttenuationRecord,
    attenuated_dispatch,
)
from codeguardian.core.orchestrator.consent import (
    ApplyRequest,
    ConsentOrigin,
    request_apply_consent,
)
from codeguardian.core.orchestrator.context_engine import (
    CompiledContext,
    ContextEngine,
)
from codeguardian.core.orchestrator.cost_ledger import CostLedger
from codeguardian.core.orchestrator.evidence import HotEvent, events_to_decision_log
from codeguardian.core.orchestrator.phase_graph import PhaseSlot
from codeguardian.core.orchestrator.projection import ProjectionTracker
from codeguardian.core.orchestrator.registry import AgentSpec
from codeguardian.core.orchestrator.workspace_snapshot import (
    RestoreRefusal,
    Snapshot,
    restore,
    snapshot_paths,
)
from codeguardian.core.plugins import PluginPermissions
from codeguardian.core.storage.sqlite_store import SQLiteStore
from codeguardian.core.telemetry import (
    MetricsCollector,
    NoopMetricsCollector,
    TraceContext,
)
from codeguardian.core.telemetry.metrics import PhaseTiming

if TYPE_CHECKING:
    from codeguardian.core.orchestrator.loop import (
        LoopContext,
        LoopResult,
        SlotExecution,
    )


__all__ = ["PhaseOutcome", "PhaseRuntime", "RuntimeWiring"]


_AUDIT_PHASE_MAP: dict[str, str] = {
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

_AUDIT_AGENT_NAMES: frozenset[str] = frozenset(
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

_DEFAULT_AGENT_PERMISSIONS = PluginPermissions(
    filesystem="sandbox_only",
    network=False,
    process_spawn=True,
    env_read=(),
)

_DEFAULT_HEARTBEAT_INTERVAL_S = 0.4


def _audit_phase_for(slot_name: str) -> str:
    return _AUDIT_PHASE_MAP.get(slot_name, "output")


def _audit_agent_for(agent_name: str) -> str:
    return agent_name if agent_name in _AUDIT_AGENT_NAMES else "orchestrator"


def _latency_ms(started_at: str, finished_at: str) -> int:
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        return max(0, int((end - start).total_seconds() * 1000))
    except (ValueError, AttributeError):
        return 0


def _failure_category(execution: SlotExecution) -> str | None:
    if execution.ok:
        return None
    err = execution.error
    if err is None:
        return None
    message = err.message.lower()
    if "timeout" in message or "timed out" in message or "exceeded its" in message:
        return "timeout"
    if "context" in message and ("exceed" in message or "overflow" in message):
        return "context_overflow"
    return None


def _outcome_for(execution: SlotExecution) -> str:
    """Map a phase result to a schema-valid ``agent_calls.outcome`` value."""
    if execution.ok:
        return "success"
    err = execution.error
    if err is None:
        return "refused"
    message = err.message.lower()
    if "timeout" in message or "timed out" in message or "exceeded its" in message:
        return "timeout"
    if "schema" in message:
        return "schema_violation"
    if "signature" in message:
        return "signature_drift"
    return "refused"


def _is_sandbox_slot(slot: PhaseSlot, agent_spec: AgentSpec) -> bool:
    """Return True when the slot or agent represents sandbox verification/execution."""
    slot_lower = slot.name.lower()
    if "sandbox" in slot_lower or "test_suite" in slot_lower:
        return True
    tags = {str(tag).lower() for tag in getattr(agent_spec, "capability_tags", ())}
    return "sandbox" in tags


def _is_verifier_slot(slot_name: str, agent_name: str) -> bool:
    """Return True when the slot or agent is an independent verifier."""
    return slot_name.startswith("verifier_") or "verifier" in agent_name.lower()


def _extract_event_fields(event: HotEvent) -> dict[str, Any]:
    """Extract normalized attributes from a ``HotEvent`` instance."""
    if isinstance(event, Mapping):
        return dict(event)
    raw = getattr(event, "__dict__", None)
    if isinstance(raw, Mapping):
        return dict(raw)
    fields: dict[str, Any] = {}
    for attr in (
        "kind",
        "event_type",
        "role",
        "agent",
        "tool",
        "tool_name",
        "target",
        "target_summary",
        "path",
        "file_path",
        "symbol",
        "step",
        "step_index",
        "total",
        "total_steps",
        "phase",
        "status",
        "outcome",
        "verdict",
        "verifier",
        "attempt",
        "reason",
        "message",
        "summary",
        "command",
        "command_summary",
        "passed",
        "passed_count",
        "failed",
        "failed_count",
        "duration_ms",
        "latency_ms",
        "output",
        "output_excerpt",
        "provider",
        "model",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "cost_usd",
        "error_code",
        "fill_percent",
    ):
        if hasattr(event, attr):
            fields[attr] = getattr(event, attr)
    return fields


def _coerce_activity_phase(
    raw_phase: Any, default: ActivityPhase = "completed"
) -> ActivityPhase:
    text = str(raw_phase or "").lower()
    if text in ("started", "start", "begin"):
        return "started"
    if text in ("progress", "running", "in_progress"):
        return "progress"
    if text in ("failed", "failure", "error", "refused"):
        return "failed"
    if text in ("completed", "complete", "done", "success", "passed"):
        return "completed"
    return default


@dataclass(slots=True)
class PhaseRuntime:
    """Mutable per-phase state carried between the wiring methods."""

    slot: PhaseSlot
    compiled_context: CompiledContext | None = None
    snapshot: Snapshot | None = None
    attenuation: AttenuationRecord | None = None
    trace: TraceContext | None = None
    agent_timeout_s: float | None = None
    context_refused: bool = False
    bus_start_offset: int = 0
    tool_step_counter: int = 0
    attempt_number: int = 1


@dataclass(frozen=True, slots=True)
class PhaseOutcome:
    """What the wiring restored and what it declined to restore."""

    rolled_back: tuple[str, ...] = ()
    rollback_refused: tuple[RestoreRefusal, ...] = ()


class RuntimeWiring:
    """Wires the Phase 13 and Phase 13.5 modules into a single runtime integration."""

    def __init__(
        self,
        *,
        store: SQLiteStore | None = None,
        run_id: str = "",
        audit_writer: Callable[[dict[str, Any]], str] | None = None,
        anchor: AuditAnchor | None = None,
        context_engine: ContextEngine | None = None,
        metrics: MetricsCollector | None = None,
        trace: TraceContext | None = None,
        cancellation_token: CancellationToken | None = None,
        default_agent_timeout_s: float | None = None,
        default_agent_permissions: PluginPermissions | None = None,
        apply_approver: Callable[[ApplyRequest], bool] | None = None,
        consent_origin: ConsentOrigin | None = None,
        repo_root: Path | None = None,
        config_home: Path | None = None,
        cost_ledger: CostLedger | None = None,
        activity_stream: ActivityStream | None = None,
        projection_tracker: ProjectionTracker | None = None,
        heartbeat_interval_s: float = _DEFAULT_HEARTBEAT_INTERVAL_S,
    ) -> None:
        self._store = store
        self._run_id = run_id
        self._audit_writer = audit_writer
        self._anchor = anchor
        self._context_engine = context_engine
        self._metrics: MetricsCollector = metrics or NoopMetricsCollector()
        self._trace = trace
        self._cancellation_token = cancellation_token
        self._default_agent_timeout_s = default_agent_timeout_s
        self._default_agent_permissions = (
            default_agent_permissions
            if default_agent_permissions is not None
            else _DEFAULT_AGENT_PERMISSIONS
        )
        self._apply_approver = apply_approver
        self._consent_origin = consent_origin
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._config_home = Path(config_home) if config_home is not None else None
        self._cost_ledger = cost_ledger
        self._activity_stream = activity_stream
        self._projection_tracker = projection_tracker
        self._heartbeat_interval_s = max(0.0, float(heartbeat_interval_s))
        self._slot_attempts: dict[str, int] = {}

    @property
    def cost_ledger(self) -> CostLedger | None:
        """The attached live ``CostLedger``, or ``None``."""
        return self._cost_ledger

    @property
    def activity_stream(self) -> ActivityStream | None:
        """The attached ordered ``ActivityStream``, or ``None``."""
        return self._activity_stream

    @property
    def projection_tracker(self) -> ProjectionTracker | None:
        """The attached ``ProjectionTracker``, or ``None``."""
        return self._projection_tracker

    def attach_observability(
        self,
        *,
        cost_ledger: CostLedger | None = None,
        activity_stream: ActivityStream | None = None,
        projection_tracker: ProjectionTracker | None = None,
    ) -> None:
        """Attach Phase 13.5 observability sinks created by ``run_loop``."""
        if cost_ledger is not None:
            self._cost_ledger = cost_ledger
        if activity_stream is not None:
            self._activity_stream = activity_stream
        if projection_tracker is not None:
            self._projection_tracker = projection_tracker

    def before_phase(
        self,
        slot: PhaseSlot,
        context: LoopContext,
    ) -> PhaseRuntime:
        """Prepare the runtime for one phase."""
        if (
            self._cost_ledger is None
            and getattr(context, "cost_ledger", None) is not None
        ):
            self._cost_ledger = context.cost_ledger
        if (
            self._activity_stream is None
            and getattr(context, "activity_stream", None) is not None
        ):
            self._activity_stream = context.activity_stream

        attempt = self._slot_attempts.get(slot.name, 0) + 1
        self._slot_attempts[slot.name] = attempt

        bus_offset = 0
        if context.evidence_bus is not None:
            with contextlib.suppress(Exception):
                bus_offset = len(context.evidence_bus.peek())

        runtime = PhaseRuntime(
            slot=slot,
            bus_start_offset=bus_offset,
            attempt_number=attempt,
        )

        workspace_paths = tuple(getattr(slot, "workspace_paths", ()))
        clone_root = getattr(context, "clone_root", None)
        if workspace_paths and clone_root is not None:
            with contextlib.suppress(CodeGuardianError):
                runtime.snapshot = snapshot_paths(clone_root, workspace_paths)

        if self._context_engine is not None:
            with contextlib.suppress(Exception):
                runtime.compiled_context = self._context_engine.compile_for(slot.name)
                if self._context_engine.should_refuse():
                    runtime.context_refused = True

        runtime.agent_timeout_s = (
            getattr(slot, "agent_timeout_s", None) or self._default_agent_timeout_s
        )

        if self._trace is not None:
            with contextlib.suppress(Exception):
                runtime.trace = self._trace.child(f"phase:{slot.name}")

        return runtime

    async def around_agent(
        self,
        slot: PhaseSlot,
        agent_spec: AgentSpec,
        agent_input: Any,
        runtime: PhaseRuntime,
        context: LoopContext,
    ) -> Any:
        """Invoke the agent under attenuation, cancellation, timeout, and live activity bridges."""
        if self._cancellation_token is not None:
            self._cancellation_token.check()

        is_sandbox = _is_sandbox_slot(slot, agent_spec)
        if is_sandbox:
            self._emit_sandbox_started(slot, agent_spec, runtime)

        start_mono = time.monotonic()
        ticker_stop = asyncio.Event()
        ticker_task: asyncio.Task[None] | None = None
        if self._activity_stream is not None and self._heartbeat_interval_s > 0:
            ticker_task = asyncio.create_task(
                self._run_activity_ticker(
                    slot=slot,
                    agent_spec=agent_spec,
                    runtime=runtime,
                    context=context,
                    start_mono=start_mono,
                    stop_event=ticker_stop,
                )
            )

        try:
            if "deterministic" in agent_spec.capability_tags:
                result = await self._invoke_with_timeout_and_cancel(
                    agent_spec,
                    agent_input,
                    runtime,
                )
            else:
                slot_permissions = getattr(slot, "agent_permissions", None)
                permissions = (
                    slot_permissions
                    if isinstance(slot_permissions, PluginPermissions)
                    else self._default_agent_permissions
                )
                clone_root = getattr(context, "clone_root", None)
                from codeguardian.core.prompts.versioning import prompts_root

                trusted_read_paths = (
                    *self._build_trusted_read_paths(slot, context),
                    prompts_root(),
                )

                with attenuated_dispatch(
                    agent_name=agent_spec.name,
                    agent_permissions=permissions,
                    parent_permissions=None,
                    skill_permissions=None,
                    sandbox_root=clone_root,
                    trusted_read_paths=trusted_read_paths,
                    phase=_audit_phase_for(slot.name),
                    audit_writer=self._audit_writer,
                    run_id=self._run_id,
                ) as attenuation:
                    runtime.attenuation = attenuation
                    self._record_read_grants(slot, agent_spec, runtime, attenuation)
                    result = await self._invoke_with_timeout_and_cancel(
                        agent_spec,
                        agent_input,
                        runtime,
                    )

            self._flush_live_bus_events(slot, agent_spec, runtime, context)
            if is_sandbox:
                elapsed_ms = max(0, int((time.monotonic() - start_mono) * 1000))
                self._emit_sandbox_finished(
                    slot=slot,
                    agent_spec=agent_spec,
                    runtime=runtime,
                    output=result,
                    error=None,
                    duration_ms=elapsed_ms,
                )
            return result
        except BaseException as exc:
            self._flush_live_bus_events(slot, agent_spec, runtime, context)
            if is_sandbox:
                elapsed_ms = max(0, int((time.monotonic() - start_mono) * 1000))
                self._emit_sandbox_finished(
                    slot=slot,
                    agent_spec=agent_spec,
                    runtime=runtime,
                    output=None,
                    error=exc,
                    duration_ms=elapsed_ms,
                )
            raise
        finally:
            ticker_stop.set()
            if ticker_task is not None:
                ticker_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ticker_task

    async def _run_activity_ticker(
        self,
        *,
        slot: PhaseSlot,
        agent_spec: AgentSpec,
        runtime: PhaseRuntime,
        context: LoopContext,
        start_mono: float,
        stop_event: asyncio.Event,
    ) -> None:
        """Periodically flush new ``EvidenceBus`` events and emit heartbeat ticks."""
        estimated_ms = (
            int(runtime.agent_timeout_s * 1000)
            if runtime.agent_timeout_s is not None
            else None
        )
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self._heartbeat_interval_s
                )
                break
            except TimeoutError:
                pass

            self._flush_live_bus_events(slot, agent_spec, runtime, context)
            stream = self._activity_stream
            if stream is None:
                continue
            elapsed_ms = max(1, int((time.monotonic() - start_mono) * 1000))
            with contextlib.suppress(Exception):
                stream.emit(
                    slot=slot.name,
                    kind="heartbeat",
                    summary=f"{agent_spec.name} running ({elapsed_ms} ms)",
                    payload=HeartbeatPayload(
                        slot=slot.name,
                        message=f"{agent_spec.name} running ({elapsed_ms} ms)",
                        elapsed_ms=elapsed_ms,
                        estimated_ms=estimated_ms,
                    ),
                )

    def _flush_live_bus_events(
        self,
        slot: PhaseSlot,
        agent_spec: AgentSpec,
        runtime: PhaseRuntime,
        context: LoopContext,
    ) -> None:
        """Non-destructively bridge any new ``EvidenceBus`` events into ``ActivityStream``."""
        if self._activity_stream is None or context.evidence_bus is None:
            return
        with contextlib.suppress(Exception):
            peeked = context.evidence_bus.peek()
            if len(peeked) > runtime.bus_start_offset:
                self._bridge_evidence_slice(
                    slot_name=slot.name,
                    agent_name=agent_spec.name,
                    runtime=runtime,
                    events=peeked[runtime.bus_start_offset :],
                    start_index=runtime.bus_start_offset,
                )

    def _bridge_evidence_slice(
        self,
        *,
        slot_name: str,
        agent_name: str,
        runtime: PhaseRuntime,
        events: Sequence[HotEvent],
        start_index: int = 0,
    ) -> None:
        """Convert ``HotEvent`` records into idempotent ``ActivityEvent`` emissions."""
        stream = self._activity_stream
        if stream is None or not events:
            return

        total_known = len(events) if len(events) > 1 else None
        for offset, ev in enumerate(events):
            global_idx = start_index + offset
            idem_key = f"{self._run_id}:{slot_name}:attempt-{runtime.attempt_number}:ev-{global_idx}"
            with contextlib.suppress(Exception):
                self._emit_hot_event_as_activity(
                    stream=stream,
                    slot_name=slot_name,
                    agent_name=agent_name,
                    runtime=runtime,
                    event=ev,
                    idempotency_key=idem_key,
                    fallback_total=total_known,
                )

    def _emit_hot_event_as_activity(
        self,
        *,
        stream: ActivityStream,
        slot_name: str,
        agent_name: str,
        runtime: PhaseRuntime,
        event: HotEvent,
        idempotency_key: str,
        fallback_total: int | None = None,
    ) -> ActivityEvent:
        """Map one ``HotEvent`` to a typed ``ActivityEvent`` and emit it."""
        type_name = type(event).__name__
        fields = _extract_event_fields(event)
        ev_kind = str(
            fields.get("kind") or fields.get("event_type") or type_name
        ).lower()
        role = str(fields.get("role") or fields.get("agent") or agent_name)

        if "sandbox" in ev_kind or "test_suite" in ev_kind:
            cmd = str(
                fields.get("command_summary")
                or fields.get("command")
                or f"{slot_name} test"
            )
            phase = _coerce_activity_phase(
                fields.get("phase") or fields.get("status"),
                default="completed",
            )
            passed = int(fields.get("passed_count") or fields.get("passed") or 0)
            failed = int(fields.get("failed_count") or fields.get("failed") or 0)
            dur = fields.get("duration_ms") or fields.get("latency_ms")
            excerpt = str(fields.get("output_excerpt") or fields.get("output") or "")
            summary = str(fields.get("summary") or f"Sandbox {cmd} ({phase})")
            return stream.emit(
                slot=slot_name,
                kind="sandbox_exec",
                summary=summary,
                payload=SandboxExecPayload(
                    slot=slot_name,
                    command_summary=cmd,
                    phase=phase,
                    passed_count=max(0, passed),
                    failed_count=max(0, failed),
                    duration_ms=int(dur) if dur is not None else None,
                    output_excerpt=excerpt,
                ),
                idempotency_key=idempotency_key,
            )

        if "verifier" in ev_kind or "verdict" in ev_kind:
            verifier = str(fields.get("verifier") or agent_name)
            attempt = int(fields.get("attempt") or runtime.attempt_number)
            verdict = str(fields.get("verdict") or fields.get("outcome") or "pass")
            reason = str(fields.get("reason") or fields.get("message") or "")
            dur = fields.get("duration_ms") or fields.get("latency_ms")
            summary = str(fields.get("summary") or f"{verifier} verdict: {verdict}")
            return stream.emit(
                slot=slot_name,
                kind="verifier_pass",
                summary=summary,
                payload=VerifierPassPayload(
                    slot=slot_name,
                    verifier=verifier,
                    attempt=max(1, attempt),
                    verdict=verdict,
                    reason=reason,
                    duration_ms=int(dur) if dur is not None else None,
                ),
                idempotency_key=idempotency_key,
            )

        if "llm" in ev_kind or "model" in ev_kind:
            provider = str(fields.get("provider") or "unknown")
            model = str(fields.get("model") or "unknown")
            phase = _coerce_activity_phase(
                fields.get("phase") or fields.get("status"),
                default="completed",
            )
            dur = fields.get("latency_ms") or fields.get("duration_ms")
            raw_cost = fields.get("cost_usd")
            summary = str(
                fields.get("summary") or f"{role} model call ({provider}/{model})"
            )
            return stream.emit(
                slot=slot_name,
                kind="llm_call",
                summary=summary,
                payload=LlmCallPayload(
                    role=role,
                    provider=provider,
                    model=model,
                    phase=phase,
                    latency_ms=int(dur) if dur is not None else None,
                    input_tokens=max(0, int(fields.get("input_tokens") or 0)),
                    output_tokens=max(0, int(fields.get("output_tokens") or 0)),
                    cached_tokens=max(0, int(fields.get("cached_tokens") or 0)),
                    cost_usd=float(raw_cost) if raw_cost is not None else None,
                    error_code=(
                        str(fields["error_code"])
                        if fields.get("error_code") is not None
                        else None
                    ),
                ),
                idempotency_key=idempotency_key,
            )

        if "budget" in ev_kind or "heartbeat" in ev_kind:
            msg = str(
                fields.get("message")
                or fields.get("summary")
                or f"{type_name} in {slot_name}"
            )
            elapsed = max(0, int(fields.get("elapsed_ms") or 0))
            return stream.emit(
                slot=slot_name,
                kind="heartbeat",
                summary=msg,
                payload=HeartbeatPayload(
                    slot=slot_name,
                    message=msg,
                    elapsed_ms=elapsed,
                ),
                idempotency_key=idempotency_key,
            )

        runtime.tool_step_counter += 1
        raw_step = fields.get("step_index") or fields.get("step")
        step_index = (
            max(1, int(raw_step)) if raw_step is not None else runtime.tool_step_counter
        )
        raw_total = fields.get("total_steps") or fields.get("total")
        total_steps = (
            max(step_index, int(raw_total))
            if raw_total is not None
            else (
                max(step_index, fallback_total)
                if fallback_total is not None and fallback_total >= step_index
                else None
            )
        )
        tool_name = str(fields.get("tool_name") or fields.get("tool") or type_name)
        target = str(
            fields.get("target_summary")
            or fields.get("target")
            or fields.get("path")
            or fields.get("file_path")
            or fields.get("symbol")
            or slot_name
        )
        phase = _coerce_activity_phase(
            fields.get("phase") or fields.get("status"),
            default="completed",
        )
        dur = fields.get("duration_ms") or fields.get("latency_ms")
        outcome = str(fields.get("outcome") or fields.get("message") or "")
        step_label = (
            f"step {step_index} of {total_steps}"
            if total_steps is not None
            else f"step {step_index}"
        )
        summary = str(
            fields.get("summary") or f"{role}: {tool_name} on {target} ({step_label})"
        )
        return stream.emit(
            slot=slot_name,
            kind="tool_call",
            summary=summary,
            payload=ToolCallPayload(
                role=role,
                tool_name=tool_name,
                target_summary=target,
                step_index=step_index,
                total_steps=total_steps,
                phase=phase,
                duration_ms=int(dur) if dur is not None else None,
                outcome=outcome,
            ),
            idempotency_key=idempotency_key,
        )

    def _emit_sandbox_started(
        self,
        slot: PhaseSlot,
        agent_spec: AgentSpec,
        runtime: PhaseRuntime,
    ) -> None:
        stream = self._activity_stream
        if stream is None:
            return
        cmd = f"{agent_spec.name} ({slot.name})"
        idem_key = (
            f"{self._run_id}:{slot.name}:attempt-{runtime.attempt_number}:sandbox-start"
        )
        with contextlib.suppress(Exception):
            stream.emit(
                slot=slot.name,
                kind="sandbox_exec",
                summary=f"Starting sandbox execution for {slot.name}",
                payload=SandboxExecPayload(
                    slot=slot.name,
                    command_summary=cmd,
                    phase="started",
                ),
                idempotency_key=idem_key,
            )

    def _emit_sandbox_finished(
        self,
        *,
        slot: PhaseSlot,
        agent_spec: AgentSpec,
        runtime: PhaseRuntime,
        output: Any,
        error: BaseException | None,
        duration_ms: int,
    ) -> None:
        stream = self._activity_stream
        if stream is None:
            return
        passed = int(getattr(output, "passed", getattr(output, "passed_count", 0)) or 0)
        failed = int(getattr(output, "failed", getattr(output, "failed_count", 0)) or 0)
        excerpt = str(
            getattr(output, "output", getattr(output, "summary", ""))
            or (str(error) if error is not None else "")
        )
        ok = error is None and bool(
            getattr(output, "ok", getattr(output, "passed", True))
        )
        phase: ActivityPhase = "completed" if ok else "failed"
        cmd = str(getattr(output, "command", f"{agent_spec.name} ({slot.name})"))
        summary = (
            f"Sandbox {slot.name} passed ({passed} passed, {failed} failed)"
            if ok
            else f"Sandbox {slot.name} failed ({passed} passed, {failed} failed)"
        )
        idem_key = (
            f"{self._run_id}:{slot.name}:attempt-{runtime.attempt_number}:sandbox-end"
        )
        with contextlib.suppress(Exception):
            stream.emit(
                slot=slot.name,
                kind="sandbox_exec",
                summary=summary,
                payload=SandboxExecPayload(
                    slot=slot.name,
                    command_summary=cmd,
                    phase=phase,
                    passed_count=max(0, passed),
                    failed_count=max(0, failed),
                    duration_ms=duration_ms,
                    output_excerpt=excerpt,
                ),
                idempotency_key=idem_key,
            )

    def _emit_verifier_outcome(
        self,
        slot: PhaseSlot,
        execution: SlotExecution,
        runtime: PhaseRuntime,
    ) -> None:
        stream = self._activity_stream
        if stream is None or not _is_verifier_slot(slot.name, execution.agent_name):
            return
        verdict = str(
            getattr(execution.output, "verdict", "pass" if execution.ok else "fail")
        )
        reason = str(
            getattr(execution.output, "reason", "")
            or (execution.error.message if execution.error is not None else "")
        )
        dur = _latency_ms(execution.started_at, execution.finished_at)
        idem_key = (
            f"{self._run_id}:{slot.name}:attempt-{runtime.attempt_number}:verifier-end"
        )
        with contextlib.suppress(Exception):
            stream.emit(
                slot=slot.name,
                kind="verifier_pass",
                summary=f"{execution.agent_name} verdict: {verdict}",
                payload=VerifierPassPayload(
                    slot=slot.name,
                    verifier=execution.agent_name,
                    attempt=runtime.attempt_number,
                    verdict=verdict,
                    reason=reason,
                    duration_ms=dur,
                ),
                idempotency_key=idem_key,
            )

    def _build_trusted_read_paths(
        self,
        slot: PhaseSlot,
        context: LoopContext,
    ) -> tuple[Path, ...]:
        """Collect canonical, deduplicated read-only paths outside the clone."""
        candidates: list[Path] = []
        if self._repo_root is not None:
            candidates.append(self._repo_root)
        if self._config_home is not None:
            candidates.append(self._config_home)

        package_root = Path(__file__).resolve().parents[2]
        candidates.append(package_root)

        for prefix in (sys.prefix, sys.base_prefix):
            if prefix:
                candidates.append(Path(prefix))

        clone_root = getattr(context, "clone_root", None)
        base_root = self._repo_root or clone_root
        for raw_path in getattr(slot, "read_paths", ()):
            path = Path(raw_path)
            if not path.is_absolute() and base_root is not None:
                path = Path(base_root) / path
            candidates.append(path)

        canonical_clone: str | None = None
        if clone_root is not None:
            with contextlib.suppress(OSError, ValueError):
                canonical_clone = os.path.realpath(os.path.abspath(str(clone_root)))

        seen: set[str] = set()
        resolved: list[Path] = []
        for candidate in candidates:
            try:
                canon = os.path.realpath(os.path.abspath(str(candidate)))
            except (OSError, ValueError):
                continue
            if not os.path.exists(canon):
                continue
            if canonical_clone is not None and canon == canonical_clone:
                continue
            if canon in seen:
                continue
            seen.add(canon)
            resolved.append(Path(canon))

        return tuple(resolved)

    def _record_read_grants(
        self,
        slot: PhaseSlot,
        agent_spec: AgentSpec,
        runtime: PhaseRuntime,
        attenuation: AttenuationRecord,
    ) -> None:
        """Record active read-only extra paths on the trace span or fallback audit."""
        if not attenuation.trusted_read_paths:
            return
        if runtime.trace is not None and hasattr(runtime.trace, "set_attribute"):
            with contextlib.suppress(Exception):
                runtime.trace.set_attribute(
                    "attenuation.trusted_read_paths",
                    list(attenuation.trusted_read_paths),
                )
        if self._audit_writer is not None and attenuation.audit_hash is None:
            with contextlib.suppress(Exception):
                self._audit_writer(
                    {
                        "run_id": self._run_id,
                        "phase": _audit_phase_for(slot.name),
                        "agent": _audit_agent_for(agent_spec.name),
                        "result": {
                            "status": "success",
                            "attenuation": {
                                "agent": agent_spec.name,
                                "trusted_read_paths": list(
                                    attenuation.trusted_read_paths
                                ),
                            },
                        },
                    }
                )

    async def _invoke_with_timeout_and_cancel(
        self,
        agent_spec: AgentSpec,
        agent_input: Any,
        runtime: PhaseRuntime,
    ) -> Any:
        """Run the agent with the configured timeout and cancellation token."""
        coro = agent_spec.agent.run(agent_input)
        if self._cancellation_token is not None:
            coro = wait_with_cancellation(coro, self._cancellation_token)

        if runtime.agent_timeout_s is not None:
            try:
                async with asyncio.timeout(runtime.agent_timeout_s):
                    return await coro
            except TimeoutError as exc:
                raise CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"agent {agent_spec.name!r} exceeded its {runtime.agent_timeout_s}s timeout",
                    details={
                        "slot": runtime.slot.name,
                        "agent": agent_spec.name,
                        "timeout_s": runtime.agent_timeout_s,
                    },
                ) from exc
        return await coro

    async def after_phase(
        self,
        slot: PhaseSlot,
        execution: SlotExecution,
        runtime: PhaseRuntime,
        context: LoopContext,
    ) -> PhaseOutcome:
        """Finalize one phase: bridge events, rollback, cold tier, metrics, trace."""
        if execution.events:
            self._bridge_evidence_slice(
                slot_name=slot.name,
                agent_name=execution.agent_name,
                runtime=runtime,
                events=execution.events,
                start_index=runtime.bus_start_offset,
            )
        self._emit_verifier_outcome(slot, execution, runtime)

        outcome = PhaseOutcome()
        if not execution.ok and runtime.snapshot is not None:
            try:
                result = restore(runtime.snapshot)
                outcome = PhaseOutcome(
                    rolled_back=result.restored,
                    rollback_refused=result.refused,
                )
            except CodeGuardianError:
                outcome = PhaseOutcome()

        self._record_cold_tier(slot, execution, runtime, context)
        self._record_metrics(execution, runtime)
        if self._context_engine is not None and execution.ok:
            with contextlib.suppress(Exception):
                self._context_engine.record_phase(slot.name, execution.output)
        return outcome

    async def before_apply(
        self,
        slot: PhaseSlot,
        diff: str,
        context: LoopContext,
    ) -> bool:
        """Request apply consent for a diff."""
        if (
            self._store is None
            or self._audit_writer is None
            or self._consent_origin is None
        ):
            return True

        blast = context.results.get("blast")
        if blast is None:
            return True

        target_path = str(getattr(blast, "target_path", "") or "")
        recommendation = str(
            getattr(blast, "recommendation_adjusted", "review") or "review"
        )
        try:
            consent = request_apply_consent(
                store=self._store,
                run_id=self._run_id,
                diff=diff,
                target_path=target_path,
                blast_recommendation=recommendation,
                origin=self._consent_origin,
                approve=self._apply_approver or (lambda _req: False),
                audit_writer=self._audit_writer,
                granted_by="orchestrator",
            )
            return consent.approved
        except CodeGuardianError:
            return False

    async def after_run(
        self,
        loop_result: LoopResult,
        audit_entries: Sequence[Mapping[str, Any]],
    ) -> None:
        """Write the audit chain's head to the external anchor."""
        del loop_result
        if self._anchor is None:
            return
        head = ""
        if audit_entries:
            head = str(audit_entries[-1].get("entry_hash") or "")
        with contextlib.suppress(Exception):
            self._anchor.write_head(head, None)

    def _record_cold_tier(
        self,
        slot: PhaseSlot,
        execution: SlotExecution,
        runtime: PhaseRuntime,
        context: LoopContext,
    ) -> None:
        if self._store is None:
            return
        events = execution.events or ()
        decision_log = events_to_decision_log(events) if events else None
        attenuation_entry = (
            runtime.attenuation.to_decision_log_entry()
            if runtime.attenuation is not None
            else None
        )
        if decision_log is not None and attenuation_entry is not None:
            decision_log = [*decision_log, attenuation_entry]
        elif attenuation_entry is not None:
            decision_log = [attenuation_entry]
        target_symbol = None
        blast = context.results.get("blast")
        if blast is not None:
            target_symbol = getattr(blast, "target_qualified_name", None)
        with contextlib.suppress(Exception):
            record_call(
                self._store,
                role=execution.agent_name,
                run_id=self._run_id,
                outcome=_outcome_for(execution),
                failure_category=_failure_category(execution),
                target_symbol=target_symbol,
                latency_ms=_latency_ms(execution.started_at, execution.finished_at),
                decision_log=decision_log,
            )

    def _record_metrics(
        self,
        execution: SlotExecution,
        runtime: PhaseRuntime,
    ) -> None:
        trace = runtime.trace or self._trace
        if trace is None:
            return
        timing = PhaseTiming(
            trace=trace,
            phase_name=execution.slot_name,
            agent_name=execution.agent_name,
            started_at=execution.started_at,
            finished_at=execution.finished_at,
            ok=execution.ok,
            retries=0,
            error_message=(
                execution.error.message if execution.error is not None else None
            ),
        )
        with contextlib.suppress(Exception):
            self._metrics.record_phase_timing(timing)
