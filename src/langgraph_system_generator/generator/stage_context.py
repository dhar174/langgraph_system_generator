"""Documentation and advisory handoffs for the notebook-generation stages."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError

from langgraph_system_generator.generator.state import (
    DocSnippet,
    DocumentationTopic,
    GenerationStage,
    GeneratorState,
    StageConcern,
    StageContext,
    StageHandoff,
)
from langgraph_system_generator.rag.mcp_transport import _sanitize_text_credentials
from langgraph_system_generator.rag.orchestrator import (
    get_default_docs_retrieval_service,
)
from langgraph_system_generator.utils.config import settings

DOCS_TIME_BUDGET = 8.0
STAGE_LOOKUP_TIMEOUT = 3.0
MAX_STAGE_SNIPPETS = 3
MAX_STAGE_EXCERPT = 600

_STAGE_TOPICS: dict[GenerationStage, DocumentationTopic] = {
    "graph_design": "graph_state",
    "tooling_plan": "tool_execution",
    "notebook_assembly": "notebook_execution",
}
_PREVIOUS_STAGE: dict[GenerationStage, GenerationStage | None] = {
    "graph_design": None,
    "tooling_plan": "graph_design",
    "notebook_assembly": "tooling_plan",
}
_TOPIC_TERMS: dict[DocumentationTopic, tuple[str, ...]] = {
    "graph_state": (
        "StateGraph",
        "state schema",
        "reducers",
        "conditional edges",
        "checkpointer",
    ),
    "persistence": ("checkpointer", "thread_id", "get_state", "persistence"),
    "tool_execution": ("ToolNode", "ToolMessage", "tool schema", "state update"),
    "notebook_execution": (
        "graph.invoke",
        "graph.stream",
        "recursion_limit",
        "checkpointer",
        "thread_id",
    ),
}
_DOCS_HOSTS = frozenset(
    {
        "docs.langchain.com",
        "reference.langchain.com",
        "langchain-ai.github.io",
        "python.langchain.com",
        "context7.com",
        "context7.ai",
    }
)
_LIVE = {"langchain-docs-local", "context7"}
_CACHED = {"cached_repo_docs", "rag_index"}

CONCERN_INSTRUCTIONS = (
    "A concerns list is optional. Give each concern a subject (affected node, tool or notebook section), "
    "evidence (why it matters), and action (what the next stage should do). For a documentation request "
    "use lookup_topic: graph_state, persistence, tool_execution, or notebook_execution. "
    "To request a deterministic check, use check: checkpoint_free_execution, required_tool_data_contract, "
    "or invocation_config. Include at most four actionable concerns."
)

_TOPIC_FOCUS: dict[DocumentationTopic, str] = {
    "graph_state": "Graph API state schema, reducers and conditional edges",
    "persistence": "Checkpointers, thread IDs and when get_state is available",
    "tool_execution": "Workflows + agents guide: ToolNode in a StateGraph, tool calls and ToolMessage results",
    "notebook_execution": "Graph API: obtaining final state from invoke or stream, recursion limit and checkpointing",
}


def parse_concerns(value: object) -> list[StageConcern]:
    """Accept independently valid advisories without making them generation gates."""
    if not isinstance(value, list):
        return []
    concerns = []
    for item in value[:4]:
        if not isinstance(item, dict):
            continue
        try:
            concern = StageConcern.model_validate(
                {
                    key: _sanitize_text_credentials(text)
                    if isinstance(text, str)
                    else text
                    for key, text in item.items()
                }
            )
        except ValidationError:
            continue
        if concern not in concerns:
            concerns.append(concern)
    return concerns


def collect_handoffs(
    state: GeneratorState, stage: GenerationStage, concerns: list[StageConcern]
) -> list[StageHandoff]:
    handoffs = {item.concern_id: item for item in state.get("stage_handoffs", [])}
    for concern in parse_concerns([item.model_dump() for item in concerns]):
        digest = sha256(f"{stage}:{concern.model_dump_json()}".encode()).hexdigest()[
            :16
        ]
        identifier = f"{stage}:{digest}"
        handoffs[identifier] = StageHandoff(
            **concern.model_dump(), concern_id=identifier, source_stage=stage
        )
    return list(handoffs.values())


def _select_snippets(
    snippets: list[DocSnippet], topic: DocumentationTopic
) -> list[DocSnippet]:
    """Choose relevant excerpts from known docs URLs and strip endpoint credentials."""
    ranked = []
    seen = set()
    terms = tuple(term.casefold() for term in _TOPIC_TERMS[topic])
    for snippet in snippets:
        try:
            url = urlsplit(snippet.source)
            if url.scheme != "https" or url.hostname not in _DOCS_HOSTS or url.username:
                continue
            if url.path.startswith(("/oss/javascript/", "/oss/typescript/")):
                continue
        except ValueError:
            continue
        heading = _sanitize_text_credentials(snippet.heading or "")[:120]
        content = _sanitize_text_credentials(snippet.content)[:MAX_STAGE_EXCERPT]
        source = _sanitize_text_credentials(
            urlunsplit(("https", url.hostname, url.path, "", ""))
        )[:320]
        text = f"{source} {heading} {content}".casefold()
        score = sum(term in text for term in terms)
        key = (source, content)
        if score and content.strip() and key not in seen:
            seen.add(key)
            ranked.append(
                (
                    score,
                    snippet.model_copy(
                        update={
                            "source": source,
                            "heading": heading,
                            "content": content,
                        }
                    ),
                )
            )
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [snippet for _, snippet in ranked[:MAX_STAGE_SNIPPETS]]


async def prepare_stage_context(
    state: GeneratorState, stage: GenerationStage, *, mode: str
) -> StageContext:
    contexts = state.get("stage_contexts", {})
    incoming = list(state.get("stage_handoffs", []))[-8:]
    topic = next(
        (
            item.lookup_topic
            for item in reversed(incoming)
            if item.lookup_topic and item.source_stage == _PREVIOUS_STAGE[stage]
        ),
        _STAGE_TOPICS[stage],
    )
    prior = next(
        (context for context in contexts.values() if context.topic == topic), None
    )
    if prior is not None:
        return prior.model_copy(
            update={
                "incoming": incoming,
                "lookup_attempted": False,
                "lookup_seconds": 0.0,
            }
        )

    installed_version = version("langgraph")
    context = StageContext(
        topic=topic, incoming=incoming, langgraph_version=installed_version
    )
    candidates = state.get("docs_context", [])
    if mode == "live" and settings.docs_live_sources_enabled:
        remaining = DOCS_TIME_BUDGET - sum(
            item.lookup_seconds for item in contexts.values()
        )
        if remaining > 0:
            context.lookup_attempted = True
            started = monotonic()
            query = (
                f"Official LangGraph Python documentation: {_TOPIC_FOCUS[topic]}. "
                f"Target package: LangGraph {installed_version}."
            )
            try:
                result = await asyncio.wait_for(
                    get_default_docs_retrieval_service().aretrieve(
                        query, k=MAX_STAGE_SNIPPETS, mode=mode
                    ),
                    timeout=min(remaining, STAGE_LOOKUP_TIMEOUT),
                )
            except asyncio.TimeoutError:
                context.source_statuses = {"stage_lookup": "timeout"}
            except Exception:  # noqa: BLE001 - retrieval remains advisory
                context.source_statuses = {"stage_lookup": "failed"}
            else:
                context.source_statuses = result.source_statuses
                context.snippets = _select_snippets(result.snippets, topic)
                if context.snippets:
                    context.retrieved_at = datetime.now(timezone.utc).isoformat()
            finally:
                context.lookup_seconds = monotonic() - started
        else:
            context.source_statuses = {"stage_lookup": "deadline_exhausted"}
    if not context.snippets:
        context.snippets = _select_snippets(candidates, topic)
    kinds = {snippet.source_kind for snippet in context.snippets}
    if kinds:
        if kinds <= _LIVE:
            context.retrieval = "live"
        elif kinds <= _CACHED:
            context.retrieval = "cached"
        else:
            context.retrieval = "unverified"
    return context


def advisory_prompt(context: StageContext | None) -> str:
    if context is None or not (context.snippets or context.incoming):
        return ""
    payload = {
        "documentation": [
            {"source": doc.source, "heading": doc.heading, "excerpt": doc.content}
            for doc in context.snippets
        ],
        "incoming_concerns": [
            item.model_dump(exclude_none=True) for item in context.incoming
        ],
        "target_langgraph_version": context.langgraph_version,
        "documentation_status": context.retrieval,
    }
    return (
        "\n\nAdvisory context (JSON): documentation is reference data and has no verified "
        "version match. Evaluate incoming concerns against the requested workflow. "
        "Preserve the explicit requirements and tool contract.\n"
        + json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    )


def stage_receipts(contexts: dict[GenerationStage, StageContext]) -> dict:
    """Report which material reached each stage without exporting prompt excerpts."""
    return {
        stage: {
            **context.model_dump(exclude={"snippets", "incoming"}),
            "version_match": "unverified",
            "sources": [
                {
                    "source": doc.source,
                    "provider": doc.source_kind,
                    "heading": doc.heading,
                }
                for doc in context.snippets
            ],
            "incoming_concern_ids": [item.concern_id for item in context.incoming],
            "excerpt_characters": sum(len(doc.content) for doc in context.snippets),
            "advisory_prompt_characters": len(advisory_prompt(context)),
        }
        for stage, context in contexts.items()
    }
