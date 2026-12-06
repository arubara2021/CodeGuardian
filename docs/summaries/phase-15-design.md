
# Phase 15 — MCP and Reporters: Design Settlement

**Status:** proposed, awaiting approval
**Date:** 2026-12-06
**Branch:** `phase-15-mcp`
**Supersedes:** the thin-adapter sketch discussed before this document.

---

## Part I — What Phase 15 is for

Phases 13 and 14 built the engine and the operator surface. Phase 15 is the
**interop layer**: it makes CodeGuardian usable by other agents and by CI,
not only by an operator at a terminal.

Three jobs:

1. **MCP client (inbound).** CodeGuardian's agents call tools on external MCP
   servers. Closes the Phase 9 residual "MCP dynamic tool discovery".
2. **MCP server (outbound).** An external MCP host drives a CodeGuardian
   refactor. BUILD_ORDER §20's integration test is exactly this.
3. **Reporters.** A finished `RunResult` becomes artifacts a human or a CI
   job consumes: diff, PR description, blast summary, run summary.

---

## Part II — Why the thin-adapter design was rejected

The initial proposal was a ~40-line adapter translating SDK calls into the
Phase 4 `MCPClient` / `MCPServer` Protocols. Five findings reject it.

### II.1 Flat tool lists destroy selection accuracy

Tool-selection accuracy exceeds 90% below 30 candidate tools and falls to
approximately 13.62% as the pool grows [11]. A second measurement records a
43% baseline falling under 14% [18]. Practitioner guidance places the cliff
at 30–50 tools [17].

This is the same failure Phase 12 v2 was built to avoid: implicit skill
routing collapsed from 73.6% recall at zero distractors to 27.4% at 1,000.
A `discover_tools()` that returns every tool from every server reproduces
that collapse in the tool dimension.

**Consequence:** tool discovery must feed a *bounded selection* stage, never
a prompt directly. RAG-MCP shows retrieval-based selection more than triples
accuracy and halves prompt tokens [12].

### II.2 Flat namespaces are a documented vulnerability

Docker's mcp-gateway published advisory GHSA-m5m2-mrxf-7j7q: aggregating
backends into a flat namespace with no per-server scoping lets one server
shadow another's tool names [35]. Tracked as CVE-2026-76097 [34].

**Consequence:** every tool identity is `server:tool`. Collision is refused
at catalog admission, not resolved by last-write-wins.

### II.3 Poisoning arrives through already-trusted tools

Across 1,312 tests on 45 live MCP servers, the poisoned tool was never
executed; an already-approved tool completed the attack [6]. The carrier is
the tool's description **or its return payload** [10]. OWASP maintains a
standing MCP Tool Poisoning entry [2].

**Consequence:** scanning descriptions at admission is necessary but not
sufficient. Every tool *result* is untrusted content and must pass the same
scanner before it reaches an agent's prompt.

### II.4 Per-call sessions leak resources

The common adapter pattern opens a new `ClientSession` per invocation [15].
For stdio that is a process spawn per call. Enterprise guidance requires
connection pooling and concurrency tuning [25].

**Consequence:** a bounded, health-checked session pool with idle eviction.

### II.5 The SDK is a moving dependency

The v1→v2 migration renamed `FastMCP` to `MCPServer`, removed the
`mcp.server.fastmcp` import path, replaced `httpx` with `httpx2`, converted
protocol fields to snake_case, removed `streamablehttp_client`, and added
`opentelemetry-api` as a hard dependency [7].

**Consequence:** exactly one module imports `mcp`. Every other module in
CodeGuardian sees CodeGuardian types. SDK churn lands in one file.

---

## Part III — The layer model

```
L4  Policy      selection, namespacing, quarantine, provenance   CodeGuardian
L3  Lifecycle   session pool, health, reconnect, eviction        CodeGuardian
L2  Boundary    the only module that imports `mcp`               CodeGuardian
L1  Protocol    framing, transports, version negotiation         official SDK
```

The SDK is **not** reimplemented. Framing, stdio, Streamable HTTP, SSE, and
protocol-version negotiation are its job and stay its job. CodeGuardian owns
everything that is a *policy decision*, because those are the decisions that
must survive an SDK major version and must obey the project's existing
safety invariants.

---

## Part IV — Subsystems and invariants

### S1 `mcp/boundary.py` — anti-corruption boundary

**Invariant:** this is the only module in the repository that imports `mcp`.
It exposes CodeGuardian dataclasses and translates to/from SDK types.

- Pins the supported SDK major (`mcp>=2,<3`).
- Owns the `httpx` / `httpx2` split: CodeGuardian's provider HTTP stays on
  `httpx`; only objects handed to the SDK are `httpx2`.
- Normalises snake_case protocol fields once.

