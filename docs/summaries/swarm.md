# CodeGuardian — Comprehensive Agent Handoff & Operating Manual

**Document Purpose:** Complete technical onboarding, current repository state, completed architecture inventory, operational rules, and execution plan for the next engineering agent.
**Snapshot Date:** 2026-11-24
**Repository Root:** `/mnt/c/Users/arun0/Videos/CodeGuardian`
**Current Verified Baseline:** Phases 1–13 + Block 13.5 Complete (`1,909 passed, 14 skipped, 7 xfailed, 5 xpassed`, `0` failures)
**Immediate Next Target:** Phase 14 — Decoupled UIs (Headless Python Daemon, 60fps Rust Swarm TUI, VS Code Extension, and CLI) on branch `phase-14-cli`

---

## 1. What CodeGuardian Is

**CodeGuardian** (`v0.1.0`) is a deterministic-first, verification-gated, multi-language AI code refactoring and software engineering agent harness engine. Rather than letting an LLM edit files blindly, CodeGuardian compiles structural program graphs in Rust, computes transitive blast radius and contract risk bands, executes multi-agent reasoning over bounded context packs, validates every candidate patch through a three-layer zero-token and adversarial verifier stack, enforces capability attenuation and cryptographic hash-chained audit logs, and manages procedural memory across runs.

### Hybrid Runtime Architecture

1. **Python 3.12 Core & Orchestration Engine (`python/codeguardian/`)**
   - **Foundation (`core/errors/`, `core/config/`):** Typed error taxonomy (`ErrorCode`, `ErrorCategory`, retry policies, remediation actions, secret redaction, standard-library exception translation) and validated TOML configuration with OS keychain secret resolution.
   - **Storage Layer (`core/storage/`):** WAL-mode SQLite (`sqlite_store.py`) with `sqlite-vec` vector search and FTS5 full-text indexing, content-addressed filesystem artifact storage (`filesystem_store.py`), binary Code Property Graph storage (`graph_store.py`), LRU/disk cache (`cache.py`), forward-only SQL migration runner (`migrations/001`–`008`), skill index (`skill_store.py`), and unified read-model parity / idempotency service (`run_queries.py`).
   - **Contracts & Bridges (`interfaces/`, `core/bridges/`):** 12 formal `Protocol` definitions (`RepositoryProvider`, `ApplyProvider`, `ModelProvider`, `SandboxBackend`, `Orchestrator`, `Agent`, `ToolPlugin`, `VerifierPlugin`, `ReporterPlugin`, `LanguagePlugin`, `MCPClient`, `MCPServer`) and dual Python-to-Rust transports (`pyo3_bridge.py` in-process and `jsonrpc_bridge.py` out-of-process).
   - **Providers & Sandboxes (`core/providers/`, `core/sandbox/`):** Local, GitHub, and GitLab repository providers; consent-gated `ApplyProvider`; Anthropic, OpenAI, DeepSeek, and OpenAI-compatible model providers with `FallbackModelProvider` (budget envelopes, blast-band escalation, role-based fallback); Bubblewrap (Linux default) and Docker (fallback) sandbox drivers.
   - **Plugin Subsystem (`core/plugins/`, `plugins_bundled/`):** Manifest schema v1.2 validation, N / N-1 interface version negotiation, `sys.addaudithook` permission enforcement, timeout-isolated fault barriers, 8 bundled language plugins (`python`, `typescript`, `javascript`, `java`, `go`, `rust`, `c`, `cpp`), `ast_grep` and `code_analysis` tool plugins, and a SARIF 2.1.0 reporter plugin.
   - **Prompts & Agents (`prompts/`, `core/agents/`):** 7 versioned Markdown prompts (`v1.0.0`) and 9 specialized agents: deterministic `recon` and `blast`, plus LLM-backed `analyst`, `tester`, `writer`, `correctness_verifier`, `security_verifier`, `contract_verifier`, and `skill_curator`.
   - **Skills Module v2 (`core/skills/`):** Six-layer lifecycle-managed procedural memory system featuring a typed skill dependency graph (`SkillGraph`), reverse-weighted Personalized PageRank (`ppr.py`), token-budget-aware hydration (`hydrator.py`), optional cross-encoder reranking (`reranker.py`), negative-knowledge failure memory (`negative.py`), security admission scanner (`security.py`), lifecycle state machine (`governor.py`), provenance pinning (`provenance.py`), and shadow-sidecar evolution (`evolver.py`).
   - **Orchestrator & Control Plane (`core/orchestrator/`, `core/telemetry/`):** Graph-driven execution engine (`PhaseGraph`, `LEGACY_GRAPH`, `SlotResolver`, `loop.run_loop`, `LangGraphOrchestrator`), hot/cold `EvidenceBus`, phase entry/exit gates (`phase_gates.py`), consent gates (`consent.py`), checkpointing and targeted slot retry (`checkpointing.py`, `checkpoint_supervisor.py`), hierarchical slot/group/run cancellation with workspace snapshot rollback (`cancellation.py`, `workspace_snapshot.py`), unified human-in-the-loop interrupts (`interrupts.py`), live read-model projections (`projection.py`), cursor-replayed activity streams (`activity.py`), per-call cost tracking (`cost_ledger.py`), three-layer verification (`deterministic_gate.py`, `verifier_stack.py`), context compaction (`context_engine.py`), capability attenuation (`capability_attenuation.py`), and OpenTelemetry/LangSmith tracing (`core/telemetry/`).

