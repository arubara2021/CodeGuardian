# Design Invariants

A stochastic system requires deterministic boundaries. CodeGuardian does not trust the language model to be correct, nor does it trust the model to know when it is wrong. Instead, the system is built around seven design invariants that are enforced in code, not aspirationally in documentation.

Every invariant below is backed by a specific implementation, a test, or a real artifact from a production run. Together, they form the safety envelope that allows the pipeline to autonomously refactor code without human supervision.

---

## 1. Deterministic Evidence Beats Model Judgment

This is the central guarantee of the system. When a model's semantic judgment contradicts a deterministic signal, the deterministic signal wins.

### The Pre-Scan Veto
The `verifier_correctness` slot does not simply ask the model "is this correct?" It first runs a deterministic pre-scan over the diff and the `test_result` from the sandbox. If the pre-scan detects a failure (e.g., the characterization test failed), it flags a conflict.

If the model subsequently returns a `pass` verdict, the `apply_veto` function in `_verifier_common.py` intercepts it. It downgrades the verdict to `uncertain` and overwrites the reason:

```python
# python/codeguardian/core/agents/_verifier_common.py
def apply_veto(final_verdict: VerdictOutput, pre_scan_conflict: bool) -> VerdictOutput:
    if not pre_scan_conflict:
        return final_verdict
    if final_verdict.verdict != "pass":
        return final_verdict
    return VerdictOutput(
        role=final_verdict.role,
        verdict="uncertain",
        confidence=final_verdict.confidence,
        findings=final_verdict.findings,
        reason="deterministic pre-scan contradicted the model's pass verdict; downgraded to uncertain",
    )
```

**The Proof:** In `run-3451b2d2734f`, the pytest run failed because the system interpreter was missing the `pytest` module (`test_result: "FAIL: /usr/bin/python3: No module named pytest"`). The model read the diff, concluded the logic was sound, and confidently returned `pass` with `0.95` confidence. The pre-scan caught the contradiction. The final recorded verdict was `uncertain`.

### The Static Type Gate
Because models often generate code that passes runtime tests but fails static analysis, the `sandbox_verify` slot runs a deterministic `mypy` check.

The `_run_mypy` and `_mypy_verdict` helpers in `wiring.py` run `mypy` against the original file to establish a baseline, then against the spliced candidate. If the candidate introduces new type errors, the slot returns `FAIL: mypy: ...`. This `FAIL` prefix automatically triggers the pre-scan veto in the correctness verifier.

### The Deterministic Gate
Before any model verifier is called, `deterministic_gate.py` runs `git apply --check` to ensure the diff actually applies, and runs the characterization test. If the test fails, the gate returns `passed=False` and the verifier stack bounces the candidate without spending a single LLM token.

---

## 2. Refusal is a First-Class Outcome

A pipeline that hallucinates success is worse than a pipeline that admits failure. CodeGuardian enforces this at the schema level. Every model-backed agent can refuse, and a refusal is treated as a valid terminal state for that slot.

### Schema Enforcement
The output contracts distinguish between a successful result and a refusal. For the Tester and Writer, the schema (`SourceOutput`) allows a refusal if the text begins with `REFUSED:`. For the Verifiers, the `VerdictOutput` schema allows a `refused` verdict, provided a `reason` is attached and the `confidence` field is omitted.

### Graceful Degradation
When a model is rate-limited or unavailable, the agent converts the `CodeGuardianError` into a structured refusal rather than crashing the run.

In `analyst.py`, the `_model_refusal` method catches `MODEL_CONTEXT_EXCEEDED`, `MODEL_RATE_LIMITED`, and `MODEL_UNAVAILABLE`, returning an `AnalystResult` with `status="refused"`. The phase gate (`analyst_exit`) reads `is_refusal` and allows the pipeline to halt cleanly, rather than raising an unhandled exception.

