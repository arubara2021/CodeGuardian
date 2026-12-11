# The Audit Chain

An autonomous code-refactoring agent must be held accountable for its actions. When a language model modifies a repository, the operator must be able to verify exactly what happened, which models were consulted, what prompts were sent, and what tests were run.

However, a standard text log is insufficient. A text log can be easily altered, entries can be deleted, and there is no mathematical proof that the log represents the true sequence of events. CodeGuardian solves this with a tamper-evident audit chain. Every action is cryptographically linked to the previous action. If a single byte of the history is changed, the chain breaks.

This document provides a comprehensive technical deep dive into the audit chain architecture. It covers the hashing algorithms, the canonical JSON serialization, the external anchor mechanisms, and the verification engine.

## 1. The Philosophy of Tamper-Evidence

The goal of the audit chain is not just to record events, but to make it mathematically impossible to rewrite history without detection. The system protects against three primary threat vectors:

1. **Payload Modification:** An attacker with filesystem access attempts to change the contents of a recorded entry (for example, changing a failed test result to a passing one).
2. **Tail Truncation:** An attacker deletes the last N entries of the log to hide a malicious action that occurred at the end of the run.
3. **Entry Reordering:** An attacker swaps the order of two entries to change the narrative of the run.

To achieve this, CodeGuardian relies on three pillars: SHA-256 hash chaining, canonical JSON serialization, and external anchoring.

## 2. The SHA-256 Hash Chain

The audit log is stored as a JSONL file (`audit.jsonl`). Each line in the file is a self-contained JSON object representing one entry. The entries are cryptographically linked together using a hash chain.

### 2.1 The Hashing Algorithm

The chain is built using two distinct hash calculations. First, the `payload_hash` is computed from the content of the entry. Second, the `entry_hash` is computed by combining the `payload_hash` with the `prev_hash` (the `entry_hash` of the previous entry).

```rust
// rust/crates/codeguardian-audit/src/hash_chain.rs
pub fn compute_entry_hash(prev_hash: &str, payload_hash: &str) -> String {
    let mut input = String::with_capacity(prev_hash.len() + payload_hash.len());
    input.push_str(prev_hash);
    input.push_str(payload_hash);
    sha256_hex(input.as_bytes())
}
```

The formula is exactly `entry_hash = sha256(prev_hash + payload_hash)`.

### 2.2 The Genesis Block

The first entry in any run has no previous entry to link to. It uses a hardcoded string `"GENESIS"` as its `prev_hash`.

```json
{
  "payload": { "phase": "output", "agent": "orchestrator", "result": {"status": "success"} },
  "payload_hash": "c6999f53c3b091a1d258a0cab2fc89a3205885ca95f659d26dd16f8f43dbf7e9",
  "prev_hash": "GENESIS",
  "entry_hash": "83e53d2ec97e5d67c0f2fcd3f2d65292189cd484b25d143a78082fa394a80be5"
}
```

The second entry will set its `prev_hash` to `"83e53d..."`. If an attacker modifies the payload of the first entry, its `payload_hash` changes. When the verifier recomputes the `entry_hash` using the new `payload_hash` and the `"GENESIS"` string, the resulting hash will not match the stored `"83e53d..."`. The chain breaks at entry 1.

## 3. Canonical JSON Serialization

For the hash chain to work across multiple languages (Python and Rust), both languages must compute the exact same `payload_hash` for the same logical data. If Python serializes a dictionary with keys in insertion order and Rust serializes it with keys in alphabetical order, the byte arrays will differ, and the hashes will not match.

To solve this, CodeGuardian uses Canonical JSON. The canonicalization rules are strict:

1. **Sorted Keys:** Every JSON object's keys are sorted lexicographically.
2. **No Whitespace:** There are no spaces after commas or colons.
3. **Standard Escaping:** Unicode characters are escaped according to the standard JSON specification.