2. **Rust 1.99.0 Native Kernel & Engines (`rust/crates/`)**
   - `codeguardian-rpc`: JSON-RPC over stdio protocol, server, and client.
   - `codeguardian-kernel`: Tree-sitter parser for 8 languages, AST, symbol table, call graph, Control Flow Graph (CFG), Program Dependence Graph (PDG), Code Property Graph (CPG) merge, incremental graph updates, query engine, and runtime `.so` grammar loader (`libloading`).
   - `codeguardian-blast`: Direct and transitive caller traversal, contract violation detection, test coverage gap analysis, blast score computation, and risk band classification (`proceed`, `review`, `block`).
   - `codeguardian-sandbox`: Bubblewrap and Docker sandbox execution, resource quotas, network isolation, warm container pool.
   - `codeguardian-audit`: Append-only SHA-256 hash-chained audit writer, cryptographic chain verifier, and audit exporter.
   - `codeguardian-policy`: Sandbox policy, plugin permission, and resource limit enforcement.
   - `codeguardian-pyo3`: In-process native extension compiled to `python/codeguardian/_native.so`.

---

## 2. Environment & Mandatory Operating Rules

### Development Environment

| Item | Value / Command |
|---|---|
| Operating System | WSL2 Ubuntu 24.04 on Windows (`LAPTOP-T76BT2MM`) |
| Repository Path | `/mnt/c/Users/arun0/Videos/CodeGuardian` |
| Python & Venv | Python `3.12.3` in `.venv` (`source .venv/bin/activate`) |
| Python Test Command | `PYTHONPATH=python pytest` (or `PYTHONPATH=python python3 -m pytest tests/ -q`) |
| Rust Toolchain | Rust `1.99.0` (stable), `CARGO_TARGET_DIR=$HOME/.cache/codeguardian-target` |
| Rust Test Command | `cargo test --manifest-path rust/Cargo.toml --workspace` |
| Native `.so` Build | `cargo build --workspace --release && cp "$CARGO_TARGET_DIR/release/libcodeguardian_native.so" python/codeguardian/_native.so` |
| Linter & Formatter | `ruff check python/ tests/ sandtest/` and `ruff format --check python/ tests/ sandtest/` |

### Critical Operational Constraints

1. **WSL-Only Execution:** Run every `python`, `pytest`, `ruff`, `cargo`, `npm`, and `git` command inside **WSL2 Ubuntu**. Never run bash commands in Windows PowerShell; PowerShell shares the NTFS mount and drops zero-byte files into the working tree.
2. **Do Not Use Maturin:** `pyproject.toml` intentionally omits `features = ["extension-module"]` under `[tool.maturin]` because that feature belongs on the `pyo3` dependency. Always build the native extension with `cargo build --workspace --release` and copy `libcodeguardian_native.so` to `python/codeguardian/_native.so`.
3. **Rule 1 — Write Once, Never Rewrite Completed Phases:** Files in Phases 1–13 are frozen. Do not modify `python/codeguardian/core/` or existing Rust engine crates during Phase 14 unless an explicit Rule 1 Escalation is approved in writing first. (Adding `"crates/codeguardian-tui"` to `rust/Cargo.toml` `workspace.members` is an approved manifest registration.)
4. **Rule 2 — Block Grouping (4–5 Files):** Build Phase 14 in its 7 defined blocks (`B-064` through `B-070`, 5 files each = 35 files).
5. **Rule 3 & Rule 4 — Phase-Boundary Verification:** Verify Phase 14 via Isolation tests (`tests/unit/cli/`, `tests/integration/test_ui_daemon.py`, `cargo test -p codeguardian-tui`, `npm --prefix vscode run compile`), Chain tests (full `pytest` + `cargo test --workspace`), and Cross-Phase Integration (`0` through `14`) before committing.
6. **Full-File Discipline & Circular-Import Guard:** Always write complete files (never partial diffs/stubs). Before editing any existing file, inspect its full current content. Keep `run_queries` lazily loaded via `__getattr__` in `python/codeguardian/core/storage/__init__.py` to prevent the `plugins -> storage -> orchestrator -> agents -> plugins` import cycle.
7. **Git & Pre-Commit Behavior:** `.gitattributes` enforces LF line endings (`* text=auto eol=lf`). Pre-commit hooks (`end-of-file-fixer`, `mixed-line-ending`, `ruff`, `ruff-format`) run on commit; if the first commit attempt auto-formats files, re-stage and run `git commit` a second time.

