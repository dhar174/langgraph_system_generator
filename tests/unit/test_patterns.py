"""Tests for modernized pattern generator output."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from langgraph_system_generator.patterns import (
    AutoAgentPattern,
    CritiqueLoopPattern,
    DeepAgentsPattern,
    HybridPattern,
    RouterPattern,
    SubagentsPattern,
)


class TestRouterPattern:
    """Tests for RouterPattern code generation."""

    def test_generate_state_code_basic(self):
        """Test basic state code generation."""
        code = RouterPattern.generate_state_code()

        assert "class WorkflowState(TypedDict, total=False):" in code
        assert "route: str" in code
        assert "results: Annotated[Dict[str, str], merge_dicts]" in code
        assert "final_output: str" in code

    def test_generate_state_code_with_additional_fields(self):
        """Test state code generation with additional fields."""
        additional = {"custom_field": "Custom data", "counter": "Iteration count"}
        code = RouterPattern.generate_state_code(additional_fields=additional)

        assert "custom_field: str  # Custom data" in code
        assert "counter: int  # Iteration count" in code

    def test_generate_router_node_code_structured(self):
        """Test router node generation with structured output."""
        routes = ["search", "analyze", "summarize"]
        code = RouterPattern.generate_router_node_code(
            routes, use_structured_output=True
        )

        assert "def router_node(state: WorkflowState, window_size: int = 5)" in code
        assert "class RouteDecision(BaseModel):" in code
        assert '"search"' in code
        assert '"analyze"' in code
        assert '"summarize"' in code
        assert '"fallback"' in code
        assert "unsupported requests" in code
        assert "with_structured_output" in code

    def test_generate_router_node_code_simple(self):
        """Test router node generation without structured output."""
        routes = ["search", "analyze"]
        code = RouterPattern.generate_router_node_code(
            routes, use_structured_output=False
        )

        assert "def router_node(state: WorkflowState, window_size: int = 5)" in code
        assert "SystemMessage" in code
        assert "with_structured_output" not in code

    def test_generate_route_node_code(self):
        """Test route handler node generation."""
        code = RouterPattern.generate_route_node_code(
            "search", "Perform web searches for information"
        )

        assert "def search_node(state: WorkflowState)" in code
        assert "Perform web searches for information" in code
        assert "ChatOpenAI" in code
        assert '"search": response.text' in code

    def test_generate_graph_code_conditional(self):
        """Test graph construction with conditional edges."""
        routes = ["search", "analyze"]
        code = RouterPattern.generate_graph_code(routes, use_conditional_edges=True)

        assert "def route_decision(state: WorkflowState)" in code
        assert "StateGraph(WorkflowState)" in code
        assert 'workflow.add_node("router", router_node)' in code
        assert 'workflow.add_node("fallback", fallback_node)' in code
        assert "add_conditional_edges" in code
        assert "InMemorySaver()" in code

    def test_generate_complete_example(self):
        """Test complete example generation."""
        routes = ["search", "analyze"]
        route_purposes = {"search": "Search for information", "analyze": "Analyze data"}
        code = RouterPattern.generate_complete_example(routes, route_purposes)

        assert "Router Pattern Example" in code
        assert "class WorkflowState" in code
        assert "def router_node" in code
        assert "def search_node" in code
        assert "def analyze_node" in code
        assert "workflow = StateGraph" in code
        assert "if __name__ ==" in code


class TestSubagentsPattern:
    """Tests for SubagentsPattern code generation."""

    def test_generate_state_code_basic(self):
        """Test basic state code generation."""
        code = SubagentsPattern.generate_state_code()

        assert "class WorkflowState(TypedDict, total=False):" in code
        assert "next_agent: str" in code
        assert "instructions: str" in code
        assert "task_results: Annotated[Dict[str, str], merge_dicts]" in code
        assert "task_result_versions: Annotated[Dict[str, int], merge_dicts]" in code
        assert "task_results_summary: str" in code
        assert "task_results_summary_fingerprint: str" in code
        assert "dispatch_log: Annotated[List[str], operator.add]" in code

    def test_generate_state_code_with_additional_fields(self):
        """Test state code generation with additional fields."""
        additional = {"priority": "Task priority level"}
        code = SubagentsPattern.generate_state_code(additional_fields=additional)

        assert "priority: str  # Task priority level" in code
        assert "task_results_summary: str" in code

    def test_generate_supervisor_code_structured(self):
        """Test supervisor node generation with structured output."""
        subagents = ["researcher", "writer", "reviewer"]
        descriptions = {
            "researcher": "Research specialist",
            "writer": "Content writer",
            "reviewer": "Quality reviewer",
        }
        code = SubagentsPattern.generate_supervisor_code(
            subagents, descriptions, use_structured_output=True
        )

        assert "def supervisor_node(state: WorkflowState)" in code
        assert "class SupervisorDecision(BaseModel):" in code
        assert '"researcher"' in code
        assert '"writer"' in code
        assert '"reviewer"' in code
        assert '"FINISH"' in code
        assert "with_structured_output" in code
        assert "ChatOpenAI(" in code
        assert "dispatch_log" in code
        assert "MAX_ITERATIONS" in code
        assert "Older summarized results:" in code
        assert "Recent full results:" in code
        assert '"task_results_summary": task_results_summary' in code

    def test_generate_supervisor_code_simple(self):
        """Test supervisor node generation without structured output."""
        subagents = ["researcher", "writer"]
        code = SubagentsPattern.generate_supervisor_code(
            subagents, use_structured_output=False
        )

        assert "def supervisor_node(state: WorkflowState)" in code
        assert "with_structured_output" not in code
        assert "ChatOpenAI(" in code
        assert "dispatch_log" in code
        assert "MAX_ITERATIONS" in code
        assert "Older summarized results:" in code
        assert "Recent full results:" in code
        assert '"task_results_summary": task_results_summary' in code

    def test_generate_subagent_code(self):
        """Test subagent node generation."""
        code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research and gather information from various sources"
        )

        assert "def researcher_node(state: WorkflowState)" in code
        assert "Research and gather information" in code
        assert "ChatOpenAI" in code
        assert '"researcher": response.text' in code
        assert '"task_result_versions": {"researcher": current_version}' in code
        assert "current_version = max(" in code

    @pytest.mark.parametrize(
        "generate_worker",
        [
            SubagentsPattern.generate_subagent_code,
            HybridPattern.generate_worker_code,
            AutoAgentPattern.generate_worker_code,
        ],
    )
    def test_worker_preserves_only_response_text(self, monkeypatch, generate_worker):
        response = AIMessage(
            content=[
                {"type": "reasoning", "summary": [{"text": "Reasoning metadata"}]},
                {"type": "text", "text": "Specialist answer"},
                {"type": "text", "text": " with details."},
            ]
        )
        llm = MagicMock()
        llm.invoke.return_value = response
        monkeypatch.setattr("langchain_openai.ChatOpenAI", lambda **kwargs: llm)
        namespace = {}
        # Run repository-generated code against the fake model.
        exec(SubagentsPattern.generate_state_code(), namespace)  # noqa: S102
        worker_code = generate_worker("researcher", "Research specialist")
        exec(worker_code, namespace)  # noqa: S102

        update = namespace["researcher_node"]({})

        assert update["task_results"] == {
            "researcher": "Specialist answer with details."
        }

    def test_generate_subagent_code_with_tools(self):
        """Test subagent node generation with tool binding."""
        code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research specialist", include_tools=True
        )

        assert "def researcher_node(state: WorkflowState)" in code
        assert "llm_with_tools = llm.bind_tools(tools)" in code
        assert "llm_with_tools.invoke(" in code
        assert "lookup_context" in code
        # Ensure it's not commented out
        assert "# llm_with_tools = llm.bind_tools" not in code

    def test_generate_graph_code(self):
        """Test graph construction code generation."""
        subagents = ["researcher", "writer"]
        code = SubagentsPattern.generate_graph_code(subagents)

        assert "def finish_node(state: WorkflowState)" in code
        assert "StateGraph(WorkflowState)" in code
        assert 'workflow.add_node("supervisor", supervisor_node)' in code
        assert 'workflow.add_node("researcher", researcher_node)' in code
        assert 'workflow.add_node("writer", writer_node)' in code
        assert 'workflow.add_edge("researcher", "supervisor")' in code
        assert 'workflow.add_edge("finish", END)' in code

    def test_generate_supervisor_code_includes_context_window_management(self):
        """Test supervisor code includes bounded task result context management."""
        code = SubagentsPattern.generate_supervisor_code(["researcher", "writer"])

        assert "MAX_RESULT_CHARS = 2000" in code
        assert "MAX_TOTAL_RESULT_CHARS = 8000" in code
        assert "RECENT_FULL_RESULTS = 2" in code
        assert "def _truncate_result" in code
        assert "def _format_results" in code
        assert "def _summarize_older_results" in code
        assert "def _prepare_task_results_context" in code
        assert "Older summarized results:" in code
        assert "Recent full results:" in code
        assert '"task_results_summary": task_results_summary' in code
        compile(code, "<test_supervisor>", "exec")

    def test_generate_supervisor_code_supports_summary_model_override(self):
        """Test supervisor summarization model can be configured explicitly."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", summary_model="gpt-5-nano")
        code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=config,
        )

        assert "model='gpt-5-nano'" in code
        assert "model='gpt-5-mini'" in code

    def test_generate_supervisor_code_summary_model_defaults(self):
        """Test summary model resolution for standard and custom endpoints."""
        from langgraph_system_generator.utils.config import ModelConfig

        # Default OpenAI endpoint without summary_model -> defaults to gpt-4o-mini
        default_code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=ModelConfig(model="gpt-4o"),
        )
        assert "model='gpt-4o-mini'" in default_code

        # Custom api_base without summary_model -> falls back to primary model
        custom_endpoint_code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=ModelConfig(
                model="local-model",
                api_base="https://custom.endpoint/v1",
            ),
        )
        assert "model='local-model'" in custom_endpoint_code
        assert "gpt-4o-mini" not in custom_endpoint_code

        # Explicit summary_model override wins even with custom api_base
        override_code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=ModelConfig(
                model="local-model",
                api_base="https://custom.endpoint/v1",
                summary_model="local-summarizer",
            ),
        )
        assert "model='local-summarizer'" in override_code

    def test_generate_supervisor_code_notebook_helper(self):
        """Test notebook helper mode delegates to make_llm and passes summary model override."""
        from langgraph_system_generator.utils.config import ModelConfig

        # Standard config: primary is gpt-4o, summary is gpt-4o-mini
        config = ModelConfig(model="gpt-4o")
        code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=config,
            use_notebook_helper=True,
        )

        assert "make_llm(" in code
        assert "make_llm(model='gpt-4o-mini', temperature=0)" in code
        assert "ChatOpenAI(" not in code

        # Explicit override
        config_override = ModelConfig(model="gpt-5-mini", summary_model="gpt-5-nano")
        override_code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=config_override,
            use_notebook_helper=True,
        )
        assert "make_llm(model='gpt-5-nano', temperature=0)" in override_code
        assert "ChatOpenAI(" not in override_code

        # Custom api_base where summary_model defaults to primary: no extra model= needed in make_llm
        config_custom = ModelConfig(
            model="custom-model",
            api_base="https://custom.endpoint/v1",
        )
        custom_code = SubagentsPattern.generate_supervisor_code(
            ["researcher"],
            model_config=config_custom,
            use_notebook_helper=True,
        )
        assert "make_llm(temperature=0)" in custom_code
        assert "ChatOpenAI(" not in custom_code

    def test_generate_supervisor_code_structured_and_unstructured_parity(self):
        """Verify both structured and unstructured supervisor modes prepare bounded context and persist summary."""
        for structured in (True, False):
            code = SubagentsPattern.generate_supervisor_code(
                ["researcher", "writer"],
                use_structured_output=structured,
            )
            assert "_prepare_task_results_context(" in code
            assert "Older summarized results:" in code
            assert "Recent full results:" in code
            assert '"task_results_summary": task_results_summary' in code
            assert '"task_results_summary_fingerprint": task_results_summary_fingerprint' in code
            assert "next_agents" in code
            compile(code, "<test_parity>", "exec")

    def test_generate_graph_code_fanout_and_reducers(self):
        """Ensure Send-based fan-out, multi-agent dispatch, and merge_dicts reducer are preserved."""
        subagents = ["researcher", "writer"]
        graph_code = SubagentsPattern.generate_graph_code(subagents)
        state_code = SubagentsPattern.generate_state_code()

        assert "from langgraph.types import Send" in graph_code
        assert "[Send(destination, state) for destination in destinations]" in graph_code
        assert "supervisor_router" in graph_code
        assert "finish_node" in graph_code
        assert "def merge_dicts(" in state_code
        assert "task_results: Annotated[Dict[str, str], merge_dicts]" in state_code
        assert "task_result_versions: Annotated[Dict[str, int], merge_dicts]" in state_code
        assert "task_results_summary: str" in state_code
        assert "task_results_summary_fingerprint: str" in state_code
        compile(graph_code, "<test_graph>", "exec")
        compile(state_code, "<test_state>", "exec")

    def test_generate_complete_example(self):
        """Test complete example generation."""
        subagents = ["researcher", "writer"]
        descriptions = {"researcher": "Research specialist", "writer": "Content writer"}
        code = SubagentsPattern.generate_complete_example(subagents, descriptions)

        assert "Subagents Pattern Example" in code
        assert "class WorkflowState" in code
        assert "task_results_summary: str" in code
        assert "task_results_summary_fingerprint: str" in code
        assert "task_result_versions: Annotated[Dict[str, int], merge_dicts]" in code
        assert '"task_results_summary": ""' in code
        assert '"task_results_summary_fingerprint": ""' in code
        assert '"task_result_versions": {}' in code
        assert "def supervisor_node" in code
        assert "def researcher_node" in code
        assert "def writer_node" in code
        assert "workflow = StateGraph" in code
        assert "Send(" in code
        compile(code, "<test_complete>", "exec")

    def test_context_window_unchanged_older_results_summarized_only_once(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Verify that unchanged older results are summarized once and reused via fingerprint."""
        mock_llm_instance = MagicMock()
        mock_response = AIMessage(
            content=[
                {"type": "reasoning", "summary": [{"text": "Reasoning metadata"}]},
                {"type": "text", "text": "Concise summary of older specialist results"},
            ]
        )
        mock_llm_instance.invoke.return_value = mock_response
        MockChatOpenAI = MagicMock(return_value=mock_llm_instance)
        monkeypatch.setattr("langchain_openai.ChatOpenAI", MockChatOpenAI)

        code = SubagentsPattern.generate_supervisor_code(["a", "b", "c", "d"])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        task_results = {
            "a": "Agent A output " * 250,
            "b": "Agent B output " * 250,
            "c": "Agent C output " * 250,
            "d": "Agent D output " * 250,
        }
        versions = {"a": 1, "b": 2, "c": 3, "d": 4}

        # First iteration: initial summarization of older agents (a and b)
        summary1, recent1, fp1 = prepare_context(
            task_results,
            existing_summary="",
            task_result_versions=versions,
            existing_fingerprint="",
        )
        assert summary1 == "Concise summary of older specialist results"
        assert fp1 != ""
        assert mock_llm_instance.invoke.call_count == 1

        # Second iteration: identical older results with same fingerprint
        summary2, recent2, fp2 = prepare_context(
            task_results,
            existing_summary=summary1,
            task_result_versions=versions,
            existing_fingerprint=fp1,
        )
        assert summary2 == summary1
        assert fp2 == fp1
        # Summarizer LLM invoke must NOT be called again
        assert mock_llm_instance.invoke.call_count == 1

    def test_context_window_early_inserted_specialist_update_makes_it_recent(self):
        """Verify that an early-inserted specialist updating with a newer version becomes recent."""
        code = SubagentsPattern.generate_supervisor_code(["a", "b", "c", "d", "e"])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        # 5 specialists exceeding MAX_TOTAL_RESULT_CHARS
        task_results = {
            "a": "initial output from specialist A " * 100,
            "b": "output from specialist B " * 100,
            "c": "output from specialist C " * 100,
            "d": "output from specialist D " * 100,
            "e": "output from specialist E " * 100,
        }
        # Initially, versions are 1 to 5. RECENT_FULL_RESULTS = 2, so d and e are recent, a is older.
        initial_versions = {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}
        _, initial_recent, _ = prepare_context(
            task_results,
            task_result_versions=initial_versions,
        )
        assert "specialist D" in initial_recent
        assert "specialist E" in initial_recent
        assert "specialist A" not in initial_recent

        # Now specialist A runs again and updates with version 6
        task_results["a"] = "updated fresh output from specialist A " * 100
        updated_versions = {"a": 6, "b": 2, "c": 3, "d": 4, "e": 5}
        _, updated_recent, _ = prepare_context(
            task_results,
            task_result_versions=updated_versions,
        )
        # Specialist A is now the most recent and must appear in recent_results
        assert "specialist A" in updated_recent
        assert "updated fresh output" in updated_recent
        assert "specialist E" in updated_recent
        assert "specialist D" not in updated_recent

    def test_context_window_superseded_old_output_not_retained_in_summary(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Verify that when a specialist updates, its old output is evicted and not compounded."""
        invoked_prompts = []

        def fake_invoke(messages):
            prompt_str = " ".join(str(m.content) for m in messages)
            invoked_prompts.append(prompt_str)
            return AIMessage(content="Summary of older specialists")

        mock_llm_instance = MagicMock()
        mock_llm_instance.invoke.side_effect = fake_invoke
        MockChatOpenAI = MagicMock(return_value=mock_llm_instance)
        monkeypatch.setattr("langchain_openai.ChatOpenAI", MockChatOpenAI)

        code = SubagentsPattern.generate_supervisor_code(["a", "b", "c", "d", "e"])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        task_results = {
            "a": "OLD_STALE_OUTPUT_A " * 150,
            "b": "OUTPUT_B_CONTENT_LONG " * 150,
            "c": "OUTPUT_C_CONTENT_LONG " * 150,
            "d": "OUTPUT_D_CONTENT_LONG " * 150,
            "e": "OUTPUT_E_CONTENT_LONG " * 150,
        }
        # Initially, 'a' (v1), 'b' (v2), 'c' (v3) are older; 'd' (v4), 'e' (v5) are recent
        versions = {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}

        # First summarization when A is older
        summary1, _, fp1 = prepare_context(
            task_results,
            existing_summary="",
            task_result_versions=versions,
        )
        assert len(invoked_prompts) >= 1
        assert any("OLD_STALE_OUTPUT_A" in p for p in invoked_prompts)

        # Now specialist A is updated to version 6 with new content
        task_results["a"] = "NEW_FRESH_OUTPUT_A " * 150
        versions["a"] = 6
        invoked_prompts.clear()

        # Older items are now b, c, d. Recent items are e, a.
        summary2, recent2, fp2 = prepare_context(
            task_results,
            existing_summary=summary1,
            task_result_versions=versions,
            existing_fingerprint=fp1,
        )
        # Summarizer was re-invoked because older items changed (now b, c, d)
        assert len(invoked_prompts) >= 1
        # The prompt for older items must NOT contain OLD_STALE_OUTPUT_A or existing_summary
        assert all("OLD_STALE_OUTPUT_A" not in p for p in invoked_prompts)
        assert "NEW_FRESH_OUTPUT_A" in recent2

    def test_context_window_bounded_total_chars(self):
        """Verify that total context (summary + recent) stays bounded under MAX_TOTAL_RESULT_CHARS."""
        code = SubagentsPattern.generate_supervisor_code([f"agent_{i}" for i in range(6)])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]
        max_chars = ns["MAX_TOTAL_RESULT_CHARS"]

        # Generate large results across 6 specialists (6 * 5000 = 30,000 chars)
        task_results = {f"agent_{i}": f"Data {i} " * 800 for i in range(6)}
        versions = {f"agent_{i}": i for i in range(6)}

        summary, recent, _ = prepare_context(
            task_results,
            task_result_versions=versions,
        )
        assert len(summary) + len(recent) <= max_chars

    def test_context_window_bounds_summarizer_prompt(self, monkeypatch):
        """Verify that older results are bounded before summarizer invocation."""
        prompts = []
        mock_llm = MagicMock()

        def capture_invoke(messages):
            prompts.append(messages[-1].content)
            return AIMessage(content="Bounded summary")

        mock_llm.invoke.side_effect = capture_invoke
        monkeypatch.setattr(
            "langchain_openai.ChatOpenAI",
            MagicMock(return_value=mock_llm),
        )

        code = SubagentsPattern.generate_supervisor_code(
            [f"agent_{i}" for i in range(20)]
        )
        namespace: dict = {}
        exec(code, namespace)
        task_results = {
            f"agent_{i}": f"Large result {i} " * 1000 for i in range(20)
        }
        versions = {f"agent_{i}": i for i in range(20)}

        namespace["_prepare_task_results_context"](
            task_results,
            task_result_versions=versions,
        )

        assert len(prompts) >= 1
        assert all(len(p) <= namespace["MAX_TOTAL_RESULT_CHARS"] + 100 for p in prompts)

    def test_context_window_invalidates_and_represents_change_beyond_first_chunk(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Verify that changes beyond the first summary chunk invalidate the summary and remain represented."""
        invoked_prompts = []

        def capture_invoke(messages):
            prompt_content = messages[-1].content
            invoked_prompts.append(prompt_content)
            return AIMessage(
                content=f"Summary chunk representing: {prompt_content[:60]}"
            )

        mock_llm = MagicMock()
        mock_llm.invoke.side_effect = capture_invoke
        monkeypatch.setattr(
            "langchain_openai.ChatOpenAI",
            MagicMock(return_value=mock_llm),
        )

        # 10 specialists, each generating 1500 chars.
        # Target budget is 4000 chars, so 8 older specialists (~12,000 chars) span multiple chunks.
        code = SubagentsPattern.generate_supervisor_code([f"agent_{i}" for i in range(10)])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        task_results = {
            f"agent_{i}": f"Initial output from agent {i} " * 50 for i in range(10)
        }
        # agent_0 through agent_7 are older; agent_8 and agent_9 are recent.
        versions = {f"agent_{i}": i for i in range(10)}

        # Initial summarization
        summary1, recent1, fp1 = prepare_context(
            task_results,
            task_result_versions=versions,
        )
        assert fp1 != ""
        assert len(invoked_prompts) >= 2  # Proves older results span multiple chunks
        # agent_7 is in a late chunk beyond the first chunk boundary
        assert any("agent 7" in p for p in invoked_prompts)

        # Unchanged call must reuse summary and fingerprint
        invoked_prompts.clear()
        summary1_cached, _, fp1_cached = prepare_context(
            task_results,
            existing_summary=summary1,
            task_result_versions=versions,
            existing_fingerprint=fp1,
        )
        assert fp1_cached == fp1
        assert summary1_cached == summary1
        assert len(invoked_prompts) == 0  # Reused without invoking LLM

        # Now, modify agent_7 which is beyond the first summary chunk boundary
        task_results["agent_7"] = "CRITICAL_UPDATED_FINDING_FROM_AGENT_7 " * 50
        versions["agent_7"] = 7
        invoked_prompts.clear()

        summary2, recent2, fp2 = prepare_context(
            task_results,
            existing_summary=summary1,
            task_result_versions=versions,
            existing_fingerprint=fp1,
        )

        # 1. Summary MUST be invalidated because full snapshot is fingerprinted
        assert fp2 != fp1
        # 2. Summarizer MUST be re-invoked
        assert len(invoked_prompts) >= 2
        # 3. The change beyond the first chunk boundary MUST be included in the summarizer input
        assert any("CRITICAL_UPDATED_FINDING_FROM_AGENT_7" in p for p in invoked_prompts)

        # Next, verify displaced specialist from recent slice into older slice:
        # agent_0 runs again with a new version, becoming recent.
        # agent_8 (previously recent) is displaced into older items.
        task_results["agent_0"] = "AGENT_0_FRESH_UPDATE " * 50
        versions["agent_0"] = 20
        invoked_prompts.clear()

        summary3, recent3, fp3 = prepare_context(
            task_results,
            existing_summary=summary2,
            task_result_versions=versions,
            existing_fingerprint=fp2,
        )
        # Fingerprint must be invalidated by the displaced specialist
        assert fp3 != fp2
        assert len(invoked_prompts) >= 2
        # agent_8 was displaced into older items and must be represented in the chunked input
        assert any("agent 8" in p for p in invoked_prompts)
        assert "agent_0" in recent3

    def test_context_window_hierarchical_consolidation_preserves_last_chunk_in_reduction_tree(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Verify that multi-chunk consolidation uses a reduction tree so the last chunk is not truncated."""
        prompts = []

        def capture_invoke(messages):
            prompt_content = messages[-1].content
            prompts.append(prompt_content)
            # Check if this prompt contains the tail specialist marker
            if "UNIQUE_TAIL_SPECIALIST_MARKER_XYZ" in prompt_content:
                # Return ~3,000 chars preserving the marker
                body = "Summary preserving UNIQUE_TAIL_SPECIALIST_MARKER_XYZ: " + ("x" * 2900)
            else:
                body = "Summary of intermediate chunk: " + ("y" * 2920)
            return AIMessage(content=body)

        mock_llm = MagicMock()
        mock_llm.invoke.side_effect = capture_invoke
        monkeypatch.setattr(
            "langchain_openai.ChatOpenAI",
            MagicMock(return_value=mock_llm),
        )

        # 14 specialists: agents 0-11 are older; agents 12-13 are recent.
        # 12 older specialists * 2000 chars = 24,000 chars.
        # With MAX_TOTAL_RESULT_CHARS = 8000, older items span multiple chunks.
        # The tail older specialist (agent_11) is placed in the last chunk.
        code = SubagentsPattern.generate_supervisor_code([f"agent_{i}" for i in range(14)])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        task_results = {
            f"agent_{i}": f"Standard output from agent {i} " * 65 for i in range(11)
        }
        task_results["agent_11"] = "UNIQUE_TAIL_SPECIALIST_MARKER_XYZ " * 60
        task_results["agent_12"] = "Recent output from agent 12"
        task_results["agent_13"] = "Recent output from agent 13"
        versions = {f"agent_{i}": i for i in range(14)}

        summary, recent, fp = prepare_context(
            task_results,
            task_result_versions=versions,
        )

        # 1. First stage produced multiple chunks (at least 3 chunks).
        assert len(prompts) >= 4

        # 2. Every single prompt (both chunking and consolidation) was strictly bounded <= MAX_TOTAL_RESULT_CHARS + 100
        assert all(len(p) <= ns["MAX_TOTAL_RESULT_CHARS"] + 100 for p in prompts)

        # 3. In the later-stage consolidation prompts (prompts invoked after the initial chunk stage),
        # the tail marker from the last chunk MUST appear, proving it was not dropped by prefix truncation.
        initial_chunk_prompts = [p for p in prompts if "Older agent results:\n-" in p]
        consolidation_prompts = [p for p in prompts if "Older agent results:\n-" not in p]
        assert len(initial_chunk_prompts) >= 3
        assert len(consolidation_prompts) >= 1
        assert any("UNIQUE_TAIL_SPECIALIST_MARKER_XYZ" in p for p in consolidation_prompts)

        # 4. Total context size remains bounded
        assert len(summary) + len(recent) <= ns["MAX_TOTAL_RESULT_CHARS"]

    def test_context_window_summarizer_construction_failure_safe_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Verify that summarizer constructor failure falls back safely without raising an error."""
        def failing_init(*args, **kwargs):
            raise RuntimeError("API key missing or provider network error during init")

        monkeypatch.setattr("langchain_openai.ChatOpenAI", failing_init)

        code = SubagentsPattern.generate_supervisor_code(["a", "b", "c", "d"])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        task_results = {
            "a": "Data A " * 400,
            "b": "Data B " * 400,
            "c": "Data C " * 400,
            "d": "Data D " * 400,
        }
        versions = {"a": 1, "b": 2, "c": 3, "d": 4}

        # Should complete without exception and return truncated fallback
        summary, recent, fp = prepare_context(
            task_results,
            task_result_versions=versions,
        )
        assert summary != ""
        assert len(summary) + len(recent) <= ns["MAX_TOTAL_RESULT_CHARS"]

    def test_context_window_summarizer_invoke_failure_safe_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Verify that summarizer invoke failure falls back safely without raising an error."""
        mock_llm_instance = MagicMock()
        mock_llm_instance.invoke.side_effect = RuntimeError("Rate limit or timeout during invoke")
        MockChatOpenAI = MagicMock(return_value=mock_llm_instance)
        monkeypatch.setattr("langchain_openai.ChatOpenAI", MockChatOpenAI)

        code = SubagentsPattern.generate_supervisor_code(["a", "b", "c", "d"])
        ns: dict = {}
        exec(code, ns)
        prepare_context = ns["_prepare_task_results_context"]

        task_results = {
            "a": "Data A " * 400,
            "b": "Data B " * 400,
            "c": "Data C " * 400,
            "d": "Data D " * 400,
        }
        versions = {"a": 1, "b": 2, "c": 3, "d": 4}

        summary, recent, fp = prepare_context(
            task_results,
            task_result_versions=versions,
        )
        assert summary != ""
        assert len(summary) + len(recent) <= ns["MAX_TOTAL_RESULT_CHARS"]


class TestAutoAgentPattern:
    """Tests for AutoAgentPattern code generation."""

    def test_generate_state_code(self):
        code = AutoAgentPattern.generate_state_code()
        assert "class WorkflowState(TypedDict, total=False):" in code
        assert "next_agent: str" in code
        assert "task_results: Annotated[Dict[str, str], merge_dicts]" in code

    def test_generate_coordinator_code(self):
        code = AutoAgentPattern.generate_coordinator_code(
            workers=["planner", "executor", "critic"],
            worker_descriptions={
                "planner": "Plans actions",
                "executor": "Executes actions",
                "critic": "Reviews outcomes",
            },
        )
        assert "def supervisor_node(state: WorkflowState)" in code
        assert '"planner"' in code
        assert '"executor"' in code
        assert '"critic"' in code

    def test_generate_worker_code(self):
        code = AutoAgentPattern.generate_worker_code("planner", "Plans next steps")
        assert "def planner_node(state: WorkflowState)" in code
        assert "Plans next steps" in code

    def test_generate_graph_code(self):
        code = AutoAgentPattern.generate_graph_code(["planner", "executor", "critic"])
        assert 'workflow.add_node("supervisor", supervisor_node)' in code
        assert 'workflow.add_node("planner", planner_node)' in code
        assert 'workflow.add_edge("planner", "supervisor")' in code


class TestHybridPattern:
    """Tests for HybridPattern code generation."""

    def test_generate_state_code_includes_supervisor_context_channels(self):
        """Hybrid state must persist the delegated supervisor's context fields."""
        code = HybridPattern.generate_state_code()

        assert "task_result_versions: Annotated[Dict[str, int], merge_dicts]" in code
        assert "task_results_summary: str" in code
        assert "task_results_summary_fingerprint: str" in code

    def test_generate_graph_code_uses_sanitized_ids_for_direct_and_worker_nodes(self):
        """Hybrid graph wiring should align sanitized node ids with routing targets."""

        code = HybridPattern.generate_graph_code(
            ["fact checker"],
            ["review lead", "research analyst"],
        )

        assert 'workflow.add_node("fact_checker", fact_checker_node)' in code
        assert 'workflow.add_node("review_lead", review_lead_node)' in code
        assert 'workflow.add_node("research_analyst", research_analyst_node)' in code
        assert 'workflow.add_edge("fact_checker", "finish")' in code
        assert 'workflow.add_edge("review_lead", "supervisor")' in code
        assert 'workflow.add_edge("research_analyst", "supervisor")' in code
        assert '"fact checker": "fact_checker"' in code

    def test_generate_graph_code_keeps_finish_node_when_defaults_are_used(self):
        """Hybrid graph defaults should still include the finish node and route."""

        code = HybridPattern.generate_graph_code([], [])

        assert 'workflow.add_node("finish", finish_node)' in code
        assert 'workflow.add_edge("finish", END)' in code
        assert 'workflow.add_node("specialist_1", specialist_1_node)' in code
        assert 'workflow.add_node("worker", worker_node)' in code
        assert 'workflow.add_edge("worker", "supervisor")' in code
        supervisor_code = HybridPattern.generate_supervisor_code([])
        assert '"worker": "worker"' in supervisor_code
        assert "next: List[Literal" in supervisor_code
        assert "next_agents" in supervisor_code
        assert "researcher" not in code
        assert "reviewer" not in code


class TestDeepAgentsPattern:
    """Tests for experimental Deep Agents pattern code generation."""

    def test_generate_state_code(self):
        code = DeepAgentsPattern.generate_state_code(
            additional_fields={"request_id": "Request correlation id"}
        )

        assert "class WorkflowState(TypedDict, total=False):" in code
        assert "deepagents_available: bool" in code
        assert "Dict[str, Any]" in code
        assert "request_id: str  # Request correlation id" in code
        compile(code, "<deepagents-state>", "exec")

    def test_generate_agent_node_code_uses_optional_sdk_and_subagents(self):
        code = DeepAgentsPattern.generate_agent_node_code(
            ["researcher", "fact_checker"],
            tools=["lookup_topic", "summarize_findings"],
            model_config={"model": "gpt-5-mini"},
        )

        assert "from deepagents import create_deep_agent" in code
        assert "_deterministic_deepagents_fallback" in code
        assert "OPENAI_API_KEY" in code
        assert "subagents=subagents" in code
        assert '"lookup_topic"' in code
        assert '"summarize_findings"' in code
        assert "tools=available_tools" in code
        assert '"name": "fact-checker"' in code
        assert '"openai:gpt-5-mini"' in code
        compile(code, "<deepagents-node>", "exec")

    def test_generate_agent_node_code_preserves_prefixed_model_identifiers(self):
        code = DeepAgentsPattern.generate_agent_node_code(
            ["researcher"],
            model_config={"model": "anthropic:claude-sonnet-4-5"},
        )

        assert '"anthropic:claude-sonnet-4-5"' in code
        assert "openai:anthropic:claude-sonnet-4-5" not in code
        compile(code, "<deepagents-node-prefixed>", "exec")

    def test_deepagents_runtime_luna_override_keeps_custom_endpoint_mode(self):
        code = DeepAgentsPattern.generate_agent_node_code(
            ["researcher"], model_config={"model": "gpt-5-mini"}
        )

        assert 'openai_model = configured_model.removeprefix("openai:")' in code
        assert "'gpt-6-luna'" in code and "'gpt-6.2-sol'" in code
        assert 'os.environ.get("OPENAI_API_BASE")' in code
        assert 'os.environ.get("OPENAI_BASE_URL")' in code
        assert "model_kwargs.update(" in code
        assert 'output_version="responses/v1"' in code
        assert 'model_kwargs["temperature"] = 0' in code
        compile(code, "<deepagents-luna-runtime-override>", "exec")

    def test_generate_graph_code_has_terminal_path(self):
        code = DeepAgentsPattern.generate_graph_code()

        assert 'workflow.add_node("deep_agent", deep_agent_node)' in code
        assert 'workflow.add_edge(START, "deep_agent")' in code
        assert 'workflow.add_edge("deep_agent", END)' in code
        compile(code, "<deepagents-graph>", "exec")

    def test_generate_execution_code_stays_offline_runnable(self):
        code = DeepAgentsPattern.generate_execution_code()

        assert "deterministic fallback path" in code
        assert "lnf-deepagents-demo" in code
        compile(code, "<deepagents-execution>", "exec")

    def test_example_live_mode_explains_missing_optional_sdk(self, monkeypatch):
        example_path = (
            Path(__file__).resolve().parents[2]
            / "examples"
            / "deepagents_pattern_example.py"
        )
        spec = importlib.util.spec_from_file_location(
            "deepagents_pattern_example_for_test",
            example_path,
        )
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)

        def raise_missing_deepagents(*args, **kwargs):
            exc = ModuleNotFoundError("No module named 'deepagents'")
            exc.name = "deepagents"
            raise exc

        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        monkeypatch.setattr(module, "build_live_agent", raise_missing_deepagents)

        result = module.run_live("Summarize Deep Agents.", "openai:gpt-5-mini")

        assert result["mode"] == "live-skipped"
        assert "Install the optional 'deepagents' package" in result["final_output"]


