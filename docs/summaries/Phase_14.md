# Phase 14 — Decoupled UIs, Headless Daemon & Animated Swarm TUI (`docs/summaries/Phase_14.md`)

**Status:** Settled Design Specification (Upgraded)
**Date:** 2026-11-24
**Branch:** `phase-14-cli`
**Build Order Scope:** Blocks `B-064` through `B-070` (7 blocks, 35 planned files)
**Engine Baseline:** Phase 13 + Block 13.5 (`1,909 passed, 14 skipped, 7 xfailed, 5 xpassed`)

---

## 1. Architectural Vision & Decoupled Swarm Topology

Phase 14 delivers the user-facing control plane and visual surfaces for CodeGuardian without modifying the Phase 13 orchestrator engine. Following `BUILD_ORDER.md` §19 and §24, the interface layer is decoupled into **three cooperating runtimes** communicating over a local authenticated **JSON-RPC 2.0 over WebSocket** transport:

1. **Headless Python Daemon & CLI (`python/codeguardian/cli/`)** — Owns the single `LangGraphOrchestrator` instance, SQLite WAL writer connection, `RunQueryService`, `InterruptManager`, `AuditVerifier` bridge, and `SkillLibrary`. Decoupling execution into a daemon eliminates multi-process SQLite write contention (`G-1`) and guarantees that UI rendering never blocks agent execution or sandbox verification. An explicit `--no-daemon` flag on `codeguardian run` also supports ephemeral single-run CI execution in-process.
2. **60fps Rust Terminal User Interface (`rust/crates/codeguardian-tui/`)** — A native terminal client built on `ratatui` and `tachyonfx` that renders a **Claude Code-style Agent Swarm** workspace: live grouped parallel agent trees, real-time tool/thought streams, syntax-highlighted unified diffs, blast-radius gauges, inline consent/clarification overlays, empty-state New Run / Run Switcher modals, and hardware-smooth cell shader transitions.
3. **VS Code Extension (`vscode/`)** — A TypeScript extension whose Node Extension Host connects to the exact same daemon WebSocket endpoint and bridges state cleanly to sandboxed Webview panels (`RunPanel`, `BlastRadiusPanel`, `DiffPanel`) via `postMessage` under a strict `nonce` Content Security Policy, alongside a live `StatusBar` indicator.

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                         User Interaction Surfaces                        │
│                                                                         │
│  ┌──────────────────────────┐  ┌──────────────────┐  ┌───────────────┐  │
│  │  Rust TUI (60fps)        │  │  VS Code Ext     │  │  Headless CLI │  │
│  │  ratatui + tachyonfx     │  │  Ext Host +      │  │  Rich / JSON  │  │
│  │  Swarm Tree + Shaders    │  │  CSP Webviews    │  │  / SARIF (CI) │  │
│  └────────────┬─────────────┘  └────────┬─────────┘  └───────┬───────┘  │
└───────────────┼─────────────────────────┼────────────────────┼──────────┘
                │ WebSocket JSON-RPC 2.0  │ WS JSON-RPC 2.0    │ WS / Direct
                └─────────────────────────┼────────────────────┘
                                          ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                    Headless Python Daemon (daemon.py)                   │
