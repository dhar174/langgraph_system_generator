"""Executable regressions for canonical router decision and terminal semantics."""

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from nbformat.v4 import new_code_cell, new_notebook

from langgraph_system_generator.generator.agents import (
    notebook_composer as composer_module,
)
from langgraph_system_generator.generator.agents.notebook_composer import (
    NotebookComposer,
)
from langgraph_system_generator.generator.canonical_router import canonical_router
from langgraph_system_generator.generator.graph_design_registry import (
    build_graph_exports,
    get_graph_design_registry,
    validate_graph_design,
)
from langgraph_system_generator.generator.state import GraphDesignResult, NotebookPlan
from langgraph_system_generator.qa.validators import (
    CanonicalGraphContractRule,
    NotebookValidationContext,
)
from langgraph_system_generator.utils.config import ModelConfig


def _schema(*, mechanism="conditional_edge", fallback=True, end=False):
    branches = {"billing": "billing_specialist", "technical": "technical_specialist"}
    if fallback:
        branches["other"] = "unsupported_fallback"
    if end:
        branches["stop"] = "END"
    nodes = [
        {
            "name": "request_router",
            "role": "router",
            "purpose": "Choose a support route",
        },
        {
            "name": "billing_specialist",
            "role": "direct_specialist",
            "purpose": "Help with bills",
        },
        {
            "name": "technical_specialist",
            "role": "direct_specialist",
            "purpose": "Help with technical issues",
        },
        {
            "name": "unsupported_fallback",
            "role": "fallback",
            "purpose": "Handle other requests",
        },
        {"name": "terminal", "role": "terminal", "purpose": "Terminate"},
    ]
    if not fallback:
        nodes = [node for node in nodes if node["name"] != "unsupported_fallback"]
    edges = [
        {"from": name, "to": "terminal"} for name in branches.values() if name != "END"
    ]
    return {
        "architecture_type": "router",
        "composition_strategy": "router_direct",
        "nodes": nodes,
        "state_schema": {"messages": "Messages", "next_agent": "Old destination"},
        "edges": edges,
        "conditional_edges": [
            {
                "from": "request_router",
                "branches": branches,
                "routing_mechanism": mechanism,
            }
        ],
        "command_routes": (
            [
                {
                    "source": "request_router",
                    "destinations": list(branches.values()),
                    "update_fields": ["route"],
                }
            ]
            if mechanism == "command"
            else []
        ),
        "entry_point": "request_router",
        "terminal_nodes": ["terminal"],
        "compiled_graph_variable": "graph",
        "checkpointing": False,
    }


def _build(schema, decision="billing", raises=False, cells=None):
    calls = []

    class FakeModel:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            system = messages[0].content
            if "routing classifier" in system.lower():
                calls.append("classify")
                if raises:
                    raise ValueError("synthetic provider failure")
                selected = decision(messages) if callable(decision) else decision
                return SimpleNamespace(route=selected, reasoning="fixture")
            name = system.split("You are the ", 1)[1].split(" specialist", 1)[0]
            calls.append(name)
            return AIMessage(content=f"result:{name}")

    if cells is None:
        composer = NotebookComposer.__new__(NotebookComposer)
        composer.model_config = ModelConfig()
        design = {
            "architecture_type": "router",
            "nodes": schema["nodes"],
            "state_schema": schema["state_schema"],
            "graph_exports": {"schema": schema},
        }
        cells = [
            *composer._create_state_cells(design),
            *composer._create_pattern_node_cells(schema["nodes"], "router", design),
            *composer._create_graph_cells(design, 3),
        ]
    namespace = {"make_llm": lambda **kwargs: FakeModel()}
    for cell in cells:
        if cell.cell_type == "code" and cell.section in {"state", "nodes", "graph"}:
            exec(compile(cell.content, "<generated router>", "exec"), namespace)
    return namespace["graph"], calls, cells


