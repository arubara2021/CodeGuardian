# ADR-003: Refusal is a First-Class Outcome

**Status:** Accepted
**Date:** 2026-12-11
**Deciders:** CodeGuardian Architecture Team
**Related Documents:** `prompts/_base/v1.1.0.md`, `prompts/schema.py`, `analyst.py`, `tester.py`, `phase_gates.py`

## 1. Context and Problem Statement

In traditional software engineering, a function either succeeds or it throws an exception. When building an autonomous pipeline backed by Large Language Models (LLMs), the concept of "failure" becomes blurred.

LLMs are trained via Reinforcement Learning from Human Feedback (RLHF) to be helpful and accommodating. When a model is given an ambiguous directive, lacks sufficient context, or is asked to perform a task outside its capability, its default behavior is to guess. It generates a plausible-looking but semantically incorrect response rather than admitting it does not know.

During the initial phases of CodeGuardian, this helpfulness bias resulted in a dangerous failure mode: **Garbage In, Garbage Out (GIGO)**.

For example:
- The operator gives the directive "improve this function." The Analyst model guesses what "improve" means and writes a spec that extracts a helper function.
- The Tester model cannot infer the original behavior from the signature alone, so it writes a superficial test that checks if the function returns a non-null value.
- The Writer model refactors the code based on the spec.
- The pipeline certifies the change because the superficial test passed.

The pipeline did not fail. It executed exactly as programmed. But the output was useless, and worse, it gave the operator a false sense of security.

The engineering team faced a fundamental architectural question: **How should the pipeline handle a model that cannot fulfill a request?**

There were three options:
1. **Force Generation:** Update the prompts to say "You must provide an answer. If you don't know, guess."
2. **Hard Crash:** Let the model's failure throw an unhandled exception, terminating the daemon and the run.
3. **Formalized Refusal:** Treat the model's inability to complete the task as a valid, structured outcome that the pipeline can process gracefully.

## 2. Decision

We decided to make **Refusal a First-Class Outcome.**

A refusal is not an exception. It is not a crash. It is a typed, structured return value that the pipeline explicitly expects and handles.

Every model-backed agent (Analyst, Tester, Writer, and the three Verifiers) is explicitly instructed via the Base Prompt to refuse when the task cannot be completed safely. The pipeline's output schemas are designed to accommodate this refusal. The phase gates are designed to either halt cleanly or continue based on the refusal type.

This decision is enforced through four architectural mandates:

### 2.1 The Prompt Contract
The Base Prompt (`prompts/_base/v1.1.0.md`) defines a strict refusal protocol. It explicitly instructs the model: *"Refuse when the target file is missing, the directive is ambiguous and cannot be interpreted without guessing, or the context you were given contradicts itself."*

### 2.2 The Typed Schemas
The output validation schemas (`prompts/schema.py`) define how a refusal is shaped. For source-producing agents (Tester/Writer), a refusal must be a string starting with `REFUSED:` followed by a reason. For Verifier agents, a refusal must be a JSON object with `verdict="refused"`, a reason, and no confidence score.

### 2.3 Graceful Infrastructure Degradation
If the model cannot be reached (rate limit, timeout, context window exceeded), the agent converts the infrastructure exception into a refusal. The pipeline does not crash; it records the refusal and halts the specific slot.

### 2.4 Gate Acceptance
The phase gates (`phase_gates.py`) explicitly check for `is_refusal`. A refusal is a valid terminal state for a slot. It stops the pipeline cleanly without corrupting the audit chain or losing checkpoint state.

## 3. Alternatives Considered

Before settling on the refusal-first architecture, the team evaluated three alternative approaches.

### 3.1 Forced Generation (The "Helpful" Approach)

**Description:** Prompt the model to always provide an answer. Use prompt engineering phrases like "You are an expert coder, you must write a test" or "Assume the missing context."

**Why it was rejected:**
- **Confident Hallucinations:** The model will invent context. If the target function is missing, it will generate a test for a function that does not exist.
- **False Positives:** The pipeline will certify broken code because the model was forced to produce a "passing" test rather than admitting it couldn't write one.
- **Unsafe:** In a legacy refactoring context, guessing the behavior of an untested function is catastrophic.

### 3.2 Hard Failures (The "Crash" Approach)

**Description:** Let the model's inability to answer throw an exception. If the model returns an unparseable string or an empty response, the pipeline raises `SYS_INTERNAL` and aborts the entire run.

