# The Python Engine

The Python engine is the orchestration layer of CodeGuardian. While the native Rust kernel handles structural parsing and deterministic safety checks, the Python engine dictates the flow of the pipeline, communicates with the language models, manages human-in-the-loop interrupts, and persists the run state.

This document provides a comprehensive technical deep dive into the Python engine. It covers the daemon lifecycle, the JSON-RPC control plane, the runtime wiring of the orchestration loop, the checkpointing system, the interrupt state machine, and the real-time projection streaming.

## 1. The Daemon Architecture

CodeGuardian runs as a headless, single-writer WebSocket JSON-RPC 2.0 daemon. This architectural choice guarantees that multiple frontends (the Rust CLI, the Rust TUI, the VS Code extension) can connect to the exact same run without splitting state or corrupting the SQLite database.

### 1.1 The Single-Writer Invariant

SQLite provides excellent read concurrency, but concurrent writes from multiple processes can lead to lock contention or database corruption. The daemon enforces a strict single-writer invariant. The `DaemonServer` owns the only connection to the SQLite database. All client requests that mutate state are routed through the daemon.

The daemon writes a lockfile to `~/.codeguardian/daemon.json` on startup. This file contains the daemon's PID, the bound port, the WebSocket URL, and an authentication token.

```json
{
  "pid": 10452,
  "host": "127.0.0.1",
  "port": 48910,
  "ws_url": "ws://127.0.0.1:48910/rpc",
  "token": "a1b2c3d4e5f6...",
  "started_at": "2026-12-09T16:00:00Z",
  "version": "1.4.0"
}
```

Before binding to the port, the daemon checks for an existing lockfile. If a live process owns the lockfile, the daemon refuses to start. This prevents a second daemon from hijacking the discovery file and splitting the live event stream. If the process is dead, the daemon safely overwrites the lockfile.

### 1.2 Event Broadcasting and Coalescing

The `EventBroadcaster` handles fan-out notifications to connected clients. The engine emits state updates rapidly. Sending a WebSocket frame for every single token or intermediate step would overwhelm the network and the client UI.

The broadcaster implements a 20-millisecond coalescing window for projection updates. When the daemon receives a `RunProjection` update, it queues the payload. If no update arrives within 20 milliseconds, the queued payload is flushed to subscribers. If a second update arrives before the window expires, the first update is replaced. This ensures the client receives the most recent state without processing intermediate frames.

For human-in-the-loop interrupts, the coalescing window is bypassed. Interrupts are flushed to the client immediately with zero delay, ensuring the operator sees the pause prompt as soon as the engine halts.

### 1.3 Origin and Token Authentication

The WebSocket listener enforces strict origin validation. The `is_allowed_origin` function checks the `Origin` header against an allowlist of local prefixes (`http://127.0.0.1`, `http://localhost`, `vscode-webview://`). This prevents malicious web pages from connecting to the local daemon.

Authentication is handled via a Bearer token. The token is generated on daemon startup using `secrets.token_hex(32)` and written to the lockfile. The `_extract_token` method reads the `Authorization: Bearer <token>` header or the `?token=` query parameter. A constant-time comparison (`hmac.compare_digest`) validates the token before the WebSocket upgrade completes.

## 2. The JSON-RPC Control Plane

The daemon exposes a 24-method JSON-RPC 2.0 control plane. The `RpcRouter` handles dispatch, validation, and idempotency.

### 2.1 The 24 Core Methods

The router registers methods across seven domains:

1. **Daemon Lifecycle:** `daemon.ping`, `daemon.shutdown`
2. **Run Control:** `run.start`, `run.projection`, `run.diff_excerpt`, `run.list`, `run.subscribe`, `run.unsubscribe`, `run.pause`, `run.resume`, `run.cancel_slot`, `run.cancel_group`, `run.retry_checkpoint`
3. **Interrupts:** `interrupt.resolve`
4. **Audit:** `audit.verify`
5. **Skills:** `skill.list`, `skill.show`, `skill.promote`, `skill.retire`, `skill.rejected`, `skill.graph`
6. **Configuration:** `config.dispatch`, `account.dispatch`
7. **Model Context Protocol:** `mcp.dispatch`

### 2.2 Idempotency Enforcement