│                                                                         │
│  ┌─────────────────────┐  ┌──────────────────────┐  ┌────────────────┐  │
│  │ RpcRouter (rpc.py)  │  │ EventBroadcaster     │  │ Idempotency    │  │
│  │ Origin + Token Auth │  │ 30-60Hz Coalesce +   │  │ Guard (SQLite) │  │
│  │ 20 RPC Methods      │  │ 0ms Interrupt Flush  │  │                │  │
│  └──────────┬──────────┘  └──────────▲───────────┘  └───────┬────────┘  │
│             │                        │                      │           │
│             ▼                        │                      ▼           │
│  ┌───────────────────────────────────────────────────────────────────┐  │
│  │           Phase 13 / Block 13.5 Engine (Read-Only Surface)        │  │
│  │  LangGraphOrchestrator · RunProjection · ActivityEvent ·          │  │
│  │  InterruptManager · ScopedCancellationRegistry · RunQueryService  │  │
│  └───────────────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────────────┘
```

### Core Design Invariants

- **Zero Engine Rewrites (`Rule 1`):** No file in `python/codeguardian/core/` or `rust/crates/codeguardian-{kernel,blast,sandbox,audit,policy,rpc,pyo3}/` is modified in Phase 14. One workspace manifest registration (`rust/Cargo.toml` adding `"crates/codeguardian-tui"` to `workspace.members`) is recorded as an explicit build-manifest addition.
- **Lossless Reconnect Parity:** Every WebSocket client subscribes with `(run_id, last_seq, since_event_id)`. On reconnect, the daemon replays missed `ActivityEvent` rows from `RunQueryService` and pushes the latest `RunProjection` snapshot so TUI and VS Code views reconstruct identical state.
- **Idempotent Control Mutations:** Every state-mutating RPC (`run.start`, `run.pause`, `run.resume`, `run.cancel_slot`, `run.cancel_group`, `run.retry_checkpoint`, `interrupt.resolve`, `skill.promote`, `skill.retire`) requires an `idempotency_key` persisted via `RunQueryService.execute_idempotent`.

---

## 2. Complete Phase 14 Repository Code Tree

Every file planned for Phase 14 across Blocks `B-064` through `B-070` (35 files total):

```text
CodeGuardian/
├── python/
│   └── codeguardian/
│       └── cli/
│           ├── __init__.py                        # [B-064] Public CLI & daemon facade exports
│           ├── main.py                            # [B-064] `codeguardian` entrypoint (tui | daemon | run | resume | pause | state | audit | config | skill)
│           ├── daemon.py                          # [B-064] Async WebSocket JSON-RPC daemon, lockfile, Origin+Token auth, coalesced broadcast hub
│           ├── rpc.py                             # [B-064] Typed JSON-RPC 2.0 request/response schemas & 20-method router
│           ├── commands/
│           │   ├── __init__.py                    # [B-064] Command registry, detached daemon spawner & exit-code mapper (G-13)
│           │   ├── run.py                         # [B-069] `run` (daemon + `--no-daemon`), `resume`, `pause`, `state`, `audit`, `config` handlers
│           │   └── skill.py                       # [B-070] `skill list|show|promote|retire|rejected|graph` handlers
│           └── output/
│               ├── __init__.py                    # [B-069] Output formatter protocol & TTY/CI selector
│               ├── human.py                       # [B-069] Animated Rich swarm tree (TTY) & plain summary renderer
│               ├── json.py                        # [B-069] Deterministic canonical JSON envelope output
│               └── sarif.py                       # [B-069] SARIF 2.1.0 diagnostic output bridge
│
├── rust/
│   ├── Cargo.toml                                 # [Workspace] Register `crates/codeguardian-tui` member
│   └── crates/
│       └── codeguardian-tui/
│           ├── Cargo.toml                         # [B-065] ratatui, tachyonfx, tokio-tungstenite, tui-tree-widget, throbber, syntect
│           └── src/
│               ├── main.rs                        # [B-065] Terminal raw-mode setup, 60fps tick loop, panic restore hook
│               ├── app.rs                         # [B-065] Swarm state store, empty-state New Run & Run Switcher modals, tab/modal state
│               ├── rpc_client.rs                  # [B-065] Async WebSocket JSON-RPC client with cursor auto-reconnect
│               ├── events.rs                      # [B-065] Crossterm key/mouse mapper & semantic Action dispatcher
│               └── ui/
│                   ├── mod.rs                     # [B-066] Top-level frame compositor, post-render tachyonfx pass & TestBackend render tests
│                   ├── layout.rs                  # [B-066] Cassowary constraint layout (header, 32% swarm rail, 68% inspector, modals)
│                   ├── widgets.rs                 # [B-066] Swarm tree, activity stream, OnceLock syntect diff viewer, blast card, modals
│                   ├── animations.rs              # [B-066] tachyonfx shader pipelines, spatial patterns & per-slot effect registry
│                   └── theme.rs                   # [B-066] Pitch-black / white / pastel-purple / pastel-blue architectural palette
│
├── vscode/
│   ├── package.json                               # [B-067] Extension manifest, commands, views, configuration schema
│   ├── tsconfig.json                              # [B-067] Strict TypeScript compiler configuration
│   ├── media/
│   │   └── style.css                              # [B-068] Pitch-black + pastel purple/blue Webview design tokens
│   └── src/
│       ├── extension.ts                           # [B-067] Activation, detached daemon auto-spawn, command registrations
│       ├── rpc_client.ts                          # [B-067] Extension-Host-only WebSocket JSON-RPC 2.0 client with cursor replay
│       ├── state.ts                               # [B-067] Reactive RunProjection, ActivityEvent & interrupt state store
│       └── panels/
│           ├── RunPanel.ts                        # [B-068] CSP-hardened Webview for swarm pipeline, activity timeline & inline interrupts
│           ├── BlastRadiusPanel.ts                # [B-068] CSP-hardened Webview for callers graph, risk band badge & contract assertions
│           ├── DiffPanel.ts                       # [B-068] CSP-hardened Webview for escaped unified patch preview & rollback status
│           └── StatusBar.ts                       # [B-068] Active slot, risk band & live USD cost burn status bar item
│
└── tests/
    ├── unit/
    │   └── cli/
    │       ├── __init__.py                        # [B-070] CLI unit test package init
    │       ├── test_daemon.py                     # [B-070] Daemon lifecycle, Origin/token auth, coalescing, idempotency & streaming tests
    │       └── test_output.py                     # [B-070] Human/Rich, JSON, SARIF, exit-code (G-13) & 413 refusal (G-33) tests
    └── integration/
        └── test_ui_daemon.py                      # [B-070] End-to-end daemon <-> Rust TUI / VS Code / headless round-trip tests
```

---

## 3. Phase 13 / 13.5 Engine Consumption Contract (Read-Only Surface)

Phase 14 binds directly to the settled interfaces delivered in Phase 13 and Block 13.5:

| UI / Daemon Capability | Engine Primitive Consumed | Source Module |
|---|---|---|
| Pipeline execution & resume | `LangGraphOrchestrator.run(config)`, `.resume(run_id)`, `.pause(run_id)`, `.get_state(run_id)` | `codeguardian.core.orchestrator.langgraph_orchestrator` |
| Swarm tree & slot status | `RunProjection`, `SlotProjection`, `ProgressProjection`, `CostProjection`, `VerifierAttemptProjection` | `codeguardian.core.orchestrator.projection` |
| Live agent telemetry stream | `ActivityEvent`, `ActivityKind` (`llm_call`, `tool_call`, `sandbox_exec`, `verifier_pass`, `heartbeat`) | `codeguardian.core.orchestrator.activity` |
| Inline approval & clarification | `PendingInterrupt`, `InterruptOption`, `ResumeDecision`, `InterruptManager` | `codeguardian.core.orchestrator.interrupts` |
| Scoped slot/group cancellation | `CancellationToken`, `ScopedCancellationRegistry` (`cancel_slot`, `cancel_group`, `cancel_run`) | `codeguardian.core.orchestrator.cancellation` |
| Clean-slate & guided slot retry | `CheckpointSupervisor`, `TargetedRetryConfig`, `build_targeted_retry_context` | `codeguardian.core.orchestrator.checkpointing` |
| Historical parity & idempotency | `RunQueryService` (`get_run_projection`, `list_run_projections`, `get_activity_events`, `execute_idempotent`) | `codeguardian.core.storage.run_queries` |
| Cryptographic audit verification | `verify_chain` / `AuditVerifier` via native Rust bridge | `codeguardian.core.bridges` (`codeguardian-audit`) |
| Configuration & OS keychain | `load_config`, `save_default_config`, `set_api_key`, `get_configured_providers` | `codeguardian.core.config` |
| Remediation & exit codes | `CodeGuardianError`, `ErrorCode`, `ErrorCategory`, `suggested_action_of`, `is_recoverable` | `codeguardian.core.errors` |
| Skill governance CLI | `SkillLibrary`, `SkillGovernor`, `NegativeTier`, `SkillGraph` | `codeguardian.core.skills` |

---

## 4. Local Transport & JSON-RPC 2.0 / WebSocket Wire Protocol

### 4.1 Daemon Discovery, Security & Lifecycle (`daemon.py`)

- **Bind Address:** `ws://127.0.0.1:<ephemeral-or-configured-port>/rpc` (default port `48910`, falling back to OS-assigned ephemeral port if occupied).
- **Lockfile (`~/.codeguardian/daemon.json`, mode `0600`):**
  ```json
  {
    "pid": 41820,
    "port": 48910,
    "ws_url": "ws://127.0.0.1:48910/rpc",
    "token": "<32-byte-hex-secret>",
    "started_at": "2026-11-24T07:30:00Z",
    "version": "0.1.0"
  }
  ```