---

## 3. Complete Inventory of Work Done So Far (Phases 0–13 + Block 13.5)

| Phase | Blocks | Status | Key Deliverables |
|---|---|---|---|
| **Phase 0** | `B-001`–`B-003` (`B-004`–`B-009` deferred) | Partial (15 done, 30 deferred) | `pyproject.toml`, `Cargo.toml`, `rust-toolchain.toml`, `rustfmt.toml`, `clippy.toml`, `justfile`, `.pre-commit-config.yaml`, `mkdocs.yml` (CI/container/example stubs deferred to end of build) |
| **Phase 1** | `B-010`–`B-013` | Complete (19 files) | Package version, `ErrorCode` & `CodeGuardianError`, retry & redaction walkers, `Config` schema & OS keychain secrets |
| **Phase 2** | `B-014`–`B-016` | Complete (14 files) | 14 JSON Schemas (`cpg`, `recon`, `blast-radius`, `verification`, `consent`, `checkpoint`, `audit-entry`, `plugin-manifest`, `skill`, `run-summary`, etc.) |
| **Phase 3** | `B-017`–`B-019` | Complete (12 files) | `SQLiteStore` (WAL + `sqlite-vec`), `FilesystemStore`, `GraphStore`, `Cache`, `MigrationRunner`, `cleanup`, `SkillStore`, `001_initial.sql` |
| **Phase 4** | `B-020`–`B-022` | Complete (14 files) | 12 `Protocol` definitions in `python/codeguardian/interfaces/` + `core/bridges/protocol.py` |
| **Phase 5** | `B-023`–`B-025` | Complete (11 files) | `pyo3_bridge.py`, `jsonrpc_bridge.py`, `rust/crates/codeguardian-rpc/`, bridge integration tests |
| **Phase 6** | `B-026`–`B-030` | Complete (14 files) | `rust/crates/codeguardian-kernel/` (Tree-sitter, AST, symbols, call graph, CFG, PDG, CPG, incremental, query) + PyO3 kernel bindings |
| **Phase 7** | `B-031`–`B-037` | Complete (31 files) | `codeguardian-blast`, `codeguardian-sandbox`, `codeguardian-audit`, `codeguardian-policy`, PyO3 bindings, Rust test suites |
| **Phase 8** | `B-038`–`B-041` | Complete (20 files) | Repository providers (local/GitHub/GitLab), `ApplyProvider`, model providers + `FallbackModelProvider`, Bubblewrap/Docker backends, contract tests |
| **Phase 9** | `B-042`–`B-049` | Complete (36 files) | Plugin schema v1.2, runtime `.so` grammar loader (`libloading`), audit-hook permissions, fault barrier, 8 bundled languages, `ast_grep` & `code_analysis` tools, SARIF reporter |
| **Phase 10** | `B-050` | Complete (7 files) | Versioned v1.0.0 prompts for `analyst`, `tester`, `writer`, 3 verifiers, and `skill_curator` |
| **Phase 11** | `B-051`–`B-053` | Complete (10 files) | Deterministic `recon` & `blast` agents, LLM agents (`analyst`, `tester`, `writer`, verifiers, `skill_curator`), agent & blast E2E tests |
| **Phase 12 v2** | `B-054`–`B-059` | Complete (29 files) | 6-layer procedural memory: `SkillGraph`, reverse PPR, budget hydrator, cross-encoder reranker, negative-knowledge tier, security scanner, `SkillGovernor`, `ProvenancePin`, `Evolver`, migrations `005` & `006` |
| **Phase 13** | `B-060`–`B-063`+ | Complete (49 files) | `PhaseGraph`, `LEGACY_GRAPH`, `SlotResolver`, `EvidenceBus`, `phase_gates`, `consent`, `checkpointing`, `LangGraphOrchestrator`, `deterministic_gate`, `verifier_stack`, `context_engine`, `sandbox_adapter`, `capability_attenuation`, `core/telemetry/`, migration `007` |
| **Block 13.5** | State & Control Hardening | Complete & Verified | `suggested_action` + `recoverable` on `CodeGuardianError`; migration `008_run_query_and_control_plane.sql`; `SQLiteStore` control-plane helpers; `RunQueryService` (autocommit + `BEGIN IMMEDIATE` parity & idempotency); lazy `storage/__init__.py` exports; `RunProjection`, `ActivityEvent`, `CostLedger`, `PendingInterrupt`, `InterruptManager`, hierarchical `CancellationToken` + `ScopedCancellationRegistry` + snapshot rollback, `TargetedRetryConfig` + `prepare_slot_retry` |

