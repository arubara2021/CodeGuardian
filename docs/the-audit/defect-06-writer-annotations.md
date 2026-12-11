
# Defect 06: The Object Annotation Gap

**The central guarantee of CodeGuardian is that it produces code that is structurally sound, not just syntactically valid. Defect 06 exposed a flaw in the language model's semantic inference. When asked to add type hints, the writer model defaulted to the safest possible type, `object`. This passed runtime tests but failed static analysis, rendering the refactored code useless in a modern IDE. The fix required modifying the writer prompt to force the model to infer types from the characterization test.**

This is the post-mortem of how a model's conservative bias broke the pipeline, the prompt engineering that corrected it, and the artifact that proves the model can generate accurate types.

## 1. Executive Summary

The pipeline instructs the Writer agent to refactor a target function according to a directive. When the directive is "add type hints", the Writer is expected to analyze the code and generate the appropriate annotations.

However, the Writer model defaulted to annotating parameters as `object`. The `object` type is the base class of all Python types. It is syntactically valid. It passes runtime tests because Python is dynamically typed. But it is semantically useless. If a parameter annotated as `object` is compared using `<` or `>`, the static type checker (`mypy`) rejects it with an `Unsupported operand type` error.

The pipeline correctly rejected this code via the mypy gate (Defect 01). But the Writer kept generating `object`. The pipeline was stuck in a loop of refusing the candidate. To fix this, the Writer prompt was updated to `v1.2.0` and `v1.3.0`. The new prompt explicitly instructs the model to look at the characterization test, infer the concrete types from the test values (e.g., `int` or `str`), and never use `object` for comparison parameters. The artifact from `run-8eb23705d09b` proves the model now correctly infers `int`.

## 2. The Philosophy of Type Inference

When a language model is asked to add type hints to a legacy function, it is performing a semantic inference task. It must look at the function body, understand the operations being performed, and deduce the type that makes those operations valid.

Consider this function:

```python
def clamp(value, low, high):
    if value < low:
        return low
    if value > high:
        return high
    return value
```

The function uses the `<` and `>` operators. These operators are defined for types that support ordering, such as `int`, `float`, and `str`. They are not defined for `object`.

A human developer looking at this code would likely annotate it as `int` or `float`. If they saw the tests, they would know for sure.

A language model, however, is heavily biased toward safety. If it lacks explicit context or clear instructions, it will often choose the most generic type possible to avoid making a mistake. It chooses `object`.

The model thinks: "I do not know if this function takes integers or strings. Both support `<` and `>`. Therefore, I will annotate it as `object` to be safe."

This is a rational decision for a model that does not understand the downstream consequences. It guarantees the code will run without a `TypeError` as long as the inputs are valid. But it guarantees the code will fail static analysis.

The pipeline must not accept this. The pipeline must force the model to make a concrete inference. It must provide the context required to make that inference, and it must explicitly forbid the `object` fallback.

## 3. The Artifact: The Object Fallback

Before the prompt fix, the `writer` artifact contained candidates that looked like this:

```json
{
  "candidates": [
    {
      "source": "def clamp(value: object, low: object, high: object) -> object:\n    if value < low:\n        return low\n    if value > high:\n        return high\n    return value\n",
      "compliance_score": 1.0,
      "diff_size": 1
    }
  ],
  "status": "success"
}
```

The model produced a candidate. It added type hints (so the compliance score is 1.0). It changed the diff (so the diff size is 1). It passed the deterministic pre-check (the code parses). It passed the runtime characterization test in the sandbox.

But the candidate is structurally broken. The mypy gate caught it in the `sandbox_verify` slot. The `test_result` became `FAIL: mypy: calc.py:3: error: Unsupported left operand type for < ("object")`.

The correctness verifier then read the `FAIL` prefix, triggered the pre-scan veto, and downgraded the verdict to `uncertain` or `fail`.

The pipeline was doing its job. It refused to certify the code. But the Writer was failing to do its job. It was not producing a valid candidate.

## 4. The Diagnosis: The Missing Context

Why did the model choose `object`? The Writer prompt at `v1.0.0` and `v1.1.0` instructed the model to preserve behavior and follow the directive. It gave the model the function body and the blast report.

But it did not tell the model how to infer types. It did not tell the model to look at the characterization test. It did not tell the model that `object` was unacceptable for comparison parameters.

The model was operating in a vacuum. It had the code, but it lacked the semantic context to understand the expected types.

Furthermore, the characterization test was passed to the Writer in the prompt. The test contained concrete values:

```python
def test_clamp_below():
    assert clamp(0, 1, 10) == 1
```

The test uses integers. The model could have inferred `int`. But it did not. Because the prompt did not tell it to.

## 5. The Fix: Prompt Engineering for Type Inference

