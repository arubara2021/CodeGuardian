# The First Run

You have installed CodeGuardian. You have initialized a Git repository, configured your API keys, and executed the pipeline. The terminal has returned a status of `passed: true`.

In a standard AI chat application, the story would end here. You would assume the code is correct because the model generated it.

CodeGuardian is not a standard chat application. The `passed: true` status is not a guarantee of semantic correctness. It is a structural acknowledgement that the eleven-slot pipeline executed without hitting a refusal or a hard crash. To know whether the refactor is actually safe, you must inspect the artifacts.

The first run is not about getting the result. It is about learning to trust the system by examining the evidence it leaves behind. This document walks through the anatomy of a completed run, showing exactly how to read the artifacts, verify the deterministic gates, and interpret the cryptographic audit chain.

## 1. Locating the Artifacts

Every run produces a directory of artifacts. These are not temporary files. They are the persistent, auditable record of the run.

The artifact directory is deterministic. It is keyed by the repository hash and the run ID.

```bash
~/.codeguardian/artifacts/repos/<repo_hash>/runs/<run_id>/
```

Inside this directory, you will find a `slots/` folder. Every phase of the pipeline writes a JSON file to this folder.

```bash
ls ~/.codeguardian/artifacts/repos/<repo_hash>/runs/<run_id>/slots/
```

The output will list the slots:

```text
recon.json
blast.json
analyst.json
tester.json
writer.json
sandbox_verify.json
verifier_correctness.json
verifier_security.json
verifier_contract.json
skill_curator.json
project_test_suite.json
```

To understand the run, you must read these files in order.

## 2. Reading the Blast Radius (`blast.json`)

Before you look at the generated code, you must look at the risk. The `blast.json` artifact is the first line of defense.

Open the file and look at the `blast_score` and the `recommendation`.

```json
{
  "target_path": "calc.py",
  "target_qualified_name": "clamp",
  "blast_score": 18,
  "recommendation_raw": "proceed",
  "direct_callers": [
    {"qualified_name": "test_clamp_below", "path": "test_calc.py", "line": 3},
    {"qualified_name": "test_clamp_in_range", "path": "test_calc.py", "line": 6},
    {"qualified_name": "test_clamp_above", "path": "test_calc.py", "line": 9}
  ],
  "transitive_callers": [],
  "unresolved_call_sites": 0
}
```

**How to interpret this:**
- **`blast_score: 18`**: This is a low-risk score. The pipeline has determined that the target function is not a critical hub in the repository.
- **`direct_callers`**: The engine found three callers in `test_calc.py`. This is the proof that the Rust kernel resolved cross-file dependencies. If this array were empty, you would know the engine only scanned `calc.py` and missed the tests.
- **`recommendation_raw: "proceed"`**: Because the score is below the `REVIEW_THRESHOLD` (31), the pipeline will continue without requiring manual approval.

**What if the score was higher?**
If the `blast_score` was 75 and the recommendation was `"block"`, the pipeline would have halted. It would not have proceeded to the `analyst` slot. The `blast.json` file would be the final artifact produced. You would be forced to review the `contract_violations` array to see exactly which callers rely on implicit assumptions that the refactor might break.

## 3. Reading the Safety Net (`tester.json`)

The `tester` slot is responsible for writing a characterization test that locks in the current behavior of the target function. The test must pass on the original code.

```json
{
  "test_file": "import pytest\nfrom calc import clamp\n\ndef test_clamp_below():\n    assert clamp(0, 1, 10) == 1\n\ndef test_clamp_in_range():\n    assert clamp(5, 1, 10) == 5\n\ndef test_clamp_above():\n    assert clamp(20, 1, 10) == 10\n",
  "is_valid": true,
  "is_refusal": false,
  "attempts": 2,
  "test_quality": {
    "assertion_count": 20
  }
}
```

**How to interpret this:**
- **`test_file`**: The actual source code of the test written by the model.
- **`is_valid: true`**: The test was parsed successfully, and every test function contains at least one assertion.
- **`attempts: 2`**: The model failed on its first attempt. It generated a test that failed in the sandbox (perhaps it assumed the wrong return type). The tester read the failure trace, fed it back to the model, and requested a new test. The second test passed. This proves the tester's internal retry loop is working.
- **`assertion_count: 20`**: The final test file contains 20 assertions. A high assertion count means the model generated a robust test, not just a superficial smoke test.

