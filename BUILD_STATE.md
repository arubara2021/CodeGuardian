# CodeGuardian — Build State

**Snapshot date:** 2026-12-08
**Last phase completed:** Phase 16 - Full Assembly
**Next phase to start:** None. The build is complete. G-35 is the open gate.
**Phase 0 remaining work:** Complete. B-079 landed all 25 files.

---

## Environment

| Item | Value |
|---|---|
| Development shell | WSL2 Ubuntu 24.04 |
| Project path | `/mnt/c/Users/arun0/Videos/CodeGuardian` |
| Python | 3.12.3 (system) |
| Virtual environment | `.venv` at repo root |
| Activate command | `source .venv/bin/activate` |
| Test command | `PYTHONPATH=python python3 -m pytest tests/ -q` |
| Build command | `cargo build --workspace --release` |
| Extension install | `cp "$CARGO_TARGET_DIR/release/libcodeguardian_native.so" python/codeguardian/_native.so` |
| Rust toolchain | 1.99.0 (stable) |
| Cargo target dir | `$HOME/.cache/codeguardian-target` |
| Maturin | 1.15.0 installed but not used (see environment notes) |
| GROQ_API_KEY | Set in shell before deep test runs |

### Environment notes

- **Maturin does not work with this workspace.** The `pyproject.toml` `[tool.maturin]` section originally had `features = ["extension-module"]`, which fails because the feature is enabled on the `pyo3` dependency rather than as a crate feature. The `features` line has been removed. The build path is `cargo build --workspace --release` followed by a manual `cp`. This is a known deviation. Do not re-add `features = ["extension-module"]` to `pyproject.toml`.
- **Line endings are normalized.** `.gitattributes` with `* text=auto eol=lf` is committed. WSL2 writing to a Windows filesystem caused mixed line endings that broke pre-commit for eight consecutive commit attempts during the multi-language phase. The permanent fix is in place.
- **Pre-commit is installed and active.** Every commit runs the hooks. `end-of-file-fixer`, `mixed-line-ending`, `ruff`, `ruff-format` will modify files on the first commit attempt if they find issues. Second attempt passes. This is normal pre-commit behavior, not a bug.
- **`.so` size is approximately 8.8 MB** after the multi-language work. The increase is the linked grammar object files.
- **`rust/crates/codeguardian-rpc/Cargo.toml` was accidentally overwritten** during the multi-language commit attempts and restored. Do not confuse it with root workspace content.
- **Shell discipline.** Every Python, pytest, ruff, and git command in this project runs in WSL. The PowerShell window shares the same physical directory but does not know WSL tooling; pasting bash commands there creates empty files and drops tokens into the working tree. During Phase 13 the working tree accumulated twenty-two zero-byte files from a stray PowerShell paste; they were removed. Close the PowerShell window during build work.

---

## Completed phases

### Phase 0 — Repository Scaffold (partial)

| Block | Status | Files |
|---|---|---|
| B-001 Root Build Configuration | done | pyproject.toml, Cargo.toml, Cargo.lock, rust-toolchain.toml, rustfmt.toml |
| B-002 Root Project Hygiene | done | clippy.toml, justfile, .gitignore, .codeguardianignore, .dockerignore |
| B-003 Root Editor and Documentation | done | .editorconfig, .env.example, .python-version, .pre-commit-config.yaml, mkdocs.yml |
| B-004 through B-009 | deferred to end | 30 files, no runtime impact |

### Phases 1 through 12 — complete

See `docs/summaries/phases-0-to-8.md` (through Phase 8), `docs/summaries/phase-9-design.md` (Phase 9), `docs/summaries/phase-10.md` (Phase 10), `docs/summaries/Phase_11.md` (Phase 11), and `docs/summaries/Phase_12.md` (Phase 12 v2) for the detailed build history of every phase through Phase 12.

Test state at the Phase 12 v2 boundary: **1547 passed, 14 skipped, 7 xfailed, 5 xpassed** (Python pytest).

### Phase 13 — Orchestrator (complete)

**Scope.** Phase 13 delivers the harness engine: a deterministic graph walker that resolves typed slots against an agent registry, consumes a two-tier evidence bus, runs a three-layer verification stack with a blast-band-scaled verifier loop, compiles bounded context from a run tree, enforces a cheap-first routing layer with blast-aware escalation, populates the four evidence columns, and enforces delegation capability attenuation.

**Files delivered (49 across 10 blocks):**

- **18 orchestrator source modules** in `python/codeguardian/core/orchestrator/`: `phase_graph.py`, `phase_graphs/{__init__,legacy}.py`, `registry.py`, `evidence.py`, `phase_gates.py`, `consent.py`, `checkpointing.py`, `checkpoint_supervisor.py`, `verification_prompt.py`, `loop.py`, `langgraph_orchestrator.py`, `deterministic_gate.py`, `verifier_stack.py`, `context_engine.py`, `sandbox_adapter.py`, `capability_attenuation.py`, `__init__.py`
- **4 telemetry source modules** in `python/codeguardian/core/telemetry/`: `__init__.py`, `metrics.py`, `tracing.py`, `langsmith.py`
- **1 migration**: `007_agent_registry.sql`
- **8 test files** in `tests/unit/core/`: `test_phase_graph.py`, `test_orchestrator_core.py`, `test_verification_stack.py`, `test_context_and_routing.py`, `test_evidence_columns.py`, `test_sandbox_adapter.py`, `test_phase_gates.py`, `test_orchestrator_e2e.py`
- **2 test-scoped adapters** in `sandtest/deep/`: `_sandbox_verify.py`, `_verifier_agents.py`
- **1 deep-test rewire**: `sandtest/deep/_pipeline.py` (full rewrite, orchestrator-driven)
- **3 doc updates**: `docs/public-api.md`, `docs/05-data-model.md`, `BUILD_STATE.md`
- **1 roadmap**: `docs/summaries/Phase_13_walls_and_handoff.md`

**Architectural delivery.**

