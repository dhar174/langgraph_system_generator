"""Tests for generator NotebookComposer."""

from __future__ import annotations

import asyncio
import ast
import re
import sys
import types

import pytest

from langgraph_system_generator.generator.agents import (
    notebook_composer as composer_module,
)
import langgraph_system_generator.generator.notebook_composer_registry as registry_module
from langgraph_system_generator.generator.notebook_composer_registry import (
    NotebookComposerArchitectureRegistration,
    get_notebook_composer_registry,
)
from langgraph_system_generator.generator.state import (
    CellSpec,
    NotebookCompositionFeedback,
    NotebookDependencyPlan,
    NotebookPlan,
    ToolPlanningFeedback,
)
from langgraph_system_generator.notebook.composer import (
    NotebookComposer as NotebookFileComposer,
)
from langgraph_system_generator.qa.validators import NotebookValidator
from langgraph_system_generator.utils.config import ModelConfig


class DummyLLM:
    """Simple LLM stub to avoid API initialization."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def invoke(self, *args, **kwargs):
        """Minimal invoke stub returning an object with a `content` attribute."""

        class Response:
            def __init__(self, content: str) -> None:
                self.content = content

        content = args[0] if args and isinstance(args[0], str) else ""
        return Response(content)

    async def ainvoke(self, *args, **kwargs):
        """Async invoke stub matching the synchronous empty-response behavior."""

        return self.invoke(*args, **kwargs)


class TrackingLLM(DummyLLM):
    """Async LLM stub that records concurrency and returns meaningful code."""

    _class_delay_map: dict[str, float] = {}
    default_delay: float = 0.01
    _class_active_calls: int = 0
    _class_max_active_calls: int = 0
    _class_completed_items: list[str] = []

    @classmethod
    def reset(cls, *, delay_map: dict[str, float] | None = None) -> None:
        cls._class_delay_map = dict(delay_map or {})
        cls._class_active_calls = 0
        cls._class_max_active_calls = 0
        cls._class_completed_items = []

    async def ainvoke(self, messages, *args, **kwargs):
        user_content = getattr(messages[-1], "content", "")
        tool_match = re.search(r"Tool Name:\s*(.+)", user_content)
        node_match = re.search(r"Node Name:\s*(.+)", user_content)
        label = ""
        if tool_match:
            label = tool_match.group(1).strip()
            safe_identifier = composer_module.NotebookComposer._safe_identifier(
                label, "tool"
            )
            content = (
                f"def {safe_identifier}(query: str) -> str:\n" f"    return {label!r}"
            )
        elif node_match:
            label = node_match.group(1).strip()
            safe_identifier = composer_module.NotebookComposer._safe_node_identifier(
                label, "node"
            )
            content = (
                f"def {safe_identifier}_node(state: WorkflowState) -> WorkflowState:\n"
                "    updates = dict(state)\n"
                f"    updates['last_node'] = {label!r}\n"
                "    return updates"
            )
        else:
            content = ""

        type(self)._class_active_calls += 1
        type(self)._class_max_active_calls = max(
            type(self)._class_max_active_calls,
            type(self)._class_active_calls,
        )
        await asyncio.sleep(
            type(self)._class_delay_map.get(label, type(self).default_delay)
        )
        type(self)._class_completed_items.append(label)
        type(self)._class_active_calls -= 1
        return self.invoke(content)


class DelayedEmptyLLM(DummyLLM):
    """Async LLM stub that delays and forces fallback behavior."""

    _class_delay_map: dict[str, float] = {}
    default_delay: float = 0.01
    _class_active_calls: int = 0
    _class_max_active_calls: int = 0

    @classmethod
    def reset(cls, *, delay_map: dict[str, float] | None = None) -> None:
        cls._class_delay_map = dict(delay_map or {})
        cls._class_active_calls = 0
        cls._class_max_active_calls = 0

    async def ainvoke(self, messages, *args, **kwargs):
        user_content = getattr(messages[-1], "content", "")
        tool_match = re.search(r"Tool Name:\s*(.+)", user_content)
        node_match = re.search(r"Node Name:\s*(.+)", user_content)
        label = ""
        if tool_match:
            label = tool_match.group(1).strip()
        elif node_match:
            label = node_match.group(1).strip()

        type(self)._class_active_calls += 1
        type(self)._class_max_active_calls = max(
            type(self)._class_max_active_calls,
            type(self)._class_active_calls,
        )
        await asyncio.sleep(
            type(self)._class_delay_map.get(label, type(self).default_delay)
        )
        type(self)._class_active_calls -= 1
        return self.invoke("")


class InvalidPythonLLM(DummyLLM):
    """LLM stub that returns meaningful-looking but invalid Python code."""

    async def ainvoke(self, messages, *args, **kwargs):
        user_content = getattr(messages[-1], "content", "")
        if "Tool Name:" in user_content:
            return self.invoke(
                "def schema_validator(value):\n"
                "    modern_markers = ['internet']\n"
                "    18th_century_markers = ['thee']\n"
                "    return value"
            )
        return self.invoke(
            "def historical_check_node(state: WorkflowState) -> WorkflowState:\n"
            "    18th_century_markers = ['thee']\n"
            "    return {'messages': state.get('messages', [])}"
        )


@pytest.mark.parametrize(
    ("model", "runtime_model", "runtime_effort", "expected_reasoning"),
    [
        ("gpt-6.3-astra", None, None, None),
        ("gpt-6-luna", None, None, {"effort": "low"}),
        ("gpt-6.3-astra", "gpt-6.1-terra", "none", {"effort": "none"}),
    ],
)
def test_generation_controls_do_not_leak_into_notebook_runtime(
    monkeypatch, model, runtime_model, runtime_effort, expected_reasoning
):
    import langchain_openai

    captured = []
    monkeypatch.setattr(composer_module, "build_chat_llm", lambda **kwargs: captured.append(kwargs["model_config"]) or DummyLLM())
    config = ModelConfig(model=model, reasoning_effort="high", max_tokens=120000)
    composer = composer_module.NotebookComposer(model_config=config)
    assert captured[0].reasoning_effort == "high" and captured[0].max_tokens == 120000
    cells = composer._create_config_cells(
        NotebookDependencyPlan(), NotebookCompositionFeedback(resolved_max_iterations=5)
    )
    code = next(cell.content for cell in cells if cell.cell_type == "code")
    assert "MAX_TOKENS = None" in code
    received = {}

    class RuntimeLLM:
        def __init__(self, **kwargs):
            received.update(kwargs)

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", RuntimeLLM)
    for name, value in {
        "LNF_NOTEBOOK_MODEL": runtime_model,
        "LNF_NOTEBOOK_REASONING_EFFORT": runtime_effort,
    }.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    namespace = {}
    exec(compile(code, "<generated-config>", "exec"), namespace)
    namespace["make_llm"]()
    assert received["model"] == (runtime_model or model)
    assert received["use_responses_api"] is True
    assert received.get("reasoning") == expected_reasoning
    assert "temperature" not in received and "max_tokens" not in received
    received.clear()
    namespace["make_llm"](model="gpt-4o-mini", temperature=0)
    assert received["model"] == "gpt-4o-mini" and received["temperature"] == 0
    assert "reasoning" not in received and "use_responses_api" not in received


def test_notebook_composer_registry_includes_builtin_architectures():
    registry = get_notebook_composer_registry().clone()

    for architecture_type in [
        "router",
        "subagents",
        "hybrid",
        "autoagent",
        "critique_loop",
        "deepagents",
    ]:
        registration = registry.get(architecture_type)
        assert registration.section_overrides["nodes"].endswith("_nodes")
        assert registration.section_overrides["graph"].endswith("_graph")


def test_notebook_composer_registry_preserves_explicit_section_subset():
    registry = get_notebook_composer_registry().clone()
    registry.register(
        NotebookComposerArchitectureRegistration(
            architecture_id="focused",
            section_order=["intro", "state"],
        )
    )

    registration = registry.get("focused")
    assert registration.section_order == ["intro", "state"]


def test_state_cells_filter_pattern_base_state_fields(
    monkeypatch: pytest.MonkeyPatch,
):
    """Graph-spec state metadata should not duplicate pattern base fields."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    cells = composer._create_state_cells(
        {
            "architecture_type": "router",
            "state_schema": {
                "messages": "Conversation state",
                "route": "Selected route",
                "results": "Specialist outputs",
                "final_output": "Final answer",
                "catalog_id": "Museum catalog identifier",
            },
        }
    )
    state_code = next(cell.content for cell in cells if cell.cell_type == "code")

    assert state_code.count("    messages:") == 1
    assert state_code.count("    route:") == 1
    assert state_code.count("    results:") == 1
    assert state_code.count("    final_output:") == 1
    assert "catalog_id: str  # Museum catalog identifier" in state_code