### Recent Verification Milestones

- **Block 13.5 Storage & Control-Plane Fixes:**
  - Configured `RunQueryService` with `isolation_level=None` (autocommit) and explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` transactions in `persist_projection`, ensuring cross-connection historical `RunProjection` parity and reconnect `IdempotencyRecord` replay.
  - Restored `ScopedCancellationRegistry` in `cancellation.py` and `TargetedRetryConfig` / `build_targeted_retry_context` in `checkpointing.py`.
  - Converted `python/codeguardian/core/storage/__init__.py` to PEP 562 lazy loading (`__getattr__`) for `run_queries` symbols to resolve collection-time circular imports.
  - Updated `TestDiffPathRejection` in `tests/unit/core/test_verification_stack.py` to expect `CodeGuardianError` (`ErrorCode.SYS_INVARIANT_VIOLATED`).
- **Full Suite Run (`2026-11-24`):**
  - `PYTHONPATH=python pytest` $\rightarrow$ **`1909 passed, 14 skipped, 7 xfailed, 5 xpassed`** (`0` failures).

---

## 4. What Is Next: Phase 14 — Decoupled UIs, Headless Daemon & Animated Swarm TUI

The full Phase 14 architectural specification is settled in `docs/summaries/Phase_14.md`. Phase 14 builds **35 files across 7 blocks (`B-064`–`B-070`)** on branch `phase-14-cli` without altering the Phase 13 engine:

### Three-Surface Architecture

1. **Headless Python Daemon & CLI (`python/codeguardian/cli/` — Blocks `B-064`, `B-069`, `B-070`)**
   - Single-writer `asyncio` WebSocket JSON-RPC 2.0 server (`daemon.py`, `rpc.py`) bound to `ws://127.0.0.1:<port>/rpc` with `~/.codeguardian/daemon.json` lockfile (`0600`) and bearer token authentication (closes `G-1` SQLite multi-process write contention).
   - Implements all 19 RPC methods (`daemon.ping`, `daemon.shutdown`, `run.start`, `run.projection`, `run.list`, `run.subscribe`, `run.unsubscribe`, `run.pause`, `run.resume`, `run.cancel_slot`, `run.cancel_group`, `run.retry_checkpoint`, `interrupt.resolve`, `skill.list`, `skill.show`, `skill.promote`, `skill.retire`, `skill.rejected`, `skill.graph`) and server-push notifications (`event.projection`, `event.activity`, `event.interrupt`).
   - Enforces `idempotency_key` deduplication via `RunQueryService.execute_idempotent` on every state-mutating RPC.
   - `codeguardian` CLI entrypoint (`main.py`) supporting `tui` (default), `daemon`, `run`, `resume`, `pause`, `state`, and `skill` subcommands; animated `Rich` `Live` swarm tree in interactive terminals (`output/human.py`), canonical `--json` (`output/json.py`), and SARIF 2.1.0 (`output/sarif.py`).
   - Implements deterministic CLI exit codes `0`–`10` (`G-13`) and surfaces `MODEL_CONTEXT_EXCEEDED` / HTTP `413` as an explicit user-facing refusal (`exit 4`) with `suggested_action` rather than a silent skip (`G-33`).

