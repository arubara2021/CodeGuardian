# ADR-001: Provider-Agnostic Model Layer

**Status:** Accepted
**Date:** 2026-12-11
**Deciders:** CodeGuardian Architecture Team
**Related Documents:** `14-model-strategy.md`, `04-architecture.md`, `fallback_router.py`, `model_registry.py`

## 1. Context and Problem Statement

CodeGuardian is an autonomous code-refactoring agent that relies heavily on Large Language Models (LLMs) for planning, synthesis, and semantic verification. When the project began, the AI landscape was already highly fragmented and evolving rapidly. New frontier models were being released monthly, each with different context windows, pricing structures, and capability profiles.

The architectural team faced a fundamental question: **How should the Python engine interact with external language models?**

There were three primary constraints driving the need for a decision:

1. **The Cross-Model Verification Requirement:** The core thesis of CodeGuardian is that a model cannot reliably review its own code without sharing its own blind spots. To mitigate this, the pipeline requires three independent verifiers drawn from a *different* model family than the writer. If the system were hardcoded to a single vendor, this cross-family independence would be impossible to enforce.
2. **The Local Model Requirement:** Enterprises and individual developers often require offline, zero-cost execution. The engine needed to support local runtimes (like Ollama, vLLM, llama.cpp, and LM Studio) without requiring a massive rewrite of the provider layer.
3. **The Cost and Routing Requirement:** Different pipeline phases have different difficulty levels. The Analyst role (context assembly) is simpler and can run on a cheap model. The Writer role (code synthesis) requires a frontier model. The engine needed a mechanism to dynamically route requests to the cheapest adequate model and automatically fallback if a provider failed.

A naive implementation would involve importing the OpenAI SDK directly into the Writer agent, the Anthropic SDK into the Verifier agent, and writing custom HTTP calls for local models. This approach is brittle, locks the codebase to specific vendors, and makes cost tracking and failover nearly impossible to coordinate.

## 2. Decision

We decided to implement a strictly **Provider-Agnostic Model Layer**.

The pipeline will never interact with a vendor SDK directly. Instead, every model interaction will pass through a single abstract interface: the `ModelProvider` Protocol.

The decision encompasses five specific architectural mandates:

### 2.1 The `ModelProvider` Protocol
We will define a unified interface that exposes four methods: `complete`, `stream`, `count_tokens`, and `get_available_models`. The Python engine will only ever call these methods. It will not know if the underlying implementation is talking to OpenAI, Anthropic, or a local Rust binary.

### 2.2 The OpenAI-Compatible Standard
To avoid writing custom adapters for every local runtime, we will adopt the OpenAI Chat Completions API as the de facto standard for local execution. By implementing a single `OpenAICompatibleProvider`, the system instantly supports Ollama, vLLM, llama.cpp, LM Studio, and LocalAI.

### 2.3 Dynamic Model Discovery
We will not hardcode a static list of supported models. The `ModelRegistry` will query the provider's `/v1/models` endpoint at runtime to discover what is actually available. This ensures that when a provider releases a new model, CodeGuardian can use it immediately without a software update.

### 2.4 Metadata Enrichment
While discovery finds the live models, the engine needs to know their capabilities, pricing, and family. This data will be stored in a `metadata.json` file. If a newly discovered model is missing from this file, the registry will assign it synthetic defaults (mid-tier, zero cost) rather than crashing.

### 2.5 Centralized Routing and Budgeting
Model selection will not be left to the individual agents. The `FallbackModelProvider` will intercept every request. It will enforce the `BudgetEnvelope` (downgrading or halting requests based on cost), enforce cross-family independence for verifiers, and manage the fallback chain in the event of rate limits or outages.

## 3. Alternatives Considered

Before settling on the provider-agnostic architecture, the team evaluated three alternative approaches.

### 3.1 Direct Vendor SDK Integration

**Description:** The Writer agent imports the OpenAI SDK directly. The Security Verifier imports the Anthropic SDK. The Tester uses a local Python library for Ollama.

**Why it was rejected:**
- **Vendor Lock-in:** It ties the engine's lifecycle to the SDK releases of specific vendors.
- **Testing Friction:** Unit tests would require network mocks for every different SDK. A single test of the pipeline would need to mock OpenAI, Anthropic, and Ollama simultaneously.
- **Duplication:** Error handling, retry logic, and cost tracking would have to be reimplemented for every vendor.
- **Cross-Family Independence:** Enforcing a rule that the Writer uses Family A and the Verifiers use Family B would require hardcoded conditional logic scattered across the codebase.

### 3.2 Third-Party Abstraction Layers (LangChain / LiteLLM)

**Description:** Use a well-known third-party library like LangChain or LiteLLM to handle the provider abstraction, retries, and cost tracking.

**Why it was rejected:**
- **Control over the Trust Boundary:** CodeGuardian requires extreme control over how prompts are rendered and how responses are validated. LiteLLM abstracts away the HTTP layer, making it difficult to enforce strict JSON schema validation before the response reaches the agent.
- **Dependency Bloat:** LangChain brings in a massive dependency tree. CodeGuardian is designed to be a highly auditable, lightweight engine. Injecting a large third-party framework creates an opaque surface area that is hard to security-audit.
- **The Budget Envelope:** The specific degradation policies (downgrade at 80 percent, halt at 100 percent) and the cross-family exclusion logic are unique to CodeGuardian. A third-party router would not natively support these constraints without deep subclassing.

### 3.3 Static Model Lists