The fix was implemented entirely at the prompt layer. Two new prompt versions were created: `v1.2.0` for the first attempt, and `v1.3.0` for the retry attempt.

In `writer.py`, the version selector was updated.

```python
# python/codeguardian/core/agents/writer.py
version = "1.3.0" if is_retry else "1.2.0"
```

Both prompts contained a new section explicitly addressing the type inference problem.

### 5.1 The Type Annotation Section

The new prompt text reads:

```markdown
## Type annotations — comparison and arithmetic parameters

When the directive asks for type hints, parameters used with comparison
operators (`<`, `>`, `<=`, `>=`), arithmetic operators (`+`, `-`, `*`,
`/`, `//`, `%`), or ordering operations cannot be annotated `object`.
`object` implements none of those operators, so a static type checker
rejects the output even when runtime behavior is correct. This is the
single most common reason a type-hint refactor is rejected.

Infer the type from the characterization test. The test passes concrete
values to the function; those values determine the type.

- If the test calls the function with integer literals (`clamp(0, 1, 10)`),
  annotate the parameter `int`.
- If the test calls the function with float literals, annotate `float`.
- If the test passes both integers and floats to the same parameter,
  annotate `int | float` (no import needed on Python 3.10+).
- If the test calls the function with string literals, annotate `str`.
- If the test uses a mix of types the function compares, use the union
  of the observed types.
- If no observable values reach the parameter, use `Any` — **not**
  `object`. `Any` supports every operator; `object` supports none.

The same rule applies to the return type: if the characterization test
uses the return value in arithmetic or comparison, its annotation must
be a type that supports the operator. `Any` is the safe fallback;
`object` fails the static check.

**Do not use `object` on a parameter the function body compares or
arithmetically combines.** The pipeline runs mypy on your output
before verifiers see it. An output annotated `object` on a comparison
parameter is rejected regardless of how correct its behavior is.
```

### 5.2 How the Prompt Works

The prompt does three things.

First, it explains the mechanical failure. It tells the model exactly why `object` fails static analysis (it does not implement the operators).

Second, it provides a deterministic inference rule. It tells the model to look at the characterization test and extract the concrete types from the arguments. The test is no longer just a behavioral constraint; it is a source of semantic truth.

Third, it provides a safe fallback (`Any`). If the model still cannot infer the type, it is told to use `Any` instead of `object`. `Any` is a permissive type that allows all operations, satisfying mypy while still providing a valid annotation.

## 6. The Proof: The Inferred Type

The proof that the prompt fix worked is the artifact from `run-8eb23705d09b`.

In this run, the characterization test contained integer literals. The Writer read the test, applied the inference rule, and generated a candidate.

The `writer.json` artifact shows:

```json
{
  "candidates": [
    {
      "source": "def clamp(value: int, low: int, high: int) -> int:\n    if value < low:\n        return low\n    if value > high:\n        return high\n    return value\n",
      "compliance_score": 1.0,
      "diff_size": 1
    }
  ]
}
```

The first line is `def clamp(value: int, low: int, high: int) -> int:`.

The model inferred `int` instead of `object`. The mypy gate passed the candidate. The verifiers read the diff and returned `pass`. The pipeline completed successfully.

This is the intended behavior. The model used the context provided to it (the characterization test) and made a concrete, correct inference.

## 7. The Interplay with Defect 01

It is important to understand how Defect 06 interacts with Defect 01.

If Defect 01 (the missing mypy gate) had not been fixed, the Writer would have continued generating `object` annotations, and the pipeline would have certified them as `pass`. The code would have been structurally broken but approved by the pipeline.

Because Defect 01 was fixed, the pipeline correctly rejected the `object` annotations. This forced the engineering team to look at the Writer's output and realize the model was not inferring types correctly.

The two defects form a complete safety mechanism. The mypy gate is the deterministic net that catches the failure. The prompt fix is the semantic guidance that prevents the failure from happening in the first place.

A deterministic gate is necessary because the model can always fail. But a deterministic gate is not sufficient on its own. If the model constantly fails, the pipeline constantly refuses, and the user gets no value. The prompt must be engineered to guide the model toward success.

## 8. Lessons Learned

Language models are inherently conservative. When asked to infer types without explicit constraints, they will choose the most generic type to avoid runtime errors.

Prompt engineering is not about adding fluff. It is about providing deterministic constraints. By explicitly stating the inference rules (look at the test, extract the literal, map it to a type) and explicitly banning the invalid fallback (`object`), the prompt became a mechanism for structural correctness.

The pipeline must treat the characterization test as more than a behavioral contract. It is a semantic anchor. It provides concrete examples of how the function is used, and the Writer must use those examples to derive the correct type annotations.

Defect 06 proves that the Writer agent is not a black box. With the right prompt, it can be guided to produce code that is not only behaviorally correct but also structurally sound.
