
# BUILD_ORDER.md

**The complete file-by-file implementation sequence for CodeGuardian, built in phases, tested at phase boundaries.**

---

## 1. Purpose

This document defines the **exact order** in which every file in the CodeGuardian repository is written. It is not a roadmap. It is not a design document. It is the **build order** — which files to write, in what grouping, and when to test.

The unit of work is the **phase**, not the block. A block is a group of four or five files that belong together. A phase is a group of blocks that together deliver one coherent layer of the system.

You write one phase completely. Then you test it. Then you write the next phase. Then you test the whole chain. Nothing is rewritten once it has been written and accepted.

---

## 2. The Four Rules

These rules supersede any conflicting rule in an earlier version of this document.

### Rule 1 — Write once, never rewrite

Every file is written exactly once. When a block writes a file, that file is final for the rest of the build. If a later block needs to change an earlier file, that is an escalation (HALT 3), not a routine operation. The plan is designed so that this does not happen.

### Rule 2 — Blocks group four or five files

A block contains four or five files that belong together. Blocks are not split into single files, and they are not merged into twenty-file dumps. Four or five is the range. Every block is a coherent unit: one module, one package, or one tightly related set of files.

**Exception — Phase 9.** Phase 9 merges the originally-planned Phase 9 (plugin metadata) with the originally-planned Phase 9.5 (runtime grammar loading) into one phase. To keep the merged phase buildable in coherent increments, some Phase 9 blocks group more than five files or fewer than four. The exception is recorded per block in the Phase 9 section and is not a precedent for other phases.

**Exception — Phase 12 v2.** Phase 12's six blocks (five, five, five, four, four, four files respectively) are within the four-to-five range. The two verification-time Rule 1 escalations recorded in §17 are not part of the planned blocks; they are fixes that emerged during block-boundary testing and are recorded in the phase section for audit trail purposes only.

### Rule 3 — Test at phase boundaries, not block boundaries

After a phase is written, the whole phase is tested. Not after each block. Not after each file. Once per phase.

The three tests run in this order at the phase boundary:

| Test | What It Runs | Pass Condition |
|---|---|---|
| **Isolation** | The new phase's test files only | Every test in the phase passes |
| **Chain** | Every test file from every phase written so far | Every test in every phase passes |
| **Regression** | The full suite plus the cross-phase integration script | Every test passes and every cross-module API call succeeds |

A phase is not complete until all three pass. If any fails, the phase is fixed before the next phase begins.

### Rule 4 — Test cross-phase integration when moving forward

Every time the build advances from phase N to phase N+1, the phase-boundary test for phase N+1 also runs a cross-phase integration script that exercises the public API of every phase from 0 to N+1. This catches drift between phases that unit tests do not see.

The integration script grows by one section per phase. Phase 2 runs integration for phases 0-2. Phase 3 runs 0-3. And so on. Nothing that worked at phase N is allowed to silently stop working at phase N+1.

---

## 3. The Phase-Boundary Workflow

```
┌──────────────────────────────────────────────────────────┐
│ Phase N                                                  │
│                                                          │
│   1. Write every block in phase N, in order.             │
│      Do not test after each block.                       │
│                                                          │
│   2. Run the phase isolation test.                       │
│      pytest tests/unit/ tests/contracts/ -k <phaseN>     │
│                                                          │
│   3. Run the chain test.                                 │
│      pytest tests/                                       │
│                                                          │
│   4. Run the cross-phase integration script.             │
│      python scripts/integration_phase.py --through N     │
│                                                          │
│   5. If all three are green, phase N is done.            │
│      If any is red, fix the phase and re-run.            │
└──────────────────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────┐
│ Phase N+1                                                │
│                                                          │
│   Same as above, but the integration script now          │
│   covers phases 0 through N+1.                           │
└──────────────────────────────────────────────────────────┘
```

Every phase boundary is a **commit point**. The phase's code is committed only after all three tests pass.

---

## 4. The Full Build Chain

```mermaid
flowchart TB
    P0["Phase 0 — Repository Scaffold<br/>B-001 to B-009"]
    P1["Phase 1 — Foundation<br/>B-010 to B-013"]
    P2["Phase 2 — Schemas<br/>B-014 to B-016"]
    P3["Phase 3 — Storage<br/>B-017 to B-019"]
    P4["Phase 4 — Code Interfaces<br/>B-020 to B-022"]
    P5["Phase 5 — Bridges<br/>B-023 to B-025"]
    P6["Phase 6 — Rust Kernel<br/>B-026 to B-030"]
    P7["Phase 7 — Rust Engines<br/>B-031 to B-037"]
    P8["Phase 8 — Providers<br/>B-038 to B-041"]
    P9["Phase 9 — Plugins<br/>B-042 to B-049"]
    P10["Phase 10 — Prompts<br/>B-050"]
    P11["Phase 11 — Agents<br/>B-051 to B-053"]
    P12["Phase 12 — Skills Module v2<br/>B-054 to B-059"]
    P13["Phase 13 — Orchestrator<br/>B-060 to B-063"]
    P14["Phase 14 — UIs (TUI, VS Code, Daemon)<br/>B-064 to B-070"]
    P15["Phase 15 — MCP and Reporters<br/>B-071 to B-075"]
    P16["Phase 16 — Full Assembly<br/>B-076 to B-078"]

    P0 --> P1 --> P2 --> P3 --> P4 --> P5 --> P6 --> P7 --> P8
    P8 --> P9 --> P10 --> P11 --> P12 --> P13 --> P14 --> P15 --> P16
```

---

## 5. Phase 0 — Repository Scaffold

Configuration files, project metadata, CI, containers, documentation, and examples. No tests. The phase is complete when every file exists and the toolchain is reachable.

### Block B-001 — Root Build Configuration

| File | Purpose |
|---|---|
| `pyproject.toml` | Python package metadata, dependency list, tool configuration |
| `Cargo.toml` | Rust workspace metadata and shared dependency versions |
| `Cargo.lock` | Rust dependency lock file |
| `rust-toolchain.toml` | Rust toolchain version pin |
| `rustfmt.toml` | Rust formatting rules |

### Block B-002 — Root Project Hygiene

| File | Purpose |
|---|---|
| `clippy.toml` | Rust lint configuration |
| `justfile` | Cross-platform task runner |
| `.gitignore` | Git exclusions |
| `.codeguardianignore` | CodeGuardian's own exclusion patterns |
| `.dockerignore` | Docker build context exclusions |

### Block B-003 — Root Editor and Documentation Configuration

| File | Purpose |
|---|---|
| `.editorconfig` | Editor consistency across operating systems |
| `.env.example` | Environment variable template |
| `.python-version` | Python version pin |
| `.pre-commit-config.yaml` | Pre-commit hook configuration |
| `mkdocs.yml` | Documentation site configuration |

### Block B-004 — GitHub Configuration Part 1

| File | Purpose |
|---|---|
| `.github/CODEOWNERS` | Code ownership rules |
| `.github/dependabot.yml` | Dependency update automation |
| `.github/PULL_REQUEST_TEMPLATE.md` | Pull request template |
| `.github/ISSUE_TEMPLATE/bug_report.md` | Bug report template |
| `.github/ISSUE_TEMPLATE/feature_request.md` | Feature request template |

### Block B-005 — GitHub Configuration Part 2

| File | Purpose |
|---|---|
| `.github/ISSUE_TEMPLATE/plugin_proposal.md` | Plugin proposal template |
| `.github/workflows/ci.yml` | Continuous integration pipeline |
| `.github/workflows/docs.yml` | Documentation build workflow |
| `.github/workflows/release.yml` | Release pipeline |
| `.github/workflows/security.yml` | Security scanning workflow |

### Block B-006 — Container Configuration

| File | Purpose |
|---|---|
| `.devcontainer/devcontainer.json` | VS Code dev container configuration |
| `.devcontainer/Dockerfile` | Dev container image |
| `docker/Dockerfile.python-sandbox` | Python sandbox base image (Docker fallback) |
| `docker/Dockerfile.typescript-sandbox` | TypeScript sandbox base image (Docker fallback) |
| `benchmarks/README.md` | Benchmark documentation |

