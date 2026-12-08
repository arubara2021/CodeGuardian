"""Deterministic model responses with no network and no credential.

The injection point already exists: ``FallbackModelProvider`` accepts a
``providers=`` mapping that overrides the registry's own adapters. The
model contract test uses exactly that with an in-process canned provider.

**Why responses are keyed by prompt, not by role name.** The router
resolves a role to a model id *before* calling the provider, so the
provider's ``complete(prompt, model, options)`` never receives the role
name. An earlier draft keyed responses by role and passed the model id
for both arguments of its lookup, so ``responses={"writer": ...}`` could
never match — and the defect survived because the probe that would have
caught it crashed earlier on an unrelated attribute error.

Keying by model id cannot fix it either: ``analyst`` and ``writer`` may
resolve to the *same* model, so the id cannot discriminate which body to
return. The prompt is the only reliable discriminator. Each role's
prompt carries a distinctive header, recorded in ``ROLE_MARKERS`` from
the prompt files themselves.

**What is settled and what is not.** Routing is settled: the model list
below is the one the contract test uses, so the writer resolves to one
family and the correctness verifier to another. Response *bodies* are the
caller's: each agent parses its model output into a typed result, and a
stub returning prose where an agent expects structure produces a refusal.
``responses`` maps a role to the exact text that role should receive;
``responder`` is an escape hatch for a caller that needs to inspect the
prompt itself.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "GROQ_MODEL_IDS",
    "ROLE_MARKERS",
    "ModelCall",
    "RecipeModelProvider",
    "groq_models",
    "role_from_prompt",
    "routing_router",
]

GROQ_MODEL_IDS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
)
"""Two families, so the verifier's family-exclusion constraint has something
to exclude. A single-family list makes that invariant untestable."""

ROLE_MARKERS: dict[str, tuple[str, ...]] = {
    "analyst": ("# Analyst Role", "You decide which files"),
    "tester": ("# Tester Role", "You write a characterization test"),
    "writer": ("# Writer Role", "You refactor one function"),
}
"""Role → distinctive prompt substrings, taken from the prompt files.

The first entry is the header and wins over the body phrases, so a prompt
that embeds another role's *output* cannot be misattributed.
"""


def role_from_prompt(prompt: str) -> str:
    """Infer the calling role from its prompt, or return an empty string.

    An unrecognised prompt is not an error. The verifier and curator
    prompts are not recorded here, and a caller exercising only those
    roles supplies ``responder`` or ``default_response`` instead.
    """
    for role, markers in ROLE_MARKERS.items():
        if markers[0] in prompt:
            return role
    for role, markers in ROLE_MARKERS.items():
        if any(marker in prompt for marker in markers[1:]):
            return role
    return ""


def groq_models() -> list[Any]:
    """Return the discovered-model list the registry expects."""
    from codeguardian.interfaces.model import ModelInfo

    return [
        ModelInfo(id=identifier, provider="", context_window=131072)
        for identifier in GROQ_MODEL_IDS
    ]


@dataclass(frozen=True, slots=True)
class ModelCall:
    """One recorded invocation, for assertions about routing and order."""

    role: str
    model: str
    prompt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "model": self.model,
            "prompt_chars": len(self.prompt),
        }


class RecipeModelProvider:
    """An in-process ``ModelProvider`` driven by per-role response text.

    Args:
        models: The discovered-model list. Defaults to ``groq_models()``.
        responses: Role name (or fully qualified model id) mapped to the
            exact response text. A role key is checked first.
        default_response: Text returned when nothing matches.
        failures: Model id mapped to an exception, for fallback tests.
        responder: ``(prompt, model) -> str``. When supplied it takes
            precedence over every map, for a caller that needs to branch
            on prompt content the markers do not capture.
    """

    def __init__(
        self,
        *,
        models: list[Any] | None = None,
        responses: Mapping[str, str] | None = None,
        default_response: str = "ok",
        failures: Mapping[str, Exception] | None = None,
        responder: Callable[[str, str], str] | None = None,
    ) -> None:
        self._models = list(models) if models is not None else groq_models()
        self._responses = dict(responses or {})
        self._default = default_response
        self._failures = dict(failures or {})
        self._responder = responder
        self.calls: list[ModelCall] = []

    def with_responses(self, responses: Mapping[str, str]) -> RecipeModelProvider:
        """Return a copy carrying ``responses`` merged over the current map."""
        merged = dict(self._responses)
        merged.update(responses)
        return RecipeModelProvider(
            models=self._models,
            responses=merged,
            default_response=self._default,
            failures=self._failures,
            responder=self._responder,
        )

    def roles_called(self) -> tuple[str, ...]:
        """Return the inferred roles in call order.

        An unrecognised prompt contributes an empty string rather than a
        model id, so a caller can see that a role went unidentified instead
        of mistaking a model id for a role name.
        """
        return tuple(call.role for call in self.calls)

    def _resolve(self, prompt: str, role: str, model: str) -> str:
        if self._responder is not None:
            return self._responder(prompt, model)
        if role and role in self._responses:
            return self._responses[role]
        if model in self._responses:
            return self._responses[model]
        return self._default

    async def list_models(self) -> list[Any]:
        """Return the model list without touching a network."""
        return list(self._models)

    def get_available_models(self) -> list[Any]:
        """Return the model list synchronously, as the protocol requires."""
        return list(self._models)

    def count_tokens(self, text: str, model: str) -> int:
        """Return the same length-based approximation the router uses."""
        del model
        return 0 if not text else max(1, len(text) // 4)

    async def complete(self, prompt: str, model: str, options: Any) -> Any:
        """Record the call and return the recipe's response for the role."""
        from codeguardian.interfaces.model import ModelResponse

        role = role_from_prompt(prompt)
        self.calls.append(ModelCall(role=role, model=model, prompt=prompt))
        failure = self._failures.get(model)
        if failure is not None:
            raise failure
        text = self._resolve(prompt, role, model)
        return ModelResponse(
            text=text,
            tokens_in=self.count_tokens(prompt, model),
            tokens_out=self.count_tokens(text, model),
            model_id=model,
            finish_reason="stop",
        )

    def stream(self, prompt: str, model: str, options: Any) -> AsyncIterator[Any]:
        """Yield the response as one chunk followed by a terminal chunk."""
        from codeguardian.interfaces.model import ModelChunk

        role = role_from_prompt(prompt)
        self.calls.append(ModelCall(role=role, model=model, prompt=prompt))
        text = self._resolve(prompt, role, model)

        async def generate() -> AsyncIterator[Any]:
            yield ModelChunk(text=text, done=False)
            yield ModelChunk(text="", done=True)

        return generate()


def routing_router(
    *,
    responses: Mapping[str, str] | None = None,
    default_response: str = "ok",
    failures: Mapping[str, Exception] | None = None,
    responder: Callable[[str, str], str] | None = None,
    **router_kwargs: Any,
) -> tuple[Any, RecipeModelProvider]:
    """Build a real fallback router over one deterministic provider.

    The router, the registry, the role constraints, and the family
    exclusion are all real. Only the transport is replaced. Returns the
    router and the provider so a caller can assert on recorded calls.
    """
    from codeguardian.core.providers.fallback_router import FallbackModelProvider
    from codeguardian.core.providers.model_registry import ModelRegistry

    provider = RecipeModelProvider(
        responses=responses,
        default_response=default_response,
        failures=failures,
        responder=responder,
    )
    registry = ModelRegistry.load()
    router = FallbackModelProvider(
        registry, providers={"groq": provider}, **router_kwargs
    )
    return router, provider
