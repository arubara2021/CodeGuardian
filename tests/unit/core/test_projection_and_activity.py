"""Unit tests for RunProjection, StateDelta, ActivityStream, and CostLedger."""

from __future__ import annotations

from decimal import Decimal

import pytest
from codeguardian.core.orchestrator.activity import (
    ActivityEvent,
    ActivityStream,
    HeartbeatPayload,
    LlmCallPayload,
    SandboxExecPayload,
    ToolCallPayload,
    VerifierPassPayload,
)
from codeguardian.core.orchestrator.cost_ledger import CostLedger
from codeguardian.core.orchestrator.projection import (
    CostProjection,
    PatchOp,
    ProgressProjection,
    ProjectionTracker,
    RunProjection,
    SlotProjection,
    StateDelta,
    VerifierAttemptProjection,
    apply_state_delta,
    compute_state_delta,
    sanitize_projection_value,
)


class TestProjectionBlobExclusionAndSanitization:
    def test_rejects_raw_bytes_and_forbidden_keys_in_pending_interrupt(self) -> None:
        with pytest.raises(ValueError, match="cpg_bytes"):
            RunProjection(
                run_id="run-1",
                pending_interrupt={"cpg_bytes": b"\x00\x01\x02"},
            )

        with pytest.raises(ValueError, match="Binary payload"):
            RunProjection(
                run_id="run-1",
                error={"message": "boom", "raw": bytearray(b"abc")},
            )

    def test_sanitize_projection_value_strips_cpg_bytes_and_nested_blobs(self) -> None:
        raw = {
            "slot": "recon",
            "cpg_bytes": b"heavy-graph-data",
            "graph_bytes": b"more-bytes",
            "nested": {
                "summary": "61 files parsed",
                "ast_bytes": memoryview(b"ast"),
                "items": [1, b"skip-me", {"binary_payload": b"x", "ok": True}],
            },
        }
        cleaned = sanitize_projection_value(raw)
        assert cleaned == {
            "slot": "recon",
            "nested": {
                "summary": "61 files parsed",
                "items": [1, {"ok": True}],
            },
        }
        proj = RunProjection(run_id="run-clean", pending_interrupt=cleaned)
        serialized = proj.to_dict()
        assert "cpg_bytes" not in str(serialized)
        restored = RunProjection.from_dict(serialized)
        assert restored == proj

    def test_cost_and_progress_honesty_invariants(self) -> None:
        with pytest.raises(ValueError, match="pending"):
            CostProjection(status="pending", total_cost_usd=0.0)

        with pytest.raises(ValueError, match="settled"):
            CostProjection(status="settled", total_cost_usd=None)

        with pytest.raises(ValueError, match="estimating"):
            ProgressProjection(
                completed_units=1, total_units=5, estimating=True, percent=20.0
            )

        with pytest.raises(ValueError, match="non-negative"):
            ProgressProjection(completed_units=-1, total_units=5)


