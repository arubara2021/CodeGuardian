# The Model Layer

The model layer is the interface between the orchestration engine and the external language models. It is designed to be strictly provider-agnostic. CodeGuardian does not hardcode a dependency on OpenAI, Anthropic, or any specific vendor. Instead, it relies on a unified `ModelProvider` interface, a dynamic Model Registry, a sophisticated Fallback Router, and a Budget Envelope.

This architecture ensures that the pipeline remains functional even when a provider experiences an outage, when a model is deprecated, or when a project demands a strictly local, offline execution environment.

This document provides a comprehensive technical deep dive into the Model Layer. It details the provider adapters, the tier-based routing math, the budget degradation policies, and the cross-family independence enforcement.

## 1. The Provider Adapters

Every external language model interaction passes through a class that implements the `ModelProvider` protocol. CodeGuardian includes four built-in adapters, but the architecture is extensible to any OpenAI-compatible endpoint.

### 1.1 The Unified Interface

The interface defines four methods:

```python
class ModelProvider(Protocol):
    async def complete(self, prompt: str, model: str, options: ModelOptions) -> ModelResponse: ...
    def stream(self, prompt: str, model: str, options: ModelOptions) -> AsyncIterator[ModelChunk]: ...
    def count_tokens(self, text: str, model: str) -> int: ...
    def get_available_models(self) -> list[ModelInfo]: ...
```

The adapters do not leak SDK-specific exceptions. If an HTTP call fails, the adapter translates the failure into a typed `CodeGuardianError`.

### 1.2 The Anthropic Adapter

The `AnthropicProvider` communicates directly with the Anthropic Messages API. It requires a specific set of headers (`x-api-key`, `anthropic-version`) and payload structure.

A critical distinction in the Anthropic adapter is the handling of extended-thinking models. Anthropic models emit reasoning traces as `thinking_delta` events before emitting the actual `text_delta` events. If the model exhausts its `max_tokens` budget purely on thinking, it returns no visible text.

The adapter tracks `reasoning_chars` during the stream. If the stream finishes with no visible text and a `stop_reason="max_tokens"`, it raises a specific `MODEL_CONTEXT_EXCEEDED` error. The error message explicitly names the character count of the reasoning trace, allowing the operator to know exactly how much they need to increase the token budget.

```python
if not any_text and stop_reason == "max_tokens":
    raise _budget_exhausted("Anthropic", model, stop_reason, reasoning_chars)
```

### 1.3 The DeepSeek Adapter

The `DeepSeekProvider` is a subclass of the `OpenAIProvider`. It requires only one line of code to override the base URL.

```python
class DeepSeekProvider(OpenAIProvider):
    _provider_name: str = "deepseek"
    _require_api_key: bool = True

    def __init__(self, api_key: str | None, *, base_url: str | None = None, **kwargs) -> None:
        super().__init__(
            api_key,
            base_url=base_url or "https://api.deepseek.com/v1",
            **kwargs
        )
```

This subclassing is not a shortcut; it is the architectural point. Any provider that exposes an OpenAI Chat Completions API (like Groq, Ollama, vLLM, or LM Studio) can be integrated instantly by pointing the `OpenAICompatibleProvider` at the correct base URL.

### 1.4 HTTP Status Translation

All adapters implement a strict translation layer for HTTP errors.

- **401/403:** Translates to `MODEL_AUTH_FAILED`.
- **429:** Translates to `MODEL_RATE_LIMITED`.
- **400 with "context":** Translates to `MODEL_CONTEXT_EXCEEDED`.
- **500-599:** Translates to `MODEL_UNAVAILABLE`.

If an adapter returns a generic 400 error or an unhandled status, the router does not guess. It raises `MODEL_UNKNOWN` and includes the response body snippet for debugging.

## 2. The Model Registry

The `ModelRegistry` is the single source of truth for how to reach a provider and which models are available. It is not a static list of hardcoded models.

### 2.1 Live Discovery

When the router needs to plan a run, it queries the registry. The registry does not read a hardcoded model list. It calls the provider's `list_models()` method and caches the result for the process lifetime. If a provider releases a new model tomorrow, the router will discover it on the next planning step without requiring a CodeGuardian update.