| Layer | Component | Status |
|---|---|---|
| Data model | `PhaseGraph`, `PhaseSlot`, `LEGACY_GRAPH` | Complete, validated |
| Dispatch | `AgentRegistry`, `AgentSpec`, `SlotResolver` | Complete, tag and schema checks |
| Walk | `loop.run_loop` | Complete, deterministic |
| Protocol | `LangGraphOrchestrator` | Complete, `Orchestrator` Protocol satisfied |
| Evidence | `EvidenceBus`, hot-tier events, cold-tier writes | Complete, two-tier split preserved |
| Gates | `phase_gates`, `consent` | Complete, entry and exit per slot |
| Checkpoints | `checkpointing`, `checkpoint_supervisor` | Complete, resume tested |
| Verification | `deterministic_gate`, `verifier_stack` | Complete, K-scaled by band |
| Context | `context_engine` | Complete, 60/85 thresholds |
| Sandbox | `sandbox_adapter` | Complete, backend-agnostic |
| Attenuation | `capability_attenuation` | Complete, parent ∩ agent ∩ skill |
| Telemetry | `MetricsCollector`, `TraceContext`, `LangSmithAdapter` | Complete, no-op fallbacks |
| Migration | `007_agent_registry` | Complete, seeded by the loop |
| Routing | `FallbackModelProvider` | Extended, budget and blast-aware |

**Test state at the Phase 13 boundary:** **1771 passed, 14 skipped, 7 xfailed, 5 xpassed** (Python pytest). Delta from Phase 12 v2's 1547 is +224: the eight new Phase 13 test files plus the Block 1 analyst and writer tests.

**Deep test results.**

`httpx` at 65 passed, 0 failed, 2 xfailed. The three pipelines walked all ten phases on all three bands. Fault injection ran and was correctly skipped for a target whose return value was not in the mutable-type set. The block-band approval contract fired. Checkpoints resumed. The verifier retry fired. The audit chain verified. Telemetry recorded 9/9 roles with provenance hashes.

`scrapy` at 57 passed, 1 failed, 2 skipped, 1 warning, 2 xfailed. The failure is a fault-injection test-assertion detail (`test failed but no test_value_* in FAILED lines`); the smoke test caught the injected drift, the check did not accept the smoke-only catch. The two skips are honest environment limits: the block-band target exceeded `qwen3.8-27b`'s context window, and the block-band approval assertion consequently could not fire. The warning is scrapy's own Twisted/Zope incompatibility, not a pipeline problem. Twenty of twenty pipeline phases passed on the proceed and review bands.

**Rule 1 escalations in Phase 13 (eight, all approved):**

| File | Nature |
|---|---|
| `core/agents/analyst.py` | §2.1 warn on unparseable body; §2.3 record function-body not-found in decision_log; 413 becomes a refusal |
| `core/agents/writer.py` | §2.2 reject candidates when original source does not parse; §2.3 record function-body not-found |
| `core/agents/tester.py` | §2.3 record function-body not-found; rate-limit and unavailability become refusals |
| `core/providers/fallback_router.py` | Additive: `BudgetEnvelope`, `blast_band_override`, `escalation_signals`, tier-mapping helper |
| `core/orchestrator/deterministic_gate.py` | Replace non-runtime-checkable `isinstance` against `WritableSandboxExecutor` with `hasattr` (latent bug) |
| `core/orchestrator/phase_gates.py` | `verifier_entry` checks `sandbox_verify` result, not a `diff` slot that never runs; `skill_curator_exit` accepts refusal as a legitimate outcome |
| `core/orchestrator/phase_graphs/legacy.py` | Distinguishing capability tag per verifier slot so each resolves to its own agent |
| `core/orchestrator/loop.py` | `_seed_registered_agents` from the resolved graph; keeps the seed out of SQL |
| `core/storage/sqlite_store.py` | `check_same_thread=False` on the connection to support the worker-thread dispatch |

**Phase 13 residuals recorded:**

- The deep test's `sandbox_verify` and verifier slots are filled by test-scoped adapters in `sandtest/deep/`, not by production agents. A future phase that promotes them to `core/orchestrator/` swaps the registration and retires the two test files.
- `_SharedVerifierRunner` runs the verifier stack with `k_override=1`. The K-round retry path is exercised by the unit test `test_verifier_retry`, not by the deep test.
- The `project_test_suite` slot remains unregistered; the loop skips it because it is optional.
- The scrapy fault-injection assertion (`test failed but no test_value_* in FAILED lines`) needs the widened `as_check` predicate that accepts `test_smoke_*` as evidence of drift detection. The unit test for the module does not exercise this path; the deep test does.

**What Phase 13 explicitly does NOT deliver:** CLI (Phase 14), MCP server and reporters (Phase 15), the LSP semantic layer, multi-language pipeline, step-level routing, benchmark numbers. All are recorded in `docs/summaries/Phase_13_walls_and_handoff.md`.

---

## Phase 14 - CLI, Daemon, and TUI (complete)

**Snapshot:** 2026-12-05. Branch `phase-14-cli`.

**Architectural deviation from BUILD_ORDER section 19.** The plan specified a
Python CLI package (`cli/commands/`, `cli/output/`, `cli/views/`). What shipped
is a native Rust CLI (`cg` / `codeguardian`) plus the headless Python daemon and
the Rust Ratatui TUI. The Python side kept `cli/daemon.py`, `cli/rpc.py`, and
`cli/wiring.py`; the command surface, output modes, and inline renderer live in
`rust/crates/codeguardian-cli/`. The VS Code extension (B-067, B-068) was
dropped from Phase 14 by user decision.

**Fix sequence.** Phase 14 opened with a baseline commit, then ran a verified
fix sequence. Every step closed on raw test output before the next began.

| Step | Defect closed |
|---|---|
| 1-5 | editable install, ruff gate, native artifact, daemon wiring baseline |
| 6 | `cg run --json` returned the start ack; machine modes now wait for terminal |
| 7 | ack/engine projection drift; both derive from `LEGACY_GRAPH` with semantic slot groups |
| 8 | TUI serde wire mismatch silently dropped every daemon projection |
| 9 | duplicate daemon spawn and ephemeral-port lockfile hijack; explicit start is persistent |
| 10 | provider credential validity (`cg account` / `credits`), zero-token probe, live doctor |
| 11 | unpriced cost telemetry and canonical audit path |
| 12 | real SARIF 2.1.0 for runs, explicit refusal for info queries, resume waits, honest pause default |
| 13 | clippy gate, MSRV declaration, workspace rustfmt |
| 14 | full regression and this closure record |

**Test state at the Phase 14 boundary:** `1936 passed, 14 skipped, 7 xfailed,
5 xpassed`. Delta from Phase 13's 1771 is +165. Skipped, xfailed, and xpassed
counts are unchanged, so no known-gap test regressed.

`scripts/cli_gate.sh` reports **13 PASS / 0 FAIL - ALL GREEN**. `preflight.py`
passes syntax, runtime contract, and daemon wiring. `ruff check` is clean.
`cargo fmt --all --check` is clean. `cargo clippy --workspace --all-targets
-D warnings` finishes with no errors.

