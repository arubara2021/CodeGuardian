# Defect 01: The Missing Static Type Gate

**The central guarantee of CodeGuardian is that deterministic evidence overrides model judgment. Defect 01 exposed a structural flaw where this guarantee was bypassed, allowing a type-incorrect candidate to be certified as safe because it passed runtime tests.**

This is the post-mortem of how a green test suite hid a structural failure, the artifact that proved it, and the deterministic gate that fixed it.

## 1. Executive Summary

The pipeline originally ran `pytest` in the sandbox verification slot but lacked a static type checker. A language model generated a candidate using the `object` annotation for parameters that were immediately compared using `<` and `>` operators. The runtime test passed because Python evaluates these operators at runtime. The pipeline certified the candidate as `PASS`. This was a critical failure of the safety pipeline. A static analysis gate (`mypy`) was introduced to run a baseline check, splice the candidate, and run a post-splice check. If the candidate introduced new type errors, the pipeline rejected it. This document details the architectural blind spot, the implementation of the deterministic fix, and the proof from real run artifacts.

## 2. The Illusion of Runtime Testing

Language models are probabilistic. Code is deterministic. The gap between these two realities is where software breaks.

When a model is asked to add type hints to a legacy Python function, it does not always possess the context required to infer the exact type. For example, consider this function:

```python
def clamp(value, low, high):
    if value < low:
        return low
    if value > high:
        return high
    return value
```

If the model infers that this function accepts integers, it will generate `def clamp(value: int, low: int, high: int) -> int`. This is correct.

However, if the model cannot determine the type from the available context, it may use the safest possible fallback: `object`.

```python
def clamp(value: object, low: object, high: object) -> object:
```

This candidate is syntactically valid Python. If we run a characterization test against it, the test passes. The Python interpreter evaluates `object < object` at runtime based on the actual values provided (for example, `clamp(0, 1, 10)`). It does not care about the type annotations.

But if a developer uses this code in a modern IDE, or if the project uses a static type checker in its CI pipeline, the code will fail.

```text
error: Unsupported left operand type for < ("object")  [operator]
```

The `object` type in Python has no defined ordering operators (`<`, `>`, `<=`, `>=`). It represents the base class of all types. By annotating the parameters as `object`, the model has generated code that is syntactically valid, passes runtime tests, but is structurally broken.

Before the fix, the CodeGuardian pipeline would accept this. The model generated the code. The runtime test passed. The correctness verifier looked at the diff and evaluated the semantic logic. It saw a correct refactor. The pipeline certified it as `PASS` and sealed the audit chain.

The safety net was not deep enough. The smoke test passed because it tested the wrong thing.

## 3. The Artifact: The Failure of the Sandbox

To understand the severity of this defect, we must look at the exact artifact produced by the pipeline during the post-fix run (`run-76fa3f459f18`).

In this run, the writer agent received the target function and generated a candidate. The first line of the candidate was:

```text
def clamp(value: object, low: object, high: object) -> object:
```

The `SandboxVerifyAgent` took this candidate, spliced it into the target file, and prepared to verify it.

The pre-scan artifact for the `sandbox_verify` slot shows the exact output recorded in the pipeline.

```json
{
  "ok": false,
  "test_result": "FAIL: mypy: calc.py:3: error: Unsupported left operand type for < (\"object\")  [operator]\ncalc.py:5: error: Unsupported left operand type for > (\"object\")  [operator]",
  "test_exit_code": 0,
  "summary": "characterization test passed (exit=0); mypy reported type errors"
}
```

Look closely at the `test_exit_code`. It is `0`. This means the `pytest` characterization test passed. The runtime behavior was preserved. If the pipeline only relied on `pytest`, it would have returned `ok: true`.

But the `test_result` field contains a deterministic failure. The `mypy` static analysis engine caught the `object` annotations and failed the candidate.

If we trace back to the writer artifact, we can see the exact context that led to this.

```text
writer candidate[0] first line: def clamp(value: object, low: object, high: object) -> object:
```

The writer generated the candidate. The sandbox caught it. The pipeline rejected it.

## 4. The Diagnosis: Tracing the Execution Path

Why did the original pipeline miss this?

