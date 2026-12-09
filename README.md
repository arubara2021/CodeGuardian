# CodeGuardian

An autonomous code-refactoring agent. It analyzes a repository, computes the blast radius of a target function, produces a characterization test, writes a refactor, tests it in an isolated sandbox, and has the result judged by three independent verifiers. Every decision is recorded in a tamper-evident, hash-chained audit log.

CodeGuardian is not a code-completion assistant. It is a pipeline in which every stage can refuse, and where deterministic evidence overrides model judgment.

---

## Table of Contents

- [CodeGuardian](#codeguardian)
  - [Table of Contents](#table-of-contents)
  - [What it does](#what-it-does)
  - [Architecture](#architecture)
  - [The pipeline](#the-pipeline)
    - [The correctness verifier is special](#the-correctness-verifier-is-special)
  - [Design invariants](#design-invariants)
  - [Installation](#installation)
    - [Sandbox dependencies](#sandbox-dependencies)
  - [Quick start](#quick-start)
  - [CLI reference](#cli-reference)
  - [Configuration](#configuration)
  - [Model providers](#model-providers)
    - [Routing behavior](#routing-behavior)
    - [Using a local CPU model](#using-a-local-cpu-model)
  - [Sandboxing](#sandboxing)
  - [The audit chain](#the-audit-chain)
  - [Output contracts](#output-contracts)
  - [Permission model](#permission-model)
  - [MCP server](#mcp-server)
  - [Project layout](#project-layout)
  - [Testing](#testing)
  - [Known limitations](#known-limitations)
  - [License](#license)

---

## What it does

Given a target function and a directive such as `add type hints`, CodeGuardian:

1. Builds a **Code Property Graph** (CPG) of the repository using a native Rust kernel.
2. Computes the **blast radius**: which callers depend on the target, what contracts they assume, and a recommendation of `proceed`, `review`, or `block`.
3. Asks an **analyst** model to produce a structured refactor specification.
4. Asks a **tester** model to write a characterization test that captures current behavior.
5. Asks a **writer** model to produce the refactored function.
6. **Splices** the candidate into the target file and runs the characterization test inside a bubblewrap sandbox.
7. Has the diff reviewed by three **independent verifiers** — correctness, security, and contract — that are deliberately drawn from a different model family than the writer.
8. Records every step in a hash-chained audit log.

A run can end in success, in an honest refusal, or in a paused interrupt asking the operator a clarifying question. Refusal is a first-class, valid outcome at every model-backed stage.

---

## Architecture

CodeGuardian is three layers:

- **A native Rust kernel** (`codeguardian-core`, `codeguardian-rpcd`). Builds the CPG across eight languages, answers graph queries, computes blast radius, and exposes a sandbox-execution RPC daemon.
- **A Python engine** (`python/codeguardian`). The daemon, the orchestrator, the agents, the model router, the plugin/permission system, prompt rendering and validation, and storage.
- **A model layer** that is provider-agnostic. Cloud providers and OpenAI-compatible local runtimes (Ollama, llama.cpp, LM Studio, vLLM, Groq) are treated identically. Every LLM call goes through one `ModelProvider` interface.

The daemon is a headless process. The CLI talks to it over RPC. Runs are async and survive restarts through checkpointing and resume.

---

## The pipeline

A run walks the **legacy graph**, eleven slots in order. The first two are deterministic Rust-backed; the rest are model-backed unless noted.

| # | Slot | Kind | Produces |
|---|------|------|----------|
| 1 | `recon` | deterministic | CPG bytes, hierarchical index of files and symbols |
| 2 | `blast` | deterministic | Ranked callers, contract assertions, coverage gaps, blast score, recommendation |
| 3 | `analyst` | model | `RefactorSpec` + validated context pack; may ask for clarification or refuse |
| 4 | `tester` | model | Characterization test that must pass on the *original* code |
| 5 | `writer` | model | One or more refactored-function candidates |
| 6 | `sandbox_verify` | deterministic | Spliced file, unified diff, pytest result inside the sandbox |
| 7 | `verifier_correctness` | model | `pass` / `fail` / `uncertain` / `refused` verdict |
| 8 | `verifier_security` | model | Verdict focused on security-relevant changes |
| 9 | `verifier_contract` | model | Verdict focused on caller-contract preservation |
| 10 | `skill_curator` | model | Optional skill proposal distilled from the run |
| 11 | `project_test_suite` | deterministic | The project's own test suite (runs when applying) |

Each slot is **gated**. A gate inspects the slot's output and refuses to continue if the output is unusable. For example, the analyst's exit gate rejects a run when the analyst produced no spec; the verifiers cannot run until `sandbox_verify` has produced a result.

### The correctness verifier is special

It performs a **deterministic pre-scan** of the diff before consulting the model. If the deterministic scan contradicts the model's verdict — for example, the characterization test failed but the model said `pass` — the verdict is **downgraded**. Tool evidence beats model judgment. This is the central guarantee of the system and has been observed firing on real runs.

---

## Design invariants

These are enforced in code, not aspirational:

- **Deterministic evidence beats model judgment.** A verifier's optimistic verdict is overridden when deterministic signals disagree.
- **Refusal is valid.** Every model-backed agent may refuse. A refusal without a reason is rejected; a refusal with a reason is a complete answer.
- **No hallucinated references.** Prompts instruct agents never to cite a file, caller, or contract they have not read through a tool.
- **Cross-family independence.** The three verifiers are excluded from the model family that produced the writer's candidate. This is enforced by the router from runtime state, not by configuration.
- **Capability attenuation.** Each agent's permissions are narrowed to the minimum its role needs. An analyst cannot write; a model call cannot spawn processes.
- **Typed errors with remediation.** Failures surface as `CodeGuardianError` with an `ErrorCode`, a category, a message, and a suggested action. No raw HTTP or SDK exceptions escape the provider layer.
- **Reasoning models are budgeted.** Models that spend tokens thinking before emitting are given explicit `max_tokens` headroom so reasoning cannot consume the entire budget and return empty text.

---

## Installation

CodeGuardian requires Python 3.12 and a Rust toolchain for the native kernel.

```bash
# Python environment
python -m venv .venv
source .venv/bin/activate

# Build the native kernel and the sandbox RPC daemon
cargo build --release -p codeguardian-rpcd

# Install the Python package
pip install -e .

# Verify the environment
cg config doctor
```

`cg config doctor` checks the Python runtime, the SQLite database, every configured provider, the bubblewrap binary, and reports per-component `pass` / `warn` status.

### Sandbox dependencies

The characterization test runs with the system interpreter inside bubblewrap. Install what the tests need **outside** the venv, because the sandbox uses `/usr/bin/python3`:

```bash
sudo apt-get install -y python3-pytest
# optional static-type checking
sudo apt-get install -y mypy   # or: pip install --break-system-packages mypy
```

---

## Quick start

```bash
# Point at a repository containing the function you want to refactor
cg run --repo ~/myproject --target module.py:my_function --directive "add type hints" --json
```

A dry run (analysis only) is the default. The command returns a JSON projection describing every slot, the cost, and the audit head.

To read the result of a completed run:

```bash
cg audit <run-id>
```

---

## CLI reference

| Command | Purpose |
|---------|---------|
| `cg run --repo <path> --target <file>:<symbol> "<directive>"` | Run the full pipeline against a target function |
| `cg recon` | Build the CPG and hierarchical index without running model stages |
| `cg blast <file>:<symbol>` | Compute and print the blast radius for a symbol |
| `cg verify` | Verify the audit chain of a run |
| `cg check` | Local, keyless checks that do not require a model |
| `cg daemon start` / `restart` / `stop` | Manage the headless daemon |
| `cg audit <run-id>` | Print the hash-chained audit log for a run |
| `cg config doctor` | Health-check the environment and providers |
| `cg mcp` | Serve CodeGuardian as an MCP server |

`--json` produces structured output. `--target` accepts `<file>` or `<file>:<symbol>`; without a symbol the first declaration in the file is used.

---

## Configuration

Configuration lives in `~/.codeguardian/config.toml`. Top-level sections: `general`, `models`, `providers`, `storage`, `sandbox`, `skills`, `mcp`, `exclusions`.

A minimal local-provider setup:

```toml
[general]
mode = "legacy"

[providers.local]
base_url = "http://127.0.0.1:8080/v1"

[sandbox]
memory_limit_mb = 1024
cpu_limit_cores = 2
```

A local provider requires **no API key**. Its registry entry declares `api_key_source = "none"`, and the auth gate accepts a configured `local` provider without demanding a cloud credential.

Environment variables honored:

- `GROQ_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`
- `CODEGUARDIAN_HOME` — config/data root (default `~/.codeguardian`)
- `CODEGUARDIAN_MODEL_TIMEOUT_S` — HTTP timeout for model calls. Raise this for slow CPU inference (e.g. `600`).
- `CODEGUARDIAN_RPCD_BIN` — explicit path to `codeguardian-rpcd`

---

## Model providers

Roles are resolved by **constraint**, not by name. Each role declares requirements:

| Role | Requires | Notes |
|------|----------|-------|
| `analyst` | `reasoning` | Produces the spec |
| `tester` | `coding` | Produces the characterization test |
| `writer` | `coding`, frontier tier | The only role forced to the highest tier |
| `correctness_verifier` | `reasoning`, family ≠ writer | Cross-family |
| `security_verifier` | `reasoning`, family ≠ writer | Cross-family |
| `contract_verifier` | `reasoning`, family ≠ writer | Cross-family |
| `skill_curator` | — | Cheapest eligible model |

Models are declared in `python/codeguardian/core/providers/metadata.json` with `tier`, `family`, `capabilities`, and per-million-token pricing. The router discovers live models from each provider at planning time; it never reads a hardcoded model list.

### Routing behavior

- A role may be `auto`, `pinned`, or `chain`. Pinned roles use exactly the named model.
- Models are scored `quality − cost` and ordered. Budget pressure downgrades the target tier; objective escalation signals (schema violation, pre-check failure) raise it.
- A model that fails permanently or exhausts retries enters cooldown. **Context-window overflow is not cooled down** — it is request-specific.
- `blast_band_override = "block"` forces the frontier tier for the writer and the three verifiers; `"proceed"` forces the standard tier.

### Using a local CPU model

Any OpenAI-compatible server works: Ollama, llama.cpp `llama-server`, LM Studio, vLLM.

```bash
# llama.cpp example
llama-server -m model.gguf --host 0.0.0.0 --port 8080 -c 16384
```

Set `providers.local.base_url` to the server's `/v1` endpoint. For reasoning local models, raise the tester/writer `max_tokens` so reasoning does not exhaust the budget and return empty text.

---

## Sandboxing

The characterization test and the spliced candidate run in **bubblewrap** via the Rust `codeguardian-rpcd` daemon. The sandbox:

- Is rooted at the run's clone directory.
- Uses the **system** Python interpreter (`/usr/bin/python3`), not the venv — install test dependencies system-wide.
- Restores the original file after the test, whatever the outcome.
- Runs with network disabled during dependency installation by default.
- Has configurable memory, CPU, and process limits from `config.toml`.

The sandbox returns one of `PASS`, `FAIL: <stderr>`, or `SKIPPED: no characterization test available`.

---

## The audit chain

Every run writes `~/.codeguardian/runs/<run-id>/audit.jsonl`. Each entry is:

```json
{
  "payload": { "phase": "...", "agent": "...", "result": { } },
  "payload_hash": "<sha256 of canonical payload>",
  "prev_hash":    "<hash of previous entry, or GENESIS>",
  "entry_hash":   "<sha256(prev_hash + payload_hash)>"
}
```

The Python writer and the Rust verifier (`codeguardian-audit`) produce identical hashes for the same logical entry. `cg audit <run-id>` and `cg verify` recompute the chain and report whether it is intact.

---

## Output contracts

Every role's output is validated against a schema or parsed as source. A malformed response is treated as a refusal, never as silent success.

| Role family | Shape |
|-------------|-------|
| Verifiers | JSON with `verdict` ∈ `pass`/`fail`/`uncertain`/`refused`, `confidence` ∈ [0,1], and `findings`. `fail` requires at least one finding; `refused` requires a reason. |
| Tester / Writer | Source text. If the first line starts with `REFUSED:`, the rest is the refusal reason. Otherwise the whole text is code. |
| Analyst | JSON with a `files` array (each `path` + `reason`) and a top-level `reason`. |
| Skill curator | JSON with `skill_name`, `skill_markdown`, and `confidence` ∈ [0,1]. |

Prompts are versioned pairs: a shared `prompts/_base/v<version>.md` and a role-specific `prompts/<role>/v<version>.md`. A role prompt at `v1.0.0` pairs with base `v1.0.0` only. Rendering is strict: missing variables, unbalanced `{{ }}`, and injection attempts are rejected.

---

## Permission model

Runtime enforcement is built on `sys.addaudithook`. A plugin's declared permissions are binding while its context is active.

**Filesystem levels:** `none`, `sandbox_only`, `read_only`, `full`.

**Agent modes:** `plan` (read-only tools), `auto-edit` (read + write), `workspace` and `yolo` (all action kinds).

**Scopes:**

- `plugin_active` — binds a plugin's permission set for the current thread.
- `model_inference_scope` — around a model HTTP call: `filesystem="read_only"`, `network=True` restricted to the endpoint host, `process_spawn=False`.
- `sandbox_scope` — sets the sandbox root and optional trusted read-only paths.
- `mcp_client_scope` — host-allowlisted egress for an outbound MCP tool call.

Known, documented limitations: env reads are not auditable; C extensions bypass the hook; threads spawned by a plugin do not inherit the context.

---

## MCP server

CodeGuardian can serve its tools over the Model Context Protocol:

```bash
cg mcp --transport stdio
cg mcp --transport http --host 127.0.0.1 --port 8931
```

The HTTP transport forwards the configured host and port to the underlying server. Tool admission, result quarantine, and reporter formats (JSON, SARIF, plain) are governed by the MCP policy layer.

---

## Project layout

```
python/codeguardian/
  cli/                     wiring root, daemon, RPC router
  core/
    agents/                recon, blast, analyst, tester, writer,
                           sandbox_verify, three verifiers, skill_curator
    orchestrator/          legacy graph, slot resolver, loop, checkpointing,
                           capability attenuation, cost ledger
    plugins/               permission enforcement, context runtime
    prompts/               renderer, schema validation, versioning, eval harness
    providers/             model registry, fallback router, adapters, metadata.json
    sandbox/               bubblewrap backend
    skills/                skill library, governor, graph
    storage/               SQLite store, migrations, run queries
  interfaces/              provider-agnostic protocols (model, orchestrator, sandbox)
rust/                      native kernel + codeguardian-rpcd
prompts/                   _base and per-role versioned prompt files
schemas/                   artifact JSON schemas
tests/                     unit, contract, integration, e2e
```

---

## Testing

- **2060+ tests** across unit, contract, integration, and end-to-end suites.
- **17/17 cross-phase integration sweep**: every phase's public API exercised in one process.
- `scripts/cli_gate.sh` gates the CLI surface.
- `scripts/integration_phase.py` runs the cross-phase sweep.
- `scripts/preflight.py` checks syntax, the runtime contract, and daemon wiring.

Run the full suite:

```bash
pytest tests/ -q
python scripts/integration_phase.py
bash scripts/cli_gate.sh
```

---

## Known limitations

Stated plainly:

- **Blast radius is same-file.** Bundled language plugins resolve callers within the target file only; cross-file callers are not yet surfaced.
- **No static type check in the verification chain.** `sandbox_verify` runs pytest but not mypy/pyright, so a syntactically valid but type-incorrect annotation can pass.
- **The tester receives only the file skeleton.** The function body is fetched but not passed to the tester prompt; the tester can refuse when it cannot infer behavior from the signature alone.
- **The tester's own sandbox self-validation is not wired** in the default path; `sandbox_verify` covers the behavior check instead.
- **The skill curator can fail to produce valid JSON** under small reasoning models, in which case no skill is learned (non-fatal).
- **Free-tier provider rate limits** (input tokens per minute) can abort the verifier stage. Pacing runs, pinning roles to less-throttled models, or a paid tier removes this.
- **The `apply` path** (write-back, rollback, consent records) exists but is exercised less than the analysis-only path.

---

## License

Apache-2.0.
