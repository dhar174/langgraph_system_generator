"""Offline intent contract and propagation regression tests for #418."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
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
    source_text = ("x" * 301) + " monthly income in a credential-free notebook"
    result = normalize_generation_intent(source_text, payload=payload)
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
        normalize_generation_intent(source_text, payload=payload).extraction
        == "unavailable"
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
    assert fallback.artifact_kind.source.role == "request_summary"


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
    assert "user: " + AUTHOR not in message
    assert "Separate request summary" in message
    assert AUTHOR in message


@pytest.mark.asyncio
@pytest.mark.parametrize("as_messages", [False, True])
async def test_analyst_accepts_langchain_dialog_roles(as_messages):
    follow_up = "Show a monthly total."
    turns = [
        {"type": "human", "content": BUDGET},
        {"type": "ai", "content": "Which output?"},
        {"type": "human", "content": follow_up},
    ]
    if as_messages:
        turns = [HumanMessage(BUDGET), AIMessage("Which output?"), HumanMessage(follow_up)]
    payload = {
        "constraints": [{"type": "goal", "value": "Budget notebook"}],
        "intent": {
            "runtime_kind": "application",
            "application_objective": fact("budget", turn=1),
            "outputs": {"status": "explicit", "items": [fact("monthly total", turn=3)]},
        },
    }
    llm = MagicMock()
    llm.ainvoke = AsyncMock(return_value=MagicMock(content=json.dumps(payload)))
    with patch(
        "langgraph_system_generator.generator.agents.requirements_analyst.ChatOpenAI",
        return_value=llm,
    ):
        result = await RequirementsAnalyst().analyze_dialog(turns)

    intent = result.generation_intent
    assert intent.extraction == "model"
    assert intent.runtime_kind == "application"
    assert intent.application_objective.source.role == "user"
    assert intent.application_objective.source.turn == 1
    assert intent.outputs.items[0].source.turn == 3
    assert "assistant: Which output?" in llm.ainvoke.await_args.args[0][1].content
    if not as_messages:
        assert normalize_generation_intent("", turns, payload=payload["intent"]) == intent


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
        BUDGET,
        payload={
            "inputs": {"status": "assumed", "items": [fact(secret, status="assumed")]}
        },
    )
    assert secret in intent.model_dump_json()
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

    monkeypatch.setattr(server, "_shutting_down", False)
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


def test_request_summary_retains_base_objective_until_user_refines_it():
    supplemental = [{"role": "user", "content": "Use local CSV files."}]
    intent = normalize_generation_intent(BUDGET, supplemental)
    assert intent.runtime_kind == "application"
    assert "family budget" in intent.application_objective.value
    assert intent.application_objective.source.role == "request_summary"
    assert intent.application_objective.status == "assumed"
    refined = normalize_generation_intent(
        BUDGET, [*supplemental, {"role": "user", "content": AUTHOR}]
    )
    assert refined.runtime_kind == "notebook_authoring"
    assert refined.application_objective.source.role == "user"
    assert refined.application_objective.source.turn == 2
    retracted = normalize_generation_intent(
        BUDGET,
        [
            *supplemental,
            {
                "role": "user",
                "content": "Do not create a budget notebook; build a dashboard.",
            },
        ],
    )
    assert retracted.runtime_kind == "unknown"
    assert retracted.application_objective.status == "ambiguous"
    assert retracted.application_objective.source.turn == 2
    author_retracted = normalize_generation_intent(
        AUTHOR,
        [{"role": "user", "content": "The assistant does not generate notebooks."}],
    )
    assert author_retracted.runtime_kind == "unknown"
    assert author_retracted.application_objective.status == "ambiguous"
    assert author_retracted.application_objective.source.role == "user"


@pytest.mark.parametrize(
    ("prompt", "runtime", "objective_status"),
    [
        (
            "Create a budget notebook, not an assistant that generates notebooks.",
            "application",
            "assumed",
        ),
        ('Explain "an assistant that generates notebooks".', "unknown", "unknown"),
        ("Create a 'budget' notebook.", "unknown", "unknown"),
        (
            "Create an assistant that does not generate notebooks; it manages budgets.",
            "unknown",
            "ambiguous",
        ),
        ("Create an assistant that never generates notebooks.", "unknown", "unknown"),
        ("Create an assistant that doesn't generate notebooks.", "unknown", "unknown"),
        (
            "Create a budget notebook and an assistant that does not generate notebooks.",
            "application",
            "assumed",
        ),
        (
            "Create a budget notebook and an assistant that generates notebooks.",
            "unknown",
            "ambiguous",
        ),
        (AUTHOR, "notebook_authoring", "assumed"),
    ],
)
def test_offline_classifier_handles_negation_quotes_and_conflict(
    prompt, runtime, objective_status
):
    intent = normalize_generation_intent(prompt)
    assert intent.runtime_kind == runtime
    assert intent.application_objective.status == objective_status


def test_model_facts_are_grounded_and_credential_claims_need_runtime_evidence():
    payload = {
        "runtime_kind": "application",
        "application_objective": fact("manufacture notebooks"),
        "inputs": {"status": "explicit", "items": [fact("monthly income")]},
        "runtime_credential_need": fact("not_required"),
    }
    intent = normalize_generation_intent(BUDGET, payload=payload)
    assert (
        intent.runtime_kind == "application"
    )  # supported by deterministic budget wording
    assert "family budget" in intent.application_objective.value
    assert intent.inputs.status == "assumed"
    assert intent.inputs.items[0].status == "assumed"
    assert intent.runtime_credential_need.status == "unknown"
    assert intent.runtime_credential_need.value is None
    assert "manufacture notebooks" not in json.dumps(project_generation_intent(intent))

    supported = normalize_generation_intent(
        "Create a credential-free router.",
        payload={"runtime_credential_need": fact("not_required")},
    )
    assert supported.runtime_credential_need.status == "explicit"
    assert supported.runtime_credential_need.value == "not_required"
    unsupported = normalize_generation_intent(
        "Create a router, not a credential-free router.",
        payload={"runtime_credential_need": fact("not_required")},
    )
    assert unsupported.runtime_credential_need.status == "unknown"
    not_required = normalize_generation_intent(
        "The notebook runtime does not require credentials.",
        payload={"runtime_credential_need": fact("required")},
    )
    assert not_required.runtime_credential_need.status == "unknown"


@pytest.mark.parametrize(
    ("first", "first_value", "later", "later_value"),
    [
        (
            "The notebook runtime requires credentials.",
            "required",
            "The notebook runtime has no credentials.",
            "not_required",
        ),
        (
            "The notebook runtime has no credentials.",
            "not_required",
            "The notebook runtime requires credentials.",
            "required",
        ),
    ],
)
def test_later_user_credential_need_supersedes_earlier_model_fact(
    first, first_value, later, later_value
):
    turns = [
        {"role": "user", "content": first},
        {"role": "assistant", "content": "Please refine."},
        {"role": "user", "content": later},
    ]
    payload = {"runtime_credential_need": fact(first_value, turn=1)}
    result = normalize_generation_intent("", turns, payload=payload)
    assert result.runtime_credential_need.value == later_value
    assert result.runtime_credential_need.status == "explicit"
    assert result.runtime_credential_need.source.role == "user"
    assert result.runtime_credential_need.source.turn == 3


def test_summary_credential_need_does_not_override_a_real_user_fact():
    turns = [{"role": "user", "content": "The notebook runtime requires credentials."}]
    payload = {"runtime_credential_need": fact("required", turn=1)}
    result = normalize_generation_intent(
        "Create a credential-free notebook.", turns, payload=payload
    )
    assert result.runtime_credential_need.value == "required"
    assert result.runtime_credential_need.source.role == "user"
    assert result.runtime_credential_need.source.turn == 1


def test_user_credential_reversal_supersedes_model_summary_provenance():
    turns = [{"role": "user", "content": "The notebook runtime requires credentials."}]
    payload = {
        "runtime_credential_need": fact(
            "not_required", role="request_summary", turn=2, status="assumed"
        )
    }
    result = normalize_generation_intent(
        "Create a credential-free notebook.", turns, payload=payload
    )
    assert result.runtime_credential_need.value == "required"
    assert result.runtime_credential_need.status == "explicit"
    assert result.runtime_credential_need.source.role == "user"
    assert result.runtime_credential_need.source.turn == 1


def test_unchanged_summary_credential_provenance_is_preserved():
    turns = [{"role": "user", "content": "Use local CSV files."}]
    payload = {
        "runtime_credential_need": fact(
            "not_required", role="request_summary", turn=2, status="assumed"
        )
    }
    result = normalize_generation_intent(
        "Create a credential-free notebook.", turns, payload=payload
    )
    assert result.runtime_credential_need.value == "not_required"
    assert result.runtime_credential_need.source.role == "request_summary"
    assert result.runtime_credential_need.source.turn == 2


def test_unknown_objective_cannot_prove_a_runtime_kind():
    payload = {
        "runtime_kind": "notebook_authoring",
        "application_objective": {
            "value": None,
            "status": "unknown",
            "source": {"role": "user", "turn": 1},
        },
    }
    intent = normalize_generation_intent("Please help.", payload=payload)
    assert intent.runtime_kind == "unknown"


@pytest.mark.asyncio
async def test_intake_retains_separate_summary_without_fabricating_dialog_turns():
    turns = [{"role": "user", "content": "Use local CSV files."}]
    payload = {
        "constraints": [{"type": "runtime", "value": "Use local CSV files."}],
        "intent": {},
    }
    llm = MagicMock()
    llm.ainvoke = AsyncMock(return_value=MagicMock(content=json.dumps(payload)))
    with patch(
        "langgraph_system_generator.generator.agents.requirements_analyst.ChatOpenAI",
        return_value=llm,
    ):
        result = await intake_node(
            {"user_prompt": BUDGET, "requirements_messages": turns}
        )
    assert result["constraints"][0].value == "Use local CSV files."
    assert result["generation_intent"].runtime_kind == "application"
    assert (
        result["generation_intent"].application_objective.source.role
        == "request_summary"
    )
    message = llm.ainvoke.await_args.args[0][1].content
    assert "user: Use local CSV files." in message
    assert "user: " + BUDGET not in message
    assert "Separate request summary" in message and BUDGET in message
    llm.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_negative_intent_does_not_enable_chat_or_character_scaffolds():
    from langgraph_system_generator.generator.agents.notebook_composer import (
        NotebookComposer,
    )
    from langgraph_system_generator.generator.state import NotebookPlan

    prompt = "Create a budget notebook with no chatbot or gender selection."
    intent = normalize_generation_intent(
        prompt,
        payload={
            "explicit_constraints": {
                "status": "explicit",
                "items": [fact("no chatbot or gender selection")],
            }
        },
    )
    workflow = {
        "architecture_type": "router",
        "nodes": [],
        "edges": [],
        "state_schema": {"amount": "Monthly amount"},
    }
    plan = NotebookPlan(
        title="Budget",
        sections=["Setup"],
        cell_count_estimate=1,
        patterns_used=["router"],
        architecture_type="router",
    )
    with patch(
        "langgraph_system_generator.generator.agents.notebook_composer.ChatOpenAI",
        return_value=MagicMock(),
    ):
        composer = NotebookComposer()
        baseline = await composer.compose_notebook(
            plan, workflow, [], {"architecture_type": "router"}
        )
        with_intent = await composer.compose_notebook(
            plan,
            workflow,
            [],
            {"architecture_type": "router"},
            generation_intent=intent,
        )
    assert [cell.model_dump() for cell in with_intent.cells] == [
        cell.model_dump() for cell in baseline.cells
    ]


@pytest.mark.asyncio
async def test_static_qa_intent_context_does_not_change_disposition():
    from langgraph_system_generator.generator.nodes import static_qa_node
    from langgraph_system_generator.generator.state import QAReport

    intent = normalize_generation_intent(BUDGET)
    report = QAReport(
        check_name="Example", passed=False, severity="warning", message="Advisory"
    )
    state = {
        "generated_cells": [
            CellSpec(cell_type="markdown", content="Example", section="intro")
        ],
        "repair_attempts": 0,
    }
    with patch(
        "langgraph_system_generator.generator.nodes.NotebookValidator.validate_notebook",
        return_value=[report],
    ):
        baseline = await static_qa_node(state)
        result = await static_qa_node({**state, "generation_intent": intent})
    before, after = baseline["qa_reports"][0], result["qa_reports"][0]
    assert (before.passed, before.severity, before.message, before.rule_id) == (
        after.passed,
        after.severity,
        after.message,
        after.rule_id,
    )
    assert after.evidence["intent_context"] == {
        "intent_id": intent.intent_id,
        "schema_version": "1.0",
        "runtime_kind": "application",
    }
    assert "family budget" not in json.dumps(after.evidence)
