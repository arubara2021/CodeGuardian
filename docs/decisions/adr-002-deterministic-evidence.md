# ADR-002: Deterministic Evidence Overrides Model Judgment

**Status:** Accepted
**Date:** 2026-12-11
**Deciders:** CodeGuardian Architecture Team
**Related Documents:** `_verifier_common.py`, `deterministic_gate.py`, `wiring.py`, `correctness_verifier.py`

## 1. Context and Problem Statement

The central premise of CodeGuardian is that an autonomous agent can safely refactor legacy code. The pipeline uses Large Language Models (LLMs) to generate characterization tests, write refactored code, and verify the output.

During the early phases of the project, the engineering team relied on the LLM to self-evaluate its work. The pipeline would generate a diff, run a quick `pytest` suite, and then ask the model: "Is this diff correct?" If the model responded with a verdict of `pass` and a high confidence score (for example, 0.95), the pipeline would certify the change.

This approach was discovered to be fundamentally unsafe.

LLMs are probabilistic engines trained to be helpful. When asked to evaluate their own code, they suffer from two severe architectural flaws:

1. **Silent Endorsement Bias:** A model reviewing its own output shares its own blind spots. If it hallucinated an assumption while writing the code, it will use the exact same hallucination to validate the code. Research shows that self-review catches only a fraction of semantic drift.
2. **The Confidence Trap:** A model's self-reported confidence score is not a mathematical probability. It is a generated text token. A model can be entirely wrong about a piece of code and still return a `pass` verdict with 0.99 confidence. It is statistically biased toward telling the user what the user wants to hear.

The engineering team realized that the pipeline was certifying broken code because it was trusting the model's semantic judgment over the actual reality of the execution environment.

## 2. Decision

We decided to implement a strict, unyielding hierarchy: **Deterministic Evidence Always Overrides Model Judgment.**

The pipeline will never trust a model's verdict if that verdict contradicts a deterministic tool.

This decision is enforced through three architectural mandates:

### 2.1 The Pre-Flight Deterministic Gate
Before the LLM verifier is even invoked, the `deterministic_gate.py` module runs a series of zero-token checks. It parses the diff to ensure it does not escape the sandbox or create symlinks. It runs `git apply --check` to verify the patch is syntactically sound. Finally, it applies the diff in the sandbox and runs the characterization test. If the test fails, the candidate is rejected immediately. The LLM is never asked for its opinion.

### 2.2 The Static Type Gate
The `sandbox_verify` slot runs `mypy` against the original code and the refactored code. If the model generated syntactically valid Python that passes runtime tests but fails static analysis (for example, using `object` annotations where an `int` is expected), `mypy` will fail.

The pipeline prepends the string `FAIL: mypy:` to the test result.

### 2.3 The Pre-Scan Veto
When the correctness verifier model is invoked, it receives the diff and the deterministic evidence. If the evidence string starts with `FAIL`, a conflict flag is set. Even if the model reads the diff and confidently returns `pass`, the pipeline's `apply_veto` function intercepts the verdict. It forcibly downgrades the verdict to `uncertain` and overwrites the reason.

## 3. Alternatives Considered

Before settling on the deterministic veto, the team evaluated three alternative approaches.

### 3.1 Trusting the Model's Confidence Score

**Description:** The pipeline asks the model to provide a confidence score between 0.0 and 1.0. If the model returns `pass` with a score above 0.85, the pipeline accepts the change.

**Why it was rejected:**
- **No Calibration:** LLMs are notoriously uncalibrated. A model can return a confidence score of 0.95 for a completely fabricated fact. The score is a linguistic pattern, not a statistical probability.
- **Vulnerability to Prompting:** A clever prompt injection in the target code could convince the model to return a high confidence score for a malicious change.

### 3.2 LLM-as-a-Judge (Self-Correction)

**Description:** Ask the model to review its own code. If it says "looks good", run a second prompt asking it to "find the bug in this code." If it cannot find a bug, accept the change.

**Why it was rejected:**
- **Shared Blind Spots:** The model is reviewing its own chain of thought. If it missed an edge case the first time, it will miss the same edge case the second time.
- **Circular Logic:** A model that hallucinates a passing test will also hallucinate a successful review.

### 3.3 Third-Party Static Analysis Only

**Description:** Rely entirely on tools like `mypy`, `pylint`, and `semgrep`. Remove the LLM verifier entirely.

**Why it was rejected:**
- **Semantic Blindness:** Static tools cannot detect behavioral drift. If a model refactors a function to return a different value, but the syntax is perfect, `pylint` will not catch it.
- **The Need for Both:** The pipeline needs the deterministic tools to catch structural errors, but it needs the LLM to catch semantic logic errors. The solution is not to remove the LLM, but to subordinate its judgment to the tools.

## 4. Consequences

### 4.1 Positive Consequences