class TestStateDeltaAndProjectionTracker:
    def test_delta_computation_and_round_trip_application(self) -> None:
        initial = RunProjection(
            run_id="run-42",
            seq=0,
            status="idle",
            slots=(
                SlotProjection(name="recon", group="analysis", status="pending"),
                SlotProjection(name="writer", group="synthesis", status="pending"),
            ),
            progress=ProgressProjection(
                completed_units=0,
                total_units=2,
                unit_label="phases",
                estimating=True,
            ),
            updated_at="2026-11-23T10:00:00+00:00",
        )
        tracker = ProjectionTracker(initial)

        proj_1, delta_1 = tracker.advance(
            status="running",
            active_slot="recon",
            slots=(
                SlotProjection(
                    name="recon",
                    group="analysis",
                    status="running",
                    attempt=1,
                    started_at="2026-11-23T10:00:01+00:00",
                ),
                SlotProjection(name="writer", group="synthesis", status="pending"),
            ),
            progress=ProgressProjection(
                completed_units=0,
                total_units=2,
                unit_label="phases",
                percent=0.0,
                phase_elapsed_ms=250,
                phase_estimated_ms=2000,
                estimating=False,
            ),
            updated_at="2026-11-23T10:00:01+00:00",
        )

        assert proj_1.seq == 1
        assert delta_1.from_seq == 0
        assert delta_1.to_seq == 1
        assert apply_state_delta(initial, delta_1) == proj_1

        # Round-trip delta over JSON dict representation
        delta_1_rehydrated = StateDelta.from_dict(delta_1.to_dict())
        assert apply_state_delta(initial, delta_1_rehydrated) == proj_1

        verdicts = (
            VerifierAttemptProjection(
                attempt=1,
                verifier="verifier_correctness",
                verdict="fail",
                reason="missing return annotation",
                timestamp="2026-11-23T10:00:05+00:00",
            ),
            VerifierAttemptProjection(
                attempt=2,
                verifier="verifier_correctness",
                verdict="pass",
                reason="all checks green",
                timestamp="2026-11-23T10:00:08+00:00",
            ),
        )
        proj_2, delta_2 = tracker.advance(
            status="completed",
            active_slot=None,
            verifier_history=verdicts,
            audit_head="157d8a1578491429",
            updated_at="2026-11-23T10:00:09+00:00",
        )

        assert proj_2.seq == 2
        assert len(proj_2.verifier_history) == 2
        assert apply_state_delta(proj_1, delta_2) == proj_2
        assert tuple(d.to_seq for d in tracker.deltas_since(0)) == (1, 2)
        assert tuple(d.to_seq for d in tracker.deltas_since(1)) == (2,)

    def test_delta_pointer_escaping_and_sequence_validation(self) -> None:
        p0 = RunProjection(
            run_id="run-esc",
            seq=0,
            pending_interrupt={"a/b~c": "old"},
            updated_at="2026-11-23T10:00:00+00:00",
        )
        p1 = RunProjection(
            run_id="run-esc",
            seq=1,
            pending_interrupt={"a/b~c": "new", "added/key": 123},
            updated_at="2026-11-23T10:00:01+00:00",
        )
        delta = compute_state_delta(p0, p1)
        assert apply_state_delta(p0, delta) == p1

        p_skip = RunProjection(run_id="run-esc", seq=3)
        with pytest.raises(ValueError, match="monotonic \\+1"):
            compute_state_delta(p0, p_skip)

        wrong_delta = StateDelta(
            run_id="run-esc",
            from_seq=5,
            to_seq=6,
            ops=(PatchOp(op="replace", path="/seq", value=6),),
        )
        with pytest.raises(ValueError, match="sequence mismatch"):
            apply_state_delta(p0, wrong_delta)

    def test_tracker_ring_buffer_trims_oldest_deltas(self) -> None:
        tracker = ProjectionTracker(
            RunProjection(run_id="run-ring", seq=0), max_deltas=2
        )
        tracker.advance(status="running")
        tracker.advance(status="paused")
        tracker.advance(status="completed")

        assert tracker.current.seq == 3
        assert tuple(d.to_seq for d in tracker.deltas) == (2, 3)


class TestActivityStream:
    def test_monotonic_ids_idempotency_and_cursor_replay(self) -> None:
        stream = ActivityStream(run_id="run-act", max_events=10)
        observed: list[ActivityEvent] = []
        unsubscribe = stream.subscribe(observed.append)

        e1 = stream.emit(
            slot="writer",
            kind="llm_call",
            summary="Calling Groq llama-3.3-70b for writer",
            payload=LlmCallPayload(
                role="writer",
                provider="groq",
                model="llama-3.3-70b-versatile",
                phase="started",
            ),
            idempotency_key="llm-writer-1-start",
        )
        # Duplicate idempotency_key returns the original event without incrementing ID
        e1_dup = stream.emit(
            slot="writer",
            kind="llm_call",
            summary="Duplicate emit",
            idempotency_key="llm-writer-1-start",
        )
        assert e1_dup == e1
        assert stream.last_event_id == 1

        e2 = stream.emit(
            slot="writer",
            kind="tool_call",
            summary="Applying AST edit step 2 of 4",
            payload=ToolCallPayload(
                role="writer",
                tool_name="ast_patch",
                target_summary="httpx/_models.py",
                step_index=2,
                total_steps=4,
                phase="progress",
            ),
        )
        e3 = stream.emit(
            slot="recon",
            kind="heartbeat",
            summary="Parsing repository files (42/61)",
            payload=HeartbeatPayload(
                slot="recon",
                message="Parsing repository files (42/61)",
                elapsed_ms=650,
                estimated_ms=1200,
            ),
        )
        e4 = stream.emit(
            slot="sandbox_verify",
            kind="sandbox_exec",
            summary="pytest passed 42/42 tests",
            payload=SandboxExecPayload(
                slot="sandbox_verify",
                command_summary="pytest tests/unit -q",
                phase="completed",
                passed_count=42,
                failed_count=0,
                duration_ms=1840,
            ),
        )
        e5 = stream.emit(
            slot="verifier_security",
            kind="verifier_pass",
            summary="Security verifier passed on attempt 1",
            payload=VerifierPassPayload(
                slot="verifier_security",
                verifier="verifier_security",
                attempt=1,
                verdict="pass",
                duration_ms=310,
            ),
        )

        assert [e.event_id for e in (e1, e2, e3, e4, e5)] == [1, 2, 3, 4, 5]
        assert len(observed) == 5

        unsubscribe()
        stream.emit(slot="skill_curator", kind="heartbeat", summary="Finalizing")
        assert len(observed) == 5

        # Replay strictly after event 2
        replayed = stream.since(since_event_id=2)
        assert [e.event_id for e in replayed] == [3, 4, 5, 6]

        # Filtered replay by kind
        heartbeats = stream.since(since_event_id=0, kinds={"heartbeat"})
        assert [e.event_id for e in heartbeats] == [3, 6]

        # Serialization round-trip
        restored = ActivityEvent.from_dict(e2.to_dict())
        assert restored == e2

    def test_ring_buffer_eviction_and_validation_guards(self) -> None:
        stream = ActivityStream(run_id="run-evict", max_events=2)
        stream.emit(slot="recon", kind="heartbeat", summary="step 1")
        stream.emit(slot="recon", kind="heartbeat", summary="step 2")
        stream.emit(slot="recon", kind="heartbeat", summary="step 3")

        assert stream.dropped_count == 1
        assert [e.event_id for e in stream.since(0)] == [2, 3]

        with pytest.raises(ValueError, match="Binary payload"):
            stream.emit(
                slot="recon",
                kind="heartbeat",
                summary="bad bytes",
                payload={"raw": b"\xff"},
            )

        with pytest.raises(ValueError, match="total_steps"):
            ToolCallPayload(
                role="writer",
                tool_name="edit",
                target_summary="foo.py",
                step_index=5,
                total_steps=3,
                phase="progress",
            )