**Why it was rejected:**
- **Loss of State:** If the pipeline crashes during the final verifier stage, the operator loses all the time and money spent on the previous ten slots.
- **Poor UX:** A Python traceback is not an actionable error message. The operator needs to know "The model refused because the directive was ambiguous," not "JSONDecodeError: Expecting value."
- **Audit Corruption:** A hard crash can leave the audit chain in an incomplete state if the process is killed before flushing the final entry.

### 3.3 Silent Fallbacks

**Description:** If the model refuses, the pipeline silently skips the slot. If the Tester refuses, the pipeline proceeds to the Writer without a characterization test.

**Why it was rejected:**
- **Violates the Safety Invariant:** The pipeline's core promise is that no code is modified without a characterization test. Silent fallbacks break this promise.
- **Hides Failures:** The operator has no way of knowing that the safety net was skipped.

## 4. Consequences

### 4.1 Positive Consequences

**Absolute Honesty:** The pipeline never certifies a change it cannot verify. If a model refuses, the audit log records the exact refusal reason. The operator knows exactly why the run stopped.

**Actionable Telemetry:** Refusals are recorded in the `agent_calls` table with specific refusal codes (e.g., `target_missing`, `directive_ambiguous`, `model_unavailable`). This data is used to improve the prompts and identify weak models.

**Graceful Degradation:** If Groq is rate-limiting the Tester model, the Tester agent catches the `MODEL_RATE_LIMITED` exception and returns a structured refusal. The pipeline halts cleanly at the Tester slot. The Writer is never invoked. The operator can wait an hour and resume the run from the checkpoint.

### 4.2 Negative Consequences

**Requires Operator Intervention:** A refusal halts the run. The operator must read the refusal reason, fix the directive, or select a different target, and then resume the run. This is a slower workflow than a pipeline that blindly guesses.

**Complex Gate Logic:** The phase gates must distinguish between a refusal (valid) and a schema violation (invalid). The `analyst_exit` gate must reject a refusal (because the pipeline cannot continue without a spec), while the `tester_exit` gate must accept a refusal (because the pipeline can continue without a test, although the writer will be less constrained).

## 5. Implementation Details

### 5.1 The Prompt Rules

The Base Prompt (`_base/v1.1.0.md`) defines the refusal protocol explicitly.

```markdown
## Refusal protocol

You may refuse a task. Refusal is not failure. It is an honest report
that the task cannot be completed with the information provided.

Refuse when:
- The target file is missing, unreadable, or empty.
- The directive is ambiguous and cannot be interpreted without guessing.
- The context you were given contradicts itself.
- Completing the task would require information you do not have and
  cannot obtain through an available tool.
- The requested action violates a rule the caller stated.
```

### 5.2 The Source Schema

For source-producing agents (Tester and Writer), the `prompts/schema.py` validates the output as a `SourceOutput`.

```python
def _validate_source(role: str, data: object) -> SourceOutput:
    if not isinstance(data, str):
        raise _shape_error(role, "source output must be a string")

    if data.startswith("REFUSED:"):
        reason = data[len("REFUSED:") :].strip()
        if not reason:
            raise _shape_error(role, "REFUSED: requires a non-empty reason")
        return SourceOutput(
            role=role, content="", is_refusal=True, refusal_reason=reason
        )

    return SourceOutput(role=role, content=data, is_refusal=False, refusal_reason=None)
```

If the model outputs `REFUSED:` without a reason, the schema validator rejects it as a malformed response. A refusal without a reason is not accepted.

### 5.3 The Verifier Schema

For Verifier agents, the `VerdictOutput` schema handles refusals.

```python
def _validate_verdict(role: str, data: object) -> VerdictOutput:
    # ...
    verdict = data.get("verdict")
    if verdict == "refused":
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise _shape_error(role, "refused verdict requires a non-empty 'reason'")
        return VerdictOutput(
            role=role, verdict="refused", confidence=None, findings=(), reason=reason
        )
```

Notice that the `confidence` field is explicitly set to `None` for a refusal. A model cannot be "confident" that it is refusing.

### 5.4 Graceful Infrastructure Degradation

In `tester.py`, the `_call_model` function catches provider exceptions and converts them into refusals.