If `is_refusal` was `true`, the pipeline would have halted. The `refusal_reason` field would explain why. For example, if the model could not infer the behavior from the function signature alone, it would refuse with a message like `"model unavailable: MODEL_RATE_LIMITED"` or `"target_missing"`.

## 4. Reading the Synthesis (`writer.json`)

The `writer` slot generates the refactored code. It does not produce a single output; it produces a ranked list of candidates.

```json
{
  "candidates": [
    {
      "source": "def clamp(value: int, low: int, high: int) -> int:\n    if value < low:\n        return low\n    if value > high:\n        return high\n    return value\n",
      "compliance_score": 1.0,
      "diff_size": 1,
      "verification": {
        "splices": true,
        "parses": true,
        "tests_pass": true
      }
    }
  ],
  "status": "success",
  "total_attempted": 3
}
```

**How to interpret this:**
- **`source`**: The refactored code. The first line shows the model inferred `int` for the parameters and the return type. This is the correct semantic inference.
- **`verification.tests_pass: true`**: The writer spliced this candidate into the original file and ran the characterization test in the sandbox. It passed.
- **`total_attempted: 3`**: The writer generated three candidates. It evaluated each one. It ranked the one shown here as the highest quality.

If the `source` had used `object` annotations (e.g., `def clamp(value: object, low: object, high: object)`), the `tests_pass` field might still be `true` because the runtime test passed. But this is exactly why the `sandbox_verify` slot exists.

## 5. Reading the Deterministic Gate (`sandbox_verify.json`)

The `sandbox_verify` slot is the final, unyielding safety barrier. It runs before the LLM verifiers. It does not trust the Writer. It does not trust the Tester. It only trusts the static analysis and the runtime environment.

```json
{
  "ok": true,
  "refused": false,
  "test_result": "PASS",
  "test_exit_code": 0,
  "summary": "characterization test passed (exit=0); mypy passed",
  "diff": "diff --git a/calc.py b/calc.py\n..."
}
```

**How to interpret this:**
- **`test_result: "PASS"`**: The `pytest` suite executed successfully. The diff did not break the behavior.
- **`summary: "...mypy passed"`**: The static type check passed. The `mypy` gate is the mitigation for Defect 01. If the model had used `object` annotations, `mypy` would have failed here.
- **`diff`**: The exact unified diff that would be applied to the repository.

**What if `mypy` failed?**
If the Writer produced a candidate with `object` annotations, the `test_result` string would be:
```text
FAIL: mypy: calc.py:3: error: Unsupported left operand type for < ("object")
```
The `sandbox_verify` slot would return `ok: false`. The correctness verifier would read the `FAIL` prefix, trigger the pre-scan veto, and downgrade the model's verdict to `uncertain`.

## 6. Reading the Independent Verifiers (`verifier_*.json`)

Once the candidate passes the deterministic gate, it is sent to three independent verifiers. They evaluate the diff against the original code.

```json
{
  "verdict": {
    "verdict": "pass",
    "confidence": 0.92,
    "reason": "behavioral equivalence maintained"
  },
  "pre_scan": {
    "test_result": "PASS"
  },
  "pre_scan_conflict": false,
  "blind_prediction": "pass",
  "informed_verdict": "pass"
}
```

**How to interpret this:**
- **`verdict.verdict: "pass"`**: The model independently confirmed that the diff is safe.
- **`pre_scan.test_result: "PASS"`**: The deterministic pre-scan agrees with the model.
- **`pre_scan_conflict: false`**: The model and the tool agree. The `apply_veto` function was not triggered.
- **`blind_prediction` vs `informed_verdict`**: The blind prediction is derived from the spec-level evidence (the test result). The informed verdict is the model's actual output. Since both are `pass`, there is no disagreement.

If the model returned `pass` but the pre-scan saw `FAIL`, the `pre_scan_conflict` flag would be `true`, and the verdict would be `uncertain`. This is the proof that the system does not trust the model.

## 7. Verifying the Audit Chain (`audit.jsonl`)

