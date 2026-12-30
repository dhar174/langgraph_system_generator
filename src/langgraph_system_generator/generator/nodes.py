"""Generator graph nodes implementing the workflow pipeline."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List

import nbformat

from langgraph_system_generator.generator.agents import (
    ArchitectureSelector,
    GraphDesigner,
    NotebookComposer,
    RequirementsAnalyst,
    ToolchainEngineer,
)
from langgraph_system_generator.generator.architecture_registry import (
    get_default_architecture_registry,
)
from langgraph_system_generator.generator.runtime_objective import check_runtime_objective
from langgraph_system_generator.generator.intent import (
    normalize_generation_intent, project_context_pack, project_generation_intent,
    with_requested_architecture,
)
from langgraph_system_generator.generator.notebook_composer_registry import (
    compose_operation_router,
)
from langgraph_system_generator.generator.operation_router import (
    design_operation_router,
    is_operation_router,
    requests_operation_router,
)
from langgraph_system_generator.generator.stage_context import (
    collect_handoffs,
    prepare_stage_context,
    stage_receipts,
)
from langgraph_system_generator.generator.state import (
    ArchitectureFeedback,
    build_constraint_type_registry,
    CellSpec,
    Constraint,
    DocSnippet,
    DocsRetrievalFeedback,
    GeneratorState,
    GenerationContextPack,
    GraphDesignFeedback,
    GraphExportBundle,
    MAX_QA_HISTORY,
    NotebookCompositionFeedback,
    NotebookDependencyPlan,
    NotebookPlan,
    QAReport,
    QARepairFeedback,
    RequirementsFeedback,
    ToolPlanningFeedback,
)
from langgraph_system_generator.notebook.composer import (
    NotebookComposer as NotebookFileComposer,
)
from langgraph_system_generator.notebook.runtime import (
    inspect_notebook_runtime_support,
    run_notebook_smoke_test,
)
from langgraph_system_generator.qa import NotebookRepairAgent, NotebookValidator
from langgraph_system_generator.qa.outcomes import (
    candidate_id,
    derive_generation_outcome,
    notebook_candidate_id,
)
from langgraph_system_generator.qa.summary import (
    build_qa_summary,
    build_tool_contract_summary,
    serialize_qa_report,
)
from langgraph_system_generator.qa.specialist_review import (
    review_candidate,
    semantic_reports,
    skipped_review_feedback,
    snapshot_review_policy,
)
from langgraph_system_generator.qa.stage_handoffs import evaluate_stage_handoffs
from langgraph_system_generator.rag.embeddings import VectorStoreManager
from langgraph_system_generator.rag.mcp_transport import _sanitize_text_credentials
from langgraph_system_generator.rag.orchestrator import (
    get_default_docs_retrieval_service,
)
from langgraph_system_generator.rag.retriever import DocsRetriever
from langgraph_system_generator.utils.generation_options import (
    SUPPORTED_AGENT_TYPES,
    normalize_agent_type,
    resolve_architecture_type,
)
from langgraph_system_generator.utils.config import settings

logger = logging.getLogger(__name__)

RUNTIME_UNAVAILABLE_PREFIX = "runtime validation unavailable"
TRUSTED_SMOKE_TEST_SCOPE = "trusted_smoke_test"
ARCHITECTURE_REGISTRY = get_default_architecture_registry()
_DOCS_RETRIEVER_CACHE: Dict[str, DocsRetriever] = {}
_DOCS_RETRIEVER_CACHE_LOCK = Lock()


def _resolve_model_config(state: GeneratorState):
    """Build a per-request model config for live agent construction."""
    generation_config = state.get("generation_config")
    if generation_config is None:
        return None
    return generation_config.to_model_config(settings.default_model)


def _requested_architecture_type(state: GeneratorState) -> str | None:
    """Return an explicit architecture override when provided."""
    generation_config = state.get("generation_config")
    if generation_config is None:
        return None

    requested = normalize_agent_type(generation_config.agent_type)
    if requested in SUPPORTED_AGENT_TYPES:
        return requested
    return None


def _runtime_qa_suggestions(message: str) -> List[str]:
    """Return remediation guidance tailored to the runtime QA failure message."""

    normalized = message.lower()
    if "kernel" in normalized and (
        "not registered" in normalized
        or "no launch command" in normalized
        or "missing executable" in normalized
    ):
        return [
            "Install a healthy python3 Jupyter kernel before running runtime QA.",
            "Refresh the kernel spec with: python -m ipykernel install --user --name python3",
        ]

    if (
        "missing jupyter_client" in normalized
        or "missing notebook execution dependency" in normalized
    ):
        return [
            "Install notebook runtime dependencies such as jupyter_client and nbclient.",
            'Reinstall the project extras with: pip install -e ".[full]"',
        ]

    return [
        "Review the runtime QA error details and rerun notebook execution after fixing the reported issue.",
        "If the environment is managed externally, verify the selected python3 kernel can execute notebooks successfully.",
    ]


def _generation_mode(state: GeneratorState) -> str:
    """Return the current generation mode with a safe live default."""

    raw_mode = state.get("generation_mode")
    normalized_mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    return "stub" if normalized_mode == "stub" else "live"


def _qa_history_from_state(state: GeneratorState) -> List[QAReport]:
    """Return accumulated QA history, falling back to legacy qa_reports state."""

    if "qa_history" in state and state.get("qa_history") is not None:
        return list(state.get("qa_history") or [])
    return list(state.get("qa_reports") or [])


def _qa_history_key(report: QAReport) -> tuple[Any, ...]:
    """Return a stable key for QA history de-duplication."""

    finding_id = report.evidence.get("finding_id") if report.stage == "semantic" else None
    return (
        report.rule_id,
        report.check_name,
        report.stage,
        report.attempt,
        report.severity,
        report.passed,
        report.message,
        finding_id if isinstance(finding_id, str) else None,
    )


def bounded_qa_history(
    existing: List[QAReport],
    new_reports: List[QAReport],
    *,
    limit: int = MAX_QA_HISTORY,
) -> List[QAReport]:
    """Merge QA history while preserving current-attempt blocking failures."""

    combined = [*(existing or []), *(new_reports or [])]
    if limit <= 0 or not combined:
        return []

    latest_by_key: dict[tuple[Any, ...], tuple[int, QAReport]] = {}
    for index, report in enumerate(combined):
        latest_by_key[_qa_history_key(report)] = (index, report)

    deduped = [
        entry[1] for entry in sorted(latest_by_key.values(), key=lambda item: item[0])
    ]
    if len(deduped) <= limit:
        return deduped

    attempts = [report.attempt for report in deduped if isinstance(report.attempt, int)]
    current_attempt = max(attempts) if attempts else None
    pinned_keys: set[str] = set()
    if current_attempt is not None:
        pinned_keys = {
            _qa_history_key(report)
            for report in deduped
            if report.attempt == current_attempt
            and not report.passed
            and report.severity == "error"
        }

    latest_slice = deduped[-limit:]
    selected_keys = {_qa_history_key(report) for report in latest_slice}
    missing_pinned = [key for key in pinned_keys if key not in selected_keys]
    if not missing_pinned:
        return latest_slice

    missing_pinned_set = set(missing_pinned)
    pinned_reports = [
        report for report in deduped if _qa_history_key(report) in missing_pinned_set
    ][-limit:]
    available_slots = max(limit - len(pinned_reports), 0)
    filler = [
        report
        for report in reversed(deduped)
        if _qa_history_key(report) not in missing_pinned_set
    ][:available_slots]
    selected = [*pinned_reports, *reversed(filler)]
    return sorted(
        selected,
        key=lambda report: latest_by_key[_qa_history_key(report)][0],
    )


def _docs_retriever_cache_key(vector_store_path: str | Path | None = None) -> str:
    """Normalize the vector-store path used for retriever cache identity."""

    configured_path = vector_store_path or settings.vector_store_path
    return str(Path(configured_path).expanduser().resolve())


def get_cached_docs_retriever(
    vector_store_path: str | Path | None = None,
) -> DocsRetriever:
    """Return a process-local docs retriever for the configured vector store."""

    cache_key = _docs_retriever_cache_key(vector_store_path)
    with _DOCS_RETRIEVER_CACHE_LOCK:
        retriever = _DOCS_RETRIEVER_CACHE.get(cache_key)
        if retriever is None:
            vector_store_manager = VectorStoreManager(cache_key)
            retriever = DocsRetriever(vector_store_manager)
            _DOCS_RETRIEVER_CACHE[cache_key] = retriever
        return retriever


def _reset_docs_retriever_cache_for_tests() -> None:
    """Clear all process-local docs retriever cache entries for test isolation."""

    with _DOCS_RETRIEVER_CACHE_LOCK:
        _DOCS_RETRIEVER_CACHE.clear()


def _drop_docs_retriever_cache_entry(
    vector_store_path: str | Path | None = None,
) -> None:
    """Remove one docs retriever cache entry after a path-scoped failure."""

    cache_key = _docs_retriever_cache_key(vector_store_path)
    with _DOCS_RETRIEVER_CACHE_LOCK:
        _DOCS_RETRIEVER_CACHE.pop(cache_key, None)


def _retrieve_docs_for_prompt(prompt: str) -> List[Dict[str, Any]]:
    """Retrieve docs for a prompt using the shared cached retriever."""
    try:
        retriever = get_cached_docs_retriever()
        return retriever.retrieve(prompt, k=10)
    except Exception:
        _drop_docs_retriever_cache_entry()
        raise


def _qa_repair_feedback_from_state(state: GeneratorState) -> QARepairFeedback:
    """Return structured QA/repair feedback from state or a safe default."""

    feedback = state.get("qa_repair_feedback")
    if isinstance(feedback, QARepairFeedback):
        return feedback
    if isinstance(feedback, dict):
        return QARepairFeedback.model_validate(feedback)
    if hasattr(feedback, "model_dump"):
        return QARepairFeedback.model_validate(feedback.model_dump())
    return QARepairFeedback()


def _stamp_report(
    report: QAReport,
    *,
    stage: str,
    attempt: int,
    evidence: Dict[str, Any] | None = None,
) -> QAReport:
    """Attach structured QA metadata while preserving any existing evidence."""

    merged_evidence = report.evidence.copy()
    if evidence:
        merged_evidence.update(evidence)

    return report.model_copy(
        update={
            "stage": report.stage or stage,
            "attempt": attempt if report.attempt is None else report.attempt,
            "evidence": merged_evidence,
        }
    )


def _stamp_reports(
    reports: List[QAReport],
    *,
    stage: str,
    attempt: int,
    candidate_sha256: str | None = None,
) -> List[QAReport]:
    """Attach stage/attempt metadata to a batch of reports."""

    return [
        _stamp_report(
            report,
            stage=stage,
            attempt=attempt,
            evidence={"candidate_id": candidate_sha256} if candidate_sha256 else None,
        )
        for report in reports
    ]


def _qa_repair_feedback_from_reports(
    reports: List[QAReport],
    *,
    repair_attempts: int,
    existing_feedback: QARepairFeedback | None = None,
    rollback_used: bool = False,
    extra_warnings: List[str] | None = None,
    extra_next_steps: List[str] | None = None,
) -> QARepairFeedback:
    """Build compact QA/repair feedback from the current report set."""

    unresolved_failures: List[str] = []
    next_steps: List[str] = []
    warnings: List[str] = []

    for report in reports:
        if report.passed:
            continue

        descriptor = f"{report.check_name}: {report.message}"
        if report.severity == "error":
            if descriptor not in unresolved_failures:
                unresolved_failures.append(descriptor)

        for suggestion in report.suggestions:
            suggestion_text = str(suggestion or "").strip()
            if suggestion_text and suggestion_text not in next_steps:
                next_steps.append(suggestion_text)

    qa_summary = build_qa_summary(reports)
    counts = qa_summary["counts"]
    if unresolved_failures:
        warnings.append("Blocking QA issues remain after validation or repair.")
    if counts["non_blocking"] or counts["informational"]:
        warnings.append(
            "Non-blocking QA advisories were recorded; see generation_outcome for qualification."
        )
    if rollback_used:
        warnings.append("A repair rollback preserved the previous notebook snapshot.")
    for warning in extra_warnings or []:
        warning_text = str(warning or "").strip()
        if not unresolved_failures and warning_text.startswith(
            "No safe deterministic repair matched"
        ):
            continue
        if warning_text and warning_text not in warnings:
            warnings.append(warning_text)
    for step in extra_next_steps or []:
        step_text = str(step or "").strip()
        if step_text and step_text not in next_steps:
            next_steps.append(step_text)

    prior = existing_feedback or QARepairFeedback()
    return QARepairFeedback(
        repair_attempts=repair_attempts,
        rollback_used=prior.rollback_used or rollback_used,
        unrepaired_failures=unresolved_failures,
        next_steps=next_steps,
        warnings=warnings,
    )


def _qa_repair_summary_markdown(
    feedback: QARepairFeedback,
    *,
    status: str,
) -> str:
    """Render a notebook-visible QA and repair summary."""

    if status == "applied":
        status_line = "Applied a non-regressive deterministic repair."
    elif status == "rolled_back":
        status_line = "Rolled back the repair candidate to preserve the last safe notebook snapshot."
    elif status == "skipped":
        status_line = "Skipped repair because no safe deterministic fix matched the current QA failures."
    else:
        status_line = "No repair was needed for the current notebook snapshot."

    lines = [
        "## QA and Repair Summary",
        "",
        f"Status: {status_line}",
        f"Repair attempts so far: {feedback.repair_attempts}",
        f"Rollback used: {'Yes' if feedback.rollback_used else 'No'}",
    ]

    if feedback.unrepaired_failures:
        lines.extend(
            [
                "",
                "Blocking unresolved failures:",
                *[f"- {failure}" for failure in feedback.unrepaired_failures],
            ]
        )
    else:
        lines.extend(["", "Blocking unresolved failures: none."])

    if feedback.next_steps:
        lines.extend(
            [
                "",
                "Next steps:",
                *[f"- {step}" for step in feedback.next_steps],
            ]
        )
    elif status == "applied":
        lines.extend(["", "Next steps: no manual follow-up is currently required."])

    return "\n".join(lines)


def _upsert_qa_repair_summary_cell(
    cells: List[CellSpec],
    feedback: QARepairFeedback,
    *,
    status: str,
) -> List[CellSpec]:
    """Replace any existing QA repair summary cell with the latest summary."""

    retained_cells = [
        cell
        for cell in cells
        if cell.section != "qa_repair_summary"
        and cell.metadata.get("kind") != "qa_repair_summary"
        and cell.metadata.get("section") != "qa_repair_summary"
    ]
    retained_cells.append(
        CellSpec(
            cell_type="markdown",
            content=_qa_repair_summary_markdown(feedback, status=status),
            metadata={"section": "qa_repair_summary", "kind": "qa_repair_summary"},
            section="qa_repair_summary",
        )
    )
    return retained_cells


async def intake_node(state: GeneratorState) -> Dict[str, Any]:
    """Initial intake and constraint extraction.

    Args:
        state: Current generator state

    Returns:
        Updated state with extracted constraints
    """
    requirements_messages = state.get("requirements_messages") or []
    existing_constraints = state.get("constraints") or []
    prompt = state["user_prompt"]
    if requests_operation_router(
        prompt,
        _requested_architecture_type(state),
        requirements_messages=requirements_messages,
        constraints=existing_constraints,
    ):
        # The supported request already specifies the entire recipe. Preserve
        # it verbatim so graph qualification can verify the resolved contract.
        return {
            "generation_intent": normalize_generation_intent(prompt, requirements_messages, requested_architecture=_requested_architecture_type(state)),
            "constraints": [Constraint(type="goal", value=prompt, priority=5)],
            "requirements_feedback": RequirementsFeedback(
                available_constraint_types=build_constraint_type_registry(
                    settings.requirements_constraint_types
                ),
                dialog_turn_count=max(1, len(requirements_messages)),
            ),
        }
    analyst = RequirementsAnalyst(model_config=_resolve_model_config(state))
    if requirements_messages:
        dialog_options = {}
        if prompt.strip() and not any(
            isinstance(turn, dict)
            and str(turn.get("role") or turn.get("type") or "user").lower() == "user"
            and str(turn.get("content") or "").strip() == prompt.strip()
            for turn in requirements_messages
        ):
            dialog_options["prompt_summary"] = prompt
        analysis = await analyst.analyze_dialog(
            requirements_messages,
            existing_constraints=existing_constraints,
            **dialog_options,
        )
    else:
        analysis = await analyst.analyze(prompt)

    intent = getattr(analysis, "generation_intent", None) or normalize_generation_intent(
        prompt, requirements_messages, unavailable=True
    )
    intent = with_requested_architecture(intent, _requested_architecture_type(state))
    return {
        "constraints": analysis.constraints,
        "requirements_feedback": analysis.feedback,
        "generation_intent": intent,
    }


async def rag_retrieval_node(state: GeneratorState) -> Dict[str, Any]:
    """Retrieve relevant documentation adhering to configured docs-source precedence.

    Args:
        state: Current generator state

    Returns:
        Updated state with retrieved documentation and docs retrieval feedback
    """
    mode = _generation_mode(state)
    service = get_default_docs_retrieval_service()
    try:
        retrieval_result = await service.aretrieve(
            state["user_prompt"],
            k=settings.docs_max_total_snippets,
            mode=mode,
        )
        feedback = DocsRetrievalFeedback(
            attempted_sources=retrieval_result.attempted_sources,
            source_statuses=retrieval_result.source_statuses,
            used_sources=retrieval_result.used_sources,
            fallback_used=retrieval_result.fallback_used,
            warnings=retrieval_result.warnings,
            stage_source_statuses={"rag": dict(retrieval_result.source_statuses)},
            consulted_sources=list(retrieval_result.attempted_sources),
        )
        return {
            "docs_context": retrieval_result.snippets,
            "docs_retrieval_feedback": feedback,
        }
    except Exception as e:
        safe_error = _sanitize_text_credentials(str(e))
        logger.warning("RAG retrieval failed: %s", safe_error)
        feedback = DocsRetrievalFeedback(
            attempted_sources=[],
            source_statuses={"error": safe_error},
            used_sources=[],
            fallback_used=False,
            warnings=[f"RAG retrieval failed: {safe_error}"],
            stage_source_statuses={"rag": {"error": safe_error}},
            consulted_sources=[],
        )
        return {
            "docs_context": [],
            "docs_retrieval_feedback": feedback,
        }


def _build_generation_context_pack(state: GeneratorState) -> GenerationContextPack:
    """Build a compact docs/repo/request context pack for downstream stages."""

    constraints = list(state.get("constraints") or [])
    docs_context = list(state.get("docs_context") or [])
    generation_config = state.get("generation_config")
    supported_architectures = ARCHITECTURE_REGISTRY.supported_architecture_types()
    docs_snippets: List[Dict[str, Any]] = []

    try:
        service_providers = [
            p.source_id
            for p in get_default_docs_retrieval_service().registry.list_providers()
        ]
    except Exception:
        service_providers = []

    base_precedence = [
        "langchain-docs-local",
        "context7",
        "cached_repo_docs",
        "rag_index",
    ]
    source_precedence = list(dict.fromkeys(service_providers + base_precedence))
    source_counts: Dict[str, int] = {source: 0 for source in source_precedence}

    def _source_kind(payload: Dict[str, Any]) -> str:
        explicit_kind = str(payload.get("source_kind") or "").strip()
        if explicit_kind:
            return explicit_kind
        source_metadata = payload.get("source_metadata")
        if isinstance(source_metadata, dict):
            metadata_kind = str(source_metadata.get("source_kind") or "").strip()
            if metadata_kind:
                return metadata_kind
        normalized = str(payload.get("source") or "").lower()
        if normalized.startswith(("context7:", "context7/")):
            return "context7"
        if normalized.startswith(
            (
                "langchain-docs-local:",
                "langchain-docs-mcp:",
                "docs-langchain:",
            )
        ):
            return "langchain-docs-local"
        if normalized.startswith(("cached_repo_docs:", "cache:", "cached:")):
            return "cached_repo_docs"
        return "rag_index"

    for snippet in docs_context[:6]:
        payload = (
            snippet.model_dump()
            if hasattr(snippet, "model_dump")
            else (
                dict(snippet)
                if isinstance(snippet, dict)
                else {
                    "content": str(getattr(snippet, "content", "")),
                    "source": str(getattr(snippet, "source", "")),
                    "relevance_score": getattr(snippet, "relevance_score", 0.0),
                    "heading": getattr(snippet, "heading", None),
                }
            )
        )
        content = str(payload.get("content", ""))
        source_kind = _source_kind(payload)
        if source_kind not in source_precedence:
            source_precedence.append(source_kind)
        source_counts[source_kind] = source_counts.get(source_kind, 0) + 1
        docs_snippets.append(
            {
                "source": payload.get("source"),
                "source_kind": source_kind,
                "source_precedence_rank": (
                    source_precedence.index(source_kind)
                    if source_kind in source_precedence
                    else len(source_precedence)
                ),
                "heading": payload.get("heading"),
                "relevance_score": payload.get("relevance_score", 0.0),
                "excerpt": content[:600],
            }
        )

    request_payload: Dict[str, Any] = {
        "prompt_excerpt": str(state.get("user_prompt", ""))[:500],
        "generation_mode": _generation_mode(state),
        "constraints": [
            constraint.model_dump() if hasattr(constraint, "model_dump") else constraint
            for constraint in constraints[:10]
        ],
    }
    if generation_config is not None and hasattr(generation_config, "model_dump"):
        request_payload["generation_config"] = generation_config.model_dump()

    return GenerationContextPack(
        generation_intent=state.get("generation_intent"),
        request=request_payload,
        architecture_registry={
            "supported_architecture_types": supported_architectures,
            "default_architecture": "router",
            "experimental_architectures": ["deepagents"],
            **(
                {"selected_architecture": state.get("architecture_type")}
                if state.get("architecture_type")
                else {}
            ),
            **(
                {"selected_patterns": state.get("selected_patterns")}
                if state.get("selected_patterns")
                else {}
            ),
        },
        notebook_contract={
            "canonical_sections": NotebookFileComposer.CANONICAL_SECTION_ORDER,
            "compiled_graph_variable": "graph",
            "legacy_compiled_graph_fallback": "app",
            "required_invocation_config": {
                "configurable.thread_id": "required",
                "recursion_limit": "required_top_level_key",
            },
            "final_notebook_qa_rules": [
                "canonical_section_order",
                "langgraph_topology",
                "state_reducer_semantics",
                "tool_reachability",
                "chatbot_notebook_contract",
                "invocation_config",
            ],
        },
        qa_gates=[
            "json_structure",
            "python_syntax",
            "graph_structure",
            "langgraph_topology",
            "state_reducer_semantics",
            "tool_reachability",
            "chatbot_notebook_contract",
            "invocation_config",
            "runtime_smoke_test",
        ],
        docs_snippets=docs_snippets,
        source_summary={
            "source_precedence": source_precedence,
            "attempted_sources": (
                list(
                    getattr(
                        state.get("docs_retrieval_feedback"), "attempted_sources", []
                    )
                )
                if hasattr(state.get("docs_retrieval_feedback"), "attempted_sources")
                else (
                    list(
                        state.get("docs_retrieval_feedback", {}).get(
                            "attempted_sources", []
                        )
                    )
                    if isinstance(state.get("docs_retrieval_feedback"), dict)
                    else []
                )
            ),
            "source_statuses": (
                dict(
                    getattr(state.get("docs_retrieval_feedback"), "source_statuses", {})
                )
                if hasattr(state.get("docs_retrieval_feedback"), "source_statuses")
                else (
                    dict(
                        state.get("docs_retrieval_feedback", {}).get(
                            "source_statuses", {}
                        )
                    )
                    if isinstance(state.get("docs_retrieval_feedback"), dict)
                    else {}
                )
            ),
            "used_sources": (
                list(getattr(state.get("docs_retrieval_feedback"), "used_sources", []))
                if hasattr(state.get("docs_retrieval_feedback"), "used_sources")
                else (
                    list(
                        state.get("docs_retrieval_feedback", {}).get("used_sources", [])
                    )
                    if isinstance(state.get("docs_retrieval_feedback"), dict)
                    else []
                )
            ),
            "docs_snippet_count": len(docs_snippets),
            "source_counts": {
                key: value for key, value in source_counts.items() if value
            },
            "docs_live_required": False,
            "fallback_used": (
                getattr(state.get("docs_retrieval_feedback"), "fallback_used", False)
                if hasattr(state.get("docs_retrieval_feedback"), "fallback_used")
                else (
                    bool(
                        state.get("docs_retrieval_feedback", {}).get(
                            "fallback_used", False
                        )
                    )
                    if isinstance(state.get("docs_retrieval_feedback"), dict)
                    else False
                )
            ),
            "stage_source_statuses": (
                dict(
                    getattr(
                        state.get("docs_retrieval_feedback"),
                        "stage_source_statuses",
                        {},
                    )
                )
                if hasattr(
                    state.get("docs_retrieval_feedback"), "stage_source_statuses"
                )
                else (
                    dict(
                        state.get("docs_retrieval_feedback", {}).get(
                            "stage_source_statuses", {}
                        )
                    )
                    if isinstance(state.get("docs_retrieval_feedback"), dict)
                    else {}
                )
            ),
            "consulted_sources": (
                list(
                    getattr(
                        state.get("docs_retrieval_feedback"), "consulted_sources", []
                    )
                )
                if hasattr(state.get("docs_retrieval_feedback"), "consulted_sources")
                else (
                    list(
                        state.get("docs_retrieval_feedback", {}).get(
                            "consulted_sources", []
                        )
                    )
                    if isinstance(state.get("docs_retrieval_feedback"), dict)
                    else []
                )
            ),
        },
        fallback_used=(
            getattr(state.get("docs_retrieval_feedback"), "fallback_used", False)
            if hasattr(state.get("docs_retrieval_feedback"), "fallback_used")
            else (
                bool(
                    state.get("docs_retrieval_feedback", {}).get("fallback_used", False)
                )
                if isinstance(state.get("docs_retrieval_feedback"), dict)
                else False
            )
        ),
        warnings=(
            list(getattr(state.get("docs_retrieval_feedback"), "warnings", []))
            if hasattr(state.get("docs_retrieval_feedback"), "warnings")
            else (
                list(state.get("docs_retrieval_feedback", {}).get("warnings", []))
                if isinstance(state.get("docs_retrieval_feedback"), dict)
                else []
            )
        )
        + (
            [
                "No retrieved docs snippets were available; using repo/static context facts only."
            ]
            if not docs_snippets
            else []
        ),
    )


async def context_pack_node(state: GeneratorState) -> Dict[str, Any]:
    """Build the generation context pack used by later stages and manifests."""

    return {"generation_context_pack": _build_generation_context_pack(state)}


async def architecture_selection_node(state: GeneratorState) -> Dict[str, Any]:
    """Select optimal architecture pattern.

    Args:
        state: Current generator state

    Returns:
        Updated state with architecture selection and justification
    """
    requested_architecture = _requested_architecture_type(state)
    intent = state.get("generation_intent")
    if requested_architecture:
        primary, secondary = ARCHITECTURE_REGISTRY.normalize_patterns(
            requested_architecture
        )
        return {
            "selected_patterns": {"primary": primary, "secondary": secondary},
            "architecture_type": primary,
            "architecture_justification": (
                f"Architecture forced by request-scoped agent_type override: {primary}."
            ),
            "architecture_feedback": ArchitectureFeedback(
                runtime_objective_admission=check_runtime_objective(
                    intent, "unknown", stage="architecture_selection"
                ),
                confidence=1.0,
                tradeoffs=[
                    "Selection was forced by request-scoped agent_type override; automatic ranking was skipped."
                ],
                docs_considered=[],
            ),
        }

    mode = _generation_mode(state)
    docs_service = get_default_docs_retrieval_service()
    selector = ArchitectureSelector(
        docs_service=docs_service,
        docs_mode=mode,
        model_config=_resolve_model_config(state),
    )

    selection_kwargs = {"mode": mode}
    if intent is not None:
        selection_kwargs["generation_intent"] = intent
    architecture = await selector.select_architecture(
        state["constraints"], state["docs_context"], **selection_kwargs
    )

    admission = check_runtime_objective(
        intent,
        architecture.runtime_kind,
        stage="architecture_selection",
    )
    if admission is not None:
        architecture.feedback.runtime_objective_admission = admission
    selected_patterns = architecture.patterns.model_dump()
    architecture_type = architecture.architecture_type

    node_output: Dict[str, Any] = {
        "selected_patterns": selected_patterns,
        "architecture_type": architecture_type,
        "architecture_justification": architecture.justification,
        "architecture_feedback": architecture.feedback,
    }

    if getattr(selector, "docs_retrieval_feedback_delta", None) is not None:
        delta = selector.docs_retrieval_feedback_delta
        current_feedback = state.get("docs_retrieval_feedback")
        if current_feedback is not None:
            if isinstance(current_feedback, dict):
                current_feedback = DocsRetrievalFeedback(**current_feedback)
            merged_attempted = list(current_feedback.attempted_sources)
            for s in delta.attempted_sources:
                if s not in merged_attempted:
                    merged_attempted.append(s)
            merged_statuses = dict(current_feedback.source_statuses)
            for s, stat in delta.source_statuses.items():
                if s not in merged_statuses:
                    merged_statuses[s] = stat
            merged_used = list(current_feedback.used_sources)
            merged_fallback = current_feedback.fallback_used
            merged_warnings = list(current_feedback.warnings)
            for w in delta.warnings:
                if w not in merged_warnings and len(merged_warnings) < 10:
                    merged_warnings.append(w)
            merged_stage_statuses = dict(
                getattr(current_feedback, "stage_source_statuses", {}) or {}
            )
            if "rag" not in merged_stage_statuses and current_feedback.source_statuses:
                merged_stage_statuses["rag"] = dict(current_feedback.source_statuses)
            merged_stage_statuses["architecture_selection"] = dict(
                delta.source_statuses
            )
            merged_consulted = list(
                getattr(current_feedback, "consulted_sources", [])
                or current_feedback.attempted_sources
            )
            for s in getattr(delta, "consulted_sources", []) or delta.attempted_sources:
                if s not in merged_consulted:
                    merged_consulted.append(s)
            node_output["docs_retrieval_feedback"] = DocsRetrievalFeedback(
                attempted_sources=merged_attempted,
                source_statuses=merged_statuses,
                used_sources=merged_used,
                fallback_used=merged_fallback,
                warnings=merged_warnings,
                stage_source_statuses=merged_stage_statuses,
                consulted_sources=merged_consulted,
            )
        else:
            node_output["docs_retrieval_feedback"] = delta

    return node_output


async def graph_design_node(state: GeneratorState) -> Dict[str, Any]:
    """Design the inner workflow.

    Args:
        state: Current generator state

    Returns:
        Updated state with workflow design and notebook plan
    """
    selected_patterns = state.get("selected_patterns", {}) or {}
    architecture_type = resolve_architecture_type(
        state.get("architecture_type"),
        selected_patterns,
    )
    architecture = {
        "architecture_type": architecture_type,
        "justification": state["architecture_justification"],
        "selected_patterns": selected_patterns,
    }

    stage_updates: dict[str, Any] = {}
    if requests_operation_router(
        state["user_prompt"],
        architecture_type,
        requirements_messages=state.get("requirements_messages") or [],
        constraints=state.get("constraints") or [],
    ):
        design_result = design_operation_router()
    else:
        designer = GraphDesigner(model_config=_resolve_model_config(state))
        context = await prepare_stage_context(state, "graph_design", mode=_generation_mode(state))
        design_kwargs = {}
        if state.get("generation_intent") is not None:
            design_kwargs["generation_intent"] = state["generation_intent"]
        if context.snippets or context.incoming:
            design_kwargs["stage_context"] = context
        design_result = await designer.design_workflow(
            architecture, state["constraints"], **design_kwargs
        )
        stage_updates = {
            "stage_contexts": {**state.get("stage_contexts", {}), "graph_design": context},
            "stage_handoffs": collect_handoffs(state, "graph_design", design_result.feedback.concerns),
        }
    if design_result.feedback.runtime_objective_admission is None:
        # Fallback and registry designs do not carry the discarded proposal's
        # claim. Record that the selected design was not compared.
        design_result.feedback.runtime_objective_admission = check_runtime_objective(
            state.get("generation_intent"), "unknown", stage="graph_design"
        )
    workflow_design = design_result.to_workflow_design_payload()
    if selected_patterns.get("primary") == "hybrid":
        workflow_design.setdefault("selected_patterns", selected_patterns)

    # Create notebook plan
    notebook_plan = NotebookPlan(
        title=f"LangGraph Workflow: {state['user_prompt'][:50]}",
        sections=[
            "Setup",
            "State Definition",
            "Tools",
            "Nodes",
            "Build Graph",
            "Execution",
        ],
        cell_count_estimate=len(design_result.nodes) * 3 + 10,
        patterns_used=[architecture_type],
        architecture_type=architecture["architecture_type"],
    )

    return {
        "workflow_design": workflow_design,
        "graph_design_feedback": design_result.feedback,
        "graph_exports": design_result.exports,
        "notebook_plan": notebook_plan,
        **stage_updates,
    }


async def tooling_plan_node(state: GeneratorState) -> Dict[str, Any]:
    """Plan tools needed for the workflow.

    Args:
        state: Current generator state

    Returns:
        Updated state with tools plan
    """
    workflow_design = state.get("workflow_design") or {}
    if is_operation_router(workflow_design):
        if workflow_design.get("tool_data_contract") is not None:
            ToolchainEngineer._planning_result(workflow_design, [], ToolPlanningFeedback())
        return {"tools_plan": [], "tool_planning_feedback": ToolPlanningFeedback()}
    engineer = ToolchainEngineer(model_config=_resolve_model_config(state))
    context = await prepare_stage_context(state, "tooling_plan", mode=_generation_mode(state))
    planning_kwargs = {}
    if state.get("generation_intent") is not None:
        planning_kwargs["generation_intent"] = state["generation_intent"]
    if context.snippets or context.incoming:
        planning_kwargs["stage_context"] = context
    planning = await engineer.plan_tools(workflow_design, state["constraints"], **planning_kwargs)

    return {
        "tools_plan": planning.to_tools_plan_payload(),
        "tool_planning_feedback": planning.feedback,
        "stage_contexts": {**state.get("stage_contexts", {}), "tooling_plan": context},
        "stage_handoffs": collect_handoffs(state, "tooling_plan", planning.feedback.concerns),
    }


async def notebook_assembly_node(state: GeneratorState) -> Dict[str, Any]:
    """Generate notebook cells.

    Args:
        state: Current generator state

    Returns:
        Updated state with generated cells
    """
    notebook_plan = state.get("notebook_plan")
    workflow_design = dict(state.get("workflow_design", {}) or {})
    graph_exports = state.get("graph_exports")
    if graph_exports and "graph_exports" not in workflow_design:
        workflow_design["graph_exports"] = (
            graph_exports.model_dump(by_alias=True)
            if hasattr(graph_exports, "model_dump")
            else graph_exports
        )
    stage_updates: dict[str, Any] = {}
    if is_operation_router(workflow_design):
        composition = compose_operation_router(notebook_plan, workflow_design)
    else:
        composer = NotebookComposer(model_config=_resolve_model_config(state))
        context = await prepare_stage_context(state, "notebook_assembly", mode=_generation_mode(state))
        architecture = {
            "architecture_type": resolve_architecture_type(
                state.get("architecture_type"),
                state.get("selected_patterns", {}) or {},
            ),
            "justification": state["architecture_justification"],
        }
        composition_kwargs = {}
        if state.get("generation_intent") is not None:
            composition_kwargs["generation_intent"] = state["generation_intent"]
        if context.snippets or context.incoming:
            composition_kwargs["stage_context"] = context
        composition = await composer.compose_notebook(
            notebook_plan,
            workflow_design,
            state.get("tools_plan", []),
            architecture,
            tool_planning_feedback=state.get("tool_planning_feedback"),
            **composition_kwargs,
        )
        stage_updates = {
            "stage_contexts": {**state.get("stage_contexts", {}), "notebook_assembly": context},
            "stage_handoffs": collect_handoffs(state, "notebook_assembly", composition.feedback.concerns),
        }

    return {
        "generated_cells": composition.cells,
        "notebook_composition_feedback": composition.feedback,
        "notebook_dependency_plan": composition.dependency_plan,
        **stage_updates,
    }


def _cells_from_notebook(path: Path) -> List[CellSpec]:
    """Read cells from a notebook file and convert to CellSpec list.

    Args:
        path: Path to the notebook file

    Returns:
        List of CellSpec objects parsed from the notebook

    Raises:
        ValueError: If the notebook cannot be read or parsed
    """
    try:
        with path.open("r", encoding="utf-8") as handle:
            notebook = nbformat.read(handle, as_version=4)
    except Exception as e:
        raise type(e)(
            f"Failed to read notebook from {path}: {type(e).__name__}: {e}"
        ) from e

    regenerated_cells: List[CellSpec] = []
    for cell in notebook.cells:
        metadata = dict(cell.metadata or {})
        section = metadata.pop("section", None)
        if isinstance(cell.source, str):
            content = cell.source
        else:
            # In nbformat, list elements represent lines and may not include trailing newlines.
            # If elements already contain newlines, preserve them; otherwise, join with "\n".
            if any("\n" in part for part in cell.source):
                content = "".join(cell.source)
            else:
                content = "\n".join(cell.source)
        regenerated_cells.append(
            CellSpec(
                cell_type=cell.cell_type,
                content=content,
                metadata=metadata,
                section=section,
            )
        )
    return regenerated_cells


async def static_qa_node(state: GeneratorState) -> Dict[str, Any]:
    """Run static quality checks.

    Args:
        state: Current generator state

    Returns:
        Updated state with QA reports
    """
    notebook_builder = NotebookFileComposer()
    validator = NotebookValidator()

    cells = state.get("generated_cells", [])
    notebook = notebook_builder.build_notebook(cells)
    reports = await asyncio.to_thread(
        validator.validate_notebook,
        notebook,
    )
    workflow_design = state.get("workflow_design") or {}
    if workflow_design.get("tool_data_contract") is not None:
        from langgraph_system_generator.qa.required_tools import RequiredToolContractRule
        from langgraph_system_generator.qa.validators import NotebookValidationContext

        report = RequiredToolContractRule().validate_candidate(
            NotebookValidationContext.from_notebook("<memory>", notebook),
            expected_workflow=workflow_design,
            planned_tools=state.get("tools_plan") or [],
        )
        reports = [item for item in reports if item.rule_id != "required_tool_data_contract"]
        if report is not None:
            reports.append(report)
    fingerprint = notebook_candidate_id(notebook) if cells else None
    reports, handoff_checks = evaluate_stage_handoffs(
        state.get("stage_handoffs", []), reports, cells, workflow_design, fingerprint
    )
    if any(not r.passed for r in reports):
        logger.info("Validation failed for generated in-memory notebook.")

    # Identify intake context for diagnostics only; do not alter QA dispositions.
    intent_projection = project_generation_intent(state.get("generation_intent"))
    if reports and intent_projection:
        intent_context = {
            key: intent_projection[key]
            for key in ("intent_id", "schema_version", "runtime_kind")
        }
        reports = [
            reports[0].model_copy(
                update={"evidence": {**reports[0].evidence, "intent_context": intent_context}}
            ),
            *reports[1:],
        ]

    annotated_reports = _stamp_reports(
        reports,
        stage="static",
        attempt=int(state.get("repair_attempts", 0)),
        candidate_sha256=fingerprint,
    )
    qa_history = bounded_qa_history(_qa_history_from_state(state), annotated_reports)
    qa_repair_feedback = _qa_repair_feedback_from_reports(
        annotated_reports,
        repair_attempts=int(state.get("repair_attempts", 0)),
        existing_feedback=_qa_repair_feedback_from_state(state),
    )

    return {
        "qa_reports": annotated_reports,
        "qa_history": qa_history,
        "qa_repair_feedback": qa_repair_feedback,
        **({"stage_handoff_checks": handoff_checks} if handoff_checks else {}),
    }


async def runtime_qa_node(state: GeneratorState) -> Dict[str, Any]:
    """Run runtime quality checks with a trusted notebook smoke test.

    Args:
        state: Current generator state

    Returns:
        Updated state with additional QA reports
    """
    attempt = int(state.get("repair_attempts", 0))
    generation_mode = _generation_mode(state)
    existing_reports = list(state.get("qa_reports") or [])

    if not state.get("generated_cells"):
        report = _stamp_report(
            QAReport(
                check_name="Runtime Check",
                passed=True,
                message="Runtime checks skipped: no generated cells to execute.",
                rule_id="runtime_smoke_test",
                severity="info",
                category="runtime",
                repairable=False,
            ),
            stage="runtime",
            attempt=attempt,
            evidence={"generation_mode": generation_mode, "failure_kind": "no_cells"},
        )
    else:
        preflight_ok, preflight_message, preflight_evidence = await asyncio.to_thread(
            inspect_notebook_runtime_support
        )

        if not preflight_ok:
            suggestions = _runtime_qa_suggestions(preflight_message)
            passed = generation_mode != "live"
            message = (
                f"Runtime checks skipped: {preflight_message}"
                if passed
                else preflight_message
            )
            report = _stamp_report(
                QAReport(
                    check_name="Runtime Check",
                    passed=passed,
                    message=message,
                    rule_id="runtime_smoke_test",
                    severity="info" if passed else "error",
                    category="runtime",
                    repairable=False,
                    suggestions=suggestions,
                ),
                stage="runtime",
                attempt=attempt,
                evidence={
                    "generation_mode": generation_mode,
                    "failure_kind": "runtime_unavailable",
                    "preflight": preflight_evidence,
                },
            )
        else:
            smoke_passed, smoke_message = await asyncio.to_thread(
                run_notebook_smoke_test
            )
            runtime_unavailable = smoke_message.lower().startswith(
                RUNTIME_UNAVAILABLE_PREFIX
            )
            passed = smoke_passed or (runtime_unavailable and generation_mode != "live")
            message = (
                f"Runtime checks skipped: {smoke_message}"
                if runtime_unavailable and passed
                else smoke_message
            )
            failure_kind = (
                "runtime_unavailable"
                if runtime_unavailable
                else ("execution_passed" if passed else "execution_failed")
            )
            report = _stamp_report(
                QAReport(
                    check_name="Runtime Check",
                    passed=passed,
                    message=message,
                    rule_id="runtime_smoke_test",
                    severity="info" if passed else "error",
                    category="runtime",
                    repairable=False,
                    suggestions=(
                        [] if passed else _runtime_qa_suggestions(smoke_message)
                    ),
                ),
                stage="runtime",
                attempt=attempt,
                evidence={
                    "generation_mode": generation_mode,
                    "failure_kind": failure_kind,
                    "preflight": preflight_evidence,
                    "execution": {
                        "execution_scope": TRUSTED_SMOKE_TEST_SCOPE,
                        "message": smoke_message,
                    },
                },
            )

    report = _stamp_report(
        report,
        stage="runtime",
        attempt=attempt,
        evidence={"candidate_id": candidate_id(state.get("generated_cells") or [])},
    )
    combined_reports = [*existing_reports, report]
    qa_history = bounded_qa_history(_qa_history_from_state(state), [report])
    qa_repair_feedback = _qa_repair_feedback_from_reports(
        combined_reports,
        repair_attempts=attempt,
        existing_feedback=_qa_repair_feedback_from_state(state),
    )
    return {
        "qa_reports": combined_reports,
        "qa_history": qa_history,
        "qa_repair_feedback": qa_repair_feedback,
    }


async def repair_node(state: GeneratorState) -> Dict[str, Any]:
    """Attempt to repair issues found in QA.

    Args:
        state: Current generator state

    Returns:
        Updated state with incremented repair attempts and repaired notebook data.
    """
    repair_agent = NotebookRepairAgent(max_attempts=settings.max_repair_attempts)

    cells = state.get("generated_cells", [])
    qa_reports = list(state.get("qa_reports", []))
    attempt = int(state.get("repair_attempts", 0))
    outcome = await asyncio.to_thread(
        repair_agent.repair_cells,
        cells,
        qa_reports,
        attempt=attempt,
    )

    normalized_reports = _stamp_reports(
        outcome.qa_reports,
        stage="static",
        attempt=attempt + 1,
        candidate_sha256=candidate_id(outcome.cells),
    )
    extra_warnings: List[str] = []
    if outcome.status == "rolled_back":
        extra_warnings.append(
            "Repair candidate was rolled back after validation to preserve the last safe notebook snapshot."
        )
    elif outcome.status == "skipped":
        extra_warnings.append(outcome.message)

    repair_summary = _stamp_report(
        QAReport(
            check_name="Repair Attempt",
            passed=outcome.success,
            message=outcome.message,
            rule_id="repair_attempt",
            severity="info" if outcome.success else "warning",
            category="repair",
            repairable=False,
            suggestions=outcome.next_steps,
        ),
        stage="repair",
        attempt=attempt + 1,
        evidence={
            "repair_success": outcome.success,
            "repair_status": outcome.status,
            "attempted_fixes": outcome.attempted_fixes,
            "validation_after_repair": outcome.validation_summary,
            "rollback_used": outcome.rollback_used,
            "persisted_repaired_cells": outcome.persisted,
            "input_report_count": len(qa_reports),
            "output_report_count": len(normalized_reports),
            "regenerated_cell_count": len(outcome.cells),
        },
    )
    qa_repair_feedback = _qa_repair_feedback_from_reports(
        normalized_reports,
        repair_attempts=attempt + 1,
        existing_feedback=_qa_repair_feedback_from_state(state),
        rollback_used=outcome.rollback_used,
        extra_warnings=extra_warnings,
        extra_next_steps=outcome.next_steps,
    )
    regenerated_cells = _upsert_qa_repair_summary_cell(
        outcome.cells,
        qa_repair_feedback,
        status=outcome.status,
    )

    return {
        "generated_cells": regenerated_cells,
        "qa_reports": normalized_reports,
        "qa_history": bounded_qa_history(
            _qa_history_from_state(state), [repair_summary]
        ),
        "repair_attempts": attempt + 1,
        "qa_repair_feedback": qa_repair_feedback,
    }


async def package_outputs_node(state: GeneratorState) -> Dict[str, Any]:
    """Package outputs into artifacts manifest.

    Args:
        state: Current generator state

    Returns:
        Updated state with artifacts manifest and completion flag
    """
    # Create artifacts manifest
    requirements_feedback = state.get("requirements_feedback")
    architecture_feedback = state.get("architecture_feedback")
    graph_design_feedback = state.get("graph_design_feedback")
    graph_exports = state.get("graph_exports")
    tools_plan = state.get("tools_plan")
    tool_planning_feedback = state.get("tool_planning_feedback")
    notebook_composition_feedback = state.get("notebook_composition_feedback")
    notebook_dependency_plan = state.get("notebook_dependency_plan")
    generation_context_pack = state.get("generation_context_pack")
    qa_repair_feedback = state.get("qa_repair_feedback")
    qa_reports = list(state.get("qa_reports") or [])
    cells = state.get("generated_cells") or []
    feedback_payload = _qa_repair_feedback_from_state(state).model_dump()
    generation_outcome = derive_generation_outcome(
        qa_reports,
        candidate_sha256=candidate_id(cells),
        pipeline="completed" if cells else "failed",
        has_cells=bool(cells),
        artifacts_available=False if not cells else None,
        repair_attempts=int(state.get("repair_attempts", 0)),
        max_repair_attempts=max(0, settings.max_repair_attempts),
        rollback_used=bool(feedback_payload.get("rollback_used")),
    )
    semantic_feedback = state.get(
        "semantic_review_feedback"
    ) or skipped_review_feedback(state)
    qa_summary = build_qa_summary(
        qa_reports, generation_outcome, semantic_review=semantic_feedback
    )
    if not cells:
        return {
            "generation_outcome": generation_outcome,
            "qa_summary": qa_summary,
            "artifacts_manifest": {},
            "generation_complete": False,
            "error_message": "Generation produced no notebook cells.",
        }
    manifest = {
        "notebook_plan": str(state.get("notebook_plan")),
        "cell_count": str(len(state.get("generated_cells", []))),
        "architecture_type": resolve_architecture_type(
            state.get("architecture_type"),
            state.get("selected_patterns", {}) or {},
        ),
        "constraints_count": str(len(state.get("constraints", []))),
        "generation_intent": project_generation_intent(state.get("generation_intent")),
        "requirements_feedback": (
            requirements_feedback.model_dump()
            if hasattr(requirements_feedback, "model_dump")
            else (requirements_feedback or {})
        ),
        "architecture_feedback": (
            architecture_feedback.model_dump()
            if hasattr(architecture_feedback, "model_dump")
            else (architecture_feedback or {})
        ),
        "graph_design_feedback": (
            graph_design_feedback.model_dump()
            if hasattr(graph_design_feedback, "model_dump")
            else (
                graph_design_feedback
                or GraphDesignFeedback(fallback_used=False).model_dump()
            )
        ),
        "graph_exports": (
            graph_exports.model_dump(by_alias=True)
            if hasattr(graph_exports, "model_dump")
            else (graph_exports or GraphExportBundle().model_dump(by_alias=True))
        ),
        "tool_planning_feedback": (
            tool_planning_feedback.model_dump()
            if hasattr(tool_planning_feedback, "model_dump")
            else (
                tool_planning_feedback
                or ToolPlanningFeedback(available_tool_ids=[]).model_dump()
            )
        ),
        "tool_contract_summary": build_tool_contract_summary(
            tools_plan,
            graph_exports,
            qa_reports,
            candidate_sha256=candidate_id(cells),
            required_contract=(state.get("workflow_design") or {}).get("tool_data_contract"),
        ),
        "generation_context_pack": project_context_pack(
            generation_context_pack or _build_generation_context_pack(state)
        ),
        **({
            "stage_documentation": stage_receipts(state["stage_contexts"]),
            "stage_handoffs": [item.model_dump(mode="json") for item in state.get("stage_handoffs", [])],
            "stage_handoff_checks": state.get("stage_handoff_checks", []),
        } if state.get("stage_contexts") else {}),
        "notebook_composition_feedback": (
            notebook_composition_feedback.model_dump()
            if hasattr(notebook_composition_feedback, "model_dump")
            else (
                notebook_composition_feedback
                or NotebookCompositionFeedback(fallback_used=False).model_dump()
            )
        ),
        "notebook_dependency_plan": (
            notebook_dependency_plan.model_dump()
            if hasattr(notebook_dependency_plan, "model_dump")
            else (notebook_dependency_plan or NotebookDependencyPlan().model_dump())
        ),
        "qa_repair_feedback": (
            qa_repair_feedback.model_dump()
            if hasattr(qa_repair_feedback, "model_dump")
            else (qa_repair_feedback or QARepairFeedback().model_dump())
        ),
        "qa_reports": [serialize_qa_report(report) for report in qa_reports],
        "qa_summary": qa_summary,
        "generation_outcome": generation_outcome.model_dump(mode="json"),
    }

    return {
        "artifacts_manifest": manifest,
        "qa_summary": qa_summary,
        "generation_outcome": generation_outcome,
        "generation_complete": True,
        "error_message": None,
    }


async def review_policy_node(state: GeneratorState) -> dict[str, Any]:
    """Snapshot host policy at invocation entry, including direct graph callers."""
    return {
        "semantic_review_policy": snapshot_review_policy(settings),
        "semantic_review_feedback": None,
    }


async def semantic_review_node(state: GeneratorState) -> dict[str, Any]:
    """Advisory-only post-repair review; never writes generation/repair owners."""
    from langgraph_system_generator.qa.specialist_models import REVIEWER_ID

    feedback = await review_candidate(state)
    if feedback is None:
        return {}
    reports = semantic_reports(feedback)
    current = state.get("qa_reports") or []
    owned = [
        report
        for report in current
        if report.stage == "semantic" and report.evidence.get("reviewer_id") == REVIEWER_ID
    ]
    history = _qa_history_from_state(state)
    new_evidence = [report for report in [*owned, *reports] if report not in history]
    return {
        "semantic_review_feedback": feedback,
        "qa_reports": [*(report for report in current if report not in owned), *reports],
        "qa_history": bounded_qa_history(history, new_evidence),
    }
