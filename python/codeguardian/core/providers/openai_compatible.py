"""Adapter for any OpenAI-compatible endpoint.

Groq, Ollama, vLLM, llama.cpp, and LM Studio all expose the OpenAI
Chat Completions API and the OpenAI ``/models`` shape. This subclass
requires a ``base_url`` and permits an empty API key.
"""

from __future__ import annotations

import os

from codeguardian.core.errors import CodeGuardianError, ErrorCode

from .openai_model import OpenAIProvider

__all__ = ["OpenAICompatibleProvider"]


class OpenAICompatibleProvider(OpenAIProvider):
    """The ``ModelProvider`` implementation for an OpenAI-compatible API."""

    _provider_name: str = "openai_compatible"
    _require_api_key: bool = False

    def __init__(
        self,
        api_key: str | None,
        *,
        base_url: str,
        transport=None,
        timeout: float | None = None,
    ) -> None:
        if not base_url:
            raise CodeGuardianError(
                ErrorCode.MODEL_AUTH_FAILED,
                "openai-compatible provider requires a base_url",
            )
        # CPU inference on a small local model can spend minutes on prefill
        # alone. The 60s default is right for a cloud endpoint and wrong for
        # a laptop. An explicit argument still wins; the env var only sets
        # the default when the caller supplied nothing.
        resolved_timeout = timeout
        if resolved_timeout is None:
            raw = os.environ.get("CODEGUARDIAN_MODEL_TIMEOUT_S", "").strip()
            try:
                resolved_timeout = float(raw) if raw else 60.0
            except ValueError:
                resolved_timeout = 60.0
        super().__init__(
            api_key,
            base_url=base_url,
            transport=transport,
            timeout=resolved_timeout,
        )
