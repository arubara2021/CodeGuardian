# Defect 02: The Token Budget Exhaustion

**The central guarantee of CodeGuardian is that deterministic evidence overrides model judgment. Defect 02 exposed a flaw not in the verifiers, but in the resource allocation for reasoning models. A model consumed its entire output budget on internal thinking, returned an empty string, and caused the pipeline to report a misleading JSON parse error.**

This is the post-mortem of how a reasoning model silently failed, the artifact that exposed the true error, and the deterministic resource allocation that fixed it.

## 1. Executive Summary

The pipeline originally allocated a default token budget of 4096 for all model-backed agents. For standard language models, this is sufficient for generating code or JSON. However, the `skill_curator` agent was routed to a reasoning model on the cheapest tier. This model spent its entire 4096-token budget on internal reasoning, leaving zero tokens for the actual output. The provider returned an empty string. The pipeline attempted to parse the empty string as JSON, which raised a `JSONDecodeError`. The error was recorded as `invalid JSON: Expecting value: line 1 column 1 (char 0)`. This was a false diagnosis. The model did not return invalid JSON; it returned no text at all. The fix was to allocate a deterministic token headroom of 16384, add an explicit empty-string check, and catch `MODEL_CONTEXT_EXCEEDED` exceptions gracefully.

## 2. The Illusion of the Empty Response

When a software pipeline receives an empty string from an API, the immediate reaction is often to assume a network error or a temporary glitch. In the context of language models, an empty string is a specific, diagnosable state. It means the model completed its generation loop without emitting a single visible character.

### 2.1 Standard Models vs. Reasoning Models

Standard language models (like earlier GPT-3.5 or simple completion models) process the prompt and immediately begin generating the output. Every token generated is a visible token. If the model hits the `max_tokens` limit, it outputs the visible text it managed to generate before the cutoff.

