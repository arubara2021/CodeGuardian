# System Architecture Overview

CodeGuardian is an autonomous code-refactoring agent built to operate safely on legacy codebases. The central architectural guarantee is that no code is modified without explicit user consent, and no refactor is certified without deterministic proof of safety. To achieve this, the system is not a monolithic script. It is a hybrid, multi-tiered engine that separates structural understanding, semantic synthesis, and deterministic verification.

This document provides a comprehensive architectural overview of the entire system. It details the three foundational layers (Rust kernel, Python engine, model layer), the eleven-slot execution pipeline, the bridging mechanisms that connect the layers, and the strict boundaries that enforce safety.

## 1. Architectural Principles

Every design decision in CodeGuardian is governed by ten foundational principles. If a feature, integration, or refactor conflicts with these principles, the principle wins.

| # | Principle | Architectural Consequence |
|---|---|---|
| **P1** | **Safety before speed.** | Nothing touches real code without consent. Nothing runs outside the sandbox. No exception. |
| **P2** | **Understanding before action.** | Reconnaissance and blast radius analysis are mandatory. No refactor phase executes without them. |
| **P3** | **Isolation by default.** | Untrusted code runs in a separate process, in a separate sandbox. Trusted code runs in-process. |
| **P4** | **Interfaces over implementations.** | The core never imports a concrete plugin. Every component is defined by an abstract interface. |
| **P5** | **Evidence over assertion.** | Every fact carries a file and line reference. Every run produces a tamper-evident audit entry. |
| **P6** | **Independence in verification.** | A verifier never sees the original code or the writer's reasoning. |
| **P7** | **Locality of change.** | A change to one module does not require changes to unrelated modules. |
| **P8** | **Language follows property.** | Rust where memory safety and determinism are required. Python where AI ecosystem and iteration speed are required. |
| **P9** | **Never restart.** | Every phase is checkpointed. A run resumes from the last successful checkpoint after any failure. |
| **P10**| **Consent at every boundary.** | The user approves the plan before execution. The user approves the change before apply. |

## 2. The Three Layers

CodeGuardian is split into three distinct, interoperating layers. This separation is deliberate. Language models are stochastic and prone to hallucination. The pipeline must be deterministic and verifiable. By separating the concerns, the system can leverage the flexibility of LLMs for semantic reasoning while relying on compiled code for structural analysis and safety enforcement.

### 2.1 The Native Rust Kernel

The Rust kernel is the structural foundation of the system. It is responsible for anything that requires deterministic execution, high performance, or memory safety.

The kernel does not know anything about language models, prompts, or user interfaces. It operates entirely on code structure. Its primary responsibilities include:
- Building the Code Property Graph (CPG).
- Computing the blast radius of a target function.
- Enforcing sandbox resource limits.
- Writing the hash-chained audit log.

Because it is written in Rust, the kernel guarantees memory safety when parsing untrusted source code. It also guarantees deterministic outputs, ensuring that the same repository at the same commit will always produce the exact same structural graph.

### 2.2 The Python Engine

The Python engine is the orchestrator. It controls the state machine, manages the pipeline, and handles all interactions with external systems (like LLM providers and Git repositories).

Python was chosen because the AI ecosystem is Python-first. Iteration speed on prompts and model routing matters more than raw execution speed. The Python engine is responsible for:
- Managing the eleven-slot pipeline.
- Constructing prompts and calling language models.
- Enforcing phase gates and consent boundaries.
- Routing models based on capabilities and cost.
- Parsing and validating model outputs against strict JSON schemas.

### 2.3 The Model Layer

The model layer is a provider-agnostic abstraction. CodeGuardian does not depend on any specific vendor. It treats cloud APIs (OpenAI, Anthropic, DeepSeek) and local runtimes (Ollama, llama.cpp, vLLM) identically.

Every language model call in the system passes through a single `ModelProvider` interface. This allows the pipeline to swap models dynamically, route tasks to different models based on cost or capability, and enforce cross-family independence for verification.

## 3. The Boundary Bridges

Connecting a Python orchestrator to a Rust kernel requires a bridge. CodeGuardian uses two distinct bridge technologies, chosen based on the trust level and performance requirements of the specific operation.

### 3.1 PyO3 (In-Process Bridge)