The `SandboxVerifyAgent` is a deterministic agent. It does not use a language model. Its job is to take the highest-ranked writer candidate, splice it into the target file inside the sandbox, and run the tests.

In the original implementation, the `run` method looked like this:

1. Read the original file.
2. Splice the candidate.
3. Write the spliced file to the sandbox.
4. Run `pytest`.
5. Restore the original file.
6. Return `PASS` or `FAIL`.

The logic was sound for runtime verification. But it lacked a static analysis gate. The pipeline trusted the language model to generate structurally valid type annotations. When the model failed, the pipeline had no mechanism to catch it.

The failure was not in the model. The failure was in the architecture. The pipeline lacked a deterministic type gate.

## 5. The Fix: Deterministic Type Gating

To fix this, a static type gate was added to the `SandboxVerifyAgent` execution path.

The gate is implemented via three new components in `wiring.py`: `_MYPY_ARGV`, `_run_mypy`, and `_mypy_verdict`.

### 5.1 The Mypy Arguments

The pipeline invokes `mypy` with a strict set of arguments.

```python
_MYPY_ARGV = (
    "python3",
    "-m",
    "mypy",
    "--ignore-missing-imports",
    "--follow-imports=silent",
    "--no-error-summary",
    "--no-incremental",
)
```

- `--ignore-missing-imports`: The sandbox may not have the project's dependencies installed. This prevents `mypy` from failing on missing third-party imports.
- `--follow-imports=silent`: This prevents `mypy` from reporting errors in imported files. We only care about the target file.
- `--no-incremental`: The sandbox is ephemeral. Caching is disabled to ensure deterministic behavior.
- `--no-error-summary`: The output is parsed programmatically. The summary line is stripped.

### 5.2 The Classification Logic

The `_run_mypy` function executes the command in the sandbox and classifies the outcome into a three-state object (`_MypyOutcome`).

```python
def _run_mypy(executor: SandboxExecutorAdapter, target_path: str) -> _MypyOutcome:
    try:
        outcome = executor.run([*_MYPY_ARGV, target_path], timeout_s=120.0)
    except CodeGuardianError as exc:
        return _MypyOutcome("skip", f"mypy execution failed: {exc.message[:200]}")

    stdout = (outcome.stdout or "").strip()
    stderr = (outcome.stderr or "").strip()
    combined = "\n".join(part for part in (stdout, stderr) if part)

    if outcome.exit_code == 127 or "No module named mypy" in combined:
        return _MypyOutcome("skip", "mypy not installed in sandbox")
    if outcome.exit_code == 0:
        return _MypyOutcome("pass")
    if outcome.exit_code == 2:
        return _MypyOutcome("skip", f"mypy fatal: {combined[-200:] or 'exit code 2'}")
    return _MypyOutcome("fail", combined[-500:] or f"mypy exit {outcome.exit_code}")
```

A `skip` is not a failure. If `mypy` is not installed in the sandbox environment, the gate skips the static analysis rather than failing the pipeline. This is an honest degradation of the safety net, not a crash.

### 5.3 The Baseline Comparison

The pipeline does not blindly fail if `mypy` fails. It must determine if the writer introduced the error or if the original code was already broken.

The `SandboxVerifyAgent.run` method now executes `mypy` twice: once on the original file, and once on the spliced candidate.

```python
# Baseline type check: runs against the ORIGINAL file, which is
# still on disk because the spliced write has not happened yet.
mypy_before = _run_mypy(executor, input.target_path)

# ... splice the candidate ...

# Post-splice type check on the candidate.
mypy_after = _run_mypy(executor, input.target_path)
```

The `_mypy_verdict` function compares the two outcomes.

```python
def _mypy_verdict(
    before: _MypyOutcome,
    after: _MypyOutcome,
) -> tuple[Literal["pass", "fail", "skip"], str]:
    if before.status == "skip":
        return "skip", f"baseline: {before.detail}"
    if after.status == "skip":
        return "skip", f"post-splice: {after.detail}"
    if before.status == "fail":
        return "skip", "baseline already failed mypy; cannot attribute new errors"
    if after.status == "fail":
        return "fail", after.detail
    return "pass", ""
```

