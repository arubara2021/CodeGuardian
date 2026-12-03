# Phase 13.5 — Engine Surface Hardening & User-Facing Readiness Settlement

| Metadata Field | Specification |
| :--- | :--- |
| **Document Title** | Phase 13.5 — Engine Surface Hardening & User-Facing Readiness Settlement |
| **Target File Path** | `docs/Phase_13.5.md` |
| **Status** | Approved Architectural Design Specification |
| **Baseline Reference** | Phase 13 — Core Orchestrator (`phase-13-orchestrator`, commit `f962433`) |
| **Target Layer** | Core Python Engine (`python/codeguardian/core`) |
| **Downstream Consumer** | Phase 14 — Seven-Socket Outlet Daemon, SDKs, and Bundled Clients[cite: 1] |

---

## 1. Executive Summary & Architectural Rationale

Phase 13 established a verified, fail-closed execution engine capable of multi-phase orchestration, capability attenuation, isolated model inference egress, sandboxed verification, checkpoint persistence, and tamper-evident audit logging. However, transitioning from an internal execution engine to a user-facing product requires exposing fine-grained runtime visibility, cooperative human-in-the-loop control, real-time cost accounting, actionable diagnostics, and unified historical inspection before any transport daemon or user interface is constructed[cite: 1].

Phase 13.5 exists as a dedicated, UI-free engine hardening phase positioned strictly between Phase 13 (Core Orchestrator) and Phase 14 (Seven-Socket Outlet and Clients)[cite: 1]. Rather than building user-facing affordances by inferring state in external clients or patching the engine incrementally while designing wire protocols, Phase 13.5 elevates seven core primitives directly into the deterministic engine layer[cite: 1]:

1. **Lightweight Run Projection and Incremental State Deltas**
2. **Fine-Grained Intra-Phase Activity Event Streaming**
3. **Live Monotonic Cost and Token Accounting Ledger**
4. **Unified Human-in-the-Loop Interrupt and Resume Protocol**
5. **Phase-Level Cancellation and Targeted Checkpoint Retry**
6. **Actionable Structured Error Taxonomy**
7. **Unified Run Query Service and Command Idempotency**

### Pre-1.0 Contract & Lockstep Governance

In accordance with CodeGuardian's pre-1.0 evolution policy, internal and external data shapes are not frozen prior to version 1.0[cite: 1]. This policy allows the engine surface to expand cleanly during Phase 13.5 to satisfy user-facing quality standards without workarounds, subject to three binding operational rules[cite: 1]:

* **Lockstep Release Discipline:** The headless daemon, language SDKs, and all bundled clients (CLI, TUI, and VS Code extension) ship together as coordinated releases[cite: 1]. Cross-version compatibility between mismatched client and daemon builds is explicitly unsupported prior to version 1.0[cite: 1].
* **Explicit SDK Stability Disclosure:** Until version 1.0 freezes the wire and domain contracts, SDK documentation must prominently declare that data shapes remain subject to revision[cite: 1].
* **Mandatory Schema Changelog:** Every structural addition or revision to engine projections, events, errors, or actions must be recorded in a versioned changelog and verified across bundled test suites before release[cite: 1].

---

## 2. Architectural Invariants & Scope Boundaries

Every addition in Phase 13.5 is governed by strict architectural boundaries so that engine hardening strengthens—rather than compromises—Phase 13 guarantees:

* **Zero UI or Transport Coupling:** The core engine package must never import daemon servers, WebSocket handlers, HTTP routers, terminal rendering libraries, or editor-specific modules[cite: 1]. All Phase 13.5 primitives operate purely in-memory and against existing SQLite/filesystem storage interfaces.
* **Preservation of Fail-Closed Security:** Capability attenuation, sandbox filesystem containment, network egress allowlisting, and hash-chained audit verification remain mandatory and invariant across all new interruption, retry, and query paths.
* **Exclusion of Heavy Binary Artifacts from Real-Time Projections:** Multi-megabyte internal artifacts—most notably serialized Code Property Graph payloads—must remain isolated inside storage and worker contexts and must never be embedded inside real-time state snapshots or incremental deltas.
* **Single Source of Truth Across Live and Historical Views:** Live execution state and persisted historical runs must project into the identical domain representation, eliminating secondary translation layers or divergent query paths in downstream interfaces[cite: 1].

