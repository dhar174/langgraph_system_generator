"""Model-specific options for supported OpenAI API compatibility modes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langgraph_system_generator.utils.error_handling import GenerationError

LUNA_MODEL = "gpt-6-luna"
DEFAULT_MODEL = LUNA_MODEL
OPENAI_BASE_URL = "https://api.openai.com/v1"


@dataclass(frozen=True)
class ModelProfile:
    label: str
    reasoning_efforts: tuple[str, ...]
    max_output_tokens: int = 128000
    default_reasoning_effort: str | None = None


# OpenAI's current API catalog; keep this as the source for the picker and
# admission rules. Unlisted model IDs remain valid as provider-specific IDs.
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
OPENAI_MODEL_PROFILES = {
    "gpt-6.3-astra": ModelProfile("GPT-6.3 Astra", _EFFORTS),
    "gpt-6.2-sol": ModelProfile("GPT-6.2 Sol", _EFFORTS),
    "gpt-6.1-terra": ModelProfile("GPT-6.1 Terra", ("none", *_EFFORTS)),
    LUNA_MODEL: ModelProfile(
        "GPT-6 Luna", ("none", *_EFFORTS), default_reasoning_effort="low"
    ),
}
LEGACY_MAX_OUTPUT_TOKENS = 32768
MAX_REQUEST_OUTPUT_TOKENS = max(
    LEGACY_MAX_OUTPUT_TOKENS,
    *(profile.max_output_tokens for profile in OPENAI_MODEL_PROFILES.values()),
)


def validate_generation_options(
    model: str,
    *,
    provider_id: str,
    reasoning_effort: str | None,
    max_tokens: int | None,
    limit_legacy: bool = False,
) -> None:
    """Validate explicit controls without interpreting unknown provider models."""
    profile = OPENAI_MODEL_PROFILES.get(model) if provider_id == "openai" else None
    if reasoning_effort is not None and (
        profile is None or reasoning_effort not in profile.reasoning_efforts
    ):
        raise GenerationError(
            "Reasoning effort is not supported for the selected model and provider.",
            code="unsupported_reasoning_effort",
            status_code=400,
        )
    limit = (
        profile.max_output_tokens
        if profile
        else (LEGACY_MAX_OUTPUT_TOKENS if limit_legacy else None)
    )
    if max_tokens is not None and (
        type(max_tokens) is not int
        or max_tokens < 1
        or (limit is not None and max_tokens > limit)
    ):
        range_description = f" no greater than {limit}" if limit is not None else ""
        raise GenerationError(
            f"Max tokens must be a positive integer{range_description} for the selected model and provider.",
            code="invalid_max_tokens",
            status_code=400,
        )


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
    model: str | None,
    *,
    api_base: str | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Return ChatOpenAI options required by models with a fixed API shape.

    Current profiles use Responses and omit sampling parameters. Luna defaults
    to low reasoning; the others omit effort unless explicitly requested.
    Custom API bases retain their existing Chat Completions behavior.
    """
    profile = OPENAI_MODEL_PROFILES.get(model or "")
    if profile is None:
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
    result: dict[str, Any] = {
        "use_responses_api": True,
        "output_version": "responses/v1",
    }
    effort = (
        reasoning_effort
        if reasoning_effort is not None
        else profile.default_reasoning_effort
    )
    if effort is not None:
        result["reasoning"] = {"effort": effort}
    return result
