"""Regression coverage for the credential-free units-router smoke request."""

from pathlib import Path

import nbformat
import pytest

from langgraph_system_generator.cli import generate_artifacts
from langgraph_system_generator.generator import nodes
from langgraph_system_generator.generator.operation_router import (
    OPERATION_ROUTER_REQUEST,
    requests_operation_router,
)
from langgraph_system_generator.generator.state import Constraint
from langgraph_system_generator.notebook.composer import NotebookComposer
from langgraph_system_generator.qa.validators import NotebookValidator
from langgraph_system_generator.utils.error_handling import GenerationError

PROMPT = (
    "Create a small deterministic LangGraph units router with no external tools, "
    "credentials, network, or model at notebook runtime. Accept a state mapping "
    "with operation and kilograms. Route kg_to_g to a conversion node that sets "
    "grams = kilograms * 1000, then terminate. Unknown operations go to a fallback "
    "node that sets an error field and terminates. Include a runnable invocation for "
    "operation kg_to_g with kilograms 1.5 and show grams 1500."
)


def _verify_generated_notebook(notebook, tmp_path, monkeypatch):
    nbformat.validate(notebook)
    monkeypatch.chdir(tmp_path)
    for name in ("OPENAI_API_KEY", "LNF_NOTEBOOK_LLM_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    scope = {}
    for index, cell in enumerate(notebook.cells):
        if cell.cell_type == "code":
            assert "make_llm" not in cell.source
            assert "OPENAI_API_KEY" not in cell.source
            exec(compile(cell.source, f"<generated cell {index}>", "exec"), scope)

    assert scope["final_state"]["grams"] == 1500
    graph = scope["graph"]
    for operation, expected_node in (
        ("kg_to_g", "kg_to_g_conversion"),
        ("unknown", "unknown_operation_fallback"),
    ):
        inputs = {"operation": operation, "kilograms": 1.5, "route": "kg_to_g"}
        updates = list(
            graph.stream(inputs, {"recursion_limit": 8}, stream_mode="updates")
        )
        assert [node for update in updates for node in update] == [
            "units_router",
            expected_node,
            "terminal",
        ]
        result = graph.invoke(inputs, {"recursion_limit": 8})
        if operation == "kg_to_g":
            assert result["grams"] == 1500
            assert result.get("error") is None
        else:
            assert result["error"] == "Unknown operation"
            assert result.get("grams") is None


@pytest.mark.parametrize("prompt", [PROMPT, OPERATION_ROUTER_REQUEST])
@pytest.mark.asyncio
async def test_stub_generation_exports_a_runnable_credential_free_router(
    tmp_path, monkeypatch, prompt
):
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))
    artifacts = await generate_artifacts(
        prompt, output_dir="router", mode="stub", formats=["ipynb"], agent_type="router"
    )
    manifest = artifacts["manifest"]
    assert (
        manifest["graph_exports"]["schema"]["composition_strategy"]
        == "operation_router"
    )
    assert manifest["notebook_dependency_plan"]["provider_env_vars"] == []
    assert manifest["notebook_dependency_plan"]["install_commands"] == []
    notebook_path = Path(manifest["notebook_path"])
    blockers = [
        report.message
        for report in NotebookValidator().validate_all(notebook_path)
        if not report.passed and report.severity == "error"
    ]
    assert not blockers, blockers
    _verify_generated_notebook(
        nbformat.read(notebook_path, as_version=4), tmp_path, monkeypatch
    )


@pytest.mark.asyncio
async def test_live_pipeline_composition_uses_the_local_router_builders(
    tmp_path, monkeypatch
):
    def unexpected_model(*args, **kwargs):
        pytest.fail("The deterministic graph stages must not construct a model")

    for name in (
        "RequirementsAnalyst",
        "GraphDesigner",
        "ToolchainEngineer",
        "NotebookComposer",
    ):
        monkeypatch.setattr(nodes, name, unexpected_model)
    state = {
        "user_prompt": PROMPT,
        "architecture_type": "router",
        "architecture_justification": "Explicit router architecture",
        "constraints": [],
    }
    state.update(await nodes.intake_node(state))
    assert [constraint.value for constraint in state["constraints"]] == [PROMPT]
    state.update(await nodes.graph_design_node(state))
    state.update(await nodes.tooling_plan_node(state))
    state.update(await nodes.notebook_assembly_node(state))
    assert state["tools_plan"] == []
    assert state["notebook_composition_feedback"].resolved_model is None
    typed_state = {
        **state,
        "workflow_design": {
            **state["workflow_design"],
            "graph_exports": state["graph_exports"],
        },
    }
    typed_composition = await nodes.notebook_assembly_node(typed_state)
    assert typed_composition["generated_cells"] == state["generated_cells"]
    notebook = NotebookComposer().build_notebook(state["generated_cells"])
    _verify_generated_notebook(notebook, tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("prompt", "architecture"),
    [
        ("Use a model to decide how to handle the operation kg_to_g.", "router"),
        (PROMPT.replace("kg_to_g", "miles_to_km"), "router"),
        (PROMPT, "subagents"),
    ],
)
def test_operation_router_requires_supported_operation_and_explicit_local_runtime(
    prompt, architecture
):
    assert not requests_operation_router(prompt, architecture)


@pytest.mark.parametrize(
    "prompt",
    [
        "Build a credential-free router for operation kg_to_g and g_to_kg. Convert both.",
        "Build a credential-free router. Reject operation kg_to_g. Allow only g_to_kg.",
        f"{PROMPT} Reject negative quantities with an explicit error.",
    ],
)
@pytest.mark.asyncio
async def test_stub_generation_rejects_requirements_outside_the_recipe(
    prompt, tmp_path, monkeypatch
):
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))
    with pytest.raises(GenerationError) as error:
        await generate_artifacts(
            prompt, output_dir="router", mode="stub", agent_type="router"
        )
    assert error.value.code == "unsupported_operation_router_requirements"
    assert error.value.status_code == 422
    assert not (tmp_path / "router" / "notebook.ipynb").exists()


@pytest.mark.parametrize(
    "original, follow_up, prompt",
    [
        (PROMPT, "Correction: reject kg_to_g and support g_to_kg.", PROMPT),
        (
            "Create a credential-free units router.",
            "Support operations kg_to_g and g_to_kg.",
            "Support operations kg_to_g and g_to_kg.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_stub_generation_rejects_unsupported_dialog_requirements(
    original, follow_up, prompt, tmp_path, monkeypatch
):
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))
    with pytest.raises(GenerationError) as error:
        await generate_artifacts(
            prompt,
            output_dir="router",
            mode="stub",
            agent_type="router",
            requirements_messages=[
                {"role": "user", "content": original},
                {"role": "user", "content": follow_up},
            ],
        )
    assert error.value.code == "unsupported_operation_router_requirements"


@pytest.mark.parametrize(
    "dialog, constraints",
    [
        ([{"role": "user", "content": "Also convert kilograms to pounds."}], []),
        (
            [],
            [Constraint(type="goal", value="Reject kg_to_g and support only g_to_kg.")],
        ),
    ],
)
@pytest.mark.asyncio
async def test_graph_design_checks_dialog_and_resolved_constraints(dialog, constraints):
    with pytest.raises(GenerationError) as error:
        await nodes.graph_design_node(
            {
                "user_prompt": PROMPT,
                "architecture_type": "router",
                "architecture_justification": "Explicit router architecture",
                "requirements_messages": dialog,
                "constraints": constraints,
            }
        )
    assert error.value.code == "unsupported_operation_router_requirements"