- **Bearer Token & `Origin` Header Authentication:**
  1. Every WebSocket upgrade handshake validates `Authorization: Bearer <token>` (or `?token=<token>` query parameter for local clients). Missing/invalid tokens fail with HTTP `401`.
  2. If an `Origin` header is present on the upgrade request, the daemon validates that it matches `http://127.0.0.1`, `http://localhost`, or `vscode-webview://`. Any external web origin (e.g., `https://evil.example`) is rejected with HTTP `403` to prevent cross-origin local WebSocket probing.
- **Clean Process Detachment & Idle Retention:**
  - Running `codeguardian` (TUI) or activating the VS Code extension checks `daemon.json`, verifies PID liveness + `daemon.ping`, and spawns `python -m codeguardian.cli.main daemon --background` using `start_new_session=True` and `stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL` so CI runners and parent shells never hang on inherited pipes.
  - When started in auto-spawn mode, the daemon shuts down cleanly after `300s` with zero active runs and zero connected clients; when started explicitly via `codeguardian daemon`, it persists until `daemon.shutdown` or `SIGTERM`.

### 4.2 JSON-RPC 2.0 Request Methods (`rpc.py`)

All 20 methods conform to JSON-RPC 2.0 (`{"jsonrpc": "2.0", "id": "<req-id>", "method": "<name>", "params": {...}}`):

| Method | Parameters | Response Payload | Idempotent |
|---|---|---|---|
| `daemon.ping` | `{}` | `{"status": "ok", "pid": int, "version": str, "active_runs": list[str]}` | Read-only |
| `daemon.shutdown` | `{"force": bool}` | `{"stopping": true}` | Yes |
| `run.start` | `{"repo": str, "target": str, "directive": str, "band_override"?: str, "budget_usd"?: float, "idempotency_key": str}` | `{"run_id": str, "action_id": str, "replayed": bool, "projection": RunProjection}` | Required |
| `run.projection` | `{"run_id": str}` | `{"projection": RunProjection}` | Read-only |
| `run.list` | `{"status"?: RunStatus, "limit"?: int}` | `{"runs": list[RunProjection]}` | Read-only |
| `run.subscribe` | `{"run_id": str, "last_seq"?: int, "since_event_id"?: int}` | `{"subscribed": true, "projection": RunProjection, "events": list[ActivityEvent]}` | Read-only |
| `run.unsubscribe` | `{"run_id": str}` | `{"unsubscribed": true}` | Read-only |
| `run.pause` | `{"run_id": str, "reason"?: str, "idempotency_key": str}` | `{"run_id": str, "status": "paused", "action_id": str, "replayed": bool}` | Required |
| `run.resume` | `{"run_id": str, "idempotency_key": str}` | `{"run_id": str, "status": "running", "action_id": str, "replayed": bool}` | Required |
| `run.cancel_slot` | `{"run_id": str, "slot": str, "reason"?: str, "idempotency_key": str}` | `{"run_id": str, "slot": str, "rolled_back": list[str], "action_id": str, "replayed": bool}` | Required |
| `run.cancel_group` | `{"run_id": str, "group": str, "reason"?: str, "idempotency_key": str}` | `{"run_id": str, "group": str, "cancelled_slots": list[str], "action_id": str, "replayed": bool}` | Required |
| `run.retry_checkpoint` | `{"run_id": str, "checkpoint_id": str, "slot": str, "mode": "clean_slate" \| "prior_attempt", "feedback"?: str, "idempotency_key": str}` | `{"run_id": str, "slot": str, "attempt": int, "action_id": str, "replayed": bool}` | Required |
| `interrupt.resolve` | `{"run_id": str, "interrupt_id": str, "decision": str, "payload"?: dict, "decided_by"?: str, "idempotency_key": str}` | `{"interrupt_id": str, "status": "resolved", "action_id": str, "replayed": bool}` | Required |
| `audit.verify` | `{"run_id"?: str, "audit_path"?: str}` | `{"valid": bool, "entries_checked": int, "head_hash": str, "broken_at"?: int}` | Read-only |
| `skill.list` | `{"state"?: str, "limit"?: int}` | `{"skills": list[dict]}` | Read-only |
| `skill.show` | `{"name": str}` | `{"skill": dict, "provenance"?: dict, "negative_records": list[dict]}` | Read-only |
| `skill.promote` | `{"name": str, "target_state"?: str, "idempotency_key": str}` | `{"name": str, "state": str, "promoted": bool}` | Required |
| `skill.retire` | `{"name": str, "reason"?: str, "idempotency_key": str}` | `{"name": str, "state": "retired", "retired": bool}` | Required |
| `skill.rejected` | `{"limit"?: int}` | `{"entries": list[dict]}` | Read-only |
| `skill.graph` | `{"root"?: str}` | `{"nodes": list[dict], "edges": list[dict]}` | Read-only |

### 4.3 Server-Push Streaming Notifications & Micro-Batch Coalescing

Subscribed clients receive ordered JSON-RPC 2.0 notifications (no `id` field):

- `event.projection` — `{"run_id": str, "seq": int, "projection": RunProjection}`
  Emitted on slot transitions, verifier verdicts, cost updates, or terminal states. Rapid non-terminal `event.projection` updates are coalesced over a `20ms` (`50Hz`) micro-batch window so parallel swarm bursts never saturate client WebSocket queues, while terminal status transitions (`completed`, `failed`, `cancelled`, `paused`) flush immediately with `0ms` delay. Clients verify `seq == last_seq + 1`; any gap triggers an automatic `run.projection` resync.
- `event.activity` — `{"run_id": str, "event": ActivityEvent}`
  Emitted in real time as agents invoke models (`llm_call`), run AST/graph tools (`tool_call`), execute sandbox tests (`sandbox_exec`), emit verifier passes (`verifier_pass`), or pulse (`heartbeat`).
- `event.interrupt` — `{"run_id": str, "interrupt": PendingInterrupt}`
  Flushed immediately with **`0ms` coalescing delay** whenever `InterruptManager.raise_interrupt` fires so the TUI and VS Code panels surface the approval modal on the very next frame.

### 4.4 Typed JSON-RPC Error Envelope