**Description:** Hardcode a list of approved model IDs (e.g., `claude-3-5-sonnet`, `gpt-4o`) into the configuration file and build adapters only for those.

**Why it was rejected:**
- **Maintenance Burden:** The AI model landscape changes weekly. A static list requires a new release of CodeGuardian every time a model is deprecated or a new one is released.
- **Provider Rotations:** Providers frequently rotate model IDs on their free tiers. A static list would break silently when the provider removes a model. Dynamic discovery solves this.

## 4. Consequences

### 4.1 Positive Consequences

**Enforced Cross-Family Independence.** The `FallbackModelProvider` reads the `_last_used_by_role` state. If the Writer uses an OpenAI model, the router automatically excludes all OpenAI models from the verifier's eligible pool. This is enforced by the engine, not by configuration. The tests in `test_context_and_routing.py` explicitly prove this exclusion.

**Zero-Cost Local Execution.** A user can run the entire pipeline on an offline laptop by setting `base_url` to `http://localhost:11434/v1`. Because the `OpenAICompatibleProvider` is just an HTTP client, the engine does not care that the endpoint is a local Ollama instance. The `BudgetEnvelope` recognizes the zero cost and prevents false halts.

**Unified Cost Tracking.** Because every call flows through the `ModelProvider` interface, the `FallbackModelProvider` can calculate the estimated USD cost using the `metadata.json` pricing table. It records the settled cost in the `CostLedger` and the audit chain. No matter if the model is from DeepSeek or Groq, the cost is tracked uniformly.

**Automatic Failover.** If the primary model throws a `MODEL_RATE_LIMITED` error, the router automatically falls back to the next model in the chain. If all cloud models fail, it falls back to a local model.

**Simplified Testing.** The entire test suite for the agents uses a `FakeProvider` that inherits from `ModelProvider`. The tests never touch the network.

### 4.2 Negative Consequences

**Loss of Proprietary Features.** By standardizing on the `complete` and `stream` methods, the engine cannot natively use vendor-specific features like OpenAI's Assistants API, Anthropic's native tool-use syntax, or Google's specific grounding APIs. This was deemed an acceptable trade-off because CodeGuardian relies on structured prompting and schema validation, not vendor-specific agent frameworks.

**Abstraction Overhead.** The `ModelProvider` interface hides the underlying HTTP details. When a provider returns a malformed response, the adapter must translate it into a typed `CodeGuardianError`. This requires writing a specific error translation layer for every adapter (`_raise_for_status`).

**Context Window Management.** The `ModelProvider` does not automatically enforce the context window of the target model. If a prompt exceeds the window, the provider returns an error. The engine must rely on the `ContextEngine` and the `ContextBudget` to ensure the prompt fits before it is dispatched.

## 5. Implementation Details

The decision is implemented across three primary Python modules.

### 5.1 The Interface (`interfaces/model.py`)
The `ModelProvider` Protocol defines the contract. The `ModelOptions` dataclass carries generation parameters. The `ModelResponse` dataclass normalizes the output (text, tokens, finish reason).

### 5.2 The Registry (`model_registry.py`)
The registry reads `registry.json` (which defines how to reach a provider) and `metadata.json` (which defines the capabilities of a model).

The `registry.json` uses a declarative schema. It defines the provider name, the adapter class to use, the base URL, and the authentication source (keychain or environment variable).

```json
"groq": {
  "adapter": "openai_compatible",
  "base_url": "https://api.groq.com/openai/v1",
  "api_key_source": "env",
  "api_key_env": "GROQ_API_KEY"
}
```

### 5.3 The Router (`fallback_router.py`)
The router is the most complex component. It plans the attempt sequence. It scores models based on their tier and cost. It enforces the degradation policy. It marks models for cooldown when they fail permanently.

Crucially, the router separates the concept of a *role* from a *model*. A role (like `writer`) has constraints (e.g., `min_tier = "frontier"`, `requires_capabilities = {"coding"}`). The router finds the live models that satisfy those constraints and ranks them.

## 6. Verification

The architecture is proven by the unit tests in `tests/unit/core/test_context_and_routing.py`.

1. **Tier Mapping:** The tests verify that metadata tiers (`local`, `mid`, `frontier`, `apex`) map correctly to routing tiers (`cheap`, `standard`, `frontier`, `apex`).
2. **Budget Degradation:** `test_downgrade_at_80_percent` and `test_halt_at_cap` prove that the `BudgetEnvelope` enforces the configured limits.
3. **Blast Band Override:** `test_blast_override_block_on_contract_verifier` proves that a `block` recommendation from the blast engine forces the router to use the frontier tier for the verifiers, regardless of budget pressure.
4. **Family Exclusion:** `TestFamilyExclusionFailsLoud` proves that if the writer uses a model from the `openai` family, the router explicitly excludes `openai` from the verifier's candidate pool. If the registry is corrupted and the family cannot be resolved, the router raises a `SYS_INVARIANT_VIOLATED` error rather than silently ignoring the guarantee.

## 7. Compliance and Evolution

This decision is permanent for the v1 architecture. To add a new provider, a developer must only implement the `ModelProvider` interface and register the adapter name in `model_registry.py`. They do not need to touch the agents or the orchestrator.

If a future requirement demands a proprietary feature (e.g., Anthropic's specific prompt caching syntax), it must be implemented inside the `AnthropicProvider` adapter, not leaked into the agent prompts. The agents must remain completely blind to the provider implementation.