### Block B-007 — Benchmarks, Skills, and Project Front Door

| File | Purpose |
|---|---|
| `benchmarks/fixtures/.gitkeep` | Placeholder for benchmark input data |
| `benchmarks/baselines/.gitkeep` | Placeholder for benchmark baseline results |
| `skills/README.md` | Bundled skills documentation |
| `LICENSE` | Apache 2.0 license text |
| `README.md` | Project front door |

### Block B-008 — Project Documentation

| File | Purpose |
|---|---|
| `CHANGELOG.md` | Release history |
| `CONTRIBUTING.md` | Contribution guide |
| `CODE_OF_CONDUCT.md` | Community guidelines |
| `SECURITY.md` | Security policy and disclosure process |
| `examples/configs/minimal.toml` | Minimal configuration example |

### Block B-009 — Examples

| File | Purpose |
|---|---|
| `examples/configs/local_models.toml` | Local model configuration example |
| `examples/configs/multi_provider.toml` | Multi-provider configuration example |
| `examples/configs/enterprise.toml` | Enterprise configuration example |
| `examples/skills/python-add-type-hints/SKILL.md` | Example Python skill |
| `examples/skills/typescript-extract-interface/SKILL.md` | Example TypeScript skill |

**Phase boundary test:** every file exists, `just --list` runs, `pre-commit install` succeeds, no syntax errors in any TOML, YAML, or JSON file.

---

## 6. Phase 1 — Foundation

The package identity, the error taxonomy, the retry and redaction engines, and the configuration system. Everything downstream imports from here.

### Block B-010 — Package Identity and Error Codes

| File | Purpose |
|---|---|
| `python/codeguardian/version.py` | Single source of truth for the version string |
| `python/codeguardian/__init__.py` | Package entry point |
| `python/pyproject.toml` | Inner package metadata |
| `python/codeguardian/core/errors/codes.py` | Every error code as a string constant |
| `python/codeguardian/core/errors/taxonomy.py` | Error categories, retry policies, and the base exception |

### Block B-011 — Error Runtime

| File | Purpose |
|---|---|
| `python/codeguardian/core/errors/__init__.py` | Public surface of the errors package |
| `python/codeguardian/core/errors/translation.py` | Standard library exception translation |
| `python/codeguardian/core/errors/retry.py` | Retry engine honoring category policies |
| `python/codeguardian/core/errors/redaction.py` | Secret redaction walker |
| `tests/unit/core/test_errors.py` | Tests for the taxonomy and retry engine |

### Block B-012 — Configuration Package

| File | Purpose |
|---|---|
| `python/codeguardian/core/config/__init__.py` | Public surface of the config package |
| `python/codeguardian/core/config/schema.py` | Typed dataclass tree and validator |
| `python/codeguardian/core/config/defaults.py` | Every default value in one place |
| `python/codeguardian/core/config/loader.py` | Config file loader with path resolution |
| `tests/unit/core/test_config.py` | Tests for the schema and validator |

### Block B-013 — Configuration Secrets and Remaining Tests

| File | Purpose |
|---|---|
| `python/codeguardian/core/config/secrets.py` | OS keychain wrapper for API keys |
| `tests/unit/core/test_translation.py` | Tests for the translation layer |
| `tests/unit/core/test_redaction.py` | Tests for the redaction walker |
| `tests/unit/core/test_config_secrets.py` | Tests for the secrets module |

**Phase boundary test:**
- Isolation: `pytest tests/unit/core/ -v`
- Chain: `pytest tests/ -v`
- Integration: import and use every public symbol from phases 0 and 1 in one script

---

## 7. Phase 2 — Schemas

Every JSON Schema that defines an artifact CodeGuardian produces or consumes.

### Block B-014 — Core Structural Schemas

| File | Purpose |
|---|---|
| `schemas/cpg.json` | Code Property Graph metadata |
| `schemas/runtime-contract-map.json` | Runtime contract map |
| `schemas/recon.json` | Reconnaissance manifest |
| `schemas/blast-radius.json` | Blast Radius Report |
| `schemas/contract-assertions.json` | Contract assertions |

### Block B-015 — Flow and Verification Schemas

| File | Purpose |
|---|---|
| `schemas/context-pack.json` | Context Pack |
| `schemas/verification.json` | Verifier verdict |
| `schemas/plan-approval.json` | Plan approval record |
| `schemas/consent.json` | Apply consent record |
| `schemas/checkpoint.json` | Checkpoint state |

### Block B-016 — Output and Extension Schemas

| File | Purpose |
|---|---|
| `schemas/audit-entry.json` | One entry in the audit log |
| `schemas/plugin-manifest.json` | Plugin manifest |
| `schemas/skill.json` | Skill frontmatter |
| `schemas/run-summary.json` | Run summary |

**Phase boundary test:**
- Isolation: `python scripts/validate_schemas.py` (validates every schema against the meta-schema)
- Chain: `pytest tests/`
- Integration: every schema referenced from code that already exists

---

## 8. Phase 3 — Storage

SQLite metadata, filesystem artifacts, graph file access, cache, skill store, migrations, and cleanup.

### Block B-017 — Migrations, SQLite Store, and Filesystem Store

| File | Purpose |
|---|---|
| `python/codeguardian/core/storage/__init__.py` | Storage facade |
| `python/codeguardian/core/storage/migrations/__init__.py` | Migration package init |
| `python/codeguardian/core/storage/migrations/001_initial.sql` | Initial schema |
| `python/codeguardian/core/storage/sqlite_store.py` | WAL-mode SQLite access |
| `python/codeguardian/core/storage/filesystem_store.py` | Artifact read and write |

### Block B-018 — Graph, Cache, and Migrations Runner

| File | Purpose |
|---|---|
| `python/codeguardian/core/storage/graph_store.py` | Code Property Graph binary file access |
| `python/codeguardian/core/storage/cache.py` | LRU and disk cache |
| `python/codeguardian/core/storage/migration_runner.py` | Migration runner |
| `python/codeguardian/core/storage/cleanup.py` | Background retention and cleanup |

### Block B-019 — Skill Store and Storage Tests

| File | Purpose |
|---|---|
| `python/codeguardian/core/storage/skill_store.py` | Markdown, FTS5, and vector index for skills |
| `tests/unit/core/test_storage.py` | Tests for the storage layer |
| `tests/unit/core/test_sqlite_wal.py` | Tests for SQLite WAL configuration |
| `tests/unit/core/test_skill_store.py` | Tests for the skill store |

**Phase boundary test:**
- Isolation: `pytest tests/unit/core/test_storage.py tests/unit/core/test_sqlite_wal.py tests/unit/core/test_skill_store.py -v`
- Chain: `pytest tests/`
- Integration: write and read a full config, an error, and a storage record in one script

---

## 9. Phase 4 — Code Interfaces

Every Protocol that defines a component boundary. No implementations. The interfaces are the contract.

### Block B-020 — Core Provider Interfaces

| File | Purpose |
|---|---|
| `python/codeguardian/interfaces/__init__.py` | Package init |
| `python/codeguardian/interfaces/repository.py` | RepositoryProvider Protocol |
| `python/codeguardian/interfaces/apply.py` | ApplyProvider Protocol |
| `python/codeguardian/interfaces/model.py` | ModelProvider Protocol |
| `python/codeguardian/interfaces/sandbox.py` | SandboxBackend Protocol |

### Block B-021 — Core Engine Interfaces

| File | Purpose |
|---|---|
| `python/codeguardian/interfaces/orchestrator.py` | Orchestrator Protocol |
| `python/codeguardian/interfaces/agent.py` | Agent Protocol |
| `python/codeguardian/interfaces/tool.py` | ToolPlugin Protocol |
| `python/codeguardian/interfaces/verifier.py` | VerifierPlugin Protocol |
| `python/codeguardian/interfaces/reporter.py` | ReporterPlugin Protocol |

### Block B-022 — Extension Interfaces and Bridge Protocol

