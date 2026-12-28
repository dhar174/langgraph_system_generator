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
        "user", "assistant", "system", "request_option", "request_summary", "unknown"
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


RuntimeKind = Literal["application", "notebook_authoring", "unknown"]


class GenerationIntent(BaseModel):
    """Versioned snapshot; only intake produces it, later stages read it."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["1.0"] = "1.0"
    intent_id: str = Field(pattern=r"^intent-v1-[0-9a-f]{16}$")
    extraction: Literal["model", "deterministic", "unavailable"]
    artifact_kind: IntentFact = Field(default_factory=IntentFact)
    runtime_kind: RuntimeKind = "unknown"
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
        objective = self.application_objective
        if self.runtime_kind != "unknown" and (
            objective.status not in {"explicit", "assumed"}
            or not objective.source
            or objective.source.role not in {"user", "request_summary"}
        ):
            raise ValueError(
                "runtime classification requires a known, attributable objective"
            )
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


def normalize_dialog_role(role: str) -> str:
    """Use the same role names for LangChain messages and transcript turns."""
    role = role.strip().lower() or "user"
    return {"human": "user", "ai": "assistant"}.get(role, role)


def _turns(
    prompt: str, messages: Sequence[Mapping[str, Any] | str] | None
) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for message in messages or []:
        if isinstance(message, str):
            role, text = "user", message
        elif isinstance(message, Mapping):
            role = normalize_dialog_role(
                str(message.get("role") or message.get("type") or "user")
            )
            text = str(message.get("content") or "")
        else:
            continue
        if text.strip():
            turns.append((role if role in _ALLOWED_ROLES else "unknown", text))
    if not turns:
        return [("request_summary" if messages else "user", prompt)]
    if prompt.strip() and not any(
        role == "user" and text.strip() == prompt.strip() for role, text in turns
    ):
        turns.append(("request_summary", prompt))
    return turns


def _unquoted(text: str) -> str:
    """Mask quoted examples without shifting offsets used for negation checks."""
    pattern = r"[\"“][^\"”\n]*[\"”]|`[^`\n]*`|(?<!\w)'[^'\n]*'(?!\w)"
    return re.sub(pattern, lambda match: " " * len(match.group(0)), text)


def _positive_match(pattern: str, text: str) -> re.Match[str] | None:
    text = _unquoted(text)
    for match in re.finditer(pattern, text, re.IGNORECASE):
        prefix = re.split(
            r"[.;!?\n]", text[max(0, match.start() - 90) : match.start()]
        )[-1]
        if not re.search(
            r"\b(?:no|not|never|without|avoid|exclude|rather than|instead of)\b[^,.;!?]{0,55}$",
            prefix,
            re.IGNORECASE,
        ):
            return match
    return None


def _credential_supported(value: str | None, text: str) -> bool:
    if value == "not_required":
        patterns = (
            r"\bcredential[- ]free\s+(?:router|graph|application|app|notebook)\b",
            r"\b(?:runtime|notebook|application|app|graph)\b[^.;!?]{0,60}\b(?:no|without)\s+(?:credentials?|api keys?)\b",
            r"\b(?:no|without)\s+(?:credentials?|api keys?)\b[^.;!?]{0,60}\b(?:at|for|in)\s+(?:the\s+)?(?:notebook\s+)?runtime\b",
        )
    elif value == "required":
        patterns = (
            r"\b(?:runtime|notebook|application|app|graph)\b[^.;!?]{0,45}\b(?:requires?|needs?)\s+(?:credentials?|api keys?)\b",
            r"\b(?:credentials?|api keys?)\s+(?:are\s+)?required\s+(?:at|for|in)\s+(?:the\s+)?(?:notebook\s+)?runtime\b",
        )
    else:
        return False
    for pattern in patterns:
        match = _positive_match(pattern, text)
        if match and not re.search(
            r"\b(?:not|never|doesn't|don't|isn't|can't)\b",
            match.group(0),
            re.IGNORECASE,
        ):
            return True
    return False


def _literal_supported(value: str | None, text: str) -> bool:
    normalized_value = " ".join((value or "").split())
    normalized_text = " ".join(_unquoted(text).split())
    return bool(
        normalized_value
        and _positive_match(re.escape(normalized_value), normalized_text)
    )


def _safe_fact(
    raw: Any, turns: list[tuple[str, str]], *, field: str | None = None
) -> dict[str, Any]:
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
    source_text = ""
    if source is not None:
        parsed = IntentSource.model_validate(source)
        if parsed.turn > len(turns) or parsed.role != turns[parsed.turn - 1][0]:
            raise ValueError("intent source does not match a dialog turn")
        fact["source"] = parsed
        source_text = turns[parsed.turn - 1][1]
    if field == "runtime_credential_need" and fact.get("status") in {
        "explicit",
        "assumed",
    }:
        if not _credential_supported(fact.get("value"), source_text):
            fact = {"status": "unknown"}
        elif fact.get("status") == "explicit" and (not source or parsed.role != "user"):
            fact["status"] = "assumed"
    elif fact.get("status") == "explicit" and (
        not source
        or parsed.role != "user"
        or not _literal_supported(fact.get("value"), source_text)
    ):
        fact["status"] = "assumed"
    return IntentFact.model_validate(fact).model_dump(mode="json")


def _safe_list(raw: Any, turns: list[tuple[str, str]]) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) - {"items", "status"}:
        raise ValueError("intent list must be an object")
    items = raw.get("items", [])
    if not isinstance(items, list) or len(items) > 12:
        raise ValueError("intent list exceeds its bound")
    facts = [_safe_fact(item, turns) for item in items]
    status = raw.get("status", "unknown")
    if status == "explicit" and any(item["status"] != "explicit" for item in facts):
        status = "assumed"
    return IntentFacts.model_validate({"status": status, "items": facts}).model_dump(
        mode="json"
    )


def _deterministic_payload(
    turns: list[tuple[str, str]], unavailable: bool
) -> dict[str, Any]:
    """Use the summary as a baseline, then apply recognized real-user refinements."""
    result: dict[str, Any] = {"runtime_kind": "unknown"}
    indexed = list(enumerate(turns, 1))
    relevant = [item for item in indexed if item[1][0] == "request_summary"]
    relevant += [item for item in indexed if item[1][0] == "user"]
    for turn, (role, text) in relevant:
        source = {"role": role, "turn": turn}
        if _credential_supported("not_required", text):
            result["runtime_credential_need"] = {
                "value": "not_required",
                "status": "explicit" if role == "user" else "assumed",
                "source": source,
            }
        elif _credential_supported("required", text):
            result["runtime_credential_need"] = {
                "value": "required",
                "status": "explicit" if role == "user" else "assumed",
                "source": source,
            }
        # A direct retraction by a later user supersedes a notebook summary,
        # even if the replacement deliverable is outside this narrow classifier.
        retracts_notebook = _positive_match(
            r"\b(?:no|without|not)\s+(?:an?\s+|the\s+)?(?:[a-z-]+\s+){0,3}notebooks?\b"
            r"|\b(?:do not|don't|never)\s+(?:create|make|build|use|provide)\s+(?:an?\s+|the\s+)?(?:[a-z-]+\s+){0,3}notebooks?\b",
            text,
        )
        if retracts_notebook:
            result["runtime_kind"] = "unknown"
            result["artifact_kind"] = {"status": "ambiguous", "source": source}
            result["application_objective"] = {"status": "ambiguous", "source": source}
        author = _positive_match(
            r"\b(?:assistant|agent|tool|system)\b.{0,100}\b(?:generat\w*|creat\w*|build\w*|author\w*)\b.{0,80}\bnotebooks?\b",
            text,
        )
        application = _positive_match(
            r"\b(?:create|make|build|design)\s+(?:an?\s+|the\s+)?([^.!?\n]{1,180}?)\s+notebook\b",
            text,
        )
        if author and re.search(
            r"\b(?:not|never|without|cannot|can't|doesn't|don't|won't)\b"
            r"[^.;!?]{0,50}\b(?:generat\w*|creat\w*|build\w*|author\w*)\b",
            author.group(0),
            re.IGNORECASE,
        ):
            # The action itself was denied, even though the match started earlier.
            if (
                application
                and application.start() <= author.start() < application.end()
            ):
                application = None
            author = None
            if result.get("runtime_kind") == "notebook_authoring":
                result["runtime_kind"] = "unknown"
                result["application_objective"] = {
                    "status": "ambiguous",
                    "source": source,
                }
        if (
            author
            and application
            and application.start() <= author.start() < application.end()
        ):
            application = None
        if author and application:
            result["runtime_kind"] = "unknown"
            result["application_objective"] = {"status": "ambiguous", "source": source}
        elif author:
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
        elif application:
            description = _sanitize_text_credentials(application.group(1)).strip()
            if not re.search(r"\w", description):
                if "application_objective" in result:
                    result["runtime_kind"] = "unknown"
                    result["application_objective"] = {
                        "status": "ambiguous",
                        "source": source,
                    }
                continue
            result["artifact_kind"] = {
                "value": "notebook",
                "status": "explicit" if role == "user" else "assumed",
                "source": source,
            }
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


def _merge_model_intent(
    data: dict[str, Any], turns: list[tuple[str, str]]
) -> dict[str, Any]:
    """Keep attributable model facts while applying recognized user refinements."""
    fallback = _deterministic_payload(turns, False)
    for field in (*_FACT_FIELDS, *_LIST_FIELDS):
        current = data.get(field)
        candidate = fallback.get(field)
        if candidate and (
            not current or current.get("status") in {"unknown", "unavailable"}
        ):
            data[field] = candidate
    # Only a later, explicit user reversal supersedes an already-grounded model
    # credential fact. A request summary never outranks a real user turn.
    current_credential = data.get("runtime_credential_need") or {}
    candidate_credential = fallback.get("runtime_credential_need") or {}
    current_source = current_credential.get("source") or {}
    candidate_source = candidate_credential.get("source") or {}
    if (
        candidate_credential.get("status") == "explicit"
        and candidate_source.get("role") == "user"
        and candidate_credential.get("value") != current_credential.get("value")
        and (
            current_source.get("role") != "user"
            or candidate_source.get("turn", 0) > current_source.get("turn", 0)
        )
    ):
        data["runtime_credential_need"] = candidate_credential
    objective = data.get("application_objective") or {}
    source = objective.get("source") or {}
    fallback_objective = fallback.get("application_objective") or {}
    fallback_source = fallback_objective.get("source") or {}
    if objective.get("status") == "ambiguous":
        data["runtime_kind"] = "unknown"
        return data
    kind = data.get("runtime_kind", "unknown")
    source_turn = source.get("turn", 0)
    source_role = source.get("role")
    grounded = (
        source_role in {"user", "request_summary"}
        and 0 < source_turn <= len(turns)
        and objective.get("status") in {"explicit", "assumed"}
        and _literal_supported(objective.get("value"), turns[source_turn - 1][1])
    )
    newer_user = fallback_source.get("role") == "user" and (
        source_role != "user" or fallback_source.get("turn", 0) >= source_turn
    )
    generic_user = (
        fallback_source.get("role") == "request_summary"
        and source_role == "user"
        and not _deterministic_payload(
            [("user", turns[source_turn - 1][1])], False
        ).get("application_objective")
    )
    if fallback_objective and (
        not grounded
        or newer_user
        and kind != fallback.get("runtime_kind", "unknown")
        or generic_user
    ):
        data["application_objective"] = fallback_objective
        data["runtime_kind"] = fallback.get("runtime_kind", "unknown")
    elif not grounded:
        data["runtime_kind"] = "unknown"
    elif (
        kind == "unknown"
        and fallback.get("runtime_kind")
        and objective.get("status") != "ambiguous"
    ):
        data["runtime_kind"] = fallback["runtime_kind"]
    return data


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
                    data[field] = _safe_fact(payload[field], turns, field=field)
            for field in _LIST_FIELDS:
                if field in payload:
                    data[field] = _safe_list(payload[field], turns)
            data = _merge_model_intent(data, turns)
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