---

## 3. Alignment with the Phase 14 User-Facing Quality Bar

Phase 13.5 is designed specifically to make every criterion of the Phase 14 user-facing quality bar achievable by construction rather than by client-side heuristics[cite: 1]:

| Quality Dimension | Operational Requirement[cite: 1] | Phase 13.5 Engine Guarantee |
| :--- | :--- | :--- |
| **Responsiveness** | Commands acknowledge within 100 ms; state renders within one display frame; no spinner runs past 500 ms without explanation[cite: 1]. | Compact Run Projections omit multi-megabyte graph blobs; Incremental State Deltas enable sub-frame patching; Activity Events emit tool, model, sandbox, and heartbeat milestones. |
| **Completeness** | Every run state renders from the state object alone; every error names cause and user action; every progress metric defines its 100% denominator[cite: 1]. | Self-contained Run Projections carry full slot, verdict, cost, interrupt, and progress context; every error carries a mandatory suggested action[cite: 1]. |
| **Recoverability** | Runs pause and resume at any point; failed phases retry with or without prior attempt context; completed runs re-inspect and re-apply safely[cite: 1]. | Checkpoint-anchored targeted retry supports configurable prior-attempt context; unified Run Query Service reconstructs completed runs identically to live runs[cite: 1]. |
| **Honesty** | Estimated phases display estimating until known; unbilled cost displays pending rather than zero; verifier retries show all verdicts; unverified audit chains raise explicit warnings[cite: 1]. | Live Cost Ledger distinguishes pending from zero spend; Run Projection preserves full per-attempt verifier verdict history and audit chain verification status[cite: 1]. |
| **Interruption Safety** | Cancelling mid-phase restores pre-phase workspace state; runs survive client disconnects; reconnecting clients resume without gaps or duplicates[cite: 1]. | Phase-level cancellation triggers atomic workspace rollback; monotonic event sequence cursors and command idempotency keys guarantee gap-free, duplicate-free recovery[cite: 1]. |

### Mapping to the Seven Phase 14 Outlet Sockets

Each Phase 13.5 primitive maps directly onto one or more of the seven independent sockets that Phase 14 will formalize on the wire[cite: 1]:

| Phase 14 Outlet Socket | Primary Purpose[cite: 1] | Backing Phase 13.5 Engine Primitives |
| :--- | :--- | :--- |
| **1. State Model** | Self-contained run state carrying everything needed to render without follow-up queries[cite: 1]. | Lightweight Run Projection & Incremental State Delta; Unified Pending Interrupt. |
| **2. Event Stream** | Ordered, idempotent, resumable per-run event stream with monotonic identifiers[cite: 1]. | Fine-Grained Activity Event Stream with monotonic sequence cursors[cite: 1]. |
| **3. Query Surface** | Read-only inspection of live, paused, or historical runs, verdicts, costs, and errors[cite: 1]. | Unified Run Query Service reconstructable from SQLite checkpoints and audit logs[cite: 1]. |
| **4. Subscription Surface** | Per-run filtered streams across phases, costs, logs, and verdicts for multiple clients[cite: 1]. | Typed Activity Event taxonomy and Incremental State Delta channels. |
| **5. Action Surface** | Idempotent, asynchronous state mutations (start, pause, resume, cancel, approve, apply)[cite: 1]. | Unified Resume Decision, Phase-Level Cancellation, Targeted Retry, and Command Idempotency[cite: 1]. |
| **6. Error Surface** | Structured diagnostic objects pairing fault classification with actionable recovery steps[cite: 1]. | Actionable Structured Error Taxonomy with suggested user actions and recoverability flags[cite: 1]. |
| **7. Progress Surface** | Honest completion metrics combining phase progress, elapsed vs. estimated duration, and budget[cite: 1]. | Run Projection progress denominator, intra-phase Activity Events, and Live Cost Ledger[cite: 1]. |

---

## 4. Detailed Specification of the Seven Engine Primitives

### 4.1 Primitive 1 — Lightweight Run Projection & Incremental State Delta