```rust
// rust/crates/codeguardian-audit/src/hash_chain.rs
fn write_canonical(out: &mut Vec<u8>, value: &Value) {
    match value {
        // ...
        Value::Object(map) => {
            out.push(b'{');
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut first = true;
            for key in keys {
                if !first {
                    out.push(b',');
                }
                first = false;
                write_json_string(out, key);
                out.push(b':');
                if let Some(inner) = map.get(key.as_str()) {
                    write_canonical(out, inner);
                }
            }
            out.push(b'}');
        }
    }
}
```

Because both the Python writer (`wiring.py`) and the Rust verifier use this exact algorithm, they produce byte-for-byte identical payload hashes for the same logical entry.

## 4. The Audit Entry Schema

Every entry in the chain must conform to a strict JSON schema (`schemas/audit-entry.json`). The schema forbids additional properties, ensuring that an attacker cannot inject hidden data into the payload.

The required fields are:

| Field | Type | Description |
|---|---|---|
| `entry_id` | UUID | A unique identifier for this specific log line. |
| `run_id` | UUID | The run this entry belongs to. |
| `timestamp` | ISO 8601 | When the entry was recorded. |
| `phase` | Enum | The pipeline phase (e.g., `reconnaissance`, `refactor`, `sandbox_verify`). |
| `agent` | Enum | The agent that performed the action (e.g., `writer`, `orchestrator`). |
| `payload_hash` | String | SHA-256 of the canonical payload. |
| `prev_hash` | String | The `entry_hash` of the previous line. |
| `entry_hash` | String | SHA-256 of `prev_hash + payload_hash`. |

The schema also defines several optional sections that are populated depending on the phase:
- `model`: The model ID, provider, and version.
- `input`: The prompt hash, context hash, and directive.
- `output`: The diff hash, token counts.
- `blast_radius`: The callers, violations, score, and recommendation.
- `verification`: The verdicts from the three independent verifiers.
- `consent`: The apply request and grant status.

## 5. The Verification Engine

The verification process is deterministic and offline. The `codeguardian-audit` crate provides the `verify_chain` function, which is exposed to the CLI via the `cg audit` command.

### 5.1 The Walk

The verifier reads the JSONL file line by line. For each line, it performs three checks:

1. **Payload Integrity:** Recompute the canonical JSON of the `payload` field. Compute the SHA-256 of those bytes. Assert that it matches the stored `payload_hash`.
2. **Link Integrity:** Assert that the `prev_hash` field matches the `entry_hash` of the previous line (or `"GENESIS"` for the first line).
3. **Entry Integrity:** Recompute the SHA-256 of `prev_hash + payload_hash`. Assert that it matches the stored `entry_hash`.

```rust
// rust/crates/codeguardian-audit/src/verify.rs
if computed_payload != entry.payload_hash {
    return Err(ChainError::PayloadHashMismatch { ... });
}
if entry.prev_hash != head {
    return Err(ChainError::PrevHashMismatch { ... });
}
let computed_entry = compute_entry_hash(&entry.prev_hash, &entry.payload_hash);
if computed_entry != entry.entry_hash {
    return Err(ChainError::EntryHashMismatch { ... });
}
```

If any check fails, the walk stops immediately and reports the specific line number and the reason for the failure.

### 5.2 The CLI Output

When the operator runs `cg audit <run-id>`, the Rust CLI verifies the chain and prints the status.

```text
Audit Chain: SEALED (SHA-256 VERIFIED) | run=run-1c01dc869de9 | entries=20 | 10ms
  Log Path:     /home/arba/.codeguardian/runs/run-1c01dc869de9/audit.jsonl
  Genesis Hash: 83e53d2ec97e5d67c0f2fcd3f2d65292189cd484b25d143a78082fa394a80be5
  Chain Tip:    a769534460d3b497f673332b884d8f0e37477e8cefbd84a023b2cd674a2cde8f
```

The output confirms the number of entries checked, the genesis hash, and the final chain tip.

## 6. The Isolation Boundary

The audit chain is written by a separate native process (`codeguardian-rpcd`). The Python engine never holds a direct file handle to the `audit.jsonl` file.