Every `CodeGuardianError` is serialized into the JSON-RPC `error` object without stripping remediation metadata:

```json
{
  "jsonrpc": "2.0",
  "id": "req-42",
  "error": {
    "code": -32001,
    "message": "[MODEL_CONTEXT_EXCEEDED] Analyst prompt exceeds model context window",
    "data": {
      "error_code": "MODEL_CONTEXT_EXCEEDED",
      "category": "model",
      "suggested_action": "Narrow the target file or symbol scope so the context pack fits within the model context window.",
      "recoverable": true,
      "evidence": "target=scrapy/core/engine.py:ExecutionEngine (48,920 tokens > 32,768 limit)"
    }
  }
}
```

---

## 5. Visual Design System, Color Palette & `tachyonfx` Animation Choreography

### 5.1 Architectural Color System (`theme.rs` & `vscode/media/style.css`)

The visual language enforces a minimalist, high-contrast architectural aesthetic—pure pitch-black surfaces, crisp white typography, and soft pastel purple and pastel blue accents, strictly avoiding neon saturation:

| Semantic Token | Hex | RGB | Role in TUI & VS Code Webviews |
|---|---|---|---|
| `BG_CANVAS` | `#000000` | `(0, 0, 0)` | Primary terminal background and workspace canvas |
| `BG_ELEVATED` | `#0C0C14` | `(12, 12, 20)` | Inspector pane interior, code block wells, modal card fill |
| `BG_SELECTION` | `#1A1829` | `(26, 24, 41)` | Selected swarm tree row and active tab pill background |
| `BORDER_SUBTLE` | `#26263A` | `(38, 38, 58)` | Hairline `Rounded` panel borders and internal dividers |
| `BORDER_FOCUS` | `#C4B5FD` | `(196, 181, 253)` | Focused pane border and active modal frame |
| `FG_PRIMARY` | `#FFFFFF` | `(255, 255, 255)` | Primary headings, active agent names, diff code text |
| `FG_SECONDARY` | `#CBD5E1` | `(203, 213, 225)` | Tool call summaries, descriptions, timeline subtitles |
| `FG_MUTED` | `#64748B` | `(100, 116, 139)` | Timestamps, idle pending slots, keyboard hint labels |
| `ACCENT_PURPLE` | `#C4B5FD` | `(196, 181, 253)` | Active swarm agent indicator, spinner tint, selected node |
| `ACCENT_BLUE` | `#93C5FD` | `(147, 197, 253)` | Progress bar fill, parallel group bracket, audit seal |
| `STATUS_PASS` | `#A7F3D0` | `(167, 243, 208)` | Pastel mint for verified pass badges and added diff lines |
| `STATUS_WARN` | `#FDE68A` | `(253, 230, 138)` | Pastel amber for `review` blast band and `Needs Input` interrupts |
| `STATUS_FAIL` | `#FCA5A5` | `(252, 165, 165)` | Pastel rose for `block` band, failed verifiers, and deleted diff lines |

### 5.2 Claude Code-Style Agent Swarm Spatial Layout (`layout.rs` & `widgets.rs`)

```text
┌──────────────────────────────────────────────────────────────────────────────────────────┐
│ ◆ CODEGUARDIAN  run-8f3a2c  │  target: httpx/_utils.py:encode_text  │  BAND: REVIEW      │
├─────────────────────────────┼────────────────────────────────────────────────────────────┤
│ SWARM TOPOLOGY (8/10)       │ [1] STREAM   [2] DIFF   [3] BLAST RADIUS                   │
│                             ├────────────────────────────────────────────────────────────┤
│ ▼ NEEDS INPUT (1)           │  ● verifier_security  attempt 1/2  ·  1.4s  ·  $0.0042     │
│   ⚠ writer  [risk_approval] │  ├─ 13:01:04.12  tool_call   cpg.query_taint_paths(14)     │
│                             │  ├─ 13:01:04.88  llm_call    deepseek-r1 (1,420 -> 380)    │
│ ▼ WORKING (3 parallel)      │  └─ 13:01:05.31  verifier    checking surrogate boundary   │
│   ├─ group:independent_ver  │                                                            │
│   │  ⠋ verifier_correctness │  ● verifier_correctness  attempt 1/2  ·  1.1s  ·  $0.0031  │
│   │    └─ sandbox_exec ...  │  ├─ 13:01:04.15  sandbox_exec pytest test_utils.py -v      │
│   │  ⠙ verifier_security    │  └─ 13:01:05.22  heartbeat   running 14 assertions         │
│   │    └─ llm_call ...      │                                                            │
│   │  ⠹ verifier_contract    │  ● verifier_contract  attempt 1/2  ·  0.9s  ·  $0.0028     │
│   │    └─ tool_call ...     │  └─ 13:01:04.95  llm_call    verifying type signatures     │
│                             │                                                            │
│ ▼ COMPLETED (5)             │                                                            │
│   ✓ recon          180ms    │                                                            │
│   ✓ blast           95ms    │                                                            │
│   ✓ analyst        1.2s     │                                                            │
│   ✓ tester         2.4s     │                                                            │
│   ✓ sandbox_verify 840ms    │                                                            │
├─────────────────────────────┤                                                            │
│ BUDGET & INTEGRITY          │                                                            │
│ ████████████░░░░░░  68%     │                                                            │
│ $0.041 / $0.500 USD         │                                                            │
│ AUDIT: 9f4e..c10a ✓ VERIFIED│                                                            │
└─────────────────────────────┴────────────────────────────────────────────────────────────┘
│ [↑/↓] Select [1-3] View [n] New Run [l] Runs [a] Approve [c] Cancel [r/R] Retry [p] [q]  │
└──────────────────────────────────────────────────────────────────────────────────────────┘
```