@pytest.mark.asyncio
async def test_chatbot_notebook_emits_interactive_chat_contract(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="18th Century Commoner Chatbot",
            sections=["Setup", "Workflow", "Interactive Chat"],
            patterns_used=["hybrid", "chatbot"],
            architecture_type="hybrid",
        ),
        workflow_design={
            "architecture_type": "hybrid",
            "state_schema": {
                "messages": "Conversation messages",
                "selected_gender": "Selected male or female character gender",
                "character_sex": "Selected character sex alias",
                "gender_pending": "Whether the character selection is pending",
                "turn_count": "Number of chat turns",
                "memory_summary": "Short memory summary",
                "conversation_memory": "Thread-scoped chat memory",
                "persona": "Selected persona alias",
                "persona_choice": "Selected persona choice",
                "selected_persona": "Selected persona alias from live graph design",
                "thread_memory": "Thread memory alias from live graph design",
                "retrieved_memories": "Conversation memories retrieved",
                "persona_profile": "Selected character profile",
                "character_profile": "Selected character profile alias",
                "historical_verification": "Structured historical check payload",
                "draft_response": "Draft chatbot response",
                "safety_passed": "Whether safety and realism checks passed",
                "needs_revision": "Whether the response must be revised",
                "revision_count": "Number of revision attempts",
                "revision_history": "Revision history",
                "final_response": "Final chatbot response",
            },
            "nodes": [
                {"name": "router", "purpose": "Route chat turns"},
                {"name": "persona", "purpose": "Play an 18th century character"},
                {
                    "name": "historical_verifier",
                    "purpose": "Verify future knowledge and realism",
                },
                {"name": "reviser", "purpose": "Revise unsafe anachronisms"},
            ],
        },
        tools=[],
        architecture={"architecture_type": "hybrid", "justification": "Chat test."},
    )

    config_code = next(
        cell.content
        for cell in composition.cells
        if cell.section == "config" and cell.cell_type == "code"
    )
    assert "CHARACTER_GENDER = None" in config_code
    assert "ANACHRONISM_TERMS = (" in config_code
    assert 'THREAD_ID = "lnf-demo-thread"' in config_code
    assert "SHOW_UPDATES = False" in config_code
    assert "RUN_INTERACTIVE_LOOP = False" in config_code

    state_code = next(
        cell.content
        for cell in composition.cells
        if cell.section == "state" and cell.cell_type == "code"
    )
    assert "selected_gender: str" in state_code
    assert "character_sex: str" in state_code
    assert "gender_pending: bool" in state_code
    assert "turn_count: int" in state_code
    assert "memory_summary: str" in state_code
    assert "conversation_memory: str" in state_code
    assert "persona: str" in state_code
    assert "persona_choice: str" in state_code
    assert "selected_persona: str" in state_code
    assert "thread_memory: str" in state_code
    assert "retrieved_memories: Annotated[List[str], operator.add]" in state_code
    assert "persona_profile: Dict[str, object]" in state_code
    assert "character_profile: Dict[str, object]" in state_code
    assert "historical_verification: Dict[str, object]" in state_code
    assert "draft_response: str" in state_code
    assert "safety_passed: bool" in state_code
    assert "needs_revision: bool" in state_code
    assert "revision_count: int" in state_code
    assert "revision_history: Annotated[List[str], operator.add]" in state_code

    node_code = "\n\n".join(
        cell.content
        for cell in composition.cells
        if cell.section == "nodes" and cell.cell_type == "code"
    )
    assert 'updates["draft_response"]' in node_code
    assert 'updates["persona_profile"]' in node_code
    assert 'updates["persona"]' in node_code
    assert 'updates["persona_choice"]' in node_code
    assert 'updates["selected_persona"]' in node_code
    assert 'updates["memory_summary"]' in node_code
    assert 'updates["conversation_memory"]' in node_code
    assert 'updates["thread_memory"]' in node_code
    assert 'updates["safety_passed"]' in node_code
    assert 'updates["revision_count"]' in node_code
    assert 'updates["revision_instructions"]' in node_code

    execution_code = next(
        cell.content
        for cell in composition.cells
        if cell.section == "execution" and cell.cell_type == "code"
    )
    assert "def chat_once(" in execution_code
    assert "def run_chat_loop(" in execution_code
    assert "input(" in execution_code
    assert "quit" in execution_code and "exit" in execution_code
    assert 'stream_mode = "updates" if show_updates else "values"' in execution_code
    assert "graph.get_state(config).values" in execution_code
    assert "def select_character_gender" in execution_code
    assert "WORKFLOW_STATE_FIELDS" in execution_code
    assert 'payload["character_sex"] = character_gender' in execution_code
    assert (
        'payload["persona_choice"] = f"{character_gender}_commoner"' in execution_code
    )
    assert 'payload["persona"] = f"{character_gender}_commoner"' in execution_code
    assert 'payload["character_profile"] = persona_profile' in execution_code
    assert "def run_demo_turns(" in execution_code
    assert "if RUN_INTERACTIVE_LOOP:" in execution_code
    assert "elif RUN_DEMO_TURNS:" in execution_code
    assert "\nrun_chat_loop()" not in execution_code
    assert "current_state = step" not in execution_code
    assert "graph.invoke(initial_state" not in execution_code
    ast.parse(execution_code)


def test_one_shot_execution_retains_streamed_state_without_a_checkpointer(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    cells = composer._create_execution_cells(
        {
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [{"name": "router", "purpose": "Route requests"}],
        }
    )
    execution_code = next(cell.content for cell in cells if cell.cell_type == "code")

    assert 'stream_mode="values"' in execution_code
    assert "graph.get_state" not in execution_code
    assert "for final_state in graph.stream(" in execution_code
    assert "graph.invoke(initial_state" not in execution_code
    ast.parse(execution_code)


@pytest.mark.asyncio
async def test_notebook_composer_registry_plugins_can_inject_pre_section_cells(
    monkeypatch: pytest.MonkeyPatch,
):
    module_name = "tests.fake_notebook_composer_plugin"
    plugin_module = types.ModuleType(module_name)

    def register_notebook_composer_builders(registry):
        def plugin_intro_banner(_composer, _context):
            return [
                CellSpec(
                    cell_type="markdown",
                    content="> Plugin intro banner",
                    section="intro",
                )
            ]

        registry.register_builder("plugin_intro_banner", plugin_intro_banner)
        base = registry.get("router")
        registry.register(
            NotebookComposerArchitectureRegistration(
                architecture_id="router",
                section_order=base.section_order,
                section_overrides=dict(base.section_overrides),
                pre_section_hooks={
                    "intro": ["plugin_intro_banner"],
                    **base.pre_section_hooks,
                },
                post_section_hooks=base.post_section_hooks,
            )
        )

    plugin_module.register_notebook_composer_builders = (
        register_notebook_composer_builders
    )
    monkeypatch.setitem(sys.modules, module_name, plugin_module)
    monkeypatch.setattr(
        registry_module.settings,
        "notebook_composer_plugin_modules",
        [module_name],
    )
    registry_module.get_notebook_composer_registry.cache_clear()
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)

    composer = composer_module.NotebookComposer()
    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Plugin Notebook",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[],
        architecture={"architecture_type": "router", "justification": "Plugin test."},
    )

    intro_cells = [
        cell.content for cell in composition.cells if cell.section == "intro"
    ]
    assert any("Plugin intro banner" in cell for cell in intro_cells)
    registry_module.get_notebook_composer_registry.cache_clear()


@pytest.mark.asyncio
async def test_compose_notebook_emits_tool_planning_warning_cells(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Tool Planning Notes",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[],
        architecture={"architecture_type": "router", "justification": "Warning test."},
        tool_planning_feedback=ToolPlanningFeedback(
            fallback_used=True,
            fallback_reason="Tool planning used heuristic fallback inference.",
            validation_errors=["Unsupported tool suggestion 'swarm_tool'."],
            unresolved_tools=["swarm_tool"],
            environment_notes=["Blocked tool 'web_search' for an offline runtime."],
            dependency_conflicts=[
                "Kept 'pypdf' instead of 'pdfminer.six' for PDF parsing."
            ],
            available_tool_ids=["web_search"],
            warnings=["Tool planning used heuristic fallback inference."],
        ),
    )

    tool_markdown = [
        cell.content
        for cell in composition.cells
        if cell.section == "tools" and cell.cell_type == "markdown"
    ]
    assert any("Tool Planning Notes" in cell for cell in tool_markdown)
    assert any("swarm_tool" in cell for cell in tool_markdown)
    assert any("Environment notes" in cell for cell in tool_markdown)
    assert any("Dependency conflicts" in cell for cell in tool_markdown)


@pytest.mark.asyncio
async def test_compose_notebook_dependency_plan_uses_tool_packages_and_env_vars(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Dependency Plan",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[
            {
                "tool_id": "http_client",
                "name": "HTTP Client",
                "category": "api",
                "purpose": "Fetch API data",
                "configuration": {},
                "packages": ["requests", "pydantic"],
                "provider_env_vars": ["SERVICE_API_KEY"],
                "status": "ready",
                "warnings": [],
            }
        ],
        architecture={
            "architecture_type": "router",
            "justification": "Dependency test.",
        },
    )

    assert "requests" in composition.dependency_plan.packages
    assert "pydantic" in composition.dependency_plan.packages
    assert "SERVICE_API_KEY" in composition.dependency_plan.provider_env_vars


@pytest.mark.asyncio
async def test_compose_notebook_emits_deepagents_sections_and_dependency(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer(
        model_config=ModelConfig(model="gpt-5.2")
    )

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Deep Agents Notebook",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["deepagents"],
            architecture_type="deepagents",
        ),
        workflow_design={
            "architecture_type": "deepagents",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "deep_agent", "purpose": "Plan and delegate work"},
                {"name": "researcher", "purpose": "Research detailed context"},
            ],
            "graph_exports": {
                "mermaid": "flowchart TD\n    deep_agent[Deep Agent]",
                "schema": {
                    "entry_point": "deep_agent",
                    "terminal_nodes": ["deep_agent"],
                },
            },
        },
        tools=[
            {
                "tool_id": "web_search",
                "name": "Lookup Topic",
                "status": "ready",
                "packages": [],
                "provider_env_vars": [],
            },
            {
                "tool_id": "unsupported_demo",
                "name": "Unsupported Tool",
                "status": "unsupported",
                "packages": ["unsupported-package"],
                "provider_env_vars": [],
            },
        ],
        architecture={
            "architecture_type": "deepagents",
            "justification": "Explicit opt-in Deep Agents request.",
        },
    )

    code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )
    markdown = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "markdown"
    )

    assert "deepagents" not in composition.dependency_plan.packages
    assert "create_deep_agent" in code
    assert "_deterministic_deepagents_fallback" in code
    assert '"Lookup_Topic"' in code
    assert "Unsupported_Tool" not in code
    assert "tools=available_tools" in code
    assert 'workflow.add_node("deep_agent", deep_agent_node)' in code
    assert "model = make_llm()" in code
    assert "DEEP_AGENTS_MODEL" not in code
    assert "Deep Agents Harness" in markdown
    assert "experimental" in markdown.lower()
    assert any(
        "python -m pip install deepagents" in note
        for note in composition.dependency_plan.runtime_notes
    )