class TestCritiqueLoopPattern:
    """Tests for CritiqueLoopPattern code generation."""

    def test_generate_state_code_basic(self):
        """Test basic state code generation."""
        code = CritiqueLoopPattern.generate_state_code()

        assert "class WorkflowState(MessagesState):" in code
        assert "class DraftSnapshot(TypedDict):" in code
        assert "current_draft: str" in code
        assert "critique_feedback: str" in code
        assert "revision_count: int" in code
        assert "quality_score: float" in code
        assert "approved: bool" in code
        assert "criteria: List[str]" in code
        assert "draft_history: Annotated[List[DraftSnapshot], operator.add]" in code

    def test_generate_generation_node_code(self):
        """Test generation node code."""
        code = CritiqueLoopPattern.generate_generation_node_code(
            task_description="Write a blog post"
        )

        assert "def generate_node(state: WorkflowState)" in code
        assert "Write a blog post" in code
        assert "ChatOpenAI" in code
        assert "current_draft" in code

    def test_generate_critique_node_code_structured(self):
        """Test critique node generation with structured output."""
        criteria = ["Accuracy", "Clarity", "Completeness"]
        code = CritiqueLoopPattern.generate_critique_node_code(
            criteria=criteria, use_structured_output=True
        )

        assert "def critique_node(state: WorkflowState)" in code
        assert "class CritiqueAssessment(BaseModel):" in code
        assert "quality_score: float" in code
        assert "approved: bool" in code
        assert "with_structured_output" in code

    def test_generate_critique_node_code_simple(self):
        """Test critique node generation without structured output."""
        code = CritiqueLoopPattern.generate_critique_node_code(
            use_structured_output=False
        )

        assert "def critique_node(state: WorkflowState)" in code
        assert "with_structured_output" not in code

    def test_generate_revise_node_code(self):
        """Test revision node generation."""
        code = CritiqueLoopPattern.generate_revise_node_code()

        assert "def revise_node(state: WorkflowState)" in code
        assert "current_draft" in code
        assert "critique_feedback" in code
        assert "quality_score" in code
        assert '"draft_history": (' in code
        assert '"content": current_draft' in code
        assert '"quality_score": quality_score' in code
        assert "revision_count" in code
        assert "ChatOpenAI" in code

    def test_generate_conditional_edge_code(self):
        """Test conditional edge code generation."""
        code = CritiqueLoopPattern.generate_conditional_edge_code(
            max_revisions=3, min_quality_score=0.8
        )

        assert "def should_continue(state: WorkflowState)" in code
        assert "approved" in code
        assert "revision_count" in code
        assert "quality_score" in code
        assert ">= 3" in code
        assert ">= 0.8" in code

    def test_generate_graph_code(self):
        """Test graph construction code generation."""
        code = CritiqueLoopPattern.generate_graph_code(
            max_revisions=3, min_quality_score=0.8
        )

        assert "def should_continue(state: WorkflowState)" in code
        assert 'draft_history = list(state.get("draft_history", []))' in code
        assert "revision_count >= 3 and draft_history" in code
        assert 'max_revisions_reached": "finalize"' in code
        assert "StateGraph(WorkflowState)" in code
        assert 'workflow.add_node("generate", generate_node)' in code
        assert 'workflow.add_node("critique", critique_node)' in code
        assert 'workflow.add_node("revise", revise_node)' in code
        assert "add_conditional_edges" in code
        assert '"finish"' in code
        assert '"revise"' in code

    def test_generate_complete_example(self):
        """Test complete example generation."""
        criteria = ["Accuracy", "Clarity"]
        code = CritiqueLoopPattern.generate_complete_example(
            task_description="Write technical documentation",
            criteria=criteria,
            max_revisions=3,
        )

        assert "Critique-Revise Loop Pattern Example" in code
        assert "class WorkflowState" in code
        assert "def generate_node" in code
        assert "def critique_node" in code
        assert "def revise_node" in code
        assert "workflow = StateGraph" in code
        assert '"draft_history": []' in code
        assert "if __name__ ==" in code