**Rule 1 escalations in Phase 14 (all approved in writing):**

| File | Nature |
|---|---|
| `core/orchestrator/phase_graph.py` | additive `PhaseSlot.group`, default `"default"` |
| `core/orchestrator/phase_graphs/legacy.py` | semantic group per slot |
| `core/orchestrator/projection.py` | additive `settled_calls` / `unpriced_calls` on `CostProjection` |
| `core/orchestrator/cost_ledger.py` | carry call counts into the projection |
| `core/orchestrator/langgraph_orchestrator.py` | optional `audit_path_for` resolver; default behaviour unchanged |
| `cli/wiring.py` | `canonical_audit_path` single source of truth |
| settled Phase 6/7 Rust crates | `cargo fmt` whitespace only, plus MSRV declaration alignment |

**What Phase 14 explicitly does NOT deliver (deferred, recorded not hidden):**

| Item | Why deferred | Target |
|---|---|---|
| VS Code extension (B-067, B-068) | dropped by user decision | post-project |
| TUI visual upgrade | user deferred until the project is complete | post-project |
| Graceful pause at a phase boundary | `pause` sets the root cancellation token, so the in-flight slot is cancelled and surfaces `SYS_INTERNAL`; `resume` then replays a cancelled slot. A fix changes the Phase 13 loop invariant. | Phase 15+ |
| `cg check --fix --sarif` emits two SARIF documents | the local check emits one, then forwards to `run` which emits another | Phase 15+ |
| Live unpriced-cost render | proven by unit tests only; no `local` provider is declared in `registry.json`, so no live unpriced run exists | when a local provider ships |
| `project_test_suite` renders `pending` forever | the optional slot is unregistered; marking it `skipped` requires `loop.py` | Phase 15+ |
| No CPG reuse across runs of the same commit | 5-20s recon on every invocation on a Windows-mounted filesystem | Phase 15+ |
| `pin-project-lite v0.2.18` yanked | lockfile hygiene; a build warning, not a failure | next `cargo update` |

**What Phase 15 consumes from Phase 14:** the daemon's `account.dispatch`,
`config.dispatch`, `run.*`, `skill.*`, and `audit.verify` RPC surface; the
`RunProjection` wire shape including `settled_calls` / `unpriced_calls`;
`canonical_audit_path(home, run_id)` as the one audit location; and the
`cg` exit-code contract (0 ok, 2 user, 3 auth, 4 context, 5 apply/sandbox,
6 network/model, 7 paused/stopped, 10 system).

---

## Phase 15 - MCP and Reporters (complete)

**Snapshot:** 2026-12-07. Branch `phase-16-assembly` carries the Phase 15 commit.

**Architecture.** The official MCP Python SDK owns the protocol; CodeGuardian
owns the policy. Exactly one module (`core/mcp/boundary.py`) imports `mcp`, and
a test asserts no other module does. Above that boundary sit four policy layers
the SDK cannot supply: a bounded session pool, a namespaced tool catalog with
description-hash pinning, host-allowlisted egress, and result quarantine.

**Delivered surface.**

| Layer | Modules |
|---|---|
| Boundary / lifecycle | `mcp/boundary.py`, `transports.py`, `session_pool.py`, `types.py` |
| Identity / safety | `mcp/catalog.py`, `egress.py`, `quarantine.py`, migration `008_mcp_catalog.sql` |
| Selection / client | `mcp/selection.py`, `client.py`, `[mcp]` config, `mcp.dispatch` RPC (24 methods) |
| Outbound server | `mcp/server.py`, `server_facade.py`, `tools.py`, `interrupt_bridge.py` |
| Entry point | `cli/mcp_serve.py` + Rust `cg mcp` / `cg mcp --check` |
| Reporters | `reporting/_artifacts.py`, `diff.py`, `blast_summary.py`, `pr_description.py`, `run_summary.py`, `json_reporter.py`, `markdown_reporter.py`, `sarif.py` (facade) |

**Invariants proven by tests, not asserted.**

- `server:tool` identity; two servers may expose the same bare name; an
  intra-server collision is refused, not merged. Enforced in SQL too.
- A changed description hash revokes admission and re-enters quarantine.
- A poisoned **result** from an already-admitted tool is quarantined; its text
  never reaches a caller that would paste it into a prompt.
- Selection never exceeds `max_tools_in_context`.
- One session per server across N calls; idle eviction; backoff; deterministic
  shutdown. The spawn-per-call regression is locked shut.
- `import mcp` appears only in `boundary.py`, tree-wide.
- Every MCP tool executes through the daemon's RPC surface. No second engine,
  no second SQLite writer, one audit chain.
- An MCP-originated interrupt resolves through `interrupt.resolve`.

**Test state at the Phase 15 boundary:** `2046 passed, 14 skipped, 7 xfailed,
5 xpassed`. Delta from Phase 14's 1936 is +110. Skipped, xfailed, and xpassed
counts are unchanged, so no known-gap test regressed.

`scripts/cli_gate.sh` reports **13 PASS / 0 FAIL - ALL GREEN**. `preflight.py`
passes syntax, runtime contract, and daemon wiring. `ruff check` clean.
`cargo test -p codeguardian-cli` reports 120 passed.

**Rule 1 escalations in Phase 15 (all approved in writing):**

| File | Nature |
|---|---|
| `core/config/schema.py` | extended the Phase 1 `MCPConfig` stub additively; every flag defaults false |
| `core/config/defaults.py` | additive `DEFAULT_MCP_*` constants only |
| `core/plugins/permissions.py` | additive `mcp_client_scope`; `model_inference_scope` untouched |
| `tests/contracts/test_reporter_contract.py` | extended `_REPORTER_NAMES`; the generic test body gained a resolver because core reporters are not registry plugins. Every SARIF-specific assertion untouched. |
| `core/reporting/run_summary.py` | additive `strict_identity` keyword; default behaviour and the non-terminal refusal unchanged |
| `cli/rpc.py`, `cli/daemon.py` | Phase 14 files; `mcp.dispatch` added |

**Process incident recorded.** The working-tree copy of
`rust/crates/codeguardian-cli/src/lib.rs` lost its STEP-12 content mid-phase
while `rpc.rs` kept it, producing an `E0061` signature mismatch. Every commit
(`2807e17`, `7c3b876`, `4fc1889`, `010a1f3`) carried the correct file; the loss
was local only. Recovery restored from HEAD after verifying 4/4 STEP-12 markers
in each candidate revision. The lesson: verify disk against git before writing
a patch, and never chain a FIND/REPLACE onto code from an unconfirmed prior step.

