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


def _rebound_before_registration(
    statements: list[ast.stmt], name: str, definition: int, registration: int
) -> bool:
    """Find top-level writes, including writes nested in control flow."""

    class BindingFinder(ast.NodeVisitor):
        rebound = False

        def visit_Name(self, node: ast.Name) -> None:
            if node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
                self.rebound = True

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node.name == name:
                self.rebound = True
            for decorator in node.decorator_list:
                self.visit(decorator)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            if node.name == name:
                self.rebound = True
            for decorator in node.decorator_list:
                self.visit(decorator)

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return None

        def visit_alias(self, node: ast.alias) -> None:
            if (node.asname or node.name.split(".")[0]) == name:
                self.rebound = True

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            if node.name == name:
                self.rebound = True
            self.generic_visit(node)

    finder = BindingFinder()
    for statement in statements[definition + 1 : registration]:
        finder.visit(statement)
    return finder.rebound


def _registered_handler_proven(
    node: str,
    registrations: Mapping[str, list[tuple[int, str]]],
    functions: Mapping[str, list[tuple[int, ast.FunctionDef]]],
    statements: list[ast.stmt],
    graph_start: int,
    graph_end: int,
    expected: str | None = None,
) -> bool:
    bindings = registrations.get(node, [])
    if len(bindings) != 1:
        return False
    registration, name = bindings[0]
    definitions = functions.get(name, [])
    if not definitions or not graph_start < registration < graph_end:
        return False
    definition, function = definitions[-1]
    if (
        definition >= registration
        or function.decorator_list
        or _rebound_before_registration(statements, name, definition, registration)
    ):
        return False
    if expected is not None:
        return name == f"{node}_node" and _same_function(function, expected)
    body = function.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return bool(
        len(body) == 1
        and isinstance(body[0], ast.Return)
        and isinstance(body[0].value, ast.Dict)
        and not body[0].value.keys
    )


def _scalar_route_matches(function: ast.FunctionDef, path_map: ast.AST) -> bool:
    """Recognize generated callbacks that return a path label or raise."""
    keys = path_map.keys if isinstance(path_map, ast.Dict) else path_map.elts
    if not all(
        isinstance(key, ast.Constant) and isinstance(key.value, str) for key in keys
    ):
        return False
    body = function.body
    if function.decorator_list or not body:
        return False
    fallback = body[-1]
    if isinstance(fallback, ast.Return):
        if not (
            isinstance(fallback.value, ast.Constant)
            and fallback.value.value in {key.value for key in keys}
        ):
            return False
    elif ast.dump(fallback) != ast.dump(
        ast.parse(
            'raise ValueError("No valid route and no declared fallback or END route.")'
        ).body[0]
    ):
        return False
    if len(body) == 1:
        return isinstance(fallback, ast.Return)

    prefix = f"path_map = {ast.unparse(path_map)}\n"
    decision = (
        'value = state.get("route")\n'
        "if isinstance(value, str) and value in path_map:\n"
        "    return value\n"
    )
    loop = body[1]
    if isinstance(loop, ast.For) and isinstance(loop.iter, ast.Tuple):
        if not all(
            isinstance(field, ast.Constant) and isinstance(field.value, str)
            for field in loop.iter.elts
        ):
            return False
        decision = (
            f"for field_name in {ast.unparse(loop.iter)}:\n"
            "    value = state.get(field_name)\n"
            "    if value in path_map:\n"
            "        return value\n"
        )
    return [ast.dump(item) for item in body[:-1]] == [
        ast.dump(item) for item in ast.parse(prefix + decision).body
    ]


def _producer_corridor_preserves_state(
    graph: Mapping[str, Any],
    producer: str,
    consumer: str,
    registrations: Mapping[str, list[tuple[int, str]]],
    functions: Mapping[str, list[tuple[int, ast.FunctionDef]]],
    statements: list[ast.stmt],
    graph_start: int,
    graph_end: int,
    required_nodes: Mapping[str, str],
) -> bool:
    """Accept a single acyclic corridor of exact wrappers or empty updates."""
    adjacency: dict[str, set[str]] = {}
    for edge in graph.get("edges", []):
        adjacency.setdefault(edge["from"], set()).add(edge["to"])
    current = producer
    seen = {producer}
    while current != consumer:
        successors = adjacency.get(current, set())
        if len(successors) != 1:
            return False
        current = next(iter(successors))
        if current in seen:
            return False
        seen.add(current)
        if current == consumer:
            return True
        if not _registered_handler_proven(
            current,
            registrations,
            functions,
            statements,
            graph_start,
            graph_end,
            required_nodes.get(current),
        ):
            return False
    return True