class TestPatternCodeQuality:
    """Tests for code quality and consistency across patterns."""

    def test_all_patterns_generate_valid_python_syntax(self):
        """Verify that all generated code is syntactically valid Python."""
        # Router pattern
        router_state = RouterPattern.generate_state_code()
        router_node = RouterPattern.generate_router_node_code(["test"])
        router_graph = RouterPattern.generate_graph_code(["test"])

        # Subagents pattern
        subagent_state = SubagentsPattern.generate_state_code()
        supervisor = SubagentsPattern.generate_supervisor_code(["test"])
        subagent_graph = SubagentsPattern.generate_graph_code(["test"])

        # Critique pattern
        critique_state = CritiqueLoopPattern.generate_state_code()
        generate = CritiqueLoopPattern.generate_generation_node_code()
        critique = CritiqueLoopPattern.generate_critique_node_code()

        # All should compile without syntax errors
        for code in [
            router_state,
            router_node,
            router_graph,
            subagent_state,
            supervisor,
            subagent_graph,
            critique_state,
            generate,
            critique,
        ]:
            compile(code, "<string>", "exec")

    def test_all_patterns_include_docstrings(self):
        """Verify that generated code includes docstrings."""
        router_node = RouterPattern.generate_router_node_code(["test"])
        assert '"""' in router_node or "'''" in router_node

        supervisor = SubagentsPattern.generate_supervisor_code(["test"])
        assert '"""' in supervisor or "'''" in supervisor

        generate = CritiqueLoopPattern.generate_generation_node_code()
        assert '"""' in generate or "'''" in generate

    def test_all_patterns_import_required_modules(self):
        """Verify that generated code imports necessary modules."""
        router_node = RouterPattern.generate_router_node_code(["test"])
        assert "from langchain_openai import ChatOpenAI" in router_node

        router_graph = RouterPattern.generate_graph_code(["test"])
        assert "from langgraph.graph import" in router_graph
        assert "StateGraph" in router_graph

    def test_patterns_handle_special_characters_in_names(self):
        """Test that patterns handle names with special characters."""
        # Test with hyphens and spaces
        code = RouterPattern.generate_route_node_code(
            "web-search agent", "Search the web"
        )
        assert "def web_search_agent_node" in code

        code = SubagentsPattern.generate_subagent_code("data-processor", "Process data")
        assert "def data_processor_node" in code

    def test_complete_examples_are_self_contained(self):
        """Verify that complete examples include all necessary code."""
        router_example = RouterPattern.generate_complete_example(["test"])
        assert "class WorkflowState" in router_example
        assert "def router_node" in router_example
        assert "StateGraph" in router_example
        assert "if __name__" in router_example

        subagent_example = SubagentsPattern.generate_complete_example(["test"])
        assert "class WorkflowState" in subagent_example
        assert "def supervisor_node" in subagent_example
        assert "StateGraph" in subagent_example

        critique_example = CritiqueLoopPattern.generate_complete_example()
        assert "class WorkflowState" in critique_example
        assert "def generate_node" in critique_example
        assert "def critique_node" in critique_example
        assert "def revise_node" in critique_example
        assert "StateGraph" in critique_example


