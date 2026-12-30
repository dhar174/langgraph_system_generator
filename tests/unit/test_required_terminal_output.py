"""Terminal output evidence must be specific to the invocation."""

from typing import Annotated

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import ValidationError
from typing_extensions import TypedDict

from langgraph_system_generator.qa.execution_models import ExecutionCase
from langgraph_system_generator.qa.execution_probe import probe
from langgraph_system_generator.qa.execution_qualification import required_assertions


class WorkflowState(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    final_output: str | int | None


def _graph():
    def finish(state):
        text = state["messages"][-1].content
        if text == "write":
            return {"final_output": "budget total"}
        if text == "clear":
            return {"final_output": None}
        if text == "zero":
            return {"final_output": 0}
        if text == "false":
            return {"final_output": False}
        if text == "blank":
            return {"final_output": "  "}
        return {}

    workflow = StateGraph(WorkflowState)
    workflow.add_node("finish", finish)
    workflow.add_edge(START, "finish")
    workflow.add_edge("finish", END)
    return workflow.compile(checkpointer=InMemorySaver())


def _case(*invocations):
    return {
        "id": "terminal-output-control",
        "prompt": "Write a household budget total at the end of the workflow.",
        "architecture": "router",
        "fixture": "support-router-v1",
        "dependencies": ["langgraph"],
        "invocations": [
            {
                "expected_nodes": ["finish"],
                "thread_id": "budget",
                **invocation,
            }
            for invocation in invocations
        ],
        "untested": ["Provider classification"],
    }


def _run(case):
    namespace = {
        "graph": _graph(),
        "CANONICAL_GRAPH_SPEC": {"nodes": [{"name": "finish"}]},
        "RUN_INTERACTIVE_LOOP": False,
    }
    return {
        item["name"]: item["passed"] for item in probe(namespace, case)["assertions"]
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("no write", False),
        ("clear", False),
        ("blank", False),
        ("write", True),
        ("zero", True),
        ("false", True),
    ],
)
def test_terminal_completion_does_not_prove_a_required_write(text, expected):
    case = _case(
        {"id": "budget", "text": text, "required_output_writes": ["final_output"]}
    )
    report = _run(case)
    assert report["budget:terminal"]
    assert report["budget:output_write:final_output"] is expected
    assert "budget:output_write:final_output" in required_assertions(
        ExecutionCase.model_validate(case)
    )


def test_checkpoint_value_cannot_satisfy_a_new_required_write():
    case = _case(
        {"id": "seed", "text": "write"},
        {
            "id": "followup",
            "text": "skip writing",
            "expected_state": {"final_output": "budget total"},
            "required_output_writes": ["final_output"],
        },
    )
    report = _run(case)
    assert report["followup:terminal"]
    assert report["followup:state:final_output"]
    assert not report["followup:output_write:final_output"]


def test_message_only_workflow_can_finish_without_an_output_write_contract():
    case = _case({"id": "message-only", "text": "skip writing"})
    report = _run(case)
    assert report["message-only:terminal"]
    assert all(":output_write:" not in assertion for assertion in report)


@pytest.mark.parametrize(
    "opts",
    [
        {"terminal": False},
        {"expected_error": "ValueError"},
        {"required_output_writes": ["final_output", "final_output"]},
        {"required_output_writes": [""]},
        {"required_output_writes": ["final_output\n"]},
        {"required_output_writes": [" final_output"]},
    ],
)
def test_invalid_terminal_output_expectations_are_rejected(opts):
    case = _case(
        {"id": "bad", "text": "", "required_output_writes": ["final_output"], **opts}
    )
    with pytest.raises(ValidationError):
        ExecutionCase.model_validate(case)


@pytest.mark.parametrize("clear_value", [None, "   "])
def test_mid_invocation_clear_fails_required_output_write(clear_value):
    def draft(_state):
        return {"final_output": "draft"}

    def erase(_state):
        return {"final_output": clear_value}

    workflow = StateGraph(WorkflowState)
    workflow.add_node("draft", draft)
    workflow.add_node("erase", erase)
    workflow.add_edge(START, "draft")
    workflow.add_edge("draft", "erase")
    workflow.add_edge("erase", END)
    namespace = {
        "graph": workflow.compile(checkpointer=InMemorySaver()),
        "CANONICAL_GRAPH_SPEC": {"nodes": [{"name": "draft"}, {"name": "erase"}]},
        "RUN_INTERACTIVE_LOOP": False,
    }
    case = _case(
        {
            "id": "overwrite",
            "text": "go",
            "expected_nodes": ["draft", "erase"],
            "required_output_writes": ["final_output"],
        }
    )
    result = probe(namespace, case)["assertions"]
    checks = {item["name"]: item for item in result}
    assert checks["overwrite:terminal"]["passed"]
    assert not checks["overwrite:output_write:final_output"]["passed"]
    assert "written=True" in checks["overwrite:output_write:final_output"]["detail"]


def test_missing_output_mutation_detection_rejects_unrelated_failure(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from langgraph_system_generator.qa.execution_models import (
        AssertionResult,
        ExecutionResult,
    )

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from run_generated_notebook_eval import applicable_mutations, mutation_detected

    assert "missing-terminal-output" not in applicable_mutations(
        SimpleNamespace(cases=[])
    )
    clean = ExecutionResult(
        case_id="support-router",
        fixture="support-router-v1",
        status="passed",
        cleanup_verified=True,
        generator_revision="c" * 40,
        source_dirty=False,
        source_diff_sha256="d" * 64,
        source_tree_sha256="e" * 64,
        source_files_sha256={"src/example.py": "f" * 64},
        notebook_path="notebook.ipynb",
        notebook_sha256="1" * 64,
        candidate_sha256="a" * 64,
        original_candidate_sha256="a" * 64,
        executed=["LangGraph"],
        observations=[{"invocation": "billing", "nodes": ["router", "billing"]}],
        assertions=[AssertionResult(name="billing:terminal", passed=True)],
    )
    expected_mutant = ExecutionResult(
        case_id="support-router",
        fixture="support-router-v1",
        mutation="missing-terminal-output",
        mutation_applied=True,
        status="failed",
        cleanup_verified=True,
        generator_revision="c" * 40,
        source_dirty=False,
        source_diff_sha256="d" * 64,
        candidate_sha256="b" * 64,
        original_candidate_sha256="a" * 64,
        assertions=[
            AssertionResult(name="billing:terminal", passed=True),
            AssertionResult(name="billing:executed_nodes", passed=True),
            AssertionResult(name="billing:state:final_output", passed=False),
            AssertionResult(name="billing:output_write:final_output", passed=False),
        ],
    )
    assert mutation_detected(clean, expected_mutant)
    mutant = expected_mutant.model_copy(
        update={
            "assertions": [
                *expected_mutant.assertions,
                AssertionResult(name="technical:executed_nodes", passed=False),
            ]
        }
    )
    assert not mutation_detected(clean, mutant)
