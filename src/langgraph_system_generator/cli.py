"""Command-line interface for LangGraph Notebook Foundry.

Provides lightweight commands to generate notebook artifacts (stub by default)
and to build the documentation index from cached docs.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import zipfile
from pathlib import Path
from time import perf_counter
from typing import Any, Dict, List, Literal, TypedDict

import langgraph_system_generator.constants as constants_module
from langgraph_system_generator.generator.intent import (
    normalize_generation_intent, project_context_pack, project_generation_intent,
)
from langgraph_system_generator.generator.state import (
    ArchitectureFeedback,
    build_constraint_type_registry,
    CellSpec,
    Constraint,
    DocsRetrievalFeedback,
    GenerationContextPack,
    GraphDesignFeedback,
    GraphExportBundle,
    NotebookCompositionFeedback,
    NotebookDependencyPlan,
    NotebookPlan,
    QARepairFeedback,
    RequirementsFeedback,
    ToolPlanningFeedback,
)
from langgraph_system_generator.generator.architecture_registry import (
    get_default_architecture_registry,
)
from langgraph_system_generator.generator.notebook_composer_registry import (
    compose_operation_router,
)
from langgraph_system_generator.generator.operation_router import (
    design_operation_router,
    requests_operation_router,
)
from langgraph_system_generator.generator.tool_registry import get_tool_registry
from langgraph_system_generator.qa.summary import (
    build_qa_summary,
    build_tool_contract_summary,
    serialize_qa_report,
)
from langgraph_system_generator.qa.outcomes import (
    candidate_id,
    derive_generation_outcome,
    execution_description,
    read_generation_outcome,
    with_outcome_summary,
)
from langgraph_system_generator.qa.specialist_review import (
    snapshot_review_policy,
    skipped_review_feedback,
)
from langgraph_system_generator.generator.graph_design_registry import (
    build_graph_exports,
    graph_design_issue_messages,
    get_graph_design_registry,
    normalize_graph_design,
    validate_graph_design,
)
from langgraph_system_generator.utils.error_handling import GenerationError
from langgraph_system_generator.utils.config import GenerationConfig, settings
from langgraph_system_generator.utils.llm_endpoint_security import (
    EndpointPolicy,
    authorize_endpoint,
)
from langgraph_system_generator.utils.generation_options import (
    SUPPORTED_AGENT_TYPES,
    normalize_agent_type,
    normalize_optional_string,
    resolve_architecture_type,
)
from langgraph_system_generator.utils.logging_utils import (
    configure_logging,
    LOG_LEVEL_CHOICES,
)
from langgraph_system_generator.utils.model_compatibility import (
    resolve_live_model, validate_generation_options,
)
from langgraph_system_generator.utils.optional_deps import (
    OptionalDependencyError,
    require_optional_module,
)

BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_PATH = (BASE_DIR / "data" / "cached_docs").resolve()
logger = logging.getLogger(__name__)

GenerationMode = Literal["stub", "live"]


class GenerationArtifacts(TypedDict):
    """Serialized generation results written by the CLI/API."""

    mode: GenerationMode
    prompt: str
    manifest: Dict[str, Any]
    manifest_path: str
    output_dir: str
    result: Dict[str, Any]
    generation_outcome: dict[str, Any]


def _available_constraint_types() -> List[str]:
    """Return the normalized intake constraint registry for manifests and defaults."""

    return build_constraint_type_registry(settings.requirements_constraint_types)


def _available_tool_ids() -> List[str]:
    """Return canonical tool ids exposed by the internal tool registry."""

    return get_tool_registry().supported_tool_ids()


def _build_cli_context_pack(
    prompt: str,
    *,
    architecture_type: str | None = None,
    generation_mode: GenerationMode = "stub",
    generation_intent=None,
) -> GenerationContextPack:
    """Build the CLI/API generation context pack for shortcut paths."""

    return GenerationContextPack(
        generation_intent=generation_intent,
        request={
            "prompt_excerpt": prompt[:500],
            "generation_mode": generation_mode,
            "constraints": [],
        },
        architecture_registry={
            "supported_architecture_types": get_default_architecture_registry().supported_architecture_types(),
            "default_architecture": "router",
            "experimental_architectures": ["deepagents"],
            **(
                {"selected_architecture": architecture_type}
                if architecture_type
                else {}
            ),
        },
        notebook_contract={
            "canonical_sections": [
                "intro",
                "setup",
                "config",
                "state",
                "tools",
                "nodes",
                "graph",
                "execution",
                "export",
                "troubleshooting",
            ],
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
        source_summary={
            "source_precedence": [
                "langchain-docs-local",
                "context7",
                "cached_repo_docs",
                "rag_index",
            ],
            "attempted_sources": [],
            "source_statuses": {},
            "used_sources": [],
            "docs_snippet_count": 0,
            "source_counts": {},
            "docs_live_required": False,
            "fallback_used": False,
            "stage_source_statuses": {},
            "consulted_sources": [],
        },
        fallback_used=False,
        warnings=[
            "Shortcut generation path used static repo context facts; live docs retrieval is not required for stub mode."
        ],
    )


def _default_state(
    prompt: str,
    generation_config: GenerationConfig | None = None,
    generation_mode: GenerationMode = "live",
    requirements_messages: List[Dict[str, str]] | None = None,
) -> Dict[str, Any]:
    """Return a baseline GeneratorState payload."""

    return {
        "user_prompt": prompt,
        "requirements_messages": requirements_messages,
        "uploaded_files": None,
        "constraints": [],
        "requirements_feedback": RequirementsFeedback(
            fallback_used=False,
            available_constraint_types=_available_constraint_types(),
        ),
        "architecture_feedback": ArchitectureFeedback(fallback_used=False),
        "graph_design_feedback": GraphDesignFeedback(fallback_used=False),
        "graph_exports": GraphExportBundle(),
        "tool_planning_feedback": ToolPlanningFeedback(
            fallback_used=False,
            available_tool_ids=_available_tool_ids(),
        ),
        "notebook_composition_feedback": NotebookCompositionFeedback(
            fallback_used=False
        ),
        "notebook_dependency_plan": NotebookDependencyPlan(),
        "qa_repair_feedback": QARepairFeedback(),
        "selected_patterns": {},
        "docs_context": [],
        "docs_retrieval_feedback": DocsRetrievalFeedback(
            attempted_sources=[],
            source_statuses={},
            used_sources=[],
            fallback_used=False,
            warnings=(
                [
                    "Shortcut generation path used static repo context facts; live docs retrieval is not required for stub mode."
                ]
                if generation_mode == "stub"
                else []
            ),
        ),
        "generation_context_pack": _build_cli_context_pack(
            prompt,
            generation_mode=generation_mode,
        ),
        "notebook_plan": None,
        "architecture_justification": "",
        "architecture_type": None,
        "generation_config": generation_config,
        "generation_mode": generation_mode,
        "workflow_design": None,
        "tools_plan": None,
        "generated_cells": [],
        "qa_reports": [],
        "qa_history": [],
        "repair_attempts": 0,
        "qa_summary": build_qa_summary([]),
        "artifacts_manifest": {},
        "generation_complete": False,
        "error_message": None,
    }


def _serialize(obj: Any) -> Any:
    """Recursively convert Pydantic models and objects into plain dicts/lists."""

    if hasattr(obj, "model_dump"):
        return obj.model_dump(by_alias=True)
    if isinstance(obj, list):
        return [_serialize(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _serialize(val) for key, val in obj.items()}
    return obj


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


_ARTIFACT_PATH_KEYS: tuple[tuple[str, str, str], ...] = (
    ("plan_path", "notebook_plan", "json"),
    ("cells_path", "generated_cells", "json"),
    ("notebook_path", "notebook", "ipynb"),
    ("html_path", "notebook_html", "html"),
    ("markdown_path", "notebook_markdown", "markdown"),
    ("docx_path", "notebook_docx", "docx"),
    ("pdf_path", "notebook_pdf", "pdf"),
    ("zip_path", "notebook_bundle", "zip"),
)


def _relative_path_or_none(path: Path, base: Path) -> str | None:
    try:
        return str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        return None


def _resolve_path_within_base(
    path: str | os.PathLike[str], base: Path
) -> tuple[Path | None, str | None]:
    base_resolved = Path(os.path.realpath(os.fspath(base)))
    raw_path = os.fspath(path)
    if not raw_path:
        return None, None
    candidate_source = Path(raw_path)

    if candidate_source.is_absolute():
        candidate = Path(os.path.realpath(raw_path))
    else:
        normalized = os.path.normpath(raw_path)
        if normalized in ("", "."):
            return None, None
        if normalized.startswith("..") or f"{os.sep}.." in normalized:
            return None, None
        candidate = Path(
            os.path.realpath(os.path.join(os.fspath(base_resolved), normalized))
        )
    try:
        if os.path.commonpath(
            [os.fspath(base_resolved), os.fspath(candidate)]
        ) != os.fspath(base_resolved):
            return None, None
    except ValueError:
        return None, None
    try:
        relative = os.path.relpath(
            os.fspath(candidate),
            os.fspath(base_resolved),
        )
    except ValueError:
        return None, None
    return candidate, relative


def _artifact_path_entry(
    *,
    manifest_key: str,
    name: str,
    format_name: str,
    path: str | os.PathLike[str],
    output_dir: Path,
) -> dict[str, Any]:
    resolved, relative_path = _resolve_path_within_base(path, output_dir)
    if resolved is None:
        return {
            "name": name,
            "format": format_name,
            "manifest_key": manifest_key,
            "availability": "standalone",
            "path_type": "invalid",
            "path": str(path),
            "relative_path": None,
            "exists": False,
            "size_bytes": None,
        }

    output_dir_real = os.path.realpath(os.fspath(output_dir))
    resolved_real = os.path.realpath(os.fspath(resolved))
    try:
        if os.path.commonpath([output_dir_real, resolved_real]) != output_dir_real:
            return {
                "name": name,
                "format": format_name,
                "manifest_key": manifest_key,
                "availability": "standalone",
                "path_type": "invalid",
                "path": str(path),
                "relative_path": None,
                "exists": False,
                "size_bytes": None,
            }
    except ValueError:
        return {
            "name": name,
            "format": format_name,
            "manifest_key": manifest_key,
            "availability": "standalone",
            "path_type": "invalid",
            "path": str(path),
            "relative_path": None,
            "exists": False,
            "size_bytes": None,
        }

    exists = os.path.isfile(resolved_real)
    entry: dict[str, Any] = {
        "name": name,
        "format": format_name,
        "manifest_key": manifest_key,
        "availability": "standalone",
        "path_type": "server_local",
        "path": resolved_real,
        "relative_path": relative_path,
        "exists": exists,
        "size_bytes": os.path.getsize(resolved_real) if exists else None,
    }
    # API publication adds a run-scoped reference after verifying ownership.
    # CLI/package files alone do not authorize downloads from a running server.
    entry["api_download_path"] = None
    return entry


def _build_artifact_contract(
    manifest: dict[str, Any], output_dir: Path
) -> dict[str, Any]:
    """Describe artifact availability without relying on ambiguous path keys."""

    standalone_files = [
        _artifact_path_entry(
            manifest_key=manifest_key,
            name=name,
            format_name=format_name,
            path=manifest[manifest_key],
            output_dir=output_dir,
        )
        for manifest_key, name, format_name in _ARTIFACT_PATH_KEYS
        if manifest.get(manifest_key)
    ]
    standalone_by_filename = {
        Path(entry["path"]).name: entry for entry in standalone_files
    }

    zip_members: list[dict[str, Any]] = []
    zip_entry = next(
        (
            entry
            for entry in standalone_files
            if entry.get("manifest_key") == "zip_path"
            and entry.get("path_type") == "server_local"
            and entry.get("exists")
        ),
        None,
    )
    expected_zip_path = Path(
        os.path.realpath(os.fspath(output_dir / "notebook_bundle.zip"))
    )
    if zip_entry and Path(str(zip_entry.get("path", ""))) == expected_zip_path:
        with zipfile.ZipFile(expected_zip_path, "r") as zf:
            for member in zf.infolist():
                source_entry = standalone_by_filename.get(member.filename)
                source_exists = bool(source_entry and source_entry.get("exists"))
                zip_members.append(
                    {
                        "name": member.filename,
                        "availability": (
                            "standalone_and_bundle" if source_exists else "bundle_only"
                        ),
                        "source_manifest_key": (
                            source_entry.get("manifest_key") if source_entry else None
                        ),
                        "source_path": (
                            source_entry.get("path") if source_entry else None
                        ),
                        "source_exists": source_exists,
                        "size_bytes": member.file_size,
                    }
                )

    return {
        "version": 1,
        "path_semantics": (
            "Legacy *_path fields and standalone_files.path values are server-local "
            "filesystem paths under output_dir. API publication supplies "
            "api_download_path only after registering a generated run; local "
            "CLI/package output does not grant server download access."
        ),
        "output_dir": os.path.realpath(os.fspath(output_dir)),
        "standalone_files": standalone_files,
        "zip_members": zip_members,
    }


def _utc_now_iso() -> str:
    """Return a UTC timestamp string for telemetry payloads."""

    return datetime.now(timezone.utc).isoformat()


def _normalize_generation_error(
    exc: Exception,
    *,
    phase: str,
    default_code: str = "generation_error",
    default_status_code: int = 500,
) -> GenerationError:
    """Normalize arbitrary exceptions into a structured generation error."""

    if isinstance(exc, GenerationError):
        return exc

    if isinstance(exc, OptionalDependencyError):
        details = {}
        if exc.dependency:
            details["dependency"] = exc.dependency
        if exc.extra:
            details["extra"] = exc.extra
        if exc.feature:
            details["feature"] = exc.feature
        return GenerationError(
            str(exc),
            code="dependency_unavailable",
            phase=phase,
            hint=exc.hint,
            details=details,
            status_code=503,
        )

    return GenerationError(
        str(exc),
        code=default_code,
        phase=phase,
        details={"error_type": type(exc).__name__},
        status_code=default_status_code,
    )


def _requirements_warning_entries(
    feedback: Dict[str, Any] | None,
) -> List[Dict[str, Any]]:
    """Convert structured requirements feedback into manifest warnings."""

    if not isinstance(feedback, dict):
        return []

    warnings: List[Dict[str, Any]] = []
    suggestions = list(feedback.get("suggestions") or [])
    if feedback.get("fallback_used"):
        warnings.append(
            {
                "code": "requirements_fallback",
                "phase": "intake",
                "message": feedback.get("fallback_reason")
                or "Requirements extraction used a fallback goal constraint.",
                "suggestions": suggestions,
            }
        )

    missing_inputs = list(feedback.get("missing_inputs") or [])
    if missing_inputs:
        warnings.append(
            {
                "code": "requirements_missing_inputs",
                "phase": "intake",
                "message": "Missing core requirement categories: "
                + ", ".join(missing_inputs),
                "missing_inputs": missing_inputs,
                "suggestions": suggestions,
            }
        )

    conflicts = list(feedback.get("conflicts") or [])
    if conflicts:
        warnings.append(
            {
                "code": "requirements_conflicts",
                "phase": "intake",
                "message": "Conflicting requirements were detected during intake.",
                "conflicts": conflicts,
                "suggestions": suggestions,
            }
        )

    return warnings


def _architecture_warning_entries(
    feedback: Dict[str, Any] | None,
) -> List[Dict[str, Any]]:
    """Convert structured architecture feedback into manifest warnings."""

    if not isinstance(feedback, dict):
        return []

    warnings: List[Dict[str, Any]] = []
    tradeoffs = list(feedback.get("tradeoffs") or [])
    docs_considered = list(feedback.get("docs_considered") or [])

    if feedback.get("fallback_used"):
        warnings.append(
            {
                "code": "architecture_fallback",
                "phase": "architecture_selection",
                "message": feedback.get("fallback_reason")
                or "Architecture selection used a router fallback.",
                "tradeoffs": tradeoffs,
                "docs_considered": docs_considered,
            }
        )

    validation_errors = list(feedback.get("validation_errors") or [])
    if validation_errors:
        warnings.append(
            {
                "code": "architecture_validation",
                "phase": "architecture_selection",
                "message": "Architecture selection reported validation issues.",
                "validation_errors": validation_errors,
                "tradeoffs": tradeoffs,
                "docs_considered": docs_considered,
            }
        )

    return warnings


def _graph_design_warning_entries(
    feedback: Dict[str, Any] | None,
) -> List[Dict[str, Any]]:
    """Convert structured graph-design feedback into manifest warnings."""

    if not isinstance(feedback, dict):
        return []

    warnings: List[Dict[str, Any]] = []
    validation_errors = list(feedback.get("validation_errors") or [])
    advisory_warnings = list(feedback.get("warnings") or [])

    if feedback.get("fallback_used"):
        warnings.append(
            {
                "code": "graph_design_fallback",
                "phase": "graph_design",
                "message": feedback.get("fallback_reason")
                or "Graph design used a deterministic fallback workflow.",
                "validation_errors": validation_errors,
                "warnings": advisory_warnings,
            }
        )

    if validation_errors:
        warnings.append(
            {
                "code": "graph_design_validation",
                "phase": "graph_design",
                "message": "Graph design reported validation issues.",
                "validation_errors": validation_errors,
                "warnings": advisory_warnings,
            }
        )

    return warnings


def _notebook_composition_warning_entries(
    feedback: Dict[str, Any] | None,
) -> List[Dict[str, Any]]:
    """Convert notebook-composition feedback into manifest warnings."""

    if not isinstance(feedback, dict):
        return []

    if not feedback.get("fallback_used"):
        return []

    advisory_warnings = list(feedback.get("warnings") or [])
    fallback_events = list(feedback.get("fallback_events") or [])
    return [
        {
            "code": "notebook_composition_fallback",
            "phase": "notebook_assembly",
            "message": (
                advisory_warnings[0]
                if advisory_warnings
                else "Notebook composition used deterministic fallback content."
            ),
            "warnings": advisory_warnings,
            "fallback_events": fallback_events,
        }
    ]


def _tool_planning_warning_entries(
    feedback: Dict[str, Any] | None,
) -> List[Dict[str, Any]]:
    """Convert tool-planning feedback into manifest warnings."""

    if not isinstance(feedback, dict):
        return []

    warnings: List[Dict[str, Any]] = []
    advisory_warnings = list(feedback.get("warnings") or [])
    unresolved_tools = list(feedback.get("unresolved_tools") or [])
    validation_errors = list(feedback.get("validation_errors") or [])
    environment_notes = list(feedback.get("environment_notes") or [])
    dependency_conflicts = list(feedback.get("dependency_conflicts") or [])

    if feedback.get("fallback_used"):
        warnings.append(
            {
                "code": "tool_planning_fallback",
                "phase": "tool_planning",
                "message": feedback.get("fallback_reason")
                or "Tool planning used heuristic fallback inference.",
                "warnings": advisory_warnings,
                "unresolved_tools": unresolved_tools,
            }
        )

    if validation_errors or unresolved_tools:
        warnings.append(
            {
                "code": "tool_planning_validation",
                "phase": "tool_planning",
                "message": "Tool planning reported validation issues.",
                "validation_errors": validation_errors,
                "unresolved_tools": unresolved_tools,
                "warnings": advisory_warnings,
            }
        )

    if environment_notes:
        warnings.append(
            {
                "code": "tool_planning_environment",
                "phase": "tool_planning",
                "message": "Tool planning reported environment considerations.",
                "environment_notes": environment_notes,
                "warnings": advisory_warnings,
            }
        )

    if dependency_conflicts:
        warnings.append(
            {
                "code": "tool_planning_dependency",
                "phase": "tool_planning",
                "message": "Tool planning reported dependency conflicts or gaps.",
                "dependency_conflicts": dependency_conflicts,
                "warnings": advisory_warnings,
            }
        )

    return warnings


def _qa_repair_warning_entries(
    feedback: Dict[str, Any] | None,
    reports: List[Dict[str, Any]] | None,
    qa_summary: Dict[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    """Convert structured QA/repair feedback into manifest warnings."""

    feedback = feedback if isinstance(feedback, dict) else {}
    reports = reports if isinstance(reports, list) else []
    qa_summary = (
        qa_summary if isinstance(qa_summary, dict) else build_qa_summary(reports)
    )
    counts = qa_summary.get("counts") or {}
    findings = list(qa_summary.get("findings") or [])

    severe_reports = [
        report
        for report in reports
        if not report.get("passed", True) and report.get("severity") == "error"
    ]
    unresolved_failures = list(feedback.get("unrepaired_failures") or [])
    if not unresolved_failures:
        unresolved_failures = [
            f"{report.get('check_name', 'QA Check')}: {report.get('message', '')}".strip()
            for report in severe_reports
        ]

    next_steps = list(feedback.get("next_steps") or [])
    warnings = list(feedback.get("warnings") or [])
    warning_entries: List[Dict[str, Any]] = []

    if unresolved_failures:
        blocking_message = next(
            (
                warning
                for warning in warnings
                if str(warning).startswith("Blocking QA issues")
            ),
            "Blocking QA issues remain after validation or repair.",
        )
        warning_entries.append(
            {
                "code": "qa_validation_failed",
                "phase": "qa",
                "message": blocking_message,
                "unrepaired_failures": unresolved_failures,
                "next_steps": next_steps,
                "repair_attempts": int(feedback.get("repair_attempts") or 0),
                "findings": [
                    finding
                    for finding in findings
                    if finding.get("classification") == "blocking"
                ],
            }
        )

    if counts.get("non_blocking", 0) or counts.get("informational", 0):
        warning_entries.append(
            {
                "code": "qa_advisories",
                "phase": "qa",
                "message": (
                    "Generation completed with non-blocking QA advisories; "
                    "artifacts remain usable."
                ),
                "artifacts_usable": qa_summary.get("artifacts_usable", True),
                "counts": counts,
                "findings": [
                    finding
                    for finding in findings
                    if finding.get("classification") != "blocking"
                ],
            }
        )

    if feedback.get("rollback_used"):
        warning_entries.append(
            {
                "code": "qa_repair_rollback",
                "phase": "repair",
                "message": "A repair rollback preserved the previous notebook snapshot.",
                "next_steps": next_steps,
                "repair_attempts": int(feedback.get("repair_attempts") or 0),
            }
        )

    return warning_entries


class _PhaseTracker:
    """Track structured phase telemetry across generation and export steps."""

    def __init__(self, progress_callback: Any | None = None) -> None:
        self.progress_callback = progress_callback
        self._active: Dict[str, tuple[float, str]] = {}
        self.summary: List[Dict[str, Any]] = []

    def _emit_progress(
        self,
        phase: str,
        percentage: int,
        message: str,
        *,
        status: str = "running",
        event: str = "progress",
        details: Dict[str, Any] | None = None,
    ) -> None:
        if not self.progress_callback:
            return

        payload = {
            "event": event,
            "phase": phase,
            "node": phase,
            "percentage": min(100, max(0, percentage)),
            "message": message,
            "status": status,
        }
        if details:
            payload["details"] = details

        try:
            self.progress_callback(payload)
        except TypeError:
            self.progress_callback(phase, payload["percentage"], message)
        except Exception:
            logger.warning(
                "Progress callback failed for phase=%s percentage=%s",
                phase,
                percentage,
                exc_info=True,
            )

    def _log_phase(
        self,
        phase: str,
        status: str,
        message: str,
        *,
        duration_ms: int = 0,
        details: Dict[str, Any] | None = None,
    ) -> None:
        logger.info(
            "Generation phase %s: %s",
            status,
            phase,
            extra={
                "phase": phase,
                "status": status,
                "duration_ms": duration_ms,
                "phase_message": message,
                "phase_details": details or {},
            },
        )

    def start(
        self,
        phase: str,
        message: str,
        *,
        percentage: int | None = None,
        details: Dict[str, Any] | None = None,
    ) -> None:
        started_at = _utc_now_iso()
        self._active[phase] = (perf_counter(), started_at)
        self._log_phase(phase, "started", message, details=details)
        if percentage is not None:
            self._emit_progress(
                phase,
                percentage,
                message,
                status="running",
                details=details,
            )

    def finish(
        self,
        phase: str,
        message: str,
        *,
        percentage: int | None = None,
        status: str = "completed",
        details: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        timer_start, started_at = self._active.pop(
            phase, (perf_counter(), _utc_now_iso())
        )
        duration_ms = int((perf_counter() - timer_start) * 1000)
        finished_at = _utc_now_iso()
        entry = {
            "phase": phase,
            "status": status,
            "message": message,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": duration_ms,
            "details": details or {},
        }
        self.summary.append(entry)
        self._log_phase(
            phase,
            status,
            message,
            duration_ms=duration_ms,
            details=details,
        )
        if percentage is not None:
            event_type = "log" if status == "warning" else "progress"
            self._emit_progress(
                phase,
                percentage,
                message,
                status=status,
                event=event_type,
                details=details,
            )
        return entry


def _infer_stub_architecture(prompt: str) -> tuple[str, str]:
    """Lightweight heuristic to pick an architecture in stub mode."""

    text = prompt.lower()
    if any(keyword in text for keyword in ["deepagents", "deep agents", "deep agent"]):
        return (
            "deepagents",
            "Deep Agents pattern selected based on explicit Deep Agents intent in the prompt.",
        )
    if "autoagent" in text or "auto agent" in text:
        return (
            "autoagent",
            "AutoAgent pattern selected based on explicit AutoAgent intent in the prompt.",
        )
    if any(
        keyword in text for keyword in ["delegate", "supervisor", "team", "subagent"]
    ):
        return (
            "subagents",
            "Subagents pattern selected based on collaborative/delegation cues in the prompt.",
        )
    if any(keyword in text for keyword in ["hybrid", "combined", "mix", "multi-stage"]):
        return (
            "hybrid",
            "Hybrid pattern selected for mixed or multi-stage requirements detected in the prompt.",
        )
    if any(
        keyword in text
        for keyword in ["router", "route", "triage", "dispatch", "classification"]
    ):
        return (
            "router",
            "Router pattern selected for routing/triage style requests in the prompt.",
        )
    return (
        "router",
        "Router pattern selected as a sensible default for general workflows.",
    )


def _load_patterns() -> tuple[Any, Any, Any, Any, Any]:
    """Import pattern generators lazily to preserve minimal installs."""
    patterns_module = require_optional_module(
        "langgraph_system_generator.patterns",
        feature="Stub artifact generation",
        extra="full",
    )
    return (
        patterns_module.RouterPattern,
        patterns_module.SubagentsPattern,
        patterns_module.HybridPattern,
        patterns_module.AutoAgentPattern,
        patterns_module.DeepAgentsPattern,
    )


def _load_generator_graph() -> Any:
    """Import the live generator graph lazily."""
    graph_module = require_optional_module(
        "langgraph_system_generator.generator.graph",
        feature="Live generation",
        extra="full",
    )
    return graph_module.create_generator_graph


def _build_stub_result(
    prompt: str,
    agent_type: str | None = None,
    *,
    requirements_messages: List[Dict[str, str]] | None = None,
) -> Dict[str, Any]:
    """Create a deterministic, offline-friendly generation result."""
    (
        RouterPattern,
        SubagentsPattern,
        HybridPattern,
        AutoAgentPattern,
        DeepAgentsPattern,
    ) = _load_patterns()
    architecture_registry = get_default_architecture_registry()
    graph_design_registry = get_graph_design_registry()

    normalized_agent_type = normalize_agent_type(agent_type)
    if normalized_agent_type in SUPPORTED_AGENT_TYPES:
        architecture_type = normalized_agent_type
        _, secondary_patterns = architecture_registry.normalize_patterns(
            architecture_type
        )
        justification = (
            f"{normalized_agent_type.title()} pattern selected from the requested "
            "agent_type override."
        )
        architecture_feedback = ArchitectureFeedback(
            confidence=1.0,
            tradeoffs=[
                "Selection was forced by request-scoped agent_type override; heuristic ranking was skipped."
            ],
            docs_considered=[],
        )
    else:
        architecture_type, justification = _infer_stub_architecture(prompt)
        _, secondary_patterns = architecture_registry.normalize_patterns(
            architecture_type
        )
        architecture_feedback = ArchitectureFeedback(
            confidence=0.45,
            tradeoffs=[
                "Stub mode uses heuristic architecture inference instead of live architecture ranking."
            ],
            docs_considered=[],
        )

    constraints = [
        Constraint(type="goal", value=f"Deliver a notebook for: {prompt}", priority=5),
        Constraint(
            type="environment",
            value="Designed to run in Jupyter/Colab without extra setup",
            priority=3,
        ),
    ]

    plan = NotebookPlan(
        title=f"LangGraph Workflow: {prompt[:48]}",
        sections=[
            "Setup",
            "State Definition",
            "Tools",
            "Nodes",
            "Build Graph",
            "Execution",
        ],
        cell_count_estimate=12,
        patterns_used=[architecture_type],
        architecture_type=architecture_type,
    )

    graph_registration = graph_design_registry.get(architecture_type)
    operation_router = requests_operation_router(
        prompt, architecture_type, requirements_messages=requirements_messages or []
    )
    graph_design = (
        design_operation_router()
        if operation_router
        else normalize_graph_design(
            graph_registration.fallback_builder(
                architecture={
                    "architecture_type": architecture_type,
                    "selected_patterns": {
                        "primary": architecture_type,
                        "secondary": secondary_patterns,
                    },
                },
                constraints=constraints,
            ),
            architecture_type,
            graph_registration,
        )
    )
    graph_design_issues = validate_graph_design(graph_design, graph_registration)
    graph_design_errors = graph_design_issue_messages(
        graph_design_issues, severity="error"
    )
    graph_design_warnings = graph_design_issue_messages(
        graph_design_issues, severity="warning"
    )
    if graph_design_errors:
        raise GenerationError(
            "Stub graph design produced an invalid workflow and could not be exported safely.",
            code="stub_graph_design_invalid",
            phase="graph_design",
            hint="Inspect the graph design fallback builder or registration for this architecture.",
            details={
                "architecture_type": architecture_type,
                "validation_errors": graph_design_errors,
            },
            status_code=500,
        )
    graph_exports = (
        graph_design.exports
        if operation_router
        else build_graph_exports(
            graph_design,
            graph_registration,
            graph_design_issues,
            graph_design_warnings,
        )
    )
    graph_design_feedback = (
        graph_design.feedback
        if operation_router
        else GraphDesignFeedback(
            fallback_used=False,
            validation_errors=graph_design_errors,
            warnings=graph_design_warnings,
            validation_issues=graph_design_issues,
            composition_strategy=graph_registration.composition_strategy,
        )
    )
    workflow_design = graph_design.to_workflow_design_payload()
    workflow_design["selected_patterns"] = {
        "primary": architecture_type,
        "secondary": secondary_patterns,
    }
    operation_composition = (
        compose_operation_router(plan, workflow_design) if operation_router else None
    )

    cells: List[CellSpec] = [
        CellSpec(
            cell_type="markdown",
            content=f"# {plan.title}\nGenerated by LangGraph Notebook Foundry",
            section="intro",
        ),
        CellSpec(
            cell_type="code",
            content='!pip install -q langgraph "langchain-openai>=1.7.2,<2.0.0"',
            section="setup",
        ),
    ]
    if architecture_type == "deepagents":
        cells.append(
            CellSpec(
                cell_type="markdown",
                content=(
                    "### Optional Deep Agents SDK\n\n"
                    "This stub notebook stays runnable without installing "
                    "`deepagents`. To exercise the live Deep Agents harness, install "
                    "the optional SDK manually with "
                    "`python -m pip install deepagents` and configure provider "
                    "credentials such as `OPENAI_API_KEY`."
                ),
                section="setup",
            )
        )

    if operation_composition:
        cells = operation_composition.cells
        plan.cell_count_estimate = len(cells)
    elif architecture_type == "router":
        routes = ["search", "analyze", "summarize"]
        route_purposes = {
            "search": "Search for information",
            "analyze": "Analyze data and identify patterns",
            "summarize": "Condense content into summaries",
            "fallback": "Handle general, unsupported, or unclear requests safely.",
        }

        # State
        cells.append(
            CellSpec(
                cell_type="code",
                content=RouterPattern.generate_state_code(),
                section="state_definition",
            )
        )

        # Router node
        cells.append(
            CellSpec(
                cell_type="code",
                content=RouterPattern.generate_router_node_code(routes),
                section="nodes",
            )
        )

        # Route nodes
        for route in [*routes, "fallback"]:
            cells.append(
                CellSpec(
                    cell_type="code",
                    content=RouterPattern.generate_route_node_code(
                        route, route_purposes[route]
                    ),
                    section="nodes",
                )
            )

        # Graph
        cells.append(
            CellSpec(
                cell_type="code",
                content=RouterPattern.generate_graph_code(routes),
                section="graph",
            )
        )

    elif architecture_type == "subagents":
        subagents = ["researcher", "writer", "reviewer"]
        descriptions = {
            "researcher": "Gathers information",
            "writer": "Drafts content",
            "reviewer": "Reviews content",
        }

        # State
        cells.append(
            CellSpec(
                cell_type="code",
                content=SubagentsPattern.generate_state_code(),
                section="state_definition",
            )
        )

        # Supervisor
        cells.append(
            CellSpec(
                cell_type="code",
                content=SubagentsPattern.generate_supervisor_code(
                    subagents, descriptions
                ),
                section="nodes",
            )
        )

        # Subagents
        for agent in subagents:
            cells.append(
                CellSpec(
                    cell_type="code",
                    content=SubagentsPattern.generate_subagent_code(
                        agent, descriptions[agent]
                    ),
                    section="nodes",
                )
            )

        # Graph
        cells.append(
            CellSpec(
                cell_type="code",
                content=SubagentsPattern.generate_graph_code(subagents),
                section="graph",
            )
        )
    elif architecture_type == "hybrid":
        direct_specialists = ["specialist_1"]
        team_workers = ["researcher", "reviewer"]
        direct_descriptions = {
            "specialist_1": "Handle direct specialist work without team coordination",
        }
        worker_descriptions = {
            "researcher": "Gather supporting information",
            "reviewer": "Review worker output before finishing",
        }

        cells.append(
            CellSpec(
                cell_type="code",
                content=HybridPattern.generate_state_code(),
                section="state_definition",
            )
        )
        cells.append(
            CellSpec(
                cell_type="code",
                content=HybridPattern.generate_router_node_code(direct_specialists),
                section="nodes",
            )
        )
        for specialist in direct_specialists:
            cells.append(
                CellSpec(
                    cell_type="code",
                    content=HybridPattern.generate_direct_specialist_code(
                        specialist,
                        direct_descriptions[specialist],
                    ),
                    section="nodes",
                )
            )
        cells.append(
            CellSpec(
                cell_type="code",
                content=HybridPattern.generate_supervisor_code(
                    team_workers,
                    worker_descriptions,
                ),
                section="nodes",
            )
        )
        for worker in team_workers:
            cells.append(
                CellSpec(
                    cell_type="code",
                    content=HybridPattern.generate_worker_code(
                        worker,
                        worker_descriptions[worker],
                    ),
                    section="nodes",
                )
            )
        cells.append(
            CellSpec(
                cell_type="code",
                content=HybridPattern.generate_graph_code(
                    direct_specialists,
                    team_workers,
                ),
                section="graph",
            )
        )
    elif architecture_type == "autoagent":
        workers = ["planner", "executor", "critic"]
        worker_descriptions = {
            "planner": "Breaks goals into concrete execution steps",
            "executor": "Implements and runs the selected action plan",
            "critic": "Reviews output quality and requests refinements when needed",
        }

        cells.append(
            CellSpec(
                cell_type="code",
                content=AutoAgentPattern.generate_state_code(),
                section="state_definition",
            )
        )

        cells.append(
            CellSpec(
                cell_type="code",
                content=AutoAgentPattern.generate_coordinator_code(
                    workers, worker_descriptions
                ),
                section="nodes",
            )
        )

        for worker in workers:
            cells.append(
                CellSpec(
                    cell_type="code",
                    content=AutoAgentPattern.generate_worker_code(
                        worker, worker_descriptions[worker]
                    ),
                    section="nodes",
                )
            )

        cells.append(
            CellSpec(
                cell_type="code",
                content=AutoAgentPattern.generate_graph_code(workers),
                section="graph",
            )
        )
    elif architecture_type == "deepagents":
        cells.append(
            CellSpec(
                cell_type="markdown",
                content=DeepAgentsPattern.generate_overview_markdown(),
                section="nodes",
            )
        )
        cells.append(
            CellSpec(
                cell_type="code",
                content=DeepAgentsPattern.generate_state_code(),
                section="state_definition",
            )
        )
        cells.append(
            CellSpec(
                cell_type="code",
                content=DeepAgentsPattern.generate_agent_node_code(
                    ["researcher", "critic"]
                ),
                section="nodes",
            )
        )
        cells.append(
            CellSpec(
                cell_type="code",
                content=DeepAgentsPattern.generate_graph_code(),
                section="graph",
            )
        )
        cells.append(
            CellSpec(
                cell_type="code",
                content=DeepAgentsPattern.generate_execution_code(),
                section="execution",
            )
        )
    else:
        cells.append(
            CellSpec(
                cell_type="code",
                content="from langgraph.graph import StateGraph\n\n# Define your workflow here",
                section="graph",
            )
        )

    intent = normalize_generation_intent(prompt, requirements_messages, requested_architecture=normalized_agent_type if normalized_agent_type in SUPPORTED_AGENT_TYPES else None)
    return {
        "generation_intent": intent,
        "constraints": constraints,
        "requirements_feedback": RequirementsFeedback(
            fallback_used=False,
            available_constraint_types=_available_constraint_types(),
        ),
        "architecture_feedback": architecture_feedback,
        "graph_design_feedback": graph_design_feedback,
        "graph_exports": graph_exports,
        "tool_planning_feedback": ToolPlanningFeedback(
            fallback_used=False,
            available_tool_ids=_available_tool_ids(),
        ),
        "notebook_composition_feedback": (
            operation_composition.feedback
            if operation_composition
            else NotebookCompositionFeedback(
                fallback_used=False,
                resolved_model=settings.default_model,
                resolved_api_base=None,
                resolved_max_iterations=settings.notebook_composer_default_max_iterations,
                sections_built=["intro", "install", "state", "nodes", "graph"],
            )
        ),
        "notebook_dependency_plan": (
            operation_composition.dependency_plan
            if operation_composition
            else NotebookDependencyPlan(
                packages=["langgraph", "langchain-openai>=1.7.2,<2.0.0"],
                install_commands=[
                    'python -m pip install -q langgraph "langchain-openai>=1.7.2,<2.0.0"'
                ],
                runtime_notes=[
                    "Stub mode emits a deterministic dependency plan for the generated notebook.",
                    *(
                        [
                            (
                                "Deep Agents cells run in deterministic fallback mode when "
                                "the optional deepagents SDK is unavailable; install it "
                                "manually with `python -m pip install deepagents` only for "
                                "live execution."
                            )
                        ]
                        if architecture_type == "deepagents"
                        else []
                    ),
                ],
                provider_env_vars=["OPENAI_API_KEY"],
            )
        ),
        "qa_repair_feedback": QARepairFeedback(),
        "selected_patterns": {
            "primary": architecture_type,
            "secondary": secondary_patterns,
        },
        "docs_context": [],
        "docs_retrieval_feedback": DocsRetrievalFeedback(
            attempted_sources=[],
            source_statuses={},
            used_sources=[],
            fallback_used=False,
            warnings=[
                "Shortcut generation path used static repo context facts; live docs retrieval is not required for stub mode."
            ],
        ),
        "generation_context_pack": _build_cli_context_pack(
            prompt,
            architecture_type=architecture_type,
            generation_mode="stub",
            generation_intent=intent,
        ),
        "notebook_plan": plan,
        "architecture_type": plan.architecture_type,
        "architecture_justification": justification,
        "generation_config": None,
        "generation_mode": "stub",
        "workflow_design": workflow_design,
        "tools_plan": [],
        "generated_cells": cells,
        "qa_reports": [],
        "qa_history": [],
        "repair_attempts": 0,
        "qa_summary": build_qa_summary([]),
        "artifacts_manifest": {},
        "generation_complete": True,
        "error_message": None,
    }


async def generate_artifacts(
    prompt: str,
    *,
    output_dir: str | Path,
    mode: GenerationMode = "stub",
    formats: List[str] | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    agent_type: str | None = None,
    custom_endpoint: str | None = None,
    endpoint_policy: EndpointPolicy = "local",
    requirements_messages: List[Dict[str, str]] | None = None,
    progress_callback: Any | None = None,
) -> GenerationArtifacts:
    """Generate notebook artifacts either in stub or live mode.

    Stub mode produces deterministic outputs without external API calls.
    Live mode invokes the generator graph and requires configured LLM credentials.

    Args:
        prompt: User prompt describing the desired system
        output_dir: Directory to write generation artifacts
        mode: Generation mode ('stub' or 'live')
        formats: List of output formats to generate (ipynb, html, markdown, pdf, docx, zip).
                 If None or empty, generates all formats.
        model: LLM model to use (optional, uses default if not specified)
        temperature: Temperature for LLM sampling (0.0-2.0, optional)
        max_tokens: Maximum tokens for LLM response (optional)
        reasoning_effort: Optional reasoning effort for recognized OpenAI models
        agent_type: Type of agent architecture (optional, auto-detected if not specified)
        custom_endpoint: Custom API endpoint URL (optional)
        requirements_messages: Optional dialog turns for iterative requirements refinement.
        progress_callback: Optional callback function(node, percentage, message) for progress tracking
    """

    review_policy = snapshot_review_policy(settings)
    binding = authorize_endpoint(custom_endpoint, endpoint_policy)
    model = normalize_optional_string(model)
    if custom_endpoint and not model:
        raise GenerationError(
            "Custom endpoints require an explicit model.",
            code="model_required",
            status_code=400,
        )
    resolved_model = model
    if mode == "live":
        resolved_model = resolve_live_model(
            model, default_model=settings.default_model, provider_id=binding.provider_id
        )
    validate_generation_options(
        resolved_model or resolve_live_model(
            None, default_model=settings.default_model, provider_id=binding.provider_id
        ),
        provider_id=binding.provider_id,
        reasoning_effort=reasoning_effort, max_tokens=max_tokens,
    )
    if mode == "live":
        binding.credential()

    require_optional_module(
        "langgraph_system_generator.notebook.composer",
        feature="Artifact generation",
        extra="full",
    )
    require_optional_module(
        "langgraph_system_generator.notebook.exporters",
        feature="Artifact generation",
        extra="full",
    )

    from langgraph_system_generator.notebook.composer import NotebookComposer
    from langgraph_system_generator.notebook.exporters import NotebookExporter

    generation_config = GenerationConfig(
        model=resolved_model,
        temperature=temperature,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        api_base=binding.base_url if custom_endpoint else None,
        endpoint_policy=binding.policy,
        agent_type=agent_type,
    )

    tracker = _PhaseTracker(progress_callback)
    base_output = Path(
        os.path.realpath(os.fspath(constants_module._compute_base_output()))
    )
    base_output_real = os.path.realpath(os.fspath(base_output))
    requested_output = os.fspath(output_dir)
    requested_path = Path(requested_output)
    if requested_path.is_absolute():
        target_real = os.path.realpath(requested_output)
    else:
        normalized_requested = os.path.normpath(requested_output)
        if normalized_requested in ("", "."):
            target_real = base_output_real
        else:
            if (
                normalized_requested.startswith("..")
                or f"{os.sep}.." in normalized_requested
            ):
                raise ValueError(
                    "output_dir must reside within the configured base output directory."
                )
            target_real = os.path.realpath(
                os.path.join(base_output_real, normalized_requested)
            )
    try:
        if os.path.commonpath([base_output_real, target_real]) != base_output_real:
            raise ValueError(
                "output_dir must reside within the configured base output directory."
            )
    except ValueError as exc:
        raise ValueError(
            "output_dir must reside within the configured base output directory."
        ) from exc
    os.makedirs(target_real, exist_ok=True)
    target = Path(target_real)

    tracker.start("init", "Initializing generation...", percentage=5)
    tracker.finish(
        "init",
        "Generation initialized.",
        percentage=10,
        details={"mode": mode},
    )

    if mode == "live":
        create_generator_graph = _load_generator_graph()
        from langgraph_system_generator.generator.agents._llm import llm_transport_scope

        tracker.start("graph_init", "Creating generator graph...", percentage=12)
        graph = create_generator_graph()
        tracker.finish("graph_init", "Generator graph created.", percentage=15)
        tracker.start("graph_invoke", "Invoking generator graph...", percentage=18)
        try:
            async with llm_transport_scope():
                result = await graph.ainvoke(
                    _default_state(
                        prompt,
                        generation_config,
                        generation_mode="live",
                        requirements_messages=requirements_messages,
                    )
                    | {"semantic_review_policy": review_policy},
                    config={
                        "recursion_limit": max(
                            25, 14 + 3 * max(0, settings.max_repair_attempts)
                        )
                    },
                )
        except GenerationError as exc:
            exc.details.setdefault(
                "generation_outcome",
                derive_generation_outcome(pipeline="failed").model_dump(mode="json"),
            )
            raise
        except Exception as exc:  # noqa: BLE001 - sanitize public generation boundary
            cause = exc.__cause__
            if isinstance(cause, GenerationError):
                cause.details.setdefault(
                    "generation_outcome",
                    derive_generation_outcome(pipeline="failed").model_dump(
                        mode="json"
                    ),
                )
                raise cause from None
            raise GenerationError(
                "Live generation failed.",
                code="live_generation_failed",
                phase="graph_invoke",
                details={
                    "error_type": type(exc).__name__,
                    "generation_outcome": derive_generation_outcome(
                        pipeline="failed"
                    ).model_dump(mode="json"),
                },
            ) from None
        tracker.finish("graph_invoke", "Generator graph completed.", percentage=60)
    else:
        tracker.start("stub_build", "Building stub result...", percentage=30)
        if requirements_messages:
            result = _build_stub_result(
                prompt,
                agent_type=agent_type,
                requirements_messages=requirements_messages,
            )
        else:
            result = _build_stub_result(prompt, agent_type=agent_type)
        tracker.finish("stub_build", "Stub generation complete.", percentage=60)

    tracker.start("serialize", "Serializing generation results...", percentage=62)
    serialized = _serialize(result)
    serialized.pop("semantic_review_policy", None)
    # Stage contexts contain prompt excerpts. Public results use the graph's projection.
    serialized.pop("stage_contexts", None)
    if serialized.get("semantic_review_feedback") is None:
        serialized.pop("semantic_review_feedback", None)
    if mode == "stub" and review_policy.mode == "advisory":
        feedback = skipped_review_feedback(
            dict(result, generation_mode="stub", semantic_review_policy=review_policy)
        )
        serialized["semantic_review_feedback"] = _serialize(feedback)
    if (
        not serialized.get("generated_cells")
        or serialized.get("generation_complete") is not True
    ):
        failure = derive_generation_outcome(
            serialized.get("qa_reports") or [],
            pipeline="failed",
            has_cells=bool(serialized.get("generated_cells")),
            artifacts_available=False,
        )
        raise GenerationError(
            "Generation did not return a completed notebook candidate.",
            code="generation_incomplete",
            phase="serialize",
            details={"generation_outcome": failure.model_dump(mode="json")},
            status_code=422,
        )
    tracker.finish("serialize", "Serialized generation results.", percentage=64)
    architecture_type = resolve_architecture_type(
        serialized.get("architecture_type"),
        serialized.get("selected_patterns") or {},
    )

    plan_title = (
        serialized.get("notebook_plan", {}).get("title") or "Generated Notebook"
    )
    requirements_feedback = serialized.get("requirements_feedback") or {}
    architecture_feedback = serialized.get("architecture_feedback") or {}
    graph_design_feedback = serialized.get("graph_design_feedback") or {}
    graph_exports = serialized.get("graph_exports") or {}
    tool_planning_feedback = serialized.get("tool_planning_feedback") or {}
    generation_context_pack = serialized.get("generation_context_pack") or (
        _build_cli_context_pack(
            prompt,
            architecture_type=architecture_type,
            generation_mode=mode,
        ).model_dump()
    )
    generation_context_pack = project_context_pack(generation_context_pack)
    intent_projection = project_generation_intent(serialized.get("generation_intent"))
    # The public result, like the manifest, contains only the safe projection.
    serialized["generation_intent"] = intent_projection
    serialized["generation_context_pack"] = generation_context_pack
    notebook_composition_feedback = (
        serialized.get("notebook_composition_feedback") or {}
    )
    notebook_dependency_plan = serialized.get("notebook_dependency_plan") or {}
    qa_repair_feedback = serialized.get("qa_repair_feedback") or {}
    qa_reports = serialized.get("qa_reports") or []
    serialized_qa_reports = [serialize_qa_report(report) for report in qa_reports]
    outcome_arguments: dict[str, Any] = {
        "candidate_sha256": candidate_id(serialized["generated_cells"]),
        "pipeline": "completed",
        "has_cells": True,
        "repair_attempts": int(serialized.get("repair_attempts", 0)),
        "max_repair_attempts": max(0, settings.max_repair_attempts),
        "rollback_used": bool(qa_repair_feedback.get("rollback_used")),
    }
    generation_outcome = derive_generation_outcome(
        serialized_qa_reports, **outcome_arguments
    )
    semantic_feedback = serialized.get("semantic_review_feedback") or (
        serialized.get("qa_summary") or {}
    ).get("semantic_review")
    serialized["generated_cells"] = _serialize(
        with_outcome_summary(
            serialized["generated_cells"],
            generation_outcome,
            serialized_qa_reports,
            semantic_review=semantic_feedback,
        )
    )
    qa_summary = build_qa_summary(
        serialized_qa_reports, generation_outcome, semantic_review=semantic_feedback
    )
    tool_contract_summary = build_tool_contract_summary(
        serialized.get("tools_plan") or [],
        graph_exports,
        serialized_qa_reports,
        candidate_sha256=outcome_arguments["candidate_sha256"],
        required_contract=(serialized.get("workflow_design") or {}).get("tool_data_contract"),
    )
    graph_manifest = serialized.get("artifacts_manifest") or {}
    stage_evidence = {
        key: graph_manifest[key]
        for key in ("stage_documentation", "stage_handoffs", "stage_handoff_checks")
        if key in graph_manifest
    }

    manifest: Dict[str, Any] = {
        "prompt": prompt,
        "mode": mode,
        "architecture_type": architecture_type,
        "cell_count": 0,
        "cell_count_source": "no_notebook",
        "generated_cell_spec_count": len(serialized.get("generated_cells", []) or []),
        "plan_title": plan_title,
        "generation_intent": intent_projection,
        "requirements_feedback": requirements_feedback,
        "architecture_feedback": architecture_feedback,
        "graph_design_feedback": graph_design_feedback,
        "graph_exports": graph_exports,
        "tool_planning_feedback": tool_planning_feedback,
        "tool_contract_summary": tool_contract_summary,
        "generation_context_pack": generation_context_pack,
        **stage_evidence,
        "notebook_composition_feedback": notebook_composition_feedback,
        "notebook_dependency_plan": notebook_dependency_plan,
        "qa_repair_feedback": qa_repair_feedback,
        "qa_reports": serialized_qa_reports,
        "qa_summary": qa_summary,
        "generation_outcome": generation_outcome.model_dump(mode="json"),
        "warnings": [
            *_requirements_warning_entries(requirements_feedback),
            *_architecture_warning_entries(architecture_feedback),
            *_graph_design_warning_entries(graph_design_feedback),
            *_tool_planning_warning_entries(tool_planning_feedback),
            *_notebook_composition_warning_entries(notebook_composition_feedback),
            *_qa_repair_warning_entries(
                qa_repair_feedback,
                serialized_qa_reports,
                qa_summary,
            ),
        ],
        "export_results": {},
    }

    # Persist request metadata for reproducibility and downstream consumers.
    if model:
        manifest["model"] = model
    if temperature is not None:
        manifest["temperature"] = temperature
    if max_tokens is not None:
        manifest["max_tokens"] = max_tokens
    if reasoning_effort is not None:
        manifest["reasoning_effort"] = reasoning_effort
    if agent_type:
        manifest["agent_type"] = agent_type
    manifest["llm_provider"] = binding.provider_id
    manifest["endpoint_policy"] = binding.policy

    # Persist helpful artifacts for downstream consumers
    plan = serialized.get("notebook_plan")
    if plan:
        plan_path = target / "notebook_plan.json"
        _write_json(plan_path, plan)
        manifest["plan_path"] = str(plan_path)

    cells = serialized.get("generated_cells")
    if isinstance(cells, list):
        cells_path = target / "generated_cells.json"
        _write_json(cells_path, cells)
        manifest["cells_path"] = str(cells_path)

    default_formats = ["ipynb", "html", "markdown", "docx", "zip"]
    requested_formats = list(formats or default_formats)
    explicit_request = bool(formats)

    if cells:
        tracker.start("compose", "Composing notebook...", percentage=65)
        cell_specs = [CellSpec(**cell) for cell in cells]
        composer = NotebookComposer(colab_friendly=True)
        notebook = composer.build_notebook(cell_specs, ensure_minimum_sections=True)
        manifest["cell_count"] = len(notebook.cells)
        manifest["cell_count_source"] = "serialized_notebook"
        manifest["generated_cell_spec_count"] = len(cell_specs)
        tracker.finish(
            "compose",
            "Notebook composed successfully.",
            percentage=70,
            details={
                "generated_cell_spec_count": len(cell_specs),
                "serialized_notebook_cell_count": len(notebook.cells),
            },
        )

        exporter = NotebookExporter()
        ipynb_path: Path | None = None

        def _record_export_success(
            format_name: str,
            phase: str,
            *,
            path: Path,
            manifest_key: str,
            percentage: int,
        ) -> None:
            manifest[manifest_key] = str(path)
            manifest["export_results"][format_name] = {
                "requested": explicit_request and format_name in requested_formats,
                "status": "completed",
                "path": str(path),
            }
            tracker.finish(
                phase,
                f"{format_name.upper()} export completed.",
                percentage=percentage,
                details={"format": format_name, "path": str(path)},
            )

        def _handle_export_failure(
            format_name: str,
            phase: str,
            exc: Exception,
            *,
            percentage: int,
        ) -> None:
            error = _normalize_generation_error(
                exc,
                phase=phase,
                default_code="requested_export_failed",
                default_status_code=500,
            )
            requested = explicit_request and format_name in requested_formats
            manifest["export_results"][format_name] = {
                "requested": requested,
                "status": "failed",
                "path": None,
                "error": error.to_payload(),
            }
            manifest[f"{format_name}_error"] = str(error)

            # PDF export remains best-effort because the webpdf toolchain depends on
            # host Playwright/browser support that is not guaranteed across environments.
            requested_is_fatal = requested and format_name != "pdf"

            if requested_is_fatal:
                tracker.finish(
                    phase,
                    str(error),
                    percentage=percentage,
                    status="failed",
                    details=error.to_payload(),
                )
                raise error

            manifest["warnings"].append(
                {
                    "code": error.code,
                    "phase": phase,
                    "format": format_name,
                    "message": str(error),
                    "hint": error.hint,
                }
            )
            tracker.finish(
                phase,
                f"{format_name.upper()} export unavailable; continuing with remaining exports.",
                percentage=percentage,
                status="warning",
                details=error.to_payload(),
            )

        if "ipynb" in requested_formats:
            phase = "export_ipynb"
            tracker.start(phase, "Exporting to Jupyter notebook...", percentage=72)
            try:
                ipynb_path = target / "notebook.ipynb"
                exporter.export_ipynb(notebook, ipynb_path)
                _record_export_success(
                    "ipynb",
                    phase,
                    path=ipynb_path,
                    manifest_key="notebook_path",
                    percentage=74,
                )
            except Exception as exc:
                _handle_export_failure("ipynb", phase, exc, percentage=74)

        if "html" in requested_formats:
            phase = "export_html"
            tracker.start(phase, "Exporting to HTML...", percentage=78)
            try:
                html_path = target / "notebook.html"
                exporter.export_to_html(notebook, html_path)
                _record_export_success(
                    "html",
                    phase,
                    path=html_path,
                    manifest_key="html_path",
                    percentage=80,
                )
            except Exception as exc:
                _handle_export_failure("html", phase, exc, percentage=80)

        if "markdown" in requested_formats:
            phase = "export_markdown"
            tracker.start(phase, "Exporting to Markdown...", percentage=81)
            try:
                markdown_path = target / "notebook.md"
                exporter.export_to_markdown(notebook, markdown_path)
                _record_export_success(
                    "markdown",
                    phase,
                    path=markdown_path,
                    manifest_key="markdown_path",
                    percentage=83,
                )
            except Exception as exc:
                _handle_export_failure("markdown", phase, exc, percentage=83)

        if "docx" in requested_formats:
            phase = "export_docx"
            tracker.start(phase, "Exporting to Word document...", percentage=84)
            try:
                docx_path = target / "notebook.docx"
                exporter.export_notebook_to_docx(notebook, docx_path, title=plan_title)
                _record_export_success(
                    "docx",
                    phase,
                    path=docx_path,
                    manifest_key="docx_path",
                    percentage=87,
                )
            except Exception as exc:
                _handle_export_failure("docx", phase, exc, percentage=87)

        if "pdf" in requested_formats:
            phase = "export_pdf"
            tracker.start(phase, "Exporting to PDF...", percentage=90)
            try:
                if ipynb_path is None:
                    ipynb_path = target / "notebook.ipynb"
                    exporter.export_ipynb(notebook, ipynb_path)
                    manifest["notebook_path"] = str(ipynb_path)
                    manifest["export_results"]["ipynb"] = {
                        "requested": False,
                        "status": "completed",
                        "path": str(ipynb_path),
                    }
                pdf_path = target / "notebook.pdf"
                exporter.export_to_pdf(ipynb_path, pdf_path, method="webpdf")
                _record_export_success(
                    "pdf",
                    phase,
                    path=pdf_path,
                    manifest_key="pdf_path",
                    percentage=92,
                )
            except Exception as exc:
                _handle_export_failure("pdf", phase, exc, percentage=92)

        if "zip" in requested_formats:
            phase = "export_zip"
            tracker.start(phase, "Creating ZIP archive...", percentage=95)
            try:
                extra_files = []
                if manifest.get("plan_path"):
                    extra_files.append(manifest["plan_path"])
                if manifest.get("cells_path"):
                    extra_files.append(manifest["cells_path"])
                for format_name, export_result in manifest["export_results"].items():
                    if export_result.get("status") == "completed" and export_result.get(
                        "path"
                    ):
                        if format_name not in {"ipynb", "zip"}:
                            extra_files.append(export_result["path"])

                zip_path = target / "notebook_bundle.zip"
                exporter.export_zip(notebook, zip_path, extra_files=extra_files)
                _record_export_success(
                    "zip",
                    phase,
                    path=zip_path,
                    manifest_key="zip_path",
                    percentage=97,
                )
            except Exception as exc:
                _handle_export_failure("zip", phase, exc, percentage=97)

    tracker.start("finalize", "Finalizing artifacts...", percentage=98)
    tracker.finish("finalize", "Artifacts finalized.", percentage=100)
    manifest["phase_summary"] = list(tracker.summary)
    manifest["artifact_contract"] = _build_artifact_contract(manifest, target)
    output_files_present = any(
        entry.get("exists") is True
        for entry in manifest["artifact_contract"]["standalone_files"]
    )
    generation_outcome = derive_generation_outcome(
        serialized_qa_reports,
        **outcome_arguments,
        artifacts_present=output_files_present,
        artifacts_available=output_files_present,
    )
    manifest["generation_outcome"] = generation_outcome.model_dump(mode="json")
    serialized["generation_outcome"] = manifest["generation_outcome"]
    serialized["qa_summary"] = qa_summary
    if serialized.get("artifacts_manifest"):
        serialized["artifacts_manifest"]["generation_outcome"] = manifest[
            "generation_outcome"
        ]
    manifest_path = target / "manifest.json"
    _write_json(manifest_path, manifest)

    return GenerationArtifacts(
        mode=mode,
        prompt=prompt,
        manifest=manifest,
        manifest_path=str(manifest_path),
        output_dir=str(target),
        result=serialized,
        generation_outcome=manifest["generation_outcome"],
    )


async def _handle_build_index(
    cache_path: str,
    store_path: str,
    use_openai: bool,
    chunk_size: int,
    chunk_overlap: int,
) -> str:
    """Build a documentation index from cached docs."""

    embeddings_module = require_optional_module(
        "langchain_community.embeddings",
        feature="Index building",
        extra="full",
    )
    indexer_module = require_optional_module(
        "langgraph_system_generator.rag.indexer",
        feature="Index building",
        extra="full",
    )
    cache = str(Path(cache_path).resolve())
    store = str(Path(store_path).resolve())
    embeddings = None if use_openai else embeddings_module.FakeEmbeddings(size=32)
    manager = await indexer_module.build_index_from_cache(
        cache_path=cache,
        store_path=store,
        embeddings=embeddings,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )
    return manager.store_path


def _run_generate(args: argparse.Namespace) -> int:
    try:
        artifacts = asyncio.run(
            generate_artifacts(
                args.prompt,
                output_dir=args.output,
                mode=args.mode,
                formats=args.formats,
                agent_type=args.agent_type,
                model=args.model,
                max_tokens=args.max_tokens,
                reasoning_effort=args.reasoning_effort,
                custom_endpoint=args.custom_endpoint,
            )
        )
    except GenerationError as exc:
        print(f"ERROR: Failed to generate artifacts: {exc}")
        if exc.hint:
            print(f"  Hint: {exc.hint}")
        return 1
    except OptionalDependencyError as exc:
        print(f"ERROR: Failed to generate artifacts: {exc}")
        if exc.hint:
            print(f"  Hint: {exc.hint}")
        return 1

    outcome = read_generation_outcome(artifacts["manifest"])
    labels = {
        "completed": "Generation completed; no known QA blockers",
        "advisories": "Generation completed with advisories",
        "blocked": "Generation blocked; diagnostic artifacts available",
        "unverified": "Generation unverified; qualification is unknown",
        "failed": "Generation pipeline failed; diagnostic artifacts available",
    }
    print(f"{labels[outcome.status]} in {artifacts['output_dir']}")
    print(
        f"  Static QA: {outcome.static_qa}; environment smoke: {outcome.environment_smoke.result}"
    )
    print("  Generated notebook execution: " + execution_description(outcome))
    semantic = (artifacts["manifest"].get("qa_summary") or {}).get("semantic_review")
    if semantic:
        print(
            f"  Semantic review (advisory only): {semantic['status']} / {semantic['reason_code']}; requirements remain unverified"
        )
        for finding in semantic.get("findings") or []:
            print("    " + finding["message"])
    print(f"  Manifest: {artifacts['manifest_path']}")
    if artifacts["manifest"].get("plan_path"):
        print(f"  Plan: {artifacts['manifest']['plan_path']}")
    if artifacts["manifest"].get("cells_path"):
        print(f"  Cells: {artifacts['manifest']['cells_path']}")
    if artifacts["manifest"].get("notebook_path"):
        print(f"  Notebook: {artifacts['manifest']['notebook_path']}")
    if artifacts["manifest"].get("html_path"):
        print(f"  HTML: {artifacts['manifest']['html_path']}")
    if artifacts["manifest"].get("markdown_path"):
        print(f"  Markdown: {artifacts['manifest']['markdown_path']}")
    if artifacts["manifest"].get("docx_path"):
        print(f"  DOCX: {artifacts['manifest']['docx_path']}")
    if artifacts["manifest"].get("pdf_path"):
        print(f"  PDF: {artifacts['manifest']['pdf_path']}")
    if artifacts["manifest"].get("zip_path"):
        print(f"  ZIP Bundle: {artifacts['manifest']['zip_path']}")
    for warning in artifacts["manifest"].get("warnings", []):
        print(f"  Warning: {warning['message']}")
    return 2 if outcome.usability == "blocked" else 0


def _run_build_index(args: argparse.Namespace) -> int:
    try:
        path = asyncio.run(
            _handle_build_index(
                cache_path=args.cache,
                store_path=args.store,
                use_openai=args.use_openai,
                chunk_size=args.chunk_size,
                chunk_overlap=args.chunk_overlap,
            )
        )
        print(f"Vector index written to {path}")
        return 0
    except (
        FileNotFoundError,
        OptionalDependencyError,
        RuntimeError,
        ValueError,
    ) as exc:  # pragma: no cover - defensive
        print(f"ERROR: Failed to build index: {exc}")
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LangGraph Notebook Foundry CLI")
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=list(LOG_LEVEL_CHOICES),
        default=None,
        help=(
            "Set CLI logging verbosity. "
            "Defaults to LNF_LOG_LEVEL/LOG_LEVEL env var, otherwise INFO."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    gen = subparsers.add_parser("generate", help="Generate notebook artifacts")
    gen.add_argument(
        "prompt", type=str, help="User prompt describing the system to build"
    )
    gen.add_argument(
        "-o",
        "--output",
        default=str((BASE_DIR / "output").resolve()),
        help="Directory to write artifacts (default: <project>/output)",
    )
    gen.add_argument(
        "--mode",
        choices=["stub", "live"],
        default="stub",
        help="Generation mode. 'stub' avoids external API calls (default).",
    )
    gen.add_argument(
        "--formats",
        nargs="+",
        choices=["ipynb", "html", "markdown", "pdf", "docx", "zip"],
        default=None,
        help=(
            "Output formats to generate "
            "(default: ipynb html markdown docx zip; PDF only when requested). "
            "Specify one or more."
        ),
    )
    gen.add_argument(
        "--agent-type",
        choices=["router", "subagents", "hybrid", "autoagent", "deepagents"],
        default=None,
        help="Override architecture selection for generation.",
    )
    gen.add_argument(
        "--model", default=None, help="OpenAI-compatible model identifier."
    )
    gen.add_argument("--max-tokens", type=int, default=None, help="Maximum output tokens per generation model response.")
    gen.add_argument("--reasoning-effort", choices=["none", "low", "medium", "high", "xhigh", "max"], default=None, help="Reasoning effort for supported OpenAI models.")
    gen.add_argument(
        "--custom-endpoint",
        default=None,
        help="Trusted local endpoint; configure a dedicated key or explicit loopback no-auth.",
    )
    gen.set_defaults(func=_run_generate)

    idx = subparsers.add_parser(
        "build-index", help="Build vector index from cached docs"
    )
    idx.add_argument(
        "--cache",
        default=str(DEFAULT_CACHE_PATH),
        help="Path to cached docs directory (defaults to package data/cached_docs)",
    )
    idx.add_argument(
        "--store",
        default=str(Path(settings.vector_store_path).resolve()),
        help="Path to save the vector index",
    )
    idx.add_argument(
        "--use-openai",
        action="store_true",
        help="Use OpenAI embeddings instead of local fake embeddings.",
    )
    idx.add_argument(
        "--chunk-size", type=int, default=500, help="Chunk size for document splitting"
    )
    idx.add_argument(
        "--chunk-overlap",
        type=int,
        default=50,
        help="Chunk overlap for document splitting",
    )
    idx.set_defaults(func=_run_build_index)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