class TestRouterPatternEdgeCases:
    """Edge case tests for RouterPattern to ensure robustness."""

    def test_generate_router_with_empty_routes_list(self):
        """Test router generation handles empty routes gracefully."""
        code = RouterPattern.generate_router_node_code([])
        # Should still generate valid code structure
        assert "def router_node(state: WorkflowState, window_size: int = 5)" in code

    def test_generate_router_with_single_route(self):
        """Test router generation with only one route."""
        code = RouterPattern.generate_router_node_code(["search"])
        assert "def router_node(state: WorkflowState, window_size: int = 5)" in code
        assert '"search"' in code

    def test_generate_router_with_special_model_name(self):
        """Test router generation with different model names."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-4")
        code = RouterPattern.generate_router_node_code(["search"], model_config=config)
        assert "ChatOpenAI(" in code
        assert "model='gpt-4'" in code

    def test_generate_route_node_with_complex_purpose(self):
        """Test route node generation with multi-line purpose."""
        purpose = "Search multiple sources\nIncluding databases and APIs\nWith fallback mechanisms"
        code = RouterPattern.generate_route_node_code("search", purpose)
        assert "def search_node(state: WorkflowState)" in code
        assert "Search multiple sources" in code

    def test_generate_graph_with_many_routes(self):
        """Test graph generation scales to many routes."""
        many_routes = [f"route_{i}" for i in range(10)]
        code = RouterPattern.generate_graph_code(many_routes)
        for route in many_routes:
            assert f'"{route}"' in code or route in code
        assert "StateGraph" in code

    def test_generate_router_with_non_conditional_edges(self):
        """Test router graph generation without conditional edges."""
        routes = ["search", "analyze"]
        code = RouterPattern.generate_graph_code(routes, use_conditional_edges=False)
        assert "StateGraph" in code
        # Should not have conditional routing function
        assert "def route_decision" not in code


class TestSubagentsPatternEdgeCases:
    """Edge case tests for SubagentsPattern to ensure robustness."""

    def test_generate_supervisor_with_empty_agents_list(self):
        """Test supervisor generation handles empty agents gracefully."""
        code = SubagentsPattern.generate_supervisor_code([])
        # Should still generate valid code structure
        assert "def supervisor_node(state: WorkflowState)" in code

    def test_generate_supervisor_with_single_agent(self):
        """Test supervisor generation with only one agent."""
        code = SubagentsPattern.generate_supervisor_code(["researcher"])
        assert "def supervisor_node(state: WorkflowState)" in code
        assert '"researcher"' in code
        assert '"FINISH"' in code

    def test_generate_supervisor_without_descriptions(self):
        """Test supervisor generation when descriptions are None."""
        code = SubagentsPattern.generate_supervisor_code(
            ["researcher", "writer"], subagent_descriptions=None
        )
        assert "def supervisor_node(state: WorkflowState)" in code
        # Should use default descriptions
        assert "researcher" in code.lower()

    def test_generate_subagent_without_tools(self):
        """Test subagent generation explicitly without tools."""
        code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research agent", include_tools=False
        )
        assert "def researcher_node(state: WorkflowState)" in code
        # Should not have tool binding code
        assert "bind_tools" not in code
        # Should use regular llm, not llm_with_tools
        assert "llm.invoke(" in code
        assert "llm_with_tools" not in code

    def test_generate_graph_with_custom_max_iterations(self):
        """Test graph generation with different max_iterations."""
        code = SubagentsPattern.generate_graph_code(["agent1"], max_iterations=5)
        assert "StateGraph" in code
        assert "MAX_ITERATIONS = 5" in code

    def test_generate_subagent_with_hyphenated_name(self):
        """Test subagent name normalization for special characters."""
        code = SubagentsPattern.generate_subagent_code(
            "data-processor-agent", "Processes data"
        )
        assert "def data_processor_agent_node" in code

    def test_complete_example_with_custom_descriptions(self):
        """Test complete example with custom agent descriptions."""
        descriptions = {
            "researcher": "Advanced research capabilities",
            "writer": "Expert technical writing",
        }
        code = SubagentsPattern.generate_complete_example(
            ["researcher", "writer"], descriptions
        )
        assert "Advanced research capabilities" in code
        assert "Expert technical writing" in code


class TestCritiqueLoopPatternEdgeCases:
    """Edge case tests for CritiqueLoopPattern to ensure robustness."""

    def test_generate_critique_with_empty_criteria(self):
        """Test critique generation with empty criteria list."""
        code = CritiqueLoopPattern.generate_critique_node_code(criteria=[])
        assert "def critique_node(state: WorkflowState)" in code

    def test_generate_critique_with_many_criteria(self):
        """Test critique generation with extensive criteria."""
        criteria = [f"Criterion {i}" for i in range(15)]
        code = CritiqueLoopPattern.generate_critique_node_code(criteria=criteria)
        assert "def critique_node(state: WorkflowState)" in code
        # Should include some of the criteria
        assert "Criterion" in code

    def test_generate_conditional_edge_with_high_max_revisions(self):
        """Test conditional edge with high max_revisions."""
        code = CritiqueLoopPattern.generate_conditional_edge_code(max_revisions=10)
        assert "def should_continue(state: WorkflowState)" in code
        assert ">= 10" in code

    def test_generate_conditional_edge_with_low_quality_threshold(self):
        """Test conditional edge with low quality threshold."""
        code = CritiqueLoopPattern.generate_conditional_edge_code(min_quality_score=0.5)
        assert "def should_continue(state: WorkflowState)" in code
        assert ">= 0.5" in code

    def test_generate_conditional_edge_with_zero_max_revisions(self):
        """Test conditional edge with zero max_revisions."""
        code = CritiqueLoopPattern.generate_conditional_edge_code(max_revisions=0)
        assert "def should_continue(state: WorkflowState)" in code
        assert ">= 0" in code

    def test_generate_graph_with_custom_parameters(self):
        """Test graph generation with custom max_revisions and quality."""
        code = CritiqueLoopPattern.generate_graph_code(
            max_revisions=5, min_quality_score=0.9
        )
        assert "StateGraph" in code
        assert "def should_continue" in code
        assert ">= 5" in code
        assert ">= 0.9" in code

    def test_complete_example_with_custom_task_and_criteria(self):
        """Test complete example with custom task description and criteria."""
        task = "Generate technical API documentation"
        criteria = ["API accuracy", "Code examples", "Clear descriptions"]
        code = CritiqueLoopPattern.generate_complete_example(
            task_description=task, criteria=criteria, max_revisions=2
        )
        assert task in code
        assert "API accuracy" in code
        assert "Code examples" in code


class TestPatternImportability:
    """Tests to verify patterns are importable for agentic workflows."""

    def test_all_patterns_are_exported(self):
        """Test that all patterns are properly exported from package."""
        from langgraph_system_generator.patterns import (
            CritiqueLoopPattern,
            RouterPattern,
            SubagentsPattern,
        )

        # All should be classes
        assert isinstance(RouterPattern, type)
        assert isinstance(SubagentsPattern, type)
        assert isinstance(CritiqueLoopPattern, type)

    def test_all_patterns_have_required_methods(self):
        """Test that all patterns have expected interface methods."""
        required_methods = [
            "generate_state_code",
            "generate_graph_code",
            "generate_complete_example",
        ]

        for pattern_class in [RouterPattern, SubagentsPattern, CritiqueLoopPattern]:
            for method_name in required_methods:
                assert hasattr(
                    pattern_class, method_name
                ), f"{pattern_class.__name__} missing {method_name}"

    def test_pattern_methods_are_static(self):
        """Test that pattern generator methods are static methods."""
        # Should be callable without instantiation
        code = RouterPattern.generate_state_code()
        assert "class WorkflowState" in code

        code = SubagentsPattern.generate_state_code()
        assert "class WorkflowState" in code

        code = CritiqueLoopPattern.generate_state_code()
        assert "class WorkflowState" in code

    def test_patterns_can_be_used_in_custom_workflows(self):
        """Test that patterns can be composed for custom workflows."""
        # Get state from different patterns
        router_state = RouterPattern.generate_state_code()
        subagent_state = SubagentsPattern.generate_state_code()

        # Both should be valid and independent
        assert "route:" in router_state
        assert "next_agent:" in subagent_state
        assert router_state != subagent_state


class TestPatternErrorHandling:
    """Tests for error handling and validation in pattern generation."""

    def test_router_handles_invalid_route_selection(self):
        """Test router code includes validation for invalid routes."""
        code = RouterPattern.generate_router_node_code(
            ["search", "analyze"], use_structured_output=False
        )
        # Should have validation logic for invalid routes
        assert "valid_routes" in code.lower() or "validate" in code.lower()

    def test_patterns_handle_none_additional_fields(self):
        """Test patterns handle None for optional additional_fields."""
        router_code = RouterPattern.generate_state_code(additional_fields=None)
        assert "class WorkflowState" in router_code

        subagent_code = SubagentsPattern.generate_state_code(additional_fields=None)
        assert "class WorkflowState" in subagent_code

        critique_code = CritiqueLoopPattern.generate_state_code(additional_fields=None)
        assert "class WorkflowState" in critique_code

    def test_generated_code_handles_empty_messages(self):
        """Test generated nodes handle empty message lists."""
        # Router node should handle empty messages
        router_code = RouterPattern.generate_router_node_code(["test"])
        assert "messages[-1]" in router_code or "if messages" in router_code

        # Subagent code should handle empty messages
        subagent_code = SubagentsPattern.generate_subagent_code("test", "Test agent")
        assert 'messages = state.get("messages", [])' in subagent_code


class TestPatternModelConfig:
    """Tests for ModelConfig integration in pattern generators."""

    def test_router_pattern_accepts_model_config_dict(self):
        """Test RouterPattern accepts model config as dict."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = {"model": "gpt-5-mini", "temperature": 0.5}
        code = RouterPattern.generate_router_node_code(["search"], model_config=config)

        assert "def router_node(state: WorkflowState, window_size: int = 5)" in code
        assert "ChatOpenAI(" in code
        # Router always uses temperature=0 for deterministic routing
        assert "temperature=0" in code

    def test_router_pattern_accepts_model_config_object(self):
        """Test RouterPattern accepts ModelConfig object."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.8)
        code = RouterPattern.generate_route_node_code(
            "search", "Search for info", model_config=config
        )

        assert "def search_node(state: WorkflowState)" in code
        assert "ChatOpenAI(" in code
        assert "temperature=0.8" in code

    def test_router_pattern_uses_default_config_when_none(self):
        """Test RouterPattern uses default config when None provided."""
        code = RouterPattern.generate_router_node_code(["search"])

        assert "def router_node(state: WorkflowState, window_size: int = 5)" in code
        assert "ChatOpenAI(" in code
        assert "use_responses_api=True" in code
        assert "reasoning={'effort': 'low'}" in code
        assert "temperature=" not in code

    def test_subagents_pattern_accepts_model_config(self):
        """Test SubagentsPattern accepts model config."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.9)
        code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research specialist", model_config=config
        )

        assert "def researcher_node(state: WorkflowState)" in code
        assert "ChatOpenAI(" in code
        assert "temperature=0.9" in code

    def test_subagents_supervisor_uses_temperature_zero(self):
        """Test supervisor node uses temperature=0 for deterministic decisions."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.9)
        code = SubagentsPattern.generate_supervisor_code(
            ["researcher"], model_config=config
        )

        assert "def supervisor_node(state: WorkflowState)" in code
        assert "ChatOpenAI(" in code
        # Supervisor should use temperature=0 for deterministic routing
        assert "temperature=0" in code

    def test_subagents_pattern_tool_binding_when_enabled(self):
        """Test bind_tools is uncommented when include_tools=True."""
        code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research specialist", include_tools=True
        )

        assert "def researcher_node(state: WorkflowState)" in code
        # Should have uncommented tool binding code
        assert "lookup_context" in code
        assert "bind_tools" in code
        assert "llm_with_tools" in code
        # Should NOT have commented tool examples
        assert "# Example: Bind tools" not in code

    def test_subagents_pattern_no_tools_when_disabled(self):
        """Test bind_tools code is not included when include_tools=False."""
        code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research specialist", include_tools=False
        )

        assert "def researcher_node(state: WorkflowState)" in code
        # Should NOT have tool binding code
        assert "bind_tools" not in code

    def test_critique_loop_accepts_model_config(self):
        """Test CritiqueLoopPattern accepts model config."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.6)
        code = CritiqueLoopPattern.generate_generation_node_code(model_config=config)

        assert "def generate_node(state: WorkflowState)" in code
        assert "ChatOpenAI(" in code
        assert "temperature=0.6" in code

    def test_critique_loop_critique_uses_temperature_zero(self):
        """Test critique node uses temperature=0 for consistent reviews."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.9)
        code = CritiqueLoopPattern.generate_critique_node_code(model_config=config)

        assert "def critique_node(state: WorkflowState)" in code
        assert "ChatOpenAI(" in code
        # Critique should use temperature=0 for consistent evaluation
        assert "temperature=0" in code

    def test_critique_loop_revise_uses_config_temperature(self):
        """Test revise node uses provided temperature."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.7)
        code = CritiqueLoopPattern.generate_revise_node_code(model_config=config)

        assert "def revise_node(state: WorkflowState)" in code
        assert "ChatOpenAI(" in code
        assert "temperature=0.7" in code

    def test_all_patterns_use_luna_api_defaults(self):
        """Test standalone patterns configure Luna without sampling options."""
        # Router pattern
        router_code = RouterPattern.generate_router_node_code(["search"])
        assert "ChatOpenAI(" in router_code

        # Subagents pattern
        supervisor_code = SubagentsPattern.generate_supervisor_code(["researcher"])
        assert "ChatOpenAI(" in supervisor_code

        subagent_code = SubagentsPattern.generate_subagent_code(
            "researcher", "Researcher"
        )
        assert "ChatOpenAI(" in subagent_code

        # Critique loop pattern
        generate_code = CritiqueLoopPattern.generate_generation_node_code()
        assert "ChatOpenAI(" in generate_code

        critique_code = CritiqueLoopPattern.generate_critique_node_code()
        assert "ChatOpenAI(" in critique_code

        revise_code = CritiqueLoopPattern.generate_revise_node_code()
        assert "ChatOpenAI(" in revise_code

        for code in (
            router_code,
            supervisor_code,
            subagent_code,
            generate_code,
            critique_code,
            revise_code,
        ):
            assert "model='gpt-6-luna'" in code
            assert "use_responses_api=True" in code
            assert "output_version='responses/v1'" in code
            assert "temperature=" not in code

    def test_complete_examples_accept_model_config(self):
        """Test complete example generators accept model config."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", temperature=0.5)

        # Router pattern
        router_example = RouterPattern.generate_complete_example(
            ["search"], model_config=config
        )
        assert "ChatOpenAI(" in router_example
        # Router uses temperature=0 for deterministic routing
        assert "temperature=0" in router_example

        # Subagents pattern
        subagents_example = SubagentsPattern.generate_complete_example(
            ["researcher"], model_config=config
        )
        assert "ChatOpenAI(" in subagents_example

        # Critique loop pattern
        critique_example = CritiqueLoopPattern.generate_complete_example(
            model_config=config
        )
        assert "ChatOpenAI(" in critique_example

    def test_patterns_support_api_base_parameter(self):
        """Test patterns include api_base in generated code when provided."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", api_base="https://custom.api.com")

        # Router pattern
        router_code = RouterPattern.generate_route_node_code(
            "search", "Search", model_config=config
        )
        assert "base_url='https://custom.api.com'" in router_code

        # Subagents pattern
        subagent_code = SubagentsPattern.generate_subagent_code(
            "researcher", "Research", model_config=config
        )
        assert "base_url='https://custom.api.com'" in subagent_code

        # Critique loop pattern
        generate_code = CritiqueLoopPattern.generate_generation_node_code(
            model_config=config
        )
        assert "base_url='https://custom.api.com'" in generate_code

    def test_patterns_support_max_tokens_parameter(self):
        """Test patterns include max_tokens in generated code when provided."""
        from langgraph_system_generator.utils.config import ModelConfig

        config = ModelConfig(model="gpt-5-mini", max_tokens=2000)

        # Router pattern
        router_code = RouterPattern.generate_router_node_code(
            ["search"], model_config=config
        )
        assert "max_tokens=2000" in router_code

        # Subagents pattern
        supervisor_code = SubagentsPattern.generate_supervisor_code(
            ["researcher"], model_config=config
        )
        assert "max_tokens=2000" in supervisor_code

        # Critique loop pattern
        revise_code = CritiqueLoopPattern.generate_revise_node_code(model_config=config)
        assert "max_tokens=2000" in revise_code

    def test_router_uses_deterministic_temperature(self):
        """Test router node overrides temperature to 0 for deterministic routing."""
        from langgraph_system_generator.utils.config import ModelConfig

        # Even with high temperature config, router should use 0
        config = ModelConfig(model="gpt-5-mini", temperature=0.9)
        code = RouterPattern.generate_router_node_code(["search"], model_config=config)

        assert "temperature=0" in code
        assert "temperature=0.9" not in code