#### Swarm Roster Grouping & Empty-State Modals (`widgets.rs` & `app.rs`)
Slots from `RunProjection.slots` are dynamically bucketed into three collapsible swarm sections inspired by Claude Code's agent-team UI:
1. **`NEEDS INPUT`** (`ACCENT_PURPLE` / `STATUS_WARN` pulse) — Slots with an active `PendingInterrupt` (`clarification`, `risk_approval`, or `patch_consent`). Selecting the row or pressing `a` opens the centered inline modal.
2. **`WORKING`** (Animated Braille `Throbber` in `ACCENT_PURPLE` + live elapsed timer + current `ActivityEvent.summary` subtitle) — Any slot with `status == "running"`. Slots sharing a non-default `SlotProjection.group` (such as `independent_verify`) are nested under a shared group connector (`├─` / `└─`) so parallel fan-out is immediately visible.
3. **`COMPLETED`** (`STATUS_PASS` `✓`, `STATUS_FAIL` `✗`, or `FG_MUTED` `○` for `skipped`/`cancelled`) — Finished slots with exact `duration_ms` and attempt count.
4. **Empty-State & Run Launch / Switcher Modals:**
   - When `codeguardian` starts with no attached run (`active_runs` empty and no `--run-id`), the workspace displays a clean architectural empty-state card and opens the **New Run Modal (`[n]`)** pre-filled with `repo` auto-detected from `cwd`, plus editable fields for `target` (`file:symbol`), `directive`, optional `budget_usd`, and `band_override` (`proceed | review | block`). Submitting dispatches `run.start` and attaches immediately.
   - Pressing **`[l]`** opens the **Run Switcher Overlay**, querying `run.list` to switch live between active and historical runs.

### 5.3 60fps `tachyonfx` Shader & Transition Pipeline (`animations.rs`)

`main.rs` drives a fixed **`16.67ms` (60 FPS)** render tick (`Duration::from_millis(16)`), passing exact frame `delta: Duration` into `EffectManager::process_effects(delta, frame.buffer_mut(), area)` after all `ratatui` widgets render:

| Animation Trigger | `tachyonfx` Pipeline | Spatial Pattern & `CellFilter` | Duration | Visual Behavior |
|---|---|---|---|---|
| **1. TUI Boot Reveal** | `fx::parallel(&[fx::coalesce(340), fx::fade_from(BG_CANVAS, BG_CANVAS, 280)])` | `DiagonalPattern::top_left_to_bottom_right()` on `CellFilter::All` | `340ms` | Materializes borders, swarm rail, and header cleanly from pitch black. |
| **2. Swarm Parallel Fan-Out** | `fx::sequence(&[fx::sweep_in(Motion::LeftToRight, 12, 0, BG_CANVAS, 220), fx::hsl_shift_fg([12.0, 8.0, 10.0], 260)])` | `SweepPattern::left_to_right(8)` scoped to newly spawned `WORKING` slot rows | `480ms` | Sweeps pastel purple highlight across parallel slots when `independent_verify` fans out. |
| **3. Inspector Tab Switch** | `fx::coalesce(160)` | `RadialPattern::center()` scoped to right inspector inner `Rect` | `160ms` | Smoothly dissolves between `[1] Stream`, `[2] Diff`, and `[3] Blast Radius`. |
| **4. Modal Focus Dim** | `fx::darken(0.55, 180)` on background + `fx::coalesce(200)` on modal `Rect` | `CellFilter::Not(modal_area)` dimmed; `RadialPattern::center()` on modal card | `200ms` | Dims the swarm workspace and brings `PendingInterrupt`, `New Run`, or `Run Switcher` modals into focus. |
| **5. Slot Cancel / Rollback** | `fx::sweep_in(Motion::RightToLeft, 10, 0, BG_CANVAS, 240)` | Scoped to cancelled slot row + `Diff` pane banner | `240ms` | Visualizes workspace snapshot rollback and scoped slot termination. |
| **6. Targeted Retry Spark** | `fx::hsl_shift_fg([-18.0, 10.0, 14.0], 300)` | Scoped to retried slot row (`attempt` badge) | `300ms` | Pulses pastel blue when a slot resets for `clean_slate` or `prior_attempt` retry. |
| **7. Audit Chain Seal** | `fx::sweep_in(Motion::LeftToRight, 16, 0, BG_ELEVATED, 420)` | Scoped to `BUDGET & INTEGRITY` card & footer bar | `420ms` | Sweeps pastel purple into pastel blue across the `audit_head` seal after `audit.verify`. |

All animations honor `--no-animations` (or `TERM=dumb` / `CI=true`), bypassing `EffectManager` for zero-latency static frames.

### 5.4 Keyboard & Mouse Interaction Contract (`events.rs`)

| Key / Mouse | Context | Action | RPC Dispatched |
|---|---|---|---|
| `↑` / `k`, `↓` / `j` | Swarm Roster / Modal List | Move selection across swarm groups, agent slots, or run list | None (filters right stream) |
| `Enter` / `Space` | Swarm Roster | Expand/collapse phase group or pin selected agent stream | None |
| `0` | Global | Show merged all-swarm activity feed | None |
| `1` / `2` / `3` | Global | Switch right inspector tab (`Stream` / `Diff` / `Blast Radius`) | None |
| `PgUp` / `PgDn` / Mouse Wheel | Right Inspector | Scroll transcript, unified diff, or blast callers | None |
| `n` | Global / Empty State | Open **New Run Modal** (pre-filled with `cwd` repo) and submit | `run.start` |
| `l` | Global | Open **Run Switcher Overlay** and attach to selected run | `run.list` -> `run.subscribe` |
| `a` | `NEEDS INPUT` / Modal | Approve active `PendingInterrupt` (`approve` / `apply`) | `interrupt.resolve` |
| `x` | `NEEDS INPUT` / Modal | Reject/decline active `PendingInterrupt` (`reject` / `decline`) | `interrupt.resolve` |
| `i` + `Enter` | Clarification Modal | Type inline clarification answer in `tui-textarea` and submit | `interrupt.resolve` |
| `c` | Selected `WORKING` slot | Cancel only the selected slot with snapshot rollback | `run.cancel_slot` |
| `C` (Shift+C) | Selected grouped slot | Cancel the entire phase group (e.g. `independent_verify`) | `run.cancel_group` |
| `r` | Failed/cancelled slot | Trigger `clean_slate` targeted retry from last checkpoint | `run.retry_checkpoint` |
| `R` (Shift+R) | Failed/cancelled slot | Open feedback prompt and trigger `prior_attempt` guided retry | `run.retry_checkpoint` |
| `p` | Running / Paused run | Toggle run-level pause (`run.pause`) or resume (`run.resume`) | `run.pause` / `run.resume` |
| `Esc` | Any Modal | Dismiss active modal without mutating state | None |
| `q` / `Ctrl+C` | Global | Detach TUI cleanly (daemon keeps running if active run exists) | `run.unsubscribe` |

### 5.5 Rust Crate Compatibility & Startup Performance