### 2.2 Metadata Enrichment

While discovery finds the live models, the `metadata.json` file enriches those models with the attributes the router needs to make decisions.

Each metadata entry contains:
- `tier`: `local`, `mid`, `frontier`, or `apex`.
- `family`: The model family (used for cross-family independence).
- `capabilities`: `coding`, `reasoning`, etc.
- `input_cost_per_mtok` and `output_cost_per_mtok`.

If a newly released model is discovered but does not yet exist in `metadata.json`, the registry does not fail. It assigns conservative synthetic defaults (mid-tier, no specific capabilities, zero cost). The model is still usable, but the router will likely prefer a model with known metadata until the file is updated.

### 2.3 Role Resolution

The `registry.json` file defines the configuration for the seven core roles: `analyst`, `tester`, `writer`, `correctness_verifier`, `security_verifier`, `contract_verifier`, and `skill_curator`.

Each role has three possible modes:

1. **`pinned`**: The role uses exactly one model. If it fails, the run fails.
2. **`chain`**: The role tries a specific fallback sequence of models in order.
3. **`auto`**: The router dynamically selects the best model based on the scoring math (see Section 3).

Each role also declares constraints:
- `min_tier`: The writer requires `frontier`. The skill curator requires nothing.
- `requires_capabilities`: The tester requires `coding`. The analyst requires `reasoning`.
- `different_family_from`: The verifiers require a family different from the `writer`.
- `require_no_tool_calls`: The writer and verifiers set this to `true`, preventing fallback retries if a side effect (like modifying a file) has already occurred.

## 3. The Fallback Router

The `FallbackModelProvider` is the central decision engine. It does not just route requests; it scores models, manages cooldowns, and enforces budget constraints.

### 3.1 The Four Tiers

CodeGuardian does not score models by names like "GPT-4" or "Claude 3". It scores by abstract tier:

1. **`cheap`**: Fastest, lowest cost, usually local or small models.
2. **`standard`**: The workhorse mid-tier models.
3. **`frontier`**: The most capable models, used for the writer and security verifier.
4. **`apex`**: The absolute highest-tier available.

The default tier mapping is defined in `routing.py`:

```python
ROLE_TIER = MappingProxyType({
    "writer": "frontier",
    "analyst": "frontier",
    "tester": "standard",
    "skill_curator": "cheap",
    # ...
})
```

### 3.2 The Scoring Math

When a role is set to `auto`, the router must choose the best model from the eligible pool. It uses a specific scoring function to break ties.

The router calculates the *distance* between the candidate model's tier and the preferred tier for the role. If the preferred tier is `frontier`, a `frontier` model gets a distance of `0`, a `standard` model gets `1`, and a `cheap` model gets `2`.

If multiple models have the same distance, the router breaks the tie by combined cost (cheaper is better). If costs are identical, it sorts alphabetically by model ID to ensure determinism.

```python
def sort_key(profile: CapabilityProfile) -> tuple[int, float, str]:
    distance = abs(_TIER_ORDER.index(profile.tier) - preferred_index)
    cost = profile.input_cost_per_m + profile.output_cost_per_m
    return (distance, cost, profile.model_id)
```

### 3.3 Escalation Triggers

If a model fails, the router does not just retry. It analyzes the failure. If the failure is an objective quality signal (like a schema violation or a signature drift), the router escalates the tier for the next attempt.

```python
ESCALATION_TRIGGERS = MappingProxyType({
    "writer": frozenset({"signature_drift", "pre_check_failed", "schema_violation"}),
    "tester": frozenset({"parse_error", "no_assertions"}),
    # ...
})
```

If the writer fails with a `signature_drift`, the router will downgrade the target tier to `apex` for the retry, ensuring the next attempt uses a smarter model.

### 3.4 Cooldown Management

If a model fails permanently or exhausts its retries, the router places it on a 60-second cooldown. Future planning steps will skip that model.

However, a `MODEL_CONTEXT_EXCEEDED` error does not trigger a cooldown. A context overflow is request-specific. The model is still healthy; the prompt was just too large. Cooling down a healthy model because of a large request would deprive the system of a working resource.

### 3.5 Cross-Family Independence