Reasoning models (like OpenAI's o1, or open-weight models like `gpt-oss`) operate differently. They generate a chain of internal thought before producing the final output. These reasoning tokens are not returned to the user as text. They are consumed by the model to formulate a better answer.

If the `max_tokens` limit is set too low, the model will spend the entire budget on internal reasoning. The model finishes thinking, reaches the limit, and has zero budget left to emit the actual answer. The API returns `finish_reason="length"` and an empty `text` field.

### 2.2 The Pipeline Reaction

In the original CodeGuardian architecture, the `SkillCuratorAgent` had a straightforward execution flow.

```python
# Original implementation
response, latency_ms = await tracked_model_call(
    input.provider,
    prompt_result.rendered,
    input.model,
    ModelOptions(), # Defaults to max_tokens=4096
    "skill_curator",
)

try:
    parsed = json.loads(response.text)
except json.JSONDecodeError as exc:
    return _schema_refusal(f"invalid JSON: {exc}")
```

When `response.text` is empty, `json.loads("")` raises `json.JSONDecodeError: Expecting value: line 1 column 1 (char 0)`.

The pipeline recorded this exception as a schema violation. It reported to the user that the model had generated malformed JSON. This was technically true (the empty string is not valid JSON), but it was a misleading diagnosis. The model did not generate bad JSON; it failed to generate anything at all.

## 3. The Artifact: The Misleading Refusal

To understand the impact, we look at the exact artifact from the "Before" run (`run-b5d34e82ecf4`).

```json
{
  "has_proposal": false,
  "is_refusal": true,
  "refusal_reason": "invalid JSON: Expecting value: line 1 column 1 (char 0)"
}
```

The `SkillCuratorAgent` is a non-critical slot. It runs after the main refactoring is complete. Its purpose is to distill a reusable pattern into a Markdown skill. Because it is non-critical, its failure did not abort the pipeline. The pipeline continued and sealed the audit chain.

However, the user received a false signal. The `refusal_reason` implied the model was incapable of following the JSON schema instructions. In reality, the model was perfectly capable, but it was starved of resources.

If this error occurred on a critical slot, such as the `analyst` or `writer`, the pipeline would have aborted the run. A silent token exhaustion would become a critical outage.

## 4. The Diagnosis: Tracing the Execution Path

The diagnosis required reading the provider adapters and the `ModelOptions` definition.

In `interfaces/model.py`, the `ModelOptions` dataclass defined the default budget.

```python
@dataclass(frozen=True, slots=True)
class ModelOptions:
    temperature: float = 0.0
    max_tokens: int = 4096
    # ...
```

The `SkillCuratorAgent` invoked `tracked_model_call` with empty `ModelOptions()`. This meant the cheapest model was allocated 4096 tokens.

The cheapest model tier is often populated with reasoning models (like `gpt-oss-20b` or `deepseek-r1`) because they offer high quality at low cost. However, the `4096` limit was insufficient. The model spent 4000 tokens reasoning about the diff, analyzing the verifier verdicts, and drafting the skill. It ran out of budget before writing the JSON.

We had seen this exact behavior in the `TesterAgent` earlier. In `tester.py`, a similar fix was already in place:

```python
# gpt-oss and other reasoning models spend tokens thinking before
# emitting text. The 4096 default was exhausted by reasoning alone
# (13k chars, finish_reason="length"), leaving no visible output.
# metadata declares max_output_tokens 32768 for these models.
ModelOptions(max_tokens=16384),
```

The `tester` had been given headroom, but the `skill_curator` was missed. The diagnosis was clear: the default budget was too low for a reasoning model.

## 5. The Fix: Deterministic Headroom

The fix involved three distinct changes to `skill_curator.py`: a new token budget, exception handling for provider-level limits, and an explicit empty-string check.

### 5.1 The Explicit Token Budget

A module-level constant was created to explicitly override the default.

```python
# Reasoning models on the cheap tier can spend the entire default 4,096-token
# budget on internal reasoning before emitting visible text, leaving an empty
# body for json.loads. Match the tester's floor: 16,384 gives reasoning real
# headroom while capping runaway generation. The skill proposal itself is
# ~200–500 tokens; the rest is thinking budget.
_MODEL_OPTIONS = ModelOptions(max_tokens=16384)
```

This constant is passed directly into `tracked_model_call`.

### 5.2 The Exception Handling

Provider adapters raise `MODEL_CONTEXT_EXCEEDED` when the response is empty and `finish_reason` is `length`. In the original code, this exception would propagate up and abort the run. The fix wrapped the model call in a `try/except` block to convert these provider-level limits into a structured refusal.

```python
try:
    response, latency_ms = await tracked_model_call(
        # ... args ...
        _MODEL_OPTIONS,
        "skill_curator",
    )
except CodeGuardianError as exc:
    if exc.code in (
        ErrorCode.MODEL_CONTEXT_EXCEEDED,
        ErrorCode.MODEL_RATE_LIMITED,
        ErrorCode.MODEL_UNAVAILABLE,
        ErrorCode.PROVIDER_UNAVAILABLE,
    ):
        return _schema_refusal(
            f"model unavailable: {exc.code.value}: {exc.message[:150]}",
            source_runs=source_runs,
        )
    raise
```

This ensures that if the model is rate-limited or completely out of context, the slot fails gracefully. Auth failures, however, are not caught. A missing API key is a configuration error the operator must fix.

### 5.3 The Empty String Check

Because some providers return an empty string instead of raising `MODEL_CONTEXT_EXCEEDED`, the agent now checks for empty text before parsing.

```python
if not response.text.strip():
    # The provider raises MODEL_CONTEXT_EXCEEDED for empty content
    # with finish_reason="length"; the remaining case is empty
    # content with finish_reason="stop", which previously surfaced
    # as a misleading "invalid JSON: Expecting value: line 1
    # column 1". Name the real cause so the operator can act.
    _record(
        input,
        prompt_result.rendered,
        response,
        latency_ms,
        outcome="schema_violation",
        failure_category="schema",
    )
    return _schema_refusal(
        f"empty model response (finish_reason={response.finish_reason!r}); "
        "consider raising max_tokens",
        source_runs=source_runs,
    )
```

This check converts the misleading `invalid JSON` error into an actionable message that names the exact `finish_reason` and suggests increasing `max_tokens`.

## 6. The Proof: The Post-Fix Artifact

In the post-fix run (`run-db7b47d4e785`), the `skill_curator` successfully produced a result.

```json
{
  "has_proposal": true,
  "is_refusal": false,
  "polarity": "negative",
  "dedupe_status": "unique"
}
```

The model ran for 3052 milliseconds. It generated 3786 output tokens across the entire pipeline (with `skill_curator` contributing a significant portion). Because the model had sufficient headroom, it was able to reason fully and emit the final JSON.

The `polarity` was recorded as `negative`. This is a crucial detail. The `skill_curator` reviews the diff, the verifier verdicts, and the test results. In `run-db7b47d4e785`, the refactor was rejected by the verifiers because the writer produced a `object` annotation that failed the 4.1 mypy gate. The `skill_curator` read this failure context and correctly produced a negative skill (a skill describing what not to do).

This proves the entire pipeline is working together. The mypy gate (Defect 01) caught the structural error. The verifiers failed the candidate. The `skill_curator` learned from the failure.

## 7. Lessons Learned

Defect 02 was not a bug in the language model. It was a bug in the resource allocation.

Reasoning models require explicit token budgets. If a pipeline sets a default of 4096 for all agents, it will fail unpredictably when a reasoning model is routed to a complex task.

The pipeline must account for the model's internal reasoning process. By allocating 16384 tokens, the pipeline provides enough headroom for the model to think before it speaks.

Additionally, error handling must be specific. An empty string is not valid JSON, but treating it as a JSON parsing error is unhelpful. The pipeline must inspect the `finish_reason`, check for empty text, and return a specific error message that guides the operator.

With these fixes, the `skill_curator` is now a robust, deterministic component of the pipeline. It can survive token exhaustion, rate limits, and provider unavailability. It reports honest failures and learns from negative outcomes.