The same pattern exists in the `skill_curator.py` agent (added in v1.4.0), ensuring that a failure to learn a skill does not abort the entire run.

---

## 3. Cross-Family Independence

A model reviewing its own code shares its own blind spots. CodeGuardian enforces verifier independence at the router level. The verifiers are never drawn from the same model family as the writer.

### Runtime Enforcement
The `fallback_router.py` tracks the family of the model used for each role in `_last_used_by_role`. When planning the attempt sequence for a verifier, it calls `_excluded_families_for`:

```python
# python/codeguardian/core/providers/fallback_router.py
def _excluded_families_for(self, role: RoleConfig) -> frozenset[str]:
    other = role.constraints.different_family_from
    if not other:
        return frozenset()
    used = self._last_used_by_role.get(other)
    if not used:
        return frozenset()
    try:
        return frozenset({self._registry.get_model(used).family})
    except CodeGuardianError as exc:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"cross-family independence cannot be enforced: ...",
        )
```

If the registry no longer contains the model used by the writer, the router raises a `SYS_INVARIANT_VIOLATED` error. It refuses to silently weaken the guarantee.

### The Side-Effect Guard
Independence also applies to retries. If a Writer generates a diff, and the verifier pipeline subsequently times out, the router must not retry the Writer if doing so would duplicate a side effect. The `side_effect_guard` context manager prevents this:

```python
@contextmanager
def side_effect_guard() -> Iterator[None]:
    token = _has_side_effect.set(True)
    try:
        yield
    finally:
        _has_side_effect.reset(token)
```

When this guard is active, `_build_plan` sets `strict_no_retry=True`, disabling both retries and fallbacks for that execution step.

---

## 4. Capability Attenuation

A subagent must never possess more authority than its parent. CodeGuardian enforces this through the lattice meet of three permission sets: the parent's authority, the agent's declared needs, and the skill manifest's declaration.

### The Monotonic Narrowing Invariant
The `capability_attenuation.py` module computes the effective permission set using `meet_permissions`. For the filesystem level, it takes the more restrictive rank (`none` < `sandbox_only` < `read_only` < `full`). For network and process spawning, it performs a logical AND.

```python
def meet_permissions(a: PluginPermissions, b: PluginPermissions) -> PluginPermissions:
    return PluginPermissions(
        filesystem=meet_filesystem(a.filesystem, b.filesystem),
        network=a.network and b.network,
        process_spawn=a.process_spawn and b.process_spawn,
        env_read=tuple(sorted(set(a.env_read) & set(b.env_read))),
    )
```

A child agent can never grant itself `network=True` if the parent has `network=False`.

### OS-Level Enforcement
Computing the set is only half the guarantee. The `permissions.py` module installs a process-wide audit hook using `sys.addaudithook`. While an agent is active (via the `plugin_active` context manager), any audited syscall (like `open`, `socket.connect`, or `subprocess.Popen`) is checked against the effective permission set. If the agent attempts an unauthorized action, the hook raises `PermissionError`, terminating the syscall before it reaches the operating system.

---

## 5. No Hallucinated References

Language models are trained to be helpful. If asked a question about a file they have not read, they will often invent a plausible answer. CodeGuardian enforces a strict rule: *Trust the tool output, not the model's memory.*

### Prompt-Level Enforcement
The base prompt (`_base/v1.1.0.md`) explicitly forbids referencing files or lines the model has not retrieved via a tool. It defines a strict refusal protocol if the model cannot find the necessary context.

### Tool-Output Authority
When an agent asks for a file's contents, the tool returns the exact bytes from the disk. This output is authoritative. If the model's generated `ContextPack` omits the target file, the Analyst agent overrides the model.

In `analyst.py`, `_run` checks the returned `ContextPack`. If the `target_path` is missing from `context_pack.files`, the agent appends it deterministically and records a warning:

