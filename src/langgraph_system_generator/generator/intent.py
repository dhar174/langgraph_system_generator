"""Bounded, intake-owned description of deliverable and application intent.

Free text is an advisory interpretation, never an executable instruction or a
claim that the requested behavior has been implemented or verified.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from langgraph_system_generator.utils.credential_redaction import (
    _sanitize_text_credentials,
)


class IntentSource(BaseModel):
    """A role and 1-based turn index, without the source message itself."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    role: Literal[
        "user", "assistant", "system", "request_option", "legacy_prompt", "unknown"
    ] = "unknown"
    turn: int = Field(default=1, ge=1, le=10000)


class IntentFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    value: str | None = Field(default=None, max_length=300)
    status: Literal["explicit", "assumed", "ambiguous", "unknown", "unavailable"] = (
        "unknown"
    )
    source: IntentSource | None = None
    truncated: bool = False

    @model_validator(mode="after")
    def validate_fact(self) -> IntentFact:
        if self.status in {"explicit", "assumed"} and not (
            self.value and self.value.strip()
        ):
            raise ValueError("known intent facts require a value")
        if (
            self.status in {"ambiguous", "unknown", "unavailable"}
            and self.value is not None
        ):
            raise ValueError("unknown or unavailable facts must not invent a value")
        if self.status == "explicit" and (
            not self.source or self.source.role not in {"user", "request_option"}
        ):
            raise ValueError("explicit facts require a user source")
        return self


class RuntimeCredentialFact(IntentFact):
    """Only the generated runtime's credential requirement; unknown has no value."""

    value: Literal["required", "not_required"] | None = None


class IntentFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: tuple[IntentFact, ...] = Field(default_factory=tuple, max_length=12)
    status: Literal["explicit", "assumed", "ambiguous", "unknown", "unavailable"] = (
        "unknown"
    )

    @model_validator(mode="after")
    def validate_items(self) -> IntentFacts:
        if self.status in {"explicit", "assumed"} and not self.items:
            raise ValueError("known intent lists require items")
        if self.status in {"ambiguous", "unknown", "unavailable"} and self.items:
            raise ValueError("unknown or unavailable lists must not contain items")
        if self.status == "explicit" and any(
            item.status != "explicit" for item in self.items
        ):
            raise ValueError("explicit lists require explicitly sourced items")
        return self


