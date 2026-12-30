"""Architecture Selector agent for choosing optimal LangGraph pattern."""

from __future__ import annotations


import asyncio
from dataclasses import dataclass, field
import hashlib
import logging
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from openai import LengthFinishReasonError
from pydantic import BaseModel, Field, ValidationError

from langgraph_system_generator.generator.agents._llm import build_chat_llm
from langgraph_system_generator.generator.intent import GenerationIntent, RuntimeKind
from langgraph_system_generator.generator.architecture_registry import (
    ArchitectureRegistry,
    get_default_architecture_registry,
)
from langgraph_system_generator.generator.runtime_objective import declared_runtime_kind
from langgraph_system_generator.generator.state import (
    ArchitectureAlternative,
    ArchitectureFeedback,
    ArchitecturePatternSelection,
    ArchitectureSelectionResult,
    ArchitectureType,
    Constraint,
    DocSnippet,
    DocsRetrievalFeedback,
)
from langgraph_system_generator.generator.utils import (
    OutputLimitError,
    extract_json_from_llm_response,
    get_message_text,
)
from langgraph_system_generator.rag.mcp_transport import _sanitize_text_credentials
from langgraph_system_generator.rag.retriever import DocsRetriever
from langgraph_system_generator.utils.error_handling import safe_exception_summary
from langgraph_system_generator.utils.config import ModelConfig, settings
from langgraph_system_generator.utils.generation_options import (
    SUPPORTED_AGENT_TYPES,
    normalize_agent_type,
)

logger = logging.getLogger(__name__)


class ArchitectureFeedbackPayload(BaseModel):
    """LLM-facing feedback schema excluding server-owned admission metadata."""

    confidence: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional confidence score for the selected architecture.",
    )
    alternatives: List[ArchitectureAlternative] = Field(
        default_factory=list,
        description="Alternative architectures considered during selection.",
    )
    tradeoffs: List[str] = Field(
        default_factory=list,
        description="Short tradeoffs associated with the selected architecture.",
    )
    fallback_used: bool = Field(
        default=False,
        description="Whether the selector fell back to a default architecture.",
    )
    fallback_reason: Optional[str] = Field(
        default=None,
        description="Reason fallback mode was used, when applicable.",
    )
    validation_errors: List[str] = Field(
        default_factory=list,
        description="Validation or normalization issues detected in selector output.",
    )
    docs_considered: List[str] = Field(
        default_factory=list,
        description="Documentation snippets or pattern docs considered during selection.",
    )


class ArchitectureSelectionPayload(BaseModel):
    """LLM-facing strict structured-output schema for architecture selection."""

    runtime_kind: RuntimeKind = "unknown"
    architecture_type: ArchitectureType = Field(
        description="Final selected architecture type."
    )
    patterns: ArchitecturePatternSelection = Field(
        description="Normalized selected pattern payload."
    )
    justification: str = Field(
        description="Human-readable explanation for why this architecture was chosen."
    )
    feedback: ArchitectureFeedbackPayload = Field(
        default_factory=ArchitectureFeedbackPayload,
        description="Advisory architecture-selection metadata.",
    )


@dataclass
class _QueryDocsResult:
    snippets: List[Any] = field(default_factory=list)
    attempted: List[str] = field(default_factory=list)
    statuses: Dict[str, str] = field(default_factory=dict)
    used: List[str] = field(default_factory=list)
    fallback_used: bool = False
    warnings: List[str] = field(default_factory=list)