**What Phase 15 explicitly does NOT deliver (deferred, recorded not hidden):**

| Item | Why | Target |
|---|---|---|
| `ToolSelector` does not consult session health | degraded-server exclusion is enforced by the pool, not the selector | Phase 16+ |
| `limit=0` falls through to the policy cap | `limit or default` treats 0 as falsy; the `limit_zero` stage is unreachable | Phase 16+ |
| Agent MCP-tool injection | needs `mcp_client=` on seven settled Phase-11 agent inputs plus `wiring.py`; the pool also binds to one event loop and the orchestrator dispatches on a worker thread | Phase 16+ |
| MCP resources and prompts | only tools are needed | post-project |
| Server composition / proxying / OpenAPI generation | CodeGuardian is not an aggregator | post-project |
| Client-side sampling | deprecated, and removed on protocol 2026-07-28 | never |
| PPR over a tool dependency graph | MCP tools carry no edges in v1 | when a tool graph exists |
| HTTP host/port not forwarded to the SDK | v2 moved transport parameters off the constructor; an HTTP bind uses the SDK default | Phase 16+ |
| `publish_pending_interrupt` alone leaves an interrupt unresolvable | `RunInterruptBridge` registers on the session manager first; a caller that publishes without registering creates a gate the daemon cannot resolve | Phase 16+ |
| Live unpriced-cost render | proven by unit tests only; no `local` provider is declared | when a local provider ships |
| Graceful pause at a phase boundary | Phase 14 deferred item, still open | Phase 16+ |
| `cg check --fix --sarif` emits two SARIF documents | Phase 14 deferred item, still open | Phase 16+ |

**What Phase 16 consumes from Phase 15:** the `mcp.dispatch` RPC surface;
`cg mcp` / `cg mcp --check` as the frontend entry point; the admitted-tool
catalog and its `server:tool` identity; `core.reporting`'s four content
generators and three format adapters; and `schemas/run-summary.json` v1.1
unchanged.

---

## Phase 16 - Full Assembly (complete; gate NOT met)

**Snapshot:** 2026-12-08. Branch `phase-16-assembly`.

**Headline, stated first.** BUILD_ORDER section 21's gate is *"the full
pipeline runs against every fixture repository and produces a valid diff,
a PR description, and a hash-valid audit log."* **The valid-diff half is
not met.** The pipeline reaches `blast`, writes real recon and blast
artifacts, and seals a verifiable audit chain. The analyst slot then fails
before any model call. Recorded as **G-35** below. The cross-phase section
`p16-assembly` reports `pass` because it checks fixture and gate file
*presence*; the assertion that a diff is produced is a strict xfail.

### What shipped

| Group | Files | Count |
|---|---|---|
| Build subsystem | `scripts/cgbuild/{__init__,env,artifacts,rust,native,wheel,docs,cli,__main__}.py` | 9 |
| Build entry points | `scripts/{build_rust,build_pyo3,build_docs,package}.py` | 4 |
| Verification subsystem | `scripts/cgcheck/{__init__,registry,sections,runner}.py` | 4 |
| Script surfaces | `scripts/{integration_phase,migrate,validate_schemas,benchmark,release}.py` | 5 |
| Keyless fixtures | `tests/conftest.py`, `tests/fixtures/{repositories,models,sandboxes}.py` | 4 |
| The gate | `tests/e2e/{test_full_pipeline,test_legacy_refactor}.py` | 2 |
| Phase 0 closure (B-079) | workflows, templates, devcontainer, sandbox images, examples, docs | 25 |
| **Total** | | **53** |

### Architecture

Three small libraries with thin shims, not nine independent scripts.
`cgbuild` owns environment resolution and the artifact contract;
`cgcheck` owns a section registry where adding a phase means one new
function and zero runner edits; `tests/fixtures` owns spec-driven repos,
prompt-discriminated model responses, and a recording sandbox.

**The artifact contract delegates the freshness decision to cargo.** Two
cheaper keys were tried and both are wrong: modification time is bumped by
`cargo fmt` on files whose compiled output is identical, and a
whitespace-stripped source hash is tripped by rustfmt removing a trailing
comma when it collapses a multi-line construct. Cargo's own fingerprint
accounts for content, dependencies, features, and compiler version.
`cgbuild` asks cargo to build and then asserts four things about the
result: it exists, it loads in the target interpreter, it exports every
symbol the bridge calls, and its bytes match what the build produced.

**Loading is verified in a subprocess.** An extension already imported by
the build process is cached in `sys.modules`; replacing the file and
re-importing would return the old module and report success.

**`maturin develop` is never called.** It installs the wheel and replaces
the editable install. The primary strategy is `maturin build` plus wheel
extraction; `cargo build` plus a copy is the fallback. Both end at the
same contract, and a failed verification restores the previous bytes.

### Test state at the Phase 16 boundary

`2060 passed, 14 skipped, 8 xfailed, 5 xpassed`. Delta from Phase 15's
2046 is +14. Skipped and xpassed are unchanged. **Xfailed moved 7 to 8**
because G-35 is recorded as a strict xfail rather than hidden.

`scripts/cli_gate.sh` reports **13 PASS / 0 FAIL - ALL GREEN**.
`scripts/integration_phase.py` reports **17 passed, 0 failed, 0 skipped**
— every phase's public API exercised in one process for the first time.
`preflight.py` passes syntax, runtime contract, and daemon wiring.
`ruff check` is clean across `python/`, `tests/`, `scripts/`.

### G-35 — the open gate

Verbatim, from a run on the `chain` fixture targeting `service.py:slugify`:
STATUS: failed
code: SYS_INTERNAL
message: cannot read base prompt file
<repo>/prompts/_base/v1.0.0.md: plugin 'analyst' attempted
'open outside sandbox: <repo>/prompts/base/v1.0.0.md'
but did not declare 'filesystem' permission
walk: recon=completed blast=completed analyst=failed
tester=pending writer=pending sandbox_verify=pending
verifier*=pending skill_curator=pending
roles_called: ()
artifacts: <hash>.cpg, blast.json, recon.json

`roles_called == ()` proves the model was never reached. The recipe
mechanism is not implicated: three tests exercise it directly and pass.

**What is proven:** the engine produces diffs. `sandtest/` drives the full
pipeline with real agents and a real sandbox (59 pass, 2 xfail) and
constructs the orchestrator directly with its own input factory.