@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
@pytest.mark.parametrize(
    "decision,target",
    [
        ("billing", "billing_specialist"),
        ("technical", "technical_specialist"),
        ("other", "unsupported_fallback"),
        ("unexpected", "unsupported_fallback"),
    ],
)
def test_canonical_router_executes_exact_route_and_preserves_result(
    mechanism, decision, target
):
    graph, calls, cells = _build(_schema(mechanism=mechanism), decision)
    initial = {
        "messages": [HumanMessage(content="help")],
        "route": "technical",
        "next_agent": "technical",
    }
    updates = list(graph.stream(initial, stream_mode="updates"))
    assert [node for step in updates for node in step] == [
        "request_router",
        target,
        "terminal",
    ]
    assert calls == ["classify", target]
    assert updates[-2][target]["final_output"] == f"result:{target}"
    assert updates[-1]["terminal"] is None
    assert updates[-2][target]["results"] == {target: f"result:{target}"}
    assert updates[0]["request_router"]["next_agent"] == target
    graph_code = next(
        cell.content
        for cell in cells
        if cell.section == "graph" and cell.cell_type == "code"
    )
    assert ('add_conditional_edges("request_router"' in graph_code) == (
        mechanism == "conditional_edge"
    )


@pytest.mark.parametrize("raises", [False, True])
def test_missing_or_failed_classification_uses_declared_fallback_not_stale_state(
    raises,
):
    graph, calls, _ = _build(_schema(), raises=raises)
    initial = {
        "messages": [HumanMessage(content="help")] if raises else [],
        "route": "billing",
        "next_agent": "technical",
    }
    final = graph.invoke(initial)
    assert final["route"] == "other"
    assert final["final_output"] == "result:unsupported_fallback"
    assert calls == (
        ["classify", "unsupported_fallback"] if raises else ["unsupported_fallback"]
    )


def test_unknown_route_uses_declared_end_or_fails_without_safe_branch():
    graph, calls, _ = _build(_schema(fallback=False, end=True), decision="wrong")
    final = graph.invoke(
        {
            "messages": [HumanMessage(content="help")],
            "route": "billing",
            "results": {"old": "stale"},
            "final_output": "stale answer",
        }
    )
    assert final["route"] == "stop"
    assert final["results"] == {}
    assert final["final_output"] == ""
    assert calls == ["classify"]


def test_classifier_can_reject_out_of_scope_without_a_declared_fallback():
    graph, calls, cells = _build(
        _schema(fallback=False), decision="__no_matching_route__"
    )
    router_cell = next(
        cell.content for cell in cells if "class RouteDecision" in cell.content
    )
    namespace = {"WorkflowState": dict}
    exec(router_cell, namespace)
    choices = namespace["RouteDecision"].model_json_schema()["properties"]["route"][
        "enum"
    ]
    assert "__no_matching_route__" in choices
    with pytest.raises(ValueError, match="route"):
        graph.invoke(
            {"messages": [HumanMessage(content="unrelated")], "route": "billing"}
        )
    assert calls == ["classify"]
    graph, calls, _ = _build(_schema(fallback=False), decision="wrong")
    with pytest.raises(ValueError, match="route"):
        graph.invoke({"messages": [HumanMessage(content="help")], "route": "billing"})
    assert calls == ["classify"]


def test_graph_final_specialists_are_not_structural_nodes():
    schema = _schema()
    schema["nodes"] = [node for node in schema["nodes"] if node["name"] != "terminal"]
    schema["edges"] = []
    schema["terminal_nodes"] = [
        "billing_specialist",
        "technical_specialist",
        "unsupported_fallback",
    ]
    graph, calls, _ = _build(schema, decision="technical")
    final = graph.invoke({"messages": [HumanMessage(content="help")]})
    assert final["final_output"] == "result:technical_specialist"
    assert calls == ["classify", "technical_specialist"]


