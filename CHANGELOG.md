# Changelog

All notable changes to the CodeGuardian project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Planned

- Apply-path exercise: `--apply` under real runs, rollback, consent records.
- Cross-file blast for non-Python languages (BUILD_STATE.md G-16 narrowed by 1.4.0 but not closed).
- Cross-file blast with import aliasing and `__init__.py` re-exports.
- LSP semantic layer (BUILD_STATE.md G-34).
- Local model provider declared in `registry.json`.
- Live unpriced-cost render (requires a non-pricing provider in the registry).

---

## [1.4.0] - 2026-12-11

The audit release. On 2026-12-08 the v1.3.0 pipeline was declared complete with 2,060 tests passing, the CLI gate green at 13/13, the integration sweep green at 17/17, and a hash-sealed audit chain on every run. On 2026-12-09 an audit was conducted not against the test suite but against the artifacts each run had actually produced. The audit found six defects the test suite had missed, plus a seventh discovered during the audit itself. All seven are fixed in this release.

The pipeline's central guarantee (deterministic evidence overrides model judgment) is now exercised end-to-end on real data: the correctness verifier's pre-scan veto fires when `mypy` fails, and the same pipeline that used to certify a type-incorrect candidate now refuses it. See `docs/the-audit/` for the post-mortem of each defect, and `docs/decisions/` for the architectural decisions that follow.

### Added

- **Static type gate in `sandbox_verify`.** New helpers `_run_mypy`, `_mypy_verdict`, and `_MypyOutcome` in `cli/wiring.py`. Runs mypy against the original file (baseline), then against the spliced candidate. A regression becomes a `FAIL: mypy:` prefix, which the correctness verifier's existing pre-scan reads and turns into a veto automatically. Zero changes to `correctness_verifier.py`; the veto path was already wired.
- **`ProjectTestSuiteAgent`.** The eleventh pipeline slot now runs the repository's own test suite against the unmodified clone. Deterministic, gated on `python3 -m pytest` support. Registered with `{"deterministic", "test-suite-runner"}` capability tags and a matching exit gate.
- **`project_test_suite_exit` gate** in `phase_gates.py`. Rejects a missing result (wiring bug); accepts a passing or failing suite as honest outcomes.
- **`runner_argv` field on `TesterInput`.** When set, `_run_tests_in_sandbox` uses it verbatim instead of the legacy `run_tests_runner` string. Backward compatible: the default `None` preserves existing behavior.
- **`_ensure_sandbox` helper on `SlotInputFactory`.** Opens the sandbox once per run and stores the handle in `_RunState`. Reused by `_tester`, `_writer`, and `_project_test_suite`.
- **Writer prompt v1.2.0 and v1.3.0.** New section "Type annotations: comparison and arithmetic parameters." Requires the model to infer concrete types from the characterization test's literal arguments and forbids `object` on any parameter the body compares or arithmetically combines. If no observable value reaches a parameter, the prompt instructs the model to use `Any`, not `object`.
- **Cross-file blast regression test** (`test_cross_file_callers_detected`). Proves the kernel resolves callers across file boundaries when the callee's family is unique in the symbol table.
- **`TestRunnerArgv` class** in `test_agent_tester.py`. Two tests, one for the `runner_argv` override and one for the legacy fallback.
- **6 new prompt tests** in `test_prompt_writer.py` covering v1.2.0 and v1.3.0 rendering, guidance presence, and retry-feedback preservation.
- **`test_agent_project_test_suite.py`.** 10 tests across refusal paths, outcome classification, runner forwarding, and passed-count parsing.

### Changed
- **Python language plugin `blast_scope`: `"same-file"` → `"cross-file"`.** The kernel already resolved cross-file callers; the metadata was wrong. The false claim in `plugin.py` and its manifest dict was the source of the "G-16" limitation described in the pre-audit documentation.
- **`skill_curator` model options.** Default `ModelOptions()` (4,096 `max_tokens`) replaced with module-level `_MODEL_OPTIONS = ModelOptions(max_tokens=16384)`. Reasoning models no longer exhaust the budget on internal thinking before emitting JSON.
- **`tester` slot now opens the sandbox before the tester agent runs.** Best-effort: a failure to open the sandbox does not fail the slot. Previously the sandbox did not exist until `_writer`, so the tester's in-sandbox self-check was inert.
- **`writer` candidate verification uses `python3 -m pytest`** instead of `python3 run_pytest.py`. The `run_pytest.py` script lives in the gitignored `sandtest/` directory and was never cloned into the sandbox, so every candidate was ranked as failing its own verification.
- **`writer.py` prompt version selector:** `"1.1.0" if is_retry else "1.0.0"` → `"1.3.0" if is_retry else "1.2.0"`. `prompt_version` class attribute updated from `"1.0.0"` to `"1.2.0"`.
- **`pyproject.toml` version: `"1.0.0"` → `"1.4.0"`.** Reconciles the mismatch where package metadata claimed 1.0.0 while the CHANGELOG had already reached 1.3.0.
- **Repository documentation reorganized.** New `docs/` tree with narrative sections (Getting Started, Concepts, Architecture, The Audit, Decisions, Contributing) plus a `Technical Reference` section that preserves the original `00-*.md` through `17-*.md` files verbatim. 12 SVG diagrams added under `docs/assets/`. The `mkdocs.yml` nav reflects the new tree; `validation.nav.omitted_files: info` silences the strict-build warning for `docs/summaries/`, which is authoring material rather than published content.

