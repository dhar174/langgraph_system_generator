"""Explicit, versioned tool-data contracts and conservative planning checks."""

from __future__ import annotations

import keyword
import re
from collections import Counter, deque
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

FieldType = Literal["string", "number", "integer", "boolean", "object", "array"]

# Pattern-owned state includes reducers and control/output channels. Required
# tool mappings must use separate fields so composition cannot change them.
_PROTECTED_STATE_FIELDS = {
    "messages",
    "route",
    "route_reasoning",
    "route_history",
    "last_routed_message_id",
    "last_routed_message_fingerprint",
    "results",
    "final_output",
    "next_agent",
    "instructions",
    "iterations",
    "dispatch_log",
    "task_results",
    "task_results_summary",
    "task_results_summary_fingerprint",
    "task_result_versions",
    "task_plan",
    "artifacts",
    "subagent_results",
    "deepagents_available",
    "current_draft",
    "critique_feedback",
    "revision_count",
    "quality_score",
    "approved",
    "criteria",
    "draft_history",
    "revision_history",
    "human_feedback_handler",
    "previous_quality_score",
    "decision",
    "status",
}


class ContractEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["state", "tool"]
    field: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    tool_id: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")


class ContractMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    source: ContractEndpoint = Field(alias="from")
    target: ContractEndpoint = Field(alias="to")
    state_field: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    consumer_node: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")


class ContractTool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    node: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    execution_path: Literal["deterministic_node", "tool_node"]
    required: StrictBool
    inputs: dict[str, FieldType]
    outputs: dict[str, FieldType]


class ToolDataContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    state_fields: dict[str, FieldType]
    tools: list[ContractTool]
    mappings: list[ContractMapping]


class ToolContractIssue(BaseModel):
    code: str
    message: str
    severity: Literal["error", "warning"] = "error"
    tool_id: str | None = None


def parse_tool_data_contract(
    raw: Any,
) -> tuple[ToolDataContract | None, list[ToolContractIssue]]:
    """Drop only malformed, unambiguous optional-only consumers before parsing."""
    if raw is None:
        return None, []
    payload = raw
    warnings: list[ToolContractIssue] = []
    if (
        isinstance(raw, Mapping)
        and isinstance(raw.get("tools"), list)
        and isinstance(raw.get("mappings"), list)
    ):
        tools = raw["tools"]
        mappings = raw["mappings"]
        ids = Counter(
            item.get("tool_id")
            for item in tools
            if isinstance(item, Mapping) and isinstance(item.get("tool_id"), str)
        )
        source_ids = {
            source.get("tool_id")
            for item in mappings
            if isinstance(item, Mapping)
            for source in [item.get("from", item.get("source"))]
            if isinstance(source, Mapping)
            and source.get("kind") == "tool"
            and isinstance(source.get("tool_id"), str)
        }
        discarded: set[str] = set()
        for item in tools:
            if not isinstance(item, Mapping) or item.get("required") is not False:
                continue
            tool_id = item.get("tool_id")
            if (
                not isinstance(tool_id, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tool_id)
                or ids[tool_id] != 1
                or tool_id in source_ids
            ):
                continue
            try:
                ContractTool.model_validate(item)
            except ValidationError:
                discarded.add(tool_id)
                warnings.append(
                    ToolContractIssue(
                        code="invalid_optional_consumer",
                        severity="warning",
                        tool_id=tool_id,
                        message=f"Optional consumer '{tool_id}' has an invalid declaration and was omitted from required dataflow.",
                    )
                )
        if discarded:
            payload = dict(raw)
            payload["tools"] = [
                item
                for item in tools
                if not isinstance(item, Mapping)
                or not isinstance(item.get("tool_id"), str)
                or item.get("tool_id") not in discarded
            ]
            payload["mappings"] = [
                item
                for item in mappings
                if not (
                    isinstance(item, Mapping)
                    and isinstance(item.get("to", item.get("target")), Mapping)
                    and item.get("to", item.get("target")).get("kind") == "tool"
                    and isinstance(
                        item.get("to", item.get("target")).get("tool_id"), str
                    )
                    and item.get("to", item.get("target")).get("tool_id") in discarded
                )
            ]
    try:
        return ToolDataContract.model_validate(payload), warnings
    except ValidationError as exc:
        errors = exc.errors(
            include_input=False, include_url=False, include_context=False
        )
        locations = [".".join(str(part) for part in error["loc"]) for error in errors]
        raw_tools = raw.get("tools") if isinstance(raw, Mapping) else None
        optional_only = (
            isinstance(raw_tools, list)
            and bool(raw_tools)
            and all(
                isinstance(item, Mapping) and item.get("required") is False
                for item in raw_tools
            )
        )
        return None, [
            *warnings,
            ToolContractIssue(
                code="invalid_contract",
                message="Invalid tool data contract at: " + ", ".join(locations),
                severity="warning" if optional_only else "error",
            ),
        ]