```python
except CodeGuardianError as exc:
    if exc.code in (
        ErrorCode.MODEL_CONTEXT_EXCEEDED,
        ErrorCode.MODEL_RATE_LIMITED,
        ErrorCode.MODEL_UNAVAILABLE,
        ErrorCode.PROVIDER_UNAVAILABLE,
    ):
        return SourceOutput(
            role="tester",
            content="",
            is_refusal=True,
            refusal_reason=(
                f"model unavailable: {exc.code.value}: {exc.message[:150]}"
            ),
        )
    raise
```

If the model is rate-limited, the Tester agent does not crash the daemon. It returns a structured refusal. The `tester_exit` gate sees `is_refusal=True` and passes the slot. The pipeline then moves to the Writer slot, which receives an empty test file and adjusts its strategy accordingly.

### 5.5 The Phase Gates

The phase gates enforce whether a refusal is acceptable for the pipeline to continue.

For the Tester, a refusal is acceptable because the Writer can still generate code (albeit with a weaker safety net).

```python
@staticmethod
def tester_exit(ctx: PhaseContext) -> None:
    result = ctx.results.get("tester")
    is_valid = getattr(result, "is_valid", False)
    is_refusal = getattr(result, "is_refusal", False)
    if not is_valid and not is_refusal:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            "tester exit gate: TesterResult is neither valid nor a refusal",
        )
```

For the Analyst, a refusal is terminal. The pipeline cannot proceed without a spec.

```python
@staticmethod
def analyst_exit(ctx: PhaseContext) -> None:
    result = ctx.results.get("analyst")
    if getattr(result, "is_refusal", False):
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            "analyst exit gate: analyst refused; downstream phases cannot run without a spec",
        )
```

## 6. The Analyst Exception: Needs Input vs. Refusal

The Analyst agent has a unique mechanism: the `needs_input` state. If the directive is a single ambiguous word (like "improve"), the Analyst does not refuse. It pauses the pipeline and asks the operator a clarifying question.

This is a "soft refusal." It is architecturally distinct from a hard refusal.

The `AnalystAgent` short-circuits before calling the model.

```python
def _detect_ambiguity(directive: str) -> Clarification | None:
    lowered = directive.strip().lower()
    if lowered in _AMBIGUOUS_DIRECTIVES:
        return Clarification(
            question=(
                f"The directive {directive!r} is too ambiguous to plan. "
                "Which specific change should be made to the target?"
            ),
            # ...
        )
    return None
```

If a clarification is needed, the agent raises an `Interrupt` via the `RunInterruptBridge`. The pipeline pauses, the UI prompts the user, and the run resumes when an answer is provided.

This is the highest form of honesty. The system does not guess what "improve" means. It asks.

## 7. Telemetry and Auditing

Every refusal is recorded in the `agent_calls` table. The `outcome` column is set to `refused`, and the `refusal_code` column contains the specific reason.

```json
{
  "role": "tester",
  "outcome": "refused",
  "refusal_code": "model_unavailable",
  "target_symbol": "clamp",
  "decision_log": [
    {
      "step": "function_body_lookup",
      "candidate": null,
      "verdict": "not_found",
      "reason": "model unavailable: MODEL_RATE_LIMITED: groq rate limited"
    }
  ]
}
```

This telemetry allows the engineering team to track the refusal rate per role. If the Tester refuses 40% of the time on Groq, it indicates the model is being rate-limited and the routing configuration needs to be adjusted.

## 8. Verification

The architecture is proven by the unit tests in `tests/unit/core/test_agent_tester.py` and `test_agent_skill_curator.py`.

The `test_refusal_shape` verifies that a model output of `REFUSED: cannot test without environment access` is correctly parsed into a `TesterResult` with `is_refusal=True` and `test_file=""`.

The `test_invalid_json_returns_refusal` verifies that if the Skill Curator returns unparseable text, it is converted to a refusal rather than crashing the pipeline.

The `test_missing_target_returns_refusal_before_model` verifies that if the target function does not exist in the Code Property Graph, the Tester refuses immediately without spending any tokens.

## 9. Compliance and Evolution

This decision is permanent. No future feature may allow a model to silently guess when it lacks context.

If a new agent is added to the pipeline, it must implement the refusal protocol. If a new model provider is added, it must translate its infrastructure errors (rate limits, timeouts) into typed `CodeGuardianError` exceptions so that the agents can convert them into refusals.

The pipeline is designed to halt. It is not designed to guess.