### Fixed
- **The `sandbox_verify` slot now runs mypy before any verifier sees the diff.** Type-incorrect candidates (e.g., `object` annotations on comparison parameters) were certified as `pass` because only `pytest` ran. The mypy gate catches them deterministically. (Audit defect 4.1.)
- **The skill curator no longer crashes on empty model responses.** A reasoning model that exhausted its 4,096-token budget on thinking returned an empty string, which `json.loads` surfaced as `invalid JSON: Expecting value: line 1 column 1`. The slot now has headroom and returns an honest `empty model response (finish_reason=...)` refusal if the budget is still exhausted. (Audit defect 4.2.)
- **The tester's in-sandbox self-check is live.** It returned `(True, None)` when `sandbox_executor` was `None`. The tester now opens the sandbox and forces a model retry when the test fails, so a bad characterization test can no longer reach the writer unmodified. (Audit defect 4.3.)
- **The cross-file blast report is honest.** `test_calc.py` was untracked, so `git clone` excluded it from the sandbox and the blast engine correctly reported zero callers. The test fixture is now committed, and the metadata flag matches the kernel's actual capability. (Audit defect 4.4.)
- **The `project_test_suite` slot runs.** It was declared in `LEGACY_GRAPH` with `required=False` and no registered agent, so `_choose_next` silently skipped it on every run. The agent, the builder, the gate, and the registration all landed in this release. (Audit defect 4.5.)
- **The writer infers concrete types from the characterization test.** It emitted `object` on every parameter regardless of body operations. The v1.2.0 / v1.3.0 prompts require inference from the test's literal arguments. Simple cases now emit `int` / `str` / etc. and pass mypy. Polymorphic comparison targets (like `clamp`) produce unions that mypy correctly rejects; the pipeline correctly refuses those rather than certifying them. (Audit defect 4.6.)
- **Writer candidate verification uses an existing test runner.** `_verify_candidate` invoked `run_pytest.py`, which lives in `sandtest/` and was never cloned. Every candidate reported `tests_pass=False` regardless of quality. Not part of the original six; found during the audit. (Audit defect T13.)

### Test boundary

```
before (v1.3.0 / Phase 16): 2060 passed, 14 skipped, 8 xfailed, 5 xpassed
after  (v1.4.0 / post-audit): 2081 passed, 14 skipped, 8 xfailed, 5 xpassed
delta:                       +21 passed, +0 skipped, +0 xfailed, +0 xpassed
```

Every added test is unconditional. No existing passing test regressed. The skipped, xfailed, and xpassed counts are unchanged from Phase 16, so no known-gap test was silently fixed or silently broken.

### Limitations of this release

The audit itself documents what it could not prove. Stated plainly here:

- `project_test_suite` runs against the unmodified clone. It does not run against the spliced candidate; that variant is a future phase (Option 2 in the audit).
- The tester's in-sandbox self-check opens the sandbox best-effort. If the sandbox cannot be created, the tester proceeds without it and the slot reports a warning rather than a failure. The safety net for that specific failure mode is `sandbox_verify`, which still runs the characterization test against the spliced candidate.
- The mypy gate is `--ignore-missing-imports --follow-imports=silent`. It catches type errors in the target file but not in imported modules. Cross-file static checking is a future phase.
- Cross-file blast resolution remains incomplete for import aliasing, `from x import y as z`, relative imports, and `__init__.py` re-exports. Python's straight-line `import x` and `from x import y` resolve correctly. Other languages declare `blast_scope: "same-file"` until they have equivalent tests.

---

## [1.3.0] - 2026-11-08
### Added
- **Phase 13: Orchestrator (Harness Engine)**
  - A deterministic, graph-walking orchestration engine (`loop.py`) that resolves typed slots against a heterogeneous agent registry.
  - `PhaseGraph` data model to define execution modes (starting with `LEGACY_GRAPH`).
  - A three-layer verification stack (`deterministic_gate` -> `deterministic pre-scan` -> `LLM verifier loop`) with K-scaled retries based on blast radius.
  - A two-tier evidence bus (`EvidenceBus`) separating synchronous hot-tier events from asynchronous cold-tier telemetry.
  - Capability attenuation at dispatch (`capability_attenuation.py`), enforcing the intersection of parent, agent, and skill permissions.
  - `ContextEngine` for bounded run-tree context compilation and 60/85 budget threshold enforcement.
  - New telemetry package (`core/telemetry/`) with `MetricsCollector`, `TraceContext`, and `LangSmithAdapter`.
  - Migration `007_agent_registry.sql`: Creates `registered_agents`, adds a foreign key to `agent_calls`, and adds `checkpoints.heartbeat_at`.