- **Compatible Crate Resolution (`rust/crates/codeguardian-tui/Cargo.toml`):** Pin compatible versions across `ratatui`, `tachyonfx`, `tui-tree-widget`, `throbber-widgets-tui`, `tui-scrollview`, and `tui-textarea` and verify clean resolution with `cargo check --manifest-path rust/Cargo.toml -p codeguardian-tui` during `B-065`.
- **Zero-Lag Startup (`OnceLock`):** Wrap `syntect::parsing::SyntaxSet::load_defaults_newlines()` and `ThemeSet::load_defaults()` in `std::sync::OnceLock` inside `widgets.rs` so TUI cold boot stays under `30ms` instead of paying ~150ms syntax deserialization before frame 1.

---

## 6. Python CLI, Headless Rich Live Renderer & Exit-Code Contract

### 6.1 Command Tree (`python/codeguardian/cli/main.py`)

```text
codeguardian                          # Default: auto-start detached daemon if needed & launch Rust TUI
├── tui [--run-id <id>] [--no-animations]
├── daemon [--port <p>] [--foreground]
├── run --repo <path|url> --target <file:symbol> --directive <text>
│       [--band proceed|review|block] [--budget <usd>]
│       [--headless] [--no-daemon] [--json] [--sarif] [--auto-approve-low-risk]
├── resume <run_id> [--json]          # Resume paused/interrupted run via CheckpointSupervisor
├── pause <run_id> [--reason <text>]  # Pause active run gracefully
├── state <run_id> [--json]           # Print live or historical RunProjection parity snapshot
├── audit
│   └── verify [--run-id <id>] [--audit-path <path>] [--json]
├── config
│   ├── init [--force]                # Create default ~/.codeguardian/config.toml
│   ├── set-key <provider>            # Store provider API key in OS keychain
│   └── show [--json]                 # Print resolved non-secret configuration
└── skill
    ├── list [--state <state>] [--json]
    ├── show <name> [--json]
    ├── promote <name> [--to <state>] [--json]
    ├── retire <name> [--reason <text>] [--json]
    ├── rejected [--limit <n>] [--json]
    └── graph [--root <name>] [--json]
```

### 6.2 Animated `Rich` Terminal Renderer (`output/human.py`)

When `codeguardian run` executes in an interactive TTY (`--headless` on a terminal), `human.py` renders a `rich.live.Live` (`refresh_per_second=15`) swarm tree using the matching pastel purple (`#C4B5FD`) and pastel blue (`#93C5FD`) style palette, displaying live spinners per running slot, elapsed wall time, USD cost burn, and inline `rich.prompt.Confirm` / `Prompt` when a `PendingInterrupt` fires. When stdout is not a TTY or `--json` / `--sarif` is passed, `Live` is disabled and a single machine-readable document is emitted at completion.

### 6.3 Deterministic CLI Exit-Code Mapping (`G-13` & `G-33`)

| Exit Code | Meaning | Trigger Condition |
|---|---|---|
| `0` | **Success** | Run completed (`status == "completed"`) and all verifier gates passed, or query/audit/config/skill command succeeded. |
| `1` | **Verification / Gate Failure** | Run halted because deterministic gate, audit chain verification, or verifier panel failed after `K` rounds (`escalation_required` or `failed`). |
| `2` | **User / Configuration Error** | `ErrorCategory.USER` (`CONFIG_INVALID`, `REPO_NOT_FOUND`, `PATTERN_INVALID`, `FILE_NOT_FOUND`, invalid CLI flags). |
| `3` | **Authentication / Permission Error** | `ErrorCategory.AUTH` (`MODEL_AUTH_FAILED`, `REPO_AUTH_FAILED`, `APPLY_AUTH_FAILED`, `SECRET_KEYCHAIN_ERROR`). |
| `4` | **Agent Refusal / Context Exceeded (`G-33`)** | Writer/Tester/Analyst refusal OR `MODEL_CONTEXT_EXCEEDED` (HTTP `413`). Surfaced explicitly as a user-facing refusal with `suggested_action`, never a silent skip. |
| `5` | **Sandbox / Plugin / Apply Error** | `ErrorCategory.SANDBOX`, `ErrorCategory.PLUGIN`, or `APPLY_CONFLICT` / `ROLLBACK_FAILED`. |
| `6` | **Network / Provider Unavailable** | `ErrorCategory.NETWORK` or `PROVIDER_UNAVAILABLE` / `MODEL_UNAVAILABLE` / `MODEL_RATE_LIMITED`. |
| `7` | **Paused / Cancelled / Interrupted** | Run stopped in `paused` or `cancelled` state, or timed out awaiting human interrupt resolution in non-interactive mode. |
| `10` | **Internal / Storage Invariant Error** | `ErrorCategory.SYSTEM` (`SYS_INTERNAL`, `SYS_INVARIANT_VIOLATED`, `STORAGE_*`). |

---

## 7. VS Code Extension Architecture (`vscode/`)

The VS Code extension (`vscode/package.json`) isolates all WebSocket networking inside the Node Extension Host and communicates with Webviews exclusively via typed `postMessage` channels:

- **Host-Only WebSocket & Strict Webview CSP:**
  - `vscode/src/rpc_client.ts` runs solely in the Node Extension Host, authenticating against `~/.codeguardian/daemon.json` (`ws://127.0.0.1:<port>/rpc`) and replaying missed events via `(last_seq, since_event_id)` on reconnect.
  - Webview panels (`RunPanel.ts`, `BlastRadiusPanel.ts`, `DiffPanel.ts`) never open raw sockets. Instead, `ExtensionState` pushes state snapshots via `panel.webview.postMessage(...)` and receives user actions (`approveInterrupt`, `rejectInterrupt`, `cancelSlot`, `retrySlot`, `applyPatch`) via `panel.webview.onDidReceiveMessage(...)`.
  - Every Webview HTML document generates a cryptographic per-render `nonce` and enforces:
    ```text
    default-src 'none'; img-src ${webview.cspSource} data:; style-src ${webview.cspSource}; script-src 'nonce-${nonce}';
    ```
    All untrusted repository paths, symbol names, activity logs, and unified diff lines are HTML-escaped before DOM insertion.
