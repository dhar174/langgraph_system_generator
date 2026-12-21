"""Offline intent contract and propagation regression tests for #418."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from langgraph_system_generator import cli
from langgraph_system_generator.generator.agents.requirements_analyst import (
    RequirementsAnalyst,
)
from langgraph_system_generator.generator.intent import (
    GenerationIntent,
    normalize_generation_intent,
    project_generation_intent,
    with_requested_architecture,
)
from langgraph_system_generator.generator.nodes import (
    _build_generation_context_pack,
    architecture_selection_node,
    graph_design_node,
    intake_node,
    notebook_assembly_node,
    package_outputs_node,
    tooling_plan_node,
)
from langgraph_system_generator.generator.operation_router import (
    OPERATION_ROUTER_REQUEST,
)
from langgraph_system_generator.generator.state import (
    ArchitectureFeedback,
    ArchitecturePatternSelection,
    ArchitectureSelectionResult,
    CellSpec,
    Constraint,
    GraphDesignResult,
    NotebookCompositionResult,
    ToolPlanningResult,
)
from langgraph_system_generator.qa.specialist_review import build_review_context
from langgraph_system_generator.utils.config import GenerationConfig

BUDGET = "Create an easy-to-use family budget and financial planning notebook."
AUTHOR = "Create an assistant that generates budgeting notebooks."


def fact(value, *, role="user", turn=1, status="explicit"):
    return {"value": value, "status": status, "source": {"role": role, "turn": turn}}


def test_paired_requests_are_distinct_and_ambiguous_remains_unknown():
    budget = normalize_generation_intent(BUDGET)
    author = normalize_generation_intent(AUTHOR)
    ambiguous = normalize_generation_intent("Help me plan something.")
    assert budget.runtime_kind == "application"
    assert "family budget" in budget.application_objective.value
    assert budget.artifact_kind.value == "notebook"
    assert author.runtime_kind == "notebook_authoring"
    assert author.artifact_kind.status == "assumed"
    assert ambiguous.runtime_kind == "unknown"
    assert ambiguous.application_objective.status == "unknown"
    assert ambiguous.runtime_credential_need.status == "unknown"
    assert normalize_generation_intent(BUDGET) == budget
    assert with_requested_architecture(budget, "router") == normalize_generation_intent(
        BUDGET, requested_architecture="router"
    )
    assert GenerationIntent.model_validate_json(budget.model_dump_json()) == budget
    with pytest.raises(ValidationError):
        budget.runtime_kind = "notebook_authoring"


def test_bounded_model_facts_include_provenance_ambiguity_and_truncation():
    payload = {
        "runtime_kind": "application",
        "application_objective": fact("x" * 301),
        "inputs": {"status": "explicit", "items": [fact("monthly income")]},
        "outputs": {"status": "ambiguous", "items": []},
        "runtime_credential_need": fact("not_required"),
    }
    result = normalize_generation_intent(BUDGET, payload=payload)
    assert result.extraction == "model"
    assert len(result.application_objective.value) == 300
    assert result.application_objective.truncated is True
    assert result.outputs.status == "ambiguous"
    assert result.runtime_credential_need.value == "not_required"
    projection = project_generation_intent(result)
    assert projection["application_objective"]["truncated"] is True
    assert projection["runtime_credential_need"]["need"] == "not_required"
    assert projection["inputs"]["sources"] == [{"role": "user", "turn": 1}]
    assert "monthly income" not in json.dumps(projection)
    payload["inputs"]["items"] *= 13
    assert (
        normalize_generation_intent(BUDGET, payload=payload).extraction == "unavailable"
    )


def test_role_validation_and_conflicting_legacy_prompt_do_not_invent_user_intent():
    turns = [
        {"role": "user", "content": BUDGET},
        {"role": "assistant", "content": AUTHOR},
    ]
    result = normalize_generation_intent(AUTHOR, turns)
    assert result.runtime_kind == "application"
    assert result.application_objective.source.turn == 1
    bad = {"application_objective": fact("author notebooks", role="user", turn=2)}
    assert (
        normalize_generation_intent("", turns, payload=bad).extraction == "unavailable"
    )
    fallback = normalize_generation_intent(
        BUDGET, [{"role": "assistant", "content": "Clarify."}]
    )
    assert fallback.artifact_kind.status == "assumed"
    assert fallback.artifact_kind.source.role == "legacy_prompt"


@pytest.mark.asyncio
async def test_invalid_intent_preserves_valid_constraints_and_uses_one_model_call():
    llm = MagicMock()
    llm.ainvoke = AsyncMock(
        return_value=MagicMock(
            content=json.dumps(
                {
                    "constraints": [
                        {"type": "goal", "value": "Budget application", "priority": 5}
                    ],
                    "intent": {"inputs": "not-a-fact-list"},
                }
            )
        )
    )
    with patch(
        "langgraph_system_generator.generator.agents.requirements_analyst.ChatOpenAI",
        return_value=llm,
    ):
        analyst = RequirementsAnalyst()
        result = await analyst.analyze(BUDGET)
    assert result.constraints[0].value == "Budget application"
    assert result.feedback.fallback_used is False
    assert result.generation_intent.extraction == "unavailable"
    assert result.generation_intent.runtime_kind == "application"
    llm.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_dialog_model_provenance_and_requested_override_are_preserved():
    turns = [
        {"role": "user", "content": BUDGET},
        {"role": "assistant", "content": "Which output?"},
        {"role": "user", "content": "Show a monthly total."},
    ]
    payload = {
        "constraints": [{"type": "goal", "value": "Budget notebook"}],
        "intent": {
            "runtime_kind": "application",
            "application_objective": fact("Budget planning", turn=1),
            "outputs": {"status": "explicit", "items": [fact("monthly total", turn=3)]},
        },
    }
    llm = MagicMock()
    llm.ainvoke = AsyncMock(return_value=MagicMock(content=json.dumps(payload)))
    with patch(
        "langgraph_system_generator.generator.agents.requirements_analyst.ChatOpenAI",
        return_value=llm,
    ):
        result = await intake_node(
            {
                "user_prompt": AUTHOR,
                "requirements_messages": turns,
                "constraints": [],
                "generation_config": GenerationConfig(agent_type="router"),
            }
        )
    assert result["generation_intent"].runtime_kind == "application"
    assert result["generation_intent"].outputs.items[0].source.turn == 3
    assert result["generation_intent"].requested_architecture.value == "router"
    assert (
        result["generation_intent"].requested_architecture.source.role
        == "request_option"
    )
    assert result["generation_intent"].inferred_strategy.status == "unknown"
    assert result["constraints"][0].value == "Budget notebook"
    message = llm.ainvoke.await_args.args[0][1].content
    assert AUTHOR not in message


@pytest.mark.asyncio
async def test_shortcut_and_cli_stub_share_intent_without_constructing_analyst():
    with patch(
        "langgraph_system_generator.generator.nodes.RequirementsAnalyst",
        side_effect=AssertionError("unexpected model"),
    ):
        result = await intake_node({"user_prompt": OPERATION_ROUTER_REQUEST})
    stub = cli._build_stub_result(OPERATION_ROUTER_REQUEST)
    assert result["generation_intent"] == stub["generation_intent"]
    assert result["generation_intent"].runtime_credential_need.value == "not_required"


@pytest.mark.asyncio
async def test_intent_reaches_selection_design_tools_composition_and_qa():
    intent = normalize_generation_intent(BUDGET)
    state = {
        "user_prompt": BUDGET,
        "generation_intent": intent,
        "constraints": [Constraint(type="goal", value="Budget", priority=5)],
        "docs_context": [],
        "generation_mode": "stub",
        "selected_patterns": {"primary": "router", "secondary": []},
        "architecture_type": "router",
        "architecture_justification": "Example",
    }
    selection = ArchitectureSelectionResult(
        architecture_type="router",
        patterns=ArchitecturePatternSelection(primary="router", secondary=[]),
        justification="Example",
        feedback=ArchitectureFeedback(),
    )
    with patch(
        "langgraph_system_generator.generator.nodes.ArchitectureSelector"
    ) as selector:
        selector.return_value.select_architecture = AsyncMock(return_value=selection)
        await architecture_selection_node({**state, "architecture_type": None})
        assert (
            selector.return_value.select_architecture.await_args.kwargs[
                "generation_intent"
            ]
            == intent
        )
    state["generation_context_pack"] = _build_generation_context_pack(state)
    assert state["generation_context_pack"].generation_intent == intent
    design = GraphDesignResult(
        architecture_type="router", nodes=[], edges=[], entry_point="start"
    )
    with patch("langgraph_system_generator.generator.nodes.GraphDesigner") as designer:
        designer.return_value.design_workflow = AsyncMock(return_value=design)
        result = await graph_design_node(state)
        assert (
            designer.return_value.design_workflow.await_args.kwargs["generation_intent"]
            == intent
        )
    state.update(result)
    with patch(
        "langgraph_system_generator.generator.nodes.ToolchainEngineer"
    ) as engineer:
        engineer.return_value.plan_tools = AsyncMock(return_value=ToolPlanningResult())
        await tooling_plan_node(state)
        assert (
            engineer.return_value.plan_tools.await_args.kwargs["generation_intent"]
            == intent
        )
    with patch(
        "langgraph_system_generator.generator.nodes.NotebookComposer"
    ) as composer:
        composer.return_value.compose_notebook = AsyncMock(
            return_value=NotebookCompositionResult()
        )
        await notebook_assembly_node(state)
        assert (
            composer.return_value.compose_notebook.await_args.kwargs[
                "generation_intent"
            ]
            == intent
        )
    state["generated_cells"] = [
        CellSpec(cell_type="markdown", content="Example", section="intro")
    ]
    review = build_review_context(state, instructions="Test")
    assert intent.intent_id in review.request_json
    assert state["generation_intent"] == intent


@pytest.mark.asyncio
async def test_manifest_projections_exclude_free_text_and_match_intake(
    tmp_path, monkeypatch
):
    secret = "SENTINEL-NOT-FOR-PUBLICATION"
    intent = normalize_generation_intent(
        BUDGET, payload={"application_objective": fact(secret)}
    )
    state = cli._build_stub_result(BUDGET)
    state.update(user_prompt=BUDGET, generation_intent=intent)
    state["generation_context_pack"].generation_intent = intent
    outer = (await package_outputs_node(state))["artifacts_manifest"]
    assert outer["generation_intent"]["intent_id"] == intent.intent_id
    assert secret not in json.dumps(outer["generation_intent"])
    assert secret not in json.dumps(
        outer["generation_context_pack"]["generation_intent"]
    )
    original_builder = cli._build_stub_result

    def stub_with_sentinel(*args, **kwargs):
        result = original_builder(*args, **kwargs)
        result["generation_intent"] = intent
        result["generation_context_pack"].generation_intent = intent
        return result

    monkeypatch.setattr(cli, "_build_stub_result", stub_with_sentinel)
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))
    artifacts = await cli.generate_artifacts(
        BUDGET, output_dir=tmp_path / "intent", mode="stub", formats=["ipynb"]
    )
    projection = artifacts["manifest"]["generation_intent"]
    assert (
        projection["intent_id"] == artifacts["result"]["generation_intent"]["intent_id"]
    )
    assert (
        projection
        == artifacts["manifest"]["generation_context_pack"]["generation_intent"]
    )
    assert secret not in json.dumps(artifacts["result"]["generation_intent"])
    assert secret not in json.dumps(
        artifacts["result"]["generation_context_pack"]["generation_intent"]
    )
    assert (
        json.loads((tmp_path / "intent" / "manifest.json").read_text(encoding="utf-8"))[
            "generation_intent"
        ]
        == projection
    )


@pytest.mark.asyncio
async def test_api_stub_and_package_stub_publish_the_same_intent(tmp_path, monkeypatch):
    import httpx

    from langgraph_system_generator.api import server

    monkeypatch.setattr(server, "_BASE_OUTPUT", tmp_path)
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))
    direct = await cli.generate_artifacts(
        BUDGET, output_dir=tmp_path / "package", mode="stub", formats=["ipynb"]
    )
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/generate",
            json={
                "prompt": BUDGET,
                "mode": "stub",
                "output_dir": str(tmp_path / "api"),
                "formats": ["ipynb"],
            },
        )
    assert response.status_code == 200, response.text
    assert (
        response.json()["manifest"]["generation_intent"]
        == direct["manifest"]["generation_intent"]
    )