@pytest.mark.asyncio
async def test_compose_notebook_sanitizes_provider_env_vars_for_config_code(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Sanitized Dependency Plan",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[
            {
                "tool_id": "http_client",
                "name": "HTTP Client",
                "category": "api",
                "purpose": "Fetch API data",
                "configuration": {
                    "provider_env_vars": ["openai-api-key", "Service API Key", "for"],
                },
                "packages": ["requests"],
                "provider_env_vars": ["123 service key"],
                "status": "ready",
                "warnings": [],
            }
        ],
        architecture={
            "architecture_type": "router",
            "justification": "Dependency sanitization test.",
        },
    )

    assert "OPENAI_API_KEY" in composition.dependency_plan.provider_env_vars
    assert "SERVICE_API_KEY" in composition.dependency_plan.provider_env_vars
    assert "ENV_123_SERVICE_KEY" in composition.dependency_plan.provider_env_vars
    assert "ENV_FOR" in composition.dependency_plan.provider_env_vars
    assert any(
        "Normalized provider env var 'openai-api-key' to 'OPENAI_API_KEY'" in note
        for note in composition.dependency_plan.runtime_notes
    )
    assert any(
        "Normalized provider env var '123 service key' to 'ENV_123_SERVICE_KEY'" in note
        for note in composition.dependency_plan.runtime_notes
    )
    assert any(
        "Normalized provider env var 'for' to 'ENV_FOR'" in note
        for note in composition.dependency_plan.runtime_notes
    )

    config_cells = [
        cell.content
        for cell in composition.cells
        if cell.section == "config"
        and cell.cell_type == "code"
        and "MODEL =" in cell.content
    ]
    assert config_cells
    assert 'OPENAI_API_KEY = _load_env_var("OPENAI_API_KEY")' in config_cells[0]
    assert "from google.colab import userdata" in config_cells[0]
    assert "from getpass import getpass" in config_cells[0]
    assert "os.environ[name] = value" in config_cells[0]
    assert "def make_llm(" in config_cells[0]
    assert (
        'ENV_123_SERVICE_KEY = _load_env_var("ENV_123_SERVICE_KEY")' in config_cells[0]
    )
    ast.parse(config_cells[0])


@pytest.mark.asyncio
async def test_custom_registry_can_override_graph_section_builder(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    registry = get_notebook_composer_registry().clone()

    def custom_graph_section(_composer, _context):
        return [
            CellSpec(
                cell_type="markdown",
                content="## Custom Graph",
                section="graph",
            ),
            CellSpec(
                cell_type="code",
                content="graph = 'custom_graph'",
                section="graph",
            ),
        ]

    registry.register_builder("custom_graph", custom_graph_section)
    router_base = registry.get("router")
    registry.register(
        NotebookComposerArchitectureRegistration(
            architecture_id="router",
            section_order=router_base.section_order,
            section_overrides={
                **router_base.section_overrides,
                "graph": "custom_graph",
            },
            pre_section_hooks=router_base.pre_section_hooks,
            post_section_hooks=router_base.post_section_hooks,
        )
    )
    composer = composer_module.NotebookComposer(registry=registry)

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Override Graph",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[],
        architecture={"architecture_type": "router", "justification": "Override test."},
    )

    graph_cells = [
        cell.content for cell in composition.cells if cell.section == "graph"
    ]
    assert "## Custom Graph" in graph_cells[0]
    assert "graph = 'custom_graph'" in graph_cells[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "architecture_type, state_marker, expected_execution_markers",
    [
        (
            "router",
            "route: str",
            ['"route": ""', '"results": {}', '"final_output": ""'],
        ),
        (
            "subagents",
            "next_agent: str",
            [
                '"next_agent": "supervisor"',
                '"instructions": ""',
                '"task_results": {}',
                '"task_result_versions": {}',
                '"task_results_summary": ""',
                '"task_results_summary_fingerprint": ""',
            ],
        ),
        (
            "critique_loop",
            "revision_count: int",
            ['"revision_count": 0', '"quality_score": 0.0', '"approved": False'],
        ),
        (
            "hybrid",
            "next_agent: str",
            [
                '"route": ""',
                '"next_agent": "supervisor"',
                '"task_results": {}',
            ],
        ),
    ],
)
async def test_compose_notebook_sections_and_packages(
    monkeypatch: pytest.MonkeyPatch,
    architecture_type: str,
    state_marker: str,
    expected_execution_markers: list[str],
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)

    composer = composer_module.NotebookComposer()

    plan = NotebookPlan(
        title="Test Workflow Notebook",
        sections=["Installation", "Workflow", "Execution"],
        patterns_used=[architecture_type],
        architecture_type=architecture_type,
    )

    if architecture_type == "router":
        nodes = [
            {"name": "router", "purpose": "Route requests"},
            {"name": "search", "purpose": "Search documents"},
        ]
    elif architecture_type == "subagents":
        nodes = [
            {"name": "supervisor", "purpose": "Coordinate agents"},
            {"name": "researcher", "purpose": "Research documents"},
        ]
    elif architecture_type == "hybrid":
        nodes = [
            {"name": "router", "purpose": "Route requests"},
            {"name": "specialist_1", "purpose": "Handle direct specialist work"},
            {"name": "supervisor", "purpose": "Coordinate worker team"},
            {"name": "researcher", "purpose": "Research documents"},
            {"name": "reviewer", "purpose": "Review worker output"},
        ]
    else:
        nodes = [
            {"name": "generate", "purpose": "Generate an initial draft"},
            {"name": "critique", "purpose": "Critique the current draft"},
            {"name": "revise", "purpose": "Revise the draft using feedback"},
        ]

    workflow_design = {
        "architecture_type": architecture_type,
        "state_schema": {"user_input": "User question"},
        "nodes": nodes,
    }

    tools = [
        {
            "name": "File Reader",
            "purpose": "Read documents",
            "category": "file",
        }
    ]

    architecture = {
        "architecture_type": architecture_type,
        "justification": "Matches the workflow requirements.",
    }

    composition = await composer.compose_notebook(
        notebook_plan=plan,
        workflow_design=workflow_design,
        tools=tools,
        architecture=architecture,
    )
    cells = composition.cells

    intro_cells = [cell for cell in cells if cell.section == "intro"]
    assert len(intro_cells) >= 2

    title_cell = intro_cells[0]
    assert title_cell.cell_type == "markdown"
    assert plan.title in title_cell.content
    assert plan.architecture_type in title_cell.content

    overview_cell = intro_cells[1]
    assert overview_cell.cell_type == "markdown"
    for section in plan.sections:
        assert section in overview_cell.content

    install_cells = [
        cell
        for cell in cells
        if cell.section == "setup"
        and cell.cell_type == "code"
        and "missing_packages" in cell.content
    ]
    assert install_cells
    assert "pypdf" in install_cells[0].content
    assert "subprocess.check_call" in install_cells[0].content

    config_cells = [
        cell
        for cell in cells
        if cell.section == "config"
        and cell.cell_type == "code"
        and "MODEL =" in cell.content
    ]
    assert config_cells
    assert 'OPENAI_API_KEY = _load_env_var("OPENAI_API_KEY")' in config_cells[0].content
    assert "from google.colab import userdata" in config_cells[0].content
    assert "from getpass import getpass" in config_cells[0].content
    assert "def make_llm(" in config_cells[0].content
    assert "ANTHROPIC_API_KEY" not in config_cells[0].content
    assert "MAX_ITERATIONS = 10" in config_cells[0].content

    state_cells = [
        cell for cell in cells if cell.section == "state" and cell.cell_type == "code"
    ]
    assert state_cells
    assert state_marker in state_cells[0].content

    tool_cells = [
        cell for cell in cells if cell.section == "tools" and cell.cell_type == "code"
    ]
    assert tool_cells
    assert tool_cells[0].content.startswith(
        "# WARNING: Deterministic fallback generated"
    )
    assert "def File_Reader" in tool_cells[0].content
    assert "Path(" in tool_cells[0].content
    assert "pass" not in tool_cells[0].content
    assert "TODO" not in tool_cells[0].content

    graph_cells = [
        cell for cell in cells if cell.section == "graph" and cell.cell_type == "code"
    ]
    assert graph_cells
    assert "StateGraph" in graph_cells[0].content
    assert "add_node" in graph_cells[0].content
    assert "compile" in graph_cells[0].content

    execution_cells = [
        cell
        for cell in cells
        if cell.section == "execution" and cell.cell_type == "code"
    ]
    assert execution_cells
    execution_cell = execution_cells[0]
    assert "stream" in execution_cell.content or "invoke" in execution_cell.content
    for marker in expected_execution_markers:
        assert marker in execution_cell.content

    if architecture_type == "hybrid":
        assert "route: str" in state_cells[0].content
        assert 'workflow.add_node("router", router_node)' in graph_cells[0].content
        assert (
            'workflow.add_node("supervisor", supervisor_node)' in graph_cells[0].content
        )
        assert 'workflow.add_edge("specialist_1", "finish")' in graph_cells[0].content
        node_source = "\n\n".join(
            cell.content for cell in cells if cell.section == "nodes"
        )
        assert "def router_node" in node_source
        assert "def supervisor_node" in node_source
        assert "def reviewer_node" in node_source

    assert composition.feedback.fallback_used is True
    assert composition.feedback.resolved_model
    assert composition.feedback.fallback_events[0].kind == "tool"
    assert composition.feedback.fallback_events[0].item_name == "File Reader"
    assert composition.feedback.sections_built == [
        "intro",
        "install",
        "config",
        "state",
        "tools",
        "nodes",
        "graph",
        "execution",
    ]
    assert "langgraph" in composition.dependency_plan.packages
    assert "langchain-openai>=1.7.2,<2.0.0" in composition.dependency_plan.packages
    assert (
        '"langchain-openai>=1.7.2,<2.0.0"'
        in composition.dependency_plan.install_commands[0]
    )
    assert "deepagents" not in composition.dependency_plan.packages
    assert "OPENAI_API_KEY" in composition.dependency_plan.provider_env_vars

    sections = {cell.section for cell in cells}
    assert {
        "intro",
        "setup",
        "config",
        "state",
        "tools",
        "graph",
        "execution",
    }.issubset(sections)

    section_order = [cell.section for cell in cells if cell.section]
    expected_order = [
        "intro",
        "setup",
        "config",
        "state",
        "tools",
        "nodes",
        "graph",
        "execution",
    ]
    unique_sections: list[str] = []
    for section in section_order:
        if section not in unique_sections:
            unique_sections.append(section)

    expected_positions = {s: i for i, s in enumerate(expected_order)}
    unexpected_sections = [s for s in unique_sections if s not in expected_positions]
    assert not unexpected_sections

    prev_expected_pos = -1
    for section in unique_sections:
        current_expected_pos = expected_positions[section]
        assert current_expected_pos > prev_expected_pos
        prev_expected_pos = current_expected_pos


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "architecture_type,nodes",
    [
        (
            "router",
            [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        ),
        (
            "subagents",
            [
                {"name": "supervisor", "purpose": "Coordinate agents"},
                {"name": "researcher", "purpose": "Research documents"},
            ],
        ),
        (
            "hybrid",
            [
                {"name": "router", "purpose": "Route requests"},
                {"name": "specialist_1", "purpose": "Handle direct specialist work"},
                {"name": "supervisor", "purpose": "Coordinate worker team"},
                {"name": "researcher", "purpose": "Research documents"},
            ],
        ),
        (
            "autoagent",
            [{"name": "planner", "purpose": "Plan the work"}],
        ),
        (
            "deepagents",
            [{"name": "researcher", "purpose": "Research documents"}],
        ),
    ],
)
async def test_pattern_notebooks_have_no_scaffold_created_app_advisory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    architecture_type: str,
    nodes: list[dict[str, str]],
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title=f"{architecture_type} Workflow Notebook",
            sections=["Installation", "Configuration", "Workflow", "Execution"],
            patterns_used=[architecture_type],
            architecture_type=architecture_type,
        ),
        workflow_design={
            "architecture_type": architecture_type,
            "state_schema": {"user_input": "User question"},
            "nodes": nodes,
        },
        tools=[],
        architecture={
            "architecture_type": architecture_type,
            "justification": "Matches the workflow requirements.",
        },
    )

    notebook = NotebookFileComposer().build_notebook(
        composition.cells,
        ensure_minimum_sections=True,
    )
    notebook_path = tmp_path / f"{architecture_type}.ipynb"
    NotebookFileComposer().write(notebook, notebook_path)

    reports = NotebookValidator().validate_all(notebook_path)
    failed_undefined_names = [
        report
        for report in reports
        if report.rule_id == "undefined_names" and not report.passed
    ]

    assert failed_undefined_names == []