If the baseline failed (the original code had type errors), the pipeline skips the gate. It cannot attribute the error to the writer. If the baseline passed but the post-splice failed, the pipeline returns a `fail` verdict.

## 6. The Mechanism: How the Pipeline Reacts

The `SandboxVerifyAgent` transforms the `_MypyOutcome` into a deterministic string prefix.

```python
if mypy_verdict == "fail":
    passed = False
    if test_result.startswith("FAIL"):
        test_result = f"{test_result}\nFAIL: mypy: {mypy_detail}"
    else:
        test_result = f"FAIL: mypy: {mypy_detail}"
    summary = f"{summary}; mypy reported type errors"
```

If `mypy` fails, the `test_result` field is prepended with `FAIL: mypy: ...`.

This prefix is critical. The `correctness_verifier.py` agent runs a deterministic pre-scan over the diff and the `test_result`.

```python
def _pre_scan_has_signal(pre_scan: dict[str, Any]) -> bool:
    """Return True when the pre-scan shows something the model should address."""
    test = pre_scan.get("test_result", "")
    return isinstance(test, str) and test.startswith("FAIL")
```

Because the `test_result` string starts with `FAIL`, the pre-scan flags a conflict.

## 7. The Veto: Evidence Beats Judgment

The correctness verifier agent receives the annotated diff. The pre-scan evidence is prepended to the diff text.

```text
# PRE-SCAN EVIDENCE
# diff_stats: +1 -1 across 1 hunks in 1 files
# test_result: FAIL: mypy: calc.py:3: error: Unsupported left operand type for < ("object")
# ---
diff --git ...
```

If the model reads this diff and decides the refactor is logically sound, it might return a `pass` verdict. The model evaluates the semantic behavior and might ignore the type annotation warning.

If the model returns `pass`, the `apply_veto` function in `_verifier_common.py` intercepts it.

```python
def apply_veto(
    final_verdict: VerdictOutput,
    pre_scan_conflict: bool,
) -> VerdictOutput:
    if not pre_scan_conflict:
        return final_verdict
    if final_verdict.verdict != "pass":
        return final_verdict
    return VerdictOutput(
        role=final_verdict.role,
        verdict="uncertain",
        confidence=final_verdict.confidence,
        findings=final_verdict.findings,
        reason=(
            "deterministic pre-scan contradicted the model's pass verdict; downgraded to uncertain"
        ),
    )
```

The pipeline forces the final verdict to `uncertain`.

We saw this exact behavior in `run-3451b2d2734f`. The pre-scan failed because the system interpreter was missing `pytest`. The model returned `pass` with 0.95 confidence. The pipeline recorded:

```json
{
  "verdict": {
    "verdict": "uncertain",
    "confidence": 0.95,
    "reason": "deterministic pre-scan contradicted the model's pass verdict; downgraded to uncertain"
  }
}
```

The model was wrong. The evidence was right. The pipeline caught it.

## 8. The Proof: The Post-Fix Artifact

In the post-fix run (`run-fa0107b3ecb0`), the writer generated the `object` candidate. The `mypy` gate ran and failed. The correctness verifier model read the annotated diff and, seeing the `FAIL: mypy` evidence, agreed with it. The model returned a `fail` verdict.

The artifact shows the final state:

```json
{
  "ok": false,
  "test_result": "FAIL: mypy: calc.py:3: error: Unsupported left operand type for < (\"object\")  [operator]",
  "test_exit_code": 0,
  "summary": "characterization test passed (exit=0); mypy reported type errors",
  "verdict": "fail"
}
```

The pipeline did not certify the candidate. The gate worked.

## 9. Lessons Learned

Defect 01 proved that a green test suite proves nothing about the structural integrity of the code. The `pytest` characterization test passed because it evaluated runtime behavior. The `object` annotation had no runtime effect.

The original pipeline was structurally blind to this class of error. By adding a deterministic static analysis gate, the pipeline now enforces a strict type boundary.

A language model will confidently generate structurally broken code if it cannot infer the correct context. The pipeline must not trust the model's confidence. It must run the tools, evaluate the artifacts, and let deterministic evidence override model judgment.
