"""Unit tests for actionable errors, unified run query parity, and command idempotency."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.orchestrator.activity import (
    ActivityStream,
    LlmCallPayload,
    SandboxExecPayload,
    ToolCallPayload,
)
from codeguardian.core.orchestrator.cost_ledger import CostLedger
from codeguardian.core.orchestrator.interrupts import create_risk_approval_interrupt
from codeguardian.core.orchestrator.projection import (
    ProgressProjection,
    RunProjection,
    SlotProjection,
    VerifierAttemptProjection,
)
from codeguardian.core.storage.run_queries import (
    IdempotencyConflictError,
    RunNotFoundError,
    RunQueryService,
)


class TestActionableErrors:
    def test_every_error_code_provides_non_empty_suggested_action_and_recoverable_flag(
        self,
    ) -> None:
        codes = list(ErrorCode)
        assert len(codes) > 0

        for code in codes:
            err = CodeGuardianError(code, f"Simulated failure for {code.value}")
            assert isinstance(err.suggested_action, str)
            assert err.suggested_action.strip(), f"Missing suggested_action for {code}"
            assert isinstance(err.recoverable, bool)

    def test_custom_suggested_action_and_recoverable_override(self) -> None:
        first_code = next(iter(ErrorCode))
        err = CodeGuardianError(
            first_code,
            "Provider quota exceeded on primary key",
            suggested_action="Add a backup Groq API key to your system keyring and retry.",
            recoverable=True,
        )
        assert (
            err.suggested_action
            == "Add a backup Groq API key to your system keyring and retry."
        )
        assert err.recoverable is True

        payload = err.to_dict()
        assert payload["suggested_action"] == err.suggested_action
        assert payload["recoverable"] is True


class TestUnifiedRunQueryParity:
    def test_live_projection_matches_historical_reconstructed_projection_field_for_field(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "codeguardian.db"

        ledger = CostLedger(run_id="run-parity-1", budget_usd=2.5)
        ledger.record_call(
            role="analyst",
            provider="groq",
            model="llama-3.3-70b-versatile",
            input_tokens=1200,
            output_tokens=350,
            cached_tokens=100,
            cost_usd=Decimal("0.00185"),
            call_id="call-analyst-1",
            timestamp="2026-11-23T10:00:02+00:00",
        )
        ledger.record_call(
            role="writer",
            provider="anthropic",
            model="claude-sonnet-4-5",
            input_tokens=2400,
            output_tokens=800,
            cost_usd=Decimal("0.01920"),
            call_id="call-writer-1",
            timestamp="2026-11-23T10:00:05+00:00",
        )

        interrupt = create_risk_approval_interrupt(
            run_id="run-parity-1",
            slot="verifier_security",
            target_symbol="create_ssl_context",
            risk_band="block",
            rationale="TLS context factory requires operator approval",
            blast_radius={"direct": 3, "transitive": 12},
            interrupt_id="int-parity-1",
        )

        live_projection = RunProjection(
            run_id="run-parity-1",
            seq=7,
            status="interrupted",
            active_slot="verifier_security",
            slots=(
                SlotProjection(
                    name="recon",
                    group="analysis",
                    status="completed",
                    attempt=1,
                    started_at="2026-11-23T10:00:00+00:00",
                    finished_at="2026-11-23T10:00:01+00:00",
                    duration_ms=1000,
                    summary="Parsed 61 files",
                ),
                SlotProjection(
                    name="writer",
                    group="synthesis",
                    status="completed",
                    attempt=2,
                    started_at="2026-11-23T10:00:03+00:00",
                    finished_at="2026-11-23T10:00:06+00:00",
                    duration_ms=3000,
                    summary="Generated type annotations",
                ),
                SlotProjection(
                    name="verifier_security",
                    group="verifiers",
                    status="running",
                    attempt=1,
                    started_at="2026-11-23T10:00:06+00:00",
                ),
            ),
            verifier_history=(
                VerifierAttemptProjection(
                    attempt=1,
                    verifier="verifier_correctness",
                    verdict="fail",
                    reason="Missing return type on encode_text",
                    timestamp="2026-11-23T10:00:04+00:00",
                ),
                VerifierAttemptProjection(
                    attempt=2,
                    verifier="verifier_correctness",
                    verdict="pass",
                    reason="All type annotations verified",
                    timestamp="2026-11-23T10:00:05+00:00",
                ),
            ),
            pending_interrupt=interrupt.to_projection_dict(),
            cost=ledger.to_projection(),
            progress=ProgressProjection(
                completed_units=2,
                total_units=3,
                unit_label="phases",
                percent=66.67,
                phase_elapsed_ms=420,
                phase_estimated_ms=1500,
                estimating=False,
            ),
            audit_head="157d8a1578491429",
            audit_verified=True,
            audit_warning=None,
            error=None,
            updated_at="2026-11-23T10:00:07+00:00",
        )

        with RunQueryService(db_path) as writer_service:
            writer_service.persist_projection(
                live_projection,
                cost_entries=ledger.entries,
                interrupt=interrupt,
            )

        # Re-open from a fresh service instance to verify SQLite historical parity
        with RunQueryService(db_path) as reader_service:
            historical_projection = reader_service.get_run_projection("run-parity-1")
            assert historical_projection == live_projection
            assert historical_projection.to_dict() == live_projection.to_dict()

            listed = reader_service.list_run_projections(status="interrupted")
            assert listed == (live_projection,)

            with pytest.raises(RunNotFoundError, match="run-unknown"):
                reader_service.get_run_projection("run-unknown")

    def test_pending_cost_and_unverified_audit_warning_parity(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "pending.db"
        unpriced_ledger = CostLedger(run_id="run-pending-1", budget_usd=5.0)
        unpriced_ledger.record_call(
            role="recon",
            provider="local",
            model="qwen-coder",
            input_tokens=400,
            output_tokens=80,
            cost_usd=None,
            call_id="call-local-1",
        )

        live = RunProjection(
            run_id="run-pending-1",
            seq=2,
            status="completed",
            cost=unpriced_ledger.to_projection(),
            progress=ProgressProjection(
                completed_units=1,
                total_units=1,
                unit_label="phases",
                estimating=True,
            ),
            audit_head=None,
            audit_verified=False,
            audit_warning="Audit anchor file missing; chain could not be verified.",
            error={
                "code": "AUDIT_ANCHOR_MISSING",
                "message": "Audit anchor missing",
                "suggested_action": "Run `codeguardian audit verify` to inspect log integrity.",
            },
            updated_at="2026-11-23T11:00:00+00:00",
        )

        with RunQueryService(db_path) as service:
            service.persist_projection(live, cost_entries=unpriced_ledger.entries)
            restored = service.get_run_projection("run-pending-1")

        assert restored == live
        assert restored.cost.status == "pending"
        assert restored.cost.total_cost_usd is None
        assert restored.audit_verified is False
        assert restored.audit_warning == live.audit_warning


class TestPersistedActivityReplayAndIdempotency:
    def test_activity_event_persistence_and_cursor_replay(self, tmp_path: Path) -> None:
        db_path = tmp_path / "events.db"
        stream = ActivityStream(run_id="run-events-1")

        e1 = stream.emit(
            slot="analyst",
            kind="llm_call",
            summary="Analyst model call started",
            payload=LlmCallPayload(
                role="analyst",
                provider="groq",
                model="llama-3.3-70b-versatile",
                phase="started",
            ),
            idempotency_key="ev-1",
        )
        e2 = stream.emit(
            slot="writer",
            kind="tool_call",
            summary="Editing target file (1/2)",
            payload=ToolCallPayload(
                role="writer",
                tool_name="apply_edit",
                target_summary="httpx/_client.py",
                step_index=1,
                total_steps=2,
                phase="completed",
            ),
            idempotency_key="ev-2",
        )
        e3 = stream.emit(
            slot="sandbox_verify",
            kind="sandbox_exec",
            summary="Sandbox pytest suite completed",
            payload=SandboxExecPayload(
                slot="sandbox_verify",
                command_summary="pytest -q",
                phase="completed",
                passed_count=42,
                failed_count=0,
            ),
            idempotency_key="ev-3",
        )

        with RunQueryService(db_path) as service:
            service.upsert_run(run_id="run-events-1", status="running")
            for event in (e1, e2, e3):
                service.record_activity_event(event)
            # Duplicate persistence call with same idempotency_key is a no-op
            dup = service.record_activity_event(e2)
            assert dup == e2

            all_events = service.get_activity_events("run-events-1", since_event_id=0)
            assert [ev.event_id for ev in all_events] == [1, 2, 3]

            resumed = service.get_activity_events("run-events-1", since_event_id=1)
            assert [ev.event_id for ev in resumed] == [2, 3]

            filtered = service.get_activity_events(
                "run-events-1",
                since_event_id=0,
                kinds={"tool_call", "sandbox_exec"},
                limit=1,
            )
            assert [ev.event_id for ev in filtered] == [2]

    def test_persistent_command_idempotency_across_reconnects(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "idempotency.db"
        side_effects: list[str] = []

        def _start_run_handler(action_id: str) -> dict[str, str]:
            side_effects.append(action_id)
            return {"run_id": "run-900", "status": "accepted"}

        # First client submission executes handler once
        with RunQueryService(db_path) as service_1:
            first = service_1.execute_idempotent(
                idempotency_key="client-cmd-001",
                command_name="run.start",
                payload={"repo": "httpx", "directive": "add type hints"},
                handler=_start_run_handler,
            )
            assert first.replayed is False
            assert first.record.action_id.startswith("act-")
            assert first.record.response == {"run_id": "run-900", "status": "accepted"}
            assert len(side_effects) == 1

        # Reconnected client retries the exact same command key -> returns original action_id
        with RunQueryService(db_path) as service_2:
            replay = service_2.execute_idempotent(
                idempotency_key="client-cmd-001",
                command_name="run.start",
                payload={"repo": "httpx", "directive": "add type hints"},
                handler=_start_run_handler,
            )
            assert replay.replayed is True
            assert replay.record.action_id == first.record.action_id
            assert replay.record.response == first.record.response
            assert len(side_effects) == 1

            # Reusing the same idempotency key with different arguments raises conflict
            with pytest.raises(IdempotencyConflictError, match="different request"):
                service_2.execute_idempotent(
                    idempotency_key="client-cmd-001",
                    command_name="run.start",
                    payload={"repo": "different-repo", "directive": "add type hints"},
                    handler=_start_run_handler,
                )