@pytest.mark.asyncio
async def test_compose_notebook_parallel_tool_generation_preserves_order_and_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    TrackingLLM.reset(
        delay_map={
            "Tool Alpha": 0.04,
            "Tool Beta": 0.01,
            "Tool Gamma": 0.02,
        }
    )
    monkeypatch.setattr(composer_module, "ChatOpenAI", TrackingLLM)
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_parallelism_mode",
        "parallel",
    )
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_max_concurrency",
        2,
    )
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Parallel Tools",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[
            {"name": "Tool Alpha", "purpose": "First tool", "category": "misc"},
            {"name": "Tool Beta", "purpose": "Second tool", "category": "misc"},
            {"name": "Tool Gamma", "purpose": "Third tool", "category": "misc"},
        ],
        architecture={
            "architecture_type": "router",
            "justification": "Parallel tools.",
        },
    )

    tool_cells = [
        cell.content
        for cell in composition.cells
        if cell.section == "tools" and cell.cell_type == "code"
    ]
    assert "def Tool_Alpha" in tool_cells[0]
    assert "def Tool_Beta" in tool_cells[1]
    assert "def Tool_Gamma" in tool_cells[2]
    assert TrackingLLM._class_max_active_calls == 2
    assert composition.feedback.fallback_used is False


@pytest.mark.asyncio
async def test_compose_notebook_parallel_tool_fallback_metadata_preserves_input_order(
    monkeypatch: pytest.MonkeyPatch,
):
    DelayedEmptyLLM.reset(
        delay_map={
            "Tool Alpha": 0.04,
            "Tool Beta": 0.01,
            "Tool Gamma": 0.02,
        }
    )
    monkeypatch.setattr(composer_module, "ChatOpenAI", DelayedEmptyLLM)
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_parallelism_mode",
        "parallel",
    )
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_max_concurrency",
        2,
    )
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Parallel Tool Fallback Order",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[
            {"name": "Tool Alpha", "purpose": "First tool", "category": "misc"},
            {"name": "Tool Beta", "purpose": "Second tool", "category": "misc"},
            {"name": "Tool Gamma", "purpose": "Third tool", "category": "misc"},
        ],
        architecture={
            "architecture_type": "router",
            "justification": "Parallel tools.",
        },
    )

    assert [event.item_name for event in composition.feedback.fallback_events] == [
        "Tool Alpha",
        "Tool Beta",
        "Tool Gamma",
    ]
    assert composition.feedback.warnings == [
        'Deterministic fallback used for tool "Tool Alpha".',
        'Deterministic fallback used for tool "Tool Beta".',
        'Deterministic fallback used for tool "Tool Gamma".',
    ]


@pytest.mark.asyncio
async def test_compose_notebook_parallel_custom_node_generation_preserves_order(
    monkeypatch: pytest.MonkeyPatch,
):
    TrackingLLM.reset(
        delay_map={
            "enrich": 0.04,
            "summarize": 0.01,
            "finalize": 0.02,
        }
    )
    monkeypatch.setattr(composer_module, "ChatOpenAI", TrackingLLM)
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_parallelism_mode",
        "parallel",
    )
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_max_concurrency",
        2,
    )
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Parallel Nodes",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["custom"],
            architecture_type="custom",
        ),
        workflow_design={
            "architecture_type": "custom",
            "state_schema": {"last_node": "Last processed node"},
            "nodes": [
                {"name": "enrich", "purpose": "Enrich results"},
                {"name": "summarize", "purpose": "Summarize results"},
                {"name": "finalize", "purpose": "Finalize results"},
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "custom",
            "justification": "Parallel nodes.",
        },
    )

    node_cells = [
        cell.content
        for cell in composition.cells
        if cell.section == "nodes" and cell.cell_type == "code"
    ]
    assert "def enrich_node" in node_cells[0]
    assert "def summarize_node" in node_cells[1]
    assert "def finalize_node" in node_cells[2]
    assert TrackingLLM._class_max_active_calls == 2
    assert composition.feedback.fallback_used is False


@pytest.mark.asyncio
async def test_compose_notebook_parallel_node_fallback_metadata_preserves_input_order(
    monkeypatch: pytest.MonkeyPatch,
):
    DelayedEmptyLLM.reset(
        delay_map={
            "enrich": 0.04,
            "summarize": 0.01,
            "finalize": 0.02,
        }
    )
    monkeypatch.setattr(composer_module, "ChatOpenAI", DelayedEmptyLLM)
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_parallelism_mode",
        "parallel",
    )
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_max_concurrency",
        2,
    )
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Parallel Node Fallback Order",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["custom"],
            architecture_type="custom",
        ),
        workflow_design={
            "architecture_type": "custom",
            "state_schema": {"last_node": "Last processed node"},
            "nodes": [
                {"name": "enrich", "purpose": "Enrich results"},
                {"name": "summarize", "purpose": "Summarize results"},
                {"name": "finalize", "purpose": "Finalize results"},
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "custom",
            "justification": "Parallel nodes.",
        },
    )

    assert [event.item_name for event in composition.feedback.fallback_events] == [
        "enrich",
        "summarize",
        "finalize",
    ]
    assert composition.feedback.warnings == [
        'Deterministic fallback used for node "enrich".',
        'Deterministic fallback used for node "summarize".',
        'Deterministic fallback used for node "finalize".',
    ]


@pytest.mark.asyncio
async def test_compose_notebook_sequential_mode_serializes_llm_generation(
    monkeypatch: pytest.MonkeyPatch,
):
    TrackingLLM.reset(
        delay_map={
            "Tool One": 0.01,
            "Tool Two": 0.01,
            "Tool Three": 0.01,
        }
    )
    monkeypatch.setattr(composer_module, "ChatOpenAI", TrackingLLM)
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_parallelism_mode",
        "sequential",
    )
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_max_concurrency",
        3,
    )
    composer = composer_module.NotebookComposer()

    await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Sequential Tools",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[
            {"name": "Tool One", "purpose": "First tool", "category": "misc"},
            {"name": "Tool Two", "purpose": "Second tool", "category": "misc"},
            {"name": "Tool Three", "purpose": "Third tool", "category": "misc"},
        ],
        architecture={
            "architecture_type": "router",
            "justification": "Sequential tools.",
        },
    )

    assert TrackingLLM._class_max_active_calls == 1


@pytest.mark.asyncio
async def test_compose_notebook_parallel_mode_treats_zero_concurrency_as_one(
    monkeypatch: pytest.MonkeyPatch,
):
    TrackingLLM.reset(
        delay_map={
            "Tool One": 0.01,
            "Tool Two": 0.01,
        }
    )
    monkeypatch.setattr(composer_module, "ChatOpenAI", TrackingLLM)
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_parallelism_mode",
        "parallel",
    )
    monkeypatch.setattr(
        composer_module.settings,
        "notebook_composer_max_concurrency",
        0,
    )
    composer = composer_module.NotebookComposer()

    await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Zero Concurrency Tools",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[
            {"name": "Tool One", "purpose": "First tool", "category": "misc"},
            {"name": "Tool Two", "purpose": "Second tool", "category": "misc"},
        ],
        architecture={
            "architecture_type": "router",
            "justification": "Zero concurrency.",
        },
    )

    assert TrackingLLM._class_max_active_calls == 1