from langgraph_system_generator.utils.config import ModelConfig


def test_router_pattern_emits_typed_state_and_command_routing():
    state_code = RouterPattern.generate_state_code(
        additional_fields={"user_id": "User identifier"}
    )
    router_code = RouterPattern.generate_router_node_code(["search", "analyze"])
    route_code = RouterPattern.generate_route_node_code(
        "search",
        "Perform grounded retrieval.",
        model_config=ModelConfig(model="gpt-5-mini", temperature=0.4),
    )
    graph_code = RouterPattern.generate_graph_code(
        ["search", "analyze"],
        use_conditional_edges=False,
    )

    assert "TypedDict" in state_code
    assert "add_messages" in state_code
    assert "route_history" in state_code
    assert "user_id: str" in state_code

    assert "from langgraph.types import Command" not in router_code
    assert "RouteDecision" in router_code
    assert "with_structured_output" in router_code
    assert "use_responses_api=True" in router_code
    assert "temperature=" not in router_code

    assert "Perform grounded retrieval." in route_code
    assert "ChatOpenAI(" in route_code
    assert "temperature=0.4" in route_code

    assert "InMemorySaver" in graph_code
    assert "workflow.add_node('router', router_node)" in graph_code
    assert "add_conditional_edges" not in graph_code


def test_subagents_pattern_emits_send_fanout_flow_and_finish_node():
    state_code = SubagentsPattern.generate_state_code(
        additional_fields={"priority": "Task priority"}
    )
    supervisor_code = SubagentsPattern.generate_supervisor_code(
        ["researcher", "writer"],
        {"researcher": "Gather evidence", "writer": "Draft answer"},
        model_config=ModelConfig(model="gpt-5-mini", max_tokens=1200),
    )
    tool_agent_code = SubagentsPattern.generate_subagent_code(
        "researcher",
        "Gather evidence",
        include_tools=True,
    )
    graph_code = SubagentsPattern.generate_graph_code(["researcher", "writer"])

    assert "TypedDict" in state_code
    assert "next_agent: str" in state_code
    assert "dispatch_log" in state_code
    assert "priority: str" in state_code

    assert "SupervisorDecision" in supervisor_code
    assert "next: List[Literal" in supervisor_code
    assert "next_agents" in supervisor_code
    assert "with_structured_output" in supervisor_code
    assert "MAX_ITERATIONS" in supervisor_code
    assert "ChatOpenAI(" in supervisor_code
    assert "max_tokens=1200" in supervisor_code
    assert "temperature=0" in supervisor_code

    assert "llm.bind_tools(tools)" in tool_agent_code
    assert "lookup_context" in tool_agent_code

    assert "finish_node" in graph_code
    assert "from langgraph.types import Send" in graph_code
    assert "def supervisor_router" in graph_code
    assert "return [Send(destination, state)" in graph_code
    assert "InMemorySaver" in graph_code
    assert 'workflow.add_edge("researcher", "supervisor")' in graph_code