The final step in your first run is to verify the cryptographic audit chain. This ensures that no entry was altered or deleted after the run completed.

The audit log is written by the Rust daemon to `~/.codeguardian/runs/<run_id>/audit.jsonl`.

Run the verification command:

```bash
cg audit run-abc123def456
```

The output confirms that the SHA-256 hash chain is intact.

```text
Audit Chain: SEALED (SHA-256 VERIFIED) | run=run-abc123def456 | entries=20 | 10ms
  Log Path:     /home/user/.codeguardian/runs/run-abc123def456/audit.jsonl
  Genesis Hash: 83e53d2ec97e5d67c0f2fcd3f2d65292189cd484b25d143a78082fa394a80be5
  Chain Tip:    a769534460d3b497f673332b884d8f0e37477e8cefbd84a023b2cd674a2cde8f
```

Each entry in the chain is cryptographically linked to the previous one. If the fourth entry had its payload altered, the `payload_hash` would change. The recomputed `entry_hash` would not match the `entry_hash` of the fifth entry. The chain would break at line 4.

The external anchor (`~/.config/codeguardian/audit-anchor.json`) stores the final `Chain Tip`. If an attacker deleted the last five entries, the truncated chain would produce a different `Chain Tip`. The verifier would catch the mismatch.

## 8. Interpreting the Run Projection

The JSON returned by the CLI (`cg run --json`) is the `RunProjection`. It is a lightweight summary of the entire run.

```json
{
  "run_id": "run-abc123def456",
  "seq": 21,
  "status": "completed",
  "active_slot": null,
  "slots": [
    {"name": "recon", "status": "completed", "duration_ms": 212},
    {"name": "blast", "status": "completed", "duration_ms": 6},
    {"name": "analyst", "status": "completed", "duration_ms": 1588},
    {"name": "tester", "status": "completed", "duration_ms": 9586},
    {"name": "writer", "status": "completed", "duration_ms": 7892},
    {"name": "sandbox_verify", "status": "completed", "duration_ms": 3265},
    {"name": "verifier_correctness", "status": "completed", "duration_ms": 601},
    {"name": "verifier_security", "status": "completed", "duration_ms": 443},
    {"name": "verifier_contract", "status": "completed", "duration_ms": 472},
    {"name": "skill_curator", "status": "completed", "duration_ms": 3001}
  ],
  "progress": {
    "completed_units": 11,
    "total_units": 11,
    "percent": 100.0
  },
  "cost": {
    "total_cost_usd": 0.0187,
    "settled_calls": 8
  }
}
```

**How to interpret this:**
- **`status: "completed"`**: The pipeline reached the end of the graph. There were no refusals, no gate failures, and no crashes.
- **`progress.percent: 100.0`**: All eleven slots completed.
- **`slots`**: The duration of each slot. The `tester` and `writer` take the longest because they invoke the model. The `recon` and `blast` slots are fast because they are deterministic Rust calls.
- **`cost`**: The total cost of the run. This is tracked by the `BudgetEnvelope` and settled by the `CostLedger`.

## 9. Applying the Change

By default, the pipeline runs in analysis-only mode. It does not modify your working tree. The refactored code exists only as a diff inside the artifact directory.

To apply the change, you must run the pipeline with the `--apply` flag.

```bash
cg run --repo ~/cg-demo --target calc.py:clamp --directive "add type hints" --apply
```

When `--apply` is used, the pipeline executes the exact same eleven slots. If the run succeeds, the final step writes the diff to your working tree and creates a Git commit.

The commit message is generated by the `pr_description` reporter. It includes the blast radius summary, the verifier verdicts, and the audit chain hash.

## Conclusion

You have completed your first run. You have seen how the pipeline does not just generate code, but generates evidence.

The `blast.json` file proved the engine understood the repository. The `tester.json` file proved the model generated a constraint. The `sandbox_verify.json` file proved the code passed deterministic static analysis and runtime testing. The `verifier_*.json` files proved three independent models agreed the code was safe. The `audit.jsonl` file proved the entire process was mathematically sealed.

This is the difference between an AI assistant and an autonomous engineering pipeline. The assistant asks you to trust it. The pipeline provides the proof.
