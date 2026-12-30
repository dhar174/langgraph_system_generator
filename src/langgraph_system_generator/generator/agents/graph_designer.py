"""Graph Designer agent for designing the inner workflow structure."""

from __future__ import annotations

import importlib
import logging
from collections.abc import Mapping
from typing import Any, Dict, List

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import ValidationError

from langgraph_system_generator.generator.agents._llm import build_chat_llm
from langgraph_system_generator.generator.intent import GenerationIntent
from langgraph_system_generator.generator.runtime_objective import (
    RuntimeObjectiveAdmission,
    RuntimeOutputPlan,
    check_runtime_objective,
    declared_runtime_kind,
)
from langgraph_system_generator.generator.graph_design_registry import (
    GraphDesignRegistration,
    GraphDesignRegistry,
    build_graph_exports,
    domain_terms_for_constraints,
    get_graph_design_registry,
    graph_design_issue_messages,
    normalize_executable_graph_result,
    normalize_graph_design,
    reachable_nodes_for,
    validate_graph_design,
)
from langgraph_system_generator.generator.graph_sentinels import (
    normalize_sentinel_edges,
)
from langgraph_system_generator.generator.stage_context import (
    CONCERN_INSTRUCTIONS,
    advisory_prompt,
    parse_concerns,
)
from langgraph_system_generator.generator.state import (
    Constraint,
    GraphDesignFeedback,
    GraphDesignResult,
    StageContext,
)
from langgraph_system_generator.generator.utils import (
    extract_json_from_llm_response,
    get_message_text,
)
from langgraph_system_generator.utils.config import ModelConfig, settings
from langgraph_system_generator.utils.error_handling import (
    GenerationError,
    safe_exception_summary,
)
from langgraph_system_generator.utils.generation_options import (
    resolve_architecture_type,
)

logger = logging.getLogger(__name__)


def _required_or_ambiguous_contract(raw: Any) -> bool:
    """Only a contract whose tools are all explicitly optional may be discarded."""
    if raw is None:
        return False
    if not isinstance(raw, Mapping):
        return True
    tools = raw.get("tools")
    return not (
        isinstance(tools, list)
        and bool(tools)
        and all(
            isinstance(tool, Mapping) and tool.get("required") is False
            for tool in tools
        )
    )