**Problem Statement:**
The internal orchestrator execution context holds heavyweight working data—including serialized Code Property Graph buffers, raw AST indexes, and intermediate file snapshots—that can exceed several megabytes per run. Serializing the full execution context on every state transition would saturate inter-process channels, violate sub-100 ms command responsiveness, and prevent high-frame-rate terminal or editor rendering[cite: 1].

**Architectural Design:**
Phase 13.5 introduces a strict separation between internal execution state and external observational state through two complementary structures:

* **Run Projection:** A compact, strictly serializable read model representing the complete user-relevant state of a run at a specific monotonic sequence number. It contains the run identifier, overall lifecycle status (idle, running, paused, interrupted, completed, failed, or stopped)[cite: 1], active pipeline slot, ordered summaries of all pipeline slots, complete multi-attempt verifier verdict history (preserving every attempt rather than overwriting earlier disagreements)[cite: 1], any active Pending Interrupt descriptor, the current Live Cost Ledger snapshot, explicit progress denominators and completed units, the current audit chain head digest, and an audit verification status flag[cite: 1]. Heavyweight graph buffers and raw repository blobs are excluded by design.
* **Incremental State Delta:** Whenever an orchestrator transition mutates the Run Projection, the engine computes a compact list of structured patch operations tagged with the previous and next monotonic sequence numbers. Clients hydrate once from a full Run Projection snapshot and apply ordered Incremental State Deltas thereafter, rendering state updates within a single frame without polling[cite: 1].

---

### 4.2 Primitive 2 — Fine-Grained Intra-Phase Activity Event Stream

**Problem Statement:**
Phase 13 emits observer notifications primarily at macro slot boundaries (when a phase enters or exits)[cite: 1]. During real repository execution, individual phases—such as multi-file parsing, iterative LLM synthesis, or isolated sandbox test execution—can run for tens of seconds. Without intra-phase visibility, downstream interfaces are forced to display generic, unexplained spinners that violate the 500 ms responsiveness threshold[cite: 1].

**Architectural Design:**
Phase 13.5 extends the engine observer pipeline so internal execution milestones and evidence emissions are normalized into an ordered stream of typed Activity Events:

* **Event Categories:**
  * *Model Invocation Events:* Emitted when a model request begins (naming role, provider, and candidate model) and when it finishes (naming latency, token counts, and outcome).
  * *Tool Execution Events:* Emitted when an agent invokes an authorized tool, carrying the tool category, sanitized target summary, ordinal step index, and optional total step bound when known[cite: 1].
  * *Sandbox Verification Events:* Emitted during isolated test suite execution, reporting command stage, pass/fail counts, and bounded output summaries.
  * *Verifier Evaluation Events:* Emitted as correctness, security, and contract verifiers evaluate candidate patches across retry attempts.
  * *Progress Heartbeat Events:* Emitted periodically during long-running deterministic operations (such as large graph builds) so clients always have a fresh, truthful status explanation within the 500 ms window[cite: 1].
* **Ordering & Replay Invariants:** Every Activity Event receives a strictly increasing, per-run monotonic event identifier and timestamp. Events are idempotent under replay and persisted alongside run telemetry so any disconnected client can resume streaming from its last acknowledged event identifier with zero gaps and zero duplicates[cite: 1].

---

### 4.3 Primitive 3 — Live Monotonic Cost & Token Accounting Ledger

**Problem Statement:**
Recording model call costs exclusively in post-hoc database rows prevents live interfaces from showing real-time financial spend during multi-agent runs and tempts clients to display misleading zero-dollar defaults before accounting settles[cite: 1].

**Architectural Design:**
Phase 13.5 attaches a Live Cost Ledger directly to the active run context, updated atomically upon completion of every model invocation across primary and fallback providers:

* **Ledger Dimensions:** Tracks cumulative settled cost in USD, per-role cost breakdown (recon, analyst, tester, writer, verifiers, skill curator), cumulative input tokens, output tokens, and cached tokens, configured run budget ceiling, remaining budget headroom, and an explicit accounting state indicator.
* **Honesty Semantics:** Prior to the first settled model response—or while an active model call is in flight without pricing telemetry—the ledger marks cost status as pending rather than zero, ensuring interfaces distinguish unbilled latency from free execution[cite: 1]. Every ledger update emits a corresponding Incremental State Delta and Activity Event.