def test_router_pattern_emits_general_fallback_route_contract():
    router_code = RouterPattern.generate_router_node_code(["weather"])
    graph_code = RouterPattern.generate_graph_code(["weather"])
    route_code = RouterPattern.generate_complete_example(["weather"])

    assert 'route: Literal["weather", "fallback"]' in router_code
    assert "Use the fallback route for greetings" in router_code
    assert 'workflow.add_node("fallback", fallback_node)' in graph_code
    assert 'return "fallback"' in graph_code
    assert "def fallback_node" in route_code


def test_critique_loop_can_compile_with_interrupt_before_revise():
    code = CritiqueLoopPattern.generate_graph_code(require_human_approval=True)

    assert 'interrupt_before=["revise"]' in code
    assert "checkpointer=checkpointer" in code


def test_subagents_pattern_emits_send_based_map_reduce_router():
    state_code = SubagentsPattern.generate_state_code()
    supervisor_code = SubagentsPattern.generate_supervisor_code(
        ["researcher", "writer"]
    )
    graph_code = SubagentsPattern.generate_graph_code(["researcher", "writer"])

    assert "next_agents: List[str]" in state_code
    assert 'next: List[Literal["researcher", "writer", "FINISH"]]' in supervisor_code
    assert '"next_agents": next_agents' in supervisor_code
    assert "from langgraph.types import Send" in graph_code
    assert "workflow.add_conditional_edges(" in graph_code
    assert "return [Send(destination, state)" in graph_code


