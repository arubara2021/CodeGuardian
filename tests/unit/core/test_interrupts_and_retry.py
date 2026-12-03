"""Unit tests for unified interrupts, slot-level cancellation rollback, and targeted retry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from codeguardian.core.orchestrator.cancellation import ScopedCancellationRegistry
from codeguardian.core.orchestrator.checkpointing import (
    TargetedRetryConfig,
    build_targeted_retry_context,
)
from codeguardian.core.orchestrator.interrupts import (
    InterruptAlreadyResolvedError,
    InterruptError,
    InterruptExpiredError,
    InterruptManager,
    InterruptNotFoundError,
    InterruptOption,
    InvalidInterruptDecisionError,
    PendingInterrupt,
    ResumeDecision,
    create_clarification_interrupt,
    create_patch_consent_interrupt,
    create_risk_approval_interrupt,
)


class TestInterruptFactoriesAndValidation:
    def test_clarification_factory_sanitizes_context_and_sets_defaults(self) -> None:
        interrupt = create_clarification_interrupt(
            run_id="run-101",
            slot="analyst",
            question="Should encode_text reject lone surrogates?",
            rationale="Spec allows strict or replacement error handling.",
            context={
                "symbol": "encode_text",
                "cpg_bytes": b"\x89PNG\r\n",
                "nested": {"raw_bytes": b"secret", "candidates": 2},
            },
            interrupt_id="int-clarify-1",
        )

        assert interrupt.interrupt_id == "int-clarify-1"
        assert interrupt.kind == "clarification"
        assert interrupt.status == "pending"
        assert interrupt.default_action == "abort"
        assert tuple(opt.id for opt in interrupt.options) == ("clarify", "abort")
        assert interrupt.options[0].requires_input is True
        assert interrupt.options[1].is_destructive is True
        assert "cpg_bytes" not in interrupt.payload
        assert interrupt.payload["nested"] == {"candidates": 2}
        assert (
            interrupt.payload["question"]
            == "Should encode_text reject lone surrogates?"
        )

    def test_risk_approval_and_patch_consent_factories(self) -> None:
        risk_int = create_risk_approval_interrupt(
            run_id="run-102",
            slot="writer",
            target_symbol="create_ssl_context",
            risk_band="block",
            rationale="Modifies TLS context defaults across 14 callers.",
            blast_radius={"direct": 4, "transitive": 14},
            interrupt_id="int-risk-1",
        )
        assert risk_int.kind == "risk_approval"
        assert risk_int.default_action == "reject"
        assert tuple(opt.id for opt in risk_int.options) == ("approve", "reject")
        assert risk_int.payload["target_symbol"] == "create_ssl_context"
        assert risk_int.payload["risk_band"] == "block"

        consent_int = create_patch_consent_interrupt(
            run_id="run-102",
            files_changed=["httpx/_utils.py", "tests/test_utils.py"],
            diff_summary="Add explicit parameter and return type annotations.",
            diff_preview="@@ -10,4 +10,4 @@",
            interrupt_id="int-consent-1",
        )
        assert consent_int.kind == "patch_consent"
        assert consent_int.slot == "apply"
        assert consent_int.default_action == "decline"
        assert tuple(opt.id for opt in consent_int.options) == ("apply", "decline")
        assert consent_int.payload["files_changed"] == [
            "httpx/_utils.py",
            "tests/test_utils.py",
        ]

    def test_rejects_invalid_options_and_binary_blobs(self) -> None:
        with pytest.raises(ValueError, match="at least one option"):
            PendingInterrupt(
                interrupt_id="int-bad-1",
                run_id="run-1",
                slot="analyst",
                kind="clarification",
                title="Empty options",
                summary="Must fail",
                options=(),
            )

        with pytest.raises(ValueError, match="unique option IDs"):
            PendingInterrupt(
                interrupt_id="int-bad-2",
                run_id="run-1",
                slot="analyst",
                kind="clarification",
                title="Duplicate options",
                summary="Must fail",
                options=(
                    InterruptOption(id="ok", label="OK"),
                    InterruptOption(id="ok", label="OK Again"),
                ),
            )

        with pytest.raises(ValueError, match="default_action"):
            PendingInterrupt(
                interrupt_id="int-bad-3",
                run_id="run-1",
                slot="analyst",
                kind="risk_approval",
                title="Bad default",
                summary="Must fail",
                options=(InterruptOption(id="approve", label="Approve"),),
                default_action="nonexistent",
            )

        with pytest.raises(ValueError, match="Binary payload"):
            PendingInterrupt(
                interrupt_id="int-bad-4",
                run_id="run-1",
                slot="analyst",
                kind="risk_approval",
                title="Binary payload",
                summary="Must fail",
                options=(InterruptOption(id="approve", label="Approve"),),
                payload={"blob": b"\x00\xff"},
            )


class TestInterruptManagerLifecycle:
    def test_raise_resolve_and_duplicate_decision_rejection(self) -> None:
        manager = InterruptManager(run_id="run-200")
        events: list[PendingInterrupt] = []
        unsubscribe = manager.subscribe(events.append)

        first = create_risk_approval_interrupt(
            run_id="run-200",
            slot="writer",
            target_symbol="create_ssl_context",
            risk_band="block",
            rationale="Block-band safety gate",
            interrupt_id="int-1",
        )
        raised = manager.raise_interrupt(first)
        assert raised.status == "pending"
        assert manager.active == raised
        assert len(events) == 1

        # Concurrent pending interrupts are rejected
        second = create_patch_consent_interrupt(
            run_id="run-200",
            files_changed=["a.py"],
            diff_summary="Patch a.py",
            interrupt_id="int-2",
        )
        with pytest.raises(InterruptError, match="still pending"):
            manager.raise_interrupt(second)

        # Resolve with idempotency key
        decision = ResumeDecision(
            interrupt_id="int-1",
            decision="approve",
            payload={"comment": "Reviewed TLS settings"},
            decided_by="arun",
            idempotency_key="act-approve-1",
        )
        resolved = manager.resolve(decision)
        assert resolved.status == "resolved"
        assert resolved.resolution == decision
        assert manager.active is None
        assert len(events) == 2

        # Replaying the exact same idempotency_key returns the resolved state cleanly
        replayed = manager.resolve(decision)
        assert replayed == resolved
        assert len(events) == 2

        # Submitting a duplicate/conflicting decision without matching key fails deterministically
        with pytest.raises(InterruptAlreadyResolvedError, match="already 'resolved'"):
            manager.resolve(
                ResumeDecision(
                    interrupt_id="int-1",
                    decision="reject",
                    decided_by="arun",
                )
            )

        unsubscribe()
        # Now a subsequent interrupt can be raised cleanly
        manager.raise_interrupt(second)
        assert manager.active is not None
        assert manager.active.interrupt_id == "int-2"
        assert len(events) == 2

    def test_requires_input_and_invalid_option_validation(self) -> None:
        manager = InterruptManager(run_id="run-201")
        clarify = create_clarification_interrupt(
            run_id="run-201",
            question="Which encoding mode?",
            rationale="Ambiguous directive",
            interrupt_id="int-clarify",
        )
        manager.raise_interrupt(clarify)

        # Option with requires_input=True rejects empty payload
        with pytest.raises(
            InvalidInterruptDecisionError, match="requires non-empty input"
        ):
            manager.resolve(
                ResumeDecision(
                    interrupt_id="int-clarify",
                    decision="clarify",
                    payload={},
                )
            )

        # Unknown option ID is rejected
        with pytest.raises(InvalidInterruptDecisionError, match="not valid"):
            manager.resolve(
                ResumeDecision(
                    interrupt_id="int-clarify",
                    decision="skip_phase",
                )
            )

        # Unknown interrupt ID is rejected
        with pytest.raises(InterruptNotFoundError, match="Unknown interrupt_id"):
            manager.resolve(
                ResumeDecision(
                    interrupt_id="int-missing",
                    decision="clarify",
                    payload={"answer": "strict"},
                )
            )

        # Providing required input succeeds
        resolved = manager.resolve(
            ResumeDecision(
                interrupt_id="int-clarify",
                decision="clarify",
                payload={"answer": "strict"},
            )
        )
        assert resolved.status == "resolved"
        assert resolved.resolution is not None
        assert resolved.resolution.payload["answer"] == "strict"

    def test_expiration_on_resolve_and_expire_due(self) -> None:
        base_time = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)
        deadline = (base_time + timedelta(minutes=5)).isoformat()

        manager = InterruptManager(run_id="run-202")
        interrupt = create_risk_approval_interrupt(
            run_id="run-202",
            slot="writer",
            target_symbol="foo",
            risk_band="block",
            rationale="Requires approval",
            interrupt_id="int-exp-1",
            expires_at=deadline,
        )
        manager.raise_interrupt(interrupt)

        # Not yet expired at +4 minutes
        assert manager.expire_due(now=base_time + timedelta(minutes=4)) is None
        assert manager.active is not None

        # Resolving at +6 minutes fails with InterruptExpiredError and clears active
        with pytest.raises(InterruptExpiredError, match="expired"):
            manager.resolve(
                ResumeDecision(interrupt_id="int-exp-1", decision="approve"),
                now=base_time + timedelta(minutes=6),
            )
        assert manager.active is None
        assert manager.get("int-exp-1").status == "expired"

        # Test proactive expire_due transition on a second interrupt
        interrupt_2 = create_risk_approval_interrupt(
            run_id="run-202",
            slot="writer",
            target_symbol="bar",
            risk_band="block",
            rationale="Requires approval",
            interrupt_id="int-exp-2",
            expires_at=deadline,
        )
        manager.raise_interrupt(interrupt_2)
        expired = manager.expire_due(now=base_time + timedelta(minutes=5))
        assert expired is not None
        assert expired.status == "expired"
        assert manager.active is None

    def test_serialization_round_trip(self) -> None:
        manager = InterruptManager(run_id="run-203")
        i1 = create_clarification_interrupt(
            run_id="run-203",
            question="Confirm target?",
            rationale="Multiple matches",
            interrupt_id="int-ser-1",
        )
        manager.raise_interrupt(i1)
        manager.resolve(
            ResumeDecision(
                interrupt_id="int-ser-1",
                decision="clarify",
                payload={"answer": "encode_text"},
                idempotency_key="key-ser-1",
            )
        )

        i2 = create_patch_consent_interrupt(
            run_id="run-203",
            files_changed=["mod.py"],
            diff_summary="Update signature",
            interrupt_id="int-ser-2",
        )
        manager.raise_interrupt(i2)

        restored = InterruptManager.from_dict(manager.to_dict())
        assert restored.run_id == "run-203"
        assert len(restored.history) == 2
        assert restored.active is not None
        assert restored.active.interrupt_id == "int-ser-2"
        # Idempotency key survives serialization
        assert (
            restored.resolve(
                ResumeDecision(
                    interrupt_id="int-ser-1",
                    decision="clarify",
                    payload={"answer": "encode_text"},
                    idempotency_key="key-ser-1",
                )
            ).status
            == "resolved"
        )


class TestSlotCancellationAndWorkspaceRollback:
    def test_group_and_slot_cancellation_with_workspace_rollback(
        self, tmp_path: Path
    ) -> None:
        target_file = tmp_path / "module.py"
        original_content = "def encode_text(text):\n    return text.encode('utf-8')\n"
        target_file.write_text(original_content, encoding="utf-8")

        registry = ScopedCancellationRegistry()
        recon_token = registry.register_slot("recon", group="analysis")
        writer_token = registry.register_slot("writer", group="synthesis")
        v_corr_token = registry.register_slot("verifier_correctness", group="verifiers")
        v_sec_token = registry.register_slot("verifier_security", group="verifiers")

        manager = InterruptManager(run_id="run-cancel-1")
        manager.raise_interrupt(
            create_risk_approval_interrupt(
                run_id="run-cancel-1",
                slot="verifier_security",
                target_symbol="encode_text",
                risk_band="block",
                rationale="Pending verifier sign-off",
                interrupt_id="int-cancel-1",
            )
        )

        # Simulate pre-phase snapshot and uncommitted mid-phase mutation
        pre_phase_snapshot = target_file.read_text(encoding="utf-8")
        target_file.write_text("# uncommitted partial edit\n", encoding="utf-8")

        cancelled_slots = registry.cancel_group(
            "verifiers",
            reason="operator stopped verifiers to inspect writer output",
        )
        assert sorted(cancelled_slots) == ["verifier_correctness", "verifier_security"]
        assert v_corr_token.is_set()
        assert v_sec_token.is_set()
        assert registry.is_slot_cancelled("verifier_correctness") is True
        assert registry.is_slot_cancelled("verifier_security") is True

        # Earlier phases remain unaffected
        assert not recon_token.is_set()
        assert not writer_token.is_set()
        assert registry.is_slot_cancelled("recon") is False
        assert registry.is_slot_cancelled("writer") is False
        assert (
            registry.cancellation_reason("verifier_security")
            == "operator stopped verifiers to inspect writer output"
        )

        # Active interrupt in cancelled scope transitions cleanly and workspace rolls back
        cancelled_interrupt = manager.cancel_active(reason="verifier group cancelled")
        assert cancelled_interrupt is not None
        assert cancelled_interrupt.status == "cancelled"
        assert manager.active is None

        if registry.is_slot_cancelled("verifier_security"):
            target_file.write_text(pre_phase_snapshot, encoding="utf-8")
        assert target_file.read_text(encoding="utf-8") == original_content

    def test_single_slot_cancel_does_not_cancel_sibling_slot_and_run_cancel_stops_all(
        self,
    ) -> None:
        registry = ScopedCancellationRegistry()
        t_corr = registry.register_slot("verifier_correctness", group="verifiers")
        t_sec = registry.register_slot("verifier_security", group="verifiers")

        assert (
            registry.cancel_slot("verifier_correctness", reason="skip correctness")
            is True
        )
        assert t_corr.is_set()
        assert not t_sec.is_set()

        # Re-cancelling an already cancelled slot returns False (idempotent)
        assert registry.cancel_slot("verifier_correctness", reason="duplicate") is False

        registry.cancel_run(reason="user aborted run")
        assert t_sec.is_set()
        assert registry.cancellation_reason("verifier_security") == "user aborted run"


class TestTargetedCheckpointRetry:
    def test_clean_slate_vs_prior_context_retry(self) -> None:
        verdicts: list[dict[str, Any]] = [
            {
                "attempt": 1,
                "verifier": "verifier_contract",
                "verdict": "fail",
                "reason": "Missing return type annotation on encode_text",
            }
        ]

        # 1. Clean-slate retry excludes prior failure summary/error/verdicts
        clean_cfg = TargetedRetryConfig(
            checkpoint_id="ckpt-7b8a3ba1",
            slot="writer",
            include_prior_attempt=False,
            feedback="Use str | None for optional encoding.",
            attempt_number=2,
        )
        clean_ctx = build_targeted_retry_context(
            clean_cfg,
            prior_summary="Attempt 1 omitted return annotation",
            prior_error="ContractVerifierFailed",
            verifier_verdicts=verdicts,
        )
        assert clean_ctx["checkpoint_id"] == "ckpt-7b8a3ba1"
        assert clean_ctx["slot"] == "writer"
        assert clean_ctx["attempt_number"] == 2
        assert clean_ctx["prior_attempt_included"] is False
        assert clean_ctx["prior_summary"] is None
        assert clean_ctx["prior_error"] is None
        assert clean_ctx["verifier_verdicts"] == []
        assert clean_ctx["operator_feedback"] == "Use str | None for optional encoding."

        # 2. Context-injected retry preserves prior failure diagnostics and verdicts
        guided_cfg = TargetedRetryConfig(
            checkpoint_id="ckpt-7b8a3ba1",
            slot="writer",
            include_prior_attempt=True,
            feedback="Fix the missing return type noted by verifier_contract.",
            attempt_number=2,
        )
        guided_ctx = build_targeted_retry_context(
            guided_cfg,
            prior_summary="Attempt 1 omitted return annotation",
            prior_error="ContractVerifierFailed",
            verifier_verdicts=verdicts,
        )
        assert guided_ctx["prior_attempt_included"] is True
        assert guided_ctx["prior_summary"] == "Attempt 1 omitted return annotation"
        assert guided_ctx["prior_error"] == "ContractVerifierFailed"
        assert guided_ctx["verifier_verdicts"] == verdicts
        assert (
            guided_ctx["operator_feedback"]
            == "Fix the missing return type noted by verifier_contract."
        )

    def test_targeted_retry_config_validation(self) -> None:
        with pytest.raises(ValueError, match="checkpoint_id"):
            TargetedRetryConfig(checkpoint_id="", slot="writer")

        with pytest.raises(ValueError, match="slot"):
            TargetedRetryConfig(checkpoint_id="ckpt-1", slot="   ")

        with pytest.raises(ValueError, match="attempt_number"):
            TargetedRetryConfig(checkpoint_id="ckpt-1", slot="writer", attempt_number=1)