class TestCostLedger:
    def test_pending_to_settled_transitions_role_breakdown_and_budget(self) -> None:
        ledger = CostLedger(run_id="run-cost", budget_usd=1.0)
        snapshots: list[CostProjection] = []
        ledger.subscribe(snapshots.append)

        # Initial state is strictly pending, never $0.00
        initial_proj = ledger.to_projection()
        assert initial_proj.status == "pending"
        assert initial_proj.total_cost_usd is None
        assert initial_proj.budget_remaining_usd == 1.0

        ledger.begin_call(role="analyst", call_id="call-1")
        assert ledger.in_flight_count == 1

        # Unpriced call records tokens while keeping financial status pending
        ledger.record_call(
            role="analyst",
            provider="local",
            model="qwen-coder",
            input_tokens=500,
            output_tokens=120,
            cost_usd=None,
            call_id="call-1",
        )
        assert ledger.in_flight_count == 0
        assert ledger.unpriced_call_count == 1
        assert ledger.settled_call_count == 0
        assert ledger.status == "pending"
        assert ledger.total_cost_usd is None
        assert snapshots[-1].input_tokens == 500
        assert snapshots[-1].output_tokens == 120

        # Settled model call transitions status to settled with exact Decimal accumulation
        ledger.record_call(
            role="writer",
            provider="groq",
            model="llama-3.3-70b",
            input_tokens=1000,
            output_tokens=400,
            cached_tokens=200,
            cost_usd=Decimal("0.00125"),
            call_id="call-2",
        )
        assert ledger.status == "settled"
        assert ledger.total_cost_usd == pytest.approx(0.00125)
        assert ledger.budget_remaining_usd == pytest.approx(0.99875)
        assert ledger.is_over_budget is False

        # Idempotent duplicate call_id does not double-count
        ledger.record_call(
            role="writer",
            provider="groq",
            model="llama-3.3-70b",
            input_tokens=1000,
            output_tokens=400,
            cost_usd=Decimal("0.00125"),
            call_id="call-2",
        )
        assert ledger.settled_call_count == 1
        assert ledger.total_cost_usd == pytest.approx(0.00125)

        # Second settled call in another role updates per-role breakdown and over-budget flag
        ledger.record_call(
            role="verifier_security",
            provider="anthropic",
            model="claude-sonnet",
            input_tokens=2000,
            output_tokens=500,
            cost_usd=Decimal("1.05"),
            call_id="call-3",
        )
        assert ledger.total_cost_usd == pytest.approx(1.05125)
        assert ledger.is_over_budget is True
        assert ledger.budget_remaining_usd == pytest.approx(-0.05125)

        breakdowns = ledger.role_breakdowns()
        assert breakdowns["analyst"].settled_cost_usd is None
        assert breakdowns["analyst"].unpriced_calls == 1
        assert breakdowns["writer"].settled_cost_usd == pytest.approx(0.00125)
        assert breakdowns["verifier_security"].settled_cost_usd == pytest.approx(1.05)

        # Serialization round-trip preserves exact state
        restored = CostLedger.from_dict(ledger.to_dict())
        assert restored.to_projection() == ledger.to_projection()
        assert restored.role_breakdowns() == breakdowns