@pytest.mark.asyncio
async def test_compose_notebook_hybrid_sparse_nodes_keep_defaults_aligned(
    monkeypatch: pytest.MonkeyPatch,
):
    """Sparse hybrid designs should emit matching fallback nodes and graph wiring."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    plan = NotebookPlan(
        title="Sparse Hybrid",
        sections=["Setup", "Workflow", "Execution"],
        patterns_used=["hybrid"],
        architecture_type="hybrid",
    )
    workflow_design = {
        "architecture_type": "hybrid",
        "state_schema": {},
        "nodes": [
            {"name": "router", "purpose": "Route requests"},
            {"name": "supervisor", "purpose": "Coordinate workers"},
        ],
    }

    composition = await composer.compose_notebook(
        notebook_plan=plan,
        workflow_design=workflow_design,
        tools=[],
        architecture={
            "architecture_type": "hybrid",
            "justification": "Fallback hybrid.",
        },
    )
    cells = composition.cells

    node_source = "\n\n".join(cell.content for cell in cells if cell.section == "nodes")
    graph_code = next(
        cell.content
        for cell in cells
        if cell.section == "graph" and cell.cell_type == "code"
    )

    assert "def specialist_1_node" in node_source
    assert "def worker_node" in node_source
    assert "def researcher_node" not in node_source
    assert "def reviewer_node" not in node_source
    assert 'workflow.add_node("specialist_1", specialist_1_node)' in graph_code
    assert 'workflow.add_node("worker", worker_node)' in graph_code
    assert 'workflow.add_edge("specialist_1", "finish")' in graph_code
    assert 'workflow.add_edge("worker", "supervisor")' in graph_code


@pytest.mark.asyncio
async def test_compose_notebook_hybrid_terminal_finish_is_not_duplicated(
    monkeypatch: pytest.MonkeyPatch,
):
    """Pattern templates own terminal finish nodes even when graph specs expose them."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Hybrid With Terminal Finish",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["hybrid"],
            architecture_type="hybrid",
        ),
        workflow_design={
            "architecture_type": "hybrid",
            "state_schema": {},
            "nodes": [
                {"name": "router", "purpose": "Route requests", "role": "router"},
                {
                    "name": "gender_setup",
                    "purpose": "Collect the selected character gender",
                    "role": "direct_specialist",
                },
                {
                    "name": "supervisor",
                    "purpose": "Coordinate response checks",
                    "role": "coordinator",
                },
                {
                    "name": "anachronism_verifier",
                    "purpose": "Check for future knowledge",
                    "role": "worker",
                },
                {
                    "name": "believability_verifier",
                    "purpose": "Check period-appropriate realism",
                    "role": "worker",
                },
                {
                    "name": "finish",
                    "purpose": "Synthesize final results",
                    "role": "direct_specialist",
                },
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "hybrid",
            "justification": "Live-style hybrid design.",
        },
    )

    code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )

    assert code.count("def finish_node") == 1
    assert code.count('workflow.add_node("finish", finish_node)') == 1
    assert 'workflow.add_node("gender_setup", gender_setup_node)' in code
    assert (
        'workflow.add_node("anachronism_verifier", anachronism_verifier_node)' in code
    )
    assert (
        'workflow.add_node("believability_verifier", believability_verifier_node)'
        in code
    )
    assert 'workflow.add_edge("finish", "finish")' not in code
    ast.parse(code)


def test_pattern_terminal_detection_handles_nulls_and_allows_end_node():
    """Only pattern-owned terminal labels should be filtered by name."""

    assert composer_module.NotebookComposer._is_pattern_terminal_node(
        {"name": "finish", "role": "direct_specialist"},
        {"terminal_nodes": None},
    )
    assert not composer_module.NotebookComposer._is_pattern_terminal_node(
        {"name": "end", "role": "direct_specialist"},
        {"terminal_nodes": None},
    )
    assert composer_module.NotebookComposer._is_pattern_terminal_node(
        {"name": "archive", "role": "direct_specialist"},
        {"terminal_nodes": ["archive"]},
    )


@pytest.mark.asyncio
async def test_compose_notebook_router_terminal_only_generates_default_route(
    monkeypatch: pytest.MonkeyPatch,
):
    """Router pattern fallbacks must define the same route used by graph wiring."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Router With Only Terminal",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "router",
            "terminal_nodes": None,
            "state_schema": {},
            "nodes": [
                {"name": "router", "purpose": "Route requests", "role": "router"},
                {
                    "name": "finish",
                    "purpose": "Synthesize final results",
                    "role": "terminal",
                },
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "router",
            "justification": "Terminal-only router design.",
        },
    )

    code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )

    assert "def default_node" in code
    assert 'workflow.add_node("default", default_node)' in code
    assert 'workflow.add_node("finish", finish_node)' not in code
    ast.parse(code)


@pytest.mark.asyncio
async def test_compose_notebook_subagents_terminal_only_generates_worker(
    monkeypatch: pytest.MonkeyPatch,
):
    """Subagent fallbacks must emit the worker node referenced by the graph."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Subagents With Only Terminal",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["subagents"],
            architecture_type="subagents",
        ),
        workflow_design={
            "architecture_type": "subagents",
            "terminal_nodes": None,
            "state_schema": {},
            "nodes": [
                {
                    "name": "supervisor",
                    "purpose": "Coordinate agents",
                    "role": "supervisor",
                },
                {
                    "name": "finish",
                    "purpose": "Synthesize final results",
                    "role": "terminal",
                },
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "subagents",
            "justification": "Terminal-only subagent design.",
        },
    )

    code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )

    assert "def worker_node" in code
    assert 'workflow.add_node("worker", worker_node)' in code
    assert code.count("def finish_node") == 1
    ast.parse(code)


@pytest.mark.asyncio
async def test_compose_notebook_autoagent_terminal_only_generates_worker(
    monkeypatch: pytest.MonkeyPatch,
):
    """Autoagent fallback workers must match the worker graph route."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Autoagent With Only Terminal",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["autoagent"],
            architecture_type="autoagent",
        ),
        workflow_design={
            "architecture_type": "autoagent",
            "terminal_nodes": None,
            "state_schema": {},
            "nodes": [
                {
                    "name": "coordinator",
                    "purpose": "Coordinate agents",
                    "role": "coordinator",
                },
                {
                    "name": "finish",
                    "purpose": "Synthesize final results",
                    "role": "terminal",
                },
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "autoagent",
            "justification": "Terminal-only autoagent design.",
        },
    )

    code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )

    assert "def worker_node" in code
    assert 'workflow.add_node("worker", worker_node)' in code
    ast.parse(code)


@pytest.mark.asyncio
async def test_compose_notebook_normalizes_mixed_case_architecture_type(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Mixed Case Router",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["router"],
            architecture_type="router",
        ),
        workflow_design={
            "architecture_type": "Router",
            "state_schema": {"messages": "Conversation state"},
            "nodes": [
                {"name": "router", "purpose": "Route requests"},
                {"name": "search", "purpose": "Search documents"},
            ],
        },
        tools=[],
        architecture={
            "architecture_type": "Router",
            "justification": "Mixed case input.",
        },
    )

    state_code = next(
        cell.content
        for cell in composition.cells
        if cell.section == "state" and cell.cell_type == "code"
    )
    execution_code = next(
        cell.content
        for cell in composition.cells
        if cell.section == "execution" and cell.cell_type == "code"
    )

    assert "route: str" in state_code
    assert '"route": ""' in execution_code
    assert '"results": {}' in execution_code
    assert '"final_output": ""' in execution_code


@pytest.mark.asyncio
async def test_compose_notebook_hybrid_sanitizes_worker_and_specialist_graph_ids(
    monkeypatch: pytest.MonkeyPatch,
):
    """Hybrid graph wiring should use sanitized node ids for direct and worker paths."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    plan = NotebookPlan(
        title="Hybrid Sanitization",
        sections=["Setup", "Workflow", "Execution"],
        patterns_used=["hybrid"],
        architecture_type="hybrid",
    )
    workflow_design = {
        "architecture_type": "hybrid",
        "state_schema": {},
        "nodes": [
            {"name": "router", "purpose": "Route requests"},
            {"name": "supervisor", "purpose": "Coordinate workers"},
            {"name": "fact checker", "purpose": "Handle direct fact checking"},
            {"name": "review lead", "purpose": "Review worker output"},
            {"name": "research analyst", "purpose": "Gather supporting facts"},
        ],
    }

    composition = await composer.compose_notebook(
        notebook_plan=plan,
        workflow_design=workflow_design,
        tools=[],
        architecture={
            "architecture_type": "hybrid",
            "justification": "Hybrid sanitization.",
        },
    )
    cells = composition.cells

    node_source = "\n\n".join(cell.content for cell in cells if cell.section == "nodes")
    graph_code = next(
        cell.content
        for cell in cells
        if cell.section == "graph" and cell.cell_type == "code"
    )

    assert "def fact_checker_node" in node_source
    assert "def review_lead_node" in node_source
    assert "def research_analyst_node" in node_source
    assert 'workflow.add_node("fact_checker", fact_checker_node)' in graph_code
    assert 'workflow.add_node("review_lead", review_lead_node)' in graph_code
    assert 'workflow.add_node("research_analyst", research_analyst_node)' in graph_code
    assert '"fact checker": "fact_checker"' in graph_code


@pytest.mark.asyncio
async def test_compose_notebook_includes_graph_overview_from_exports(
    monkeypatch: pytest.MonkeyPatch,
):
    """Graph exports should appear in the intro section as notebook-facing context."""

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    plan = NotebookPlan(
        title="Graph Overview Notebook",
        sections=["Setup", "Workflow", "Execution"],
        patterns_used=["router"],
        architecture_type="router",
    )
    workflow_design = {
        "architecture_type": "router",
        "state_schema": {"messages": "Conversation state"},
        "nodes": [
            {"name": "router", "purpose": "Route requests"},
            {"name": "search", "purpose": "Search documents"},
        ],
        "graph_exports": {
            "mermaid": "flowchart TD\n    START --> router\n    router --> search",
            "schema": {
                "entry_point": "router",
                "terminal_nodes": ["search"],
                "validation_summary": {"errors": [], "warnings": []},
            },
        },
    }

    composition = await composer.compose_notebook(
        notebook_plan=plan,
        workflow_design=workflow_design,
        tools=[],
        architecture={
            "architecture_type": "router",
            "justification": "Router is sufficient.",
        },
    )
    cells = composition.cells

    intro_markdown = "\n\n".join(
        cell.content
        for cell in cells
        if cell.section == "intro" and cell.cell_type == "markdown"
    )

    assert "Graph Overview" in intro_markdown
    assert "```mermaid" in intro_markdown
    assert "flowchart TD" in intro_markdown
    assert "terminal_nodes" in intro_markdown


