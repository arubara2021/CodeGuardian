"""Concrete ``Orchestrator`` Protocol implementation.

Thin layer over ``loop.run_loop``. The loop walks the graph and
returns a ``LoopResult``; this class translates between the Protocol's
``RunConfig``/``RunResult`` surface and the loop's typed arguments,
inserts and updates the ``runs`` row, and constructs the artifact
paths a ``RunResult`` carries.

The class accepts an ``observer=`` keyword that fires per phase. The
deep test uses the observer to recover per-stage granularity that
``RunResult`` does not carry; a CLI does not need to supply one. The
observer is not part of the Protocol; it is a CodeGuardian-specific
extension for the harness's own tests.

Phase 13.5 exposes three top-level async control-flow methods guarded by
idempotency keys:

* ``resume_interrupt`` resolves a persisted ``PendingInterrupt`` and
  resumes execution from the checkpoint boundary.
* ``cancel_slot`` cancels an individual slot's hierarchical
  ``CancellationToken`` scope, performs workspace snapshot rollback when
  registered, and leaves the parent run token intact.
* ``retry_checkpoint`` rewinds a run to a target slot in either
  ``"clean_slate"`` or ``"prior_attempt"`` mode and replays from that
  checkpoint.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.storage.sqlite_store import SQLiteStore
from codeguardian.interfaces.orchestrator import (
    RunConfig,
    RunMode,
    RunResult,
    RunState,
    RunStatus,
)

from .cancellation import CancellationToken
from .checkpoint_supervisor import CheckpointSupervisor
from .checkpointing import (
    RetryMode,
    prepare_slot_retry,
    read_checkpoint,
    read_checkpoint_by_id,
    resolve_checkpoint_interrupt,
)
from .loop import AuditWriter, LoopObserver, LoopResult, SlotInputFactory, run_loop
from .phase_graph import PhaseGraph
from .phase_graphs import LEGACY_GRAPH
from .registry import AgentRegistry, SlotResolver
from .runtime_wiring import RuntimeWiring
from .workspace_snapshot import Snapshot, restore

__all__ = ["CancelSlotResult", "LangGraphOrchestrator", "SlotCancelResult"]


ResumeFactory = Callable[[str, tuple[str, ...]], Mapping[str, Any]]
"""Reconstructs prior slot results for a resume."""


@dataclass(frozen=True, slots=True)
class SlotCancelResult:
    """Outcome of a scoped slot cancellation request."""

    run_id: str
    slot_name: str
    cancelled: bool
    scope: str
    reason: str
    rolled_back: tuple[str, ...] = ()
    idempotency_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this cancellation result into a JSON-safe dictionary."""
        return {
            "run_id": self.run_id,
            "slot_name": self.slot_name,
            "cancelled": self.cancelled,
            "scope": self.scope,
            "reason": self.reason,
            "rolled_back": list(self.rolled_back),
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SlotCancelResult:
        """Deserialize a ``SlotCancelResult`` from stored JSON."""
        raw_rolled = data.get("rolled_back") or ()
        return cls(
            run_id=str(data["run_id"]),
            slot_name=str(data["slot_name"]),
            cancelled=bool(data["cancelled"]),
            scope=str(data.get("scope") or f"slot:{data['slot_name']}"),
            reason=str(data.get("reason") or ""),
            rolled_back=tuple(str(item) for item in raw_rolled),
            idempotency_key=(
                str(data["idempotency_key"])
                if data.get("idempotency_key") is not None
                else None
            ),
        )


CancelSlotResult = SlotCancelResult


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _run_coroutine_sync(coro: Any) -> Any:
    """Run a coroutine from synchronous code."""
    import contextvars

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    captured = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(captured.run, asyncio.run, coro)
        return future.result()


def _now_dt() -> datetime:
    """Return the current UTC time."""
    return datetime.now(UTC)


def _repo_id(url: str) -> str:
    """Return the sixteen-character repo identifier for ``url``."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _graph_for_mode(mode: RunMode) -> PhaseGraph:
    """Return the PhaseGraph for ``mode``."""
    if mode == "legacy":
        return LEGACY_GRAPH
    raise CodeGuardianError(
        ErrorCode.SYS_NOT_IMPLEMENTED,
        f"run mode {mode!r} is not supported; only 'legacy' ships in v1",
        details={"mode": mode},
    )


def _table_exists(store: SQLiteStore, table_name: str) -> bool:
    """Return True when ``table_name`` exists in the SQLite database."""
    try:
        rows = store.query(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table_name,),
        )
    except CodeGuardianError:
        return False
    return bool(rows)


def _request_fingerprint(operation: str, run_id: str, params: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for an idempotent operation."""
    canonical = json.dumps(
        {
            "operation": operation,
            "run_id": run_id,
            "params": dict(params),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _serialize_run_result(result: RunResult) -> dict[str, Any]:
    """Serialize a ``RunResult`` into a JSON-compatible dictionary."""
    return {
        "run_id": result.run_id,
        "status": result.status,
        "started_at": result.started_at.isoformat(),
        "finished_at": result.finished_at.isoformat(),
        "artifact_dir": str(result.artifact_dir),
        "diff_path": str(result.diff_path) if result.diff_path is not None else None,
        "blast_radius_path": (
            str(result.blast_radius_path)
            if result.blast_radius_path is not None
            else None
        ),
        "verification_path": (
            str(result.verification_path)
            if result.verification_path is not None
            else None
        ),
        "audit_path": str(result.audit_path) if result.audit_path is not None else None,
        "error": result.error,
    }


def _deserialize_run_result(data: Mapping[str, Any]) -> RunResult:
    """Reconstruct a ``RunResult`` from a serialized dictionary."""
    return RunResult(
        run_id=str(data["run_id"]),
        status=str(data["status"]),  # type: ignore[arg-type]
        started_at=datetime.fromisoformat(str(data["started_at"])),
        finished_at=datetime.fromisoformat(str(data["finished_at"])),
        artifact_dir=Path(str(data["artifact_dir"])),
        diff_path=Path(str(data["diff_path"]))
        if data.get("diff_path") is not None
        else None,
        blast_radius_path=(
            Path(str(data["blast_radius_path"]))
            if data.get("blast_radius_path") is not None
            else None
        ),
        verification_path=(
            Path(str(data["verification_path"]))
            if data.get("verification_path") is not None
            else None
        ),
        audit_path=(
            Path(str(data["audit_path"]))
            if data.get("audit_path") is not None
            else None
        ),
        error=str(data["error"]) if data.get("error") is not None else None,
    )


class LangGraphOrchestrator:
    """Concrete Orchestrator Protocol implementation."""

    def __init__(
        self,
        *,
        store: SQLiteStore,
        registry: AgentRegistry,
        supervisor: CheckpointSupervisor,
        audit_writer: AuditWriter,
        input_factory: SlotInputFactory,
        artifact_root: Path,
        clone_root: Path | None = None,
        repo_root: Path | None = None,
        config_home: Path | None = None,
        context_budget_factory: Callable[[RunConfig], Any] | None = None,
        observer: LoopObserver | None = None,
        resume_factory: ResumeFactory | None = None,
        side_effect_slots: frozenset[str] = frozenset({"sandbox_verify"}),
        audit_path_for: Callable[[str], Path] | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._supervisor = supervisor
        self._audit_writer = audit_writer
        self._input_factory = input_factory
        self._artifact_root = Path(artifact_root)
        self._clone_root = Path(clone_root) if clone_root is not None else None
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._config_home = Path(config_home) if config_home is not None else None
        self._context_budget_factory = context_budget_factory
        self._observer = observer
        self._resume_factory = resume_factory
        self._side_effect_slots = side_effect_slots
        # The audit writer owns the canonical log location. Accepting it as a
        # resolver keeps RunResult.audit_path pointing at the same file the
        # writer appends to and `cg audit` verifies, instead of guessing a
        # second location under artifact_dir that never exists.
        self._audit_path_for = audit_path_for
        self._run_tokens: dict[str, CancellationToken] = {}
        self._slot_snapshots: dict[tuple[str, str], Snapshot] = {}
        self._idempotency_cache: dict[str, tuple[str, str, dict[str, Any]]] = {}
        self._idempotency_locks: dict[str, asyncio.Lock] = {}

    def get_cancellation_token(self, run_id: str) -> CancellationToken | None:
        """Return the active root ``CancellationToken`` for ``run_id``, if any."""
        return self._run_tokens.get(run_id)

    def register_slot_snapshot(
        self,
        run_id: str,
        slot_name: str,
        snapshot: Snapshot,
    ) -> None:
        """Register a workspace ``Snapshot`` to restore if ``slot_name`` is cancelled."""
        self._slot_snapshots[(run_id, slot_name)] = snapshot

    def run(
        self,
        config: RunConfig,
        *,
        run_id: str | None = None,
        observer: LoopObserver | None = None,
    ) -> RunResult:
        """Start a run and block until it completes or stops."""
        graph = _graph_for_mode(config.mode)
        resolved_run_id = run_id or str(uuid.uuid4())
        started_at = _now_dt()
        repo_id = _repo_id(config.url)
        artifact_dir = self._artifact_root / repo_id / "runs" / resolved_run_id

        self._ensure_run_row(
            run_id=resolved_run_id,
            repo_id=repo_id,
            config=config,
            artifact_dir=artifact_dir,
            started_at=started_at,
        )

        context_budget = None
        if self._context_budget_factory is not None:
            try:
                context_budget = self._context_budget_factory(config)
            except Exception:
                context_budget = None

        prev_observer = self._observer
        if observer is not None:
            self._observer = observer
        try:
            loop_result = self._run_loop_sync(
                graph=graph,
                run_id=resolved_run_id,
                config=config,
                context_budget=context_budget,
            )
        except CodeGuardianError:
            self._finalize_run(resolved_run_id, "failure", _now_dt())
            raise
        finally:
            self._observer = prev_observer

        final_status: RunStatus = "success" if not loop_result.failed else "failure"
        if loop_result.stop_reason == "paused":
            final_status = "paused"
        elif loop_result.stop_reason == "context_overflow":
            final_status = "stopped"
        self._finalize_run(resolved_run_id, final_status, _now_dt())

        return self._build_run_result(
            run_id=resolved_run_id,
            status=final_status,
            started_at=started_at,
            artifact_dir=artifact_dir,
            error=loop_result.error,
        )

    def resume(self, run_id: str) -> RunResult:
        """Resume a run from its last successful checkpoint."""
        if self._resume_factory is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "resume requires a resume_factory on the orchestrator; "
                "Phase 14 will wire one from the run's artifacts",
                details={"run_id": run_id},
            )

        row = self._read_run(run_id)
        graph = _graph_for_mode(self._mode_from_row(row))
        plan = self._supervisor.build_resume_plan(run_id, graph=graph)
        initial_results = self._resume_factory(run_id, plan.completed_phases)

        config = RunConfig(
            url=str(row["url"]),
            target=str(row["target_path"] or ""),
            directive=str(row["directive"] or ""),
            mode=self._mode_from_row(row),
            verify=bool(row["verification_enabled"]),
            apply=False,
        )
        artifact_dir = Path(str(row["artifact_dir"]))
        started_at = datetime.fromisoformat(str(row["started_at"]))

        loop_result = self._run_loop_sync(
            graph=graph,
            run_id=run_id,
            config=config,
            context_budget=None,
            resume_after=plan.resume_after_phase,
            initial_results=initial_results,
            initial_completed=plan.completed_phases,
        )

        final_status: RunStatus = "success" if not loop_result.failed else "failure"
        if loop_result.stop_reason == "paused":
            final_status = "paused"
        elif loop_result.stop_reason == "context_overflow":
            final_status = "stopped"
        self._finalize_run(run_id, final_status, _now_dt())

        return self._build_run_result(
            run_id=run_id,
            status=final_status,
            started_at=started_at,
            artifact_dir=artifact_dir,
            error=loop_result.error,
        )

    def pause(self, run_id: str) -> None:
        """Request a pause after the current phase completes."""
        self._require_run(run_id)
        self._store.execute(
            "UPDATE runs SET status = 'paused' WHERE run_id = ?",
            (run_id,),
        )

    def get_state(self, run_id: str) -> RunState:
        """Return the current state of a run."""
        row = self._read_run(run_id)
        checkpoint = read_checkpoint(self._store, run_id)
        if checkpoint is not None:
            current = checkpoint.phase
            completed = checkpoint.completed_phases
            pending = checkpoint.pending_phases
            retries = checkpoint.retries
        else:
            graph = _graph_for_mode(self._mode_from_row(row))
            current = graph.entry
            completed = ()
            pending = graph.slot_names()
            retries = 0
        return RunState(
            run_id=run_id,
            current_phase=current,
            completed_phases=completed,
            pending_phases=pending,
            retries=retries,
            paused=str(row["status"]) == "paused",
        )

    async def resume_interrupt(
        self,
        run_id: str,
        resolution: Mapping[str, Any] | None = None,
        *,
        interrupt_id: str | None = None,
        resolved_by: str | None = None,
        idempotency_key: str | None = None,
        resume_execution: bool = True,
    ) -> RunResult:
        """Resolve an active ``PendingInterrupt`` and resume the run idempotently."""
        params = {
            "interrupt_id": interrupt_id,
            "resolution": dict(resolution) if resolution is not None else None,
            "resolved_by": resolved_by,
            "resume_execution": resume_execution,
        }
        return await self._execute_idempotent(
            operation="resume_interrupt",
            run_id=run_id,
            idempotency_key=idempotency_key,
            params=params,
            serializer=_serialize_run_result,
            deserializer=_deserialize_run_result,
            fn=lambda: self._resume_interrupt_impl(
                run_id=run_id,
                resolution=resolution,
                interrupt_id=interrupt_id,
                resolved_by=resolved_by,
                resume_execution=resume_execution,
            ),
        )

    async def cancel_slot(
        self,
        run_id: str,
        slot_name: str,
        *,
        reason: str | None = None,
        group: str | None = None,
        rollback: bool = True,
        idempotency_key: str | None = None,
    ) -> SlotCancelResult:
        """Cancel a single slot scope with optional workspace rollback, guarded by idempotency."""
        params = {
            "slot_name": slot_name,
            "reason": reason,
            "group": group,
            "rollback": rollback,
        }
        return await self._execute_idempotent(
            operation="cancel_slot",
            run_id=run_id,
            idempotency_key=idempotency_key,
            params=params,
            serializer=lambda item: item.to_dict(),
            deserializer=SlotCancelResult.from_dict,
            fn=lambda: self._cancel_slot_impl(
                run_id=run_id,
                slot_name=slot_name,
                reason=reason,
                group=group,
                rollback=rollback,
                idempotency_key=idempotency_key,
            ),
        )

    async def retry_checkpoint(
        self,
        run_id: str,
        *,
        checkpoint_id: str | None = None,
        slot_name: str | None = None,
        mode: RetryMode = "clean_slate",
        prior_output: Any = None,
        prior_error: CodeGuardianError | str | None = None,
        operator_guidance: str | None = None,
        idempotency_key: str | None = None,
        execute: bool = True,
    ) -> RunResult:
        """Rewind a run to a target slot and replay from that checkpoint, guarded by idempotency."""
        params = {
            "checkpoint_id": checkpoint_id,
            "slot_name": slot_name,
            "mode": mode,
            "prior_output": prior_output,
            "prior_error": (
                prior_error.message
                if isinstance(prior_error, CodeGuardianError)
                else prior_error
            ),
            "operator_guidance": operator_guidance,
            "execute": execute,
        }
        return await self._execute_idempotent(
            operation="retry_checkpoint",
            run_id=run_id,
            idempotency_key=idempotency_key,
            params=params,
            serializer=_serialize_run_result,
            deserializer=_deserialize_run_result,
            fn=lambda: self._retry_checkpoint_impl(
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                slot_name=slot_name,
                mode=mode,
                prior_output=prior_output,
                prior_error=prior_error,
                operator_guidance=operator_guidance,
                execute=execute,
            ),
        )

    async def _resume_interrupt_impl(
        self,
        *,
        run_id: str,
        resolution: Mapping[str, Any] | None,
        interrupt_id: str | None,
        resolved_by: str | None,
        resume_execution: bool,
    ) -> RunResult:
        row = self._read_run(run_id)
        graph = _graph_for_mode(self._mode_from_row(row))
        resolved_cp = resolve_checkpoint_interrupt(
            self._store,
            run_id,
            interrupt_id=interrupt_id,
            resolution=resolution,
            resolved_by=resolved_by,
        )
        resolved_record = resolved_cp.pending_interrupt
        if resolved_record is not None and _table_exists(
            self._store, "pending_interrupts"
        ):
            with contextlib.suppress(CodeGuardianError):
                self._store.execute(
                    """
                    UPDATE pending_interrupts
                    SET status = 'resolved',
                        resolution_json = ?,
                        resolved_by = ?,
                        resolved_at = ?
                    WHERE interrupt_id = ?
                    """,
                    (
                        json.dumps(dict(resolution) if resolution is not None else {}),
                        resolved_by,
                        resolved_record.resolved_at or _now_iso(),
                        resolved_record.interrupt_id,
                    ),
                )

        artifact_dir = Path(str(row["artifact_dir"]))
        started_at = datetime.fromisoformat(str(row["started_at"]))

        if not resume_execution:
            return self._build_run_result(
                run_id=run_id,
                status="paused",
                started_at=started_at,
                artifact_dir=artifact_dir,
                error=None,
            )

        if resolved_cp.completed_phases:
            if self._resume_factory is not None:
                initial_results: dict[str, Any] = dict(
                    self._resume_factory(run_id, resolved_cp.completed_phases)
                )
            elif isinstance(resolved_cp.state.get("results"), Mapping):
                initial_results = dict(resolved_cp.state["results"])
            else:
                raise CodeGuardianError(
                    ErrorCode.SYS_NOT_IMPLEMENTED,
                    "resume_interrupt requires a resume_factory on the orchestrator "
                    "when completed phases exist",
                    details={"run_id": run_id},
                )
        else:
            initial_results = {}

        self._store.execute(
            "UPDATE runs SET status = 'running' WHERE run_id = ?",
            (run_id,),
        )

        config = RunConfig(
            url=str(row["url"]),
            target=str(row["target_path"] or ""),
            directive=str(row["directive"] or ""),
            mode=self._mode_from_row(row),
            verify=bool(row["verification_enabled"]),
            apply=False,
        )
        plan = self._supervisor.build_resume_plan(run_id, graph=graph)

        loop_result = await self._run_loop_async(
            graph=graph,
            run_id=run_id,
            config=config,
            context_budget=None,
            resume_after=plan.resume_after_phase,
            initial_results=initial_results,
            initial_completed=plan.completed_phases,
        )

        final_status: RunStatus = "success" if not loop_result.failed else "failure"
        if loop_result.stop_reason == "paused":
            final_status = "paused"
        elif loop_result.stop_reason == "context_overflow":
            final_status = "stopped"
        self._finalize_run(run_id, final_status, _now_dt())

        return self._build_run_result(
            run_id=run_id,
            status=final_status,
            started_at=started_at,
            artifact_dir=artifact_dir,
            error=loop_result.error,
        )

    async def _cancel_slot_impl(
        self,
        *,
        run_id: str,
        slot_name: str,
        reason: str | None,
        group: str | None,
        rollback: bool,
        idempotency_key: str | None,
    ) -> SlotCancelResult:
        row = self._read_run(run_id)
        graph = _graph_for_mode(self._mode_from_row(row))
        if slot_name not in graph.slot_names():
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"unknown slot {slot_name!r} for run {run_id!r}",
                details={
                    "run_id": run_id,
                    "slot_name": slot_name,
                    "known_slots": list(graph.slot_names()),
                },
            )

        slot_obj = graph.slot(slot_name)
        effective_group = group or getattr(slot_obj, "group", None)
        effective_reason = reason or f"slot {slot_name!r} cancelled"

        token = self._run_tokens.get(run_id)
        if token is None:
            token = CancellationToken()
            self._run_tokens[run_id] = token

        cancelled = token.cancel_slot(
            slot_name,
            reason=effective_reason,
            group=effective_group,
        )

        rolled_back: tuple[str, ...] = ()
        if rollback:
            snapshot = self._slot_snapshots.pop((run_id, slot_name), None)
            if snapshot is not None:
                restore_result = restore(snapshot)
                rolled_back = restore_result.restored

        with contextlib.suppress(Exception):
            self._audit_writer(
                {
                    "run_id": run_id,
                    "phase": "output",
                    "agent": "orchestrator",
                    "result": {
                        "status": "success",
                        "slot_cancelled": slot_name,
                        "reason": effective_reason,
                        "rolled_back": list(rolled_back),
                    },
                    "checkpoint_id": None,
                }
            )

        return SlotCancelResult(
            run_id=run_id,
            slot_name=slot_name,
            cancelled=cancelled,
            scope=f"slot:{slot_name}",
            reason=effective_reason,
            rolled_back=rolled_back,
            idempotency_key=idempotency_key,
        )

    async def _retry_checkpoint_impl(
        self,
        *,
        run_id: str,
        checkpoint_id: str | None,
        slot_name: str | None,
        mode: RetryMode,
        prior_output: Any,
        prior_error: CodeGuardianError | str | None,
        operator_guidance: str | None,
        execute: bool,
    ) -> RunResult:
        row = self._read_run(run_id)
        graph = _graph_for_mode(self._mode_from_row(row))

        target_slot = slot_name
        if target_slot is None:
            base_cp = (
                read_checkpoint_by_id(self._store, checkpoint_id)
                if checkpoint_id is not None
                else read_checkpoint(self._store, run_id)
            )
            if base_cp is None:
                raise CodeGuardianError(
                    ErrorCode.SYS_INVARIANT_VIOLATED,
                    f"cannot retry checkpoint for run {run_id!r}: no checkpoint exists",
                    details={"run_id": run_id, "checkpoint_id": checkpoint_id},
                )
            target_slot = base_cp.phase

        retry_plan = prepare_slot_retry(
            self._store,
            run_id=run_id,
            slot_name=target_slot,
            mode=mode,
            graph=graph,
            checkpoint_id=checkpoint_id,
            prior_output=prior_output,
            prior_error=prior_error,
            operator_guidance=operator_guidance,
            persist=True,
        )

        token = self._run_tokens.get(run_id)
        if token is not None:
            slot_obj = graph.slot(target_slot)
            token.reset_slot(target_slot, group=getattr(slot_obj, "group", None))

        artifact_dir = Path(str(row["artifact_dir"]))
        started_at = datetime.fromisoformat(str(row["started_at"]))

        if not execute:
            return self._build_run_result(
                run_id=run_id,
                status="paused",
                started_at=started_at,
                artifact_dir=artifact_dir,
                error=None,
            )

        if retry_plan.completed_phases:
            if self._resume_factory is not None:
                initial_results: dict[str, Any] = dict(
                    self._resume_factory(run_id, retry_plan.completed_phases)
                )
            elif isinstance(retry_plan.state.get("results"), Mapping):
                initial_results = dict(retry_plan.state["results"])
            else:
                raise CodeGuardianError(
                    ErrorCode.SYS_NOT_IMPLEMENTED,
                    "retry_checkpoint requires a resume_factory on the orchestrator "
                    "when completed phases precede the target slot",
                    details={"run_id": run_id, "target_slot": target_slot},
                )
        else:
            initial_results = {}

        self._store.execute(
            "UPDATE runs SET status = 'running' WHERE run_id = ?",
            (run_id,),
        )

        config = RunConfig(
            url=str(row["url"]),
            target=str(row["target_path"] or ""),
            directive=str(row["directive"] or ""),
            mode=self._mode_from_row(row),
            verify=bool(row["verification_enabled"]),
            apply=False,
        )

        loop_result = await self._run_loop_async(
            graph=graph,
            run_id=run_id,
            config=config,
            context_budget=None,
            resume_after=retry_plan.resume_after_phase,
            initial_results=initial_results,
            initial_completed=retry_plan.completed_phases,
        )

        final_status: RunStatus = "success" if not loop_result.failed else "failure"
        if loop_result.stop_reason == "paused":
            final_status = "paused"
        elif loop_result.stop_reason == "context_overflow":
            final_status = "stopped"
        self._finalize_run(run_id, final_status, _now_dt())

        return self._build_run_result(
            run_id=run_id,
            status=final_status,
            started_at=started_at,
            artifact_dir=artifact_dir,
            error=loop_result.error,
        )

    async def _execute_idempotent(
        self,
        *,
        operation: str,
        run_id: str,
        idempotency_key: str | None,
        params: Mapping[str, Any],
        serializer: Callable[[Any], dict[str, Any]],
        deserializer: Callable[[Mapping[str, Any]], Any],
        fn: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Execute ``fn`` once per ``idempotency_key`` and replay on duplicates."""
        if not idempotency_key:
            return await fn()

        fingerprint = _request_fingerprint(operation, run_id, params)
        lock = self._idempotency_locks.setdefault(idempotency_key, asyncio.Lock())
        async with lock:
            existing = self._lookup_idempotency(idempotency_key)
            if existing is not None:
                stored_op, stored_hash, stored_payload = existing
                if stored_op != operation or stored_hash != fingerprint:
                    raise CodeGuardianError(
                        ErrorCode.SYS_INVARIANT_VIOLATED,
                        f"idempotency_key {idempotency_key!r} already used with conflicting "
                        f"operation or parameters",
                        details={
                            "idempotency_key": idempotency_key,
                            "expected_operation": stored_op,
                            "actual_operation": operation,
                        },
                    )
                return deserializer(stored_payload)

            outcome = await fn()
            serialized = serializer(outcome)
            self._store_idempotency(
                idempotency_key=idempotency_key,
                operation=operation,
                run_id=run_id,
                request_hash=fingerprint,
                response_payload=serialized,
            )
            return outcome

    def _lookup_idempotency(
        self,
        idempotency_key: str,
    ) -> tuple[str, str, dict[str, Any]] | None:
        """Look up a previously recorded idempotency outcome from SQLite or memory."""
        if _table_exists(self._store, "idempotency_keys"):
            rows = self._store.query(
                """
                SELECT operation, request_hash, response_json
                FROM idempotency_keys
                WHERE idempotency_key = ?
                LIMIT 1
                """,
                (idempotency_key,),
            )
            if rows:
                row = rows[0]
                parsed = json.loads(str(row["response_json"]))
                entry = (
                    str(row["operation"]),
                    str(row["request_hash"]),
                    dict(parsed) if isinstance(parsed, Mapping) else {},
                )
                self._idempotency_cache[idempotency_key] = entry
                return entry

        return self._idempotency_cache.get(idempotency_key)

    def _store_idempotency(
        self,
        *,
        idempotency_key: str,
        operation: str,
        run_id: str,
        request_hash: str,
        response_payload: dict[str, Any],
    ) -> None:
        """Persist a completed idempotency outcome to SQLite and memory."""
        self._idempotency_cache[idempotency_key] = (
            operation,
            request_hash,
            dict(response_payload),
        )
        if _table_exists(self._store, "idempotency_keys"):
            self._store.execute(
                """
                INSERT OR IGNORE INTO idempotency_keys
                    (idempotency_key, operation, run_id, request_hash, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    operation,
                    run_id,
                    request_hash,
                    json.dumps(response_payload, sort_keys=True, default=str),
                    _now_iso(),
                ),
            )

    async def _run_loop_async(
        self,
        *,
        graph: PhaseGraph,
        run_id: str,
        config: RunConfig,
        context_budget: Any | None,
        resume_after: str | None = None,
        initial_results: Mapping[str, Any] | None = None,
        initial_completed: tuple[str, ...] = (),
    ) -> LoopResult:
        """Invoke ``run_loop`` asynchronously with a run-scoped cancellation token."""
        token = self._run_tokens.get(run_id)
        if token is None or token.is_set():
            token = CancellationToken()
            self._run_tokens[run_id] = token

        clone_root = self._clone_root_for(run_id)
        wiring = RuntimeWiring(
            store=self._store,
            run_id=run_id,
            repo_root=self._repo_root,
            config_home=self._config_home,
            audit_writer=self._audit_writer,
            cancellation_token=token,
        )
        resolver = SlotResolver(self._registry)
        try:
            return await run_loop(
                graph=graph,
                registry=self._registry,
                resolver=resolver,
                store=self._store,
                supervisor=self._supervisor,
                audit_writer=self._audit_writer,
                input_factory=self._input_factory,
                run_id=run_id,
                repo_url=config.url,
                commit_hash=self._commit_hash_for(run_id),
                clone_root=clone_root,
                repo_root=self._repo_root,
                config_home=self._config_home,
                context_budget=context_budget,
                side_effect_slots=self._side_effect_slots,
                observer=self._observer,
                resume_after=resume_after,
                initial_results=initial_results,
                initial_completed=initial_completed,
                wiring=wiring,
            )
        finally:
            self._run_tokens.pop(run_id, None)

    def _run_loop_sync(
        self,
        *,
        graph: PhaseGraph,
        run_id: str,
        config: RunConfig,
        context_budget: Any | None,
        resume_after: str | None = None,
        initial_results: Mapping[str, Any] | None = None,
        initial_completed: tuple[str, ...] = (),
    ) -> LoopResult:
        """Invoke the loop synchronously."""
        coro = self._run_loop_async(
            graph=graph,
            run_id=run_id,
            config=config,
            context_budget=context_budget,
            resume_after=resume_after,
            initial_results=initial_results,
            initial_completed=initial_completed,
        )
        return _run_coroutine_sync(coro)

    def _commit_hash_for(self, run_id: str) -> str:
        """Read the run's commit hash."""
        rows = self._store.query(
            "SELECT commit_hash FROM runs WHERE run_id = ? LIMIT 1",
            (run_id,),
        )
        return str(rows[0]["commit_hash"]) if rows else ""

    def _clone_root_for(self, run_id: str) -> Path:
        """Return the clone root for the run."""
        if self._clone_root is not None:
            return self._clone_root
        rows = self._store.query(
            "SELECT artifact_dir FROM runs WHERE run_id = ? LIMIT 1",
            (run_id,),
        )
        if not rows:
            return Path.cwd()
        artifact_dir = Path(str(rows[0]["artifact_dir"]))
        return artifact_dir.parent.parent / "clone"

    def _ensure_run_row(
        self,
        *,
        run_id: str,
        repo_id: str,
        config: RunConfig,
        artifact_dir: Path,
        started_at: datetime,
    ) -> None:
        """Ensure repo and runs rows exist for ``run_id`` without failing on pre-created rows."""
        now = _now_iso()
        with contextlib.suppress(CodeGuardianError):
            self._store.execute(
                """
                INSERT OR IGNORE INTO repos
                    (repo_id, url, provider, last_seen_at)
                VALUES (?, ?, ?, ?)
                """,
                (repo_id, config.url, "local", now),
            )
        with contextlib.suppress(OSError):
            artifact_dir.mkdir(parents=True, exist_ok=True)
        existing = self._store.query(
            "SELECT run_id FROM runs WHERE run_id = ? LIMIT 1",
            (run_id,),
        )
        if not existing:
            self._insert_run(
                run_id=run_id,
                repo_id=repo_id,
                config=config,
                artifact_dir=artifact_dir,
                started_at=started_at,
            )

    def _insert_run(
        self,
        *,
        run_id: str,
        repo_id: str,
        config: RunConfig,
        artifact_dir: Path,
        started_at: datetime,
    ) -> None:
        """Insert the runs row and ensure the repo exists."""
        now = _now_iso()
        self._store.execute(
            """
            INSERT OR IGNORE INTO repos
                (repo_id, url, provider, last_seen_at)
            VALUES (?, ?, ?, ?)
            """,
            (repo_id, config.url, "local", now),
        )
        with contextlib.suppress(OSError):
            artifact_dir.mkdir(parents=True, exist_ok=True)
        self._store.execute(
            """
            INSERT INTO runs (
                run_id, repo_id, commit_hash, target_path, mode,
                directive, started_at, status, artifact_dir,
                verification_enabled
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
            """,
            (
                run_id,
                repo_id,
                "HEAD",
                config.target,
                config.mode,
                config.directive,
                started_at.isoformat().replace("+00:00", "Z"),
                str(artifact_dir),
                1 if config.verify else 0,
            ),
        )

    def _finalize_run(
        self,
        run_id: str,
        status: RunStatus,
        finished_at: datetime,
    ) -> None:
        """Update the runs row with the final status."""
        self._store.execute(
            "UPDATE runs SET status = ?, finished_at = ? WHERE run_id = ?",
            (
                status,
                finished_at.isoformat().replace("+00:00", "Z"),
                run_id,
            ),
        )

    def _read_run(self, run_id: str) -> Any:
        """Return the runs row for ``run_id``."""
        rows = self._store.query(
            """
            SELECT r.run_id, r.repo_id, r.commit_hash, r.target_path,
                   r.mode, r.directive, r.started_at, r.finished_at,
                   r.status, r.artifact_dir, r.verification_enabled,
                   repos.url AS url
            FROM runs r
            JOIN repos ON repos.repo_id = r.repo_id
            WHERE r.run_id = ?
            LIMIT 1
            """,
            (run_id,),
        )
        if not rows:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"run {run_id!r} is not present in runs",
                details={"run_id": run_id},
            )
        return rows[0]

    def _require_run(self, run_id: str) -> None:
        self._read_run(run_id)

    def _mode_from_row(self, row: Any) -> RunMode:
        value = str(row["mode"] or "legacy")
        if value not in ("legacy", "greenfield"):
            return "legacy"
        return value  # type: ignore[return-value]

    def _build_run_result(
        self,
        *,
        run_id: str,
        status: RunStatus,
        started_at: datetime,
        artifact_dir: Path,
        error: CodeGuardianError | None,
    ) -> RunResult:
        """Construct the RunResult from the artifacts on disk."""
        diff_path = artifact_dir / "diff.patch"
        blast_path = artifact_dir / "blast_radius.json"
        verification_path = artifact_dir / "verification.json"
        audit_path = (
            self._audit_path_for(run_id)
            if self._audit_path_for is not None
            else artifact_dir / "audit.jsonl"
        )
        return RunResult(
            run_id=run_id,
            status=status,
            started_at=started_at,
            finished_at=_now_dt(),
            artifact_dir=artifact_dir,
            diff_path=diff_path if diff_path.is_file() else None,
            blast_radius_path=blast_path if blast_path.is_file() else None,
            verification_path=(
                verification_path if verification_path.is_file() else None
            ),
            audit_path=audit_path if audit_path.is_file() else None,
            error=error.message if error is not None else None,
        )