### Changed
- The deep test (`sandtest/deep_test.py`) now drives the `LangGraphOrchestrator` rather than calling agents directly. Test-scoped agents (`_sandbox_verify.py`, `_verifier_agents.py`) fill slots not yet owned by production code.
- `fallback_router.py` extended with `BudgetEnvelope`, `blast_band_override`, and `escalation_signals` (Rule 1 escalation).
- `sqlite_store.py` connection opened with `check_same_thread=False` to support orchestrator's worker-thread dispatch (Rule 1 escalation).

### Fixed
- Latent `isinstance` bug in `deterministic_gate.py` against a non-runtime-checkable Protocol (Rule 1 escalation).
- `phase_gates.py` verifier entry now correctly checks for `sandbox_verify` output, and skill curator exit accepts a refusal as a valid outcome.
- Analyst, Writer, and Tester agents now correctly surface function-body failures to decision logs and handle rate limits/context overflows as graceful refusals.

---

## [1.2.0] - 2026-11-06
### Added
- **Phase 12 v2: Skills Module (Lifecycle-Managed Procedural Memory)**
  - Typed skill graph (`skill_graph_nodes`, `skill_graph_edges`) derived deterministically from Markdown frontmatter.
  - Staged retrieval pipeline (`retrieval.py`) featuring hybrid seed, reverse-weighted PPR, cross-encoder reranking, and budget-aware hydration.
  - Separate negative-knowledge tier (`negative.py`) with explicit adopt/reject protocols.
  - Governance gate (`governor.py`) with a `draft -> trial -> active -> stable -> retired` lifecycle state machine, dedupe, and fitness-driven retirement.
  - Security layer (`security.py`) treating skills as untrusted supply-chain input, with an admission scanner and permission manifest enforcement.
  - Migrations `005_skill_graph.sql` and `006_skill_states.sql`.

### Changed
- `schemas/skill.json` upgraded to v1.1 (additive optional fields, expanded state enum).
- `SkillStore` fixed to use UPDATE-when-exists instead of DELETE-then-INSERT to prevent foreign key violations (Rule 1 escalation).

---

## [1.1.0] - 2026-11-02
### Added
- **Phase 11 v1.1: Agents**
  - Nine typed agents (Recon, Blast, Analyst, Tester, Writer, Correctness/Security/Contract Verifiers, Skill Curator).
  - Bounded verifier repair loop primitive (`VerifierLoop`).
  - `ContextBudget` for model window tracking.
  - Routing primitives (`CapabilityProfile`, `BudgetEnvelope`, `TierRubric`, `ObjectiveEscalation`, `ModelGateway`).
  - Migrations `002` through `004` adding the `agent_calls` table and evidence columns (`tool_chain`, `decision_log`, `model_reasoning`, `evidence_receipt`).
- **Phase 10: Prompts**
  - Strict template renderer with injection defense, version-aware loader, and per-role output schemas.
  - Golden-case evaluation harness.

### Changed
- Deep test successfully completes end-to-end refactoring loop against `psf/requests`.

---

## [1.0.0] - 2026-10-19
### Added
- **Phase 0-9: Core Architecture**
  - **Phase 1 (Foundation):** Error taxonomy, retry engine, configuration system.
  - **Phase 2 (Schemas):** JSON Schema definitions for all boundary artifacts.
  - **Phase 3 (Storage):** WAL-mode SQLite, binary CPG store, Markdown-based skill store, LRU cache.
  - **Phase 4 (Interfaces):** 12 Protocols defining component boundaries.
  - **Phase 5 (Bridges):** PyO3 and JSON-RPC bridges for Python-Rust communication.
  - **Phase 6 (Kernel):** Tree-sitter parsing, AST, CFG, PDG, CPG merge, and query interface.
  - **Phase 7 (Engines):** Blast radius computation, Bubblewrap/Docker sandboxing, hash-chained audit log, policy engine, `rpcd` daemon.
  - **Phase 8 (Providers):** Git providers (Local, GitHub, GitLab), ApplyProvider (consent-gated), Model providers (Anthropic, OpenAI, DeepSeek, OpenAI-compatible), and Python sandbox backends.
  - **Phase 9 (Plugins):** Runtime grammar loading (`tree-sitter` loader), unified plugin discovery, fault barrier with timeouts, and `sys.addaudithook` permission enforcement.
- **Multi-language extension:** Kernel expanded to 8 languages (Python, TypeScript, JavaScript, Java, Go, Rust, C, C++).

---

## [0.1.0] - 2026-10-08
### Added
- Initial repository scaffold.
- Root build configuration (`pyproject.toml`, `Cargo.toml`).
- Project hygiene and documentation configuration.
```