@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
def test_checkpointed_followup_uses_fresh_request_and_clears_old_results(mechanism):
    schema = _schema(mechanism=mechanism)
    schema["checkpointing"] = True

    def decision(messages):
        return "technical" if "technical" in messages[-1].content else "billing"

    graph, calls, _ = _build(schema, decision=decision)
    config = {"configurable": {"thread_id": "same-thread"}}
    first = graph.invoke({"messages": [HumanMessage(content="billing")]}, config)
    second = graph.invoke(
        {"messages": [HumanMessage(content="technical")], "next_agent": "billing"},
        config,
    )
    assert first["final_output"] == "result:billing_specialist"
    assert second["route"] == "technical"
    assert second["final_output"] == "result:technical_specialist"
    assert second["results"] == {"technical_specialist": "result:technical_specialist"}
    assert calls == [
        "classify",
        "billing_specialist",
        "classify",
        "technical_specialist",
    ]


@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
def test_checkpointed_edit_of_same_message_id_is_reclassified(mechanism):
    schema = _schema(mechanism=mechanism)
    schema["checkpointing"] = True

    def decision(messages):
        return "technical" if "technical" in messages[-1].content else "billing"

    graph, calls, _ = _build(schema, decision=decision)
    config = {"configurable": {"thread_id": "edited-message"}}
    first = graph.invoke(
        {"messages": [HumanMessage(content="billing", id="turn-1")]}, config
    )
    replay = graph.invoke(
        {"messages": [HumanMessage(content="billing", id="turn-1")]}, config
    )
    edited = graph.invoke(
        {"messages": [HumanMessage(content="technical", id="turn-1")]}, config
    )

    assert first["route"] == "billing"
    assert replay["route"] == "other"
    assert edited["route"] == "technical"
    assert edited["final_output"] == "result:technical_specialist"
    assert calls == [
        "classify",
        "billing_specialist",
        "unsupported_fallback",
        "classify",
        "technical_specialist",
    ]
    assert len(edited["last_routed_message_fingerprint"]) == 64
    assert "technical" not in edited["last_routed_message_fingerprint"]


def test_message_fingerprint_is_stable_for_reordered_content_keys():
    schema = _schema()
    schema["checkpointing"] = True
    graph, calls, _ = _build(schema, decision="billing")
    config = {"configurable": {"thread_id": "structured-message"}}
    graph.invoke(
        {"messages": [HumanMessage(content=[{"type": "text", "text": "billing"}], id="turn-1")]},
        config,
    )
    replay = graph.invoke(
        {"messages": [HumanMessage(content=[{"text": "billing", "type": "text"}], id="turn-1")]},
        config,
    )
    assert replay["route"] == "other"
    assert calls == ["classify", "billing_specialist", "unsupported_fallback"]


@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
def test_legacy_checkpoint_without_message_fingerprint_is_not_reclassified(mechanism):
    schema = _schema(mechanism=mechanism)
    schema["checkpointing"] = True
    graph, calls, _ = _build(schema, decision="billing")
    config = {"configurable": {"thread_id": "legacy-checkpoint"}}
    graph.invoke({"messages": [HumanMessage(content="billing", id="turn-1")]}, config)
    graph.update_state(config, {"last_routed_message_fingerprint": ""})

    replay = graph.invoke({"messages": []}, config)
    assert replay["route"] == "other"
    assert calls == ["classify", "billing_specialist", "unsupported_fallback"]

    followup = graph.invoke(
        {"messages": [HumanMessage(content="billing", id="turn-2")]}, config
    )
    assert followup["route"] == "billing"
    assert len(followup["last_routed_message_fingerprint"]) == 64


def test_checkpointed_missing_followup_does_not_reclassify_old_user_message():
    schema = _schema(fallback=False, end=True)
    schema["checkpointing"] = True
    graph, calls, _ = _build(schema, decision="stop")
    config = {"configurable": {"thread_id": "same-thread"}}
    graph.invoke({"messages": [HumanMessage(content="stop")]}, config)
    final = graph.invoke({"messages": []}, config)
    assert final["route"] == "stop"
    assert final["final_output"] == ""
    assert calls == ["classify"]