**What is not proven:** that same walk through `build_default_daemon`.
Whether this is a daemon-wiring difference or a product defect is
undetermined; resolving it needs `cli/wiring.py`'s analyst permission
scope and the prompt loader.

### Rule 1 escalations in Phase 16 (all approved in writing)

| File | Phase | Nature |
|---|---|---|
| `justfile` | 0 | `build` calls the script; `install-docs` gains `mkdocstrings[python]`; `clean` removes the real cargo target; `install-cli` gains `--locked`; five new recipes |
| `.gitignore` | 0 | additive `benchmarks/baselines/*.json` |
| `mkdocs.yml` | 0 | repo pointers corrected to the actual remote |
| `.github/workflows/ci.yml` | 0 | adds `tests/e2e/`, `--locked`, the build script, and a pinned `CARGO_TARGET_DIR` |
| `core/storage/migration_runner.py` | 3 | additive `pending()`; `run()` untouched |
| `core/mcp/selection.py` | 15 | additive `health=` parameter; `limit=0` honoured |
| `core/mcp/boundary.py` | 15 | forwards `host`/`port` to the SDK runner |
| `cli/daemon.py` | 14 | passes `pool.health` into selection |

### Process incidents recorded

**Four assertions that could not fail shipped in B-078b.** A literal
`assert ... or True`; a query for `status = 'applied'`, a value the runs
table CHECK constraint forbids, so the result was always empty;
`assert isinstance(sorted(...), list)`; and an `if False` dead branch.
All four were removed. An assertion that cannot fail is the same class of
defect as an empty script exiting zero, which is what this phase existed
to remove.

**Substring containment is not an idempotency test.** Four patch scripts
false-positived: a 4-space needle matched inside an 8-space replacement;
`"_store" not in text` matched the module name `sqlite_store`;
`"AdmissionVerdict" in text` matched a correct use elsewhere and skipped
the typo fix. Replacements now guard on the old string being absent;
insertions guard on a unique marker.

**A "duplicate helper" was not a duplicate.** `wheel.py` and `native.py`
each had a `_newest_wheel`, with different signatures — one took a
directory, one took an environment. Factoring them and renaming call sites
blindly passed an `Environment` where a `Path` was expected. Read both
before claiming duplication.

**G-22 was stale.** `BUILD_STATE` carried "maturin does not work with this
workspace" from Phase 0. The note described a `features` line that was
removed in Phase 0 and never re-tested. `maturin build --release` compiles
all five extension crates and produces a correctly tagged abi3 platform
wheel. G-22 is closed.

**The `lib.rs` working-tree regression** at the Phase 15 boundary is
recorded in the Phase 15 section. Every commit carried the correct file;
the loss was local only.

### What Phase 16 explicitly does NOT deliver

| Item | Why | Target |
|---|---|---|
| G-35: the valid-diff gate | analyst cannot read its base prompt under the daemon's permission scope | next investigation |
| G-36: MCP HTTP shutdown traceback | uvicorn logs `CancelledError` at ERROR before our suppress sees it; a graceful stop needs the SDK to expose its uvicorn `Server` handle | upstream / SDK |
| CI observed running | workflows are written and parse; no GitHub run has been seen | first push to `main` |
| Sandbox images built or run | constraints read from `docker.rs`, not exercised | when a Docker-backend run is attempted |
| `just docs-build` verified locally | mkdocs absent on the dev machine; all 19 nav targets exist | `just install-docs` |
| Benchmark calibration | median-of-7 with 2 warmups, no calibration loop; sub-ms operations would be over-precise | if a sub-ms operation is added |
| `groq` config asymmetry | `[providers.groq]` is rejected by `VALID_PROVIDER_NAMES`; `[models.x] provider="groq"` is accepted. Documented in `examples/configs/multi_provider.toml`, not fixed | schema decision |
| `local` provider absent from registry | config accepts `local`; `registry.json` declares no such provider, so discovery raises `PROVIDER_UNAVAILABLE`. Documented in `examples/configs/local_models.toml` | when a local endpoint is wired |
| Agent MCP-tool injection | Phase 15 residual, still open | post-build |
| Graceful pause at a phase boundary | Phase 14 residual, still open | post-build |
| `cg check --fix --sarif` emits two documents | Phase 14 residual, still open | post-build |
| LSP semantic layer | G-34 | v2 |

---

## Test counts

| Phase boundary | Passing | Skipped | Xfailed | Xpassed | Deep test |
|---|---|---|---|---|---|
| Phase 1 | 165 | — | — | — | — |
| Phase 2 | 165 | — | — | — | — |
| Phase 3 | 227 | — | — | — | — |
| Phase 4 | 227 | — | — | — | — |
| Phase 5 | 252 | — | — | — | — |
| Post-5 fix | 256 | — | — | — | — |
| Phase 6 | 298 | — | — | — | — |
| Phase 7 | 364 | — | — | — | — |
| Phase 8 | 487 | 2 | 0 | 0 | — |
| Multi-language | 563 | 2 | 7 | 5 | — |
| Phase 8 hardening + Phase 9 | 704 | 10 | 7 | 5 | 59 pass, 2 xfail |
| Phase 10 complete | 884 | 10 | 7 | 5 | 59 pass, 2 xfail |
| Phase 11 complete | 1367 | 14 | 7 | 5 | 87 pass, 2 fail, 0 skip, 2 xfail |
| Phase 12 v2 complete | 1547 | 14 | 7 | 5 | unchanged from Phase 11 |
| **Phase 13 complete** | **1771** | **14** | **7** | **5** | **httpx 65/0/2; scrapy 57/1/2 (1 fail, 2 skip, 1 warn)** |
| **Phase 14 complete** | **1936** | **14** | **7** | **5** | not re-run; Phase 13 deep-test results stand |
| **Phase 15 complete** | **2046** | **14** | **7** | **5** | not re-run; Phase 13 deep-test results stand |
| **Phase 16 complete** | **2060** | **14** | **8** | **5** | not re-run; Phase 13 deep-test results stand |

**Pytest command:** `PYTHONPATH=python python3 -m pytest tests/ -q`
**Current result:** `2060 passed, 14 skipped, 8 xfailed, 5 xpassed`. The eighth xfail is G-35, the section 21 diff gate.

**Ruff:** `ruff check python/codeguardian/ tests/ sandtest/` → `All checks passed!`

