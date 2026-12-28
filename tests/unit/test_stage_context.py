"""Exercise stage prompts, scoped retrieval and candidate-bound handoff checks."""

import asyncio
import json
import os
import runpy
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from langgraph_system_generator import cli
from langgraph_system_generator.generator import nodes, stage_context
from langgraph_system_generator.generator.agents import (
    graph_designer,
    notebook_composer,
    requirements_analyst,
    toolchain_engineer,
)
from langgraph_system_generator.generator.state import CellSpec, DocSnippet
from langgraph_system_generator.qa.stage_handoffs import evaluate_stage_handoffs
from langgraph_system_generator.rag.orchestrator import (
    DocsRetrievalService,
    DocsSourceRegistry,
)
from langgraph_system_generator.rag.providers import langchain_local
from langgraph_system_generator.utils.config import settings

DOCS_URL = "https://docs.langchain.com/oss/python/langgraph/"
DOCS = {
    "graph_design": (
        "graph-api-state",
        "StateGraph nodes emit partial state updates, and field reducers define how updates merge.",
    ),
    "tooling_plan": (
        "workflows-agents",
        "ToolNode runs requested tools and provides ToolMessage results to the graph.",
    ),
    "notebook_assembly": (
        "checkpointers",
        "Use graph.invoke results or streamed state when no checkpointer is configured. A thread_id identifies saved state.",
    ),
}
DESIGN_CONCERN = {
    "subject": "Budget tools",
    "evidence": "The canonical data contract requires both local tool outputs.",
    "action": "Verify both tools are registered with their canonical argument and result fields.",
    "lookup_topic": "tool_execution",
    "check": "required_tool_data_contract",
}
PLANNING_CONCERN = {
    "subject": "Alternate budget route",
    "evidence": "The unsupported example goes straight to the out-of-scope node.",
    "action": "Keep the unsupported route free of calls to either budget tool.",
    "lookup_topic": "persistence",
}

TOOL_SOURCE = {
    "data_processor": """from langchain_core.tools import tool
@tool
def data_processor(income: float, expenses: float, savings: float) -> dict:
    \"""Calculate a household budget balance.\"""
    return {"monthly_income": income, "monthly_expenses": expenses,
            "monthly_savings": savings, "remaining": income - expenses - savings}
""",
    "schema_validator": """from langchain_core.tools import tool
@tool
def schema_validator(
    total_income: float, total_expenses: float, total_savings: float, remaining: float
) -> dict:
    \"""Validate the balance against the mapped totals.\"""
    return {"valid": remaining == total_income - total_expenses - total_savings}
""",
}


def budget_router_workflow():
    fixtures = runpy.run_path(
        str(Path(__file__).with_name("test_required_tool_contract.py"))
    )
    contract = fixtures["budget_contract"].__wrapped__()
    workflow = fixtures["budget_workflow"].__wrapped__(contract)
    workflow.update(
        entry_point="choose",
        checkpointing=False,
        runtime_kind="application",
        runtime_output={
            "kind": "application_result",
            "state_field": "remaining",
            "producer_node": "calculate",
        },
        execution_examples={
            "supported": {
                "prompt": "Show my budget for income 3000, expenses 1000, and savings 200.",
                "inputs": {"income": 3000, "expenses": 1000, "savings": 200},
            },
            "unsupported": {
                "prompt": "What is the weather in Reykjavík?",
                "inputs": {},
            },
        },
        terminal_nodes=["terminal"],
        domain_terms=["budget", "income", "expenses", "savings"],
        conditional_edges=[
            {
                "from": "choose",
                "condition": "Choose a budget or unsupported request.",
                "branches": {"budget": "calculate", "other": "other"},
            }
        ],
    )
    workflow["nodes"] = [
        {"name": "choose", "role": "router", "purpose": "Classify budget requests."},
        *workflow["nodes"],
        {"name": "result", "purpose": "Present the validated household budget."},
        {
            "name": "other",
            "purpose": "Explain that unsupported requests are out of scope.",
        },
        {"name": "terminal", "role": "terminal", "purpose": "Finish the graph."},
    ]
    workflow["edges"].extend(
        [
            {"from": "validate", "to": "result"},
            {"from": "result", "to": "terminal"},
            {"from": "other", "to": "terminal"},
        ]
    )
    next(
        mapping
        for mapping in contract["mappings"]
        if mapping["to"]["field"] == "validated"
    )["consumer_node"] = "result"
    contract["mappings"].append(
        {
            "from": {"kind": "tool", "field": "remaining", "tool_id": "data_processor"},
            "to": {"kind": "state", "field": "remaining"},
            "consumer_node": "result",
        }
    )
    return workflow