When a phase completes, the Python engine sends an `audit.write` JSON-RPC request to the Rust daemon. The daemon receives the unhashed payload, applies the canonical JSON serialization, computes the hashes, and appends the line to the file.

This architecture provides a critical isolation boundary. If an attacker compromises the Python process via a malicious plugin or a prompt injection, they cannot directly modify the audit log. They can only ask the daemon to append a new entry. The daemon validates the payload against the schema and maintains the internal state of the hash chain.

## 7. External Anchoring (The Truncation Defense)

A hash chain detects modification and reordering, but it does not detect truncation. If an attacker has filesystem write access, they can delete the last N entries of the `audit.jsonl` file. The remaining entries still form a valid chain, just one that ends earlier.

To prevent this, CodeGuardian uses external anchors.

### 7.1 The File Anchor

The `FileAnchor` writes the final `entry_hash` (the chain tip) to a separate file located outside the audit directory (by default, `~/.config/codeguardian/audit-anchor.json`).

To prevent an attacker from simply updating the anchor file to match their truncated chain, the anchor is cryptographically signed using HMAC-SHA256.

The HMAC key is generated on first use and stored in the operating system's keyring (using the `keyring` Python package). The keyring is outside the audit file's trust domain. An attacker who can write the anchor file cannot forge a new signature without also compromising the OS keyring.

```json
{
  "head_hash": "a769534460d3b497f673332b884d8f0e37477e8cefbd84a023b2cd674a2cde8f",
  "prev_head_hash": "83e53d2ec97e5d67c0f2fcd3f2d65292189cd484b25d143a78082fa394a80be5",
  "signed_at": "2026-12-09T17:04:16.064280Z",
  "hmac": "8f7b6c5d..."
}
```

### 7.2 Verification Against the Anchor

The `verify_chain_against_anchor` function is run during `cg audit`. It compares the chain's re-derived head hash against the anchored head hash.

If the chain was truncated, the re-derived head will be an earlier hash. The function raises a `SYS_INVARIANT_VIOLATED` error, explicitly stating that the chain may have been truncated or replaced.

### 7.3 RFC 3161 Timestamping

For enterprise deployments that require third-party verification, CodeGuardian includes the `RFC3161Anchor`. This anchor submits the chain head to a public Time-Stamp Authority (TSA) using the `openssl` binary. The TSA returns a signed timestamp token. This proves that the chain reached a specific state at a specific point in time, making retroactive truncation immediately obvious.

## 8. Telemetry and State Persistence

The audit chain is the ultimate source of truth, but the live UI (the TUI or CLI) needs to display the current chain state without reading the entire file on every render.

When the Rust daemon appends an entry to the chain, it returns the new `entry_hash` to the Python engine. The Python engine updates the `RunProjection` object with this hash and broadcasts it to connected clients.

The `run_queries.py` service persists the `audit_head` and the `audit_verified` boolean to the `cg_run_records` table in SQLite. This allows the daemon to restore the projection state instantly if it restarts.

```python
# python/codeguardian/core/storage/run_queries.py
self.upsert_run(
    run_id=projection.run_id,
    seq=projection.seq,
    audit_head=projection.audit_head,
    audit_verified=projection.audit_verified,
    # ...
)
```

## 9. Real-World Proof

To prove the chain works, consider the run `run-1c01dc869de9`. The pipeline started at `17:03:47` and completed at `17:04:16`. It executed 11 slots, incurred a cost of $0.022, and wrote 20 audit entries.

The first entry recorded the `run_started` event. The second entry recorded the `reconnaissance` phase completion. The fourth entry recorded the `context` phase starting, including the exact permission set bound to the analyst agent.

Every entry is cryptographically linked to the one before it. The final chain tip is `a769534460d3b497f673332b884d8f0e37477e8cefbd84a023b2cd674a2cde8f`.

If a single character in the fourth entry were changed, the verifier would fail at line 4 with a `payload_hash mismatch`. If the last five entries were deleted, the verifier would pass the forward walk but fail the external anchor check with a `chain head does not match` error.

The audit chain provides a mathematically verifiable guarantee that the pipeline executed exactly as it claimed.