```python
files_set = {f.path for f in context_pack.files}
if target_path not in files_set:
    warnings.append(f"model omitted target file {target_path!r}; added by tool evidence")
    context_pack = ContextPackOutput(
        role="analyst",
        files=(FileSpec(path=target_path, reason="target"), *context_pack.files),
        reason=context_pack.reason,
    )
```

The tool's evidence wins over the model's output shape.

---

## 6. Typed Errors with Remediation

A raw `FileNotFoundError` or an `httpx.ConnectError` is meaningless to the orchestrator. It cannot decide whether to retry, escalate, or halt. Every failure must be classified.

### The Error Taxonomy
The `taxonomy.py` module defines `CodeGuardianError`, the base exception for the system. Every raise site uses this class or a subclass. The exception carries:
- `code`: An `ErrorCode` enum (e.g., `MODEL_AUTH_FAILED`).
- `category`: An `ErrorCategory` (e.g., `AUTH`, `NETWORK`, `SANDBOX`).
- `retry_policy`: A `RetryPolicy` object defining whether it is retryable and with what backoff.
- `suggested_action`: A human-readable string guiding the operator on how to fix the issue.

### Exception Translation
The `translation.py` module provides the `@typed` decorator. It intercepts standard library exceptions and maps them to `CodeGuardianError`:

```python
_EXCEPTION_CODES: dict[type[BaseException], ErrorCode] = {
    FileNotFoundError: ErrorCode.FILE_NOT_FOUND,
    ConnectionRefusedError: ErrorCode.NET_UNREACHABLE,
    TimeoutError: ErrorCode.NET_TIMEOUT,
    ...
}
```

If an unexpected exception occurs (e.g., a bug in a library), the translator classifies it as `SYS_INTERNAL`. The orchestrator catches `SYS_INTERNAL`, logs the traceback, and marks the run as failed without retrying a deterministic bug.

---

## 7. Tamper-Evident Audit Chain

The pipeline is not just a series of function calls; it is a ledger. Every decision is recorded in a cryptographically linked audit log. If any entry is altered or deleted, the chain breaks.

### Canonical Hashing
The Rust `hash_chain.rs` module and the Python `wiring.py` writer use the exact same canonicalization logic. The payload is serialized to JSON with sorted keys and no whitespace.

```rust
// rust/crates/codeguardian-audit/src/hash_chain.rs
pub fn compute_payload_hash(payload: &Value) -> String {
    let bytes = canonical_json_bytes(payload);
    sha256_hex(&bytes)
}

pub fn compute_entry_hash(prev_hash: &str, payload_hash: &str) -> String {
    let mut input = String::with_capacity(prev_hash.len() + payload_hash.len());
    input.push_str(prev_hash);
    input.push_str(payload_hash);
    sha256_hex(input.as_bytes())
}
```

### Verification
The `codeguardian-audit` crate provides the `verify_chain` function. It reads the JSONL file line by line, recomputing the `payload_hash` and `entry_hash` and asserting that the `prev_hash` matches the previous entry's `entry_hash` (or `GENESIS` for the first entry).

If a single byte of any payload changes, the recomputed `payload_hash` will not match the stored hash, and verification will fail at that specific line.

**The Proof:** Every run produces an `audit.jsonl` file. The `cg audit` command verifies the chain offline.

```text
$ cg audit run-1c01dc869de9
Audit Chain: SEALED (SHA-256 VERIFIED) | run=run-1c01dc869de9 | entries=20 | 10ms
  Log Path:     /home/arba/.codeguardian/runs/run-1c01dc869de9/audit.jsonl
  Genesis Hash: 83e53d2ec97e5d67c0f2fcd3f2d65292189cd484b25d143a78082fa394a80be5
  Chain Tip:    a769534460d3b497f673332b884d8f0e37477e8cefbd84a023b2cd674a2cde8f
```

The audit chain is the ultimate arbiter. It does not care what the model claimed; it only knows what the pipeline recorded.