The PyO3 bridge provides direct, in-process communication between Python and Rust. It is used for operations that are trusted, high-volume, and latency-sensitive.

When the Python engine needs to build a CPG or query a caller graph, it calls into the Rust extension directly. There is no subprocess, no network hop, and no serialization overhead beyond the immediate function call.

The primary component exposed over this bridge is the `PyCPG` class. The Rust kernel holds the deserialized Code Property Graph in memory, and Python holds a reference to it. Python can then issue multiple queries (e.g., `callers_of`, `callees_of`, `function_source`) without paying the cost of re-deserializing the graph on every call.

```rust
// rust/crates/codeguardian-pyo3/src/kernel.rs
#[pyclass(module = "codeguardian._native", name = "PyCPG")]
pub struct PyCPG {
    graph: CodePropertyGraph,
}
```

If the native extension is not built, the `PyO3Bridge` raises a typed `SYS_NOT_IMPLEMENTED` error, ensuring the pipeline fails gracefully rather than crashing with an unhandled import error.

### 3.2 JSON-RPC (Out-of-Process Bridge)

The JSON-RPC bridge provides isolated, out-of-process communication. It is used for operations that involve untrusted code or require absolute tamper-evidence.

When the Python engine needs to run tests in a sandbox or write to the audit log, it communicates with a separate Rust daemon (`codeguardian-rpcd`) over standard input and output using line-delimited JSON-RPC 2.0.

```python
# python/codeguardian/core/bridges/jsonrpc_bridge.py
class JSONRPCBridge:
    def __init__(self, command: Sequence[str], *, cwd: Path | None = None) -> None:
        self._command = list(command)
        # ...
```

This out-of-process boundary is critical. If a malicious repository exploits a vulnerability in the Python process, it cannot bypass the audit log or the sandbox isolation, because those components live in a completely separate OS process managed by Rust.

The Rust daemon (`rpcd`) handles requests like `sandbox.create`, `sandbox.execute`, `audit.write`, and `audit.verify`. It translates JSON parameters into typed Rust structs and executes the requested operation.

## 4. The Code Property Graph (CPG)

The Code Property Graph is the heart of the structural analysis. It is not a simple Abstract Syntax Tree (AST). It is a unified representation that merges three classical program analyses into a single directed, edge-labeled, attributed multigraph.

### 4.1 What the Graph Contains

| Layer | What It Captures | Why It Matters |
|---|---|---|
| **Abstract Syntax Tree** | Syntactic structure (statements, expressions, declarations) | The baseline. What the code literally says. |
| **Control Flow Graph** | Execution paths (which blocks can follow which) | Reveals ordering dependencies. "A always calls B before C" is a contract. |
| **Program Dependence Graph** | Control and data dependencies | Reveals semantic dependencies that the call graph misses. |

### 4.2 Incremental Construction

Building a full CPG for a large repository takes time. CodeGuardian avoids paying this cost on every run by building the graph incrementally.

The first time the kernel parses a repository at a specific commit, it builds the full graph and caches it. When a single file changes, the kernel does not re-parse the entire repository. It uses Tree-sitter's incremental parsing to update only the affected portions of the graph.

This means the first run on a million-line codebase pays a one-time build cost. Subsequent runs update the graph in milliseconds, ensuring the pipeline remains interactive.

## 5. The Blast Radius Engine

Before any code is changed, the pipeline must know what will break. The Blast Radius Engine is a Rust component that traverses the CPG to calculate the structural and semantic risk of a refactor.

The engine computes five distinct analyses:

1.  **Direct Callers:** Functions that syntactically call the target.
2.  **Transitive Callers:** The full backward closure of the call graph.
3.  **Contract Violations:** Callers that rely on an implicit postcondition that the refactor might break.
4.  **Coverage Gaps:** Callers that have no test coverage on the changed path.
5.  **Blast Score:** A calibrated integer from 0 to 100 that represents the overall risk.

The output is a Blast Radius Report. The report includes a `proceed`, `review`, or `block` recommendation. If the recommendation is `block`, the pipeline stops and requires explicit user override to continue.

## 6. The Eleven-Slot Pipeline

The pipeline is a deterministic graph walk. It is defined by the `LEGACY_GRAPH` and executed by a central loop. Every slot has a specific responsibility, a strict input/output contract, and a gate that enforces structural validity.