def test_declared_aggregator_still_runs_after_specialist():
    schema = _schema()
    schema["nodes"].append(
        {"name": "aggregate", "role": "aggregator", "purpose": "Combine outputs"}
    )
    schema["edges"] = [
        {"from": edge["from"], "to": "aggregate"} for edge in schema["edges"]
    ]
    schema["edges"].append({"from": "aggregate", "to": "terminal"})
    graph, calls, _ = _build(schema)
    initial = {"messages": [HumanMessage(content="help")], "results": {"old": "stale"}}
    updates = list(graph.stream(initial, stream_mode="updates"))
    assert [node for step in updates for node in step] == [
        "request_router",
        "billing_specialist",
        "aggregate",
        "terminal",
    ]
    assert updates[-2]["aggregate"]["final_output"] == "result:billing_specialist"
    assert calls == ["classify", "billing_specialist"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["aggregator", "synthesizer"])
async def test_chatbot_aggregator_preserves_specialist_result(monkeypatch, role):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    schema = _schema()
    schema["nodes"][0]["purpose"] = "Route chatbot requests"
    schema["nodes"].append(
        {"name": "aggregate", "role": role, "purpose": "Combine outputs"}
    )
    schema["edges"] = [
        {"from": edge["from"], "to": "aggregate"} for edge in schema["edges"]
    ]
    schema["edges"].append({"from": "aggregate", "to": "terminal"})
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composition = await NotebookComposer().compose_notebook(
        notebook_plan=NotebookPlan(
            title="Support chatbot",
            sections=[],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={"architecture_type": "router", "justification": "Support"},
    )
    graph, calls, _ = _build(schema, decision="billing", cells=composition.cells)
    updates = list(
        graph.stream(
            {"messages": [HumanMessage(content="hello")]}, stream_mode="updates"
        )
    )
    assert [node for step in updates for node in step] == [
        "request_router",
        "billing_specialist",
        "aggregate",
        "terminal",
    ]
    expected = "billing_specialist completed: hello"
    assert updates[1]["billing_specialist"]["results"] == {
        "billing_specialist": expected
    }
    assert updates[1]["billing_specialist"]["final_output"] == expected
    assert updates[2]["aggregate"]["final_output"] == expected
    assert updates[3]["terminal"] is None
    assert calls == ["classify"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
async def test_fresh_chatbot_turn_clears_previous_outputs_but_keeps_memory(
    monkeypatch, mechanism
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    schema = _schema(mechanism=mechanism)
    schema["nodes"] = [
        {
            "name": "request_router",
            "role": "router",
            "purpose": "Route chatbot requests",
        },
        {"name": "chat", "role": "direct_specialist", "purpose": "Chatbot response"},
        {"name": "terminal", "role": "terminal", "purpose": "Finish"},
    ]
    schema["state_schema"] = {
        "messages": "Conversation",
        "revised_response": "Revised answer",
    }
    schema["edges"] = [{"from": "chat", "to": "terminal"}]
    schema["conditional_edges"][0]["branches"] = {"chat": "chat", "stop": "END"}
    if mechanism == "command":
        schema["command_routes"][0]["destinations"] = ["chat", "END"]
    schema["terminal_nodes"] = ["request_router", "terminal"]
    schema["checkpointing"] = True
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composition = await NotebookComposer().compose_notebook(
        notebook_plan=NotebookPlan(
            title="Support chatbot",
            sections=[],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={"architecture_type": "router", "justification": "Support"},
    )

    def decision(messages):
        latest = messages[-1].content.rsplit("Latest user request:", 1)[-1]
        return "stop" if latest.strip() == "stop" else "chat"

    graph, calls, _ = _build(schema, decision=decision, cells=composition.cells)
    config = {"configurable": {"thread_id": "chat-output-reset"}}
    first = graph.invoke({"messages": [HumanMessage(content="hello")]}, config)
    assert first["final_response"] == "chat completed: hello"
    assert first["draft_response"] == "chat completed: hello"
    assert first["memory_summary"]
    assert first["persona_profile"]
    unchanged = graph.invoke({"messages": []}, config)
    assert unchanged["final_response"] == first["final_response"]
    assert unchanged["draft_response"] == first["draft_response"]
    graph.update_state(config, {"revised_response": "previous revision"})
    second = graph.invoke({"messages": [HumanMessage(content="stop")]}, config)
    assert second["route"] == "stop"
    assert second["final_response"] == ""
    assert second["draft_response"] == ""
    assert second["revised_response"] == ""
    assert second["memory_summary"] == first["memory_summary"]
    assert second["persona_profile"] == first["persona_profile"]
    assert calls == ["classify", "classify"]


@pytest.mark.asyncio
@pytest.mark.parametrize("chatbot", [False, True])
async def test_declared_finalizer_is_structural_passthrough(monkeypatch, chatbot):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    schema = _schema()
    schema["nodes"][-1]["role"] = "finalizer"
    if chatbot:
        schema["nodes"][0]["purpose"] = "Route chatbot requests"
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composition = await NotebookComposer().compose_notebook(
        notebook_plan=NotebookPlan(
            title="Support chatbot" if chatbot else "Support router",
            sections=[],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={"architecture_type": "router", "justification": "Support"},
    )
    graph, calls, _ = _build(schema, decision="billing", cells=composition.cells)
    updates = list(
        graph.stream(
            {"messages": [HumanMessage(content="hello")]}, stream_mode="updates"
        )
    )
    assert [node for step in updates for node in step] == [
        "request_router",
        "billing_specialist",
        "terminal",
    ]
    expected = (
        "billing_specialist completed: hello"
        if chatbot
        else "result:billing_specialist"
    )
    assert updates[1]["billing_specialist"]["final_output"] == expected
    assert updates[2]["terminal"] is None
    assert calls == (["classify"] if chatbot else ["classify", "billing_specialist"])


@pytest.mark.asyncio
async def test_full_notebook_composition_executes_canonical_router(monkeypatch):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    schema = _schema()
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composer = NotebookComposer()
    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Support routing",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={
            "architecture_type": "router",
            "justification": "Route support requests",
        },
    )
    graph, calls, _ = _build(schema, decision="technical", cells=composition.cells)
    final = graph.invoke({"messages": [HumanMessage(content="help")]})
    assert final["final_output"] == "result:technical_specialist"
    assert calls == ["classify", "technical_specialist"]
    assert _contract_report(composition.cells).passed


@pytest.mark.asyncio
@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
@pytest.mark.parametrize("include_router_role", [True, False])
async def test_chatbot_nonentry_router_classifies_fresh_human_after_preprocessing(
    monkeypatch, mechanism, include_router_role
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    schema = _schema(mechanism=mechanism)
    schema["nodes"].insert(
        0, {"name": "prepare_input", "purpose": "Prepare chatbot input"}
    )
    if not include_router_role:
        schema["nodes"][1].pop("role")
    schema["entry_point"] = "prepare_input"
    schema["edges"].insert(0, {"from": "prepare_input", "to": "request_router"})
    schema["checkpointing"] = True
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composition = await NotebookComposer().compose_notebook(
        notebook_plan=NotebookPlan(
            title="Support chatbot",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={"architecture_type": "router", "justification": "Support"},
    )

    def decision(messages):
        latest = messages[-1].content.rsplit("Latest user request:", 1)[-1]
        return "technical" if "technical" in latest else "billing"

    graph, calls, cells = _build(schema, decision=decision, cells=composition.cells)
    config = {"configurable": {"thread_id": "chatbot"}}
    first = list(
        graph.stream(
            {"messages": [HumanMessage(content="billing")]},
            config,
            stream_mode="updates",
        )
    )
    assert [node for step in first for node in step] == [
        "prepare_input",
        "request_router",
        "billing_specialist",
        "terminal",
    ]
    assert isinstance(first[0]["prepare_input"]["messages"][-1], AIMessage)
    assert first[1]["request_router"]["route"] == "billing"
    assert first[2]["billing_specialist"]["final_output"] == (
        "billing_specialist completed: prepare_input completed: billing"
    )
    assert first[3]["terminal"] is None

    second = list(
        graph.stream(
            {"messages": [HumanMessage(content="technical")], "next_agent": "billing"},
            config,
            stream_mode="updates",
        )
    )
    assert [node for step in second for node in step] == [
        "prepare_input",
        "request_router",
        "technical_specialist",
        "terminal",
    ]
    assert second[1]["request_router"]["route"] == "technical"
    assert second[2]["technical_specialist"]["final_output"] == (
        "technical_specialist completed: prepare_input completed: technical"
    )
    third = list(
        graph.stream(
            {
                "messages": [
                    SystemMessage(content="system"),
                    ToolMessage(content="tool", tool_call_id="test"),
                ]
            },
            config,
            stream_mode="updates",
        )
    )
    assert [node for step in third for node in step] == [
        "prepare_input",
        "request_router",
        "unsupported_fallback",
        "terminal",
    ]
    assert third[1]["request_router"]["route"] == "other"
    assert calls == ["classify", "classify"]
    assert _contract_report(cells).passed


def test_ambiguous_role_free_nonentry_router_sources_are_rejected():
    schema = _schema()
    schema["nodes"][0].pop("role")
    schema["nodes"][1].pop("role")
    schema["nodes"].insert(0, {"name": "prepare_input", "purpose": "Prepare input"})
    schema["entry_point"] = "prepare_input"
    schema["edges"].insert(0, {"from": "prepare_input", "to": "request_router"})
    schema["conditional_edges"].append(
        {
            "from": "billing_specialist",
            "condition": "Continue",
            "branches": {"done": "terminal"},
        }
    )
    schema["conditional_edges"][0]["condition"] = "Select support"
    result = GraphDesignResult.model_validate(schema)
    issues = validate_graph_design(result, get_graph_design_registry().get("router"))
    assert "invalid_router_contract" in {issue.code for issue in issues}


def test_nonentry_tool_assistant_is_not_inferred_as_request_router():
    schema = {
        "architecture_type": "router",
        "entry_point": "prepare",
        "nodes": [
            {"name": "prepare"},
            {"name": "chat", "role": "assistant"},
            {"name": "tools", "role": "tool_executor"},
        ],
        "conditional_edges": [
            {"from": "chat", "branches": {"tools": "tools", "complete": "END"}}
        ],
    }
    assert canonical_router(schema) is None


@pytest.mark.asyncio
async def test_chatbot_tool_loop_survives_canonical_router_composition(monkeypatch):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    tool_calls = []
    model_calls = []

    @tool
    def calculator(a: int, b: int) -> int:
        """Add two integers."""
        tool_calls.append((a, b))
        return a + b

    schema = {
        "architecture_type": "router",
        "composition_strategy": "router_direct",
        "nodes": [
            {"name": "request_router", "role": "router", "purpose": "Route chatbot"},
            {
                "name": "chat",
                "role": "assistant",
                "purpose": "Use a calculator",
                "required_tools": ["calculator"],
            },
            {"name": "tools", "role": "tool_executor", "purpose": "Execute tool calls"},
            {
                "name": "unsupported_fallback",
                "role": "fallback",
                "purpose": "Handle unsupported requests",
            },
            {"name": "terminal", "role": "terminal", "purpose": "Finish"},
        ],
        "edges": [
            {"from": "tools", "to": "chat"},
            {"from": "unsupported_fallback", "to": "terminal"},
        ],
        "conditional_edges": [
            {
                "from": "request_router",
                "branches": {"math": "chat", "other": "unsupported_fallback"},
            },
            {
                "from": "chat",
                "branches": {"tools": "tools", "complete": "END"},
                "guarded_cycle": True,
            },
        ],
        "tool_reachability": [
            {"tool_id": "calculator", "execution_path": "tool_node", "node": "tools"}
        ],
        "state_schema": {"messages": "Conversation messages"},
        "entry_point": "request_router",
        "terminal_nodes": ["chat", "terminal"],
        "compiled_graph_variable": "graph",
        "checkpointing": False,
    }
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "tool_reachability": schema["tool_reachability"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composition = await NotebookComposer().compose_notebook(
        notebook_plan=NotebookPlan(
            title="Calculator chatbot",
            sections=[],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={"architecture_type": "router", "justification": "Support"},
    )

    class FakeModel:
        def __init__(self):
            self.classifier = False

        def with_structured_output(self, schema):
            self.classifier = True
            return self

        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            if self.classifier:
                model_calls.append("classify")
                return SimpleNamespace(route="math", reasoning="fixture")
            model_calls.append("assistant")
            if isinstance(messages[-1], ToolMessage):
                return AIMessage(content="5")
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "calculator",
                        "args": {"a": 2, "b": 3},
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            )

    namespace = {"make_llm": lambda **kwargs: FakeModel(), "TOOLS": [calculator]}
    for cell in composition.cells:
        if cell.cell_type == "code" and cell.section in {"state", "nodes", "graph"}:
            exec(compile(cell.content, "<chatbot tool graph>", "exec"), namespace)
    updates = list(
        namespace["graph"].stream(
            {"messages": [HumanMessage(content="add 2 and 3")]}, stream_mode="updates"
        )
    )
    assert [node for step in updates for node in step] == [
        "request_router",
        "chat",
        "tools",
        "chat",
    ]
    assert updates[-1]["chat"]["final_response"] == "5"
    assert tool_calls == [(2, 3)]
    assert model_calls == ["classify", "assistant", "assistant"]
    assert _contract_report(composition.cells).passed


@pytest.mark.asyncio
async def test_chatbot_verifier_survives_canonical_router_composition(monkeypatch):
    monkeypatch.setattr(composer_module, "ChatOpenAI", lambda **kwargs: object())
    schema = _schema()
    schema["nodes"] = [
        schema["nodes"][0],
        {
            "name": "historical_verifier",
            "role": "reviewer",
            "purpose": "Verify chatbot realism",
        },
        {
            "name": "revision_handler",
            "role": "reviewer",
            "purpose": "Revise the response",
        },
        schema["nodes"][3],
        schema["nodes"][4],
    ]
    schema["conditional_edges"] = [
        {
            "from": "request_router",
            "branches": {
                "review": "historical_verifier",
                "other": "unsupported_fallback",
            },
        },
        {
            "from": "historical_verifier",
            "branches": {"accept": "terminal", "revise": "revision_handler"},
        },
    ]
    schema["edges"] = [
        {"from": "revision_handler", "to": "terminal"},
        {"from": "unsupported_fallback", "to": "terminal"},
    ]
    design = {
        "architecture_type": "router",
        "nodes": schema["nodes"],
        "state_schema": schema["state_schema"],
        "graph_exports": {"schema": schema, "mermaid": "flowchart TD"},
    }
    composition = await NotebookComposer().compose_notebook(
        notebook_plan=NotebookPlan(
            title="History chatbot",
            sections=[],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design=design,
        tools=[],
        architecture={"architecture_type": "router", "justification": "Review"},
    )
    graph, calls, cells = _build(schema, decision="review", cells=composition.cells)
    updates = list(
        graph.stream(
            {"messages": [HumanMessage(content="hello")]}, stream_mode="updates"
        )
    )
    assert [node for step in updates for node in step] == [
        "request_router",
        "historical_verifier",
        "terminal",
    ]
    assert updates[1]["historical_verifier"]["verification_passed"] is True
    assert updates[1]["historical_verifier"]["final_response"] == "hello"
    assert calls == ["classify"]
    assert _contract_report(cells).passed


@pytest.mark.parametrize(
    ("decision", "target"),
    [
        ("__end__", "billing_specialist"),
        ("END", "technical_specialist"),
        (" padded ", "billing_specialist"),
    ],
)
def test_boundary_like_labels_stay_distinct_from_destination_sentinels(
    decision, target
):
    schema = _schema()
    schema["conditional_edges"][0]["branches"] = {
        "__end__": "billing_specialist",
        "END": "technical_specialist",
        " padded ": "billing_specialist",
        "other": "unsupported_fallback",
    }
    graph, calls, cells = _build(schema, decision=decision)
    updates = list(
        graph.stream(
            {"messages": [HumanMessage(content="help")]}, stream_mode="updates"
        )
    )
    assert [node for step in updates for node in step] == [
        "request_router",
        target,
        "terminal",
    ]
    assert updates[1][target]["final_output"] == f"result:{target}"
    assert calls == ["classify", target]
    assert _contract_report(cells).passed
    corrupted = _contract_report(
        cells,
        lambda code: code.replace(
            '"__end__": "billing_specialist"',
            '"END": "billing_specialist"',
        ),
    )
    assert not corrupted.passed
    assert "missing_conditional_routes" in {
        issue["code"] for issue in corrupted.evidence["issues"]
    }


def _contract_report(cells, transform=lambda content: content):
    notebook = new_notebook(
        cells=[
            new_code_cell(transform(cell.content), metadata=cell.metadata)
            for cell in cells
            if cell.cell_type == "code"
        ]
    )
    context = NotebookValidationContext.from_notebook("<router>", notebook)
    return CanonicalGraphContractRule().validate(context)


@pytest.mark.parametrize("mechanism", ["conditional_edge", "command"])
def test_qa_accepts_executable_router_mechanism(mechanism):
    _, _, cells = _build(_schema(mechanism=mechanism))
    report = _contract_report(cells)
    assert report.passed, report.evidence


def test_qa_detects_missing_decision_writer_and_stale_route_reader():
    _, _, cells = _build(_schema())
    missing_writer = _contract_report(
        cells,
        lambda code: code.replace(
            '"route": selected_route', '"decision": selected_route'
        ),
    )
    assert not missing_writer.passed
    assert "missing_router_decision_writer" in {
        issue["code"] for issue in missing_writer.evidence["issues"]
    }
    stale_reader = _contract_report(
        cells,
        lambda code: code.replace('state.get("route")', 'state.get("next_agent")'),
    )
    assert not stale_reader.passed
    assert "invalid_router_decision_reader" in {
        issue["code"] for issue in stale_reader.evidence["issues"]
    }


def test_qa_detects_arbitrary_first_branch_fallback():
    _, _, cells = _build(_schema())
    report = _contract_report(
        cells, lambda code: code.replace('return "other"', 'return "billing"')
    )
    assert not report.passed
    assert "invalid_router_fallback" in {
        issue["code"] for issue in report.evidence["issues"]
    }


def test_qa_rejects_unreturned_command():
    _, _, cells = _build(_schema(mechanism="command"))
    report = _contract_report(
        cells,
        lambda code: code.replace(
            "return Command(update=updates, goto=route_targets[selected_route])",
            "Command(update=updates, goto=route_targets[selected_route])\n"
            "    return updates",
        ),
    )
    assert not report.passed
    assert "router_mechanism_mismatch" in {
        issue["code"] for issue in report.evidence["issues"]
    }


def test_command_routes_are_exported_once_and_conflicts_are_rejected():
    schema = _schema(mechanism="command")
    schema["conditional_edges"][0]["condition"] = "Select support route"
    result = GraphDesignResult.model_validate(schema)
    registration = get_graph_design_registry().get("router")
    exports = build_graph_exports(result, registration)
    assert (
        exports.mermaid.count('request_router -. "billing" .-> billing_specialist') == 1
    )
    assert exports.mermaid.count("request_router -.") == 3
    assert not validate_graph_design(result, registration)

    schema["conditional_edges"][0]["routing_mechanism"] = "conditional_edge"
    conflicting = GraphDesignResult.model_validate(schema)
    assert "invalid_router_contract" in {
        issue.code for issue in validate_graph_design(conflicting, registration)
    }

    schema["conditional_edges"][0]["routing_mechanism"] = "command"
    schema["command_routes"][0]["update_fields"] = ["route", "unimplemented_field"]
    unsupported = GraphDesignResult.model_validate(schema)
    assert "invalid_router_contract" in {
        issue.code for issue in validate_graph_design(unsupported, registration)
    }