@pytest.mark.asyncio
async def test_generate_node_implementation_falls_back_to_meaningful_state_updates(
    monkeypatch: pytest.MonkeyPatch,
):
    """Custom architectures should fall back to runnable node code."""
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    node_code = await composer._generate_node_implementation(
        {"name": "enrich", "purpose": "Enrich the current workflow results"},
        {
            "architecture_type": "custom",
            "state_schema": {"results": "Collected outputs"},
            "nodes": [
                {"name": "enrich", "purpose": "Enrich the current workflow results"}
            ],
        },
    )

    assert "def enrich_node" in node_code
    assert 'updates["messages"]' in node_code
    assert 'updates["results"]' in node_code
    assert "return updates" in node_code
    assert "return state" not in node_code
    assert "pass" not in node_code
    assert "TODO" not in node_code


@pytest.mark.asyncio
async def test_generate_tool_implementation_records_visible_fallback_warning(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()

    fallback_code = await composer._generate_tool_implementation(
        {
            "name": "Example Tool",
            "purpose": "Fallback to a deterministic helper",
            "category": "misc",
        },
        feedback=feedback,
    )

    assert fallback_code.startswith("# WARNING: Deterministic fallback generated")
    assert feedback.fallback_used is True
    assert feedback.fallback_events[0].kind == "tool"


@pytest.mark.asyncio
async def test_generate_node_implementation_records_visible_fallback_warning(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()

    fallback_code = await composer._generate_node_implementation(
        {"name": "enrich", "purpose": "Enrich the current workflow results"},
        {
            "architecture_type": "custom",
            "state_schema": {"results": "Collected outputs"},
            "nodes": [
                {"name": "enrich", "purpose": "Enrich the current workflow results"}
            ],
        },
        feedback=feedback,
    )

    assert fallback_code.startswith("# WARNING: Deterministic fallback generated")
    assert feedback.fallback_used is True
    assert feedback.fallback_events[0].kind == "node"


@pytest.mark.asyncio
async def test_generate_tool_implementation_rejects_invalid_python_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", InvalidPythonLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()

    tool_code = await composer._generate_tool_implementation(
        {
            "name": "Schema Validator",
            "purpose": "Validate 18th century commoner chatbot outputs.",
            "category": "validation",
        },
        feedback=feedback,
    )

    assert tool_code.startswith("# WARNING: Deterministic fallback generated")
    assert "18th_century_markers" not in tool_code
    compile(tool_code, "<tool_code>", "exec")
    assert feedback.fallback_used is True
    assert feedback.fallback_events[0].kind == "tool"
    assert "invalid Python" in feedback.fallback_events[0].reason


@pytest.mark.asyncio
async def test_tool_cells_emit_decorated_tools_and_tool_node(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()

    cells = await composer._create_tool_cells(
        [
            {
                "name": "Context Lookup",
                "purpose": "Lookup conversational context.",
                "category": "validation",
            }
        ],
        feedback,
    )
    tool_code = "\n\n".join(cell.content for cell in cells if cell.cell_type == "code")

    assert "from langchain_core.tools import tool" in tool_code
    assert "@tool" in tool_code
    assert "TOOLS = [Context_Lookup]" in tool_code
    assert "TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}" in tool_code
    assert "ToolNode(TOOLS, handle_tool_errors=True)" in tool_code
    ast.parse(tool_code)


@pytest.mark.asyncio
async def test_tool_cells_keep_tools_executable_when_reachability_contract_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()

    cells = await composer._create_tool_cells(
        [
            {
                "tool_id": "context_lookup",
                "name": "Context Lookup",
                "purpose": "Lookup conversational context.",
                "category": "validation",
            }
        ],
        feedback,
        workflow_design={"architecture_type": "hybrid", "nodes": []},
    )
    tool_code = "\n\n".join(cell.content for cell in cells if cell.cell_type == "code")

    assert "@tool" in tool_code
    assert "TOOLS = [Context_Lookup]" in tool_code
    assert "ToolNode(TOOLS, handle_tool_errors=True)" in tool_code
    assert "Utility helper only" not in tool_code
    ast.parse(tool_code)


def test_utility_helper_conversion_removes_local_tool_import_guard():
    generated_code = """
def schema_validator(payload: dict) -> dict:
    try:
        from langchain_core.tools import tool
    except Exception:
        tool = None  # Allows immediate execution without LangChain.

    return {"valid": isinstance(payload, dict)}
"""

    helper_code = composer_module.NotebookComposer._as_utility_helper_code(
        generated_code
    )

    assert "@tool" not in helper_code
    assert "langchain_core.tools" not in helper_code
    assert "tool = None" not in helper_code
    assert "try:\n    except" not in helper_code
    ast.parse(helper_code)


def test_deterministic_node_tool_path_is_not_executable_tool_contract():
    executable_ids = composer_module.NotebookComposer._executable_tool_ids(
        {
            "graph_exports": {
                "schema": {
                    "tool_reachability": [
                        {
                            "tool_id": "schema_validator",
                            "execution_path": "deterministic_node",
                        },
                        {"tool_id": "web_search", "execution_path": "tool_node"},
                    ]
                }
            }
        }
    )

    assert executable_ids == {"web_search"}


@pytest.mark.asyncio
async def test_generate_node_implementation_rejects_invalid_python_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", InvalidPythonLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()

    node_code = await composer._generate_node_implementation(
        {"name": "historical check", "purpose": "Check 18th century realism."},
        {
            "architecture_type": "custom",
            "state_schema": {"messages": "Conversation messages"},
            "nodes": [
                {"name": "historical check", "purpose": "Check 18th century realism."}
            ],
        },
        feedback=feedback,
    )

    assert node_code.startswith("# WARNING: Deterministic fallback generated")
    assert "18th_century_markers" not in node_code
    compile(node_code, "<node_code>", "exec")
    assert feedback.fallback_used is True
    assert feedback.fallback_events[0].kind == "node"
    assert "invalid Python" in feedback.fallback_events[0].reason


def test_tool_fallback_sanitizes_identifier_and_compiles(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    fallback_code = composer._generate_tool_fallback(
        {
            "name": '9 bad tool";\nprint("oops")',
            "purpose": 'Line 1\n"""\nprint("owned")',
            "category": 'api"\n# injected',
        }
    )

    assert "def _9_bad_tool_print_oops" in fallback_code
    assert '# Tool: 9 bad tool"; print("oops")' in fallback_code
    assert '9 bad tool";\nprint("oops")' not in fallback_code
    assert '"category": "api\\" # injected"' in fallback_code
    assert fallback_code.splitlines()[0].startswith(
        "# WARNING: Deterministic fallback generated"
    )
    assert "from langchain_core.tools import tool" in fallback_code
    assert "@tool" in fallback_code
    compile(fallback_code, "<tool_fallback>", "exec")
    parsed = ast.parse(fallback_code)
    assert any(isinstance(node, ast.FunctionDef) for node in parsed.body)


def test_node_fallback_sanitizes_identifier_and_compiles(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    fallback_code = composer._generate_node_fallback(
        {
            "name": '9 node name";\nraise SystemExit',
            "purpose": 'Node purpose\n"""\nraise RuntimeError("boom")',
        },
        {},
    )

    assert "def _9_node_name_raise_systemexit_node" in fallback_code
    assert '9 node name";\nraise SystemExit' not in fallback_code
    assert '\\"\\"\\"' in fallback_code
    compile(fallback_code, "<node_fallback>", "exec")
    parsed = ast.parse(fallback_code)
    assert len(parsed.body) == 1
    assert isinstance(parsed.body[0], ast.FunctionDef)


def test_verifier_and_reviser_fallbacks_emit_structured_revision_state(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    workflow_design = {
        "architecture_type": "custom",
        "state_schema": {
            "draft_response": "Draft response awaiting verification",
            "safety_passed": "Whether safety and realism checks passed",
            "needs_revision": "Whether revision is required",
            "historical_risk_notes": "Historical risk notes",
            "realism_notes": "Realism notes",
            "revision_instructions": "Instructions for reviser",
            "revision_count": "Bounded revision count",
            "revision_history": "Revision history",
            "final_response": "Accepted final response",
            "route": "Revision route",
        },
        "nodes": [
            {"name": "historical_verifier", "purpose": "Verify anachronisms"},
            {"name": "reviser", "purpose": "Revise failed outputs"},
        ],
    }

    verifier_code = composer._generate_node_fallback(
        {"name": "historical_verifier", "purpose": "Verify realism"},
        workflow_design,
    )
    reviser_code = composer._generate_node_fallback(
        {"name": "reviser", "purpose": "Revise failed outputs"},
        workflow_design,
    )

    assert 'draft = str(state.get("draft_response")' in verifier_code
    assert 'updates["safety_passed"] = safety_passed' in verifier_code
    assert 'updates["needs_revision"] = needs_revision' in verifier_code
    assert 'updates["historical_risk_notes"] = historical_risk_notes' in verifier_code
    assert 'updates["realism_notes"] = realism_notes' in verifier_code
    assert 'updates["revision_instructions"] = revision_instructions' in verifier_code
    assert (
        'updates["route"] = "revise" if needs_revision else "accept"' in verifier_code
    )
    assert 'updates["final_response"] = draft' in verifier_code
    assert 'globals().get("ANACHRONISM_TERMS", (' in verifier_code
    assert '"smartphone"' in verifier_code
    assert '"star wars"' in verifier_code
    assert 'revision_count = int(state.get("revision_count", 0)) + 1' in reviser_code
    assert 'updates["draft_response"] = revised_draft' in reviser_code
    assert 'updates["revision_count"] = revision_count' in reviser_code
    assert 'updates["revision_history"] = revision_history' in reviser_code
    assert 'updates["route"] = "verify"' in reviser_code
    compile(verifier_code, "<verifier_fallback>", "exec")
    compile(reviser_code, "<reviser_fallback>", "exec")


def test_graph_fallback_uses_sanitized_function_references(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    graph_code = composer._generate_graph_fallback(
        {
            "entry_point": "start node",
            "nodes": [
                {"name": "start node"},
                {"name": "9 result-node"},
            ],
            "edges": [{"from": "start node", "to": "9 result-node"}],
        }
    )

    assert 'workflow.add_node("start node", start_node_node)' in graph_code
    assert 'workflow.add_node("9 result-node", _9_result_node_node)' in graph_code
    compile(graph_code, "<graph_fallback>", "exec")


def test_chatbot_fallback_nodes_include_pattern_scaffold_handlers(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    workflow_design = {
        "architecture_type": "hybrid",
        "state_schema": {"messages": "Conversation messages"},
        "nodes": [
            {"name": "persona_specialist", "purpose": "Draft in persona"},
            {"name": "historical_verifier", "purpose": "Verify realism"},
        ],
    }

    nodes = composer._with_required_pattern_scaffold_nodes(
        workflow_design["nodes"],
        workflow_design,
    )

    assert [node["name"] for node in nodes[:2]] == ["router", "supervisor"]
    assert "persona_specialist" in {node["name"] for node in nodes}


def test_graph_fallback_lowers_command_routes_to_conditional_edges(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    graph_code = composer._generate_graph_fallback(
        {
            "entry_point": "planner",
            "nodes": [
                {"name": "planner"},
                {"name": "reviewer"},
            ],
            "command_routes": [
                {
                    "source": "planner",
                    "destinations": ["reviewer", "END"],
                    "update_fields": ["next_agent"],
                }
            ],
        }
    )

    assert "_command_route_from_planner_0_path_map" in graph_code
    assert '"reviewer": "reviewer"' in graph_code
    assert '"END": END' in graph_code
    assert 'state.get("next_agent")' in graph_code
    assert (
        'workflow.add_conditional_edges("planner", _command_route_from_planner_0, '
        "_command_route_from_planner_0_path_map)"
    ) in graph_code
    compile(graph_code, "<graph_fallback_command_routes>", "exec")


@pytest.mark.asyncio
async def test_compose_notebook_renders_canonical_hybrid_graph_contract(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()

    canonical_schema = {
        "architecture_type": "hybrid",
        "nodes": [
            {"name": "router", "purpose": "Route the chat turn"},
            {"name": "persona_specialist", "purpose": "Draft in persona"},
            {"name": "historical_verifier", "purpose": "Verify the draft"},
            {"name": "revision_specialist", "purpose": "Revise failed drafts"},
            {"name": "finish", "purpose": "Finalize the answer"},
        ],
        "edges": [
            {"from": "router", "to": "persona_specialist"},
            {"from": "persona_specialist", "to": "historical_verifier"},
            {"from": "revision_specialist", "to": "historical_verifier"},
        ],
        "conditional_edges": [
            {
                "from": "historical_verifier",
                "condition": "Route failed drafts through revision.",
                "branches": {
                    "revise": "revision_specialist",
                    "approved": "finish",
                },
                "guarded_cycle": True,
            }
        ],
        "command_routes": [
            {
                "source": "revision_specialist",
                "destinations": ["historical_verifier", "END"],
                "update_fields": ["route", "revision_notes"],
            }
        ],
        "entry_point": "router",
        "terminal_nodes": ["finish"],
        "compiled_graph_variable": "graph",
        "checkpointing": True,
    }

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Canonical Hybrid Chatbot",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["hybrid"],
            architecture_type="hybrid",
        ),
        workflow_design={
            "architecture_type": "hybrid",
            "state_schema": {"messages": "Conversation state"},
            "nodes": canonical_schema["nodes"],
            "graph_exports": {
                "mermaid": "flowchart TD",
                "schema": canonical_schema,
            },
        },
        tools=[],
        architecture={
            "architecture_type": "hybrid",
            "justification": "Canonical topology test.",
        },
    )

    graph_cells = [
        cell
        for cell in composition.cells
        if cell.section == "graph" and cell.cell_type == "code"
    ]
    assert graph_cells
    graph_code = graph_cells[-1].content
    all_code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )

    assert "CANONICAL_GRAPH_SPEC" in graph_code
    assert all_code.count("def finish_node") == 1
    assert (
        'workflow.add_edge("persona_specialist", "historical_verifier")' in graph_code
    )
    assert (
        'workflow.add_edge("revision_specialist", "historical_verifier")'
        not in graph_code
    )
    assert '"revise": "revision_specialist"' in graph_code
    assert '"approved": "finish"' in graph_code
    assert '"END": END' in graph_code
    assert '"__end__": END' not in graph_code
    assert 'workflow.add_conditional_edges("revision_specialist"' in graph_code
    assert 'workflow.add_edge("persona_specialist", "finish")' not in graph_code
    assert "researcher" not in graph_code
    assert "reviewer" not in graph_code
    assert "def finish_node" in graph_code
    assert 'state.get("task_results", {})' in graph_code
    assert 'state.get("results", {})' in graph_code
    compile(graph_code, "<canonical_graph_contract>", "exec")
    metadata_schema = graph_cells[-1].metadata["canonical_graph_schema"]
    assert metadata_schema["command_routes"] == canonical_schema["command_routes"]
    assert metadata_schema["edges"] == [
        {"from": "router", "to": "persona_specialist"},
        {"from": "persona_specialist", "to": "historical_verifier"},
    ]


@pytest.mark.asyncio
async def test_compose_notebook_custom_canonical_graph_uses_lowercase_refs_and_single_finish(
    monkeypatch: pytest.MonkeyPatch,
):
    """Custom canonical graph cells should not add a second structural finish node."""

    TrackingLLM.reset()
    monkeypatch.setattr(composer_module, "ChatOpenAI", TrackingLLM)
    composer = composer_module.NotebookComposer()
    canonical_schema = {
        "architecture_type": "custom",
        "nodes": [
            {"name": "Search Agent", "purpose": "Search documents"},
            {"name": "finish", "purpose": "Finalize the answer"},
        ],
        "edges": [{"from": "Search Agent", "to": "finish"}],
        "command_routes": [
            {
                "source": "Search Agent",
                "destinations": ["finish", "END"],
                "update_fields": ["next_agent"],
            }
        ],
        "entry_point": "Search Agent",
        "terminal_nodes": ["finish"],
        "compiled_graph_variable": "graph",
        "checkpointing": True,
    }

    composition = await composer.compose_notebook(
        notebook_plan=NotebookPlan(
            title="Custom Canonical Graph",
            sections=["Setup", "Workflow", "Execution"],
            patterns_used=["custom"],
            architecture_type="custom",
        ),
        workflow_design={
            "architecture_type": "custom",
            "state_schema": {"messages": "Conversation state"},
            "nodes": canonical_schema["nodes"],
            "graph_exports": {
                "mermaid": "flowchart TD",
                "schema": canonical_schema,
            },
        },
        tools=[],
        architecture={
            "architecture_type": "custom",
            "justification": "Custom canonical topology test.",
        },
    )

    code = "\n\n".join(
        cell.content for cell in composition.cells if cell.cell_type == "code"
    )
    graph_code = next(
        cell.content
        for cell in composition.cells
        if cell.section == "graph" and cell.cell_type == "code"
    )

    assert code.count("def finish_node") == 1
    assert 'workflow.add_node("Search Agent", search_agent_node)' in graph_code
    assert "def _route_from_search_agent_0" in graph_code
    assert '"END": END' in graph_code
    assert "Search_Agent_node" not in graph_code
    assert "_route_from_Search_Agent" not in graph_code
    compile(graph_code, "<custom_canonical_graph_contract>", "exec")


def test_generate_canonical_graph_code_omits_checkpointer_when_disabled():
    """Canonical notebook graph code should honor checkpointing=false."""

    composer = composer_module.NotebookComposer.__new__(
        composer_module.NotebookComposer
    )
    schema = {
        "architecture_type": "custom",
        "nodes": [
            {"name": "router", "purpose": "Route requests"},
            {"name": "finish", "purpose": "Finalize"},
        ],
        "edges": [{"from": "router", "to": "finish"}],
        "entry_point": "router",
        "terminal_nodes": ["finish"],
        "compiled_graph_variable": "compiled_graph",
        "checkpointing": False,
    }

    graph_code = composer._generate_canonical_graph_code(
        {"architecture_type": "custom"},
        schema,
    )

    assert "from langgraph.checkpoint.memory import InMemorySaver" not in graph_code
    assert "InMemorySaver()" not in graph_code
    assert "checkpointer=" not in graph_code
    assert "compiled_graph = workflow.compile()" in graph_code
    assert "'checkpointing': False" in graph_code
    compile(graph_code, "<canonical_graph_without_checkpointing>", "exec")


def test_split_hybrid_nodes_uses_role_metadata_for_worker_membership():
    direct, direct_descriptions, workers, worker_descriptions = (
        composer_module.NotebookComposer._split_hybrid_nodes(
            [
                {"name": "router", "purpose": "Route requests"},
                {"name": "supervisor", "purpose": "Coordinate workers"},
                {
                    "name": "claims_intake",
                    "purpose": "Handle direct claims triage",
                    "role": "direct_specialist",
                },
                {
                    "name": "claims_qa",
                    "purpose": "Review claim handling quality",
                    "role": "worker",
                },
            ]
        )
    )

    assert direct == ["claims_intake"]
    assert "claims_intake" in direct_descriptions
    assert "claims_qa" in workers
    assert "claims_qa" in worker_descriptions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "architecture_type",
    ["router", "subagents", "critique_loop", "autoagent", "hybrid"],
)
async def test_pattern_nodes_use_request_scoped_model_config(
    monkeypatch: pytest.MonkeyPatch,
    architecture_type: str,
):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer(
        model_config=ModelConfig(
            model="gpt-5.2",
            temperature=0.3,
            api_base="https://example.test/v1",
            max_tokens=2048,
        )
    )

    plan = NotebookPlan(
        title="Configured Workflow Notebook",
        sections=["Installation", "Workflow", "Execution"],
        patterns_used=[architecture_type],
        architecture_type=architecture_type,
    )

    if architecture_type == "router":
        nodes = [
            {"name": "router", "purpose": "Route requests"},
            {"name": "search", "purpose": "Search documents"},
        ]
    elif architecture_type == "subagents":
        nodes = [
            {"name": "supervisor", "purpose": "Coordinate agents"},
            {"name": "researcher", "purpose": "Research documents"},
        ]
    elif architecture_type == "autoagent":
        nodes = [{"name": "planner", "purpose": "Plan the work"}]
    elif architecture_type == "hybrid":
        nodes = [
            {"name": "router", "purpose": "Route requests"},
            {"name": "specialist_1", "purpose": "Handle direct specialist work"},
            {"name": "supervisor", "purpose": "Coordinate worker team"},
            {"name": "researcher", "purpose": "Research documents"},
            {"name": "reviewer", "purpose": "Review worker output"},
        ]
    else:
        nodes = [
            {"name": "generate", "purpose": "Generate an initial draft"},
            {"name": "critique", "purpose": "Critique the current draft"},
            {"name": "revise", "purpose": "Revise the draft using feedback"},
        ]

    composition = await composer.compose_notebook(
        notebook_plan=plan,
        workflow_design={
            "architecture_type": architecture_type,
            "state_schema": {"user_input": "User question"},
            "nodes": nodes,
        },
        tools=[],
        architecture={
            "architecture_type": architecture_type,
            "justification": "Matches the workflow requirements.",
        },
    )
    cells = composition.cells

    node_cells = [cell for cell in cells if cell.section == "nodes"]
    assert node_cells
    assert any(
        "make_llm(temperature=0" in cell.content
        or "make_llm(temperature=0.3" in cell.content
        for cell in node_cells
    )
    assert not any("ChatOpenAI(model=" in cell.content for cell in node_cells)

    config_code_cells = [
        cell for cell in cells if cell.section == "config" and cell.cell_type == "code"
    ]
    assert any('MODEL = "gpt-5.2"' in cell.content for cell in config_code_cells)
    assert any("TEMPERATURE = 0.3" in cell.content for cell in config_code_cells)
    assert any(
        'API_BASE = os.environ.get("LNF_NOTEBOOK_API_BASE", "")' in cell.content
        for cell in config_code_cells
    )
    assert any("MAX_TOKENS = None" in cell.content for cell in config_code_cells)
    assert not any("max_tokens=2048" in cell.content for cell in node_cells)
    assert any("def make_llm(" in cell.content for cell in config_code_cells)
    assert any("use_responses_api=True" in cell.content for cell in config_code_cells)
    assert any("API_BASE in (" in cell.content for cell in config_code_cells)
    install_code_cells = [
        cell for cell in cells if cell.section == "setup" and cell.cell_type == "code"
    ]
    assert any(
        '"langchain-openai>=1.7.2,<2.0.0"' in cell.content
        for cell in install_code_cells
    )
    assert any(
        'Version(installed_version) < Version("1.7.2")' in cell.content
        for cell in install_code_cells
    )
    assert composition.feedback.resolved_model == "gpt-5.2"
    assert composition.feedback.resolved_api_base is None
    assert "https://example.test/v1" not in "\n".join(cell.content for cell in cells)
    assert "LNF_NOTEBOOK_LLM_API_KEY" in composition.dependency_plan.provider_env_vars


def test_subagents_task_results_summary_is_builtin_not_duplicate_extension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify task_results_summary, task_result_versions, and task_results_summary_fingerprint are recognized as built-in subagents state fields."""
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    state_schema = {
        "user_input": "User question",
        "task_results_summary": "Existing supervisor summary field",
        "task_results_summary_fingerprint": "Existing summary fingerprint",
        "task_result_versions": "Existing task result versions",
        "custom_domain_field": "Extra domain metadata",
    }
    extensions = composer._state_schema_extensions("subagents", state_schema)
    assert "task_results_summary" not in extensions
    assert "task_results_summary_fingerprint" not in extensions
    assert "task_result_versions" not in extensions
    assert "custom_domain_field" in extensions
    assert "user_input" in extensions

    # Also test generated state code does not duplicate task_results_summary or other context fields
    state_cells = composer._create_state_cells(
        {
            "architecture_type": "subagents",
            "state_schema": state_schema,
        }
    )
    code_content = state_cells[1].content
    assert code_content.count("task_results_summary: str") == 1
    assert code_content.count("task_results_summary_fingerprint: str") == 1
    assert code_content.count("task_result_versions: Annotated[Dict[str, int], merge_dicts]") == 1


def test_shared_supervisor_context_fields_are_reserved_for_autoagent_and_hybrid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delegated supervisor fields must not be duplicated in generated schemas."""
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    state_schema = {
        "task_results_summary": "Summary",
        "task_results_summary_fingerprint": "Fingerprint",
        "task_result_versions": "Versions",
    }

    for architecture_type in ("autoagent", "hybrid"):
        extensions = composer._state_schema_extensions(
            architecture_type,
            state_schema,
        )
        assert not extensions

    execution = composer._create_execution_cells(
        {
            "architecture_type": "hybrid",
            "nodes": [],
        }
    )[1].content
    assert '"task_result_versions": {}' in execution
    assert '"task_results_summary": ""' in execution
    assert '"task_results_summary_fingerprint": ""' in execution


@pytest.mark.parametrize("node_name", ["chat", "tools"])
def test_chatbot_tool_fallback_records_provenance(monkeypatch, node_name):
    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    composer = composer_module.NotebookComposer()
    feedback = composer_module.NotebookCompositionFeedback()
    nodes = [
        {
            "name": "chat",
            "role": "assistant",
            "purpose": "Chatbot with a calculator",
            "required_tools": ["calculator"],
        },
        {"name": "tools", "role": "tool_executor"},
    ]
    workflow = {
        "architecture_type": "router",
        "nodes": nodes,
        "conditional_edges": [
            {"from": "chat", "branches": {"tools": "tools", "complete": "END"}}
        ],
        "tool_reachability": [
            {"tool_id": "calculator", "execution_path": "tool_node", "node": "tools"}
        ],
    }
    reason = "Offline deterministic chatbot fixture."
    code = composer._generate_node_fallback(
        next(node for node in nodes if node["name"] == node_name),
        workflow,
        reason=reason,
        feedback=feedback,
    )

    assert code.startswith("# WARNING: Deterministic fallback generated")
    assert f"# Reason: {reason}" in code
    assert feedback.fallback_used
    assert len(feedback.fallback_events) == 1
    event = feedback.fallback_events[0]
    assert (event.kind, event.item_name, event.reason) == ("node", node_name, reason)
    assert event.warning in feedback.warnings
    if node_name == "chat":
        assert "make_llm().bind_tools(TOOLS).invoke" in code
    else:
        assert "tools_node = ToolNode(TOOLS, handle_tool_errors=True)" in code


@pytest.mark.parametrize(
    "architecture_id, coordinator, role, graph_builder",
    [
        ("subagents", "supervisor", "coordinator", "subagents_graph"),
        ("support_team", "dispatcher", "coordinator", "subagents_graph"),
        ("support_team", "dispatcher", None, "subagents_graph"),
        ("scalar_team", "dispatcher", "coordinator", "graph"),
    ],
)
@pytest.mark.parametrize(
    "selected, expected",
    [
        (["alpha", "beta"], ["alpha", "beta"]),
        ([], ["alpha"]),
        (["END"], []),
    ],
)
def test_registered_subagent_graph_executes_fanout(
    monkeypatch, architecture_id, coordinator, role, graph_builder, selected, expected
):
    """Registered variants reuse fan-out with renamed and legacy coordinators."""
    import operator
    from typing import Annotated

    from typing_extensions import TypedDict

    monkeypatch.setattr(composer_module, "ChatOpenAI", DummyLLM)
    registry = get_notebook_composer_registry().clone()
    if architecture_id != "subagents":
        registry.register(
            NotebookComposerArchitectureRegistration(
                architecture_id=architecture_id,
                section_overrides={"graph": graph_builder},
            )
        )
    composer = composer_module.NotebookComposer(registry=registry)
    schema = {
        "architecture_type": architecture_id,
        "nodes": [
            {"name": coordinator, "role": role},
            {"name": "alpha", "role": "worker"},
            {"name": "beta", "role": "worker"},
        ],
        "entry_point": coordinator,
        "checkpointing": False,
        "terminal_nodes": ["alpha", "beta"],
        "conditional_edges": [
            {
                "from": coordinator,
                "branches": {"alpha": "alpha", "beta": "beta", "END": "END"},
            }
        ],
    }
    context = registry_module.NotebookComposerContext(
        notebook_plan=NotebookPlan(title="Fan-out", sections=[], patterns_used=[]),
        workflow_design={"graph_exports": {"schema": schema}},
        tools=[],
        architecture={"architecture_type": architecture_id},
        dependency_plan=composer_module.NotebookDependencyPlan(),
        feedback=composer_module.NotebookCompositionFeedback(),
        tool_planning_feedback=ToolPlanningFeedback(),
    )
    cells = registry.resolve_builder(architecture_id, "graph")(composer, context)
    code = "\n\n".join(cell.content for cell in cells if cell.cell_type == "code")
    workflow_state = TypedDict(
        "WorkflowState",
        {
            "next_agents": list[str],
            "next_agent": str,
            "events": Annotated[list[str], operator.add],
        },
    )
    namespace = {"WorkflowState": workflow_state}
    namespace[f"{coordinator}_node"] = lambda state: {}
    namespace["alpha_node"] = lambda state: {"events": ["alpha"]}
    namespace["beta_node"] = lambda state: {"events": ["beta"]}
    exec(code, namespace)
    final = namespace["graph"].invoke(
        {"next_agents": selected, "next_agent": "alpha", "events": []},
        {"recursion_limit": 5},
    )
    assert sorted(final["events"]) == (
        expected if graph_builder == "subagents_graph" else ["alpha"]
    )
    assert namespace["CANONICAL_GRAPH_SPEC"]["architecture_type"] == architecture_id
