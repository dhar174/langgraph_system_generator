"""Built-in graph design for credential-free operation routing."""

from dataclasses import replace
import re
from typing import Any, Mapping

from langgraph_system_generator.generator.graph_design_registry import (
    build_graph_exports,
    get_graph_design_registry,
    validate_graph_design,
)
from langgraph_system_generator.generator.state import (
    GraphDesignFeedback,
    GraphDesignResult,
    GraphExportBundle,
)

OPERATION_ROUTER = "operation_router"
_CAPABILITY = (
    r"(?:external tools|credentials?|network(?: access)?|models?|llms?|api keys?)"
)
_LOCAL_RUNTIME = re.compile(
    r"\b(?:credential[- ]free|model[- ]free)\b"
    rf"|\b(?:no|without)\s+(?:{_CAPABILITY}(?:\s*,\s*(?:or\s+)?|\s+(?:and|or)\s+))*"
    r"(?:credentials?|models?|llms?|api keys?)\b",
    re.IGNORECASE,
)


def requests_operation_router(prompt: str, architecture_type: str) -> bool:
    """Select the built-in kilograms-to-grams router for explicit local requirements."""
    prompt = prompt.lower()
    return (
        architecture_type == "router"
        and re.search(r"\boperation\b", prompt) is not None
        and re.search(r"\bkg_to_g\b", prompt) is not None
        and _LOCAL_RUNTIME.search(prompt) is not None
    )


def is_operation_router(workflow_design: dict[str, Any]) -> bool:
    exports = workflow_design.get("graph_exports")
    if isinstance(exports, GraphExportBundle):
        schema = exports.schema
    else:
        schema = exports.get("schema") if isinstance(exports, Mapping) else None
    return (
        isinstance(schema, Mapping)
        and schema.get("composition_strategy") == OPERATION_ROUTER
    )


def design_operation_router() -> GraphDesignResult:
    """Describe the supported conversion and fallback in the canonical graph schema."""
    registration = replace(
        get_graph_design_registry().get("router"),
        composition_strategy=OPERATION_ROUTER,
        export_label_defaults={"title": "Units Router"},
    )
    result = GraphDesignResult.model_validate(
        {
            "architecture_type": "router",
            "state_schema": {
                "operation": "Operation identifier.",
                "kilograms": "Input quantity in kilograms.",
                "grams": "Converted quantity in grams.",
                "error": "Unsupported operation or invalid quantity.",
            },
            "nodes": [
                {
                    "name": "units_router",
                    "role": "router",
                    "purpose": "Route on operation.",
                },
                {
                    "name": "kg_to_g_conversion",
                    "role": "direct_specialist",
                    "purpose": "Multiply kilograms by 1000.",
                },
                {
                    "name": "unknown_operation_fallback",
                    "role": "direct_specialist",
                    "purpose": "Return an error for unsupported operations.",
                },
                {
                    "name": "terminal",
                    "role": "terminal",
                    "purpose": "Terminate the workflow.",
                },
            ],
            "edges": [
                {"from": "kg_to_g_conversion", "to": "terminal"},
                {"from": "unknown_operation_fallback", "to": "terminal"},
            ],
            "conditional_edges": [
                {
                    "from": "units_router",
                    "condition": "Read operation and use the fallback for an unknown value.",
                    "branches": {
                        "kg_to_g": "kg_to_g_conversion",
                        "unknown_operation": "unknown_operation_fallback",
                    },
                }
            ],
            "domain_terms": ["operation", "kilograms", "grams", "kg_to_g"],
            "entry_point": "units_router",
        }
    )
    issues = validate_graph_design(result, registration)
    return result.model_copy(
        update={
            "feedback": GraphDesignFeedback(
                composition_strategy=OPERATION_ROUTER,
                validation_issues=issues,
                validation_errors=[
                    issue.message for issue in issues if issue.severity == "error"
                ],
                warnings=[
                    issue.message for issue in issues if issue.severity == "warning"
                ],
            ),
            "exports": build_graph_exports(result, registration, issues),
        }
    )
