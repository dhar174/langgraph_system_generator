"""Offline examples for explicit required-tool planning contracts."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langgraph_system_generator.generator.agents.graph_designer import GraphDesigner
from langgraph_system_generator.generator.agents.notebook_composer import (
    NotebookComposer,
)
from langgraph_system_generator.generator.agents.toolchain_engineer import (
    ToolchainEngineer,
)
from langgraph_system_generator.generator.graph_design_registry import (
    build_graph_exports,
    get_graph_design_registry,
    normalize_graph_design,
    normalize_router_examples,
)
from langgraph_system_generator.generator.state import (
    NotebookPlan,
    ToolPlanningFeedback,
    ToolSpec,
)
from langgraph_system_generator.generator.tool_contract import (
    validate_tool_data_contract,
)
from langgraph_system_generator.generator.tool_registry import get_tool_registry
from langgraph_system_generator.utils.error_handling import GenerationError


def _endpoint(kind, field, tool_id=None):
    value = {"kind": kind, "field": field}
    if tool_id is not None:
        value["tool_id"] = tool_id
    return value


@pytest.mark.parametrize("invalid_field", ["route", "remaining", "unknown"])
def test_router_examples_cannot_set_routing_or_undeclared_state(invalid_field):
    examples = {
        "supported": {"prompt": "Show my budget", "inputs": {"income": 3000}},
        "unsupported": {"prompt": "Weather forecast", "inputs": {}},
    }
    schema = {"income": "number", "route": "string"}
    accepted = normalize_router_examples(examples, schema)
    assert accepted["supported"].inputs == {"income": 3000}
    assert accepted["unsupported"].prompt == "Weather forecast"
    examples["supported"]["inputs"][invalid_field] = 1
    assert normalize_router_examples(examples, schema) == {}


@pytest.fixture
def budget_contract():
    state_fields = {
        "income": "number",
        "expenses": "number",
        "savings": "number",
        "processed_income": "number",
        "processed_expenses": "number",
        "remaining": "number",
        "processed_savings": "number",
        "validated": "boolean",
    }
    tools = [
        {
            "tool_id": "data_processor",
            "node": "calculate",
            "required": True,
            "execution_path": "deterministic_node",
            "inputs": {"income": "number", "expenses": "number", "savings": "number"},
            "outputs": {
                "monthly_income": "number",
                "monthly_expenses": "number",
                "monthly_savings": "number",
                "remaining": "number",
            },
        },
        {
            "tool_id": "schema_validator",
            "node": "validate",
            "required": True,
            "execution_path": "deterministic_node",
            "inputs": {
                "total_income": "number",
                "total_expenses": "number",
                "total_savings": "number",
                "remaining": "number",
            },
            "outputs": {"valid": "boolean"},
        },
    ]
    mappings = [
        {
            "from": _endpoint("state", name),
            "to": _endpoint("tool", name, "data_processor"),
        }
        for name in ("income", "expenses", "savings")
    ]
    for output, target, state in (
        ("monthly_income", "total_income", "processed_income"),
        ("monthly_expenses", "total_expenses", "processed_expenses"),
        ("monthly_savings", "total_savings", "processed_savings"),
        ("remaining", "remaining", "remaining"),
    ):
        mappings.append(
            {
                "from": _endpoint("tool", output, "data_processor"),
                "to": _endpoint("tool", target, "schema_validator"),
                "state_field": state,
            }
        )
    mappings.append(
        {
            "from": _endpoint("tool", "valid", "schema_validator"),
            "to": _endpoint("state", "validated"),
        }
    )
    return {
        "schema_version": 1,
        "state_fields": state_fields,
        "tools": tools,
        "mappings": mappings,
    }


@pytest.fixture
def budget_workflow(budget_contract):
    return {
        "architecture_type": "router",
        "entry_point": "calculate",
        "state_schema": {
            name: typ for name, typ in budget_contract["state_fields"].items()
        },
        "nodes": [
            {"name": "calculate", "purpose": "calculate"},
            {"name": "validate", "purpose": "validate"},
        ],
        "edges": [{"from": "calculate", "to": "validate"}],
        "tool_reachability": [
            {
                "tool_id": tool["tool_id"],
                "node": tool["node"],
                "execution_path": tool["execution_path"],
            }
            for tool in budget_contract["tools"]
        ],
        "tool_data_contract": budget_contract,
    }


@pytest.fixture
def planned_tools():
    return [
        ToolSpec(tool_id=tool_id, name=tool_id, category="test", purpose="fixture")
        for tool_id in ("data_processor", "schema_validator")
    ]


def test_contract_survives_graph_normalization_and_export(
    budget_workflow, budget_contract, planned_tools
):
    registration = get_graph_design_registry().get("router")
    graph = normalize_graph_design(budget_workflow, "router", registration)
    exports = build_graph_exports(graph, registration)
    assert graph.to_workflow_design_payload()["tool_data_contract"] == budget_contract
    assert exports.schema["tool_data_contract"] == budget_contract
    contract, issues = validate_tool_data_contract(
        budget_contract, budget_workflow, planned_tools
    )
    assert contract is not None
    assert issues == []


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("missing_binding", "missing_graph_binding"),
        ("incompatible", "incompatible_fields"),
        ("missing_mapping", "input_mapping"),
        ("unreachable", "unreachable_consumer"),
        ("missing_tool", "missing_planned_tool"),
        ("optional_producer", "optional_producer"),
        ("implicit_producer", "ambiguous_state_producer"),
        ("protected_state", "reserved_state_field"),
        ("bypass", "bypassed_tool_producer"),
        ("self_mapping", "bypassed_tool_producer"),
    ],
)
def test_required_contract_fails_before_composition(
    budget_workflow, planned_tools, fault, expected
):
    workflow = deepcopy(budget_workflow)
    tools = list(planned_tools)
    if fault == "missing_binding":
        workflow["tool_reachability"].pop()
    elif fault == "incompatible":
        workflow["tool_data_contract"]["tools"][1]["inputs"]["total_income"] = "string"
    elif fault == "missing_mapping":
        workflow["tool_data_contract"]["mappings"].pop(0)
    elif fault == "unreachable":
        workflow["edges"] = []
    elif fault == "optional_producer":
        workflow["tool_data_contract"]["tools"][0]["required"] = False
    elif fault == "implicit_producer":
        mapping = workflow["tool_data_contract"]["mappings"][3]
        mapping["to"] = _endpoint("state", "processed_income")
        mapping.pop("state_field")
        workflow["tool_data_contract"]["mappings"].append(
            {
                "from": _endpoint("state", "processed_income"),
                "to": _endpoint("tool", "total_income", "schema_validator"),
            }
        )
    elif fault == "protected_state":
        workflow["state_schema"]["route_history"] = "array"
        workflow["tool_data_contract"]["state_fields"]["route_history"] = "array"
    elif fault == "bypass":
        workflow["entry_point"] = "choose"
        workflow["nodes"].append({"name": "choose", "purpose": "choose a path"})
        workflow["conditional_edges"] = [
            {"from": "choose", "branches": {"budget": "calculate", "direct": "validate"}}
        ]
    elif fault == "self_mapping":
        workflow["tool_data_contract"]["mappings"][0] = {
            "from": _endpoint("tool", "monthly_income", "data_processor"),
            "to": _endpoint("tool", "income", "data_processor"),
            "state_field": "processed_income",
        }
    else:
        tools.pop()
    with pytest.raises(GenerationError) as error:
        ToolchainEngineer._planning_result(workflow, tools, ToolPlanningFeedback())
    assert error.value.code == "required_tool_contract_invalid"
    assert error.value.phase == "tool_planning"
    assert expected in {issue["code"] for issue in error.value.details["issues"]}


def test_required_tool_producer_check_allows_unrelated_branch(budget_workflow, planned_tools):
    workflow = deepcopy(budget_workflow)
    workflow["entry_point"] = "choose"
    workflow["nodes"].extend(
        [
            {"name": "choose", "purpose": "choose a path"},
            {"name": "other", "purpose": "handle another request"},
        ]
    )
    workflow["conditional_edges"] = [
        {"from": "choose", "branches": {"budget": "calculate", "other": "other"}}
    ]
    contract, issues = validate_tool_data_contract(
        workflow["tool_data_contract"], workflow, planned_tools
    )
    assert contract is not None
    assert issues == []


@pytest.mark.parametrize(
    "name", ["last_routed_message_id", "last_routed_message_fingerprint"]
)
def test_router_owned_state_fields_are_reserved(budget_workflow, planned_tools, name):
    workflow = deepcopy(budget_workflow)
    workflow["state_schema"][name] = "string"
    workflow["tool_data_contract"]["state_fields"][name] = "string"
    _, issues = validate_tool_data_contract(
        workflow["tool_data_contract"], workflow, planned_tools
    )
    assert "reserved_state_field" in {issue.code for issue in issues}


def test_legacy_and_optional_tools_are_not_blocked(budget_workflow):
    assert validate_tool_data_contract(None, budget_workflow, [])[1] == []
    optional = deepcopy(budget_workflow["tool_data_contract"])
    for tool in optional["tools"]:
        tool["required"] = False
    assert validate_tool_data_contract(optional, {}, [])[1] == []
    optional["schema_version"] = 999
    feedback = ToolPlanningFeedback()
    ToolchainEngineer._planning_result({"tool_data_contract": optional}, [], feedback)
    assert feedback.warnings


@pytest.mark.parametrize("required_consumer", ["tool", "state"])
def test_additional_optional_consumer_is_advisory(
    budget_workflow, planned_tools, required_consumer
):
    from langgraph_system_generator.notebook.required_tool_execution import (
        required_tool_node_code,
    )

    workflow = deepcopy(budget_workflow)
    contract = workflow["tool_data_contract"]
    contract["tools"].append(
        {
            "tool_id": "optional_observer",
            "node": "observe",
            "required": False,
            "execution_path": "deterministic_node",
            "inputs": {"amount": "string"},
            "outputs": {},
        }
    )
    contract["mappings"].append(
        {
            "from": _endpoint("tool", "monthly_income", "data_processor"),
            "to": _endpoint("tool", "amount", "optional_observer"),
            "state_field": "optional_income",
        }
    )
    if required_consumer == "state":
        mapping = contract["mappings"][3]
        mapping["to"] = _endpoint("state", "processed_income")
        mapping.pop("state_field")
        contract["tools"][1]["inputs"].pop("total_income")

    parsed, issues = validate_tool_data_contract(contract, workflow, planned_tools)
    assert parsed is not None and issues == []
    code = required_tool_node_code(parsed, "data_processor")
    assert "processed_income" in code
    assert "optional_income" not in code
    assert "optional_observer" not in code


def test_optional_consumer_alone_does_not_satisfy_required_output(
    budget_workflow, planned_tools
):
    workflow = deepcopy(budget_workflow)
    contract = workflow["tool_data_contract"]
    contract["tools"][1]["inputs"].pop("total_income")
    contract["mappings"].pop(3)
    contract["tools"].append(
        {
            "tool_id": "optional_observer",
            "node": "observe",
            "required": False,
            "execution_path": "deterministic_node",
            "inputs": {"amount": "number"},
            "outputs": {},
        }
    )
    contract["mappings"].append(
        {
            "from": _endpoint("tool", "monthly_income", "data_processor"),
            "to": _endpoint("tool", "amount", "optional_observer"),
            "state_field": "optional_income",
        }
    )
    with pytest.raises(GenerationError) as error:
        ToolchainEngineer._planning_result(
            workflow, planned_tools, ToolPlanningFeedback()
        )
    assert any(
        issue["code"] == "output_mapping" and issue["tool_id"] == "data_processor"
        for issue in error.value.details["issues"]
    )


@pytest.mark.parametrize(
    "case", ["producer", "missing_flag", "ambiguous_flag", "duplicate_id"]
)
def test_malformed_optional_is_not_filtered_when_ambiguous_or_a_producer(
    budget_workflow, planned_tools, case
):
    workflow = deepcopy(budget_workflow)
    contract = workflow["tool_data_contract"]
    optional = {
        "tool_id": "optional_observer",
        "node": "observe",
        "required": False,
        "execution_path": "deterministic_node",
        "inputs": {"amount": "unknown_type"},
        "outputs": {},
    }
    if case == "producer":
        contract["mappings"].append(
            {
                "from": _endpoint("tool", "amount", "optional_observer"),
                "to": _endpoint("tool", "total_income", "schema_validator"),
                "state_field": "processed_income",
            }
        )
    elif case == "missing_flag":
        optional.pop("required")
    elif case == "ambiguous_flag":
        optional["required"] = "false"
    else:
        optional["tool_id"] = "data_processor"
    contract["tools"].append(optional)
    with pytest.raises(GenerationError) as error:
        ToolchainEngineer._planning_result(
            workflow, planned_tools, ToolPlanningFeedback()
        )
    assert any(
        issue["code"] == "invalid_contract" for issue in error.value.details["issues"]
    )


def test_unplanned_graph_claim_is_not_marked_executable():
    from langgraph_system_generator.qa.summary import build_tool_contract_summary

    summary = build_tool_contract_summary(
        [],
        {
            "schema": {
                "tool_reachability": [
                    {
                        "tool_id": "unknown",
                        "node": "tools",
                        "execution_path": "tool_node",
                    }
                ]
            }
        },
    )
    assert summary["executable_tools"] == []
    assert summary["unclassified_tools"][0]["status"] == "missing_planned_tool"


@pytest.mark.asyncio
async def test_real_design_and_planner_paths_keep_the_contract(budget_workflow):
    from langchain_core.messages import AIMessage

    budget_workflow["nodes"].extend(
        [
            {"name": "result", "purpose": "present result"},
            {"name": "terminal", "role": "terminal", "purpose": "finish"},
        ]
    )
    budget_workflow["edges"].extend(
        [
            {"from": "validate", "to": "result"},
            {"from": "result", "to": "terminal"},
        ]
    )
    budget_workflow["tool_data_contract"]["mappings"][-1]["consumer_node"] = "result"
    designer = GraphDesigner.__new__(GraphDesigner)
    designer.registry = get_graph_design_registry()
    designer.llm = SimpleNamespace(
        ainvoke=AsyncMock(return_value=AIMessage(content=json.dumps(budget_workflow)))
    )
    design = await designer.design_workflow({"architecture_type": "router"}, [])
    assert not design.feedback.fallback_used
    workflow = design.to_workflow_design_payload()
    assert workflow["tool_data_contract"] == budget_workflow["tool_data_contract"]
    assert (
        design.exports.schema["tool_data_contract"]
        == budget_workflow["tool_data_contract"]
    )
    assert "tool_data_contract" in designer.llm.ainvoke.call_args.args[0][0].content
    assert "consumer_node" in designer.llm.ainvoke.call_args.args[0][0].content

    engineer = ToolchainEngineer.__new__(ToolchainEngineer)
    engineer.registry = get_tool_registry().clone()
    suggestions = [
        {"tool_id": name, "purpose": "required fixture"}
        for name in ("data_processor", "schema_validator")
    ]
    engineer.llm = SimpleNamespace(
        ainvoke=AsyncMock(return_value=AIMessage(content=json.dumps(suggestions)))
    )
    plan = await engineer.plan_tools(workflow, [])
    assert {tool.tool_id for tool in plan.tools} == {
        "data_processor",
        "schema_validator",
    }
    assert '"monthly_income"' in engineer.llm.ainvoke.call_args.args[0][1].content


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["missing", "true", None])
@pytest.mark.parametrize("invalid_graph", ["validation", "parse"])
async def test_invalid_graph_does_not_discard_ambiguous_contract(
    budget_workflow, flag, invalid_graph
):
    from langchain_core.messages import AIMessage

    workflow = deepcopy(budget_workflow)
    tool = workflow["tool_data_contract"]["tools"][0]
    if flag == "missing":
        tool.pop("required")
    else:
        tool["required"] = flag
    workflow["tool_data_contract"]["tools"][1]["required"] = False
    if invalid_graph == "validation":
        workflow["entry_point"] = "missing"
    else:
        workflow["edges"] = [{"from": "calculate"}]
    designer = GraphDesigner.__new__(GraphDesigner)
    designer.registry = get_graph_design_registry()
    designer.llm = SimpleNamespace(
        ainvoke=AsyncMock(return_value=AIMessage(content=json.dumps(workflow)))
    )
    with pytest.raises(GenerationError) as error:
        await designer.design_workflow({"architecture_type": "router"}, [])
    assert error.value.code == "required_tool_graph_invalid"
    assert designer.llm.ainvoke.await_count == 1


@pytest.mark.asyncio
async def test_invalid_graph_all_explicit_optional_still_uses_fallback(budget_workflow):
    from langchain_core.messages import AIMessage

    workflow = deepcopy(budget_workflow)
    for tool in workflow["tool_data_contract"]["tools"]:
        tool["required"] = False
    workflow["entry_point"] = "missing"
    designer = GraphDesigner.__new__(GraphDesigner)
    designer.registry = get_graph_design_registry()
    designer.llm = SimpleNamespace(
        ainvoke=AsyncMock(return_value=AIMessage(content=json.dumps(workflow)))
    )
    result = await designer.design_workflow({"architecture_type": "router"}, [])
    assert result.feedback.fallback_used
    assert designer.llm.ainvoke.await_count == 1


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("missing", "invalid_state_consumer"),
        ("self", "invalid_state_consumer"),
        ("terminal", "invalid_state_consumer"),
        ("router", "invalid_state_consumer"),
        ("unreachable", "unreachable_state_consumer"),
        ("bypass", "bypassed_state_producer"),
        ("wrong_mapping", "invalid_state_consumer"),
    ],
)
def test_declared_state_consumer_must_be_eligible_and_downstream(
    budget_workflow, planned_tools, fault, expected
):
    workflow = deepcopy(budget_workflow)
    workflow["nodes"].extend(
        [
            {"name": "result", "purpose": "present result"},
            {"name": "terminal", "role": "terminal", "purpose": "finish"},
            {"name": "router", "role": "router", "purpose": "route"},
            {"name": "orphan", "purpose": "unreachable"},
        ]
    )
    workflow["edges"].extend(
        [
            {"from": "validate", "to": "result"},
            {"from": "result", "to": "terminal"},
            {"from": "router", "to": "terminal"},
            {"from": "orphan", "to": "terminal"},
        ]
    )
    consumer = {
        "missing": "missing",
        "self": "validate",
        "terminal": "terminal",
        "router": "router",
        "unreachable": "orphan",
    }.get(fault, "result")
    mapping = workflow["tool_data_contract"]["mappings"][-1]
    mapping["consumer_node"] = consumer
    if fault == "wrong_mapping":
        mapping.pop("consumer_node")
        workflow["tool_data_contract"]["mappings"][0]["consumer_node"] = consumer
    if fault == "bypass":
        workflow["entry_point"] = "router"
        workflow["edges"].extend(
            [
                {"from": "router", "to": "calculate"},
                {"from": "router", "to": "result"},
            ]
        )
    with pytest.raises(GenerationError) as error:
        ToolchainEngineer._planning_result(
            workflow, planned_tools, ToolPlanningFeedback()
        )
    assert error.value.code == "required_tool_contract_invalid"
    assert expected in {item["code"] for item in error.value.details["issues"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path", ["deterministic_node", "tool_node"])
@pytest.mark.parametrize("malformed_optional", [False, True])
async def test_composed_budget_graph_consumes_real_tool_results(
    budget_workflow, planned_tools, execution_path, malformed_optional
):
    """Exercise generated node/graph cells with two synthetic tools and a fake model."""
    from langchain_core.messages import AIMessage, HumanMessage

    workflow = deepcopy(budget_workflow)
    workflow["tool_data_contract"]["tools"][0]["execution_path"] = execution_path
    workflow["tool_reachability"][0]["execution_path"] = execution_path
    if malformed_optional:
        workflow["tool_data_contract"]["tools"].append(
            {
                "tool_id": "optional_observer",
                "node": "observe",
                "required": False,
                "execution_path": "deterministic_node",
                "inputs": {"amount": "unknown_type"},
                "outputs": {},
            }
        )
        workflow["tool_data_contract"]["mappings"].append(
            {
                "from": _endpoint("tool", "monthly_income", "data_processor"),
                "to": _endpoint("tool", "amount", "optional_observer"),
                "state_field": "optional_income",
            }
        )
    workflow["entry_point"] = "choose"
    workflow["nodes"] = [
        {"name": "choose", "role": "router", "purpose": "choose budget or other"},
        *workflow["nodes"],
        {"name": "result", "purpose": "consume validated result"},
        {"name": "other", "purpose": "unselected branch"},
        {"name": "terminal", "role": "terminal", "purpose": "finish"},
    ]
    workflow["edges"] = [
        {"from": "calculate", "to": "validate"},
        {"from": "validate", "to": "result"},
        {"from": "result", "to": "terminal"},
        {"from": "other", "to": "terminal"},
    ]
    workflow["conditional_edges"] = [
        {"from": "choose", "branches": {"budget": "calculate", "other": "other"}}
    ]
    workflow["terminal_nodes"] = ["terminal"]
    workflow["checkpointing"] = False
    workflow["execution_examples"] = {
        "supported": {
            "prompt": "show my budget",
            "inputs": {"income": 3000, "expenses": 1000, "savings": 200},
        },
        "unsupported": {"prompt": "other", "inputs": {}},
    }
    next(
        mapping
        for mapping in workflow["tool_data_contract"]["mappings"]
        if mapping["to"] == _endpoint("state", "validated")
    )["consumer_node"] = "result"
    workflow["tool_data_contract"]["mappings"].append(
        {
            "from": _endpoint("tool", "remaining", "data_processor"),
            "to": _endpoint("state", "remaining"),
            "consumer_node": "result",
        }
    )
    tools = [item.model_dump() for item in planned_tools]
    planning_feedback = ToolPlanningFeedback()
    ToolchainEngineer._planning_result(workflow, planned_tools, planning_feedback)
    assert bool(planning_feedback.warnings) is malformed_optional

    sources = {
        "data_processor": '''from langchain_core.tools import tool
@tool
def data_processor(income: float, expenses: float, savings: float) -> dict:
    """Calculate the remaining balance."""
    calls.append(
        ("processor", {"income": income, "expenses": expenses, "savings": savings})
    )
    if min(income, expenses, savings) < 0:
        raise ValueError("negative amounts are invalid")
    return {
        "monthly_income": income,
        "monthly_expenses": expenses,
        "monthly_savings": savings,
        "remaining": income - expenses - savings,
    }
''',
        "schema_validator": '''from langchain_core.tools import tool
@tool
def schema_validator(
    total_income: float, total_expenses: float, total_savings: float, remaining: float
) -> dict:
    """Validate the calculated balance."""
    calls.append(("validator", {
        "total_income": total_income,
        "total_expenses": total_expenses,
        "total_savings": total_savings,
        "remaining": remaining,
    }))
    return {"valid": remaining == total_income - total_expenses - total_savings}
''',
    }
    composer = NotebookComposer()
    composer._generate_tool_implementation = AsyncMock(
        side_effect=lambda tool, **_: sources[tool["tool_id"]]
    )
    composition = await composer.compose_notebook(
        NotebookPlan(title="Budget fixture", architecture_type="router"),
        workflow,
        tools,
        {"architecture_type": "router"},
        tool_planning_feedback=planning_feedback,
    )
    state_cells = [cell for cell in composition.cells if cell.section == "state"]
    tool_cells = [cell for cell in composition.cells if cell.section == "tools"]
    node_cells = [cell for cell in composition.cells if cell.section == "nodes"]
    graph_cell = next(
        cell
        for cell in composition.cells
        if cell.section == "graph" and "CANONICAL_GRAPH_SPEC =" in cell.content
    )
    schema = composer._canonical_graph_schema(workflow)
    graph_code = graph_cell.content
    from langgraph_system_generator.notebook.composer import (
        NotebookComposer as NotebookFileComposer,
    )
    from langgraph_system_generator.qa.required_tools import RequiredToolContractRule
    from langgraph_system_generator.qa.validators import NotebookValidationContext

    all_cells = list(composition.cells)

    def validate_cells(cells):
        notebook = NotebookFileComposer().build_notebook(cells)
        return RequiredToolContractRule().validate_candidate(
            NotebookValidationContext.from_notebook("<fixture>", notebook),
            expected_workflow=workflow,
            planned_tools=tools,
        )

    report = validate_cells(all_cells)
    assert report is not None and report.passed, report.evidence
    assert report.evidence["scope"] == "static_structure"
    branch_statement = (
        'workflow.add_conditional_edges("choose", _route_from_choose_0, '
        '{"budget": "calculate", "other": "other"})'
    )
    keyword_path_map = branch_statement.replace(', {"budget":', ', path_map={"budget":')
    equivalent = [cell.model_copy(deep=True) for cell in all_cells]
    graph_cell = next(cell for cell in equivalent if branch_statement in cell.content)
    graph_cell.content = graph_cell.content.replace(branch_statement, keyword_path_map)
    equivalent_report = validate_cells(equivalent)
    assert equivalent_report is not None and equivalent_report.passed

    bypassed = [cell.model_copy(deep=True) for cell in all_cells]
    bypassed_graph_cell = next(
        cell for cell in bypassed if branch_statement in cell.content
    )
    bypassed_graph_cell.content = bypassed_graph_cell.content.replace(
        '{"budget": "calculate", "other": "other"}',
        '{"budget": "calculate", "other": "validate"}',
    )
    bypassed_report = validate_cells(bypassed)
    assert bypassed_report is not None and not bypassed_report.passed
    assert "bypassed_emitted_tool_producer" in {
        issue["code"] for issue in bypassed_report.evidence["issues"]
    }

    compile_call = "graph = workflow.compile("
    for extra_edge, expected_code in (
        (
            'workflow.add_conditional_edges("terminal", lambda state: "other")',
            "unproven_emitted_edges",
        ),
        (
            'workflow.add_conditional_edges("choose", lambda state: "result")',
            "unproven_emitted_edges",
        ),
        (
            (
                'workflow.add_conditional_edges("terminal", lambda state: "other", '
                'path_map={"other": "other"})'
            ),
            "unproven_emitted_edges",
        ),
        (
            'workflow.add_conditional_edges("terminal", lambda state: "other", ["other"])',
            "unproven_emitted_edges",
        ),
        (
            'workflow.add_conditional_edges("terminal", lambda state: Send("other", state), {"done": END})',
            "unproven_emitted_edges",
        ),
        (
            'workflow.add_conditional_edges("choose", _route_from_choose_0, {"budget": "calculate", "other": "other"})',
            "unproven_emitted_edges",
        ),
        (
            'workflow.add_edge("terminal", unknown_destination)',
            "unproven_emitted_edges",
        ),
        ('workflow.set_finish_point("other")', "unproven_emitted_edges"),
        (
            'if True:\n    workflow.add_conditional_edges("terminal", lambda state: "other")',
            "unproven_emitted_edges",
        ),
    ):
        broken = [cell.model_copy(deep=True) for cell in all_cells]
        graph_cell = next(cell for cell in broken if compile_call in cell.content)
        graph_cell.content = graph_cell.content.replace(
            compile_call, f"{extra_edge}\n{compile_call}", 1
        )
        failed = validate_cells(broken)
        assert failed is not None and not failed.passed, extra_edge
        assert failed.severity == "error"
        assert expected_code in {item["code"] for item in failed.evidence["issues"]}

    broken = [cell.model_copy(deep=True) for cell in all_cells]
    graph_cell = next(cell for cell in broken if compile_call in cell.content)
    graph_cell.content = (
        "def add_late_route():\n"
        '    workflow.add_conditional_edges("terminal", lambda state: "other")\n\n'
        + graph_cell.content.replace(
            compile_call, f"add_late_route()\n{compile_call}", 1
        )
    )
    failed = validate_cells(broken)
    assert failed is not None and not failed.passed
    assert {
        "code": "unproven_emitted_edges",
        "method": "add_conditional_edges",
    } in failed.evidence["issues"]

    broken = [cell.model_copy(deep=True) for cell in all_cells]
    graph_cell = next(
        cell for cell in broken if "def _route_from_choose_0(" in cell.content
    )
    graph_cell.content = graph_cell.content.replace(
        "        return value", '        return Send("result", state)', 1
    )
    failed = validate_cells(broken)
    assert failed is not None and not failed.passed
    assert {
        "code": "unproven_emitted_edges",
        "method": "add_conditional_edges",
    } in failed.evidence["issues"]

    for fragment in (
        "TOOLS_BY_ID =",
        "def validate_node(state: WorkflowState)",
        "state['validated']",
        '"monthly_income": income',
        'workflow.add_edge("calculate", "validate")',
        'workflow.add_edge(START, "choose")',
        branch_statement,
    ):
        broken = [cell.model_copy(deep=True) for cell in all_cells]
        matching = next(cell for cell in reversed(broken) if fragment in cell.content)
        matching.content = matching.content.replace(
            fragment,
            fragment.replace("TOOLS_BY_ID =", "OTHER_REGISTRY =")
            .replace("def validate_node", "def replaced_node")
            .replace("state['validated']", "True")
            .replace('"monthly_income": income', '"monthly_income": "bad"')
            .replace('workflow.add_edge("calculate", "validate")', "# edge removed")
            .replace('workflow.add_edge(START, "choose")', "# entry removed")
            .replace(
                branch_statement,
                "# branch removed",
            ),
            1,
        )
        failed = validate_cells(broken)
        assert failed is not None and not failed.passed, fragment
        assert failed.severity == "error"

    broken = [cell.model_copy(deep=True) for cell in all_cells]
    terminal = next(cell for cell in broken if "def terminal_node(" in cell.content)
    terminal.content = terminal.content.replace(
        "return {}", 'return {"final_output": "replaced"}'
    )
    failed = validate_cells(broken)
    assert failed is not None and not failed.passed
    assert "unproven_state_consumer" in {
        issue["code"] for issue in failed.evidence["issues"]
    }
    decorated = [cell.model_copy(deep=True) for cell in all_cells]
    terminal = next(cell for cell in decorated if "def terminal_node(" in cell.content)
    terminal.content = terminal.content.replace(
        "def terminal_node(", "@unknown_wrapper\ndef terminal_node(", 1
    )
    failed = validate_cells(decorated)
    assert failed is not None and not failed.passed
    assert "unproven_state_consumer" in {
        issue["code"] for issue in failed.evidence["issues"]
    }
    for node, expected in (
        ("terminal", "unproven_state_consumer"),
        ("result", "unproven_state_consumer"),
        ("validate", "unproven_registered_tool_path"),
    ):
        broken = [cell.model_copy(deep=True) for cell in all_cells]
        registration = f'workflow.add_node("{node}", {node}_node)'
        graph_cell = next(cell for cell in broken if registration in cell.content)
        graph_cell.content = graph_cell.content.replace(
            registration,
            f'{node}_node = lambda state: {{"remaining": 0}}\n{registration}',
            1,
        )
        failed = validate_cells(broken)
        assert failed is not None and not failed.passed
        assert expected in {issue["code"] for issue in failed.evidence["issues"]}

    middle_workflow = deepcopy(workflow)
    middle_workflow["nodes"].append({"name": "middle", "purpose": "extra worker"})
    middle_workflow["edges"] = [
        edge
        for edge in middle_workflow["edges"]
        if edge != {"from": "calculate", "to": "validate"}
    ] + [
        {"from": "calculate", "to": "middle"},
        {"from": "middle", "to": "validate"},
    ]
    middle_composition = await composer.compose_notebook(
        NotebookPlan(title="Budget fixture", architecture_type="router"),
        middle_workflow,
        tools,
        {"architecture_type": "router"},
        tool_planning_feedback=planning_feedback,
    )
    for body, expected_pass in (
        ("return {}", True),
        ('return {"remaining": 0}', False),
    ):
        middle_cells = [cell.model_copy(deep=True) for cell in middle_composition.cells]
        worker = next(
            cell for cell in middle_cells if "def middle_node(" in cell.content
        )
        worker.content = f"def middle_node(state: WorkflowState) -> dict:\n    {body}\n"
        notebook = NotebookFileComposer().build_notebook(middle_cells)
        middle_report = RequiredToolContractRule().validate_candidate(
            NotebookValidationContext.from_notebook("<fixture>", notebook),
            expected_workflow=middle_workflow,
            planned_tools=tools,
        )
        assert middle_report is not None and middle_report.passed is expected_pass
        if not expected_pass:
            assert any(
                issue["code"] == "unproven_state_consumer"
                and issue["field"] == "remaining"
                for issue in middle_report.evidence["issues"]
            )
            assert any(
                issue["code"] == "unproven_tool_data_path"
                and issue["field"] == "remaining"
                for issue in middle_report.evidence["issues"]
            )
    for original, replacement in (
        (
            '{"budget": "calculate", "other": "other"}',
            '{"budget": "calculate", "other": "result"}',
        ),
        (
            'workflow.add_edge("terminal", END)',
            'workflow.add_edge("terminal", END)\nworkflow.add_edge("terminal", "result")',
        ),
    ):
        broken = [cell.model_copy(deep=True) for cell in all_cells]
        graph_cell = next(cell for cell in broken if original in cell.content)
        graph_cell.content = graph_cell.content.replace(original, replacement)
        failed = validate_cells(broken)
        assert failed is not None and not failed.passed
        assert "unproven_state_consumer" in {
            issue["code"] for issue in failed.evidence["issues"]
        }

    from langgraph_system_generator.generator.nodes import (
        package_outputs_node,
        static_qa_node,
    )
    from langgraph_system_generator.generator.state import GenerationContextPack
    from langgraph_system_generator.qa.outcomes import (
        candidate_id,
        derive_generation_outcome,
    )
    from langgraph_system_generator.qa.summary import build_tool_contract_summary

    state = {
        "generated_cells": all_cells,
        "workflow_design": workflow,
        "tools_plan": tools,
    }
    static = await static_qa_node(state)
    good_outcome = derive_generation_outcome(
        static["qa_reports"],
        candidate_sha256=candidate_id(all_cells),
        pipeline="completed",
        has_cells=True,
    )
    assert good_outcome.usability == "no_known_blockers", "\n".join(
        f"{item.rule_id}: {item.message} {item.evidence}"
        for item in static["qa_reports"]
        if not item.passed and item.severity == "error"
    )
    stamped = next(
        item
        for item in static["qa_reports"]
        if item.rule_id == "required_tool_data_contract"
    )
    assert stamped.passed and stamped.evidence["candidate_id"] == candidate_id(
        all_cells
    )
    summary = build_tool_contract_summary(
        tools,
        {"schema": schema},
        static["qa_reports"],
        candidate_sha256=candidate_id(all_cells),
    )
    assert {item["tool_id"] for item in summary["executable_tools"]} == {
        "data_processor",
        "schema_validator",
    }
    assert (
        summary["qa_evidence"]["required_tool_validation"]["scope"]
        == "static_structure"
    )
    packaged = await package_outputs_node(
        {
            **state,
            **static,
            "graph_exports": {"schema": schema},
            "constraints": [],
            "architecture_type": "router",
            "selected_patterns": {"primary": "router"},
            "generation_context_pack": GenerationContextPack(),
        }
    )
    manifest = packaged["artifacts_manifest"]
    assert packaged["generation_complete"] is True
    assert manifest["generation_outcome"]["pipeline"] == "completed"
    assert manifest["generation_outcome"]["static_qa"] == "passed"
    assert manifest["generation_outcome"]["usability"] == "no_known_blockers"
    assert manifest["generation_outcome"]["environment_smoke"]["result"] == "not_run"
    assert (
        manifest["graph_exports"]["schema"]["tool_data_contract"]
        == workflow["tool_data_contract"]
    )
    assert {
        item["tool_id"]
        for item in manifest["tool_contract_summary"]["executable_tools"]
    } == {"data_processor", "schema_validator"}
    stale = build_tool_contract_summary(
        tools,
        {"schema": schema},
        static["qa_reports"],
        candidate_sha256="different-candidate",
    )
    assert not stale["executable_tools"]
    assert {item["validation"] for item in stale["unclassified_tools"]} == {
        "unverified"
    }
    broken = [cell.model_copy(deep=True) for cell in all_cells]
    graph_cell = next(
        cell
        for cell in broken
        if 'workflow.add_edge("calculate", "validate")' in cell.content
    )
    graph_cell.content = graph_cell.content.replace(
        'workflow.add_edge("calculate", "validate")', "# removed"
    )
    bad_static = await static_qa_node({**state, "generated_cells": broken})
    bad_report = next(
        item
        for item in bad_static["qa_reports"]
        if item.rule_id == "required_tool_data_contract"
    )
    assert not bad_report.passed and bad_report.severity == "error"
    assert bad_report.evidence["candidate_id"] == candidate_id(broken)
    outcome = derive_generation_outcome(
        bad_static["qa_reports"],
        candidate_sha256=candidate_id(broken),
        pipeline="completed",
        has_cells=True,
    )
    assert outcome.usability == "blocked"

    calls = []
    bindings = []

    class FakeModel:
        selected = ()

        def with_structured_output(self, schema):
            return SimpleNamespace(
                invoke=lambda messages: schema(
                    route="budget"
                    if "show my budget" in messages[-1].content
                    else "other",
                    reasoning="fixture branch",
                )
            )

        def bind_tools(self, selected):
            bindings.append([tool.name for tool in selected])
            self.selected = selected
            return self

        def invoke(self, messages):
            if not self.selected:
                return AIMessage(content="other")
            arguments = json.loads(messages[0].content.split(": ", 1)[1])
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": self.selected[0].name, "args": arguments, "id": "call-1"}
                ],
            )

    namespace = {"calls": calls, "make_llm": lambda **_: FakeModel()}
    for cell in [*state_cells, *tool_cells, *node_cells]:
        if cell.cell_type == "code":
            exec(cell.content, namespace)  # noqa: S102 - trusted synthetic fixture only
    exec(graph_code, namespace)  # noqa: S102 - trusted synthetic fixture only
    compiled = namespace["graph"]
    result = compiled.invoke(
        {
            "messages": [HumanMessage(content="show my budget")],
            "income": 3000,
            "expenses": 1000,
            "savings": 200,
        }
    )
    assert result["remaining"] == 1800
    assert result["validated"] is True
    assert json.loads(result["final_output"]) == {"remaining": 1800, "validated": True}
    assert result["results"]["result"] == result["final_output"]
    rejected = namespace["result_node"]({"remaining": 1800, "validated": False})
    assert json.loads(rejected["final_output"]) == {
        "remaining": 1800,
        "validated": False,
    }
    assert calls == [
        ("processor", {"income": 3000.0, "expenses": 1000.0, "savings": 200.0}),
        (
            "validator",
            {
                "total_income": 3000.0,
                "total_expenses": 1000.0,
                "total_savings": 200.0,
                "remaining": 1800.0,
            },
        ),
    ]
    assert bindings == ([["data_processor"]] if execution_path == "tool_node" else [])
    assert namespace["schema_validator"].invoke(
        {
            "total_income": 3000,
            "total_expenses": 1000,
            "total_savings": 200,
            "remaining": 1700,
        }
    ) == {"valid": False}
    calls.clear()
    assert (
        compiled.invoke({"messages": [HumanMessage(content="other")]})["final_output"]
        == "other"
    )
    assert calls == []

    [demo_cell] = [
        cell for cell in all_cells if cell.section == "execution" and cell.cell_type == "code"
    ]
    assert not compiled.checkpointer
    exec(demo_cell.content, namespace)  # noqa: S102 - trusted synthetic fixture only
    assert namespace["example_results"]["supported"]["remaining"] == 1800
    assert namespace["example_results"]["supported"]["validated"] is True
    assert namespace["example_results"]["unsupported"]["final_output"] == "other"
    assert "remaining" not in namespace["example_results"]["unsupported"]
    assert namespace["final_state"] == namespace["example_results"]["supported"]
    assert [call[0] for call in calls] == ["processor", "validator"]
    calls.clear()

    # Demonstrate the consequences of the rejected bypass on fresh and stale state.
    exec(bypassed_graph_cell.content, namespace)  # noqa: S102 - trusted synthetic fixture
    bypassed_graph = namespace["graph"]
    bypassed_input = {
        "messages": [HumanMessage(content="other")],
        "income": 3000,
        "expenses": 1000,
        "savings": 200,
    }
    with pytest.raises(KeyError, match="processed_income"):
        bypassed_graph.invoke(bypassed_input)
    stale = bypassed_graph.invoke(
        {
            **bypassed_input,
            "processed_income": 1,
            "processed_expenses": 1,
            "processed_savings": 0,
            "remaining": 0,
        }
    )
    assert json.loads(stale["final_output"]) == {"remaining": 0, "validated": True}
    assert [call[0] for call in calls] == ["validator"]
    calls.clear()
    with pytest.raises(ValueError, match="negative amounts"):
        compiled.invoke(
            {
                "messages": [HumanMessage(content="show my budget")],
                "income": -1,
                "expenses": 1000,
                "savings": 200,
            }
        )
    if execution_path == "tool_node":

        class WrongModel(FakeModel):
            def invoke(self, messages):
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": self.selected[0].name,
                            "args": {"income": 1},
                            "id": "bad-call",
                        }
                    ],
                )

        namespace["make_llm"] = lambda **_: WrongModel()
        calls.clear()
        with pytest.raises(ValueError, match="declared arguments"):
            compiled.invoke(
                {
                    "messages": [HumanMessage(content="show my budget")],
                    "income": 3000,
                    "expenses": 1000,
                    "savings": 200,
                }
            )
        assert calls == []