### Slot 1: `recon` (Deterministic)
The `ReconAgent` reads the repository, detects languages, builds the CPG, extracts the dependency graph, and produces the runtime contract map. It runs an instrumented smoke test to see what actually happens at runtime, not just what the static code implies.

### Slot 2: `blast` (Deterministic)
The `BlastAgent` consumes the CPG and the target function. It computes the direct callers, transitive callers, contract violations, and coverage gaps. It produces the Blast Radius Report and the recommendation.

### Slot 3: `analyst` (Model-Backed)
The `AnalystAgent` turns the natural language directive (e.g., "add type hints") into a structured `RefactorSpec`. It uses progressive disclosure to read the target file. It does not dump the whole repository into the prompt. It reads the skeleton first, then the function body, then the callers, only as needed.

### Slot 4: `tester` (Model-Backed)
The `TesterAgent` writes a characterization test that locks in the current behavior of the target function. The test must pass on the unmodified code. If it fails, the tester retries. The test file is passed to the writer as a constraint.

### Slot 5: `writer` (Model-Backed)
The `WriterAgent` takes the `RefactorSpec`, the Context Pack, and the characterization test. It generates one or more refactored candidates. It performs deterministic pre-checks (parsing, signature drift) before proposing a candidate.

### Slot 6: `sandbox_verify` (Deterministic)
The `SandboxVerifyAgent` splices the winning candidate into the original file inside the isolated sandbox. It runs the characterization test via `pytest`. It also runs a static type check via `mypy`. If the test fails or `mypy` reports new errors, the candidate is rejected. The slot produces a unified diff and a deterministic `PASS` or `FAIL: ...` string.

### Slots 7-9: `verifier_correctness`, `verifier_security`, `verifier_contract` (Model-Backed)
These three independent verifiers inspect the diff. The router enforces cross-family independence. If the writer used `openai/gpt-oss-120b`, the verifiers are routed to `qwen/qwen3.8-27b`. The verifiers do not see the original code or the writer's reasoning. They evaluate only the diff and the contract assertions.

### Slot 10: `skill_curator` (Model-Backed)
The `SkillCuratorAgent` reviews the completed run. If the verifiers passed, it distills the trajectory into a reusable Markdown skill. If the run failed, it records a negative pattern. It is a non-critical slot, so its failure does not abort the pipeline.

### Slot 11: `project_test_suite` (Deterministic)
The `ProjectTestSuiteAgent` runs the repository's native test suite against the unmodified clone. This establishes a baseline. If the project's tests were already failing, the pipeline records that fact.

## 7. Data Flow

The pipeline is a directed acyclic graph. The output of one slot is the input to the next.

```mermaid
flowchart LR
    Repo[Repository] --> Recon[recon]
    Recon --> CPG[Code Property Graph]
    Recon --> Blast[blast]
    Blast --> Report[Blast Radius Report]
    Report --> Analyst[analyst]
    Analyst --> Spec[RefactorSpec]
    Spec --> Tester[tester]
    Tester --> Test[Characterization Test]
    Test --> Writer[writer]
    Writer --> Candidate[Candidate Code]
    Candidate --> Verify[sandbox_verify]
    Verify --> Diff[Unified Diff]
    Diff --> Verifiers[3 Independent Verifiers]
    Verifiers --> Curator[skill_curator]
    Curator --> Suite[project_test_suite]
    Suite --> Audit[Audit Chain]
```

## 8. The Audit Chain

Every action taken by the pipeline is recorded in a tamper-evident audit log. The log is written by the Rust daemon (`rpcd`). The Python engine never has a direct file handle to the log.

The log is a JSONL file. Each line contains a JSON object with the payload, the `payload_hash` (SHA-256 of the canonical JSON), the `prev_hash` (the `entry_hash` of the previous line), and the `entry_hash` (SHA-256 of `prev_hash` + `payload_hash`).

```text
{
  "payload": {"phase": "recon", "status": "success"},
  "payload_hash": "a1b2c3...",
  "prev_hash": "GENESIS",
  "entry_hash": "f8e7d6..."
}
```

If any line is altered, the recomputed `entry_hash` will not match the stored hash, and the chain verification will fail. This provides cryptographic proof that the pipeline did exactly what it claimed to do.