def _compatible(source: FieldType, target: FieldType) -> bool:
    return source == target or (source == "integer" and target == "number")


def _reachable(
    workflow: Mapping[str, Any], start: str, end: str, *, avoid: str | None = None
) -> bool:
    if avoid in {start, end}:
        return False
    if start == end:
        return True
    adjacency: dict[str, set[str]] = {}
    for edge in workflow.get("edges", []):
        if isinstance(edge, Mapping):
            source, target = (
                edge.get("from", edge.get("source")),
                edge.get("to", edge.get("target")),
            )
            if isinstance(source, str) and isinstance(target, str):
                adjacency.setdefault(source, set()).add(target)
    for edge in workflow.get("conditional_edges", []):
        if isinstance(edge, Mapping):
            source = edge.get("from", edge.get("source"))
            branches = edge.get("branches", {})
            if isinstance(source, str) and isinstance(branches, Mapping):
                adjacency.setdefault(source, set()).update(
                    v for v in branches.values() if isinstance(v, str)
                )
    for route in workflow.get("command_routes", []):
        if isinstance(route, Mapping) and isinstance(route.get("source"), str):
            adjacency.setdefault(route["source"], set()).update(
                v for v in route.get("destinations", []) if isinstance(v, str)
            )
    pending = deque([start])
    seen = {start}
    while pending:
        for target in adjacency.get(pending.popleft(), set()):
            if target == avoid:
                continue
            if target == end:
                return True
            if target not in seen:
                seen.add(target)
                pending.append(target)
    return False