**Failure prevented:** a rename cascade across the codebase.

### S2 `mcp/session_pool.py` — connection lifecycle

**Invariant:** at most one live session per configured server, bounded by
`max_sessions`, health-checked before use, evicted after `idle_timeout_s`.

- Reconnect with exponential backoff, capped.
- A server that fails N consecutive health checks is marked degraded and
  skipped by selection, not retried in a hot loop.
- Shutdown closes every session deterministically.

**Failure prevented:** spawn-per-call, coroutine/resource leaks [15][25].

### S3 `mcp/catalog.py` — identity and provenance

**Invariant:** a tool's identity is `server:tool`. Two servers may expose the
same bare tool name; the catalog never merges them.

- Persists `(server, tool, description_hash, schema_hash, first_seen,
  last_seen, admitted)` in a new table.
- **Rug-pull detection:** if a previously admitted tool's description hash
  changes, its admission is revoked and it re-enters quarantine.
- Refuses admission on identity collision within a server.

**Failure prevented:** tool shadowing [35][34] and silent tool mutation.

### S4 `mcp/selection.py` — bounded tool retrieval

**Invariant:** an agent never receives more than `max_tools_in_context`
tool schemas, selected by relevance to the current directive and target.

- Reuses the Phase 12 retrieval machinery (`ppr`, `hydrator`, optional
  `reranker`) over the tool catalog instead of the skill graph.
- Falls back to a deterministic lexical score when the retrieval flags are
  off, so flag-off behaviour is predictable and testable.
- Records which selection stage produced each candidate, mirroring
  `RetrievalBundle.stages`.

**Failure prevented:** the 13.62% accuracy cliff [11][18].

### S5 `mcp/egress.py` — permission scope

**Invariant:** an outbound MCP call runs inside a host-allowlisted scope and
inside the caller's attenuated permission set. Authority can only narrow.

- Adds `mcp_client_scope(allowed_hosts, server_name=...)` to
  `core/plugins/permissions.py`, mirroring `model_inference_scope`.
- The effective permission set is the meet of the agent's set and the
  server's declared set, computed by `capability_attenuation`.
- Every dispatch writes one audit entry naming server, tool, and the
  narrowed dimensions.

**Failure prevented:** unscoped egress; audit-hook bypass.

### S6 `mcp/quarantine.py` — untrusted content

**Invariant:** no external tool description or result reaches a prompt
without passing the Phase 12 admission scanner.

- Descriptions and input schemas are scanned at catalog admission.
- **Every call result is scanned before return.** This is the vector the
  1,312-test study identified [6].
- Results are size-capped; a truncated result carries an explicit marker.
- Each result carries a provenance pin: server, tool, catalog hash,
  timestamp, scan verdict.

**Failure prevented:** indirect prompt injection through a trusted tool.

### S7 `mcp/server_facade.py` — outbound capability surface

**Invariant:** an MCP tool exposed by CodeGuardian executes through the
daemon's RPC surface. It never constructs an orchestrator.

- Curated tool set, not a 1:1 mirror of all 23 RPC methods.
- Reuses bearer auth, idempotency keys, and the audit chain.
- Read-only tools are separated from mutating tools; mutating tools require
  an explicit capability grant.

**Failure prevented:** a second SQLite writer and a split audit chain — the
exact split-brain Phase 14 STEP 9 removed.

### S8 `mcp/interrupt_bridge.py` — elicitation

**Invariant:** a CodeGuardian tool that needs operator input raises the
existing `PendingInterrupt`, not the SDK's `ctx.elicit`.

- Protocol 2026-07-28 removed server-initiated requests; `ctx.elicit` raises
  `NoBackChannelError` on a modern connection [7].
- The existing `InterruptManager` is transport-agnostic and persisted, so an
  MCP-originated interrupt is resolvable from `cg resume` or the TUI.

**Failure prevented:** a tool that dead-ends on a modern client.

---

## Part V — Reporters

Reporters are a separate concern from MCP and carry no protocol risk.

**Content generators** (`core/reporting/`): `diff.py`, `pr_description.py`,
`blast_summary.py`, `run_summary.py`. Each reads a `RunResult`'s artifact
paths. After Phase 14 STEP 11, `audit_path` resolves correctly, so
`run_summary` can cite the verified chain.

**Format layer**: `json_reporter.py`, `markdown_reporter.py`.

**SARIF is not rewritten.** Four writers already exist:

1. `plugins_bundled/reporters/sarif_reporter/plugin.py` (Phase 9)
2. `local/verify.rs::render_verify_sarif` (Phase 14)
3. `local/mod.rs::render_local_check_sarif` (Phase 14)
4. `lib.rs::sarif_from_run_payload` (Phase 14 STEP 12)