Mutating commands (like `run.start` or `run.pause`) must be idempotent. If a network glitch causes a client to retry a request, the daemon must not start two runs or pause a run twice.

The router marks specific methods as idempotent. When an idempotent request arrives, the daemon computes a SHA-256 fingerprint of the method name and the request parameters (excluding the `idempotency_key`).

If the key already exists in the database, the daemon compares the stored fingerprint against the incoming fingerprint. If they match, the daemon returns the cached response without re-executing the operation. If they differ, the daemon raises an `IDEMPOTENCY_CONFLICT_CODE` error, indicating the key was reused for a different payload.

### 2.3 Structured Error Translation

The router translates domain errors into structured JSON-RPC error envelopes. A `CodeGuardianError` is caught and serialized into a `DOMAIN_ERROR_CODE` (-32001) payload.

```json
{
  "code": -32001,
  "message": "[MODEL_CONTEXT_EXCEEDED] The model exhausted its token budget.",
  "data": {
    "error_code": "MODEL_CONTEXT_EXCEEDED",
    "category": "model",
    "suggested_action": "Narrow the target file or symbol scope.",
    "recoverable": true
  }
}
```

This ensures the client receives actionable remediation metadata alongside the failure.

## 3. Runtime Wiring of the Pipeline

The `RuntimeWiring` class bridges the orchestrator loop with the individual agents. It enforces safety boundaries around every phase transition.

### 3.1 Phase Pre-Flight (`before_phase`)

Before a phase executes, the wiring compiles the context block for the slot. It snapshots the workspace paths that the slot is permitted to write to. This snapshot is critical for rollback.

If a phase fails midway through modifying files, the `after_phase` hook uses the snapshot to restore the workspace to its exact pre-phase state. This prevents a failed refactor from leaving the repository in a corrupted state.

### 3.2 Agent Execution (`around_agent`)

The `around_agent` method wraps the actual agent invocation. It enforces several critical constraints:

1. **Cancellation Check:** It checks the run's cancellation token. If the operator paused or stopped the run, the agent execution is aborted before it starts.
2. **Capability Attenuation:** For model-backed agents, the wiring binds an attenuated permission set. The agent can only read from the sandbox or trusted read paths. It cannot write outside the clone. Deterministic agents (like `recon` or `blast`) bypass attenuation because they do not call an LLM and therefore cannot be prompt-injected.
3. **Heartbeat Ticker:** A background task runs every 400 milliseconds. It emits a heartbeat event to the `ActivityStream`, allowing the TUI to show a live timer and display the current tool being used. This prevents long-running model calls from appearing frozen.
4. **Timeout Enforcement:** The agent invocation is wrapped in `asyncio.timeout`. If the model or sandbox hangs, the timeout aborts the execution and raises a typed `SYS_INTERNAL` error.

### 3.3 Post-Phase Cleanup (`after_phase`)

When the agent returns, the wiring bridges any remaining hot-tier evidence events into the ordered activity stream. If the phase failed, it triggers the workspace rollback. Finally, it writes one cold-tier telemetry row to the `agent_calls` table in SQLite, recording the outcome, latency, and failure category.

## 4. Checkpointing and Resume

CodeGuardian is designed to survive crashes. The checkpointing system captures the complete state of a run at every phase boundary.

### 4.1 The Checkpoint Data Structure

A checkpoint is persisted to the SQLite `checkpoints` table. It contains:

- The `run_id` and `checkpoint_id`.
- The `phase` that just completed.
- The list of `completed_phases` and `pending_phases`.
- A JSON `state_json` payload.
- An optional `PendingInterrupt` if the run paused for human input.

The `state_json` payload stores arbitrary per-phase state, allowing a resumed run to reconstruct the exact context it had before the crash.

### 4.2 The Checkpoint Supervisor

The `CheckpointSupervisor` runs alongside the daemon. It detects stale runs by monitoring the `heartbeat_at` column of the latest checkpoint. If a run's status is `running` and its heartbeat is older than 5 minutes, the supervisor marks the run as stale.

When a stale run is detected, the supervisor builds a `ResumePlan`. It reads the latest checkpoint and determines the `resume_after_phase`. It also reconstructs the list of `pending_phases`. The orchestrator then uses this plan to re-enter the pipeline at the correct slot without re-executing the completed phases.

### 4.3 Targeted Slot Retries