def _downstream_preserves_output(
    graph: Mapping[str, Any],
    consumer: str,
    registrations: Mapping[str, list[tuple[int, str]]],
    functions: Mapping[str, list[tuple[int, ast.FunctionDef]]],
    statements: list[ast.stmt],
    graph_start: int,
    graph_end: int,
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
        if not _registered_handler_proven(
            node, registrations, functions, statements, graph_start, graph_end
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
        unresolved_edges: set[str] = set()
        conditional_sources = {
            item.get("from", item.get("source"))
            for item in workflow.get("conditional_edges", [])
            if isinstance(item, Mapping)
        }
        emitted_conditional_sources: set[str] = set()
        edge_methods = {
            "add_edge",
            "add_conditional_edges",
            "add_sequence",
            "set_entry_point",
            "set_conditional_entry_point",
            "set_finish_point",
        }

        def boundary(value: ast.AST) -> str | None:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return {"__start__": "START", "__end__": "END"}.get(
                    value.value, value.value
                )
            if isinstance(value, ast.Name) and value.id in {"START", "END"}:
                return value.id
            return None

        def argument(call: ast.Call, index: int, name: str) -> ast.AST | None:
            keywords = [item.value for item in call.keywords if item.arg == name]
            if len(keywords) > 1 or (len(call.args) > index and keywords):
                return None
            return (
                call.args[index]
                if len(call.args) > index
                else (keywords[0] if keywords else None)
            )

        for index, statement in enumerate(statements):
            for nested in ast.walk(statement):
                if (
                    isinstance(nested, ast.Call)
                    and isinstance(nested.func, ast.Attribute)
                    and isinstance(nested.func.value, ast.Name)
                    and nested.func.value.id == "workflow"
                    and nested.func.attr in edge_methods
                    and not (
                        isinstance(statement, ast.Expr) and statement.value is nested
                    )
                ):
                    unresolved_edges.add(nested.func.attr)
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
                    if call.func.attr in edge_methods - {
                        "add_edge",
                        "add_conditional_edges",
                    }:
                        unresolved_edges.add(call.func.attr)
                    if call.func.attr == "add_edge":
                        source_arg = argument(call, 0, "start_key")
                        target_arg = argument(call, 1, "end_key")
                        source_args = (
                            source_arg.elts
                            if isinstance(source_arg, (ast.List, ast.Tuple))
                            else [source_arg]
                        )
                        sources = [
                            boundary(item) if item else None for item in source_args
                        ]
                        target = boundary(target_arg) if target_arg else None
                        if (
                            len(call.args) > 2
                            or any(
                                item.arg not in {"start_key", "end_key"}
                                for item in call.keywords
                            )
                            or not sources
                            or any(source is None for source in sources)
                            or target is None
                        ):
                            unresolved_edges.add(call.func.attr)
                        else:
                            actual_edges.extend(
                                (index, source, target) for source in sources
                            )
                    if call.func.attr == "add_conditional_edges":
                        source_arg = argument(call, 0, "source")
                        path_arg = argument(call, 1, "path")
                        path_map = argument(call, 2, "path_map")
                        source = boundary(source_arg) if source_arg else None
                        if isinstance(path_map, ast.Dict) and all(
                            key is not None for key in path_map.keys
                        ):
                            destinations = path_map.values
                        elif isinstance(path_map, (ast.List, ast.Tuple)):
                            destinations = path_map.elts
                        else:
                            destinations = []
                        targets = [boundary(value) for value in destinations]
                        if (
                            len(call.args) > 3
                            or any(
                                item.arg not in {"source", "path", "path_map"}
                                for item in call.keywords
                            )
                            or source is None
                            or source not in conditional_sources
                            or source in emitted_conditional_sources
                            or not isinstance(path_arg, ast.Name)
                            or not targets
                            or any(target is None for target in targets)
                        ):
                            unresolved_edges.add(call.func.attr)
                        else:
                            callbacks = functions.get(path_arg.id, [])
                            if not callbacks:
                                unresolved_edges.add(call.func.attr)
                                continue
                            definition, callback = callbacks[-1]
                            if (
                                definition >= index
                                or _rebound_before_registration(
                                    statements, path_arg.id, definition, index
                                )
                                or not _scalar_route_matches(callback, path_map)
                            ):
                                unresolved_edges.add(call.func.attr)
                                continue
                            emitted_conditional_sources.add(source)
                            actual_edges.extend(
                                (index, source, target) for target in targets
                            )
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
        graph_start = graph_builds[0] if graph_builds else -1
        graph_end = compiled[0] if compiled else -1
        # A helper can be defined anywhere and called before compilation.
        issues.extend(
            {"code": "unproven_emitted_edges", "method": method}
            for method in sorted(unresolved_edges)
        )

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
            if not _registered_handler_proven(
                tool.node,
                registrations,
                functions,
                statements,
                graph_start,
                graph_end,
                required_tool_node_code(contract, tool.tool_id),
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
                elif source_tool and target_tool:
                    if source_tool.node == target_tool.node or _reachable(
                        emitted_graph, "START", target_tool.node, avoid=source_tool.node
                    ):
                        issues.append(
                            {
                                "code": "bypassed_emitted_tool_producer",
                                "tool_id": target_tool.tool_id,
                            }
                        )
                    elif not _producer_corridor_preserves_state(
                        emitted_graph,
                        source_tool.node,
                        target_tool.node,
                        registrations,
                        functions,
                        statements,
                        graph_start,
                        graph_end,
                        {
                            tool.node: required_tool_node_code(contract, tool.tool_id)
                            for tool in required
                        },
                    ):
                        issues.append(
                            {
                                "code": "unproven_tool_data_path",
                                "tool_id": target_tool.tool_id,
                                "field": mapping.state_field,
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
                consumed = bool(
                    _registered_handler_proven(
                        node,
                        registrations,
                        functions,
                        statements,
                        graph_start,
                        graph_end,
                        required_state_consumer_code(contract, node),
                    )
                    and _reachable(emitted_graph, producer.node, node)
                    and not _reachable(
                        emitted_graph, "START", node, avoid=producer.node
                    )
                    and _producer_corridor_preserves_state(
                        emitted_graph,
                        producer.node,
                        node,
                        registrations,
                        functions,
                        statements,
                        graph_start,
                        graph_end,
                        {
                            tool.node: required_tool_node_code(contract, tool.tool_id)
                            for tool in required
                        },
                    )
                    and _downstream_preserves_output(
                        emitted_graph,
                        node,
                        registrations,
                        functions,
                        statements,
                        graph_start,
                        graph_end,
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
