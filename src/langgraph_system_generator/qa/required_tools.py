"""Candidate-bound checks for explicitly required generated tool dataflows."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Any

from langgraph_system_generator.generator.state import QAReport
from langgraph_system_generator.generator.tool_contract import (
    _reachable,
    validate_tool_data_contract,
)
from langgraph_system_generator.notebook.required_tool_execution import (
    RUNTIME_HELPER,
    required_state_consumer_code,
    required_tool_node_code,
)
from langgraph_system_generator.qa.validators import (
    CanonicalGraphContractRule,
    NotebookValidationContext,
    QAValidationRule,
)


def _assignment_name(statement: ast.stmt) -> str | None:
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
    ):
        return statement.targets[0].id
    return None


def _literal_assignment(statements: list[ast.stmt], name: str) -> Any:
    matches = [item for item in statements if _assignment_name(item) == name]
    if len(matches) != 1:
        return None
    try:
        return ast.literal_eval(matches[0].value)
    except (ValueError, TypeError):
        return None


def _same_function(actual: ast.FunctionDef, source: str) -> bool:
    expected = ast.parse(source).body[0]
    return ast.dump(actual, include_attributes=False) == ast.dump(
        expected, include_attributes=False
    )


def _return_reads_field(function: ast.FunctionDef, field: str) -> bool:
    for statement in ast.walk(function):
        if not isinstance(statement, ast.Return) or statement.value is None:
            continue
        for item in ast.walk(statement.value):
            if (
                isinstance(item, ast.Subscript)
                and isinstance(item.value, ast.Name)
                and item.value.id == "state"
                and isinstance(item.slice, ast.Constant)
                and item.slice.value == field
            ):
                return True
            if (
                isinstance(item, ast.Call)
                and isinstance(item.func, ast.Attribute)
                and isinstance(item.func.value, ast.Name)
                and item.func.value.id == "state"
                and item.func.attr == "get"
                and item.args
                and isinstance(item.args[0], ast.Constant)
                and item.args[0].value == field
            ):
                return True
    return False


def _downstream_preserves_output(
    graph: Mapping[str, Any],
    consumer: str,
    registrations: Mapping[str, list[tuple[int, str]]],
    functions: Mapping[str, list[tuple[int, ast.FunctionDef]]],
) -> bool:
    """Prove every emitted successor is a registered empty update through END."""
    adjacency: dict[str, set[str]] = {}
    for edge in graph.get("edges", []):
        adjacency.setdefault(edge["from"], set()).add(edge["to"])
    successors = adjacency.get(consumer, set())
    if len(successors) != 1:
        return False
    pending = list(successors)
    seen = {consumer}
    reached_end = False
    while pending:
        node = pending.pop()
        if node in {"END", "__end__"}:
            reached_end = True
            continue
        if node in seen:
            return False
        seen.add(node)
        bindings = registrations.get(node, [])
        if len(bindings) != 1:
            return False
        definitions = functions.get(bindings[0][1], [])
        if not definitions or definitions[-1][0] >= bindings[0][0]:
            return False
        body = definitions[-1][1].body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        if not (
            len(body) == 1
            and isinstance(body[0], ast.Return)
            and isinstance(body[0].value, ast.Dict)
            and not body[0].value.keys
        ):
            return False
        successors = adjacency.get(node, set())
        if len(successors) != 1:
            return False
        pending.extend(successors)
    return reached_end


def _output_expression_type(value: ast.AST, inputs: Mapping[str, str]) -> str | None:
    """Infer only simple output expressions; anything else stays unproven."""
    if isinstance(value, ast.Constant):
        if type(value.value) is bool:
            return "boolean"
        if type(value.value) is int:
            return "integer"
        if type(value.value) is float:
            return "number"
        if isinstance(value.value, str):
            return "string"
    if isinstance(value, ast.Name):
        return inputs.get(value.id)
    if isinstance(value, ast.Compare):
        return "boolean"
    if isinstance(value, ast.BoolOp) and all(
        _output_expression_type(item, inputs) == "boolean" for item in value.values
    ):
        return "boolean"
    if isinstance(value, ast.Dict):
        return "object"
    if isinstance(value, ast.List):
        return "array"
    if isinstance(value, ast.BinOp):
        left, right = (
            _output_expression_type(value.left, inputs),
            _output_expression_type(value.right, inputs),
        )
        if left in {"integer", "number"} and right in {"integer", "number"}:
            return (
                "number"
                if "number" in {left, right} or isinstance(value.op, ast.Div)
                else "integer"
            )
    return None


def _declared_output_shape(
    function: ast.FunctionDef, inputs: Mapping[str, str], outputs: Mapping[str, str]
) -> bool:
    if any(
        isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Store)
        and node.id in inputs
        for node in ast.walk(function)
    ):
        return False
    returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
    if not returns:
        return False
    for returned in returns:
        if not isinstance(returned.value, ast.Dict):
            return False
        values = {
            key.value: value
            for key, value in zip(returned.value.keys, returned.value.values)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        for name, expected in outputs.items():
            actual = (
                _output_expression_type(values[name], inputs)
                if name in values
                else None
            )
            if actual != expected and not (
                actual == "integer" and expected == "number"
            ):
                return False
    return True


def _graph_signature(graph: Mapping[str, Any]) -> tuple[Any, ...]:
    nodes = sorted(
        str(item.get("name"))
        for item in graph.get("nodes", [])
        if isinstance(item, Mapping)
    )
    edges = sorted(
        (
            str(item.get("from", item.get("source"))),
            str(item.get("to", item.get("target"))),
        )
        for item in graph.get("edges", [])
        if isinstance(item, Mapping)
    )
    branches = sorted(
        (str(item.get("from", item.get("source"))), str(label), str(target))
        for item in graph.get("conditional_edges", [])
        if isinstance(item, Mapping)
        for label, target in (item.get("branches") or {}).items()
    )
    commands = sorted(
        (str(item.get("source")), str(target))
        for item in graph.get("command_routes", [])
        if isinstance(item, Mapping)
        for target in (item.get("destinations") or [])
    )
    return (
        str(graph.get("entry_point")),
        tuple(nodes),
        tuple(edges),
        tuple(branches),
        tuple(commands),
    )


class RequiredToolContractRule(QAValidationRule):
    """Check concrete registered node bodies, tool bindings, and downstream reads."""

    rule_id = "required_tool_data_contract"
    check_name = "Required Tool Data Contract"
    category = "graph_structure"
    failure_severity = "error"
    repairable = False

    def validate(self, context: NotebookValidationContext) -> QAReport | None:
        return self.validate_candidate(context)

    def validate_candidate(
        self,
        context: NotebookValidationContext,
        *,
        expected_workflow: Mapping[str, Any] | None = None,
        planned_tools: list[Any] | None = None,
    ) -> QAReport | None:
        tree = context.ast_tree()
        expected = (expected_workflow or {}).get("tool_data_contract")
        if tree is None:
            if expected is None:
                return None
            return self.failed_report(
                "Required tool path cannot be checked because notebook code does not parse."
            )
        statements = tree.body
        schema = _literal_assignment(statements, "CANONICAL_GRAPH_SPEC")
        candidate_contract = (
            schema.get("tool_data_contract") if isinstance(schema, dict) else None
        )
        raw_contract = expected if expected is not None else candidate_contract
        if raw_contract is None:
            return None
        issues: list[dict[str, Any]] = []
        if not isinstance(schema, dict) or candidate_contract != raw_contract:
            issues.append({"code": "candidate_contract_mismatch"})
        workflow = expected_workflow or (schema if isinstance(schema, dict) else {})
        if (
            expected_workflow is not None
            and isinstance(schema, dict)
            and _graph_signature(expected_workflow) != _graph_signature(schema)
        ):
            issues.append({"code": "candidate_graph_mismatch"})
        if planned_tools is None and isinstance(raw_contract, dict):
            planned_tools = [
                {"tool_id": item.get("tool_id"), "status": "ready"}
                for item in raw_contract.get("tools", [])
                if isinstance(item, dict)
            ]
        contract, planning_issues = validate_tool_data_contract(
            raw_contract, workflow, planned_tools or []
        )
        issues.extend(
            issue.model_dump(exclude_none=True)
            for issue in planning_issues
            if issue.severity == "error"
        )
        if contract is None:
            if planning_issues and all(
                issue.severity == "warning" for issue in planning_issues
            ):
                return None
            return self.failed_report(
                "Required tool data contract is invalid.", evidence={"issues": issues}
            )
        required = [tool for tool in contract.tools if tool.required]
        if not required:
            return None
        topology = CanonicalGraphContractRule().validate(context)
        if topology is None or not topology.passed:
            issues.append({"code": "unproven_graph_topology"})

        functions: dict[str, list[tuple[int, ast.FunctionDef]]] = {}
        for index, statement in enumerate(statements):
            if isinstance(statement, ast.FunctionDef):
                functions.setdefault(statement.name, []).append((index, statement))
        helper = functions.get("_lnf_validate_tool_fields", [])
        if not helper or not _same_function(helper[-1][1], RUNTIME_HELPER):
            issues.append({"code": "missing_type_validator"})

        registry_statements = [
            (index, item)
            for index, item in enumerate(statements)
            if _assignment_name(item) == "TOOLS_BY_ID"
        ]
        bindings: dict[str, str] = {}
        registry_index = -1
        if len(registry_statements) == 1 and isinstance(
            registry_statements[0][1].value, ast.Dict
        ):
            registry_index, assignment = registry_statements[0]
            for key, value in zip(assignment.value.keys, assignment.value.values):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and isinstance(value, ast.Name)
                ):
                    bindings[key.value] = value.id
        else:
            issues.append({"code": "missing_tool_registry"})
        for statement in statements[registry_index + 1 :]:
            for node in ast.walk(statement):
                if (
                    isinstance(node, ast.Subscript)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "TOOLS_BY_ID"
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                ):
                    issues.append({"code": "mutated_tool_registry"})
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "TOOLS_BY_ID"
                    and node.func.attr
                    in {"update", "clear", "pop", "popitem", "setdefault"}
                ):
                    issues.append({"code": "mutated_tool_registry"})

        graph_builds = []
        compiled = []
        graph_name = (
            str((schema or {}).get("compiled_graph_variable") or "graph")
            if isinstance(schema, dict)
            else "graph"
        )
        registrations: dict[str, list[tuple[int, str]]] = {}
        actual_edges: list[tuple[int, str, str]] = []

        def boundary(value: ast.AST) -> str | None:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value
            if isinstance(value, ast.Name) and value.id in {"START", "END"}:
                return value.id
            return None

        for index, statement in enumerate(statements):
            if isinstance(statement, ast.Assign) and isinstance(
                statement.value, ast.Call
            ):
                if (
                    _assignment_name(statement) == "workflow"
                    and isinstance(statement.value.func, ast.Name)
                    and statement.value.func.id == "StateGraph"
                ):
                    graph_builds.append(index)
                if (
                    _assignment_name(statement) == graph_name
                    and isinstance(statement.value.func, ast.Attribute)
                    and isinstance(statement.value.func.value, ast.Name)
                    and statement.value.func.value.id == "workflow"
                    and statement.value.func.attr == "compile"
                ):
                    compiled.append(index)
            if isinstance(statement, ast.Expr):
                call = statement.value
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "workflow"
                    and call.func.attr == "add_node"
                    and len(call.args) >= 2
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, str)
                    and isinstance(call.args[1], ast.Name)
                ):
                    registrations.setdefault(call.args[0].value, []).append(
                        (index, call.args[1].id)
                    )
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "workflow"
                ):
                    if call.func.attr == "add_edge" and len(call.args) >= 2:
                        source, target = boundary(call.args[0]), boundary(call.args[1])
                        if source is not None and target is not None:
                            actual_edges.append((index, source, target))
                    if (
                        call.func.attr == "add_conditional_edges"
                        and len(call.args) >= 3
                        and isinstance(call.args[2], ast.Dict)
                    ):
                        source = boundary(call.args[0])
                        for value in call.args[2].values:
                            target = boundary(value)
                            if source is not None and target is not None:
                                actual_edges.append((index, source, target))
        if (
            len(graph_builds) != 1
            or len(compiled) != 1
            or graph_builds[0] >= compiled[0]
            or sum(_assignment_name(item) == "workflow" for item in statements) != 1
        ):
            issues.append({"code": "unproven_compiled_graph"})
        emitted_graph = {
            "edges": [
                {"from": source, "to": target}
                for index, source, target in actual_edges
                if graph_builds and compiled and graph_builds[0] < index < compiled[0]
            ]
        }

        for tool in required:
            function_name = bindings.get(tool.tool_id)
            definitions = functions.get(function_name or "", [])
            if not definitions or definitions[-1][0] >= registry_index:
                issues.append(
                    {"code": "missing_tool_implementation", "tool_id": tool.tool_id}
                )
            else:
                function = definitions[-1][1]
                decorated = any(
                    isinstance(dec, ast.Name)
                    and dec.id == "tool"
                    or isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Name)
                    and dec.func.id == "tool"
                    for dec in function.decorator_list
                )
                args = function.args
                names = [
                    arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]
                ]
                if (
                    not decorated
                    or set(names) != set(tool.inputs)
                    or args.vararg
                    or args.kwarg
                ):
                    issues.append(
                        {
                            "code": "tool_input_signature_mismatch",
                            "tool_id": tool.tool_id,
                        }
                    )
                allowed = {
                    "string": {"str"},
                    "number": {"float"},
                    "integer": {"int"},
                    "boolean": {"bool"},
                    "object": {"dict"},
                    "array": {"list"},
                }
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                    if arg.arg in tool.inputs and (
                        arg.annotation is None
                        or ast.unparse(arg.annotation)
                        not in allowed[tool.inputs[arg.arg]]
                    ):
                        issues.append(
                            {
                                "code": "tool_input_type_mismatch",
                                "tool_id": tool.tool_id,
                                "field": arg.arg,
                            }
                        )
                if not _declared_output_shape(function, tool.inputs, tool.outputs):
                    issues.append(
                        {"code": "tool_output_schema_unproven", "tool_id": tool.tool_id}
                    )
            wrapper_name = f"{tool.node}_node"
            wrappers = functions.get(wrapper_name, [])
            node_bindings = registrations.get(tool.node, [])
            if (
                not wrappers
                or not _same_function(
                    wrappers[-1][1], required_tool_node_code(contract, tool.tool_id)
                )
                or len(node_bindings) != 1
                or node_bindings[0][1] != wrapper_name
                or wrappers[-1][0] >= node_bindings[0][0]
                or not graph_builds
                or not compiled
                or not graph_builds[0] < node_bindings[0][0] < compiled[0]
            ):
                issues.append(
                    {"code": "unproven_registered_tool_path", "tool_id": tool.tool_id}
                )
            if not _reachable(emitted_graph, "START", tool.node):
                issues.append(
                    {"code": "unreachable_emitted_tool", "tool_id": tool.tool_id}
                )

        for mapping in contract.mappings:
            if mapping.source.kind == mapping.target.kind == "tool":
                source_tool = next(
                    (
                        item
                        for item in required
                        if item.tool_id == mapping.source.tool_id
                    ),
                    None,
                )
                target_tool = next(
                    (
                        item
                        for item in required
                        if item.tool_id == mapping.target.tool_id
                    ),
                    None,
                )
                if (
                    source_tool
                    and target_tool
                    and not _reachable(
                        emitted_graph, source_tool.node, target_tool.node
                    )
                ):
                    issues.append(
                        {
                            "code": "unreachable_emitted_consumer",
                            "tool_id": target_tool.tool_id,
                        }
                    )

        for mapping in contract.mappings:
            if mapping.source.kind != "tool" or mapping.target.kind != "state":
                continue
            producer = next(
                (tool for tool in required if tool.tool_id == mapping.source.tool_id),
                None,
            )
            if producer is None:
                continue
            consumed = False
            if mapping.consumer_node is not None:
                node = mapping.consumer_node
                node_bindings = registrations.get(node, [])
                definitions = functions.get(f"{node}_node", [])
                consumed = bool(
                    len(node_bindings) == 1
                    and node_bindings[0][1] == f"{node}_node"
                    and definitions
                    and definitions[-1][0] < node_bindings[0][0]
                    and _same_function(
                        definitions[-1][1], required_state_consumer_code(contract, node)
                    )
                    and _reachable(emitted_graph, producer.node, node)
                    and not _reachable(
                        emitted_graph, "START", node, avoid=producer.node
                    )
                    and _downstream_preserves_output(
                        emitted_graph, node, registrations, functions
                    )
                )
                if not consumed:
                    issues.append(
                        {
                            "code": "unproven_state_consumer",
                            "tool_id": producer.tool_id,
                            "field": mapping.target.field,
                            "node": node,
                        }
                    )
                continue
            for node, bindings_for_node in registrations.items():
                if (
                    node == producer.node
                    or not _reachable(emitted_graph, producer.node, node)
                    or len(bindings_for_node) != 1
                ):
                    continue
                callable_name = bindings_for_node[0][1]
                definitions = functions.get(callable_name, [])
                if (
                    definitions
                    and definitions[-1][0] < bindings_for_node[0][0]
                    and _return_reads_field(definitions[-1][1], mapping.target.field)
                ):
                    consumed = True
                    break
            if not consumed:
                issues.append(
                    {
                        "code": "unproven_state_consumer",
                        "tool_id": producer.tool_id,
                        "field": mapping.target.field,
                    }
                )

        if issues:
            return self.failed_report(
                "The final candidate does not establish its required tool dataflow.",
                suggestions=[
                    "Restore the declared tool bindings, node paths, compatible field mappings and downstream consumption; no automatic repair is applied."
                ],
                evidence={"issues": issues},
            )
        return self.passed_report(
            "Required tool bindings and dataflow are structurally established; generated execution remains separately unverified.",
            evidence={
                "required_tool_ids": [tool.tool_id for tool in required],
                "scope": "static_structure",
            },
        )