| File | Purpose |
|---|---|
| `python/codeguardian/interfaces/language.py` | LanguagePlugin Protocol |
| `python/codeguardian/interfaces/mcp_client.py` | MCPClient Protocol |
| `python/codeguardian/interfaces/mcp_server.py` | MCPServer Protocol |
| `python/codeguardian/core/bridges/__init__.py` | Bridge package init |
| `python/codeguardian/core/bridges/protocol.py` | Bridge message schemas |

**Phase boundary test:**
- Isolation: every Protocol imports cleanly; type checkers pass
- Chain: `pytest tests/`
- Integration: a dummy class for each Protocol satisfies static type checking

---

## 10. Phase 5 — Bridges

Python-Rust communication: in-process PyO3 and out-of-process JSON-RPC.

### Block B-023 — Python Bridge Implementations

| File | Purpose |
|---|---|
| `python/codeguardian/core/bridges/pyo3_bridge.py` | Batched PyO3 calls |
| `python/codeguardian/core/bridges/jsonrpc_bridge.py` | JSON-RPC over stdio |
| `rust/crates/codeguardian-rpc/Cargo.toml` | RPC crate metadata |
| `rust/crates/codeguardian-rpc/src/lib.rs` | RPC crate entry point |
| `rust/crates/codeguardian-rpc/src/protocol.rs` | RPC message types |

### Block B-024 — Rust RPC and Kernel Crate Skeleton

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-rpc/src/server.rs` | RPC server side |
| `rust/crates/codeguardian-rpc/src/client.rs` | RPC client side |
| `rust/crates/codeguardian-kernel/Cargo.toml` | Kernel crate metadata |
| `rust/crates/codeguardian-kernel/src/lib.rs` | Kernel crate entry point |

### Block B-025 — Bridge Tests

| File | Purpose |
|---|---|
| `tests/integration/__init__.py` | Integration test package init |
| `tests/integration/test_pyo3_bridge.py` | Tests for the PyO3 bridge |
| `tests/integration/test_jsonrpc_bridge.py` | Tests for the JSON-RPC bridge |
| `tests/integration/test_phase_pipeline.py` | Skeleton for phase pipeline tests |

**Phase boundary test:**
- Isolation: `pytest tests/integration/test_pyo3_bridge.py tests/integration/test_jsonrpc_bridge.py -v`
- Chain: `pytest tests/`
- Integration: `cargo test --workspace` for the RPC crate, plus a Python-to-Rust round trip

---

## 11. Phase 6 — Rust Kernel

Tree-sitter parsing, AST, CFG, PDG, call graph, symbol table, Code Property Graph merge, incremental updates, and query.

### Block B-026 — Parser and AST

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-kernel/src/parser.rs` | Tree-sitter wrapper |
| `rust/crates/codeguardian-kernel/src/ast.rs` | AST node types |
| `rust/crates/codeguardian-kernel/src/symbol_table.rs` | Symbol extraction |
| `rust/crates/codeguardian-kernel/src/call_graph.rs` | Caller and callee edges |

### Block B-027 — Control Flow and Dependence

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-kernel/src/cfg.rs` | Control Flow Graph builder |
| `rust/crates/codeguardian-kernel/src/pdg.rs` | Program Dependence Graph builder |

### Block B-028 — CPG Merge and Incremental Updates

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-kernel/src/cpg.rs` | Code Property Graph merge |
| `rust/crates/codeguardian-kernel/src/incremental.rs` | Incremental graph updates |
| `rust/crates/codeguardian-kernel/src/query.rs` | Graph query interface |

### Block B-029 — PyO3 Bindings for the Kernel

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-pyo3/Cargo.toml` | PyO3 crate metadata |
| `rust/crates/codeguardian-pyo3/src/lib.rs` | PyO3 module entry |
| `rust/crates/codeguardian-pyo3/src/kernel.rs` | Kernel bindings |

### Block B-030 — Kernel Tests

| File | Purpose |
|---|---|
| `tests/unit/rust/__init__.py` | Rust unit test package init |
| `tests/unit/rust/test_kernel.py` | Python tests against the kernel bindings |

**Phase boundary test:**
- Isolation: `cargo test -p codeguardian-kernel` and `pytest tests/unit/rust/test_kernel.py`
- Chain: `pytest tests/` and `cargo test --workspace`
- Integration: parse a multi-file Python project through the PyO3 bridge, build the CPG, and verify node counts

---

## 12. Phase 7 — Rust Engines

Blast radius, sandbox, audit, policy, and their PyO3 bindings.

### Block B-031 — Blast Radius Crate

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-blast/Cargo.toml` | Blast crate metadata |
| `rust/crates/codeguardian-blast/src/lib.rs` | Blast crate entry |
| `rust/crates/codeguardian-blast/src/callers.rs` | Direct and transitive callers |
| `rust/crates/codeguardian-blast/src/contracts.rs` | Contract violation detection |

### Block B-032 — Blast Radius Continued

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-blast/src/coverage.rs` | Coverage gap detection |
| `rust/crates/codeguardian-blast/src/score.rs` | Blast score computation |
| `rust/crates/codeguardian-blast/src/recommendation.rs` | Proceed, review, or block |

### Block B-033 — Sandbox Crate

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-sandbox/Cargo.toml` | Sandbox crate metadata |
| `rust/crates/codeguardian-sandbox/src/lib.rs` | Sandbox crate entry |
| `rust/crates/codeguardian-sandbox/src/backend.rs` | SandboxBackend trait |
| `rust/crates/codeguardian-sandbox/src/quotas.rs` | Resource limit enforcement |
| `rust/crates/codeguardian-sandbox/src/network.rs` | Network isolation rules |

### Block B-034 — Sandbox Backends

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-sandbox/src/bubblewrap.rs` | Bubblewrap backend (v1 Linux default) |
| `rust/crates/codeguardian-sandbox/src/docker.rs` | Docker backend (v1 fallback) |
| `rust/crates/codeguardian-sandbox/src/seatbelt.rs` | Seatbelt backend (stub in v1) |
| `rust/crates/codeguardian-sandbox/src/firecracker.rs` | Firecracker backend (stub in v1) |
| `rust/crates/codeguardian-sandbox/src/pool.rs` | Warm container pool |

### Block B-035 — Audit and Policy Crates

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-audit/Cargo.toml` | Audit crate metadata |
| `rust/crates/codeguardian-audit/src/lib.rs` | Audit crate entry |
| `rust/crates/codeguardian-audit/src/writer.rs` | Append-only writer |
| `rust/crates/codeguardian-audit/src/hash_chain.rs` | Hash chain construction |
| `rust/crates/codeguardian-audit/src/verify.rs` | Chain verification |

