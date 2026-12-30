"""Scripted reproductions of the budget notebook's wrong runtime objective."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from langgraph_system_generator.generator import nodes
from langgraph_system_generator.generator.agents import (
    architecture_selector,
    graph_designer,
)
from langgraph_system_generator.generator.intent import normalize_generation_intent
from langgraph_system_generator.generator.state import Constraint
from langgraph_system_generator.utils.config import GenerationConfig
from langgraph_system_generator.utils.error_handling import GenerationError

BUDGET = "Create an easy-to-use family budget and financial planning notebook."
AUTHOR = "Create an assistant that generates budgeting notebooks."
ASSUMED_AUTHOR = "Create a notebook generation assistant notebook."

# Sanitized topology from the failed budget artifact. The runtime_kind is
# the declaration a scripted model makes under the new response contract.
BUDGET_META_DESIGN = {
    "runtime_kind": "notebook_authoring",
    "runtime_output": {
        "kind": "notebook_artifact",
        "state_field": "notebook_spec",
        "producer_node": "notebook_creator",
    },
    "entry_point": "request_router",
    "checkpointing": True,
    "state_schema": {
        "request": "Request for a household budget notebook",
        "route": "Selected branch",
        "notebook_spec": "Editable income, expenses and saving goals notebook spec",
        "response": "Completed notebook or out-of-scope response",
    },
    "nodes": [
        {
            "name": "request_router",
            "purpose": "Choose a notebook authoring branch",
            "role": "router",
        },
        {
            "name": "notebook_creator",
            "purpose": "Design family budget and financial planning notebook sections",
            "role": "direct_specialist",
        },
        {
            "name": "out_of_scope_response",
            "purpose": "Explain unrelated requests",
            "role": "direct_specialist",
        },
        {
            "name": "workflow_terminal",
            "purpose": "End after the specialist returns",
            "role": "worker",
        },
    ],
    "edges": [
        {"from": "notebook_creator", "to": "workflow_terminal"},
        {"from": "out_of_scope_response", "to": "workflow_terminal"},
    ],
    "conditional_edges": [
        {
            "from": "request_router",
            "condition": "Route notebook authoring requests or explain unsupported requests",
            "branches": {
                "NOTEBOOK": "notebook_creator",
                "OTHER": "out_of_scope_response",
            },
        }
    ],
}

SELECTION = {
    "architecture_type": "router",
    "patterns": {"primary": "router", "secondary": []},
    "justification": "Use a router for family budgeting and financial planning notebook authoring.",
    "runtime_kind": "notebook_authoring",
}


def _state(prompt, *, override=None, grounded=True):
    payload = (
        {
            "runtime_kind": "application",
            "application_objective": {
                "value": prompt,
                "status": "explicit",
                "source": {"role": "user", "turn": 1},
            },
        }
        if prompt == BUDGET and grounded
        else None
    )
    return {
        "user_prompt": prompt,
        "constraints": [Constraint(type="goal", value=prompt)],
        "docs_context": [],
        "generation_intent": normalize_generation_intent(
            prompt, requested_architecture=override, payload=payload
        ),
        "generation_config": GenerationConfig(agent_type=override),
        "generation_mode": "stub",
    }


def _script(monkeypatch, module, payload):
    llm = SimpleNamespace(
        ainvoke=AsyncMock(return_value=AIMessage(content=json.dumps(payload)))
    )
    monkeypatch.setattr(module, "build_chat_llm", lambda **_: llm)
    return llm


@pytest.fixture(autouse=True)
def _cached_docs_only(monkeypatch):
    monkeypatch.setattr(
        architecture_selector.ArchitectureSelector,
        "_select_prompt_docs",
        AsyncMock(return_value=[]),
    )


@pytest.mark.asyncio
async def test_budget_meta_selection_reports_the_category_disagreement(monkeypatch):
    _script(monkeypatch, architecture_selector, SELECTION)
    state = _state(BUDGET)
    result = await nodes.architecture_selection_node(state)
    decision = result["architecture_feedback"].runtime_objective_admission
    assert decision.status == "not_evaluated"
    assert decision.reason == "category_disagreement"
    assert decision.intent_id == state["generation_intent"].intent_id


@pytest.mark.asyncio
async def test_structured_selector_preserves_runtime_declaration(monkeypatch):
    from langgraph_system_generator.generator.state import ArchitectureSelectionResult

    raw_llm = _script(monkeypatch, architecture_selector, SELECTION)
    parsed = ArchitectureSelectionResult.model_validate(SELECTION)
    strict_llm = SimpleNamespace(
        ainvoke=AsyncMock(
            return_value={
                "raw": AIMessage(content=json.dumps(SELECTION)),
                "parsed": parsed,
                "parsing_error": None,
            }
        )
    )
    raw_llm.with_structured_output = lambda *_args, **_kwargs: strict_llm
    result = await nodes.architecture_selection_node(_state(BUDGET))
    decision = result["architecture_feedback"].runtime_objective_admission
    assert decision.reason == "category_disagreement"
    strict_llm.ainvoke.assert_awaited_once()
    raw_llm.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared", "output", "expected"),
    [
        (None, False, "runtime_objective_unverified"),
        ("application", False, "runtime_objective_unverified"),
        ("application", True, "runtime_output_contract_conflict"),
    ],
)
async def test_budget_meta_design_is_rejected_even_with_requested_router(
    monkeypatch, declared, output, expected
):
    design = {k: v for k, v in BUDGET_META_DESIGN.items() if k != "runtime_kind"}
    if declared is not None:
        design["runtime_kind"] = declared
    if not output:
        design.pop("runtime_output")
    llm = _script(monkeypatch, graph_designer, design)
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    assert state["architecture_type"] == "router"
    admission = state["architecture_feedback"].runtime_objective_admission
    assert admission.status == "not_evaluated"
    assert admission.reason == "stage_runtime_unknown"
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == expected
    assert raised.value.phase == "graph_design"
    llm.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "declaration", "expected"),
    [
        (AUTHOR, "notebook_authoring", "category_agreement_only"),
        (BUDGET, "application", "category_agreement_only"),
        (
            "Help me figure out what to build.",
            "notebook_authoring",
            "intake_runtime_unknown",
        ),
        (BUDGET, None, "category_agreement_only"),
    ],
)
async def test_alignment_and_abstention(monkeypatch, prompt, declaration, expected):
    selection = {k: v for k, v in SELECTION.items() if k != "runtime_kind"}
    design = {k: v for k, v in BUDGET_META_DESIGN.items() if k != "runtime_kind"}
    if declaration is not None:
        selection["runtime_kind"] = declaration
        design["runtime_kind"] = declaration
    if declaration in ("application", None):
        # A real budgeting workflow processes money rather than notebook specs.
        selection["justification"] = "Route household inputs to a budget calculation."
        design = {
            **({"runtime_kind": declaration} if declaration is not None else {}),
            "runtime_output": {
                "kind": "application_result",
                "state_field": "remaining",
                "producer_node": "compute_budget",
            },
            "entry_point": "route_budget",
            "state_schema": {
                "income": "Monthly income",
                "remaining": "Unallocated income",
            },
            "nodes": [
                {
                    "name": "route_budget",
                    "purpose": "Route the budget inputs",
                    "role": "router",
                },
                {
                    "name": "compute_budget",
                    "purpose": "Compute remaining income",
                    "role": "direct_specialist",
                },
                {
                    "name": "reject_request",
                    "purpose": "Explain unsupported requests",
                    "role": "direct_specialist",
                },
            ],
            "conditional_edges": [
                {
                    "from": "route_budget",
                    "condition": "Check if the request supplies income",
                    "branches": {"BUDGET": "compute_budget", "OTHER": "reject_request"},
                }
            ],
        }
    _script(monkeypatch, architecture_selector, selection)
    _script(monkeypatch, graph_designer, design)
    state = _state(prompt)
    state.update(await nodes.architecture_selection_node(state))
    design_state = await nodes.graph_design_node(state)
    for feedback, stage in (
        (state["architecture_feedback"], "architecture_selection"),
        (design_state["graph_design_feedback"], "graph_design"),
    ):
        decision = feedback.runtime_objective_admission
        assert decision.status == "not_evaluated"
        if declaration is None and stage == "architecture_selection":
            assert decision.reason == "stage_runtime_unknown"
        else:
            assert decision.reason == expected
        assert decision.stage == stage
        assert decision.intent_id == state["generation_intent"].intent_id


@pytest.mark.asyncio
async def test_conventional_authoring_request_with_assumed_intake_is_not_blocked(
    monkeypatch,
):
    _script(monkeypatch, architecture_selector, SELECTION)
    _script(monkeypatch, graph_designer, BUDGET_META_DESIGN)
    state = _state(ASSUMED_AUTHOR)
    assert state["generation_intent"].application_objective.status == "assumed"
    state.update(await nodes.architecture_selection_node(state))
    result = await nodes.graph_design_node(state)
    assert (
        result["graph_design_feedback"].runtime_objective_admission.status
        == "not_evaluated"
    )
    assert not result["graph_design_feedback"].fallback_used


@pytest.mark.asyncio
async def test_budget_plan_can_use_same_graph_shape_for_a_real_application(monkeypatch):
    _script(
        monkeypatch,
        graph_designer,
        {
            **BUDGET_META_DESIGN,
            "runtime_kind": "application",
            "runtime_output": {
                "kind": "application_result",
                "state_field": "response",
                "producer_node": "notebook_creator",
            },
            "nodes": [
                {**node, "purpose": "Calculate remaining household funds"}
                if node["name"] == "notebook_creator"
                else node
                for node in BUDGET_META_DESIGN["nodes"]
            ],
        },
    )
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    result = await nodes.graph_design_node(state)
    assert (
        result["graph_design_feedback"].runtime_objective_admission.status
        == "not_evaluated"
    )
    assert result["workflow_design"]["runtime_output"] == {
        "kind": "application_result",
        "state_field": "response",
        "producer_node": "notebook_creator",
    }


@pytest.mark.asyncio
async def test_legacy_downloaded_shape_without_output_plan_stops_with_assumed_intake(
    monkeypatch,
):
    legacy = {
        k: v
        for k, v in BUDGET_META_DESIGN.items()
        if k not in {"runtime_kind", "runtime_output"}
    }
    _script(monkeypatch, graph_designer, legacy)
    state = _state(BUDGET, grounded=False, override="router")
    assert state["generation_intent"].application_objective.status == "assumed"
    state.update(await nodes.architecture_selection_node(state))
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == "runtime_objective_unverified"


@pytest.mark.asyncio
async def test_invalid_graph_does_not_inherit_a_contradictory_model_label(monkeypatch):
    _script(monkeypatch, graph_designer, {"runtime_kind": "notebook_authoring"})
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == "runtime_objective_unverified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"state_field": "undeclared"},
        {"producer_node": "undeclared"},
    ],
)
async def test_unbound_graph_output_is_not_admitted(monkeypatch, change):
    declaration = {
        **BUDGET_META_DESIGN["runtime_output"],
        **change,
        "kind": "notebook_artifact",
    }
    _script(
        monkeypatch,
        graph_designer,
        {**BUDGET_META_DESIGN, "runtime_output": declaration},
    )
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == "runtime_objective_unverified"


@pytest.mark.asyncio
async def test_explicit_quote_does_not_make_a_model_runtime_label_authoritative(
    monkeypatch,
):
    state = _state(ASSUMED_AUTHOR)
    state["generation_intent"] = normalize_generation_intent(
        ASSUMED_AUTHOR,
        payload={
            "runtime_kind": "application",
            "application_objective": {
                "value": ASSUMED_AUTHOR,
                "status": "explicit",
                "source": {"role": "user", "turn": 1},
            },
        },
    )
    assert state["generation_intent"].application_objective.status == "explicit"
    _script(monkeypatch, architecture_selector, SELECTION)
    _script(monkeypatch, graph_designer, BUDGET_META_DESIGN)
    state.update(await nodes.architecture_selection_node(state))
    result = await nodes.graph_design_node(state)
    assert (
        result["graph_design_feedback"].runtime_objective_admission.status
        == "not_evaluated"
    )


@pytest.mark.asyncio
async def test_fully_relabeled_legacy_graph_does_not_qualify_runtime_semantics(
    monkeypatch,
):
    plan = {**BUDGET_META_DESIGN["runtime_output"], "kind": "application_result"}
    _script(
        monkeypatch,
        graph_designer,
        {**BUDGET_META_DESIGN, "runtime_kind": "application", "runtime_output": plan},
    )
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    result = await nodes.graph_design_node(state)
    decision = result["graph_design_feedback"].runtime_objective_admission
    assert decision.status == "not_evaluated"
    assert decision.reason == "category_agreement_only"


@pytest.fixture
def _outer_graph(monkeypatch, tmp_path):
    from langgraph_system_generator.generator import graph as generator_graph

    intake = _state(BUDGET)
    forbidden = AsyncMock(side_effect=AssertionError("Tool planning must not run"))

    # LangGraph inspects node signatures. Python 3.10 fails to inspect a bare AsyncMock.
    async def fake_intake(_state):
        return {
            "generation_intent": intake["generation_intent"],
            "constraints": intake["constraints"],
        }

    async def no_updates(_state):
        return {}

    async def unexpected_tooling(state):
        return await forbidden(state)

    monkeypatch.setattr(generator_graph, "intake_node", fake_intake)
    monkeypatch.setattr(generator_graph, "rag_retrieval_node", no_updates)
    monkeypatch.setattr(generator_graph, "context_pack_node", no_updates)
    monkeypatch.setattr(generator_graph, "tooling_plan_node", unexpected_tooling)
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))
    _script(monkeypatch, architecture_selector, SELECTION)
    _script(
        monkeypatch,
        graph_designer,
        {
            k: v
            for k, v in BUDGET_META_DESIGN.items()
            if k not in {"runtime_kind", "runtime_output"}
        },
    )
    yield forbidden
    forbidden.assert_not_awaited()
    assert not list(tmp_path.rglob("*.ipynb"))
    assert not list(tmp_path.rglob("manifest.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "phase"),
    [(None, "graph_design"), ("router", "graph_design")],
)
async def test_package_stops_before_tooling(
    monkeypatch, _outer_graph, tmp_path, override, phase
):
    from langgraph_system_generator.cli import generate_artifacts

    with pytest.raises(GenerationError) as raised:
        await generate_artifacts(
            BUDGET,
            output_dir=tmp_path,
            mode="live",
            formats=["ipynb"],
            agent_type=override,
        )
    assert raised.value.code == "runtime_objective_unverified"
    assert raised.value.phase == phase
    assert raised.value.details["generation_outcome"]["pipeline"] == "failed"


def test_cli_exits_before_artifact_creation(_outer_graph, tmp_path, capsys):
    from langgraph_system_generator.cli import main

    assert main(["generate", BUDGET, "--mode", "live", "--output", str(tmp_path)]) == 1
    assert "did not identify a primary runtime output" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_reverse_contract_conflict_is_rejected(monkeypatch):
    design = {
        **BUDGET_META_DESIGN,
        "runtime_kind": "notebook_authoring",
        "runtime_output": {
            **BUDGET_META_DESIGN["runtime_output"],
            "kind": "application_result",
        },
    }
    _script(monkeypatch, graph_designer, design)
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == "runtime_output_contract_conflict"
    assert raised.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("via_dropped_direct_edge", [False, True])
async def test_unreachable_producer_node_is_rejected(
    monkeypatch, via_dropped_direct_edge
):
    edges = [{"from": "notebook_creator", "to": "workflow_terminal"}]
    if via_dropped_direct_edge:
        # request_router has conditional_edges; normalize_executable_graph_result drops
        # direct edges from routed sources before exporting schema/Mermaid.
        edges.append({"from": "request_router", "to": "phantom_producer"})
    design = {
        **BUDGET_META_DESIGN,
        "nodes": [
            *BUDGET_META_DESIGN["nodes"],
            {
                "name": "phantom_producer",
                "purpose": "Declared node unreachable in executable graph",
                "role": "worker",
            },
        ],
        "edges": edges,
        "runtime_kind": "application",
        "runtime_output": {
            "kind": "application_result",
            "state_field": "response",
            "producer_node": "phantom_producer",
        },
    }
    _script(monkeypatch, graph_designer, design)
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == "runtime_objective_unverified"
    assert raised.value.status_code == 422


@pytest.mark.asyncio
async def test_executable_edges_stay_aligned_with_exports_after_admission(monkeypatch):
    design = {
        **BUDGET_META_DESIGN,
        "edges": [
            *BUDGET_META_DESIGN["edges"],
            {"from": "request_router", "to": "notebook_creator"},
        ],
    }
    _script(monkeypatch, graph_designer, design)
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    result = await nodes.graph_design_node(state)
    assert result["workflow_design"]["edges"] == result["graph_exports"].schema["edges"]
    assert all(
        edge["from"] != "request_router" for edge in result["workflow_design"]["edges"]
    )


@pytest.mark.asyncio
async def test_runtime_output_plan_strips_whitespace(monkeypatch):
    design = {
        **BUDGET_META_DESIGN,
        "runtime_kind": "application",
        "runtime_output": {
            "kind": "application_result",
            "state_field": " response ",
            "producer_node": " notebook_creator ",
        },
    }
    _script(monkeypatch, graph_designer, design)
    state = _state(BUDGET, override="router")
    state.update(await nodes.architecture_selection_node(state))
    result = await nodes.graph_design_node(state)
    assert result["workflow_design"]["runtime_output"] == {
        "kind": "application_result",
        "state_field": "response",
        "producer_node": "notebook_creator",
    }

    blank = {
        **design,
        "runtime_output": {
            "kind": "application_result",
            "state_field": "   ",
            "producer_node": "notebook_creator",
        },
    }
    _script(monkeypatch, graph_designer, blank)
    with pytest.raises(GenerationError) as raised:
        await nodes.graph_design_node(state)
    assert raised.value.code == "runtime_objective_unverified"


@pytest.mark.asyncio
async def test_direct_graph_designer_fallback_preserves_unknown_intent_admission(
    monkeypatch,
):
    _script(monkeypatch, graph_designer, {"not": "a valid graph"})
    designer = graph_designer.GraphDesigner()
    state = _state("Help me figure out what to build.")
    assert state["generation_intent"].runtime_kind == "unknown"
    result = await designer.design_workflow(
        {"architecture_type": "router", "selected_patterns": {"primary": "router"}},
        state["constraints"],
        generation_intent=state["generation_intent"],
    )
    assert result.feedback.fallback_used is True
    admission = result.feedback.runtime_objective_admission
    assert admission is not None
    assert admission.status == "not_evaluated"
    assert admission.reason == "intake_runtime_unknown"
    assert admission.stage == "graph_design"


@pytest.mark.asyncio
async def test_api_returns_admission_conflict(_outer_graph, monkeypatch, tmp_path):
    import httpx

    from langgraph_system_generator.api import server

    monkeypatch.setattr(server, "_BASE_OUTPUT", tmp_path)
    monkeypatch.setattr(server, "_shutting_down", False)
    monkeypatch.setattr(server, "_hosted_access_enabled", lambda: True)
    monkeypatch.setattr(server, "_durable_selected", lambda: False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/generate",
            json={
                "prompt": BUDGET,
                "mode": "live",
                "formats": ["ipynb"],
                "output_dir": str(tmp_path),
            },
        )
    assert response.status_code == 422
    error = response.json()["detail"]
    assert error["code"] == "runtime_objective_unverified"
    assert error["phase"] == "graph_design"
    assert error["details"]["generation_outcome"]["pipeline"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("design_override", "expected_code"),
    [
        (
            {
                k: v
                for k, v in BUDGET_META_DESIGN.items()
                if k not in {"runtime_kind", "runtime_output"}
            },
            "runtime_objective_unverified",
        ),
        (
            {**BUDGET_META_DESIGN, "runtime_kind": "application"},
            "runtime_output_contract_conflict",
        ),
    ],
)
async def test_admission_errors_across_sync_sse_and_package(
    _outer_graph, monkeypatch, tmp_path, design_override, expected_code
):
    import httpx

    from langgraph_system_generator.api import server
    from langgraph_system_generator.cli import generate_artifacts

    _script(monkeypatch, graph_designer, design_override)

    # Package API
    with pytest.raises(GenerationError) as raised:
        await generate_artifacts(
            BUDGET, output_dir=tmp_path, mode="live", formats=["ipynb"]
        )
    assert raised.value.code == expected_code
    assert raised.value.status_code == 422
    assert raised.value.phase == "graph_design"

    # Sync FastAPI + Ephemeral SSE
    monkeypatch.setattr(server, "_BASE_OUTPUT", tmp_path)
    monkeypatch.setattr(server, "_shutting_down", False)
    monkeypatch.setattr(server, "_hosted_access_enabled", lambda: True)
    monkeypatch.setattr(server, "_durable_selected", lambda: False)
    monkeypatch.setattr(server, "_async_generation_enabled", lambda: True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as client:
        sync_resp = await client.post(
            "/generate",
            json={
                "prompt": BUDGET,
                "mode": "live",
                "formats": ["ipynb"],
                "output_dir": str(tmp_path),
            },
        )
        assert sync_resp.status_code == 422
        assert sync_resp.json()["detail"]["code"] == expected_code

        start_resp = await client.post(
            "/generate-async",
            json={
                "prompt": BUDGET,
                "mode": "live",
                "formats": ["ipynb"],
                "output_dir": str(tmp_path),
            },
        )
        assert start_resp.status_code == 200
        stream_url = start_resp.json()["stream_url"]
        async with client.stream("GET", stream_url) as sse_resp:
            assert sse_resp.status_code == 200
            body = (await sse_resp.aread()).decode("utf-8")
    assert "event: error" in body
    assert f'"code": "{expected_code}"' in body
    assert '"status_code": 422' in body


def test_cli_exits_on_contract_conflict(_outer_graph, monkeypatch, tmp_path, capsys):
    from langgraph_system_generator.cli import main

    _script(
        monkeypatch,
        graph_designer,
        {**BUDGET_META_DESIGN, "runtime_kind": "application"},
    )
    assert main(["generate", BUDGET, "--mode", "live", "--output", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "ERROR: Failed to generate artifacts:" in out
    assert "conflicts with the graph's own runtime declaration" in out


def test_attempt_process_classifies_admission_422_as_permanent(monkeypatch):
    import io
    import sys

    from langgraph_system_generator.jobs import attempt_process

    async def fail_admission(_payload, _send):
        raise GenerationError(
            "Admission rejected",
            code="runtime_output_contract_conflict",
            phase="graph_design",
            status_code=422,
        )

    channel = io.StringIO()
    monkeypatch.setattr(attempt_process, "generate", fail_admission)
    monkeypatch.setattr("sys.argv", ["attempt_process"])
    monkeypatch.setattr(sys, "stdout", channel)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}\n")))
    assert attempt_process.main() == 1
    assert json.loads(channel.getvalue()) == {"kind": "error", "permanent": True}