class GraphDesigner:
    """Design the workflow graph for the selected architecture."""

    def __init__(
        self,
        model: str | None = None,
        model_config: ModelConfig | None = None,
        registry: GraphDesignRegistry | None = None,
    ):
        self.llm = build_chat_llm(
            model=model,
            model_config=model_config,
            chat_openai_class=ChatOpenAI,
        )
        if registry is None:
            plugin_modules = tuple(settings.graph_designer_plugin_modules)
            if plugin_modules:
                importlib.invalidate_caches()
            self.registry = get_graph_design_registry(plugin_modules=plugin_modules)
        else:
            self.registry = registry

    async def design_workflow(
        self, architecture: Dict[str, Any], constraints: List[Constraint], *,
        generation_intent: GenerationIntent | None = None,
        stage_context: StageContext | None = None,
    ) -> GraphDesignResult:
        """Create a complete, validated graph specification."""

        selected_patterns = architecture.get("selected_patterns", {}) or {}
        architecture_type = resolve_architecture_type(
            architecture.get("architecture_type"),
            selected_patterns,
        )
        registration = self._registration_for(architecture_type)
        secondary_patterns = list(selected_patterns.get("secondary") or [])
        justification = architecture.get("justification", "")

        constraints_text = "\n".join(
            [
                f"- [{constraint.type}] {constraint.value} (priority: {constraint.priority})"
                for constraint in constraints
            ]
        )

        design_prompt = SystemMessage(
            content=(
                "You are a LangGraph workflow designer.\n"
                "Design a complete graph specification for the requested architecture.\n\n"
                f"Architecture id: {registration.architecture_id}\n"
                f"Supported entry shapes: {registration.supported_entry_shapes}\n"
                f"Supported exit shapes: {registration.supported_exit_shapes}\n"
                f"Composition strategy: {registration.composition_strategy}\n"
                f"Cycles allowed: {registration.cycles_allowed}\n\n"
                "Use the intake objective, inputs and outputs to design the runtime workflow. "
                "The architecture rationale may explain the pattern, but it may not change the task. "
                "Declare runtime_kind based on what this graph will do when invoked. Use "
                "notebook_authoring only for a graph that itself generates notebooks. If unclear, "
                "use unknown. For a known intake runtime, identify its primary result as "
                "runtime_output with kind application_result or notebook_artifact, an exact "
                "declared state_field and a reachable producer_node. Notebook exports or reports "
                "that are incidental to an application are not its primary result.\n\n"
                "For the workflow, specify:\n"
                "1. state_schema: TypedDict fields needed for the workflow\n"
                "2. nodes: List of node specs with name, purpose, role, domain_terms, and required_tools\n"
                "3. edges: Direct edges between nodes\n"
                "4. conditional_edges: Conditional routing logic with conditions\n"
                "5. command_routes: Command-returning dynamic routes with source, destinations, update_fields, and condition\n"
                "6. tool_reachability: Metadata for each generated tool's execution path, node, and rationale\n"
                "7. domain_terms: Request-specific terms reflected in nodes, routes, tools, and prose\n"
                "8. entry_point: Starting node\n"
                "9. compiled_graph_variable: Compiled graph variable name, normally graph\n"
                "10. checkpointing: Whether to enable checkpointing\n\n"
                "Sentinel rules:\n"
                "- Prefer entry_point to represent LangGraph START.\n"
                "- Prefer a terminal node with no outgoing route to represent LangGraph END.\n"
                "- Never declare START, __start__, END, or __end__ as nodes.\n"
                "- Direct START -> node and node -> END edges are accepted as shorthand and normalized.\n"
                "- START may only be an edge source and END may only be an edge target.\n\n"
                "For generated tool execution paths, prefer ToolNode for custom StateGraph workflows. "
                "When a prebuilt agent loop is the better fit, prefer langchain.agents.create_agent; "
                "treat langgraph.prebuilt.create_react_agent as legacy compatibility, not the default for new designs.\n\n"
                "When a tool and its dataflow are explicitly mandatory, add tool_data_contract. "
                "Otherwise omit it. It must have schema_version 1, state_fields mapping exact state "
                "field names to string|number|integer|boolean|object|array, tools entries with "
                "tool_id, node, execution_path (deterministic_node or tool_node), required (boolean), "
                "inputs and outputs mapping exact field names to those types, and mappings. "
                "Each mapping has from and to endpoints {kind: state|tool, field, tool_id for a tool}; "
                "tool-to-tool mappings additionally declare state_field for the intermediate value. "
                "When a required tool output mapped to state feeds the final result, declare "
                "consumer_node on that mapping: a downstream non-router, non-terminal node "
                "that is reached only after its producer and precedes the terminal. "
                "Explicitly map every required input and output, do not guess aliases, and use the "
                "same tool ids, nodes and paths in tool_reachability.\n\n"
                "For a router with a supported workflow and an out-of-scope route, include "
                'execution_examples with exactly "supported" and "unsupported". Each example has '
                'a "prompt" (a concrete user message) and an "inputs" object of initial state '
                "fields. Preserve exact sample values given by the user. Supply every state "
                "input needed by the supported route, including required tools' external inputs. "
                "Give the unsupported example a clearly unrelated prompt and only the input "
                "state needed by its route. Use declared state fields and literal JSON values. "
                "Do not populate messages, routing state, intermediate values, or expected outputs. "
                "Omit execution_examples when there is no such pair of routes.\n\n"
                "Return a JSON object with this structure:\n"
                "{\n"
                '  "runtime_kind": "application|notebook_authoring|unknown",\n'
                '  "runtime_output": {"kind": "application_result|notebook_artifact", '
                '"state_field": "result_field", "producer_node": "node_name"},\n'
                '  "state_schema": {"field_name": "description"},\n'
                '  "nodes": [{"name": "node_name", "purpose": "description", '
                '"role": "router|worker|direct_specialist|tool_executor", '
                '"domain_terms": ["domain_term"], "required_tools": ["tool_id"]}],\n'
                '  "edges": [{"from": "node_a", "to": "node_b"}],\n'
                '  "conditional_edges": [\n'
                "    {\n"
                '      "from": "node_name",\n'
                '      "condition": "condition_description",\n'
                '      "branches": {"branch_name": "target_node", "FINISH": "END"}\n'
                "    }\n"
                "  ],\n"
                '  "command_routes": [\n'
                "    {\n"
                '      "source": "node_name",\n'
                '      "destinations": ["target_node", "END"],\n'
                '      "update_fields": ["route_or_next_agent"],\n'
                '      "condition": "Command route condition"\n'
                "    }\n"
                "  ],\n"
                '  "tool_reachability": [\n'
                "    {\n"
                '      "tool_id": "tool_name",\n'
                '      "execution_path": "deterministic_node|tool_node|manual_loop|create_agent|create_react_agent|demo_only|omitted",\n'
                '      "node": "node_name",\n'
                '      "rationale": "How the graph can execute this tool, or why it is intentionally omitted"\n'
                "    }\n"
                "  ],\n"
                '  "execution_examples": {"supported": {"prompt": "supported request", "inputs": {}}, '
                '"unsupported": {"prompt": "unrelated request", "inputs": {}}},\n'
                '  "domain_terms": ["domain_term"],\n'
                '  "entry_point": "start_node",\n'
                '  "compiled_graph_variable": "graph",\n'
                '  "checkpointing": true\n'
                "}\n"
                + CONCERN_INSTRUCTIONS
            )
        )

        user_message = HumanMessage(
            content=(
                f"Architecture Type: {architecture_type}\n"
                f"Architecture Justification: {justification}\n"
                f"Selected Patterns: primary={selected_patterns.get('primary', architecture_type)}, "
                f"secondary={secondary_patterns}\n\n"
                f"Requirements:\n{constraints_text}\n\n"
                f"Intake intent (deliverable and runtime objective): {generation_intent.model_dump_json() if generation_intent else 'not available'}\n\n"
                "Design the workflow graph."
                + advisory_prompt(stage_context)
            )
        )

        live_issues = []
        fallback_reason: str | None = None
        payload: Any = None

        try:
            response = await self.llm.ainvoke([design_prompt, user_message])
            payload = extract_json_from_llm_response(get_message_text(response))
            live_result = normalize_sentinel_edges(
                normalize_graph_design(payload, architecture_type, registration)
            )
            if not live_result.domain_terms:
                live_result = live_result.model_copy(
                    update={"domain_terms": domain_terms_for_constraints(constraints)}
                )
            live_issues = validate_graph_design(live_result, registration)
            if self._has_blocking_issues(live_issues):
                raw_contract = live_result.tool_data_contract
                if _required_or_ambiguous_contract(raw_contract):
                    raise GenerationError(
                        "The graph containing an explicit tool contract is invalid.",
                        code="required_tool_graph_invalid",
                        phase="graph_design",
                        hint="Correct the graph before planning its explicit tool contract.",
                        details={"issues": [issue.model_dump() for issue in live_issues]},
                        status_code=422,
                    )
                fallback_reason = "Live graph design validation failed."
                logger.warning(
                    "Graph design validation failed for %s: %s",
                    architecture_type,
                    graph_design_issue_messages(live_issues),
                )
                return self._finalize_fallback(
                    registration,
                    architecture,
                    constraints,
                    fallback_reason=fallback_reason,
                    live_issues=live_issues,
                    generation_intent=generation_intent,
                )
            executable_result = normalize_executable_graph_result(live_result)
            admission, runtime_output = self._admit_runtime_output(
                generation_intent, payload, executable_result
            )
            result = self._finalize_result(
                executable_result,
                registration,
                fallback_used=False,
                fallback_reason=None,
                validation_issues=live_issues,
            )
            result.feedback.runtime_objective_admission = admission
            result.feedback.runtime_output_plan = runtime_output
            if isinstance(payload, dict):
                result.feedback.concerns = parse_concerns(payload.get("concerns"))
            return result
        except (ValueError, KeyError, TypeError, ValidationError) as exc:
            raw_contract = payload.get("tool_data_contract") if isinstance(payload, dict) else None
            if _required_or_ambiguous_contract(raw_contract):
                raise GenerationError(
                    "The graph containing an explicit required tool contract could not be parsed.",
                    code="required_tool_graph_invalid", phase="graph_design", status_code=422,
                ) from exc
            fallback_reason = (
                f"Graph design parsing failed: {safe_exception_summary(exc)}"
            )
            logger.warning(
                "Graph design parsing failed for %s: %s",
                architecture_type,
                safe_exception_summary(exc),
            )
            return self._finalize_fallback(
                registration,
                architecture,
                constraints,
                fallback_reason=fallback_reason,
                live_issues=live_issues,
                generation_intent=generation_intent,
            )

    @staticmethod
    def _admit_runtime_output(
        intent: GenerationIntent | None, payload: Any, design: GraphDesignResult,
    ) -> tuple[RuntimeObjectiveAdmission | None, RuntimeOutputPlan | None]:
        """Validate the plan references without asserting that the code will realize them."""
        declaration = declared_runtime_kind(
            payload.get("runtime_kind") if isinstance(payload, dict) else None
        )
        if intent is None or intent.runtime_kind == "unknown":
            return check_runtime_objective(intent, declaration, stage="graph_design"), None

        try:
            raw_output = payload.get("runtime_output") if isinstance(payload, dict) else None
            output = RuntimeOutputPlan.model_validate(raw_output)
        except ValidationError:
            output = None
        executable_design = normalize_executable_graph_result(design)
        if (
            output is None
            or output.state_field not in executable_design.state_schema
            or output.producer_node not in reachable_nodes_for(executable_design)
        ):
            raise GenerationError(
                "The proposed graph did not identify a primary runtime output and its reachable producer.",
                code="runtime_objective_unverified",
                phase="graph_design",
                hint="Clarify the main result the workflow should produce and retry.",
                details={"intent_id": intent.intent_id, "expected_runtime_kind": intent.runtime_kind},
                status_code=422,
            )
        if declaration != "unknown" and declaration != output.runtime_kind:
            raise GenerationError(
                "The proposed primary output conflicts with the graph's own runtime declaration.",
                code="runtime_output_contract_conflict",
                phase="graph_design",
                hint="Clarify the workflow's primary result and retry.",
                details={"intent_id": intent.intent_id, "declared_runtime_kind": declaration,
                         "output_runtime_kind": output.runtime_kind},
                status_code=422,
            )
        return check_runtime_objective(intent, output.runtime_kind, stage="graph_design"), output

    def _registration_for(self, architecture_type: str) -> GraphDesignRegistration:
        """Return the registry entry for the selected architecture."""

        try:
            return self.registry.get(architecture_type)
        except KeyError as exc:
            raise GenerationError(
                f"Unsupported graph design architecture '{architecture_type}'.",
                code="unsupported_graph_architecture",
                phase="graph_design",
                hint="Select a registered architecture type before graph design.",
                details={
                    "architecture_type": architecture_type,
                    "supported_architecture_types": self.registry.supported_architecture_types(),
                },
                status_code=400,
            ) from exc

    def _finalize_result(
        self,
        result: GraphDesignResult,
        registration: GraphDesignRegistration,
        *,
        fallback_used: bool,
        fallback_reason: str | None,
        validation_issues: List[Any],
        warnings: List[str] | None = None,
    ) -> GraphDesignResult:
        """Attach feedback and exports to the normalized graph design."""

        warning_messages = list(warnings or [])
        warning_messages.extend(
            graph_design_issue_messages(validation_issues, severity="warning")
        )
        warning_messages = list(dict.fromkeys(warning_messages))
        feedback = GraphDesignFeedback(
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            validation_errors=graph_design_issue_messages(
                validation_issues, severity="error"
            ),
            warnings=warning_messages,
            validation_issues=validation_issues,
            composition_strategy=registration.composition_strategy,
        )
        exports = build_graph_exports(
            result,
            registration,
            validation_issues,
            warning_messages,
        )
        return result.model_copy(update={"feedback": feedback, "exports": exports})

    def _finalize_fallback(
        self,
        registration: GraphDesignRegistration,
        architecture: Dict[str, Any],
        constraints: List[Constraint],
        *,
        fallback_reason: str,
        live_issues: List[Any],
        generation_intent: GenerationIntent | None = None,
    ) -> GraphDesignResult:
        """Build, validate, and return the deterministic fallback graph design."""

        fallback_payload = self._fallback_design(
            registration.architecture_id,
            architecture=architecture,
            constraints=constraints,
        )
        fallback_result = normalize_sentinel_edges(
            normalize_graph_design(
                fallback_payload,
                registration.architecture_id,
                registration,
            )
        )
        fallback_issues = validate_graph_design(fallback_result, registration)
        if self._has_blocking_issues(fallback_issues):
            blocking_messages = graph_design_issue_messages(
                fallback_issues, severity="error"
            )
            raise GenerationError(
                (
                    "Graph designer fallback produced an invalid workflow and could not "
                    "recover safely."
                ),
                code="graph_design_fallback_invalid",
                phase="graph_design",
                hint="Inspect the fallback builder or registry registration for this architecture.",
                details={
                    "architecture_type": registration.architecture_id,
                    "fallback_reason": fallback_reason,
                    "validation_errors": blocking_messages,
                },
                status_code=500,
            )

        fallback_executable = normalize_executable_graph_result(fallback_result)
        # The generic fallback cannot borrow a rejected proposal's output plan.
        admission, _ = self._admit_runtime_output(
            generation_intent, {}, fallback_executable
        )
        warnings = [
            f"Recovered using deterministic {registration.architecture_id} fallback."
        ]
        result = self._finalize_result(
            fallback_executable,
            registration,
            fallback_used=True,
            fallback_reason=fallback_reason,
            validation_issues=[*live_issues, *fallback_issues],
            warnings=warnings,
        )
        result.feedback.runtime_objective_admission = admission
        return result

    @staticmethod
    def _has_blocking_issues(validation_issues: List[Any]) -> bool:
        """Return True when validation includes blocking errors."""

        return any(issue.severity == "error" for issue in validation_issues)

    def _fallback_design(
        self,
        architecture_type: str,
        *,
        architecture: Dict[str, Any] | None = None,
        constraints: List[Constraint] | None = None,
    ) -> Dict[str, Any]:
        """Provide a deterministic registry-backed fallback design."""

        registration = self._registration_for(architecture_type)
        return registration.fallback_builder(
            architecture=architecture or {},
            constraints=constraints or [],
        )