### Block B-036 — Audit Export, Policy Crate, and PyO3 Bindings

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-audit/src/export.rs` | Export formats |
| `rust/crates/codeguardian-policy/Cargo.toml` | Policy crate metadata |
| `rust/crates/codeguardian-policy/src/lib.rs` | Policy crate entry |
| `rust/crates/codeguardian-policy/src/sandbox_policy.rs` | Sandbox policy enforcement |
| `rust/crates/codeguardian-policy/src/plugin_permissions.rs` | Plugin permission enforcement |

### Block B-037 — Policy Continued and PyO3 Engine Bindings

| File | Purpose |
|---|---|
| `rust/crates/codeguardian-policy/src/resource_limits.rs` | Resource limit enforcement |
| `rust/crates/codeguardian-pyo3/src/blast.rs` | Blast engine bindings |
| `rust/crates/codeguardian-pyo3/src/policy.rs` | Policy engine bindings |
| `tests/unit/rust/test_blast.py` | Blast engine tests |
| `tests/unit/rust/test_sandbox.py` | Sandbox tests |
| `tests/unit/rust/test_audit.py` | Audit tests |

**Phase boundary test:**
- Isolation: `cargo test --workspace`
- Chain: `pytest tests/`
- Integration: parse a repository, compute blast radius, write an audit entry, verify the hash chain

---

## 13. Phase 8 — Providers

Repository providers, model providers, the apply provider, and the Python sandbox backends.

### Block B-038 — Repository Providers

| File | Purpose |
|---|---|
| `python/codeguardian/core/providers/__init__.py` | Provider package init |
| `python/codeguardian/core/providers/local_repository.py` | Local filesystem provider |
| `python/codeguardian/core/providers/github_repository.py` | GitHub provider |
| `python/codeguardian/core/providers/gitlab_repository.py` | GitLab provider |
| `python/codeguardian/core/providers/apply_provider.py` | Apply provider (consent-gated) |

### Block B-039 — Model Providers

| File | Purpose |
|---|---|
| `python/codeguardian/core/providers/anthropic_model.py` | Anthropic provider |
| `python/codeguardian/core/providers/openai_model.py` | OpenAI provider |
| `python/codeguardian/core/providers/deepseek_model.py` | DeepSeek provider |
| `python/codeguardian/core/providers/openai_compatible.py` | OpenAI-compatible provider |
| `python/codeguardian/core/providers/model_registry.py` | Discovery-driven model routing |
| `python/codeguardian/core/providers/fallback_router.py` | Role-based fallback router |
| `python/codeguardian/core/providers/metadata.json` | Model metadata cache |
| `python/codeguardian/core/providers/registry.json` | Role configuration |

### Block B-040 — Python Sandbox Backends

| File | Purpose |
|---|---|
| `python/codeguardian/core/sandbox/__init__.py` | Sandbox package init |
| `python/codeguardian/core/sandbox/backend_selector.py` | Backend chooser |
| `python/codeguardian/core/sandbox/bubblewrap_backend.py` | Bubblewrap (v1 Linux default) |
| `python/codeguardian/core/sandbox/docker_backend.py` | Docker (v1 fallback) |
| `python/codeguardian/core/sandbox/seatbelt_backend.py` | Seatbelt (stub in v1) |
| `python/codeguardian/core/sandbox/firecracker_backend.py` | Firecracker (stub in v1) |

### Block B-041 — Provider and Sandbox Contract Tests

| File | Purpose |
|---|---|
| `tests/contracts/__init__.py` | Contract test package init |
| `tests/contracts/test_repository_contract.py` | RepositoryProvider contract |
| `tests/contracts/test_apply_contract.py` | ApplyProvider contract |
| `tests/contracts/test_model_contract.py` | ModelProvider contract |
| `tests/contracts/test_sandbox_contract.py` | SandboxBackend contract |

**Phase boundary test:**
- Isolation: `pytest tests/contracts/ -v`
- Chain: `pytest tests/`
- Integration: clone a local repository, compute blast radius, run a Python file in the sandbox, and verify the audit chain

---

## 14. Phase 9 — Plugins

**Merged phase.** This phase replaces what was originally planned as Phase 9 (plugin metadata and discovery) plus Phase 9.5 (runtime grammar loading). It delivers a plugin system that can add a new programming language to the kernel without recompiling the binary, enforce plugin permissions at the Python level, isolate plugin hangs with timeouts, negotiate interface versions with N / N-1 compatibility, and prove plugin behavior through behavioral contract tests.

The complete design settlement is recorded in `docs/summaries/phase-9-design.md`. That document is the authoritative specification for this phase. This section is the build order that follows from it.

**Merged-scope note.** Some blocks in this phase group more than five files or fewer than four. That is intentional. The plugin infrastructure is one coherent unit, but it is too large to fit in a single block; the eight blocks below are the smallest coherent subdivisions that still produce a buildable intermediate state.

### Block B-042 — Plugin Manifest Schema Update

| File | Purpose |
|---|---|
| `schemas/plugin-manifest.json` | Schema v1.2 — adds `capabilities`, `blast_scope`, `kernel_extensible`, `grammar_path` |

This block runs first. The schema is the contract every subsequent block validates against.

### Block B-043 — Rust Kernel Runtime Grammar Loading

| File | Purpose |
|---|---|
| `rust/Cargo.toml` | Add `libloading` dependency and enable `tree-sitter`'s `loader` feature |
| `rust/crates/codeguardian-kernel/Cargo.toml` | Add `libloading` inheritance |
| `rust/crates/codeguardian-kernel/src/grammar_loader.rs` | New — runtime `.so` grammar loading with ABI check |
| `rust/crates/codeguardian-kernel/src/langs/mod.rs` | Rewrite — add runtime language registry and dispatch |
| `rust/crates/codeguardian-kernel/src/parser.rs` | Rewrite — accept `&dyn LanguageModule` instead of enum value |
| `rust/crates/codeguardian-kernel/src/lib.rs` | Rewrite — export grammar_loader module and new public functions |
| `rust/crates/codeguardian-pyo3/src/kernel.rs` | Rewrite — add `load_grammar` and `list_languages` PyO3 functions |

### Block B-044 — Python Plugin Infrastructure

| File | Purpose |
|---|---|
| `python/codeguardian/core/plugins/__init__.py` | Plugin package init, public surface |
| `python/codeguardian/core/plugins/manifest.py` | Manifest parser and validator against `plugin-manifest.json` |
| `python/codeguardian/core/plugins/versioning.py` | Interface version N / N-1 negotiation |
| `python/codeguardian/core/plugins/loader.py` | `PluginSource` protocol, `BundledSource`, `EntryPointSource`, unified discovery |
| `python/codeguardian/core/plugins/fault_barrier.py` | Exception isolation + per-type timeout |
| `python/codeguardian/core/plugins/permissions.py` | `sys.addaudithook` permission enforcement |
| `python/codeguardian/core/plugins/registry.py` | Central registry, plugin loading, contract test invocation |

Seven files.

### Block B-045 — Bundled Language Plugins

| File | Purpose |
|---|---|
| `python/codeguardian/plugins_bundled/__init__.py` | Bundled plugin package init |
| `python/codeguardian/plugins_bundled/languages/__init__.py` | Language plugin package init |
| `python/codeguardian/plugins_bundled/languages/python/plugin.py` | Python language plugin |
| `python/codeguardian/plugins_bundled/languages/typescript/plugin.py` | TypeScript language plugin |
| `python/codeguardian/plugins_bundled/languages/javascript/plugin.py` | JavaScript language plugin |
| `python/codeguardian/plugins_bundled/languages/java/plugin.py` | Java language plugin |
| `python/codeguardian/plugins_bundled/languages/go/plugin.py` | Go language plugin |
| `python/codeguardian/plugins_bundled/languages/rust/plugin.py` | Rust language plugin |
| `python/codeguardian/plugins_bundled/languages/c/plugin.py` | C language plugin |
| `python/codeguardian/plugins_bundled/languages/cpp/plugin.py` | C++ language plugin |

Ten files.

### Block B-046 — Bundled Tool Plugins

| File | Purpose |
|---|---|
| `python/codeguardian/plugins_bundled/tools/__init__.py` | Tool plugin package init |
| `python/codeguardian/plugins_bundled/tools/ast_grep/plugin.py` | ast-grep subprocess wrapper |
| `python/codeguardian/plugins_bundled/tools/code_analysis/plugin.py` | In-process structural analysis |

Three files.

### Block B-047 — Bundled Reporter Plugin

| File | Purpose |
|---|---|
| `python/codeguardian/plugins_bundled/reporters/__init__.py` | Reporter plugin package init |
| `python/codeguardian/plugins_bundled/reporters/sarif_reporter/plugin.py` | SARIF 2.1.0 reporter |

Two files.

### Block B-048 — Behavioral Contract Tests

| File | Purpose |
|---|---|
| `tests/contracts/test_language_contract.py` | Behavioral assertions for every language plugin |
| `tests/contracts/test_tool_contract.py` | Behavioral assertions for every tool plugin |
| `tests/contracts/test_verifier_contract.py` | Verifier contract via fake test verifier |
| `tests/contracts/test_reporter_contract.py` | Behavioral assertions for every reporter plugin |

Four files.

### Block B-049 — Integration Tests

| File | Purpose |
|---|---|
| `tests/integration/test_plugin_loading.py` | Full discovery path: bundled + entry-point sources, fault isolation, contract test gating |
| `tests/integration/test_dynamic_grammar_loading.py` | Runtime `.so` grammar loading end to end |

Two files.

**Phase boundary test:**
- Isolation: `pytest tests/contracts/test_language_contract.py tests/contracts/test_tool_contract.py tests/contracts/test_reporter_contract.py tests/integration/test_plugin_loading.py tests/integration/test_dynamic_grammar_loading.py -v`
- Chain: `pytest tests/`
- Integration: install a bundled plugin, discover it, call a tool, produce a SARIF report from a real run, and verify a runtime-loaded grammar parses a file

**Phase 9 total: 8 blocks, 36 files.**

**What Phase 9 does not deliver (documented residuals):**

| Residual | Phase that fixes it |
|---|---|
| Permission enforcement against C extensions | Phase 13+ (WASM or OS capability model) |
| Plugin process crash isolation | Phase 13 |
| End-to-end pipeline proof of plugins | Phase 11 + Phase 13 |
| MCP dynamic tool discovery | Phase 15 |
| User-facing plugin CLI | Phase 14 |

---

## 15. Phase 10 — Prompts

### Block B-050 — All Prompt Files

| File | Purpose |
|---|---|
| `prompts/analyst/v1.0.0.md` | Analyst prompt |
| `prompts/tester/v1.0.0.md` | Tester prompt |
| `prompts/writer/v1.0.0.md` | Writer prompt |
| `prompts/correctness_verifier/v1.0.0.md` | Correctness verifier prompt |
| `prompts/security_verifier/v1.0.0.md` | Security verifier prompt |
| `prompts/contract_verifier/v1.0.0.md` | Contract verifier prompt |
| `prompts/skill_curator/v1.0.0.md` | Skill curator prompt |

**Phase boundary test:**
- Isolation: every prompt renders with test variables
- Chain: `pytest tests/`
- Integration: load and render every prompt through the same code path

---

## 16. Phase 11 — Agents

Recon agent, blast radius agent, analyst, tester, writer, and the three verifiers.

### Block B-051 — Deterministic Agents

| File | Purpose |
|---|---|
| `python/codeguardian/core/agents/__init__.py` | Agent package init |
| `python/codeguardian/core/agents/recon.py` | Recon agent (deterministic) |
| `python/codeguardian/core/agents/blast.py` | Blast radius agent (deterministic) |
| `python/codeguardian/core/agents/analyst.py` | Analyst agent |
| `python/codeguardian/core/agents/tester.py` | Tester agent |

### Block B-052 — Writer and Verifiers

| File | Purpose |
|---|---|
| `python/codeguardian/core/agents/writer.py` | Writer agent |
| `python/codeguardian/core/agents/correctness_verifier.py` | Correctness verifier |
| `python/codeguardian/core/agents/security_verifier.py` | Security verifier |
| `python/codeguardian/core/agents/contract_verifier.py` | Contract verifier |
| `python/codeguardian/core/agents/skill_curator.py` | Skill curator |

### Block B-053 — Agent Tests

| File | Purpose |
|---|---|
| `tests/unit/core/test_agents.py` | Unit tests for each agent |
| `tests/e2e/__init__.py` | E2E test package init |
| `tests/e2e/test_blast_radius.py` | Blast radius accuracy tests |

**Phase boundary test:**
- Isolation: `pytest tests/unit/core/test_agents.py tests/e2e/test_blast_radius.py -v`
- Chain: `pytest tests/`
- Integration: run the recon agent against a fixture repository and verify recon.json validates against the schema

---

## 17. Phase 12 — Skills Module v2

**Merged and expanded phase.** This phase replaces the original Phase 12 settlement — a flat hybrid retriever over Markdown, six files, two blocks — with a six-layer lifecycle-managed procedural memory system: 27 planned files across six blocks, plus two verification-time Rule 1 escalations. The design settlement is recorded in `docs/summaries/Phase_12.md` Part II. That document is the authoritative specification for this phase.

**Why the expansion.** The 2026 research literature showed that the flat design degrades silently at scale. Implicit skill routing — letting the agent choose while it works — collapses from 73.6% recall at zero distractors to 27.4% at 1,000 distractors, with 51.6% of turns loading nothing at all. Dependency-aware traversal measurably improves reward and reduces tokens. Skill libraries are the highest attack-success vector in production (69.4%). The v2 design adds a typed skill graph, a four-stage retrieval chain with fallbacks, a separate negative-knowledge tier, a governance gate, and a security layer — all additive, all flag-gated, all derived and rebuildable.

**Totals.** 6 blocks, 27 planned files, plus 2 verification-time Rule 1 escalations. All six blocks are within the four-to-five-file range, so the Phase 9 merged-scope exception does not apply here. The two escalations are recorded in Block B-057 (where they were discovered) for audit trail purposes only.

### Block B-054 — Foundation

| File | Purpose |
|---|---|
| `python/codeguardian/core/skills/types.py` | Frozen dataclasses: `SkillNode`, `SkillEdge`, `EdgeKind`, `RetrievalBundle`, `RetrievalItem`, `NegativeRecord`, `AdmissionVerdict`, `ProvenancePin`, `ProjectCard` |
| `schemas/skill.json` | Schema v1.1 — six new optional fields (`prerequisites`, `provides`, `consumes`, `supersedes`, `provenance`, `permission_manifest`); state enum expanded to include `trial`, `stable`, `retired`; existing six required fields untouched |
| `python/codeguardian/core/config/defaults.py` | 16 new `DEFAULT_SKILLS_*` constants; every feature flag defaults `false` |
| `python/codeguardian/core/config/schema.py` | `SkillsConfig` dataclass plus `_skills_from_dict` validation; wired into `Config` and `validate` |
| `python/codeguardian/core/storage/migrations/005_skill_graph.sql` | Creates `skill_graph_nodes`, `skill_graph_edges`, `negative_knowledge`, `skill_provenance`, `skill_admission_log`. `IF NOT EXISTS` throughout. No `ALTER` on existing tables. |

**Block boundary test:** module imports; `schemas/skill.json` validates as draft 2020-12; every existing example `SKILL.md` validates against v1.1 without edit; migration `005` applies on a fresh database and creates the five tables; config validates with and without the `[skills]` table.

### Block B-055 — Storage Primitives

| File | Purpose |
|---|---|
| `python/codeguardian/core/skills/provenance.py` | Build, persist, load, verify `ProvenancePin` records |
| `python/codeguardian/core/skills/security.py` | Admission scanner (regex + Unicode codepoint checks); permission intersection at invocation; audit-hook extension |
| `python/codeguardian/core/skills/negative.py` | Typed failure record CRUD; adopt/reject protocol; forgetting curve; per-skill cap |
| `python/codeguardian/core/skills/graph.py` | Deterministic frontmatter-to-edges builder; cycle detection; semantic edge threshold |
| `python/codeguardian/core/skills/graph_store.py` | CRUD for `skill_graph_nodes` and `skill_graph_edges`; `drop_and_rebuild` from Markdown directory |

**Block boundary test:** each module imports; provenance round-trips through the DB; scanner blocks every documented pattern (prompt injection, invisible Unicode, shell substitution, exfiltration verb targeting a URL) and warns on every documented suspicion (external URL, conditional instruction, long line, base64); negative CRUD works and decay applies; graph builder produces deterministic edge IDs; rebuild from a real Markdown directory populates the tables.

### Block B-056 — Retrieval Pipeline

| File | Purpose |
|---|---|
| `python/codeguardian/core/skills/ppr.py` | Reverse-weighted Personalized PageRank, bounded hops, hard timeout, deterministic output |
| `python/codeguardian/core/skills/hydrator.py` | Budget-aware hydration; prerequisite-before-dependent ordering; truncation marker with strategy |
| `python/codeguardian/core/skills/reranker.py` | Optional local MiniLM cross-encoder; flag-gated; timeout-bounded; degrades to passthrough on any failure |
| `python/codeguardian/core/skills/retrieval.py` | Public `retrieve_for_prompt` entry; five-stage orchestration (project filter, seed, PPR, rerank, hydrate) with fallbacks at every stage; flag-off produces byte-identical output to v1 |
| `python/codeguardian/core/skills/evolver.py` | Shadow-sidecar graph evolution from `agent_calls` traces; explicit promotion; discard |

**Block boundary test:** PPR propagates score from dependents to prerequisites (not the reverse); hydrator respects budget and priority order; reranker degrades on missing model; retrieval pipeline with all flags off produces byte-identical output to the v1 `SkillRetriever`; evolver candidate writes never touch the serving graph.

### Block B-057 — Governance and Wiring

| File | Purpose |
|---|---|
| `python/codeguardian/core/skills/governor.py` | Admission gate (security scan, strict warning promotion, eval score, dedupe, active cap); lifecycle state machine (draft → trial → active → stable → retired, with v1 alias handling for stale and archived); fitness retirement |
| `python/codeguardian/core/skills/library.py` | Add `governor()`, `negative()`, `graph()`, `evolver()`, `retrieval()` accessors and `set_skill_state`; route `add_skill` through admission when `admission_strict` is on; existing v1 methods preserve their signatures and behavior |
| `python/codeguardian/core/skills/indexer.py` | Add `rebuild_graph()` and `apply_forgetting_curve()`; existing `rebuild_missing_embeddings` and `decay_stale_skills` unchanged |
| `python/codeguardian/core/skills/__init__.py` | Export 19 public names |

**Verification-time Rule 1 escalations.** During Block B-057 verification, two pre-existing bugs surfaced and were fixed. Both are recorded in `BUILD_STATE.md` under Phase 12 v2:

| File | Nature |
|---|---|
| `python/codeguardian/core/storage/skill_store.py` | `_upsert_skill_row` was DELETE-then-INSERT, which failed the `skill_feedback.skill_name` foreign key once a skill had any feedback. Changed to UPDATE-when-exists. The same fix covers `promote_skill`, `archive_skill`, and `remove`. Pre-existing Phase 3 bug exposed by `record_load_outcome`. |
| `python/codeguardian/core/storage/migrations/006_skill_states.sql` | The `skills.state` CHECK constraint from migration 001 could not accept `trial`, `stable`, `retired`. SQLite cannot ALTER a CHECK constraint, so the migration rebuilds the table with rowids preserved and FTS rebuilt. Foreign key enforcement is disabled for the duration and restored to its previous value at the end. Forward-only, idempotent. |

**Block boundary test:** governor admission accepts clean skills and rejects malicious bodies, strict-warning findings, low eval scores, duplicate descriptions, and over-cap admissions; state transitions honor the state machine (legal transitions succeed, illegal transitions return `False`); retirement fires below the fitness floor after the minimum run count; library accessors return cached singleton instances; indexer's new methods handle missing sources gracefully; package `__init__` exports every name.

### Block B-058 — Tests Part 1

| File | Purpose |
|---|---|
| `tests/unit/core/test_skill_graph.py` | Builder determinism; edge taxonomy; missing-target warnings; semantic threshold; cycle detection |
| `tests/unit/core/test_ppr.py` | Seed handling; hop bounds; direction correctness; capability filtering; timeout non-raise; deterministic ordering |
| `tests/unit/core/test_retrieval_pipeline.py` | Flag-off byte-identical delegation; empty-library `threshold_empty`; draft filtering; stage recording; project filter narrowing; reranker passthrough |
| `tests/unit/core/test_hydrator.py` | Budget enforcement; priority order; truncation strategy labels; missing-body handling; custom token counters |

**Block boundary test:** `pytest tests/unit/core/test_skill_graph.py tests/unit/core/test_ppr.py tests/unit/core/test_retrieval_pipeline.py tests/unit/core/test_hydrator.py -v`

### Block B-059 — Tests Part 2

| File | Purpose |
|---|---|
| `tests/unit/core/test_negative.py` | CRUD; adopt/reject; forgetting curve; per-skill cap; provenance round-trip |
| `tests/unit/core/test_governor.py` | Every admission rejection path; every legal transition; state aliases; `record_load_outcome` lifecycle advancement; retirement |
| `tests/unit/core/test_skill_security.py` | Every block pattern; every warning pattern; permission intersection; `skill_scope` enforcement under real file operations; audit-hook idempotence |
| `tests/unit/core/test_evolver.py` | Sidecar round-trip; shadow isolation (candidates never touch the serving graph until promotion); promotion weight threshold; partial promotion; existing-node preservation |

**Phase boundary test:**
- Isolation: `pytest tests/unit/core/test_skill_graph.py tests/unit/core/test_ppr.py tests/unit/core/test_retrieval_pipeline.py tests/unit/core/test_hydrator.py tests/unit/core/test_negative.py tests/unit/core/test_governor.py tests/unit/core/test_skill_security.py tests/unit/core/test_evolver.py -v`
- Chain: `PYTHONPATH=python python3 -m pytest tests/ -q` — 1547 passed, 14 skipped, 7 xfailed, 5 xpassed
- `ruff check python/codeguardian/ tests/` — `All checks passed!`
- Integration: `library.retrieval().retrieve(...)` returns a `RetrievalBundle` with the correct stages recorded; `library.governor().admit(...)` rejects malicious bodies; graph rebuild from a real directory produces the expected node and edge counts; flag-off equals v1 byte-identically

**Phase 12 v2 total: 6 blocks, 27 planned files, 2 verification-time Rule 1 escalations, 29 files touched total.**

**What Phase 12 v2 does not deliver (documented residuals):**

| Residual | Target phase |
|---|---|
| Agentic multi-hop retrieval (SkillGATE-style) | Future |
| WASM-sandboxed skill execution | Future |
| Cross-repo skill transfer / per-repo scoped skills | Phase 13+ |
| Reranker proving itself on real workloads | Phase 13 |
| Dependency version and test framework filter in Stage 0 | Phase 13 |
| Fitness `−λ·cost` term (needs per-skill cost column) | Future |
| Evolver shadow tables (v2 uses a sidecar JSON file) | Phase 13+ |
| Automatic negative-knowledge decay (v2 is manual) | Phase 13 scheduler |
| Richer provenance evidence (JSON blob vs reconstructed columns) | Future |

---

## 18. Phase 13 — Orchestrator

### Block B-060 — Orchestrator Core

| File | Purpose |
|---|---|
| `python/codeguardian/core/orchestrator/__init__.py` | Orchestrator package init |
| `python/codeguardian/core/orchestrator/phase_gates.py` | Phase entry and exit conditions |
| `python/codeguardian/core/orchestrator/consent.py` | Plan approval and apply consent |
| `python/codeguardian/core/orchestrator/verification_prompt.py` | Per-run verification prompt |
| `python/codeguardian/core/orchestrator/checkpointing.py` | Resume from last checkpoint |

### Block B-061 — Orchestrator Implementation

| File | Purpose |
|---|---|
| `python/codeguardian/core/orchestrator/langgraph_orchestrator.py` | Full pipeline implementation |

### Block B-062 — Telemetry

| File | Purpose |
|---|---|
| `python/codeguardian/core/telemetry/__init__.py` | Telemetry package init |
| `python/codeguardian/core/telemetry/metrics.py` | Metrics collection |
| `python/codeguardian/core/telemetry/tracing.py` | LangSmith trace correlation |
| `python/codeguardian/core/telemetry/langsmith.py` | LangSmith integration |

### Block B-063 — Orchestrator Tests

| File | Purpose |
|---|---|
| `tests/unit/core/test_orchestrator.py` | Orchestrator unit tests |
| `tests/unit/core/test_phase_gates.py` | Phase gate tests |
| `tests/unit/core/test_checkpointing.py` | Checkpoint and resume tests |
| `tests/unit/core/test_consent.py` | Consent gate tests |
| `tests/unit/core/test_telemetry.py` | Telemetry tests |

**Phase boundary test:**
- Isolation: `pytest tests/unit/core/ -v`
- Chain: `pytest tests/`
- Integration: run the full pipeline on a fixture repository, kill the process mid-run, resume, and verify the state is consistent

**Phase 13 must build the orchestrator as a phase graph, not a hardcoded sequence.** This is the modularity-audit §7 recommendation. If the orchestrator is hardcoded as an eight-phase pipeline, v2 (greenfield, upgrade) will require a full pipeline refactor. If it interprets a `PhaseGraph` object, v2 adds new graph definitions only.

---

## 19. Phase 14 — UIs (TUI, VS Code, Daemon)

**Phase 14 status: COMPLETE (2026-12-05).** Shipped as a native Rust CLI
(`cg` / `codeguardian`) plus the headless Python daemon and the Rust Ratatui
TUI, not the Python CLI package this section originally specified. Blocks
B-067 and B-068 (VS Code extension) were **dropped from Phase 14 by user
decision** and are deferred post-project. The TUI visual upgrade is likewise
deferred. See the Phase 14 closure section in `BUILD_STATE.md` for the
delivered surface, the seven Rule 1 escalations, and the deferred register.


**Architectural shift.** The user interface is decoupled into three parts: a headless Python daemon, a Rust TUI (Terminal User Interface), and a VS Code extension. All three communicate over a local JSON-RPC/WebSocket connection. This ensures the engine never blocks the UI, and the TUI can achieve high-performance, 60fps animations (using `ratatui` and `tachyonfx`) without the overhead of a Node.js or Python TUI runtime.

### Block B-064 — Headless Daemon and RPC
| File | Purpose |
|---|---|
| `python/codeguardian/cli/__init__.py` | CLI package init |
| `python/codeguardian/cli/main.py` | Entry point (`codeguardian`) supporting daemon, headless, and TUI modes |
| `python/codeguardian/cli/daemon.py` | Headless JSON-RPC/WebSocket daemon |
| `python/codeguardian/cli/rpc.py` | Daemon RPC handlers and payload schemas |
| `python/codeguardian/cli/commands/__init__.py` | Command package init |

### Block B-065 — Rust TUI Skeleton
| File | Purpose |
|---|---|
| `rust/crates/codeguardian-tui/Cargo.toml` | TUI crate metadata |
| `rust/crates/codeguardian-tui/src/main.rs` | TUI entry point |
| `rust/crates/codeguardian-tui/src/app.rs` | TUI application state |
| `rust/crates/codeguardian-tui/src/rpc_client.rs` | WebSocket/JSON-RPC client to Python daemon |
| `rust/crates/codeguardian-tui/src/events.rs` | Keyboard/mouse event handling |

### Block B-066 — Rust TUI UI and Animations
| File | Purpose |
|---|---|
| `rust/crates/codeguardian-tui/src/ui/mod.rs` | UI module root |
| `rust/crates/codeguardian-tui/src/ui/layout.rs` | Cassowary-based layout for multi-pane dashboards |
| `rust/crates/codeguardian-tui/src/ui/widgets.rs` | Custom widgets (chat, progress, diff) |
| `rust/crates/codeguardian-tui/src/ui/animations.rs` | `tachyonfx` animation pipelines |
| `rust/crates/codeguardian-tui/src/ui/theme.rs` | Color palette and styling |

### Block B-067 — VS Code Extension Core
| File | Purpose |
|---|---|
| `vscode/package.json` | Extension manifest |
| `vscode/tsconfig.json` | TypeScript configuration |
| `vscode/src/extension.ts` | Extension activation and lifecycle |
| `vscode/src/rpc_client.ts` | WebSocket/JSON-RPC client to Python daemon |
| `vscode/src/state.ts` | Extension state management |

### Block B-068 — VS Code Extension UI Panels
| File | Purpose |
|---|---|
| `vscode/src/panels/RunPanel.ts` | Webview for running refactors |
| `vscode/src/panels/BlastRadiusPanel.ts` | Webview for blast radius visualization |
| `vscode/src/panels/DiffPanel.ts` | Webview for diff preview |
| `vscode/src/panels/StatusBar.ts` | Extension status bar item |
| `vscode/media/style.css` | Webview styling |

### Block B-069 — CLI Fallbacks and Headless Output
| File | Purpose |
|---|---|
| `python/codeguardian/cli/output/__init__.py` | Output package init |
| `python/codeguardian/cli/output/human.py` | Human-readable headless output |
| `python/codeguardian/cli/output/json.py` | JSON headless output |
| `python/codeguardian/cli/output/sarif.py` | SARIF output |
| `python/codeguardian/cli/commands/run.py` | `codeguardian run` (headless, CI) |

### Block B-070 — CLI Skill Commands and Integration Tests
| File | Purpose |
|---|---|
| `python/codeguardian/cli/commands/skill.py` | `codeguardian skill` (list, show, promote, retire, rejected, graph) |
| `tests/unit/cli/__init__.py` | CLI test package init |
| `tests/unit/cli/test_daemon.py` | Daemon and RPC tests |
| `tests/unit/cli/test_output.py` | Output format tests |
| `tests/integration/test_ui_daemon.py` | TUI and VS Code extension round trips to the daemon |

**Phase boundary test:**
- Isolation: `pytest tests/unit/cli/ -v` and `cargo test -p codeguardian-tui`
- Chain: `pytest tests/`
- Integration: launch the daemon, connect the Rust TUI and the VS Code extension, run a refactor, verify the daemon streams events to both clients, and verify headless mode outputs valid JSON and SARIF.

---

## 20. Phase 15 — MCP and Reporters

**Phase 15 status: COMPLETE (2026-12-07).** Delivered as an anti-corruption
boundary over the official MCP Python SDK plus four CodeGuardian policy layers
(session pool, namespaced catalog, host-allowlisted egress, result quarantine),
an outbound server whose tools route through the one daemon, and a reporter
package. `cg mcp` and `cg mcp --check` are the entry points. Blocks B-071
through B-075 are closed; the file list grew beyond the planned 17 because each
policy layer maps to a documented failure mode. See the Phase 15 closure
section in `BUILD_STATE.md` for the delivered surface, the six Rule 1
escalations, the working-tree regression incident, and the deferred register.


### Block B-071 — MCP Client

| File | Purpose |
|---|---|
| `python/codeguardian/core/mcp/__init__.py` | MCP package init |
| `python/codeguardian/core/mcp/client.py` | Dynamic MCP client |
| `python/codeguardian/core/mcp/transports.py` | stdio and streamable HTTP transports |

### Block B-072 — MCP Server

| File | Purpose |
|---|---|
| `python/codeguardian/core/mcp/server.py` | MCP server |
| `python/codeguardian/core/mcp/tools.py` | Exposed tool definitions |

### Block B-073 — Reporters

| File | Purpose |
|---|---|
| `python/codeguardian/core/reporting/__init__.py` | Reporting package init |
| `python/codeguardian/core/reporting/diff.py` | Diff generation |
| `python/codeguardian/core/reporting/pr_description.py` | PR and MR description |
| `python/codeguardian/core/reporting/blast_summary.py` | Blast radius summary |
| `python/codeguardian/core/reporting/run_summary.py` | Run summary |

### Block B-074 — Reporter Output Formats

| File | Purpose |
|---|---|
| `python/codeguardian/core/reporting/json_reporter.py` | JSON reporter |
| `python/codeguardian/core/reporting/sarif_reporter.py` | SARIF reporter |
| `python/codeguardian/core/reporting/markdown_reporter.py` | Markdown reporter |
| `tests/contracts/test_reporter_contract.py` | Reporter contract tests |

### Block B-075 — MCP Tests

| File | Purpose |
|---|---|
| `tests/contracts/test_mcp_client_contract.py` | MCP client contract |
| `tests/contracts/test_mcp_server_contract.py` | MCP server contract |
| `tests/integration/test_mcp_integration.py` | MCP end-to-end integration |

**Phase boundary test:**
- Isolation: `pytest tests/contracts/test_mcp_client_contract.py tests/contracts/test_mcp_server_contract.py tests/contracts/test_reporter_contract.py -v`
- Chain: `pytest tests/`
- Integration: a third-party MCP client calls CodeGuardian's refactor tool and receives a valid response

---

## 21. Phase 16 — Full Assembly

**Phase 16 status: COMPLETE, GATE NOT MET (2026-12-08).** Blocks B-076
through B-079 landed 53 files: a build subsystem that delegates freshness
to cargo and verifies the artifact, a cross-phase section registry covering
all 17 boundaries, keyless fixtures, and the Phase 0 configuration tail.
Test boundary 2060 passed / 14 skipped / 8 xfailed / 5 xpassed;
`cli_gate.sh` 13/0; `integration_phase.py` 17/17.

**Section 21's gate is not satisfied.** The pipeline reaches `blast` and
seals a hash-valid audit chain, but the analyst slot cannot read
`prompts/_base/v1.0.0.md` under `build_default_daemon`'s permission scope,
so no diff is produced through the daemon path. Recorded as G-35 with the
verbatim error in `BUILD_STATE.md`. The engine's own diff production is
proven by `sandtest/`; the daemon path is not.


### Block B-076 — Entry Point and Scripts

| File | Purpose |
|---|---|
| `python/codeguardian/__main__.py` | `python -m codeguardian` entry point |
| `scripts/build_rust.py` | Rust crate build script |
| `scripts/build_pyo3.py` | PyO3 bindings build script |
| `scripts/build_docs.py` | Documentation build script |
| `scripts/package.py` | Distribution packaging script |

### Block B-077 — Release and Migration Scripts

| File | Purpose |
|---|---|
| `scripts/release.py` | Release automation |
| `scripts/benchmark.py` | Performance benchmark runner |
| `scripts/migrate.py` | Schema migration runner |
| `scripts/validate_schemas.py` | Schema validation script |
| `scripts/integration_phase.py` | Cross-phase integration script |

### Block B-078 — End-to-End Tests and Fixtures

| File | Purpose |
|---|---|
| `tests/__init__.py` | Test package init |
| `tests/conftest.py` | Shared test fixtures |
| `tests/fixtures/__init__.py` | Fixture package init |
| `tests/fixtures/repositories.py` | Repository fixtures |
| `tests/fixtures/models.py` | Model fixtures |
| `tests/fixtures/sandboxes.py` | Sandbox fixtures |
| `tests/e2e/test_full_pipeline.py` | Full pipeline E2E test |
| `tests/e2e/test_legacy_refactor.py` | Legacy refactor E2E test |

**Phase boundary test:**
- Isolation: `pytest tests/e2e/ -v`
- Chain: `pytest tests/`
- Integration: the full pipeline runs against every fixture repository and produces a valid diff, a PR description, and a hash-valid audit log

---

## 22. Cumulative Phase Integration

At each phase boundary, the integration script covers every phase completed so far.

| Phase Boundary | Integration Covers |
|---|---|
| Phase 0 | File presence, toolchain reachability |
| Phase 1 | Package import, error taxonomy, retry engine, redaction, config load and validate |
| Phase 2 | Every schema validates against the meta-schema |
| Phase 3 | Storage read and write, SQLite WAL, cache hit and miss, skill store round trip |
| Phase 4 | Every Protocol imports, a dummy satisfies static type checking |
| Phase 5 | Python to Rust round trip through both bridges |
| Phase 6 | Parse a repository, build the CPG, run a query |
| Phase 7 | Blast radius computation, sandbox execute, audit hash chain |
| Phase 8 | Clone a local repo, call a model provider stub, run a Python file in the sandbox |
| Phase 9 | Discover every bundled plugin, call a tool, produce a SARIF report, load a runtime grammar, enforce a permission |
| Phase 10 | Render every prompt through one code path |
| Phase 11 | Run recon, blast, analyst, tester, writer against a fixture |
| Phase 12 | Store a skill, retrieve it, rebuild the index, admit and reject through the governor, adopt and reject a negative record |
| Phase 13 | Full pipeline with checkpoint and resume |
| Phase 14 | Daemon RPC round trip, TUI and VS Code connections, headless command execution |
| Phase 15 | MCP client and server round trip, every reporter format |
| Phase 16 | Full pipeline on every fixture, every artifact validates |

The integration script lives at `scripts/integration_phase.py` and is written at B-077. Until then, each phase boundary runs its integration steps manually.

---

## 23. The Rule

> **One phase at a time. Write every file once. Test at the phase boundary. Never rewrite a file that has already passed. Commit only when the phase is green.**

---

## 24. Summary

| Phase | Blocks | Files |
|---|---|---|
| Phase 0 — Scaffold | 9 | 45 |
| Phase 1 — Foundation | 4 | 19 |
| Phase 2 — Schemas | 3 | 14 |
| Phase 3 — Storage | 3 | 12 |
| Phase 4 — Code Interfaces | 3 | 14 |
| Phase 5 — Bridges | 3 | 11 |
| Phase 6 — Rust Kernel | 5 | 14 |
| Phase 7 — Rust Engines | 7 | 31 |
| Phase 8 — Providers | 4 | 20 |
| Phase 9 — Plugins (merged) | 8 | 36 |
| Phase 10 — Prompts | 1 | 7 |
| Phase 11 — Agents | 3 | 10 |
| **Phase 12 — Skills Module v2** | **6** | **29** |
| Phase 13 — Orchestrator | 4 | 14 |
| Phase 14 — UIs (TUI, VS Code, Daemon) | 7 | 35 |
| Phase 15 — MCP and Reporters | 5 | 17 |
| Phase 16 — Full Assembly | 3 | 18 |
| **Total** | **80** | **346** |

80 blocks. Every block groups four or five files, except Phase 9 where the merged scope requires two larger blocks and one smaller block. Phase 12's blocks are all within the four-to-five range. Every phase ends with three tests. Every phase re-runs the integration from Phase 0 forward.

**Change from the previous version.**

*Phase 9 growth (2026-10-19).* Phase 9 grew from 6 blocks / 25 files to 8 blocks / 36 files. The originally-planned Phase 9.5 (runtime grammar loading) was merged into Phase 9. Total block count rose from 74 to 76. Total file count rose from 304 to 315.

*Phase 12 v2 growth (2026-11-06).* Phase 12 grew from 2 blocks / 6 files to 6 blocks / 29 files. The originally-planned Phase 12 (a flat hybrid retriever over Markdown) was replaced with a six-layer lifecycle-managed procedural memory system after the 2026 research literature showed the flat design degrades silently at scale — implicit routing collapses from 73.6% to 27.4% recall at 1,000 distractors, and skill libraries are the highest attack-success vector in production at 69.4%. The expansion adds a typed skill graph, a four-stage retrieval chain with fallbacks, a separate negative-knowledge tier, a governance gate, and a security layer. Total block count rose from 76 to 80. Total file count rose from 315 to 338.

*Phase 14 UI architecture shift (2026-11-08).* Phase 14 transitioned from a standard Python CLI (7 blocks / 27 files) to a decoupled architecture: a headless Python Daemon, a high-performance Rust TUI (using `ratatui` and `tachyonfx`), and a VS Code Extension. Phase 14 remains 7 blocks but grew from 27 to 35 files to support the multi-language frontends and their tests. Total file count rose from 338 to 346.

Because Phase 12 gained four blocks, all subsequent phases were renumbered: Phase 13 shifted from B-056–B-059 to B-060–B-063; Phase 14 from B-060–B-066 to B-064–B-070; Phase 15 from B-067–B-071 to B-071–B-075; Phase 16 from B-072–B-074 to B-076–B-078. `BUILD_STATE.md` was written before this renumbering and its Phase 13 section still references the old B-056–B-059 range; a follow-up edit to that file will bring it into sync.

The full Phase 12 v2 rationale, the six-layer architecture, the four-stage decision chain, the five safety rules, and the complete residual inventory are recorded in `docs/summaries/Phase_12.md` Part II.

---

## 25. Related Documents

- `docs/summaries/phase-9-design.md` — the complete Phase 9 design settlement (the seven weaknesses, the eight blocks, the exact file list, the behavioral assertions, the audit hook event table, the version negotiation rules, the three explicit residuals)
- `docs/summaries/Phase_12.md` — the Phase 12 v2 design settlement (Part I preserves the superseded v1 settlement; Part II is the authoritative spec for the six-layer procedural memory system: the six layers, the four-stage decision chain, the Recon/Blast integration, the five safety rules, the two Rule 1 escalations, the complete decision log, and the twenty references)
- `docs/04-architecture.md` — what each phase builds
- `docs/05-data-model.md` — schemas each phase produces or consumes
- `docs/06-api-contracts.md` — interfaces each phase implements
- `docs/08-repository-structure.md` — where each file lives
- `docs/08A-module-relationships.md` — how phases depend on each other
- `docs/10-testing-cicd-deployment.md` — how the phase boundary tests run in CI
- `skills.md` — the operating manual for the agent executing this plan
