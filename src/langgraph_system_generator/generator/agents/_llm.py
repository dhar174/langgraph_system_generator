"""Shared helpers for generator-agent ChatOpenAI construction."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
import json
from typing import Any

import httpx
from httpx import AsyncClient, Client
from langchain_openai import ChatOpenAI
from openai import DEFAULT_TIMEOUT

from langgraph_system_generator.generator.utils import OutputLimitError
from langgraph_system_generator.utils.config import ModelConfig, settings
from langgraph_system_generator.utils.credential_redaction import (
    install_llm_log_redaction,
)
from langgraph_system_generator.utils.error_handling import GenerationError
from langgraph_system_generator.utils.llm_endpoint_security import authorize_endpoint
from langgraph_system_generator.utils.model_compatibility import (
    chat_openai_compatibility_kwargs,
    validate_generation_options,
)

_owned_transports: ContextVar[list[tuple[httpx.Client, httpx.AsyncClient]] | None] = (
    ContextVar("llm_transports", default=None)
)


@asynccontextmanager
async def llm_transport_scope() -> AsyncIterator[None]:
    """Close generation-owned clients, including on failure and cancellation."""
    clients: list[tuple[httpx.Client, httpx.AsyncClient]] = []
    token = _owned_transports.set(clients)
    try:
        yield
    finally:
        _owned_transports.reset(token)
        for sync, asynchronous in clients:
            sync.close()
            await asynchronous.aclose()


def build_chat_llm(
    *,
    model: str | None = None,
    model_config: ModelConfig | None = None,
    chat_openai_class: type[ChatOpenAI] = ChatOpenAI,
) -> Any:
    """Bind destination and credentials explicitly; never use SDK auth fallback.

    Direct agent callers own the returned client's transports. Shared generation
    uses ``llm_transport_scope`` for deterministic cleanup.
    """
    config = model_config or ModelConfig(
        model=model or settings.default_model,
        temperature=0.0,
    )
    binding = authorize_endpoint(config.api_base, config.endpoint_policy)
    validate_generation_options(
        config.model, provider_id=binding.provider_id,
        reasoning_effort=config.reasoning_effort, max_tokens=config.max_tokens,
    )
    key = binding.credential()
    install_llm_log_redaction()

    def check_request(request: httpx.Request) -> None:
        permitted = {
            binding.base_url + "/chat/completions",
            binding.base_url + "/responses",
        }
        if str(request.url) not in permitted:
            raise GenerationError(
                "LLM transport destination rejected.",
                code="endpoint_not_allowed",
                status_code=403,
            )
        # Rebuild headers rather than trusting ambient SDK custom headers, even
        # when an override uses an otherwise ordinary name such as Host.
        official_metadata = {
            name: request.headers[name]
            for name in ("openai-organization", "openai-project")
            if binding.provider_id == "openai" and name in request.headers
        }
        raw_mode = request.headers.get("x-stainless-raw-response")
        if raw_mode in {"true", "stream"}:
            official_metadata["x-stainless-raw-response"] = raw_mode
        request.headers.clear()
        request.headers.update(
            {
                "Host": request.url.netloc.decode("ascii"),
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Content-Length": str(len(request.content)),
                "User-Agent": "langgraph-system-generator",
                "Authorization": "Bearer " + key,
                **official_metadata,
            }
        )

    async def check_async_request(request: httpx.Request) -> None:
        check_request(request)

    def check_response_status(response: httpx.Response) -> None:
        if response.status_code >= 300:
            # Provider bodies and headers can echo secrets. Classify before SDK
            # diagnostics, preserving status without including remote content.
            raise GenerationError(
                f"LLM provider returned HTTP {response.status_code}.",
                code="llm_provider_error",
                phase="llm_request",
                status_code=502,
                details={"provider_status": response.status_code},
            )

    def is_responses_json(response: httpx.Response) -> bool:
        content_type = response.headers.get("content-type", "").lower()
        if not (
            200 <= response.status_code < 300
            and str(response.request.url) == binding.base_url + "/responses"
            and content_type.startswith("application/json")
            and response.request.headers.get("x-stainless-raw-response") != "stream"
        ):
            return False
        try:
            request_payload = json.loads(response.request.content)
        except (ValueError, UnicodeDecodeError):
            return False
        return (
            isinstance(request_payload, dict)
            and request_payload.get("stream") is not True
        )

    def check_incomplete_response(response: httpx.Response) -> None:
        try:
            payload = response.json()
        except ValueError:
            return  # SDK owns other response parsing and error classification.
        if not isinstance(payload, dict):
            return
        details = payload.get("incomplete_details")
        if (
            payload.get("status") == "incomplete"
            and isinstance(details, dict)
            and details.get("reason") in {"max_output_tokens", "max_tokens"}
        ):
            raise OutputLimitError(
                "Model response was incomplete due to the output token limit."
            )

    def check_response(response: httpx.Response) -> None:
        check_response_status(response)
        if is_responses_json(response):
            response.read()
            check_incomplete_response(response)

    async def check_async_response(response: httpx.Response) -> None:
        check_response_status(response)
        if is_responses_json(response):
            await response.aread()
            check_incomplete_response(response)

    sync = Client(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(**DEFAULT_TIMEOUT.as_dict()),
        event_hooks={"request": [check_request], "response": [check_response]},
    )
    asynchronous = AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(**DEFAULT_TIMEOUT.as_dict()),
        event_hooks={
            "request": [check_async_request],
            "response": [check_async_response],
        },
    )
    owner = _owned_transports.get()
    if owner is not None:
        owner.append((sync, asynchronous))
    llm_kwargs: dict[str, Any] = {
        "model": config.model,
        "base_url": binding.base_url,
        "api_key": key,
        "http_client": sync,
        "http_async_client": asynchronous,
        "openai_proxy": "",
        "organization": "",
        "max_retries": 0,
        "timeout": DEFAULT_TIMEOUT,
    }
    compatibility_kwargs = chat_openai_compatibility_kwargs(
        config.model, api_base=binding.base_url, reasoning_effort=config.reasoning_effort
    )
    if compatibility_kwargs:
        llm_kwargs.update(compatibility_kwargs)
    else:
        llm_kwargs["temperature"] = config.temperature
    if config.max_tokens is not None:
        llm_kwargs["max_tokens"] = config.max_tokens
    try:
        return chat_openai_class(**llm_kwargs)
    except (TypeError, ValueError):
        sync.close()
        raise GenerationError(
            "LLM client initialization failed.",
            code="llm_configuration_error",
            status_code=503,
        ) from None