- **Extension Components (`vscode/src/`):**
  - **`extension.ts`:** Registers commands (`codeguardian.startRun`, `codeguardian.openRunPanel`, `codeguardian.openBlastRadius`, `codeguardian.openDiff`, `codeguardian.pauseRun`, `codeguardian.resumeRun`), ensures the detached Python daemon is running, and wires `RpcClient` to `ExtensionState`.
  - **`state.ts`:** Observable store holding `RunProjection`, `ActivityEvent[]`, `PendingInterrupt | null`, and active panel references.
  - **`StatusBar.ts`:** Displays `$(pulse) CodeGuardian: <active_slot> · <BAND> · $<cost>` in the VS Code status bar and opens `RunPanel` on click.
  - **`RunPanel.ts`:** Webview displaying the live swarm tree, streaming activity log, and interactive buttons for `PendingInterrupt` approval/rejection/clarification and slot retry/cancellation.
  - **`BlastRadiusPanel.ts`:** Webview visualizing direct/transitive callers, risk score, coverage gaps, and contract assertions.
  - **`DiffPanel.ts`:** Webview rendering escaped syntax-styled unified diffs with one-click patch consent or rollback triggers.

---

## 8. Residual Closure Matrix & Explicit Boundaries

| Residual ID | Description | Phase 14 Resolution |
|---|---|---|
| **`G-1`** | Multi-process SQLite write contention | Single-writer `daemon.py` owns the SQLite connection; TUI, CLI, and VS Code read/write exclusively via daemon RPC. |
| **`G-13`** | CLI exit-code mapping missing | Implemented in `python/codeguardian/cli/commands/__init__.py` (§6.3 table) and tested in `test_output.py`. |
| **`G-32`** | Tester / Skill Curator prompt clarification formatting | Formatted cleanly in `human.py` and TUI/VS Code `clarification` interrupt modals with structured question + rationale fields. |
| **`G-33`** | Analyst `413` context-window overflow surfaced as silent `[SKIP]` | Daemon and `cli/commands/run.py` translate `MODEL_CONTEXT_EXCEEDED` / `413` into a typed refusal (`exit 4`) displaying `suggested_action_of(ErrorCode.MODEL_CONTEXT_EXCEEDED)`. |
| **`G-35`** | Scrapy fault-injection assertion predicate | Isolated to `sandtest/deep/_fault_injection.py` (outside Phase 14 scope; tracked for deep-test maintenance). |

**Explicitly Deferred Beyond Phase 14:**
- MCP client/server runtime and standalone Markdown/PR reporters (Phase 15, `B-071`–`B-075`).
- Full assembly packaging and cross-phase script `scripts/integration_phase.py` (Phase 16, `B-076`–`B-078`).
- LSP semantic rename/references layer (`G-34`, v2).

---

## 9. Block-by-Block Implementation Specification (`B-064` through `B-070`)

### Block `B-064` — Headless Daemon and RPC (5 files)
1. `python/codeguardian/cli/__init__.py` — Exports `create_app`, `DaemonServer`, `RpcRouter`, and `map_outcome_to_exit_code`.
2. `python/codeguardian/cli/main.py` — Zero-overhead `argparse` CLI entrypoint dispatching `tui`, `daemon`, `run`, `resume`, `pause`, `state`, `audit`, `config`, and `skill` subcommands; locates `codeguardian-tui` binary (or `cargo run -p codeguardian-tui` fallback in dev) and auto-spawns detached `daemon.py` when needed.
3. `python/codeguardian/cli/daemon.py` — `asyncio` WebSocket server managing `~/.codeguardian/daemon.json` lockfile (`0600`), bearer token + `Origin` header validation, `LangGraphOrchestrator` lifecycle, `RunQueryService` persistence, `20ms` projection micro-batch coalescing, and `0ms`-flush broadcast of `event.interrupt` and terminal state notifications.
4. `python/codeguardian/cli/rpc.py` — JSON-RPC 2.0 dispatcher implementing all 20 methods in §4.2 (including `audit.verify`), enforcing `idempotency_key` deduplication via `RunQueryService.execute_idempotent`, and serializing `CodeGuardianError` with `suggested_action` and `recoverable`.
5. `python/codeguardian/cli/commands/__init__.py` — Shared daemon client helper (`ensure_daemon_and_call` with `start_new_session=True` detached spawning) and deterministic exit-code mapper (`G-13`, `G-33`).

### Block `B-065` — Rust TUI Skeleton (5 files)
1. `rust/crates/codeguardian-tui/Cargo.toml` — Configures `codeguardian-tui` binary crate with compatible versions of `ratatui`, `crossterm`, `tachyonfx`, `tui-tree-widget`, `throbber-widgets-tui`, `tui-scrollview`, `tui-textarea`, `tokio`, `tokio-tungstenite`, `serde`, `serde_json`, and `syntect`.
2. `rust/crates/codeguardian-tui/src/main.rs` — Initializes alternate screen, mouse capture, panic hook restoring terminal state, `RpcClient` background task, and the 60fps (`16ms`) render loop.
3. `rust/crates/codeguardian-tui/src/app.rs` — Holds `RunProjection`, per-slot `Vec<ActivityEvent>`, selected swarm node, active right-pane tab, empty-state New Run modal state (`[n]`), Run Switcher state (`[l]`), interrupt modal input buffer (`TextArea`), and animation trigger queue.
4. `rust/crates/codeguardian-tui/src/rpc_client.rs` — Async WebSocket JSON-RPC 2.0 client handling bearer auth, `run.subscribe` with `(last_seq, since_event_id)` replay, `run.start` / `run.list` / `audit.verify`, and non-blocking `mpsc` channels to `App`.
5. `rust/crates/codeguardian-tui/src/events.rs` — Translates `crossterm::event::Event` into semantic `UiAction` variants and handles modal text editing vs. swarm hotkeys.