2. **60fps Rust Swarm TUI (`rust/crates/codeguardian-tui/` — Blocks `B-065`, `B-066`)**
   - Built with `ratatui = "0.30.2"`, `tachyonfx = "0.25.2"`, `crossterm`, `tui-tree-widget`, `throbber-widgets-tui`, `tui-scrollview`, `tui-textarea`, `syntect`, and `tokio-tungstenite`.
   - **Claude Code-Style Agent Swarm UX:** Groups slots dynamically into `NEEDS INPUT`, `WORKING` (nesting parallel slots under shared phase-group connectors with animated Braille spinners, elapsed timers, and live `ActivityEvent` subtitles), and `COMPLETED`, paired with a 3-tab right-hand inspector (`[1] Stream`, `[2] Diff`, `[3] Blast Radius`), a `Budget & Integrity` card (`CostProjection` + `audit_head`), and an inline modal overlay for `PendingInterrupt` approvals and clarifications.
   - **Visual Palette & `tachyonfx` Shaders:** Pitch-black (`#000000`) canvas, crisp white (`#FFFFFF`) text, pastel purple (`#C4B5FD`) active swarm focus, pastel blue (`#93C5FD`) progress/group accents (no neon), with 7 shader transitions (`boot_coalesce`, `swarm_fanout_sweep`, `tab_transition`, `modal_focus_dim`, `slot_rollback_sweep`, `retry_spark`, `audit_chain_seal`) and `--no-animations` / `CI=true` bypass.

3. **VS Code Extension (`vscode/` — Blocks `B-067`, `B-068`)**
   - TypeScript extension (`extension.ts`, `rpc_client.ts`, `state.ts`) connecting to the daemon WebSocket endpoint with cursor-based reconnect replay (`last_seq`, `since_event_id`) and rendering `RunPanel.ts`, `BlastRadiusPanel.ts`, `DiffPanel.ts`, and `StatusBar.ts` using matching `#000000` / `#FFFFFF` / `#C4B5FD` / `#93C5FD` tokens (`media/style.css`).

### Phase 14 Execution Checklist

1. **Branch & Design Record:**
   ```bash
   git checkout -b phase-14-cli
   ```
   Ensure `docs/summaries/Phase_14.md` is written and saved in the repository.
2. **Write Blocks `B-064` through `B-070` in Order:**
   - **B-064:** `python/codeguardian/cli/{__init__,main,daemon,rpc}.py`, `python/codeguardian/cli/commands/__init__.py`
   - **B-065:** `rust/Cargo.toml` (add `"crates/codeguardian-tui"`), `rust/crates/codeguardian-tui/{Cargo.toml,src/main.rs,src/app.rs,src/rpc_client.rs,src/events.rs}`
   - **B-066:** `rust/crates/codeguardian-tui/src/ui/{mod.rs,layout.rs,widgets.rs,animations.rs,theme.rs}`
   - **B-067:** `vscode/{package.json,tsconfig.json,src/extension.ts,src/rpc_client.ts,src/state.ts}`
   - **B-068:** `vscode/src/panels/{RunPanel.ts,BlastRadiusPanel.ts,DiffPanel.ts,StatusBar.ts}`, `vscode/media/style.css`
   - **B-069:** `python/codeguardian/cli/output/{__init__,human,json,sarif}.py`, `python/codeguardian/cli/commands/run.py`
   - **B-070:** `python/codeguardian/cli/commands/skill.py`, `tests/unit/cli/{__init__,test_daemon,test_output}.py`, `tests/integration/test_ui_daemon.py`
3. **Run Phase 14 Boundary Tests:**
   - **Isolation:**
     ```bash
     PYTHONPATH=python pytest tests/unit/cli/ tests/integration/test_ui_daemon.py -v
     cargo test --manifest-path rust/Cargo.toml -p codeguardian-tui
     npm --prefix vscode run compile
     ```
   - **Chain:**
     ```bash
     PYTHONPATH=python pytest tests/ -q
     cargo test --manifest-path rust/Cargo.toml --workspace
     ```
   - **Lint & Format:**
     ```bash
     ruff check python/codeguardian/cli tests/unit/cli tests/integration/test_ui_daemon.py
     ruff format --check python/codeguardian/cli tests/unit/cli tests/integration/test_ui_daemon.py
     ```
4. **Update `BUILD_STATE.md` & Commit:** Record Phase 14 test counts and closed gaps (`G-1`, `G-13`, `G-32`, `G-33`), then commit cleanly on `phase-14-cli`.

---

## 5. Remaining Roadmap After Phase 14

- **Phase 15 — MCP and Reporters (`B-071`–`B-075`, 17 files):** Dynamic MCP client (`stdio` & streamable HTTP), MCP server & tool definitions (`core/mcp/`), standalone diff, PR/MR description, blast summary, run summary, JSON, SARIF, and Markdown reporters (`core/reporting/`), plus MCP and reporter contract/integration tests.
- **Phase 16 — Full Assembly (`B-076`–`B-078`, 18 files + deferred Phase 0 `B-004`–`B-009`):** `python/codeguardian/__main__.py`, build/release/benchmark/migrate/schema-validation scripts, cumulative cross-phase script `scripts/integration_phase.py`, full pipeline E2E fixtures and tests, and final CI/container/documentation assembly.