**Deep test:** last runs are recorded above. The Phase 13 orchestrator drives the pipeline on both `httpx` and `scrapy`. The scrapy fault-injection assertion is the one open test detail; the pipeline itself ran 20/20 phases on the proceed and review bands.

**Breakdown of the 7 pytest xfails:** unchanged from Phase 11. C/C++ declarator gap (G-15) plus cross-file resolution incompleteness (G-16).

**Breakdown of the 5 pytest xpasses:** unchanged from Phase 11. Five of the eight cross-file tests happen to resolve; `strict=False` counts them as passed.

---

## Deviations from BUILD_ORDER

### Phase 1 through Phase 12 deviations

Recorded in `docs/summaries/phases-0-to-8.md` §10–§13, `docs/summaries/phase-9-design.md` §2.3, `docs/summaries/phase-10.md` §9, `docs/summaries/Phase_11.md` §3, and `docs/summaries/Phase_12.md` §12. All resolved, none open.

### Phase 13 deviations

| # | What | Why |
|---|---|---|
| 1 | Phase 13 grew from the plan's ~35 files to 49 | The plan was written before the orchestrator's supporting infrastructure (telemetry package, two test-scoped agents) was fully scoped. The additions are additive; no planned file was dropped. |
| 2 | `legacy.py` gained distinguishing verifier tags | The three verifier slots shared identical capability tags in the initial plan. `SlotResolver` could not resolve them to three distinct agents without a distinguishing tag. The change is one tag per slot; the loop is unchanged. |
| 3 | `loop.py` gained `_seed_registered_agents` | The initial plan seeded `registered_agents` in SQL. Hardcoding the nine roles and their capability tags in the migration duplicated data that lives in `LEGACY_GRAPH`. The seed moved to the loop, where the resolved graph is the source of truth. |
| 4 | `sqlite_store.py` gained `check_same_thread=False` | The orchestrator's `_run_coroutine_sync` dispatches the loop to a worker thread when a loop is already running. SQLite's default thread affinity rejects that. Modern Python's SQLite is serialized mode; the flag is safe. |
| 5 | Two test-scoped agents live in `sandtest/deep/` instead of `core/orchestrator/` | The production `SandboxVerifyAgent` and `VerifierStackAgent` are not part of Phase 13's scope. The deep test needs agents to fill the two slots; placing them in the test harness keeps the production surface honest. |
| 6 | `sandbox_adapter.py` sets no `_ACTIVE_PERMISSIONS` contextvar | The build order named a variable that does not exist. The Phase 9 audit hook reads `_ACTIVE` and `_ACTIVE_NAME` through `plugin_active()`. The attenuation module uses the real mechanism. |
| 7 | Migration 007 ends with `PRAGMA foreign_keys = OFF` | The first draft ended with `ON`, contradicting migration 006's convention and the project default. The role FK is declarative; the registry enforces names at registration time. |

---

## Escalation queue

Rule 1 escalations performed across all phases. Every rewrite is additive at the behavioral level.

**Phases 1–12:** recorded in the phase summaries. All resolved.

**Phase 13:** eight Rule 1 escalations, all closed.

| File | Nature | Approved |
|---|---|---|
| `core/agents/analyst.py` | §2.1 and §2.3 fixes; 413 becomes refusal | Yes |
| `core/agents/writer.py` | §2.2 and §2.3 fixes | Yes |
| `core/agents/tester.py` | §2.3 fix; rate-limit becomes refusal | Yes |
| `core/providers/fallback_router.py` | Additive budget, blast override, escalation signals | Yes |
| `core/orchestrator/deterministic_gate.py` | Latent `isinstance` bug fixed | Yes |
| `core/orchestrator/phase_gates.py` | `verifier_entry` and `skill_curator_exit` corrected | Yes |
| `core/orchestrator/phase_graphs/legacy.py` | Distinguishing verifier tags | Yes |
| `core/orchestrator/loop.py` | `_seed_registered_agents` added | Yes |
| `core/storage/sqlite_store.py` | `check_same_thread=False` | Yes |

**Open escalations:** zero.

---

## What the next chat must do first

1. Read `skills.md`, `BUILD_ORDER.md`, `BUILD_STATE.md` (this file), `docs/summaries/Phase_13.md`, `docs/summaries/Phase_13_walls_and_handoff.md`, and `docs/public-api.md`.
2. Read `docs/git-workflow.md` for the branch and commit workflow.
3. Do not attempt to re-verify Phases 1 through 16. They are green. Trust the state.
4. Ask the user to `source .venv/bin/activate` before any Python command.
5. Confirm `cargo --version` works inside the venv. If it fails, the venv activate script no longer appends `$HOME/.cargo/bin`.
6. The build is complete. The next work is **G-35**: resolve the analyst prompt-read permission scope so the section 21 diff gate becomes real, then flip the strict xfail in `tests/e2e/test_full_pipeline.py`.
7. Any follow-up work branches from `phase-16-assembly`.
8. **Phase 14 consumes Phase 13's public surface.** Specifically:
   - `LangGraphOrchestrator.run(config)`, `.resume(run_id)`, `.pause(run_id)`, `.get_state(run_id)`
   - The `RunConfig`, `RunResult`, `RunState` dataclasses from `codeguardian.interfaces.orchestrator`
   - `LegacyGraph` as the default `PhaseGraph`
   - The `CheckpointSupervisor` for the `resume` subcommand
9. **Phase 14 must address the residuals the deep test surfaced.** G-33 (analyst 413 surfaces as a SKIP in the deep test; the CLI must translate it into a user-facing refusal). Per-phase progress output so an 11-minute run does not look frozen. The `recovery.md` from the roadmap is a Phase 14 concern if it is not built into the orchestrator first.
10. **The orchestrator, the loop, the registry, the evidence bus, the verifier stack, and the MCP policy layers remain settled.** Phase 16's escalations above are closed; they are not a precedent.

---

## Rules the next chat must follow

- Think before writing. Read the problem twice. Name the invariant. Name the failure mode.
- Write full files only. Never fragments, never diffs.
- Never rewrite a file that has already passed without stopping and asking. Rule 1 escalations need explicit approval in writing before the edit lands.
- Test at phase boundaries, not per block. For Block-heavy phases, also run targeted block tests to catch failures early.
- Never claim a test passed. Wait for the user's raw output.
- Ask before guessing. Ask before adding a code, symbol, dependency, schema field, or error code.
- Follow `skills.md` for every file.
- **Before writing any file marked `(UPDATE)`, request `git show HEAD:<path>` for that file and write from the actual current content, not from imports or assumptions.** This rule was added after the `defaults.py` regression in the Phase 12 session, where an UPDATE was written from imports and lost four constants.
- **Every patch script ends with a verify-before-write assertion.** This rule was added after a `defaults.py` patch script wrote a file whose `__all__` promised names that the script never actually defined.
- **Run every bash command in WSL.** The PowerShell window creates empty files and drops tokens into the working tree. Twenty-two such files were cleaned up during Phase 13.
- **The deep test does not install the user's project.** A production user has a working environment; the deep test clones and installs, and its install fragility is a harness limitation, not a product limitation. Do not confuse the two.