---

### 4.4 Primitive 4 — Unified Human-in-the-Loop Interrupt & Resume Protocol

**Problem Statement:**
In Phase 13, human-in-the-loop pauses arise from three distinct mechanisms: analyst ambiguity clarification (`needs_input`), risk-band gating requiring operator approval (`block` band), and workspace patch application consent. Exposing three separate control mechanisms forces every client to implement custom branching logic and violates the invariant that any run state can be rendered from the state object alone[cite: 1].

**Architectural Design:**
Phase 13.5 unifies all operator pause points into a single cooperative interruption state machine:

* **Pending Interrupt Descriptor:** Whenever any phase requires human clarification, risk sign-off, or patch consent, the engine transitions the run status to interrupted, persists a checkpoint, and populates a single structured Pending Interrupt object on the Run Projection. Each descriptor carries a unique interrupt identifier, originating slot, interrupt category (clarification, risk approval, or patch consent), human-readable title and rationale, structured context payload (such as risk metrics or diff summary), permitted decision choices, safe default fallback action, and optional expiration timestamp.
* **Resume Decision Contract:** An operator resolves an active interrupt by submitting a correlated Resume Decision referencing the exact interrupt identifier, chosen decision outcome, optional operator commentary or parameter payload, and actor attribution.
* **Single-Resolution Safety:** Submitting a Resume Decision for an already-resolved or superseded interrupt identifier is rejected deterministically without mutating engine state.

---

### 4.5 Primitive 5 — Phase-Level Cancellation & Targeted Checkpoint Retry

**Problem Statement:**
Run-level pause and stop controls halt the entire pipeline globally[cite: 1]. Users frequently require finer operational control: cancelling an expensive downstream phase group (such as stopping verifiers once initial synthesis is complete to inspect current output)[cite: 1], or retrying a single failed phase with or without the failed attempt's diagnostic trace injected into context[cite: 1].

**Architectural Design:**
Phase 13.5 introduces hierarchical cancellation scopes and checkpoint-anchored targeted replay:

* **Hierarchical Cancellation Tokens:** Extends the existing run-level cancellation token with slot-scoped and phase-group-scoped cancellation tokens. Cancelling an active slot or group interrupts in-flight execution cleanly, invokes the workspace snapshot rollback mechanism so any uncommitted file mutations made during that phase are reverted to the pre-phase snapshot, and transitions the run to a clean stopped or reviewable state without corrupting earlier verified checkpoints[cite: 1].
* **Targeted Checkpoint Retry:** Adds an engine entry point allowing a failed or stopped slot to be re-executed from its entry checkpoint[cite: 1]. The caller explicitly specifies whether to include the prior failed attempt's summary and verifier feedback in the retry context or execute a clean-slate attempt, preserving full lineage in the audit chain and verifier verdict history[cite: 1].

---

### 4.6 Primitive 6 — Actionable Structured Error Taxonomy

**Problem Statement:**
Structured errors in Phase 13 identify error codes, categories, and diagnostic details, but omit explicit guidance on how an operator or automated client should remediate the failure[cite: 1].

**Architectural Design:**
Phase 13.5 enriches the core domain error contract so every failure is self-explanatory and actionable at the point of origin[cite: 1]:

* **Mandatory Remediation Fields:** Every domain error carries a non-empty suggested user action describing concrete recovery steps alongside a boolean recoverability classification indicating whether retrying or reconfiguring can resolve the fault without code changes[cite: 1].
* **Taxonomy-Wide Default Mapping:** Each canonical error code in the engine error taxonomy defines a clear, specific default remediation message (covering authentication failures, rate limits, network unreachability, sandbox containment denials, verifier rejections, budget exhaustion, and timeout expirations) that callers can override with context-specific guidance when richer runtime details are available.

---

### 4.7 Primitive 7 — Unified Run Query Service & Command Idempotency

**Problem Statement:**
If historical runs are queried through raw database rows while live runs are observed through in-memory orchestrator structures, clients must maintain two parallel rendering pipelines and lose access to post-run inspection, diff review, and safe replay[cite: 1]. Furthermore, network reconnects over local sockets can cause clients to re-send state-mutating commands.