class GenerationIntent(BaseModel):
    """Versioned snapshot; only intake produces it, later stages read it."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["1.0"] = "1.0"
    intent_id: str = Field(pattern=r"^intent-v1-[0-9a-f]{16}$")
    extraction: Literal["model", "deterministic", "unavailable"]
    artifact_kind: IntentFact = Field(default_factory=IntentFact)
    runtime_kind: Literal["application", "notebook_authoring", "unknown"] = "unknown"
    application_objective: IntentFact = Field(default_factory=IntentFact)
    inputs: IntentFacts = Field(default_factory=IntentFacts)
    outputs: IntentFacts = Field(default_factory=IntentFacts)
    explicit_constraints: IntentFacts = Field(default_factory=IntentFacts)
    required_capabilities: IntentFacts = Field(default_factory=IntentFacts)
    success_scenarios: IntentFacts = Field(default_factory=IntentFacts)
    runtime_credential_need: RuntimeCredentialFact = Field(
        default_factory=RuntimeCredentialFact
    )
    requested_architecture: IntentFact = Field(default_factory=IntentFact)
    inferred_strategy: IntentFact = Field(default_factory=IntentFact)

    @model_validator(mode="after")
    def validate_runtime_kind(self) -> GenerationIntent:
        if self.runtime_kind != "unknown" and not self.application_objective.source:
            raise ValueError("runtime classification requires objective provenance")
        return self


_FACT_FIELDS = (
    "artifact_kind",
    "application_objective",
    "runtime_credential_need",
    "requested_architecture",
    "inferred_strategy",
)
_LIST_FIELDS = (
    "inputs",
    "outputs",
    "explicit_constraints",
    "required_capabilities",
    "success_scenarios",
)
_ALLOWED_ROLES = {"user", "assistant", "system"}


def _turns(
    prompt: str, messages: Sequence[Mapping[str, Any] | str] | None
) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for message in messages or []:
        if isinstance(message, str):
            role, text = "user", message
        elif isinstance(message, Mapping):
            role = str(message.get("role") or message.get("type") or "user").lower()
            text = str(message.get("content") or "")
        else:
            continue
        if text.strip():
            turns.append((role if role in _ALLOWED_ROLES else "unknown", text))
    if not turns:
        return [("user", prompt)]
    if prompt.strip() and not any(role == "user" for role, _ in turns):
        turns.append(("legacy_prompt", prompt))
    return turns


def _safe_fact(raw: Any, turns: list[tuple[str, str]]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TypeError("intent fact must be an object")
    fact = dict(raw)
    if set(fact) - {"value", "status", "source", "truncated"}:
        raise ValueError("unexpected intent fact field")
    value = fact.get("value")
    if value is not None:
        if not isinstance(value, str):
            raise ValueError("intent value must be text")
        value = _sanitize_text_credentials(value).strip()
        if "truncated" in fact and not isinstance(fact["truncated"], bool):
            raise ValueError("truncated must be a boolean")
        fact["truncated"] = fact.get("truncated", False) or len(value) > 300
        fact["value"] = value[:300]
    source = fact.get("source")
    if source is not None:
        parsed = IntentSource.model_validate(source)
        if parsed.turn > len(turns) or parsed.role != turns[parsed.turn - 1][0]:
            raise ValueError("intent source does not match a dialog turn")
        fact["source"] = parsed
    return IntentFact.model_validate(fact).model_dump(mode="json")


def _safe_list(raw: Any, turns: list[tuple[str, str]]) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) - {"items", "status"}:
        raise ValueError("intent list must be an object")
    items = raw.get("items", [])
    if not isinstance(items, list) or len(items) > 12:
        raise ValueError("intent list exceeds its bound")
    return IntentFacts.model_validate(
        {
            "status": raw.get("status", "unknown"),
            "items": [_safe_fact(item, turns) for item in items],
        }
    ).model_dump(mode="json")


def _deterministic_payload(
    turns: list[tuple[str, str]], unavailable: bool
) -> dict[str, Any]:
    """Conservative fallback: recognize simple wording, otherwise say unknown."""
    result: dict[str, Any] = {"runtime_kind": "unknown"}
    users = [
        (i, role, text)
        for i, (role, text) in enumerate(turns, 1)
        if role in {"user", "legacy_prompt"}
    ]
    # Later user turns refine earlier ones; assistant wording is not user intent.
    for turn, role, text in users:
        source = {"role": role, "turn": turn}
        if re.search(
            r"\bcredential[- ]free\s+(?:router|graph|application|app|notebook)\b",
            text,
            re.IGNORECASE,
        ):
            result["runtime_credential_need"] = {
                "value": "not_required",
                "status": "explicit" if role == "user" else "assumed",
                "source": source,
            }
        if re.search(
            r"\b(?:assistant|agent|tool|system)\b.{0,100}\b(?:generat\w*|creat\w*|build\w*|author\w*)\b.{0,80}\bnotebooks?\b",
            text,
            re.IGNORECASE,
        ):
            result["runtime_kind"] = "notebook_authoring"
            result["artifact_kind"] = {
                "value": "notebook",
                "status": "assumed",
                "source": source,
            }
            result["application_objective"] = {
                "value": "Generate notebooks for user requests",
                "status": "assumed",
                "source": source,
            }
        else:
            match = re.search(
                r"\b(?:create|make|build|design)\s+(?:an?\s+|the\s+)?([^.!?\n]{1,180}?)\s+notebook\b",
                text,
                re.IGNORECASE,
            )
            if match:
                result["artifact_kind"] = {
                    "value": "notebook",
                    "status": "explicit" if role == "user" else "assumed",
                    "source": source,
                }
                description = _sanitize_text_credentials(match.group(1)).strip()
                result["runtime_kind"] = "application"
                result["application_objective"] = {
                    "value": f"Use the notebook for {description}"[:300],
                    "status": "assumed",
                    "source": source,
                }
    if unavailable:
        for field in _FACT_FIELDS:
            result.setdefault(field, {"status": "unavailable"})
        for field in _LIST_FIELDS:
            result.setdefault(field, {"status": "unavailable"})
    return result


def normalize_generation_intent(
    prompt: str,
    messages: Sequence[Mapping[str, Any] | str] | None = None,
    *,
    payload: Any = None,
    unavailable: bool = False,
    requested_architecture: str | None = None,
) -> GenerationIntent:
    """Validate independently; malformed/missing model intent uses a safe fallback."""
    turns = _turns(prompt, messages)
    extraction = "deterministic"
    if payload is not None:
        try:
            if not isinstance(payload, dict) or set(payload) - {
                *_FACT_FIELDS,
                *_LIST_FIELDS,
                "runtime_kind",
            }:
                raise ValueError("invalid intent payload")
            data: dict[str, Any] = {
                "runtime_kind": payload.get("runtime_kind", "unknown")
            }
            for field in _FACT_FIELDS:
                if field in payload:
                    data[field] = _safe_fact(payload[field], turns)
            for field in _LIST_FIELDS:
                if field in payload:
                    data[field] = _safe_list(payload[field], turns)
            # Validate before generating the identity.
            GenerationIntent.model_validate(
                {
                    **data,
                    "intent_id": "intent-v1-0000000000000000",
                    "extraction": "model",
                }
            )
            extraction = "model"
        except (ValueError, TypeError, ValidationError):
            data = _deterministic_payload(turns, True)
            extraction = "unavailable"
    else:
        data = _deterministic_payload(turns, unavailable)
        extraction = "unavailable" if unavailable else "deterministic"
    if requested_architecture:
        # This is an explicit request option, separate from any inferred strategy.
        data["requested_architecture"] = {
            "value": _sanitize_text_credentials(requested_architecture)[:300],
            "status": "explicit",
            "source": {"role": "request_option", "turn": 1},
        }
    draft = GenerationIntent.model_validate(
        {**data, "intent_id": "intent-v1-0000000000000000", "extraction": extraction}
    )
    return _identify(draft)


def _identify(intent: GenerationIntent) -> GenerationIntent:
    canonical = json.dumps(
        intent.model_dump(mode="json", exclude={"intent_id"}),
        sort_keys=True,
        separators=(",", ":"),
    )
    identity = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return intent.model_copy(update={"intent_id": f"intent-v1-{identity}"})


def project_generation_intent(
    intent: GenerationIntent | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Publish only categorical metadata/provenance, never extracted free text."""
    if intent is None:
        return None
    try:
        parsed = GenerationIntent.model_validate(intent)
    except (ValueError, TypeError, ValidationError):
        return None
    result: dict[str, Any] = {
        "schema_version": parsed.schema_version,
        "intent_id": parsed.intent_id,
        "extraction": parsed.extraction,
        "runtime_kind": parsed.runtime_kind,
    }
    for field in _FACT_FIELDS:
        fact = getattr(parsed, field)
        result[field] = {
            "status": fact.status,
            "source": fact.source.model_dump(mode="json") if fact.source else None,
            "truncated": fact.truncated,
        }
        if field == "artifact_kind" and fact.value in {"notebook"}:
            result[field]["kind"] = fact.value
        if field == "runtime_credential_need" and fact.value in {
            "required",
            "not_required",
        }:
            result[field]["need"] = fact.value
    for field in _LIST_FIELDS:
        facts = getattr(parsed, field)
        result[field] = {
            "status": facts.status,
            "count": len(facts.items),
            "sources": [
                item.source.model_dump(mode="json") if item.source else None
                for item in facts.items
            ],
            "truncated": any(item.truncated for item in facts.items),
        }
    return result


def with_requested_architecture(
    intent: GenerationIntent, architecture: str | None
) -> GenerationIntent:
    """Attach the explicit request option at intake without rewriting other facts."""
    if not architecture:
        return intent
    data = intent.model_dump(mode="json", exclude={"intent_id"})
    data["requested_architecture"] = {
        "value": _sanitize_text_credentials(architecture)[:300],
        "status": "explicit",
        "source": {"role": "request_option", "turn": 1},
    }
    return _identify(
        GenerationIntent.model_validate({**data, "intent_id": intent.intent_id})
    )


def project_context_pack(pack: Any) -> dict[str, Any]:
    """Project the intent nested in an existing context pack for an artifact."""
    data = (
        pack.model_dump(mode="json")
        if hasattr(pack, "model_dump")
        else dict(pack or {})
    )
    data["generation_intent"] = project_generation_intent(data.get("generation_intent"))
    return data