---

## Known gaps carried forward

Gaps identified across Phases 1 through 13. Recorded here so they are not forgotten. The table is consolidated from `docs/summaries/phases-0-to-8.md` §16, `docs/summaries/Phase_11_shortcomings.md`, Phase 12 v2 residuals, and Phase 13 residuals.

| # | Gap | Becomes relevant | Notes |
|---|---|---|---|
| G-1 | Multi-process SQLite write contention | Phase 14+ | `busy_timeout` handles two writers; three will time out |
| G-2 | No retention for metadata tables | Phase 16 | Tables grow forever |
| G-3 | No SQLite backup | Before v1 ships | Audit log is safe; database is not |
| G-4 | Cache keys do not include schema version | When schema changes | Stale cache hits |
| G-5 | No model provenance on skill embeddings | When embedding model switches | Vectors become incomparable |
| G-6 | CPG header has no compression flag | Optional | 200 MB graph is 200 MB on disk |
| G-7 | Cleanup runs as background thread | Optional | Crashes with the process |
| G-8 | 64 KB cache threshold is a magic number | Optional | Not configurable |
| G-9 | `@typed` decorator discipline not enforced | Phase 16 | No lint rule |
| G-10 | Rust `RpcServer` never exercised against real input | Closed by Phase 7 | rpcd exercises it via JSON-RPC |
| G-11 | `test_config_secrets.py` does not exist | Phase 1 backlog | Deferred by user decision |
| G-12 | Rust error-to-Python mapping at bridge boundary | Partially closed | JSON-RPC still maps all errors to `SYS_INTERNAL` |
| G-13 | CLI exit-code mapping not written | **Closed by Phase 14** | `exit_code_for_payload` / `exit_code_for_error` ship in the Rust CLI |
| G-14 | Phase 0 B-004 through B-009 deferred | End of build | 30 files, no runtime impact |
| G-15 | C/C++ function names not extracted | Next kernel phase | `extract_name_id` does not walk declarator chains |
| G-16 | Cross-file call resolution incomplete | Next kernel phase | Narrowed by Phase 9 but not closed |
| G-17 | C# not supported | When grammar ships | ABI incompatibility with tree-sitter 0.24 |
| G-18 | `ast.rs` comment on `Property` mentions C# | Cosmetic | One-word fix, Rule 1 escalation on `ast.rs` |
| G-19 | No automated test/language drift check | Phase 14+ | Adding a language to `dispatch` without adding a test case goes unnoticed |
| G-20 | `audit.verify` returns `entries_checked: 1` after apply + rollback | Investigate | Real finding from the deep test |
| G-21 | `echo` returns 0 callers on `pallets/click` | Next kernel phase | Partly resolved by the pyo3 `path` key fix. `echo` in click not re-tested |
| G-22 | Maturin does not work with this workspace | Cosmetic | Documented in environment notes |
| G-23 | Phase 9 residuals: permission bypass via C extensions | Future | Audit hook is Python-level |
| G-24 | Phase 9 residuals: plugin process crash isolation | Future | Fault barrier catches exceptions; segfaults need process pool |
| G-25 | Phase 9 residuals: pipeline proof requires agents | **Closed by Phase 13** | The orchestrator runs the full pipeline on `httpx` and `scrapy` |
| G-26 | Phase 11 residuals: reranker feature flag never exercised on real workload | Future | The reranker degrades to passthrough silently when `fastembed` lacks `TextCrossEncoder` |
| G-27 | Phase 12 v2 residuals: Stage 0 filter is language-only | Phase 14+ | Dependency version and test framework match need orchestration |
| G-28 | Phase 12 v2 residuals: negative knowledge decay is manual | Phase 14+ | Requires a scheduler |
| G-29 | Phase 12 v2 residuals: evolver uses sidecar JSON, not shadow tables | Future | Working alternative but does not use the DB's transactional guarantees |
| G-30 | Phase 12 v2 residuals: provenance `admission_evidence` is reconstructed from columns | Future | Not stored as a JSON blob; richer evidence needs a schema change |
| G-31 | Phase 12 v2 residuals: fitness formula is effectiveness-only | When cost tracking arrives | `−λ·cost` deferred |
| G-32 | Phase 11 residuals: tester prompt clarification, skill curator prompt clarification | **Phase 14** | §1.2 and §1.3 of `Phase_11_shortcomings.md`; the fault-injection label was fixed in Phase 13 |
| **G-33** | **Analyst context-window overflow surfaces as a `[SKIP]` in the deep test** | **Phase 14** | The CLI must translate it into a user-facing refusal, not a silent skip. The deep test's skip is honest for the harness; a real user needs a message. |
| **G-34** | **No LSP layer** | **v2** | The kernel parses 8 languages; semantic rename, find-references, and code-action refactoring rely on tree-sitter ranges. The highest-leverage multi-language work. Recorded in `docs/summaries/Phase_13_walls_and_handoff.md` §4.1. |
| **G-35** | **Scrapy fault-injection assertion rejects smoke-only drift detection** | **Phase 14 or patch** | The `as_check` predicate in `_fault_injection.py` requires `test_value_*` in the failure output. A target whose value test is not written (non-comparable return) has only `test_smoke_*`; the widened predicate must accept it. The unit test does not exercise this path. |

**Gaps that Phase 13 closed:**

- G-25 (pipeline proof requires agents) — the orchestrator runs the pipeline end-to-end.
- Partial G-13 (CLI exit codes) — the orchestrator's public surface is stable; the CLI consumes it.

**Gaps that remain open after Phase 13:**

- G-1 through G-12, G-14 unchanged
- G-13 partial (CLI exists at the orchestrator level; exit-code mapping is Phase 14)
- G-15 through G-24, G-26 through G-32 unchanged
- G-33, G-34, G-35 added above

---

## Git history

**Branch state:** `main` and `phase-13-orchestrator` both exist. Phase 13 work is uncommitted at the time of this snapshot. The push sequence is documented in the Phase 13 delivery verification.

