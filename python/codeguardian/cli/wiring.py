"""Explicit composition root for the headless CodeGuardian daemon.

This module assembles the Phase 13 engine from concrete, typed constructors.
It replaces signature-probing discovery with a single deterministic wiring
path: storage and migrations, the plugin and model registries, the agent
registry bound to the legacy phase graph, the per-run slot input factory,
the sandbox execution bridge, and the hash-chained audit writer.

Every engine call made from this module targets a settled Phase 13/13.5
interface. Failures surface as typed CodeGuardianError instances so the
daemon can translate them into structured JSON-RPC error envelopes without
loss of remediation metadata.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import os
import shutil
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from codeguardian.cli.rpc import RpcRouter
from codeguardian.core.agents import (
    AnalystAgent,
    BlastAgent,
    ContractVerifier,
    CorrectnessVerifier,
    ReconAgent,
    SecurityVerifier,
    SkillCuratorAgent,
    TesterAgent,
    WriterAgent,
)
from codeguardian.core.agents.analyst import (
    AnalystInput,
    AnalystResult,
    RefactorChange,
    RefactorSpec,
)
from codeguardian.core.agents.blast import (
    BlastInput,
    BlastResult,
    RankedCaller,
)
from codeguardian.core.agents.contract_verifier import ContractVerifierInput
from codeguardian.core.agents.correctness_verifier import CorrectnessVerifierInput
from codeguardian.core.agents.project_test_suite import (
    ProjectTestSuiteAgent,
    ProjectTestSuiteInput,
)
from codeguardian.core.agents.recon import ReconInput, ReconResult
from codeguardian.core.agents.security_verifier import SecurityVerifierInput
from codeguardian.core.agents.skill_curator import SkillCuratorInput
from codeguardian.core.agents.tester import TesterInput, TesterResult
from codeguardian.core.agents.writer import (
    WriterCandidate,
    WriterInput,
    WriterResult,
)
from codeguardian.core.bridges.jsonrpc_bridge import JSONRPCBridge
from codeguardian.core.config import Config, get_api_key, load_config
from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.orchestrator import (
    LEGACY_GRAPH,
    AgentRegistry,
    LangGraphOrchestrator,
    SlotResolver,
)
from codeguardian.core.orchestrator.checkpoint_supervisor import CheckpointSupervisor
from codeguardian.core.orchestrator.checkpointing import (
    PendingInterrupt as CheckpointInterrupt,
)
from codeguardian.core.orchestrator.checkpointing import attach_interrupt
from codeguardian.core.orchestrator.cost_ledger import CostLedger
from codeguardian.core.orchestrator.interrupts import (
    InterruptManager,
    create_clarification_interrupt,
)
from codeguardian.core.orchestrator.loop import LoopContext
from codeguardian.core.orchestrator.registry import AgentSpec
from codeguardian.core.orchestrator.sandbox_adapter import SandboxExecutorAdapter
from codeguardian.core.plugins import BudgetTracker, PluginRegistry
from codeguardian.core.plugins.context_runtime import cpg_available
from codeguardian.core.prompts import ContextPackOutput, VerdictOutput
from codeguardian.core.providers.budget import BudgetEnvelope
from codeguardian.core.providers.fallback_router import FallbackModelProvider
from codeguardian.core.providers.local_repository import LocalProvider
from codeguardian.core.providers.model_registry import ModelRegistry
from codeguardian.core.sandbox.bubblewrap_backend import BubblewrapBackend
from codeguardian.core.skills.library import SkillLibrary
from codeguardian.core.storage.migration_runner import MigrationRunner
from codeguardian.core.storage.run_queries import RunQueryService
from codeguardian.core.storage.sqlite_store import SQLiteStore
from codeguardian.interfaces.model import ModelProvider
from codeguardian.interfaces.orchestrator import RunConfig
from codeguardian.interfaces.repository import FileChange
from codeguardian.interfaces.sandbox import SandboxSpec
from codeguardian.interfaces.verifier import ContractAssertion

__all__ = [
    "EngineBundle",
    "RunInterruptBridge",
    "RunInterrupted",
    "SandboxVerifyAgent",
    "SandboxVerifyInput",
    "SandboxVerifyResult",
    "SlotInputFactory",
    "append_audit_entry",
    "bind_interrupt_bridge",
    "build_engine",
    "canonical_audit_path",
    "open_sandbox",
]

_CHARACTERIZATION_TEST_NAME = "cg_characterization_test.py"
_LLM_SLOTS = frozenset(
    {
        "analyst",
        "tester",
        "writer",
        "verifier_correctness",
        "verifier_security",
        "verifier_contract",
        "skill_curator",
    }
)
_KEYCHAIN_PROVIDERS = ("anthropic", "openai", "deepseek")
_PROVIDER_KEY_ENVS = (
    "GROQ_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
)


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string with a Z suffix."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _json_safe(value: Any) -> Any:
    """Convert dataclasses and mappings into JSON-serializable structures."""
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


@dataclass(slots=True)
class EngineBundle:
    """Fully assembled engine dependencies injected into the daemon."""

    router: RpcRouter
    store: SQLiteStore
    query_service: RunQueryService
    orchestrator: LangGraphOrchestrator
    skill_library: SkillLibrary
    skill_governor: Any
    skill_graph: Any
    factory: SlotInputFactory
    config: Config
    home: Path

    def close(self) -> None:
        """Release the shared SQLite connection owned by this bundle."""
        with contextlib.suppress(Exception):
            self.store.close()


@dataclass(slots=True)
class _RunState:
    """Per-run execution state owned by the slot input factory."""

    config: RunConfig
    artifact_dir: Path
    budget_usd: float | None
    clone: Path | None = None
    commit: str = "HEAD"
    stack: ExitStack = field(default_factory=ExitStack)
    ledger: CostLedger | None = None
    provider: ModelProvider | None = None
    sandbox: SandboxExecutorAdapter | None = None


class SlotInputFactory:
    """Builds the typed input each legacy-graph slot expects.

    The factory owns per-run cloning, model routing, sandbox lifetime, and
    artifact persistence. Resume reconstruction reads the persisted slot
    artifacts so a resumed walk receives the same typed outputs the original
    walk produced.
    """

    def __init__(
        self,
        *,
        store: SQLiteStore,
        config: Config,
        plugin_registry: PluginRegistry,
        model_registry: ModelRegistry,
        skill_library: SkillLibrary,
    ) -> None:
        self._store = store
        self._config = config
        self._plugins = plugin_registry
        self._models = model_registry
        self._skills = skill_library
        self._runs: dict[str, _RunState] = {}

    def register(
        self,
        run_id: str,
        config: RunConfig,
        *,
        budget_usd: float | None = None,
        cost_ledger: CostLedger | None = None,
    ) -> None:
        """Bind run configuration and budget before the orchestrator starts."""
        rows = self._store.query(
            "SELECT artifact_dir FROM runs WHERE run_id = ? LIMIT 1", (run_id,)
        )
        if not rows:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"run {run_id!r} has no runs row; cannot register input factory",
                details={"run_id": run_id},
            )
        self._runs[run_id] = _RunState(
            config=config,
            artifact_dir=Path(str(rows[0]["artifact_dir"])),
            budget_usd=budget_usd,
            ledger=cost_ledger,
        )

    def finish(self, run_id: str) -> None:
        """Release per-run resources after the orchestrator walk terminates."""
        state = self._runs.pop(run_id, None)
        if state is not None:
            with contextlib.suppress(Exception):
                state.stack.close()

    def build(self, slot_name: str, context: LoopContext) -> Any:
        """Return the typed input object for the requested slot."""
        builders = {
            "recon": self._recon,
            "blast": self._blast,
            "analyst": self._analyst,
            "tester": self._tester,
            "writer": self._writer,
            "sandbox_verify": self._sandbox_verify,
            "verifier_correctness": self._verifier,
            "verifier_security": self._verifier,
            "verifier_contract": self._verifier,
            "skill_curator": self._curator,
            "project_test_suite": self._project_test_suite,
        }
        builder = builders.get(slot_name)
        if builder is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                f"no input builder is wired for slot {slot_name!r}",
                details={"slot": slot_name},
            )
        if slot_name in _LLM_SLOTS:
            self._require_model_key()
        return builder(slot_name, context)

    def persist_slot(self, run_id: str, slot_name: str, output: Any) -> None:
        """Persist a slot output so resume can reconstruct typed results."""
        state = self._runs.get(run_id)
        if state is None or output is None:
            return
        if isinstance(output, ReconResult):
            payload: dict[str, Any] = {
                "artifact": output.artifact,
                "cpg_path": str(output.cpg_path),
            }
        else:
            payload = _json_safe(output)
            if not isinstance(payload, dict):
                payload = {"value": payload}
        target = state.artifact_dir / "slots" / f"{slot_name}.json"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(payload, sort_keys=True, default=str), encoding="utf-8"
            )
        except OSError:
            # Artifact persistence is best-effort; the audit chain remains authoritative.
            pass

    def resume_factory(self, run_id: str, completed: tuple[str, ...]) -> dict[str, Any]:
        """Reconstruct prior slot outputs from persisted artifacts for resume."""
        state = self._runs.get(run_id)
        if state is None:
            return {}
        results: dict[str, Any] = {}
        for slot in completed:
            path = state.artifact_dir / "slots" / f"{slot}.json"
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            results[slot] = self._reconstruct(slot, data)
        return results

    def _state(self, run_id: str) -> _RunState:
        state = self._runs.get(run_id)
        if state is None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"run {run_id!r} was not registered with the input factory",
                details={"run_id": run_id},
            )
        return state

    def _require(self, context: LoopContext, slot: str) -> Any:
        result = context.results.get(slot)
        if result is None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"slot {context.current_slot!r} requires prior output from {slot!r}",
                details={"slot": context.current_slot, "missing": slot},
            )
        return result

    def _ensure_clone(self, context: LoopContext, state: _RunState) -> Path:
        if state.clone is not None and (state.clone / ".git").exists():
            return state.clone
        dest = context.clone_root / context.run_id
        provider = LocalProvider()
        if dest.exists() and any(dest.iterdir()):
            provider._path = dest  # Reuse an existing clone from a prior attempt.
        else:
            provider.clone(context.repo_url, dest)
        meta = provider.get_metadata()
        state.clone = dest
        state.commit = meta.head_commit
        with contextlib.suppress(CodeGuardianError):
            self._store.execute(
                "UPDATE runs SET commit_hash = ? WHERE run_id = ?",
                (meta.head_commit, context.run_id),
            )
        return dest

    def _provider(self, state: _RunState) -> ModelProvider:
        if state.provider is None:
            envelope = (
                BudgetEnvelope(
                    max_cost_usd=state.budget_usd, degradation_policy="downgrade"
                )
                if state.budget_usd is not None
                else None
            )
            state.provider = FallbackModelProvider(
                self._models, budget=envelope, cost_ledger=state.ledger
            )
        return state.provider

    def _require_model_key(self) -> None:
        """Fail with an auth error before any LLM slot when no key is configured.

        A configured local provider needs no key: its registry entry declares
        api_key_source "none". Checking only the cloud env vars and the
        keychain would refuse every LLM slot on a machine running a local
        model, which is a supported configuration, not a missing credential.
        """
        providers = getattr(self._config, "providers", None)
        local = getattr(providers, "local", None)
        if local is None and isinstance(providers, Mapping):
            local = providers.get("local")
        # A typed ProvidersConfig is not a mapping, so `in` raises
        # TypeError. Read the attribute, and require an endpoint or an
        # explicit key source before treating local as configured —
        # an always-present default object must not disable this gate.
        if local is not None and (
            getattr(local, "base_url", None) or getattr(local, "api_key_source", None)
        ):
            return
        for env_name in _PROVIDER_KEY_ENVS:
            if os.environ.get(env_name, "").strip():
                return
        for name in _KEYCHAIN_PROVIDERS:
            if get_api_key(name):
                return
        raise CodeGuardianError(
            ErrorCode.MODEL_AUTH_FAILED,
            "no model provider API key is configured; LLM phases cannot run",
            details={"env_checked": list(_PROVIDER_KEY_ENVS)},
        )

    def _resolve_target(self, state: _RunState, recon: ReconResult) -> tuple[str, str]:
        raw = (state.config.target or "").strip().replace("\\", "/")
        index = recon.artifact.get("hierarchical_index", {}) or {}

        def _key_for(path: str) -> str | None:
            """Locate an index key for ``path`` tolerating root/suffix drift."""
            if not path:
                return None
            if path in index:
                return path
            needle = path.strip("/")
            for key in index:
                k = str(key).strip("/")
                if k == needle or k.endswith("/" + needle) or needle.endswith("/" + k):
                    return str(key)
            base = needle.rsplit("/", 1)[-1]
            for key in index:
                if str(key).rsplit("/", 1)[-1] == base:
                    return str(key)
            return None

        def _symbol_in(key: str, symbol: str) -> str | None:
            symbols = index.get(key) or []
            if symbol in symbols:
                return symbol
            tail = symbol.split(".")[-1]
            for cand in symbols:
                if str(cand) == symbol or str(cand).split(".")[-1] == tail:
                    return str(cand)
            return None

        if ":" in raw:
            path, symbol = raw.split(":", 1)
            key = _key_for(path)
            if key and symbol:
                return key, (_symbol_in(key, symbol) or symbol)
        key = _key_for(raw)
        if key:
            symbols = index.get(key) or []
            if symbols:
                return key, str(symbols[0])
        if raw and raw not in (".", ""):
            for path, symbols in index.items():
                for symbol in symbols:
                    if symbol == raw or str(symbol).split(".")[-1] == raw:
                        return str(path), str(symbol)
        raise CodeGuardianError(
            ErrorCode.FILE_NOT_FOUND,
            f"target {state.config.target!r} did not resolve to a declaration; "
            "pass an explicit --target <file> or <file>:<symbol>",
            details={"target": state.config.target},
        )

    def _open_cpg(self, state: _RunState, recon: ReconResult, clone: Path) -> None:
        from codeguardian import _native

        handle = _native.PyCPG(recon.cpg_bytes)
        state.stack.enter_context(cpg_available(handle, clone))

    def _recon(self, slot: str, context: LoopContext) -> ReconInput:
        state = self._state(context.run_id)
        clone = self._ensure_clone(context, state)
        return ReconInput(
            repo_url=context.repo_url,
            provider="local",
            commit_hash=state.commit,
            clone_root=clone,
            cpg_output_dir=state.artifact_dir / "cpg",
        )

    def _blast(self, slot: str, context: LoopContext) -> BlastInput:
        state = self._state(context.run_id)
        recon = self._require(context, "recon")
        clone = self._ensure_clone(context, state)
        path, symbol = self._resolve_target(state, recon)
        self._open_cpg(state, recon, clone)
        return BlastInput(
            cpg_bytes=recon.cpg_bytes,
            target_path=path,
            target_qualified_name=symbol,
            clone_root=clone,
            run_id=context.run_id,
        )

    def _analyst(self, slot: str, context: LoopContext) -> AnalystInput:
        state = self._state(context.run_id)
        return AnalystInput(
            blast=self._require(context, "blast"),
            recon=self._require(context, "recon"),
            directive=state.config.directive,
            registry=self._plugins,
            provider=self._provider(state),
            model="analyst",
            budget=BudgetTracker(),
            clone_root=state.clone or context.clone_root,
        )

    def _ensure_sandbox(self, state: _RunState, clone: Path) -> None:
        """Open a run-scoped sandbox if one is not already open.

        Raises CodeGuardianError when the sandbox cannot be created.
        The tester calls this inside try/except and proceeds without a
        sandbox on failure; the writer calls it directly and lets the
        error propagate, because the writer needs the sandbox to verify
        its candidate.
        """
        if state.sandbox is None:
            state.sandbox = state.stack.enter_context(open_sandbox(clone, self._config))

    def _tester(self, slot: str, context: LoopContext) -> TesterInput:
        state = self._state(context.run_id)
        analyst = self._require(context, "analyst")
        blast = self._require(context, "blast")
        clone = state.clone or context.clone_root
        # Best-effort sandbox: a failure to create one does not fail the
        # phase. The tester's in-sandbox self-check is optional — its
        # test file is still produced and fed to the writer, and
        # sandbox_verify re-runs it against the spliced candidate with a
        # sandbox the writer opens unconditionally.
        with contextlib.suppress(CodeGuardianError):
            self._ensure_sandbox(state, clone)
        return TesterInput(
            spec=analyst.spec,
            blast=blast,
            registry=self._plugins,
            provider=self._provider(state),
            model="tester",
            budget=BudgetTracker(),
            clone_root=clone,
            target_path=blast.target_path,
            target_symbol=blast.target_qualified_name,
            sandbox_executor=state.sandbox,
            runner_argv=("python3", "-m", "pytest"),
        )

    def _writer(self, slot: str, context: LoopContext) -> WriterInput:
        state = self._state(context.run_id)
        analyst = self._require(context, "analyst")
        blast = self._require(context, "blast")
        tester = self._require(context, "tester")
        clone = state.clone or context.clone_root
        self._ensure_sandbox(state, clone)
        skeleton = ""
        with contextlib.suppress(OSError):
            skeleton = (clone / blast.target_path).read_text(encoding="utf-8")
        test = tester.test_file if getattr(tester, "is_valid", False) else ""
        return WriterInput(
            spec=analyst.spec,
            blast=blast,
            skeleton=skeleton,
            characterization_test=test,
            registry=self._plugins,
            provider=self._provider(state),
            model="writer",
            budget=BudgetTracker(),
            clone_root=clone,
            target_path=blast.target_path,
            target_symbol=blast.target_qualified_name,
            sandbox_executor=state.sandbox,
            characterization_test_path=(_CHARACTERIZATION_TEST_NAME if test else None),
        )

    def _sandbox_verify(self, slot: str, context: LoopContext) -> SandboxVerifyInput:
        state = self._state(context.run_id)
        writer = self._require(context, "writer")
        blast = self._require(context, "blast")
        return SandboxVerifyInput(
            target_path=blast.target_path,
            target_symbol=blast.target_qualified_name,
            clone_root=state.clone or context.clone_root,
            writer=writer,
            tester=context.results.get("tester"),
            blast=blast,
            sandbox=state.sandbox,
        )

    def _verifier(self, slot: str, context: LoopContext) -> Any:
        state = self._state(context.run_id)
        sandbox_result = self._require(context, "sandbox_verify")
        blast = self._require(context, "blast")
        diff = str(getattr(sandbox_result, "diff", "") or "")
        clone = state.clone or context.clone_root
        provider = self._provider(state)
        common = {
            "diff": diff,
            "change_kind": blast.change_kind,
            "blast_score": blast.blast_score,
            "provider": provider,
            "budget": BudgetTracker(),
            "clone_root": clone,
            "target_symbol": blast.target_qualified_name,
        }
        if slot == "verifier_correctness":
            return CorrectnessVerifierInput(
                **common,
                model="correctness_verifier",
                test_result=str(getattr(sandbox_result, "test_result", "") or ""),
            )
        if slot == "verifier_security":
            signals = tuple(
                str(v.get("assumption", ""))
                for v in blast.contract_violations
                if v.get("risk") == "critical"
            )
            return SecurityVerifierInput(
                **common,
                model="security_verifier",
                original_security_signals=signals,
            )
        return ContractVerifierInput(
            **common,
            model="contract_verifier",
            contract_assertions=blast.contract_assertions,
        )

    def _curator(self, slot: str, context: LoopContext) -> SkillCuratorInput:
        state = self._state(context.run_id)
        blast = self._require(context, "blast")
        sandbox_result = context.results.get("sandbox_verify")
        verdicts: list[str] = []
        failure_reason = ""
        all_pass = True
        for name in (
            "verifier_correctness",
            "verifier_security",
            "verifier_contract",
        ):
            result = context.results.get(name)
            verdict = str(
                getattr(getattr(result, "verdict", None), "verdict", "uncertain")
            )
            reason = str(getattr(result, "verdict_reason", "") or "")
            verdicts.append(f"{name}: {verdict} ({reason})")
            if verdict != "pass":
                all_pass = False
                failure_reason = failure_reason or f"{name}: {verdict} {reason}"
        existing = tuple(
            str(record.get("name", "")) for record in self._skills.list_skills()
        )
        return SkillCuratorInput(
            outcome="success" if all_pass else "failure",
            directive=state.config.directive,
            target_symbol=blast.target_qualified_name,
            target_path=blast.target_path,
            diff=str(getattr(sandbox_result, "diff", "") or ""),
            verifier_verdicts="\n".join(verdicts),
            test_results=str(getattr(sandbox_result, "test_result", "") or ""),
            failure_reason=failure_reason,
            provider=self._provider(state),
            model="skill_curator",
            budget=BudgetTracker(),
            clone_root=state.clone or context.clone_root,
            existing_skills=existing,
        )

    def _project_test_suite(
        self, slot: str, context: LoopContext
    ) -> ProjectTestSuiteInput:
        state = self._state(context.run_id)
        recon = self._require(context, "recon")
        clone = state.clone or context.clone_root
        # Best-effort sandbox: by the time this slot runs, the writer
        # already opened one and it is still live in state.stack. If
        # that sandbox is gone for any reason, the agent refuses
        # cleanly instead of crashing.
        with contextlib.suppress(CodeGuardianError):
            self._ensure_sandbox(state, clone)
        extensions = (recon.artifact or {}).get("extensions") or {}
        return ProjectTestSuiteInput(
            clone_root=clone,
            test_roots=tuple(extensions.get("test_roots") or ()),
            test_command=extensions.get("test_command"),
            sandbox_executor=state.sandbox,
        )

    def _reconstruct(self, slot: str, data: dict[str, Any]) -> Any:
        if slot == "recon":
            cpg_path = Path(str(data.get("cpg_path", "")))
            return ReconResult(
                artifact=dict(data.get("artifact", {})),
                cpg_bytes=cpg_path.read_bytes(),
                cpg_path=cpg_path,
            )
        if slot == "blast":
            callers = tuple(
                RankedCaller(**item) for item in data.get("ranked_callers", [])
            )
            assertions = tuple(
                ContractAssertion(**item)
                for item in data.get("contract_assertions", [])
            )
            fields = {
                key: value
                for key, value in data.items()
                if key not in ("ranked_callers", "contract_assertions")
            }
            for key in (
                "direct_callers",
                "transitive_callers",
                "contract_violations",
                "coverage_gaps",
            ):
                fields[key] = tuple(fields.get(key, ()))
            return BlastResult(
                **fields, ranked_callers=callers, contract_assertions=assertions
            )
        if slot == "analyst":
            spec_raw = dict(data.get("spec", {}))
            changes = tuple(
                RefactorChange(**item) for item in spec_raw.get("changes", [])
            )
            spec = RefactorSpec(
                directive=str(spec_raw.get("directive", "")),
                target=str(spec_raw.get("target", "")),
                changes=changes,
                constraints=tuple(spec_raw.get("constraints", ())),
            )
            return AnalystResult(
                spec=spec,
                context_pack=ContextPackOutput(
                    role="analyst", files=(), reason="resumed from artifact"
                ),
                context_pack_artifact=data.get("context_pack_artifact"),
                status=data.get("status", "success"),
                warnings=tuple(data.get("warnings", ())),
            )
        if slot == "tester":
            return TesterResult(
                test_file=str(data.get("test_file", "")),
                is_refusal=bool(data.get("is_refusal", False)),
                is_valid=bool(data.get("is_valid", False)),
                refusal_code=data.get("refusal_code"),
                refusal_reason=data.get("refusal_reason"),
                failure_reason=data.get("failure_reason"),
                attempts=int(data.get("attempts", 0)),
            )
        if slot == "writer":
            candidates = tuple(
                WriterCandidate(
                    source=str(item.get("source", "")),
                    compliance_score=float(item.get("compliance_score", 0.0)),
                    diff_size=int(item.get("diff_size", 0)),
                    verification=item.get("verification"),
                )
                for item in data.get("candidates", [])
            )
            return WriterResult(
                candidates=candidates,
                status=data.get("status", "refused"),
                requires=tuple(data.get("requires", ())),
                refusal_reason=data.get("refusal_reason"),
                total_attempted=int(data.get("total_attempted", 0)),
            )
        if slot == "sandbox_verify":
            return SimpleNamespace(**data)
        if slot.startswith("verifier_"):
            verdict_raw = dict(data.get("verdict", {}))
            verdict = VerdictOutput(
                role=str(verdict_raw.get("role", slot)),
                verdict=str(verdict_raw.get("verdict", "uncertain")),
                confidence=verdict_raw.get("confidence"),
                findings=(),
                reason=str(verdict_raw.get("reason", "")),
            )
            return SimpleNamespace(
                verdict=verdict,
                verdict_reason=data.get("verdict_reason"),
                pre_scan={},
                pre_scan_conflict=False,
                is_refusal=bool(data.get("is_refusal", False)),
            )
        if slot == "skill_curator":
            return SimpleNamespace(proposal=None, has_proposal=False, is_refusal=False)
        return data


def _locate_rpcd() -> Path:
    """Locate the codeguardian-rpcd sandbox daemon executable."""
    env_path = os.environ.get("CODEGUARDIAN_RPCD_BIN", "").strip()
    if env_path and Path(env_path).is_file():
        return Path(env_path)
    found = shutil.which("codeguardian-rpcd")
    if found:
        return Path(found)
    here = Path(__file__).resolve()
    for parent in here.parents:
        for profile in ("release", "debug"):
            candidate = parent / "rust" / "target" / profile / "codeguardian-rpcd"
            if candidate.is_file():
                return candidate
    cache = Path.home() / ".cache" / "codeguardian-target"
    for profile in ("release", "debug"):
        candidate = cache / profile / "codeguardian-rpcd"
        if candidate.is_file():
            return candidate
    raise CodeGuardianError(
        ErrorCode.SANDBOX_CREATE_FAILED,
        "codeguardian-rpcd was not found; build it with "
        "'cargo build --release -p codeguardian-rpcd'",
    )


@contextmanager
def open_sandbox(working_dir: Path, config: Config) -> Iterator[SandboxExecutorAdapter]:
    """Open an isolated sandbox through the Rust rpcd daemon for one phase."""
    bridge = JSONRPCBridge([str(_locate_rpcd())])
    bridge.start()
    backend = BubblewrapBackend(bridge)
    spec = SandboxSpec(
        language="python",
        working_dir=working_dir,
        memory_mb=config.sandbox.memory_limit_mb,
        cpu_cores=config.sandbox.cpu_limit_cores,
        process_limit=config.sandbox.process_limit,
        network_during_deps=config.sandbox.network_during_deps,
    )
    adapter = SandboxExecutorAdapter(backend, spec)
    try:
        with adapter as active:
            yield active
    finally:
        bridge.stop()


_AUDIT_LOCKS: dict[str, threading.Lock] = {}
_AUDIT_LOCKS_GUARD = threading.Lock()


def _audit_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _AUDIT_LOCKS_GUARD:
        lock = _AUDIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDIT_LOCKS[key] = lock
        return lock


def canonical_audit_path(home: Path, run_id: str) -> Path:
    """Return the one canonical audit-log path for ``run_id``.

    The writer, ``RunResult.audit_path``, the daemon's ``audit.verify``, and
    the Rust ``cg audit`` resolver all name this file. Defining it once is
    what keeps those four from drifting apart.
    """
    return home / "runs" / run_id / "audit.jsonl"


def append_audit_entry(home: Path, entry: Mapping[str, Any]) -> str:
    """Append one hash-chained audit entry compatible with the Rust verifier.

    The payload is serialized with sorted keys, compact separators, and raw
    UTF-8 so the Python writer and codeguardian-audit produce identical
    payload hashes for the same logical entry.
    """
    run_id = str(entry.get("run_id") or "daemon")
    path = canonical_audit_path(home, run_id)
    with _audit_lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = "GENESIS"
        if path.is_file():
            lines = [
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            if lines:
                prev_hash = str(json.loads(lines[-1]).get("entry_hash") or "GENESIS")
        payload: dict[str, Any] = {
            "entry_id": str(uuid.uuid4()),
            "timestamp": _now_iso(),
            "run_id": run_id,
            "phase": str(entry.get("phase") or "output"),
            "agent": str(entry.get("agent") or "orchestrator"),
            "result": _json_safe(entry.get("result") or {"status": "success"}),
            "checkpoint_id": entry.get("checkpoint_id"),
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        payload_hash = hashlib.sha256(canonical).hexdigest()
        entry_hash = hashlib.sha256(
            (prev_hash + payload_hash).encode("utf-8")
        ).hexdigest()
        record = {
            "payload": payload,
            "payload_hash": payload_hash,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                + "\n"
            )
        return entry_hash


_ACTIVE_INTERRUPT_BRIDGE: contextvars.ContextVar[RunInterruptBridge | None] = (
    contextvars.ContextVar("codeguardian_interrupt_bridge", default=None)
)


@contextmanager
def bind_interrupt_bridge(bridge: RunInterruptBridge | None) -> Iterator[None]:
    """Bind the interrupt bridge for the current execution context."""
    token = _ACTIVE_INTERRUPT_BRIDGE.set(bridge)
    try:
        yield
    finally:
        _ACTIVE_INTERRUPT_BRIDGE.reset(token)


class RunInterrupted(Exception):
    """Control-flow signal raised when a slot pauses for operator input."""

    def __init__(self, interrupt_id: str) -> None:
        super().__init__(f"run paused for interrupt {interrupt_id}")
        self.interrupt_id = interrupt_id


class RunInterruptBridge:
    """Routes clarification interrupts from worker threads to the daemon loop."""

    def __init__(
        self,
        *,
        manager: InterruptManager,
        store: SQLiteStore,
        loop: asyncio.AbstractEventLoop,
        publish: Any,
    ) -> None:
        self._manager = manager
        self._store = store
        self._loop = loop
        self._publish = publish

    def raise_clarification(self, run_id: str, clarification: Any) -> str:
        interrupt = create_clarification_interrupt(
            run_id=run_id,
            slot="analyst",
            question=clarification.question,
            rationale="The analyst requires operator clarification to proceed.",
            context={
                "options": list(clarification.options),
                "default": clarification.default,
            },
        )
        self._manager.raise_interrupt(interrupt)
        checkpoint_interrupt = CheckpointInterrupt(
            interrupt_id=interrupt.interrupt_id,
            run_id=run_id,
            slot_name=interrupt.slot,
            kind="input",
            reason=interrupt.summary,
            payload=dict(interrupt.payload),
        )
        with contextlib.suppress(CodeGuardianError):
            attach_interrupt(self._store, run_id=run_id, interrupt=checkpoint_interrupt)
        asyncio.run_coroutine_threadsafe(self._publish(run_id, interrupt), self._loop)
        return interrupt.interrupt_id


def _splice_candidate(original: str, symbol: str, candidate: str) -> str | None:
    """Replace the target declaration with the candidate source, or return None."""
    import ast

    try:
        tree = ast.parse(original)
    except SyntaxError:
        return None
    scope: list[Any] = list(tree.body)
    target: Any = None
    for part in symbol.split("."):
        found = None
        for node in scope:
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == part
            ):
                found = node
                break
        if found is None:
            return None
        target = found
        scope = list(found.body) if isinstance(found, ast.ClassDef) else []
    if target is None:
        return None
    segment = ast.get_source_segment(original, target)
    if segment is None:
        return None
    spliced = original.replace(segment, candidate, 1)
    try:
        ast.parse(spliced)
    except SyntaxError:
        return None
    return spliced


_MYPY_ARGV = (
    "python3",
    "-m",
    "mypy",
    "--ignore-missing-imports",
    "--follow-imports=silent",
    "--no-error-summary",
    "--no-incremental",
)


@dataclass(frozen=True, slots=True)
class _MypyOutcome:
    """Result of one mypy invocation inside the sandbox.

    ``status`` is the three-way classification the caller needs:
      - ``"pass"``: mypy ran and found no type errors.
      - ``"fail"``: mypy ran and reported type errors.
      - ``"skip"``: mypy could not produce a usable answer (not installed,
        fatal error, or execution failure). A skip is not a failure —
        the sandbox is not required to ship a static checker.
    """

    status: Literal["pass", "fail", "skip"]
    detail: str = ""


def _run_mypy(executor: SandboxExecutorAdapter, target_path: str) -> _MypyOutcome:
    """Run mypy on one file inside the sandbox and classify the result."""
    try:
        outcome = executor.run([*_MYPY_ARGV, target_path], timeout_s=120.0)
    except CodeGuardianError as exc:
        return _MypyOutcome("skip", f"mypy execution failed: {exc.message[:200]}")

    stdout = (outcome.stdout or "").strip()
    stderr = (outcome.stderr or "").strip()
    combined = "\n".join(part for part in (stdout, stderr) if part)

    if outcome.exit_code == 127 or "No module named mypy" in combined:
        return _MypyOutcome("skip", "mypy not installed in sandbox")
    if outcome.exit_code == 0:
        return _MypyOutcome("pass")
    if outcome.exit_code == 2:
        return _MypyOutcome("skip", f"mypy fatal: {combined[-200:] or 'exit code 2'}")
    return _MypyOutcome("fail", combined[-500:] or f"mypy exit {outcome.exit_code}")


def _mypy_verdict(
    before: _MypyOutcome,
    after: _MypyOutcome,
) -> tuple[Literal["pass", "fail", "skip"], str]:
    """Combine baseline and post-splice mypy outcomes into one verdict.

    Returns:
        A two-tuple ``(verdict, detail)``:
          - ``("pass", "")`` — no regression.
          - ``("fail", "<errors>")`` — the candidate introduced type errors.
          - ``("skip", "<reason>")`` — mypy could not produce a verdict.
    """
    if before.status == "skip":
        return "skip", f"baseline: {before.detail}"
    if after.status == "skip":
        return "skip", f"post-splice: {after.detail}"
    if before.status == "fail":
        return "skip", "baseline already failed mypy; cannot attribute new errors"
    if after.status == "fail":
        return "fail", after.detail
    return "pass", ""


@dataclass(frozen=True, slots=True)
class SandboxVerifyInput:
    """Input to the deterministic sandbox verification slot."""

    target_path: str
    target_symbol: str
    clone_root: Path
    writer: WriterResult
    tester: TesterResult | None
    blast: BlastResult
    sandbox: SandboxExecutorAdapter | None


@dataclass(frozen=True, slots=True)
class SandboxVerifyResult:
    """Outcome of splicing and testing the top writer candidate in isolation."""

    ok: bool
    refused: bool
    diff: str
    test_result: str
    test_exit_code: int | None
    summary: str
    refusal_reason: str | None = None
    test_output: Any = None


class SandboxVerifyAgent:
    """Deterministic sandbox verification agent for the legacy graph slot.

    Splices the highest-ranked writer candidate into the target file inside
    the isolated sandbox, runs the characterization test, and emits the
    unified diff plus the test outcome consumed by the independent verifiers.
    """

    name = "sandbox_verify"
    phase = "sandbox_verify"
    is_deterministic = True
    requires_tools: tuple[str, ...] = ()
    can_refuse = True

    async def run(self, input: SandboxVerifyInput) -> SandboxVerifyResult:
        candidates = input.writer.candidates
        if not candidates:
            return SandboxVerifyResult(
                ok=False,
                refused=True,
                diff="",
                test_result="",
                test_exit_code=None,
                summary="writer produced no candidate to verify",
                refusal_reason=input.writer.refusal_reason or "no_candidates",
            )
        target_file = input.clone_root / input.target_path
        original = target_file.read_text(encoding="utf-8")
        spliced = _splice_candidate(original, input.target_symbol, candidates[0].source)
        if spliced is None:
            return SandboxVerifyResult(
                ok=False,
                refused=True,
                diff="",
                test_result="",
                test_exit_code=None,
                summary="candidate did not splice cleanly into the target file",
                refusal_reason="splice_failed",
            )
        repo = LocalProvider()
        repo._path = input.clone_root
        diff = repo.get_diff([FileChange(path=input.target_path, new_content=spliced)])
        executor = input.sandbox
        if executor is None:
            return SandboxVerifyResult(
                ok=False,
                refused=True,
                diff=diff,
                test_result="",
                test_exit_code=None,
                summary="sandbox executor unavailable for verification",
                refusal_reason="sandbox_unavailable",
            )
        test_source = (
            input.tester.test_file
            if input.tester is not None and input.tester.is_valid
            else ""
        )
        try:
            # Baseline type check: runs against the ORIGINAL file, which is
            # still on disk because the spliced write has not happened yet.
            # Capturing the pre-existing type-error state prevents blaming
            # the candidate for errors it did not introduce.
            mypy_before = _run_mypy(executor, input.target_path)

            executor.write_file(input.target_path, spliced)
            if test_source:
                executor.write_file(_CHARACTERIZATION_TEST_NAME, test_source)
                outcome = executor.run(
                    [
                        "python3",
                        "-m",
                        "pytest",
                        _CHARACTERIZATION_TEST_NAME,
                        "-v",
                        "--tb=short",
                    ],
                    timeout_s=300.0,
                )
                exit_code: int | None = outcome.exit_code
                passed = exit_code == 0
                test_result = "PASS" if passed else f"FAIL: {outcome.stderr[-500:]}"
                summary = (
                    f"characterization test {'passed' if passed else 'failed'} "
                    f"(exit={exit_code})"
                )
                test_output: Any = outcome
            else:
                exit_code = None
                passed = True
                test_result = "SKIPPED: no characterization test available"
                summary = "candidate spliced; no characterization test to run"
                test_output = None

            # Post-splice type check on the candidate. A regression against
            # the baseline becomes a FAIL prefix, so the correctness
            # verifier's existing pre-scan (startswith("FAIL") → apply_veto)
            # downgrades a model "pass" to "uncertain" automatically. No
            # changes are required in correctness_verifier.py.
            mypy_after = _run_mypy(executor, input.target_path)
            mypy_verdict, mypy_detail = _mypy_verdict(mypy_before, mypy_after)

            if mypy_verdict == "fail":
                passed = False
                if test_result.startswith("FAIL"):
                    test_result = f"{test_result}\nFAIL: mypy: {mypy_detail}"
                else:
                    test_result = f"FAIL: mypy: {mypy_detail}"
                summary = f"{summary}; mypy reported type errors"
            elif mypy_verdict == "skip":
                summary = f"{summary}; mypy skipped ({mypy_detail})"
            else:
                summary = f"{summary}; mypy passed"
        finally:
            with contextlib.suppress(Exception):
                executor.write_file(input.target_path, original)
        return SandboxVerifyResult(
            ok=passed,
            refused=False,
            diff=diff,
            test_result=test_result,
            test_exit_code=exit_code,
            summary=summary,
            test_output=test_output,
        )


class _AnalystInterruptWrapper:
    """Converts analyst clarification requests into unified interrupts.

    The wrapped agent preserves the analyst name and typed run signature so
    the registry resolver binds it to the analyst slot unchanged. A
    needs_input result raises a clarification interrupt and pauses the walk
    cleanly instead of failing the analyst exit gate.
    """

    name = "analyst"

    def __init__(self, inner: AnalystAgent) -> None:
        self._inner = inner

    async def run(self, input: AnalystInput) -> AnalystResult:
        result = await self._inner.run(input)
        if result.needs_input and result.clarification is not None:
            bridge = _ACTIVE_INTERRUPT_BRIDGE.get()
            if bridge is not None:
                interrupt_id = bridge.raise_clarification(
                    input.blast.run_id, result.clarification
                )
                raise RunInterrupted(interrupt_id)
        return result


def build_agent_registry() -> AgentRegistry:
    """Register the ten legacy-pipeline agents with their capability tags."""
    registry = AgentRegistry()
    specs = (
        ("recon", ReconAgent(), {"deterministic", "cpg-builder"}),
        ("blast", BlastAgent(), {"deterministic", "graph-query"}),
        (
            "analyst",
            _AnalystInterruptWrapper(AnalystAgent()),
            {"llm", "reasoning", "spec-producer"},
        ),
        ("tester", TesterAgent(), {"llm", "coding", "test-producer"}),
        ("writer", WriterAgent(), {"llm", "coding", "code-producer"}),
        (
            "sandbox_verify",
            SandboxVerifyAgent(),
            {"deterministic", "sandbox-runner"},
        ),
        (
            "correctness_verifier",
            CorrectnessVerifier(),
            {"llm", "reasoning", "verdict-producer", "correctness"},
        ),
        (
            "security_verifier",
            SecurityVerifier(),
            {"llm", "reasoning", "verdict-producer", "security"},
        ),
        (
            "contract_verifier",
            ContractVerifier(),
            {"llm", "reasoning", "verdict-producer", "contract"},
        ),
        (
            "skill_curator",
            SkillCuratorAgent(),
            {"llm", "reasoning", "skill-producer"},
        ),
        (
            "project_test_suite",
            ProjectTestSuiteAgent(),
            {"deterministic", "test-suite-runner"},
        ),
    )
    for name, agent, tags in specs:
        registry.register(
            AgentSpec(name=name, agent=agent, capability_tags=frozenset(tags))
        )
    return registry


def build_engine(config: Any) -> EngineBundle:
    """Assemble the complete engine bundle for the daemon from typed constructors."""
    core_config = load_config()
    home = Path(os.environ.get("CODEGUARDIAN_HOME", "~/.codeguardian")).expanduser()
    db_path = (config.db_path or (home / "codeguardian.db")).expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    repo_root = (
        config.repo_root.expanduser().resolve()
        if config.repo_root is not None
        else Path.cwd().resolve()
    )
    schemas_dir = repo_root / "schemas"
    if not schemas_dir.is_dir():
        schemas_dir = Path(__file__).resolve().parents[3] / "schemas"

    store = SQLiteStore(db_path)
    store.open()
    MigrationRunner(store).run()
    query_service = RunQueryService(store)
    plugin_registry = PluginRegistry.discover_bundled(
        sqlite_store=store, schemas_dir=schemas_dir
    )
    model_registry = ModelRegistry.load()
    skill_library = SkillLibrary(
        sqlite_store=store,
        root=home,
        schemas_dir=schemas_dir,
        config=core_config.skills,
    )
    factory = SlotInputFactory(
        store=store,
        config=core_config,
        plugin_registry=plugin_registry,
        model_registry=model_registry,
        skill_library=skill_library,
    )
    registry = build_agent_registry()
    # Fail fast at daemon startup if any required legacy slot cannot be resolved.
    SlotResolver(registry).resolve(LEGACY_GRAPH)
    orchestrator = LangGraphOrchestrator(
        store=store,
        registry=registry,
        supervisor=CheckpointSupervisor(store),
        audit_writer=lambda entry: append_audit_entry(home, entry),
        input_factory=factory,
        artifact_root=home / "artifacts" / "repos",
        repo_root=repo_root,
        config_home=home,
        resume_factory=factory.resume_factory,
        audit_path_for=lambda run_id: canonical_audit_path(home, run_id),
    )
    return EngineBundle(
        router=RpcRouter(),
        store=store,
        query_service=query_service,
        orchestrator=orchestrator,
        skill_library=skill_library,
        skill_governor=skill_library.governor(),
        skill_graph=skill_library.graph(),
        factory=factory,
        config=core_config,
        home=home,
    )