def validate_tool_data_contract(
    raw: Any, workflow: Mapping[str, Any], tools: list[Any]
) -> tuple[ToolDataContract | None, list[ToolContractIssue]]:
    """Validate explicit mappings and planning bindings, never infer field aliases.

    A successful result checks the declaration, not generated code or execution.
    Candidate-specific QA must independently establish the implemented path.
    """
    contract, issues = parse_tool_data_contract(raw)
    if contract is None:
        return None, issues
    by_id = {tool.tool_id: tool for tool in contract.tools}
    required = {tool.tool_id for tool in contract.tools if tool.required}
    if not required:
        return contract, issues

    def add(code: str, message: str, tool_id: str | None = None) -> None:
        issues.append(ToolContractIssue(code=code, message=message, tool_id=tool_id))

    for tool_id, count in Counter(tool.tool_id for tool in contract.tools).items():
        if count > 1:
            add(
                "duplicate_tool",
                f"Tool '{tool_id}' has more than one contract.",
                tool_id,
            )
    for name in contract.state_fields:
        if not name.isidentifier() or keyword.iskeyword(name) or name != name.lower():
            add(
                "invalid_state_field",
                "Contract state fields must be lowercase Python identifiers.",
            )
        if name in _PROTECTED_STATE_FIELDS:
            add(
                "reserved_state_field",
                f"Contract field '{name}' is reserved for graph control.",
            )
        if name not in workflow.get("state_schema", {}):
            add(
                "missing_state_field",
                f"Contract state field '{name}' is absent from the graph state schema.",
            )
    nodes = {
        node.get("name")
        for node in workflow.get("nodes", [])
        if isinstance(node, Mapping)
    }
    node_specs = {
        node.get("name"): node
        for node in workflow.get("nodes", [])
        if isinstance(node, Mapping) and isinstance(node.get("name"), str)
    }
    routing_nodes = {
        edge.get("from", edge.get("source"))
        for edge in workflow.get("conditional_edges", [])
        if isinstance(edge, Mapping)
    } | {
        route.get("source")
        for route in workflow.get("command_routes", [])
        if isinstance(route, Mapping)
    }
    nodes_with_outgoing = routing_nodes | {
        edge.get("from", edge.get("source"))
        for edge in workflow.get("edges", [])
        if isinstance(edge, Mapping)
        and edge.get("to", edge.get("target")) not in {"END", "__end__"}
    }
    reachability = {
        entry.get("tool_id"): entry
        for entry in workflow.get("tool_reachability", [])
        if isinstance(entry, Mapping)
    }
    planned: dict[str, list[dict[str, Any]]] = {}
    for item in tools:
        payload = item.model_dump() if hasattr(item, "model_dump") else item
        if isinstance(payload, Mapping):
            planned.setdefault(str(payload.get("tool_id", "")), []).append(
                dict(payload)
            )
    for tool in contract.tools:
        if not tool.required:
            continue
        if (
            keyword.iskeyword(tool.node)
            or tool.node != tool.node.lower()
            or tool.node == "finish"
        ):
            add(
                "invalid_node",
                "Required tool nodes must use lowercase Python identifiers.",
                tool.tool_id,
            )
        if (
            sum(item.required and item.node == tool.node for item in contract.tools)
            != 1
        ):
            add(
                "shared_tool_node",
                "Each required tool needs its own graph node.",
                tool.tool_id,
            )
        binding = reachability.get(tool.tool_id, {})
        candidates = planned.get(tool.tool_id, [])
        if (
            len(candidates) != 1
            or candidates[0].get("status", "ready") == "unsupported"
        ):
            add(
                "missing_planned_tool",
                f"Required tool '{tool.tool_id}' must have one supported planned binding.",
                tool.tool_id,
            )
        if (
            tool.node not in nodes
            or binding.get("node") != tool.node
            or binding.get("execution_path") != tool.execution_path
        ):
            add(
                "missing_graph_binding",
                f"Required tool '{tool.tool_id}' must match a graph node and execution path.",
                tool.tool_id,
            )
        entry = workflow.get("entry_point")
        if not isinstance(entry, str) or not _reachable(workflow, entry, tool.node):
            add(
                "unreachable_tool",
                f"Required tool node '{tool.node}' is unreachable from graph entry.",
                tool.tool_id,
            )
        if not tool.inputs or not tool.outputs:
            add(
                "missing_fields",
                f"Required tool '{tool.tool_id}' must declare inputs and outputs.",
                tool.tool_id,
            )

    incoming: Counter[tuple[str, str]] = Counter()
    outgoing: Counter[tuple[str, str]] = Counter()
    writers: dict[str, tuple[str | None, str]] = {}
    for mapping in contract.mappings:
        source, target = mapping.source, mapping.target
        if mapping.consumer_node is not None:
            consumer = mapping.consumer_node
            producer = by_id.get(source.tool_id or "")
            role = str(node_specs.get(consumer, {}).get("role") or "").lower()
            if (
                source.kind != "tool"
                or target.kind != "state"
                or producer is None
                or not producer.required
                or consumer not in nodes
                or consumer != consumer.lower()
                or keyword.iskeyword(consumer)
                or consumer in {tool.node for tool in contract.tools if tool.required}
                or consumer in routing_nodes
                or consumer not in nodes_with_outgoing
                or consumer in set(workflow.get("terminal_nodes") or [])
                or role
                in {"router", "terminal", "finish", "final", "finalizer", "structural"}
                or consumer in {"terminal", "finish"}
            ):
                add(
                    "invalid_state_consumer",
                    "A declared state consumer must be a non-routing, non-terminal node distinct from required tool nodes.",
                    source.tool_id,
                )
            elif not _reachable(workflow, producer.node, consumer):
                add(
                    "unreachable_state_consumer",
                    "The declared state consumer must be downstream of its producer.",
                    producer.tool_id,
                )
            elif isinstance(workflow.get("entry_point"), str) and _reachable(
                workflow, workflow["entry_point"], consumer, avoid=producer.node
            ):
                add(
                    "bypassed_state_producer",
                    "The declared state consumer cannot be reached without its producer.",
                    producer.tool_id,
                )
        ids = {
            endpoint.tool_id for endpoint in (source, target) if endpoint.kind == "tool"
        }
        if not (ids & required):
            continue
        if (
            source.kind == target.kind == "tool"
            and source.tool_id in required
            and target.tool_id in by_id
            and target.tool_id not in required
        ):
            # Optional consumers are advisory and do not satisfy required output
            # consumption. They do not alter the required data path.
            continue
        bad = False

        def endpoint_type(
            endpoint: ContractEndpoint, *, output: bool
        ) -> FieldType | None:
            nonlocal bad
            if endpoint.kind == "state":
                if endpoint.tool_id is not None:
                    bad = True
                return contract.state_fields.get(endpoint.field)
            tool = by_id.get(endpoint.tool_id or "")
            if tool is None:
                return None
            return (tool.outputs if output else tool.inputs).get(endpoint.field)

        source_type = endpoint_type(source, output=True)
        target_type = endpoint_type(target, output=False)
        if (
            source.kind == target.kind == "state"
            or source_type is None
            or target_type is None
            or bad
        ):
            add(
                "unknown_endpoint",
                "A required mapping has an unknown or invalid producer/consumer endpoint.",
            )
            continue
        if not _compatible(source_type, target_type):
            add(
                "incompatible_fields",
                f"Mapping '{source.field}' to '{target.field}' has incompatible types.",
            )
        if source.kind == "tool":
            outgoing[(source.tool_id or "", source.field)] += 1
        if target.kind == "tool":
            incoming[(target.tool_id or "", target.field)] += 1
        if source.kind == target.kind == "tool":
            if target.tool_id in required and source.tool_id not in required:
                add(
                    "optional_producer",
                    "A required tool input cannot depend on an optional tool producer.",
                )
            state_type = contract.state_fields.get(mapping.state_field or "")
            if (
                state_type is None
                or not _compatible(source_type, state_type)
                or not _compatible(state_type, target_type)
            ):
                add(
                    "invalid_state_binding",
                    "Tool-to-tool mappings require an explicitly typed state_field compatible with both endpoints.",
                )
            elif not _reachable(
                workflow, by_id[source.tool_id].node, by_id[target.tool_id].node
            ):
                add(
                    "unreachable_consumer",
                    f"Consumer '{target.tool_id}' is not reachable from producer '{source.tool_id}'.",
                )
            elif source.tool_id in required and target.tool_id in required:
                producer_node = by_id[source.tool_id].node
                consumer_node = by_id[target.tool_id].node
                entry = workflow.get("entry_point")
                if producer_node == consumer_node or (
                    isinstance(entry, str)
                    and _reachable(workflow, entry, consumer_node, avoid=producer_node)
                ):
                    add(
                        "bypassed_tool_producer",
                        f"Required consumer '{target.tool_id}' can run without producer '{source.tool_id}'.",
                        target.tool_id,
                    )
        elif mapping.state_field is not None:
            add(
                "unexpected_state_binding",
                "Only tool-to-tool mappings may declare state_field.",
            )
        if source.kind == "tool":
            state_field = mapping.state_field if target.kind == "tool" else target.field
            producer = (source.tool_id, source.field)
            if state_field in writers and writers[state_field] != producer:
                add(
                    "conflicting_writers",
                    f"State field '{state_field}' has multiple tool-output producers.",
                )
            elif state_field:
                writers[state_field] = producer
    for tool in contract.tools:
        if not tool.required:
            continue
        for name in tool.inputs:
            if incoming[(tool.tool_id, name)] != 1:
                add(
                    "input_mapping",
                    f"Required input '{tool.tool_id}.{name}' needs exactly one explicit mapping.",
                    tool.tool_id,
                )
        for name in tool.outputs:
            if not outgoing[(tool.tool_id, name)]:
                add(
                    "output_mapping",
                    f"Required output '{tool.tool_id}.{name}' needs an explicit consumer.",
                    tool.tool_id,
                )
    for mapping in contract.mappings:
        if (
            mapping.source.kind == "state"
            and mapping.source.field in writers
            and mapping.target.kind == "tool"
            and mapping.target.tool_id in required
        ):
            add(
                "ambiguous_state_producer",
                f"State field '{mapping.source.field}' is tool-produced; map its producer output directly to the required consumer input.",
                mapping.target.tool_id,
            )
    return contract, issues