If a specific slot failed (for example, the verifier rejected the writer's candidate), the operator can trigger a targeted retry.

The `prepare_slot_retry` function rewinds the run to the target slot. It supports two modes:

- **`clean_slate`:** The target slot and all downstream slots are marked as pending. Any cached state for those slots is stripped. The slot executes from scratch.
- **`prior_attempt`:** The target slot is marked as pending, but a `PriorAttemptContext` is injected into the state. This context contains the failure reason, the previous output, and any operator guidance. When the slot retries, the agent prompt includes this context, allowing the model to learn from the previous failure and generate a different candidate.

## 5. Human-in-the-Loop Interrupts

Language models can produce ambiguous plans or require consent for high-risk actions. The `InterruptManager` handles this pause-and-resume state machine.

### 5.1 The Three Interrupt Types

The engine emits three types of interrupts:

1. **`clarification`:** The analyst needs more information to resolve an ambiguous directive.
2. **`risk_approval`:** The blast radius is in the `block` band. The operator must approve the risk before the writer proceeds.
3. **`patch_consent`:** The diff is verified. The operator must consent to applying the changes to the working tree.

### 5.2 The Interrupt State Machine

When the engine needs to pause, it constructs a `PendingInterrupt`. This object contains the question, the available options, and the default action.

```python
PendingInterrupt(
    interrupt_id="int-12345",
    run_id="run-abc",
    slot="analyst",
    kind="clarification",
    title="The directive 'improve' is too ambiguous.",
    options=(
        InterruptOption(id="clarify", label="Provide Clarification", requires_input=True),
        InterruptOption(id="abort", label="Abort Run", is_destructive=True),
    ),
    default_action="abort",
)
```

The interrupt is persisted to the checkpoint and broadcast to the client. The engine thread halts and waits.

The `InterruptManager` enforces strict resolution rules. It rejects decisions that name a non-existent option. It rejects decisions that require input but receive an empty payload. It rejects decisions that arrive after the interrupt's expiration timestamp.

When a valid `ResumeDecision` arrives, the manager marks the interrupt as `resolved` and wakes the engine thread. The engine then resumes execution from the checkpoint.

## 6. Real-Time Projections

The client frontend (TUI or CLI) requires real-time visibility into the pipeline's progress. The engine streams lightweight `RunProjection` snapshots over the WebSocket.

### 6.1 The RunProjection Schema

The projection is a strictly typed dataclass. It contains:

- The run status (`running`, `paused`, `completed`, `failed`).
- The active slot.
- An array of `SlotProjection` objects (showing the status and duration of each phase).
- Live cost metrics (`CostProjection`).
- Live progress metrics (`ProgressProjection`).
- The audit chain head hash.

To prevent memory exhaustion and serialization overhead, the projection explicitly rejects heavy binary artifacts. The `_assert_no_binary_blobs` function traverses the projection object and raises an error if it finds raw bytes or forbidden keys like `cpg_bytes`.

### 6.2 Incremental State Deltas

Sending a full 200-line projection object every 20 milliseconds is wasteful. The `ProjectionTracker` computes an RFC 6902 `StateDelta` between the previous projection and the new projection.

```json
{
  "run_id": "run-abc",
  "from_seq": 4,
  "to_seq": 5,
  "ops": [
    {"op": "replace", "path": "/slots/3/status", "value": "completed"},
    {"op": "replace", "path": "/slots/4/status", "value": "running"},
    {"op": "replace", "path": "/progress/completed_units", "value": 4}
  ]
}
```

The client applies the delta to its local projection to reconstruct the new state. This reduces the bandwidth overhead by over 90 percent.

## 7. The MCP Server Frontend

CodeGuardian exposes its tools over the Model Context Protocol. The `mcp_serve.py` module is a separate process that acts as a frontend to the daemon.

It does not build the engine. It does not open the SQLite database. It reads the `daemon.json` lockfile, connects to the WebSocket, and instantiates a `DaemonFacade` wrapped around a `WebSocketDispatch`.

When an external agent (like an IDE) calls `codeguardian.refactor`, the MCP server translates the request into a `run.start` JSON-RPC payload and sends it to the daemon. The daemon executes the run and streams the results back. This architecture ensures that the MCP server remains a thin, stateless bridge. The single-writer invariant is preserved.