**Architectural Design:**
Phase 13.5 establishes read-model parity and engine-level command deduplication:

* **Unified Run Query Service:** Provides a read-only query interface over persisted runs, checkpoints, verifier verdicts, cost records, and audit entries. For any completed, paused, interrupted, or failed run, the service reconstructs the exact same Run Projection schema used during live execution and supports cursor-based replay of persisted Activity Events from any event identifier[cite: 1].
* **Command Idempotency Store:** Every state-mutating engine command (starting a run, pausing, resuming an interrupt, cancelling a slot or run, retrying a checkpoint, or applying a verified patch) accepts a client-generated idempotency key[cite: 1]. The engine records processed keys atomically with their resulting action identifier so duplicate submissions caused by reconnects or retries return the original result without re-executing side effects[cite: 1].

---

## 5. Build Execution Plan & Block Decomposition

Phase 13.5 follows CodeGuardian's disciplined block workflow: implement cohesive primitives in small blocks, verify each block with isolated unit tests, and execute a full phase-boundary verification before advancing to the Phase 14 Outlet Settlement[cite: 1].

| Block | Scope & Deliverables | Target Core Modules | Verification Gate |
| :--- | :--- | :--- | :--- |
| **Block 13.5-A** | **Observability, Projection & Live Cost:** Implement Run Projection, Incremental State Delta computation, fine-grained Activity Event forwarding, and the Live Cost Ledger. | Orchestrator projection module, loop observer wiring, and provider cost router. | Unit tests verifying graph-blob exclusion, delta sequence monotonicity, intra-phase heartbeat emission, and pending-vs-settled cost transitions. |
| **Block 13.5-B** | **Interrupts, Phase Cancel & Targeted Retry:** Implement unified Pending Interrupt / Resume Decision state machine, slot/group cancellation with workspace rollback, and checkpoint-anchored targeted retry. | Orchestrator interrupt manager, cancellation controller, checkpoint manager, and execution loop. | Unit tests verifying unified interrupt lifecycle across approval/clarification/consent, mid-phase rollback on slot cancel, and clean vs. context-injected retry. |
| **Block 13.5-C** | **Actionable Errors, History Parity & Idempotency:** Add suggested actions and recoverability flags across the error taxonomy, implement the Unified Run Query Service, and add persistent command idempotency. | Core error taxonomy/runtime, storage query service, and idempotency ledger. | Unit tests verifying every error code produces a valid suggested action, historical projections match live projections field-for-field, and duplicate action keys are deduplicated. |

---

## 6. Verification Matrix & Phase 13.5 Exit Criteria

Phase 13.5 is complete and ready for the Phase 14 Outlet Settlement only when all of the following conditions hold simultaneously:

| Acceptance Criterion | Verification Standard |
| :--- | :--- |
| **Projection Compactness & Parity** | Serialized Run Projections exclude raw Code Property Graph payloads, remain compact across large repositories, and match field-for-field between live execution and historical queries[cite: 1]. |
| **Delta & Event Monotonicity** | Every state mutation increments the projection sequence counter by exactly one, and replaying Activity Events from any cursor produces zero gaps and zero duplicates[cite: 1]. |
| **Cost Accounting Truthfulness** | Live Cost Ledger reports pending prior to settled model telemetry, updates monotonically after every model call, and preserves per-role token and USD attribution[cite: 1]. |
| **Unified Interrupt Integrity** | Clarification prompts, risk-band approvals, and patch application consent all surface through the single Pending Interrupt structure and reject duplicate or stale Resume Decisions. |
| **Rollback & Retry Determinism** | Cancelling an active slot reverts uncommitted workspace mutations to the pre-phase snapshot without invalidating prior checkpoints, and targeted retry honors both clean-slate and prior-context modes[cite: 1]. |
| **Actionable Error Coverage** | 100% of domain error codes emit a non-empty user-facing suggested action and accurate recoverability flag[cite: 1]. |
| **Idempotent Command Execution** | Re-submitting any mutating action with a previously accepted idempotency key returns the original action outcome without duplicate execution[cite: 1]. |
| **Zero Regression Across Phase 13** | All existing Phase 13 core unit tests, sandbox isolation tests, audit chain verification checks, and repository deep integration checks continue to pass without regression. |