**Absolute Safety Barrier:** The pipeline cannot certify code that fails static analysis or runtime tests. A model cannot talk its way out of a `FAIL` result.

**Reproducibility:** Deterministic tools return the exact same result every time. A `mypy` error is a mathematical fact, not a probabilistic guess. This makes the pipeline's failures reproducible and debuggable.

**Proof of Execution:** The `run-3451b2d2734f` artifact proves this invariant works. The pipeline encountered a missing `pytest` module. The tool returned `FAIL: /usr/bin/python3: No module named pytest`. The model read the diff, decided the logic was sound, and confidently returned `pass` with 0.95 confidence. The pipeline's `apply_veto` function caught the contradiction and downgraded the verdict to `uncertain`. The model was wrong. The evidence was right.

### 4.2 Negative Consequences

**False Positives (Fail-Closed):** If the sandbox environment is missing a tool (like `mypy` or `pytest`), the pipeline will fail the candidate. It will reject perfectly valid code because it cannot prove it is valid. This is by design. A false negative (rejecting good code) is infinitely preferable to a false positive (accepting broken code).

**Slower Execution:** The pipeline must wait for `mypy` and `pytest` to run before it can ask the model for its verdict. This adds 3 to 5 seconds to the verification phase.

**Prompt Engineering Constraints:** The model must be explicitly instructed not to argue with the pre-scan evidence. The base prompt (`_base/v1.1.0.md`) explicitly states: "If a tool call contradicts your expectation, trust the tool."

## 5. Implementation Details

### 5.1 The Deterministic Gate

The `deterministic_gate.py` module is the first line of defense. It runs before the LLM verifier stack is invoked.

It parses the diff paths to reject absolute paths, drive-qualified paths, and symlink creation.

```python
def parse_diff_paths(diff: str) -> tuple[str, ...]:
    # Rejects absolute paths, drive letters, and symlinks
```

It then runs `git apply --check` inside the sandbox. If the patch does not apply cleanly, the gate returns `passed=False` immediately.

Finally, it applies the diff, runs the characterization test, and rolls back. If the test fails, the gate returns the stderr tail. The verifier stack bounces the candidate without spending a single LLM token.

### 5.2 The Pre-Scan Veto Logic

The `correctness_verifier.py` agent invokes `_pre_scan_has_signal` before it calls the model.

```python
def _pre_scan_has_signal(pre_scan: dict[str, Any]) -> bool:
    test = pre_scan.get("test_result", "")
    return isinstance(test, str) and test.startswith("FAIL")
```

If the deterministic tool returned a `FAIL` prefix, the flag is set to `True`.

When the model returns a verdict, the `apply_veto` function in `_verifier_common.py` is executed.

```python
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
        reason=(
            "deterministic pre-scan contradicted the model's pass verdict; downgraded to uncertain"
        ),
    )
```

If the pre-scan conflict is `True` and the model returned `pass`, the verdict is forcibly changed to `uncertain`. The reason string is overwritten. The model's semantic judgment is discarded.

### 5.3 The Mypy Gate

The `SandboxVerifyAgent` in `wiring.py` is responsible for running `mypy`.

It runs `mypy` against the original file to establish a baseline. Then it runs `mypy` against the spliced candidate. If the candidate introduces new type errors, the agent prepends `FAIL: mypy:` to the `test_result`.

```python
if mypy_verdict == "fail":
    passed = False
    if test_result.startswith("FAIL"):
        test_result = f"{test_result}\nFAIL: mypy: {mypy_detail}"
    else:
        test_result = f"FAIL: mypy: {mypy_detail}"
```

This ensures that a type-incorrect candidate (like the one annotated with `object` in Defect 01) automatically triggers the veto in the verifier.

## 6. Verification

The architecture is proven by the unit tests in `tests/unit/core/test_context_and_routing.py` and the real-world artifact from `run-3451b2d2734f`.

The artifact clearly shows:

```json
{
  "pre_scan": {
    "test_result": "FAIL: /usr/bin/python3: No module named pytest\n"
  },
  "pre_scan_conflict": true,
  "blind_prediction": "fail",
  "informed_verdict": "pass",
  "verdict": {
    "verdict": "uncertain",
    "confidence": 0.95,
    "reason": "deterministic pre-scan contradicted the model's pass verdict; downgraded to uncertain"
  }
}
```

The model returned `pass` with 0.95 confidence. The evidence returned `FAIL`. The pipeline downgraded the verdict to `uncertain`.

This is the ultimate proof that the system does not trust the language model. It trusts the tool.

## 7. Compliance and Evolution

This decision is permanent. No future feature may allow a model's `pass` verdict to override a deterministic `FAIL` result.

If a future requirement demands that a model be allowed to explain a deterministic failure (for example, the model believes the test itself is wrong), the model must output a `fail` verdict with a specific reason, and the pipeline must route the issue back to the Tester agent to rewrite the test. The model may not directly certify a candidate that failed the deterministic gate.