This is the strongest guarantee of the router. The three verifiers (correctness, security, contract) must be independent of the writer.

The router tracks the family of the model used for the `writer` in `_last_used_by_role`. When planning the verifiers, it calls `_excluded_families_for("writer")`. If the writer used `openai`, the router builds a set `{"openai"}` and excludes every model in that family from the verifier's eligible pool.

If no model exists that satisfies the constraints and the family exclusion, the router raises a `SYS_INVARIANT_VIOLATED` error. It refuses to run the verifiers with the writer's family.

## 4. The Budget Envelope

Token costs can escalate rapidly during an autonomous pipeline. The `BudgetEnvelope` enforces a per-run cap on cost, tokens, and wall-clock time.

### 4.1 The Four Pressure Levels

The envelope does not just halt the run when the budget hits 100%. It emits four distinct pressure levels:

1. **`ok`**: The run is under budget. Proceed normally.
2. **`downgrade`**: The run is at 80% of its cap. The router receives this signal and downgrades the target tier for the next call. A `frontier` call becomes a `standard` call.
3. **`pause`**: The run is at 80% of its cap, but the degradation policy is set to `pause`. The router pauses the run and waits for the rate-limit window to reset.
4. **`halt`**: The run has hit 100% of its cap. The envelope refuses the call and raises a `BudgetExceededError`.

### 4.2 Degradation Policies

The operator configures the degradation policy based on the deployment context.

- **`fail`**: Emits `ok` until 100%, then `halt`. Suitable for CI pipelines where a run that cannot complete within budget should stop immediately rather than silently downgrade to a worse model.
- **`downgrade`**: Emits `downgrade` at 80%, then `halt` at 100%. Suitable for interactive sessions where the tester and verifier catch most downgrade-induced errors.
- **`pause`**: Emits `pause` at 80%, then `halt` at 100%. Suitable for free-tier providers with low tokens-per-minute caps.

### 4.3 Cost Tracking

The router calculates the cost of every completion using the metadata's pricing table. If the provider returns exact billing data in the API response, the router uses that. If not, the router estimates the cost based on token counts.

The cumulative spend is recorded in the `CostLedger` and streamed to the UI. If a provider (like a local Ollama instance) returns zero cost, the envelope handles it gracefully. The envelope treats zero cost as valid, allowing local runs to execute without triggering false budget halts.

## 5. Account Health and Zero-Token Probes

Before a run starts, CodeGuardian must verify that the configured API keys are valid. A standard validation by sending a test prompt costs money and consumes tokens. CodeGuardian avoids this entirely.

### 5.1 The Zero-Token Probe

The `account.py` module uses the provider's `list_models()` endpoint to validate a credential. `list_models()` is a metadata GET request. It authenticates the key but does not consume completion budget.

When the operator runs `cg config doctor`, the system instantiates the adapter and calls `list_models()`. If the API returns the model catalogue, the key is valid. If the API returns a 401, the key is invalid. The probe never generates text.

### 5.2 Balance Queries

Different providers expose different billing APIs.

- **DeepSeek** exposes a `/user/balance` endpoint. CodeGuardian queries this endpoint and displays the exact remaining balance.
- **Anthropic**, **OpenAI**, and **Groq** do not expose a standard balance API. CodeGuardian does not fabricate a zero balance. It reports `available: False` with a note explaining that the provider does not publish balance data.

## 6. Local Model Integration

CodeGuardian treats local models as first-class citizens. Because it relies on the `OpenAICompatibleProvider`, any local runtime that exposes an OpenAI-compatible API can be used.

This includes:
- Ollama (`http://localhost:11434/v1`)
- llama.cpp (`http://localhost:8080/v1`)
- vLLM (`http://localhost:8000/v1`)
- LM Studio (`http://localhost:1234/v1`)

When a local model is used, the router assigns zero cost to the model. The Budget Envelope never downgrades or halts due to cost pressure. The only constraint is the context window.

For local reasoning models (like a local deployment of a DeepSeek or Qwen reasoning model), the provider adapters enforce a strict `max_tokens` floor. If the operator sets `max_tokens` to 4096 for a reasoning model, the adapter overrides it to 16384. This prevents the model from exhausting its token budget on internal thinking and returning an empty string.