**Recent commits (order may not be exact):**

```
<latest on main>  docs: add Phase 13 v2 roadmap and Phase 12 v2 residuals
<latest on main>  feat: phase-13 orchestrator with graph walker and verifier stack
<earlier>         docs: add Phase 12 design settlement (v1) and Phase 11 record
<earlier>         feat: phase-11 agents complete with deep test integration
<earlier>         docs: add build history for phases 1 through 10
<earlier>         feat: phase-10 prompts with renderer, schema, eval harness
<earlier>         feat: phase-9 plugins with runtime grammar loading
<earlier>         feat: multi-language kernel extension (8 languages)
<earlier>         feat: phase-8 providers, model routing, sandbox backends
<earlier>         feat: phase-7 rust engines (blast, sandbox, audit, policy)
<earlier>         feat: phase-6 rust kernel (parser, CPG, queries)
<earlier>         feat: phase-5 bridges (PyO3, JSON-RPC)
<earlier>         feat: phase-4 interfaces (12 Protocols, bridge envelope)
<earlier>         feat: phase-3 storage (SQLite, filesystem, graph, cache, skills)
<earlier>         feat: phase-1 foundation and phase-2 schemas
<earlier>         chore(pre-commit): make hooks phase-aware
```

### Commit strategy for Phase 13

**Branch:** `phase-13-orchestrator` from `main`.

**Commit:** single commit containing all 49 Phase 13 files, plus the eight Rule-1 escalations and the deep-test rewires.

```bash
git add python/codeguardian/core/orchestrator/ \
  python/codeguardian/core/telemetry/ \
  python/codeguardian/core/storage/migrations/007_agent_registry.sql \
  python/codeguardian/core/storage/sqlite_store.py \
  python/codeguardian/core/providers/fallback_router.py \
  python/codeguardian/core/agents/analyst.py \
  python/codeguardian/core/agents/writer.py \
  python/codeguardian/core/agents/tester.py \
  sandtest/deep/_pipeline.py \
  sandtest/deep/_sandbox_verify.py \
  sandtest/deep/_verifier_agents.py \
  sandtest/deep_test.py \
  tests/unit/core/test_phase_graph.py \
  tests/unit/core/test_orchestrator_core.py \
  tests/unit/core/test_verification_stack.py \
  tests/unit/core/test_context_and_routing.py \
  tests/unit/core/test_evidence_columns.py \
  tests/unit/core/test_sandbox_adapter.py \
  tests/unit/core/test_phase_gates.py \
  tests/unit/core/test_orchestrator_e2e.py \
  tests/unit/core/test_agent_analyst.py \
  tests/unit/core/test_agent_writer.py \
  docs/public-api.md \
  docs/05-data-model.md \
  docs/summaries/Phase_13_walls_and_handoff.md \
  BUILD_STATE.md

git commit -m "feat(phase-13): orchestrator with graph walker, verifier stack, and telemetry"
```

Pre-commit may modify files on first attempt; re-add and commit again. Second attempt passes.

**Push:** `git push -u origin phase-13-orchestrator`. **PR:** one PR, review, merge. **Tag:** `v1.3.0` after merge.

---

## Where the next phase starts

Phase 14 — CLI. Reference `BUILD_ORDER.md` §19 and `docs/04-architecture.md` §7.

**Blocks (per `BUILD_ORDER.md`, subject to revision during the Phase 14 design settlement):**

1. **B-060** — CLI Foundation: `cli/__init__.py`, `cli/main.py`, `cli/context.py`, `cli/errors.py`
2. **B-061** — CLI Commands: `cli/commands/run.py`, `cli/commands/resume.py`, `cli/commands/pause.py`, `cli/commands/state.py`, `cli/commands/skill.py`
3. **B-062** — CLI Output: `cli/output/json_out.py`, `cli/output/human_out.py`, `cli/output/progress.py`
4. **B-063** — CLI Views: `cli/views/run_view.py`, `cli/views/skill_view.py`
5. **B-064** — CLI Tests: `test_cli_commands.py`, `test_cli_output.py`, `test_cli_views.py`

**What "done" means for Phase 14:**

1. `codeguardian run --repo <url> --target <path>:<symbol> --directive <text>` runs the pipeline through the orchestrator and produces a `RunResult`.
2. `codeguardian resume <run_id>` resumes from the last checkpoint using `CheckpointSupervisor`.
3. `codeguardian pause <run_id>` sets the run's status to paused.
4. `codeguardian state <run_id>` returns the current `RunState`.
5. `codeguardian skill list`, `skill show`, `skill promote`, `skill retire`, `skill rejected`, `skill graph` read from the Phase 12 v2 governor.
6. Every command supports `--json` for machine-readable output.
7. Progress is streamed per phase so an 11-minute run does not look frozen.
8. The G-33 residual is addressed: a context-window overflow is reported as a user-facing refusal, not a silent skip.
9. `PYTHONPATH=python python3 -m pytest tests/ -q` remains green with all Phase 1–13 tests passing and the Phase 14 additions.

**What Phase 14 will NOT deliver (foreseeable residuals):**
- MCP server and client (Phase 15)
- Reporters (Phase 15)
- Full assembly script (Phase 16)
- Multi-language pipeline (v2; see `docs/summaries/Phase_13_walls_and_handoff.md`)
- LSP semantic layer (v2)

**Suggested Phase 14 design settlement length:** shorter than Phase 13's. The CLI is a thin surface over the orchestrator; the design questions are about output shape, progress presentation, and error translation, not about architecture. A document of Phase 9's length is sufficient.

---

## Phase 0 note

The following Phase 0 files are still deferred:

- `.github/workflows/ci.yml` — no CI yet
- `.github/workflows/docs.yml`, `.github/workflows/release.yml`, `.github/workflows/security.yml`
- `.devcontainer/`
- `docker/Dockerfile.python-sandbox`, `docker/Dockerfile.typescript-sandbox`
- `benchmarks/` fixtures and baselines
- `mkdocs.yml` (the docs site does not build yet)
- `examples/skills/` (the two example SKILL.md files are 0 bytes; `skills/README.md` is 0 bytes; `scripts/migrate.py` is 0 bytes)

33 files, no runtime impact. They land in one commit at the end of the build, or earlier if a phase boundary test needs a clean environment.

Until then, `pytest tests/` runs on the local machine and pre-commit runs on commit. The CI gap means a merge to `main` does not automatically run tests.