class ArchitectureSelector:
    """Chooses optimal LangGraph pattern architecture."""

    def __init__(
        self,
        docs_retriever: Any | None = None,
        model: str | None = None,
        model_config: ModelConfig | None = None,
        architecture_registry: ArchitectureRegistry | None = None,
        docs_service: Any | None = None,
        docs_mode: str = "live",
    ):
        self.llm = build_chat_llm(
            model=model,
            model_config=model_config,
            chat_openai_class=ChatOpenAI,
        )
        self.docs_retriever = (
            docs_service if docs_service is not None else docs_retriever
        )
        self.docs_mode = docs_mode
        self.docs_retrieval_feedback_delta: DocsRetrievalFeedback | None = None
        self.architecture_registry = (
            architecture_registry.clone()
            if architecture_registry is not None
            else get_default_architecture_registry().clone()
        )

    async def select_architecture(
        self,
        constraints: List[Constraint],
        docs_context: List[DocSnippet],
        *,
        mode: str | None = None,
        generation_intent: GenerationIntent | None = None,
    ) -> ArchitectureSelectionResult:
        """Select router vs subagents vs hybrid vs autoagent pattern."""

        effective_mode = mode or self.docs_mode
        prompt_docs = await self._select_prompt_docs(docs_context, mode=effective_mode)
        docs_considered = [self._doc_label(doc) for doc in prompt_docs]

        constraints_text = "\n".join(
            [f"- [{c.type}] {c.value} (priority: {c.priority})" for c in constraints]
        )
        docs_text = "\n\n".join(
            [
                f"[{doc.get('heading') or 'Section'}]\n{str(doc.get('content', ''))[:500]}"
                for doc in prompt_docs
            ]
        )

        selection_prompt = SystemMessage(
            content=f"""You are an expert in LangGraph architectures.
Based on the requirements and official documentation, recommend the best pattern.

Registered architecture catalog:
{self.architecture_registry.render_selector_prompt_catalog()}

Consider:
- Complexity of task decomposition
- Need for specialized contexts vs shared state
- Parallel vs sequential execution needs
- State management complexity
- Scalability requirements
- The runtime task, inputs and outputs in the intake intent. Propose what the
  delivered notebook should do when run. Use notebook_authoring only when the
  workflow itself generates notebooks. Use unknown when the runtime is unclear.

Return a JSON object with this structure:
{{
  "architecture_type": "router" | "subagents" | "hybrid" | "autoagent" | "deepagents",
  "patterns": {{
    "primary": "same registered id as architecture_type",
    "secondary": ["registered supporting architecture ids"]
  }},
  "runtime_kind": "application" | "notebook_authoring" | "unknown",
  "justification": "detailed explanation of why this architecture was chosen",
  "feedback": {{
    "confidence": 0.0,
    "alternatives": [
      {{
        "architecture_type": "router",
        "score": 0.0,
        "rationale": "why this alternative ranked lower"
      }}
    ],
    "tradeoffs": ["short tradeoff statement"]
  }}
}}"""
        )

        user_message = HumanMessage(
            content=f"""Requirements:
{constraints_text}

Intake intent (advisory, distinguish deliverable from runtime):
{generation_intent.model_dump_json() if generation_intent else "not available"}

Documentation Context:
{docs_text}

Recommend the best architecture."""
        )

        messages = [selection_prompt, user_message]

        structured_llm = self._structured_output_llm()
        if structured_llm is not None:
            try:
                return await self._select_with_structured_output(
                    structured_llm,
                    messages,
                    docs_considered=docs_considered,
                )
            except (ValueError, KeyError, TypeError, ValidationError) as exc:
                reason = f"Architecture selection fallback used: {safe_exception_summary(exc)}"
                logger.warning(reason)
                return self._fallback_result(
                    reason,
                    docs_considered=docs_considered,
                    validation_errors=[safe_exception_summary(exc)],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Strict structured architecture selection was unavailable; "
                    "falling back to legacy JSON parsing: %s",
                    safe_exception_summary(exc),
                )

        response_received = False
        try:
            response = await self.llm.ainvoke(messages)
            response_received = True
            result = extract_json_from_llm_response(get_message_text(response))
            return self._normalize_selection_result(
                result, docs_considered=docs_considered
            )
        except (ValueError, KeyError, TypeError, ValidationError) as exc:
            if not response_received and not isinstance(exc, OutputLimitError):
                raise
            reason = (
                f"Architecture selection fallback used: {safe_exception_summary(exc)}"
            )
            logger.warning(reason)
            return self._fallback_result(
                reason,
                docs_considered=docs_considered,
                validation_errors=[safe_exception_summary(exc)],
            )

    def _structured_output_llm(self) -> Any | None:
        """Return a strict structured-output runnable when the model supports it."""

        structured_output = getattr(self.llm, "with_structured_output", None)
        if structured_output is None:
            return None
        try:
            return structured_output(
                ArchitectureSelectionPayload,
                method="json_schema",
                strict=True,
                include_raw=True,
            )
        except (NotImplementedError, TypeError, ValueError) as exc:
            logger.debug(
                "Strict structured architecture selection binding unavailable: %s",
                safe_exception_summary(exc),
            )
            return None

    async def _select_with_structured_output(
        self,
        structured_llm: Any,
        messages: list[SystemMessage | HumanMessage],
        *,
        docs_considered: List[str],
    ) -> ArchitectureSelectionResult:
        """Invoke strict structured output with one validation retry."""

        validation_errors: list[str] = []
        allowed_ids = ", ".join(
            sorted(self.architecture_registry.selectable_architecture_types())
        )
        for attempt in range(2):
            attempt_messages = list(messages)
            if attempt:
                attempt_messages.append(
                    HumanMessage(
                        content=(
                            "The previous architecture selection failed validation: "
                            f"{validation_errors[-1]}. Retry with only these registered "
                            f"architecture ids: {allowed_ids}."
                        )
                    )
                )
            try:
                result = await structured_llm.ainvoke(attempt_messages)
                payload = self._coerce_selection_payload(result)
                return self._normalize_selection_result(
                    payload,
                    docs_considered=docs_considered,
                )
            except LengthFinishReasonError:
                raise OutputLimitError(
                    "Model response was incomplete due to the output token limit."
                ) from None
            except OutputLimitError:
                raise
            except (ValueError, KeyError, TypeError, ValidationError) as exc:
                validation_errors.append(safe_exception_summary(exc))

        raise ValueError(
            "Strict structured architecture selection failed validation after retry: "
            + " | ".join(validation_errors)
        )

    def _coerce_selection_payload(self, result: Any) -> Any:
        """Convert structured-output responses into the normal selection payload."""

        if isinstance(result, dict) and "raw" in result:
            get_message_text(result["raw"])
            if result.get("parsing_error") is not None or result.get("parsed") is None:
                raise ValueError("Structured architecture response was invalid.")
            result = result["parsed"]
        if isinstance(result, ArchitectureSelectionResult):
            return result.model_dump()
        if hasattr(result, "model_dump"):
            return result.model_dump()
        if isinstance(result, dict):
            return result
        content = getattr(result, "content", None)
        if isinstance(content, str):
            return extract_json_from_llm_response(get_message_text(content))
        raise TypeError("Architecture selection response was not a structured payload.")

    def _normalize_doc(self, doc: Any) -> Dict[str, Any]:
        if isinstance(doc, DocSnippet):
            return doc.model_dump()
        if hasattr(doc, "model_dump"):
            try:
                return doc.model_dump()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed model_dump on doc snippet: %s", exc)
        if isinstance(doc, dict):
            return doc
        return {
            "content": str(doc),
            "source": "",
            "heading": None,
            "relevance_score": 0.0,
        }

    def _doc_key(self, doc: Dict[str, Any]) -> tuple[str, str, str]:
        """Return the dedupe key for selector prompt docs."""

        source = str(doc.get("source") or "").strip()
        heading = str(doc.get("heading") or "").strip()
        content_fallback = ""
        if not source or not heading:
            content = str(doc.get("content") or "").strip()
            if content:
                content_fallback = hashlib.sha1(
                    content.encode("utf-8", "ignore")
                ).hexdigest()[:12]
        return source, heading, content_fallback

    def _doc_score(self, doc: Dict[str, Any]) -> float:
        """Return a sortable relevance score for a prompt doc."""

        try:
            return float(
                doc.get("weighted_relevance_score", doc.get("relevance_score", 0.0))
            )
        except (TypeError, ValueError):
            return 0.0

    async def _select_prompt_docs(
        self,
        docs_context: List[DocSnippet],
        *,
        mode: str = "live",
    ) -> List[Dict[str, Any]]:
        """Collect, weight, dedupe, and cap selector prompt docs."""

        prompt_limit = max(1, int(settings.architecture_prompt_doc_limit))
        normalized_docs: list[Dict[str, Any]] = []
        if self.docs_retriever:
            query_overrides = settings.architecture_pattern_doc_queries
            weight_overrides = settings.architecture_pattern_doc_weights
            query_specs: list[tuple[str, float]] = []
            for (
                architecture_id
            ) in self.architecture_registry.supported_architecture_types():
                queries = self.architecture_registry.docs_queries_for(
                    architecture_id,
                    query_overrides=query_overrides,
                )
                weight = self.architecture_registry.docs_weight_for(
                    architecture_id,
                    weight_overrides=weight_overrides,
                )
                for query in queries:
                    query_specs.append((query, weight))

            if query_specs:

                async def _retrieve_query_docs(query: str) -> _QueryDocsResult:
                    q_attempted: List[str] = []
                    q_statuses: Dict[str, str] = {}
                    q_used: List[str] = []
                    q_warnings: List[str] = []
                    q_fallback_used = False
                    q_snippets: List[Any] = []

                    if hasattr(self.docs_retriever, "aretrieve"):
                        try:
                            res = await self.docs_retriever.aretrieve(
                                query, k=prompt_limit, mode=mode
                            )
                        except Exception as exc:  # noqa: BLE001
                            safe_exc = _sanitize_text_credentials(str(exc))
                            safe_query = _sanitize_text_credentials(str(query))
                            logger.warning(
                                "Docs retrieval failed in ArchitectureSelector for query '%s': %s",
                                safe_query,
                                safe_exc,
                            )
                            return _QueryDocsResult(
                                warnings=[f"Query retrieval error: {safe_exc}"]
                            )

                        feedback = getattr(res, "feedback", None)
                        target = feedback if feedback is not None else res
                        for s in getattr(target, "attempted_sources", []):
                            if s not in q_attempted:
                                q_attempted.append(s)
                        q_statuses.update(getattr(target, "source_statuses", {}))
                        if hasattr(target, "source_id"):
                            src_id = str(target.source_id)
                            if src_id not in q_attempted:
                                q_attempted.append(src_id)
                            if src_id not in q_statuses and hasattr(target, "status"):
                                stat = (
                                    target.status.value
                                    if hasattr(target.status, "value")
                                    else str(target.status)
                                )
                                q_statuses[src_id] = stat
                        for s in getattr(target, "used_sources", []):
                            if s not in q_used:
                                q_used.append(s)
                        if getattr(target, "fallback_used", False):
                            q_fallback_used = True
                        for w in getattr(target, "warnings", []):
                            safe_w = _sanitize_text_credentials(str(w))
                            if safe_w not in q_warnings and len(q_warnings) < 10:
                                q_warnings.append(safe_w)

                        if hasattr(res, "snippets"):
                            q_snippets = list(res.snippets)
                        elif isinstance(res, list):
                            q_snippets = list(res)

                    elif hasattr(self.docs_retriever, "retrieve"):
                        try:
                            res = await asyncio.to_thread(
                                self.docs_retriever.retrieve, query, prompt_limit
                            )
                        except Exception as exc:  # noqa: BLE001
                            safe_exc = _sanitize_text_credentials(str(exc))
                            safe_query = _sanitize_text_credentials(str(query))
                            logger.warning(
                                "Docs retrieval failed in ArchitectureSelector for query '%s': %s",
                                safe_query,
                                safe_exc,
                            )
                            return _QueryDocsResult(
                                warnings=[f"Query retrieval error: {safe_exc}"]
                            )

                        if hasattr(res, "snippets"):
                            q_snippets = list(res.snippets)
                        elif isinstance(res, list):
                            q_snippets = list(res)

                    return _QueryDocsResult(
                        snippets=q_snippets,
                        attempted=q_attempted,
                        statuses=q_statuses,
                        used=q_used,
                        fallback_used=q_fallback_used,
                        warnings=q_warnings,
                    )

                max_concurrency = max(
                    1,
                    min(
                        10,
                        int(getattr(settings, "architecture_docs_max_concurrency", 3)),
                    ),
                )
                semaphore = asyncio.Semaphore(max_concurrency)

                unique_queries: list[str] = list(
                    dict.fromkeys(q for q, _ in query_specs)
                )

                async def _throttled_retrieve_query(q: str) -> _QueryDocsResult:
                    async with semaphore:
                        return await _retrieve_query_docs(q)

                unique_results: List[_QueryDocsResult] = await asyncio.gather(
                    *[_throttled_retrieve_query(q) for q in unique_queries]
                )
                query_results_map: Dict[str, _QueryDocsResult] = dict(
                    zip(unique_queries, unique_results)
                )

                attempted_sources: List[str] = []
                statuses_by_source: Dict[str, List[str]] = {}
                aggregated_warnings: List[str] = []
                any_fallback_used = False

                for query, weight in query_specs:
                    q_res = query_results_map[query]
                    for doc in q_res.snippets or []:
                        normalized = dict(self._normalize_doc(doc))
                        raw_score = normalized.get("relevance_score")
                        try:
                            base_score = (
                                float(raw_score) if raw_score is not None else 1.0
                            )
                        except (TypeError, ValueError):
                            base_score = 0.0
                        normalized["weighted_relevance_score"] = base_score * weight
                        normalized_docs.append(normalized)

                for q_res in unique_results:
                    for s in q_res.attempted:
                        if s not in attempted_sources:
                            attempted_sources.append(s)

                    for s, stat in q_res.statuses.items():
                        statuses_by_source.setdefault(s, []).append(stat)
                        if s not in attempted_sources:
                            attempted_sources.append(s)

                    if q_res.fallback_used:
                        any_fallback_used = True

                    for w in q_res.warnings:
                        safe_w = _sanitize_text_credentials(str(w))
                        if (
                            safe_w not in aggregated_warnings
                            and len(aggregated_warnings) < 10
                        ):
                            aggregated_warnings.append(safe_w)

                # Deterministic status reduction rule:
                # success > failed > empty > unavailable > skipped
                reduced_statuses: Dict[str, str] = {}
                for s, stat_list in statuses_by_source.items():
                    if "success" in stat_list:
                        reduced_statuses[s] = "success"
                    elif "failed" in stat_list:
                        reduced_statuses[s] = "failed"
                    elif "empty" in stat_list:
                        reduced_statuses[s] = "empty"
                    elif "unavailable" in stat_list:
                        reduced_statuses[s] = "unavailable"
                    elif "skipped" in stat_list:
                        reduced_statuses[s] = "skipped"
                    elif stat_list:
                        reduced_statuses[s] = stat_list[0]

                if (
                    attempted_sources
                    or reduced_statuses
                    or aggregated_warnings
                    or any_fallback_used
                ):
                    self.docs_retrieval_feedback_delta = DocsRetrievalFeedback(
                        attempted_sources=attempted_sources,
                        source_statuses=reduced_statuses,
                        used_sources=[],
                        fallback_used=False,
                        warnings=aggregated_warnings,
                        stage_source_statuses={
                            "architecture_selection": reduced_statuses
                        },
                        consulted_sources=list(attempted_sources),
                    )

        if not normalized_docs:
            normalized_docs = [self._normalize_doc(doc) for doc in docs_context]

        deduped: dict[tuple[str, str, str], Dict[str, Any]] = {}
        for doc in normalized_docs:
            key = self._doc_key(doc)
            existing = deduped.get(key)
            if existing is None or self._doc_score(doc) > self._doc_score(existing):
                deduped[key] = doc

        ranked_docs = sorted(
            deduped.values(),
            key=lambda item: (self._doc_score(item), self._doc_label(item)),
            reverse=True,
        )
        return ranked_docs[:prompt_limit]

    def _doc_label(self, doc: Dict[str, Any]) -> str:
        heading = str(doc.get("heading") or "").strip()
        source = str(doc.get("source") or "").strip()
        if heading and source:
            return f"{source}#{heading}"
        if heading:
            return heading
        if source:
            return source
        content = str(doc.get("content", "")).strip()
        return content[:80] if content else "doc"

    def _normalize_architecture_type(self, value: Any) -> str:
        normalized = self.architecture_registry.resolve_architecture_id(
            value if isinstance(value, str) else None
        )
        selectable = set(self.architecture_registry.selectable_architecture_types())
        if normalized not in selectable:
            raise ValueError(
                f"Unsupported architecture_type '{value}'. "
                f"Expected one of: {', '.join(sorted(selectable))}."
            )
        return normalized

    def _normalize_patterns(
        self,
        architecture_type: str,
        raw_patterns: Any,
    ) -> tuple[ArchitecturePatternSelection, List[str]]:
        validation_errors: List[str] = []
        if raw_patterns in (None, ""):
            _, normalized_secondary = self.architecture_registry.normalize_patterns(
                architecture_type
            )
            return (
                ArchitecturePatternSelection(
                    primary=architecture_type,
                    secondary=normalized_secondary,
                ),
                validation_errors,
            )
        if not isinstance(raw_patterns, dict):
            raise ValueError(
                "Architecture selection returned malformed patterns payload."
            )

        primary = raw_patterns.get("primary")
        normalized_primary = self.architecture_registry.resolve_architecture_id(
            primary if isinstance(primary, str) else None
        )
        if normalized_primary is None:
            if isinstance(primary, str) and primary.strip():
                raise ValueError(
                    "Architecture selection returned malformed patterns payload: "
                    f"unsupported primary '{primary}'."
                )
            normalized_primary = architecture_type
        elif normalized_primary not in SUPPORTED_AGENT_TYPES:
            raise ValueError(
                "Architecture selection returned malformed patterns payload: "
                f"unsupported primary '{primary}'."
            )
        elif normalized_primary != architecture_type:
            validation_errors.append(
                "Returned primary pattern did not match architecture_type; normalized to the selected architecture."
            )
            normalized_primary = architecture_type

        secondary = raw_patterns.get("secondary", [])
        if secondary is None:
            secondary = []
        if not isinstance(secondary, list):
            raise ValueError(
                "Architecture selection returned malformed patterns payload."
            )

        _, normalized_secondary = self.architecture_registry.normalize_patterns(
            normalized_primary,
            secondary_patterns=secondary,
        )
        for item in secondary:
            normalized_item = self.architecture_registry.resolve_architecture_id(
                item if isinstance(item, str) else None
            )
            if normalized_item is None:
                raise ValueError(
                    f"Architecture selection returned malformed patterns payload: unsupported secondary '{item}'."
                )
            if normalized_item not in SUPPORTED_AGENT_TYPES:
                raise ValueError(
                    f"Architecture selection returned malformed patterns payload: unsupported secondary '{normalized_item}'."
                )
            if normalized_item is None:
                continue
            if normalized_item not in SUPPORTED_AGENT_TYPES:
                raise ValueError(
                    "Architecture selection returned malformed patterns payload: "
                    f"unsupported secondary '{item}'."
                )
        return (
            ArchitecturePatternSelection(
                primary=normalized_primary,
                secondary=normalized_secondary,
            ),
            validation_errors,
        )

    def _normalize_feedback(
        self,
        raw_feedback: Any,
        *,
        docs_considered: List[str],
        validation_errors: List[str],
    ) -> ArchitectureFeedback:
        if raw_feedback in (None, ""):
            return ArchitectureFeedback(
                validation_errors=list(validation_errors),
                docs_considered=docs_considered,
            )
        if not isinstance(raw_feedback, dict):
            return ArchitectureFeedback(
                validation_errors=[
                    *validation_errors,
                    "Architecture feedback payload was not an object and was ignored.",
                ],
                docs_considered=docs_considered,
            )

        feedback_validation_errors = list(validation_errors)
        alternatives_payload = raw_feedback.get("alternatives", [])
        if alternatives_payload in (None, ""):
            alternatives_payload = []
        if not isinstance(alternatives_payload, list):
            feedback_validation_errors.append(
                "Architecture feedback alternatives payload was not a list and was ignored."
            )
            alternatives_payload = []

        alternatives: List[ArchitectureAlternative] = []
        for alternative in alternatives_payload:
            if not isinstance(alternative, dict):
                feedback_validation_errors.append(
                    "Ignored non-object architecture alternative entry."
                )
                continue
            alt_type = normalize_agent_type(
                alternative.get("architecture_type")
                if isinstance(alternative.get("architecture_type"), str)
                else None
            )
            if alt_type not in SUPPORTED_AGENT_TYPES:
                feedback_validation_errors.append(
                    "Ignored architecture alternative with unsupported architecture_type."
                )
                continue
            try:
                alternatives.append(
                    ArchitectureAlternative(
                        architecture_type=alt_type,
                        score=alternative.get("score"),
                        rationale=alternative.get("rationale"),
                    )
                )
            except ValidationError as exc:
                feedback_validation_errors.append(
                    f"Ignored malformed architecture alternative: {exc.errors()[0]['msg']}."
                )

        tradeoffs_payload = raw_feedback.get("tradeoffs", [])
        if tradeoffs_payload in (None, ""):
            tradeoffs_payload = []
        if not isinstance(tradeoffs_payload, list):
            feedback_validation_errors.append(
                "Architecture feedback tradeoffs payload was not a list and was ignored."
            )
            tradeoffs_payload = []

        tradeoffs = [
            str(item).strip() for item in tradeoffs_payload if str(item).strip()
        ]
        try:
            return ArchitectureFeedback(
                confidence=raw_feedback.get("confidence"),
                alternatives=alternatives,
                tradeoffs=tradeoffs,
                validation_errors=feedback_validation_errors,
                docs_considered=docs_considered,
            )
        except ValidationError as exc:
            feedback_validation_errors.append(
                f"Architecture feedback validation failed: {exc.errors()[0]['msg']}."
            )
            return ArchitectureFeedback(
                alternatives=alternatives,
                tradeoffs=tradeoffs,
                validation_errors=feedback_validation_errors,
                docs_considered=docs_considered,
            )

    def _normalize_selection_result(
        self,
        payload: Any,
        *,
        docs_considered: List[str],
    ) -> ArchitectureSelectionResult:
        if not isinstance(payload, dict):
            raise ValueError("Architecture selection payload must be an object.")

        architecture_type = self._normalize_architecture_type(
            payload.get("architecture_type")
        )
        justification = str(payload.get("justification") or "").strip()
        if not justification:
            raise ValueError(
                "Architecture selection must include a non-empty justification."
            )

        patterns, validation_errors = self._normalize_patterns(
            architecture_type,
            payload.get("patterns"),
        )
        feedback = self._normalize_feedback(
            payload.get("feedback"),
            docs_considered=docs_considered,
            validation_errors=validation_errors,
        )

        return ArchitectureSelectionResult(
            architecture_type=architecture_type,
            patterns=patterns,
            justification=justification,
            runtime_kind=declared_runtime_kind(payload.get("runtime_kind")),
            feedback=feedback,
        )

    def _fallback_result(
        self,
        reason: str,
        *,
        docs_considered: List[str],
        validation_errors: List[str] | None = None,
    ) -> ArchitectureSelectionResult:
        return ArchitectureSelectionResult(
            architecture_type="router",
            patterns=ArchitecturePatternSelection(
                primary="router",
                secondary=self.architecture_registry.normalize_patterns("router")[1],
            ),
            justification=(
                "Default router pattern selected as a safe fallback because "
                "architecture selection could not be validated."
            ),
            feedback=ArchitectureFeedback(
                fallback_used=True,
                fallback_reason=reason,
                validation_errors=list(validation_errors or []),
                tradeoffs=[
                    "Router fallback favors reliability over architecture-specific optimization."
                ],
                docs_considered=docs_considered,
            ),
        )
