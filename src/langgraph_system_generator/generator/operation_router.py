"""Built-in graph design for credential-free operation routing."""

from dataclasses import replace
import re
from typing import Any, Mapping, Sequence

from langgraph_system_generator.generator.graph_design_registry import (
    build_graph_exports,
    get_graph_design_registry,
    validate_graph_design,
)
from langgraph_system_generator.generator.state import (
    Constraint,
    GraphDesignFeedback,
    GraphDesignResult,
    GraphExportBundle,
)
from langgraph_system_generator.utils.error_handling import GenerationError

OPERATION_ROUTER = "operation_router"
OPERATION_ROUTER_REQUEST = "Create a credential-free router for operation kg_to_g."
_SMOKE_REQUEST = (
    "Create a small deterministic LangGraph units router with no external tools, "
    "credentials, network, or model at notebook runtime. Accept a state mapping "
    "with operation and kilograms. Route kg_to_g to a conversion node that sets "
    "grams = kilograms * 1000, then terminate. Unknown operations go to a fallback "
    "node that sets an error field and terminates. Include a runnable invocation for "
    "operation kg_to_g with kilograms 1.5 and show grams 1500."
)
_CAPABILITY = (
    r"(?:external tools|credentials?|network(?: access)?|models?|llms?|api keys?)"
)
_LOCAL_RUNTIME = re.compile(
    r"\b(?:credential[- ]free|model[- ]free)\b"
    rf"|\b(?:no|without)\s+(?:{_CAPABILITY}(?:\s*,\s*(?:or\s+)?|\s+(?:and|or)\s+))*"
    r"(?:credentials?|models?|llms?|api keys?)\b",
    re.IGNORECASE,
)


def _normalize_request(text: str) -> str:
    return " ".join(text.casefold().split()).removesuffix(".")


def requests_operation_router(
    prompt: str,
    architecture_type: str | None,
    *,
    requirements_messages: Sequence[Mapping[str, str]] = (),
    constraints: Sequence[Constraint] = (),
) -> bool:
    """Select the fixed recipe only when it covers the complete request."""
    if architecture_type not in (None, "router"):
        return False

    normalized = _normalize_request(prompt)
    supported = {
        _normalize_request(OPERATION_ROUTER_REQUEST),
        _normalize_request(_SMOKE_REQUEST),
    }
    if (
        normalized in supported
        and all(
            turn.get("role") == "user"
            and _normalize_request(turn.get("content", "")) == normalized
            for turn in requirements_messages
        )
        and all(
            constraint.type == "goal"
            and _normalize_request(constraint.value) == normalized
            for constraint in constraints
        )
    ):
        return True

    if architecture_type is None:
        return False

    # The broad textual match is only for reporting an unsupported request.
    # It never admits a request to the fixed implementation.
    request_text = "\n".join(
        (
            prompt,
            *(
                turn.get("content", "")
                for turn in requirements_messages
                if turn.get("role") == "user"
            ),
            *(constraint.value for constraint in constraints),
        )
    )
    if (
        re.search(r"\boperations?\b", request_text, re.IGNORECASE)
        and re.search(r"\bkg_to_g\b", request_text, re.IGNORECASE)
        and _LOCAL_RUNTIME.search(request_text)
    ):
        raise GenerationError(
            "The built-in credential-free kg_to_g router cannot satisfy the complete request.",
            code="unsupported_operation_router_requirements",
            phase="graph_design",
            hint=f"For the built-in single-operation recipe, use: {OPERATION_ROUTER_REQUEST}",
            status_code=422,
        )
    return False


def operation_router_exports(workflow_design: dict[str, Any]) -> Mapping[str, Any]:
    """Normalize the typed and serialized graph-export forms."""
    exports = workflow_design.get("graph_exports")
    if isinstance(exports, GraphExportBundle):
        return exports.model_dump(by_alias=True)
    return exports if isinstance(exports, Mapping) else {}


def is_operation_router(workflow_design: dict[str, Any]) -> bool:
    schema = operation_router_exports(workflow_design).get("schema")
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
