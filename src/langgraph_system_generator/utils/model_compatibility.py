"""Model-specific options for supported OpenAI API compatibility modes."""

from __future__ import annotations

from typing import Any

from langgraph_system_generator.utils.error_handling import GenerationError

LUNA_MODEL = "gpt-6-luna"
DEFAULT_MODEL = LUNA_MODEL
OPENAI_BASE_URL = "https://api.openai.com/v1"

# Exact IDs from the Dec. 11, 2026 shutdown and the earlier picker retirement.
RETIRED_OPENAI_MODELS = frozenset(
    {
        "gpt-5",
        "gpt-5-2025-08-07",
        "gpt-5-mini",
        "gpt-5-mini-2025-08-07",
        "gpt-5-nano",
        "gpt-5-nano-2025-08-07",
        "gpt-5-pro",
        "gpt-5-pro-2025-10-06",
        "gpt-5.2-chat-latest",
        "o3",
        "o3-2025-04-16",
        "o3-pro",
        "o3-pro-2025-06-10",
    }
)


def resolve_live_model(
    model: str | None, *, default_model: str, provider_id: str
) -> str:
    """Migrate stale defaults and reject explicit retired first-party selections."""
    explicit = model.strip() if model else ""
    configured = default_model.strip() or DEFAULT_MODEL
    if provider_id == "openai":
        if explicit in RETIRED_OPENAI_MODELS:
            raise GenerationError(
                f"OpenAI model '{explicit}' has retired. Choose a current model "
                "or omit the model to use the default.",
                code="retired_openai_model",
                status_code=400,
            )
        if configured in RETIRED_OPENAI_MODELS:
            configured = DEFAULT_MODEL
    return explicit or configured


def chat_openai_compatibility_kwargs(
    model: str | None, *, api_base: str | None = None
) -> dict[str, Any]:
    """Return ChatOpenAI options required by models with a fixed API shape.

    Luna uses the OpenAI Responses API with low reasoning. Its request must omit
    sampling parameters such as temperature. Custom API bases retain their
    existing OpenAI-compatible Chat Completions behavior.
    """
    if model != LUNA_MODEL:
        return {}
    if api_base and api_base != OPENAI_BASE_URL:
        # The endpoint module imports config, which uses this module's defaults.
        from langgraph_system_generator.utils.llm_endpoint_security import (
            canonical_endpoint,
        )

        try:
            if canonical_endpoint(api_base, hosted=False) != OPENAI_BASE_URL:
                return {}
        except GenerationError:
            return {}
    return {
        "use_responses_api": True,
        "reasoning": {"effort": "low"},
        "output_version": "responses/v1",
    }