### Block `B-066` — Rust TUI UI and Animations (5 files)
1. `rust/crates/codeguardian-tui/src/ui/mod.rs` — Master `render(frame, app, fx_manager)` entrypoint composing header, swarm rail, inspector tabs, footer, optional interrupt/New-Run/Run-Switcher modal, `fx_manager.process_effects(...)`, and deterministic `ratatui::backend::TestBackend` frame tests.
2. `rust/crates/codeguardian-tui/src/ui/layout.rs` — Cassowary constraint solver (`Layout::default()`) partitioning header (`3` rows), body (`32%` left swarm/metrics rail, `68%` right inspector), footer (`1` row), and centered `64% x 45%` modal overlays.
3. `rust/crates/codeguardian-tui/src/ui/widgets.rs` — Implements `SwarmTreeWidget` (`Needs Input` / `Working` / `Completed` + `Throbber`), `ActivityStreamWidget` (`ScrollView` with kind badges), `DiffViewerWidget` (`OnceLock`-cached `syntect` highlighted unified diff), `BlastRadiusWidget`, `BudgetAuditCard`, `NewRunModalWidget`, `RunSwitcherWidget`, and `InterruptModalWidget`.
4. `rust/crates/codeguardian-tui/src/ui/animations.rs` — Encapsulates `tachyonfx::EffectManager` and constructors for all 7 shader effects in §5.3 (`boot_coalesce`, `swarm_fanout_sweep`, `tab_transition`, `modal_focus_dim`, `slot_rollback_sweep`, `retry_spark`, `audit_chain_seal`).
5. `rust/crates/codeguardian-tui/src/ui/theme.rs` — Defines all `#000000` / `#FFFFFF` / `#C4B5FD` / `#93C5FD` `ratatui::style::Color` and `Style` constants.

### Block `B-067` — VS Code Extension Core (5 files)
1. `vscode/package.json` — Extension metadata, activation events, commands, sidebar view container, and `codeguardian.daemonPort` / `codeguardian.autoStartDaemon` settings.
2. `vscode/tsconfig.json` — Target `ES2022`, `strict: true`, `moduleResolution: "node16"`.
3. `vscode/src/extension.ts` — Extension `activate()` / `deactivate()`, daemon lockfile reader & detached process spawner, and command bindings.
4. `vscode/src/rpc_client.ts` — Extension-Host-only WebSocket JSON-RPC 2.0 client (`ws`) with typed promises, notification event emitter, and exponential reconnect with cursor replay.
5. `vscode/src/state.ts` — Observable store holding `RunProjection`, `ActivityEvent[]`, `PendingInterrupt | null`, and active panel references broadcasting via `webview.postMessage`.

### Block `B-068` — VS Code Extension UI Panels (5 files)
1. `vscode/src/panels/RunPanel.ts` — CSP-hardened Webview panel rendering the grouped swarm roster, live activity feed, slot cancel/retry actions, and interactive `PendingInterrupt` approval/clarification form.
2. `vscode/src/panels/BlastRadiusPanel.ts` — CSP-hardened Webview panel displaying target symbol callers, risk score breakdown, band badge, and contract assertions.
3. `vscode/src/panels/DiffPanel.ts` — CSP-hardened Webview panel rendering HTML-escaped unified diffs with file headers, line stats, and patch consent controls.
4. `vscode/src/panels/StatusBar.ts` — VS Code `StatusBarItem` tracking active slot, blast band, and real-time cost burn.
5. `vscode/media/style.css` — Shared Webview stylesheet implementing the `#000000` canvas, `#FFFFFF` text, `#C4B5FD` pastel purple, and `#93C5FD` pastel blue design tokens.

### Block `B-069` — CLI Fallbacks and Headless Output (5 files)
1. `python/codeguardian/cli/output/__init__.py` — Output formatter factory selecting `HumanRenderer`, `JsonRenderer`, or `SarifRenderer`.
2. `python/codeguardian/cli/output/human.py` — Animated `Rich` `Live` swarm tree renderer for interactive terminals + deterministic plain-text fallback.
3. `python/codeguardian/cli/output/json.py` — Canonical JSON output serializer for `RunProjection`, `RunResult`, `CodeGuardianError`, `audit`, `config`, and `skill` responses.
4. `python/codeguardian/cli/output/sarif.py` — SARIF 2.1.0 log emitter mapping verifier findings and blast-radius blocks to `runs[].results[]`.
5. `python/codeguardian/cli/commands/run.py` — Implements `run` (daemon and `--no-daemon` in-process CI mode), `resume`, `pause`, `state`, `audit verify`, and `config {init,set-key,show}` subcommands, translating `413` / `MODEL_CONTEXT_EXCEEDED` into explicit refusal output (`G-33`).

### Block `B-070` — CLI Skill Commands and Integration Tests (5 files)
1. `python/codeguardian/cli/commands/skill.py` — Implements `skill list`, `skill show`, `skill promote`, `skill retire`, `skill rejected`, and `skill graph` via daemon RPC.
2. `tests/unit/cli/__init__.py` — Package init for CLI unit tests.
3. `tests/unit/cli/test_daemon.py` — Tests daemon startup/lockfile, bearer token + `Origin` auth rejection, JSON-RPC routing (all 20 methods including `audit.verify`), `idempotency_key` replay/conflict, projection micro-batch coalescing, and `0ms` interrupt flush.
4. `tests/unit/cli/test_output.py` — Tests `human.py` (`Rich` & plain), `json.py`, `sarif.py`, `--no-daemon` CI execution, all exit codes (`G-13`), and `413` refusal translation (`G-33`).
5. `tests/integration/test_ui_daemon.py` — End-to-end integration test launching `DaemonServer`, connecting dual WebSocket clients (simulating Rust TUI + VS Code extension), executing a fixture run with a `PendingInterrupt` approval and slot cancellation, verifying cursor-based reconnect replay, and validating headless `--json` and `--sarif` outputs.

---

## 10. Phase Boundary Verification Protocol (`Rule 3` & `Rule 4`)

Phase 14 is complete when all three verification tiers pass on branch `phase-14-cli`:

1. **Isolation Test:**
   ```bash
   PYTHONPATH=python pytest tests/unit/cli/ tests/integration/test_ui_daemon.py -v
   cargo test --manifest-path rust/Cargo.toml -p codeguardian-tui
   npm --prefix vscode run compile
   ```
2. **Chain Test:**
   ```bash
   PYTHONPATH=python pytest tests/ -q
   cargo test --manifest-path rust/Cargo.toml --workspace
   ```
3. **Cross-Phase Integration (`0` through `14`):**
   - Start `codeguardian daemon`, verify `codeguardian audit verify --json`, run `TestBackend` snapshot verification inside `codeguardian-tui`, execute a run against a fixture repository, approve a `PendingInterrupt`, verify live `ActivityEvent` streaming, verify `codeguardian skill list --json`, and verify `codeguardian run --headless --no-daemon --sarif` emits schema-valid SARIF 2.1.0 with exit code `0`.
   - Run `ruff check python/codeguardian/cli tests/unit/cli tests/integration/test_ui_daemon.py` and `ruff format --check` with zero warnings before committing.