def test_critique_loop_pattern_emits_structured_judging_and_finalize_path():
    state_code = CritiqueLoopPattern.generate_state_code(
        additional_fields={"audience": "Target audience"}
    )
    critique_code = CritiqueLoopPattern.generate_critique_node_code(
        criteria=["Accuracy", "Clarity"],
        model_config=ModelConfig(model="gpt-5-mini", max_tokens=800),
    )
    revise_code = CritiqueLoopPattern.generate_revise_node_code(
        model_config=ModelConfig(model="gpt-5-mini", temperature=0.7)
    )
    helper_code = CritiqueLoopPattern.generate_conditional_edge_code(
        max_revisions=2,
        min_quality_score=0.9,
    )
    graph_code = CritiqueLoopPattern.generate_graph_code(
        max_revisions=2,
        min_quality_score=0.9,
    )

    assert "MessagesState" in state_code
    assert "DraftSnapshot" in state_code
    assert "draft_history" in state_code
    assert "revision_history" in state_code
    assert "audience: str" in state_code

    assert "CritiqueAssessment" in critique_code
    assert "with_structured_output" in critique_code
    assert "previous_quality_score" in critique_code
    assert "ChatOpenAI(" in critique_code
    assert "max_tokens=800" in critique_code
    assert "temperature=0" in critique_code

    assert "temperature=0.7" in revise_code
    assert '"draft_history": (' in revise_code

    assert "should_continue" in helper_code
    assert "quality_score >= 0.9" in helper_code
    assert "finalize_node" in graph_code
    assert 'draft_history = list(state.get("draft_history", []))' in graph_code
    assert 'max_revisions_reached": "finalize"' in graph_code
    assert "InMemorySaver" in graph_code


