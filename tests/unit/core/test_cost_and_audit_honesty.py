"""Cost-count parity and canonical audit-path agreement.

These are the two honesty guarantees STEP 11 establishes:

* An unpriced run is distinguishable from an in-flight run on the wire, and
  that distinction survives persistence and reconstruction.
* ``RunResult.audit_path`` names the same file the audit writer appends to.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from codeguardian.cli.wiring import append_audit_entry, canonical_audit_path
from codeguardian.core.orchestrator.checkpoint_supervisor import CheckpointSupervisor
from codeguardian.core.orchestrator.cost_ledger import CostLedger
from codeguardian.core.orchestrator.langgraph_orchestrator import LangGraphOrchestrator
from codeguardian.core.orchestrator.projection import (
    CostProjection,
    ProgressProjection,
    RunProjection,
)
from codeguardian.core.orchestrator.registry import AgentRegistry
from codeguardian.core.storage.run_queries import RunQueryService
from codeguardian.core.storage.sqlite_store import SQLiteStore


def _unpriced_ledger(run_id: str = "run-local") -> CostLedger:
    ledger = CostLedger(run_id=run_id)
    ledger.record_call(
        role="analyst",
        provider="local",
        model="qwen-coder",
        input_tokens=500,
        output_tokens=120,
        cost_usd=None,
        call_id="c1",
    )
    ledger.record_call(
        role="writer",
        provider="local",
        model="qwen-coder",
        input_tokens=300,
        output_tokens=80,
        cost_usd=None,
        call_id="c2",
    )
    return ledger


class TestUnpricedIsNotZero:
    def test_projection_carries_counts_while_staying_pending(self) -> None:
        proj = _unpriced_ledger().to_projection()
        assert proj.status == "pending"
        assert proj.total_cost_usd is None
        assert proj.settled_calls == 0
        assert proj.unpriced_calls == 2
        assert proj.input_tokens == 800
        assert proj.output_tokens == 200

    def test_zero_dollars_is_still_rejected_while_pending(self) -> None:
        with pytest.raises(ValueError, match="pending"):
            CostProjection(status="pending", total_cost_usd=0.0)
        with pytest.raises(ValueError, match="settled"):
            CostProjection(status="settled", total_cost_usd=None)

    def test_negative_counts_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            CostProjection(unpriced_calls=-1)

    def test_mixed_ledger_reports_both_counts(self) -> None:
        ledger = _unpriced_ledger("run-mixed")
        ledger.record_call(
            role="verifier_security",
            provider="groq",
            model="gpt-oss-120b",
            input_tokens=100,
            output_tokens=40,
            cost_usd=Decimal("0.00125"),
            call_id="c3",
        )
        proj = ledger.to_projection()
        assert proj.status == "settled"
        assert proj.settled_calls == 1
        assert proj.unpriced_calls == 2

    def test_dict_round_trip_preserves_counts(self) -> None:
        ledger = _unpriced_ledger()
        restored = CostLedger.from_dict(ledger.to_dict())
        assert restored.to_projection() == ledger.to_projection()

    def test_query_service_round_trip_preserves_counts(self, tmp_path) -> None:
        ledger = _unpriced_ledger("run-persist")
        projection = RunProjection(
            run_id="run-persist",
            seq=3,
            status="completed",
            cost=ledger.to_projection(),
            progress=ProgressProjection(
                completed_units=2, total_units=2, percent=100.0, estimating=False
            ),
        )
        store = SQLiteStore(tmp_path / "cg.db")
        store.open()
        try:
            service = RunQueryService(store)
            service.persist_projection(projection, cost_entries=ledger.entries)
            rebuilt = service.get_run_projection("run-persist")
            assert rebuilt.cost == projection.cost
            assert rebuilt.cost.unpriced_calls == 2
            assert rebuilt.cost.settled_calls == 0
            assert rebuilt.cost.total_cost_usd is None
        finally:
            store.close()


class TestCanonicalAuditPath:
    def test_writer_and_result_name_the_same_file(self, tmp_path) -> None:
        home = tmp_path / ".codeguardian"
        run_id = "run-audit"
        store = SQLiteStore(tmp_path / "cg.db")
        store.open()
        try:
            orchestrator = LangGraphOrchestrator(
                store=store,
                registry=AgentRegistry(),
                supervisor=CheckpointSupervisor(store),
                audit_writer=lambda entry: append_audit_entry(home, entry),
                input_factory=SimpleNamespace(),
                artifact_root=home / "artifacts" / "repos",
                audit_path_for=lambda rid: canonical_audit_path(home, rid),
            )
            append_audit_entry(
                home,
                {
                    "run_id": run_id,
                    "phase": "output",
                    "agent": "orchestrator",
                    "result": {"status": "success"},
                },
            )
            artifact_dir = home / "artifacts" / "repos" / "repo" / "runs" / run_id
            artifact_dir.mkdir(parents=True, exist_ok=True)
            result = orchestrator._build_run_result(
                run_id=run_id,
                status="success",
                started_at=datetime.now(UTC),
                artifact_dir=artifact_dir,
                error=None,
            )
            expected = canonical_audit_path(home, run_id)
            assert result.audit_path == expected
            assert expected.is_file()
            # The legacy location must NOT be where the chain lives.
            assert not (artifact_dir / "audit.jsonl").exists()
        finally:
            store.close()

    def test_default_behaviour_unchanged_without_resolver(self, tmp_path) -> None:
        store = SQLiteStore(tmp_path / "cg.db")
        store.open()
        try:
            orchestrator = LangGraphOrchestrator(
                store=store,
                registry=AgentRegistry(),
                supervisor=CheckpointSupervisor(store),
                audit_writer=lambda entry: "hash",
                input_factory=SimpleNamespace(),
                artifact_root=tmp_path / "artifacts",
            )
            artifact_dir = tmp_path / "artifacts" / "runs" / "run-x"
            artifact_dir.mkdir(parents=True, exist_ok=True)
            (artifact_dir / "audit.jsonl").write_text("", encoding="utf-8")
            result = orchestrator._build_run_result(
                run_id="run-x",
                status="success",
                started_at=datetime.now(UTC),
                artifact_dir=artifact_dir,
                error=None,
            )
            assert result.audit_path == artifact_dir / "audit.jsonl"
        finally:
            store.close()