def prompt_context(messages):
    return json.loads(messages[-1].content.split("contract.\n", 1)[1])


@pytest.mark.asyncio
async def test_actual_stage_prompts_and_manifest_use_docs_and_handoffs(
    monkeypatch, tmp_path
):
    """Use current official-docs facts through the real MCP adapter with fake transport."""
    workflow = budget_router_workflow()
    queries = []
    expected_docs = {
        stage: {
            "source": DOCS_URL + section,
            "excerpt": excerpt,
            "heading": "Python result",
        }
        for stage, (section, excerpt) in DOCS.items()
    }
    if capture_path := os.environ.get("LNF_TEST_OFFICIAL_DOCS_CAPTURE"):
        expected_docs = json.loads(Path(capture_path).read_text(encoding="utf-8"))
        assert set(expected_docs) == set(DOCS)

    async def docs_reply(*, endpoint, tool_name, arguments, timeout_seconds):
        assert endpoint == "https://docs.langchain.com/mcp" and tool_name == "search"
        query = arguments["query"]
        queries.append(query)
        stage = (
            "graph_design"
            if "reducers" in query
            else "tooling_plan"
            if "ToolNode" in query
            else "notebook_assembly"
        )
        doc = expected_docs[stage]
        assert doc["source"].startswith("https://docs.langchain.com/oss/python/")
        excerpt = doc["excerpt"]
        return {
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Title: JavaScript result\nLink: https://docs.langchain.com/oss/javascript/langgraph/graph-api\n"
                            f"Content: {excerpt}"
                        ),
                    },
                    {
                        "type": "text",
                        "text": (
                            f"Title: {doc['heading']}\nLink: {doc['source']}\nContent: {excerpt}"
                        ),
                    },
                ]
            }
        }

    monkeypatch.setattr(settings, "docs_live_sources_enabled", True)
    monkeypatch.setattr(langchain_local, "call_mcp_tool", docs_reply)
    service = DocsRetrievalService(
        registry=DocsSourceRegistry(
            providers=[
                langchain_local.LangChainDocsLocalProvider(
                    endpoint_url="https://docs.langchain.com/mcp"
                ),
            ]
        )
    )
    monkeypatch.setattr(
        stage_context, "get_default_docs_retrieval_service", lambda: service
    )
    empty_service = DocsRetrievalService(registry=DocsSourceRegistry(providers=[]))
    monkeypatch.setattr(
        nodes, "get_default_docs_retrieval_service", lambda: empty_service
    )
    monkeypatch.setenv("BASE_OUTPUT_DIR", str(tmp_path))

    received = {}

    async def intake(_messages):
        return AIMessage(
            content=json.dumps(
                {
                    "constraints": [
                        {
                            "type": "goal",
                            "value": "Compute and validate a household budget",
                        }
                    ],
                    "intent": {
                        "runtime_kind": "application",
                        "application_objective": {
                            "value": "family-budget notebook",
                            "status": "explicit",
                            "source": {"role": "user", "turn": 1},
                        },
                    },
                }
            )
        )

    async def design(messages):
        received["graph_design"] = prompt_context(messages)
        return AIMessage(content=json.dumps({**workflow, "concerns": [DESIGN_CONCERN]}))

    async def plan(messages):
        received["tooling_plan"] = prompt_context(messages)
        return AIMessage(
            content=json.dumps(
                {
                    "tools": [
                        {
                            "tool_id": key,
                            "purpose": "Run the required budget calculation",
                        }
                        for key in TOOL_SOURCE
                    ],
                    "concerns": [PLANNING_CONCERN],
                }
            )
        )

    async def compose(messages):
        received["notebook_assembly"] = prompt_context(messages)
        text = messages[-1].content.split(
            "Required data contract (if present, use these exact input argument names and output object fields):\n",
            1,
        )[1]
        contract = json.JSONDecoder().raw_decode(text)[0]
        return AIMessage(content=TOOL_SOURCE[contract["tool_id"]])

    for module, invoke in (
        (requirements_analyst, intake),
        (graph_designer, design),
        (toolchain_engineer, plan),
        (notebook_composer, compose),
    ):
        client = type("ScriptedChat", (), {"ainvoke": staticmethod(invoke)})()
        monkeypatch.setattr(module, "ChatOpenAI", lambda client=client, **_: client)

    artifacts = await cli.generate_artifacts(
        "Create a family budget notebook with an unsupported route.",
        output_dir=tmp_path / "budget",
        mode="live",
        formats=["ipynb"],
        agent_type="router",
    )

    assert len(queries) == 3
    assert all("Target package: LangGraph" in query for query in queries)
    assert "when get_state is available" in queries[-1]
    assert set(received) == set(DOCS)
    for name, doc in expected_docs.items():
        assert received[name]["documentation"] == [doc]
        assert received[name]["documentation_status"] == "live"
    assert received["graph_design"]["incoming_concerns"] == []
    assert [
        item["action"] for item in received["tooling_plan"]["incoming_concerns"]
    ] == [
        DESIGN_CONCERN["action"],
    ]
    assert [
        item["action"] for item in received["notebook_assembly"]["incoming_concerns"]
    ] == [
        DESIGN_CONCERN["action"],
        PLANNING_CONCERN["action"],
    ]
    manifest = json.loads(Path(artifacts["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest == artifacts["manifest"]
    assert manifest["generation_outcome"]["blocking_count"] == 0
    assert "stage_contexts" not in artifacts["result"]
    assert set(manifest["stage_documentation"]) == set(DOCS)
    for stage_receipt in manifest["stage_documentation"].values():
        assert stage_receipt["version_match"] == "unverified"
        assert stage_receipt["retrieved_at"]
        assert stage_receipt["sources"][0]["provider"] == "langchain-docs-local"
        assert stage_receipt["source_statuses"] == {"langchain-docs-local": "success"}
    for doc in expected_docs.values():
        assert doc["excerpt"] not in json.dumps(manifest["stage_documentation"])
    handoffs = manifest["stage_handoffs"]
    assert [item["source_stage"] for item in handoffs] == [
        "graph_design",
        "tooling_plan",
        "notebook_assembly",
    ]
    dispositions = manifest["stage_handoff_checks"]
    assert [item["status"] for item in dispositions] == [
        "resolved",
        "carried_forward",
        "resolved",
    ]
    assert (
        dispositions[2]["candidate_id"]
        == manifest["generation_outcome"]["candidate"]["sha256"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "outcome"), [("stub", "none"), ("live", "timeout"), ("live", "empty")]
)
async def test_unavailable_live_docs_fall_back_without_mislabeling_cache(
    monkeypatch, mode, outcome
):
    async def docs_request(*args, **kwargs):
        if outcome == "timeout":
            raise asyncio.TimeoutError
        return stage_context.get_default_docs_retrieval_service().registry_result

    from langgraph_system_generator.rag.orchestrator import DocsRetrievalResult

    retrieve = AsyncMock(side_effect=docs_request)
    service = type(
        "TestDocsService",
        (),
        {
            "aretrieve": retrieve,
            "registry_result": DocsRetrievalResult(),
        },
    )()
    monkeypatch.setattr(settings, "docs_live_sources_enabled", True)
    monkeypatch.setattr(
        stage_context, "get_default_docs_retrieval_service", lambda: service
    )
    monkeypatch.setattr(
        stage_context,
        "_TOPIC_TERMS",
        {
            **stage_context._TOPIC_TERMS,
            "graph_state": ("StateGraph",),
        },
    )
    snippet = DocSnippet(
        content="StateGraph " + "state " * 250,
        source=DOCS_URL + "graph-api?token=synthetic-secret",
        source_kind="cached_repo_docs",
    )
    context = await stage_context.prepare_stage_context(
        {"docs_context": [snippet]}, "graph_design", mode=mode
    )
    assert context.retrieval == "cached" and context.retrieved_at is None
    assert context.lookup_attempted == (mode == "live")
    assert len(context.snippets[0].content) == stage_context.MAX_STAGE_EXCERPT
    assert "synthetic-secret" not in stage_context.advisory_prompt(context)
    if mode == "stub":
        retrieve.assert_not_awaited()
    else:
        retrieve.assert_awaited_once()
    if outcome == "timeout":
        assert context.source_statuses == {"stage_lookup": "timeout"}


@pytest.mark.asyncio
async def test_repeated_topics_are_reused_and_run_retrieval_budget_is_bounded(
    monkeypatch,
):
    monkeypatch.setattr(settings, "docs_live_sources_enabled", True)
    service = AsyncMock()
    monkeypatch.setattr(
        stage_context, "get_default_docs_retrieval_service", lambda: service
    )
    cached_context = stage_context.StageContext(
        topic="graph_state",
        lookup_attempted=True,
        lookup_seconds=8,
        langgraph_version="1.3.3",
    )
    state = {"stage_contexts": {"graph_design": cached_context}}
    state["stage_handoffs"] = stage_context.collect_handoffs(
        state,
        "graph_design",
        stage_context.parse_concerns(
            [{**DESIGN_CONCERN, "lookup_topic": "graph_state"}]
        ),
    )
    repeated = await stage_context.prepare_stage_context(
        state, "tooling_plan", mode="live"
    )
    deferred = await stage_context.prepare_stage_context(
        state, "notebook_assembly", mode="live"
    )
    assert repeated.topic == "graph_state" and repeated.lookup_seconds == 0
    assert repeated.incoming and not repeated.lookup_attempted
    assert deferred.source_statuses == {"stage_lookup": "deadline_exhausted"}
    service.aretrieve.assert_not_awaited()


def test_invalid_concerns_are_advisory_and_a_real_checkpoint_violation_is_blocked():
    checkpoint = {**DESIGN_CONCERN, "check": "checkpoint_free_execution"}
    concerns = stage_context.parse_concerns(
        [
            checkpoint,
            checkpoint,
            {**checkpoint, "lookup_topic": "https://untrusted.example/"},
            {**checkpoint, "action": " "},
        ]
    )
    handoffs = stage_context.collect_handoffs({}, "notebook_assembly", concerns)
    assert len(handoffs) == 1
    assert handoffs == stage_context.collect_handoffs(
        {"stage_handoffs": handoffs}, "notebook_assembly", concerns
    )
    cells = [
        CellSpec(
            cell_type="code",
            section="execution",
            content="final_state = graph.get_state(config)",
        )
    ]
    reports, dispositions = evaluate_stage_handoffs(
        handoffs, [], cells, {"checkpointing": False}, "exact-candidate"
    )
    assert not reports[0].passed and reports[0].severity == "error"
    assert dispositions[0]["status"] == "failed_check"
    assert dispositions[0]["candidate_id"] == "exact-candidate"

    reports, dispositions = evaluate_stage_handoffs(
        handoffs, [], cells, {"checkpointing": True}, "checkpointed-candidate"
    )
    assert not reports and dispositions[0]["status"] == "carried_forward"