def test_critique_loop_finalize_rolls_back_to_best_historical_draft():
    namespace = {"WorkflowState": dict}
    helper_code = CritiqueLoopPattern.generate_conditional_edge_code(
        max_revisions=2,
        min_quality_score=0.95,
    )
    graph_code = CritiqueLoopPattern.generate_graph_code(
        max_revisions=2,
        min_quality_score=0.95,
    )
    graph_module = ast.parse(graph_code)
    finalize_node_ast = next(
        node
        for node in graph_module.body
        if isinstance(node, ast.FunctionDef) and node.name == "finalize_node"
    )
    finalize_module = ast.Module(body=[finalize_node_ast], type_ignores=[])
    module_code = "\n\n".join(
        [
            helper_code,
            ast.unparse(finalize_module),
        ]
    )

    exec(module_code, namespace)

    should_continue = namespace["should_continue"]
    finalize_node = namespace["finalize_node"]
    state = {
        "current_draft": "Revision 2",
        "quality_score": 0.7,
        "revision_count": 2,
        "approved": False,
        "draft_history": [
            {"content": "Revision 1", "quality_score": 0.9},
        ],
    }

    assert should_continue(state) == "max_revisions_reached"
    assert finalize_node(state)["final_output"] == "Revision 1"


def test_generated_pattern_sections_compile_as_python():
    snippets = [
        RouterPattern.generate_state_code(),
        RouterPattern.generate_router_node_code(["search"]),
        RouterPattern.generate_router_node_code(
            ["search"], use_structured_output=False
        ),
        RouterPattern.generate_graph_code(["search"]),
        RouterPattern.generate_complete_example(["search"]),
        SubagentsPattern.generate_state_code(),
        SubagentsPattern.generate_supervisor_code(["researcher"]),
        SubagentsPattern.generate_supervisor_code(
            ["researcher"], use_structured_output=False
        ),
        SubagentsPattern.generate_graph_code(["researcher"]),
        SubagentsPattern.generate_complete_example(["researcher"]),
        DeepAgentsPattern.generate_state_code(),
        DeepAgentsPattern.generate_agent_node_code(["researcher"]),
        DeepAgentsPattern.generate_graph_code(),
        DeepAgentsPattern.generate_execution_code(),
        CritiqueLoopPattern.generate_state_code(),
        CritiqueLoopPattern.generate_generation_node_code(),
        CritiqueLoopPattern.generate_critique_node_code(),
        CritiqueLoopPattern.generate_critique_node_code(use_structured_output=False),
        CritiqueLoopPattern.generate_revise_node_code(),
        CritiqueLoopPattern.generate_graph_code(),
        CritiqueLoopPattern.generate_complete_example(),
    ]

    for snippet in snippets:
        compile(snippet, "<generated-pattern>", "exec")


def test_generated_pattern_state_normalizes_multiline_field_descriptions():
    snippet = RouterPattern.generate_state_code(
        additional_fields={"user_id": "User identifier\nfrom prompt context"}
    )

    assert "user_id: str  # User identifier from prompt context" in snippet
    compile(snippet, "<generated-pattern>", "exec")


def test_pattern_generators_accept_model_config_dicts_and_api_base():
    config = {
        "model": "gpt-5-mini",
        "temperature": 0.6,
        "api_base": "https://example.invalid/v1",
        "max_tokens": 2000,
    }

    router_code = RouterPattern.generate_route_node_code(
        "search",
        "Search docs",
        model_config=config,
    )
    subagent_code = SubagentsPattern.generate_subagent_code(
        "researcher",
        "Research specialist",
        model_config=config,
    )
    critique_code = CritiqueLoopPattern.generate_generation_node_code(
        model_config=config,
    )

    assert "base_url='https://example.invalid/v1'" in router_code
    assert "max_tokens=2000" in router_code

    assert "base_url='https://example.invalid/v1'" in subagent_code
    assert "temperature=0.6" in subagent_code

    assert "base_url='https://example.invalid/v1'" in critique_code
    assert "max_tokens=2000" in critique_code