The two Rust writers serve the native path with no Python available; that is
a legitimate reason for a second implementation. A fifth in Python is not.
`core/reporting` delegates SARIF to the bundled plugin.

**Schema constraint:** `schemas/run-summary.json` v1.1 is
`additionalProperties: false` with a fixed finding-type enum and an
`extensions` bag. `run_summary.py` must validate against it unchanged. No
schema version bump.

---

## Part VI — Block plan

### Phase 15a — inbound client and reporters

| Block | Files |
|---|---|
| B-071a | `mcp/__init__.py`, `mcp/boundary.py`, `mcp/transports.py`, `mcp/session_pool.py` |
| B-071b | `mcp/catalog.py`, `mcp/egress.py`, `mcp/quarantine.py`, `migrations/008_mcp_catalog.sql` |
| B-071c | `mcp/selection.py`, `mcp/client.py`, `config/schema.py` (UPDATE), `config/defaults.py` (UPDATE) |
| B-073 | `reporting/__init__.py`, `reporting/diff.py`, `reporting/pr_description.py`, `reporting/blast_summary.py`, `reporting/run_summary.py` |
| B-074 | `reporting/json_reporter.py`, `reporting/markdown_reporter.py`, `tests/contracts/test_reporter_contract.py` (UPDATE) |
| B-075a | `tests/unit/core/test_mcp_catalog.py`, `test_mcp_selection.py`, `test_mcp_quarantine.py`, `test_mcp_session_pool.py` |

### Phase 15b — outbound server

| Block | Files |
|---|---|
| B-072 | `mcp/server.py`, `mcp/server_facade.py`, `mcp/tools.py`, `mcp/interrupt_bridge.py` |
| B-075b | `tests/contracts/test_mcp_client_contract.py`, `test_mcp_server_contract.py`, `tests/integration/test_mcp_integration.py` |

---

## Part VII — Rule 1 escalations required

| File | Nature |
|---|---|
| `core/config/schema.py` | additive `[mcp]` section; every feature flag defaults false |
| `core/config/defaults.py` | additive `DEFAULT_MCP_*` constants |
| `core/plugins/permissions.py` | additive `mcp_client_scope`, mirroring `model_inference_scope` |
| `core/skills/security.py` | reuse the admission scanner on tool payloads; additive entry point only |
| `tests/contracts/test_reporter_contract.py` | extend `_REPORTER_NAMES`; existing SARIF assertions untouched |

No edit to the orchestrator, the loop, the registry, the evidence bus, or the
verifier stack. Those remain structural invariants.

---

## Part VIII — Verification

**Isolation.** New MCP unit tests pass with no network. The SDK is exercised
through an in-memory transport; no test contacts a live server.

**Security gates (each is a test, not a claim).**
- A poisoned description is refused at catalog admission.
- A poisoned **result** from an already-admitted tool is quarantined and
  never reaches the prompt.
- Two servers exposing `read_file` produce two distinct catalog identities.
- A changed description hash revokes admission.
- Selection never returns more than `max_tools_in_context` candidates.
- An MCP call outside the host allowlist raises `PermissionError`.

**Server gates.**
- An MCP tool call produces exactly one `runs` row and one audit chain.
- A second concurrent MCP client cannot create a second SQLite writer.
- An interrupt raised over MCP is resolvable from `cg resume`.

**Chain.** Full pytest remains green; `cli_gate.sh` remains ALL GREEN;
`cargo clippy --workspace --all-targets -D warnings` and `cargo fmt --check`
remain clean.

---

## Part IX — What Phase 15 does NOT deliver

| Residual | Reason |
|---|---|
| MCP resources and prompts | only tools are needed; the other two primitives are unexercised surface |
| Server composition / universal proxying | CodeGuardian is not an aggregator |
| OpenAPI auto-generation | no REST surface to generate from |
| Client-side sampling | deprecated, and removed on protocol 2026-07-28 [7] |
| Cross-process plugin crash isolation | unchanged Phase 9 residual |
| Graceful pause at a phase boundary | Phase 14 deferred item, still open |

---

## Part X — References

[2] OWASP — MCP Tool Poisoning
[6] Armo — MCP Prompt Injection: 1,312 tests across 45 live servers
[7] MCP Python SDK — v1 to v2 migration guide
[10] OX Security — Indirect prompt injection in AI coding tools
[11] RAG-MCP coverage — tool-selection accuracy vs pool size
[12] Writer Engineering — RAG-MCP
[15] LangChain MCP Adapters reference
[17] deepseek-harness discussion — deferring tool schemas
[18] MCP context-window bloat measurement
[25] Performance tuning MCP servers under enterprise load
[34] CVE-2026-76097
[35] Docker mcp-gateway advisory GHSA-m5m2-mrxf-7j7q
