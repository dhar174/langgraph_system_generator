"""Reusable cell templates for generated notebooks."""

from __future__ import annotations

from textwrap import dedent
from typing import Iterable, List, Sequence

from langgraph_system_generator.generator.state import CellSpec
from langgraph_system_generator.utils.model_compatibility import (
    DEFAULT_MODEL,
    OPENAI_BASE_URL,
    OPENAI_MODEL_PROFILES,
)

_DEFAULT_PACKAGES = (
    "langgraph",
    "langchain-core",
    "langchain-community",
    "langchain-openai>=1.7.2,<2.0.0",
)


def installation_and_imports(
    packages: Sequence[str] | None = None,
) -> List[CellSpec]:
    """Return Installation & Imports cells."""
    pkgs = list(packages) if packages else list(_DEFAULT_PACKAGES)
    install_code = dedent(f"""
        # Install missing runtime requirements and upgrade outdated model clients.
        import importlib
        import subprocess
        import sys
        from importlib.metadata import PackageNotFoundError, version
        from packaging.version import Version

        def _ensure(package: str) -> None:
            module_name = package.split(">", 1)[0].replace("-", "_")
            try:
                importlib.import_module(module_name)
            except ImportError:
                installed = False
            else:
                installed = True

            requirement = package
            if module_name == "langchain_openai":
                requirement = "langchain-openai>=1.7.2,<2.0.0"
                try:
                    installed_version = version("langchain-openai")
                except PackageNotFoundError:
                    installed = False
                else:
                    if Version(installed_version) < Version("1.7.2"):
                        installed = False

            if not installed:
                subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", requirement])

        for _pkg in {pkgs!r}:
            _ensure(_pkg)

        from langgraph.graph import END, START, MessagesState, StateGraph
        from langgraph.types import Command
        from langgraph.checkpoint.memory import InMemorySaver
        from langchain.agents import create_agent
        from langchain_openai import ChatOpenAI
        from langchain_core.messages import HumanMessage
        """).strip()

    return [
        CellSpec(
            cell_type="markdown",
            content="## Installation & Imports\nPrepare dependencies for the notebook runtime.",
            section="setup",
        ),
        CellSpec(cell_type="code", content=install_code, section="setup"),
    ]


def runtime_model_options_source() -> str:
    """Render standalone model and reasoning settings for notebook config cells."""
    profiles = {
        model: (profile.reasoning_efforts, profile.default_reasoning_effort)
        for model, profile in OPENAI_MODEL_PROFILES.items()
    }
    return dedent(f'''
        MODEL = os.getenv("LNF_NOTEBOOK_MODEL") or MODEL
        REASONING_EFFORT = os.getenv("LNF_NOTEBOOK_REASONING_EFFORT") or None
        _OPENAI_REASONING_PROFILES = {profiles!r}

        def _runtime_model_options(model, *, first_party, reasoning_effort, temperature):
            if reasoning_effort is None and model == MODEL:
                reasoning_effort = REASONING_EFFORT
            profile = _OPENAI_REASONING_PROFILES.get(model) if first_party else None
            if reasoning_effort is not None and (profile is None or reasoning_effort not in profile[0]):
                raise ValueError("The runtime reasoning effort is unsupported for this model and endpoint.")
            if profile is None:
                return {{"model": model, "temperature": temperature}}
            kwargs = dict(model=model, use_responses_api=True, output_version="responses/v1")
            effort = profile[1] if reasoning_effort is None else reasoning_effort
            if effort is not None:
                kwargs["reasoning"] = {{"effort": effort}}
            return kwargs
        ''').strip()


def configuration_cell(model: str = DEFAULT_MODEL) -> List[CellSpec]:
    """Return configuration cells with API key handling."""
    config_code = dedent(f"""
        import os
        from getpass import getpass
        from pathlib import Path
        from google.colab import userdata
        
        
        
        
        WORKDIR = Path(os.getenv("WORKDIR", ".")).resolve()
        WORKDIR.mkdir(parents=True, exist_ok=True)
        MODEL = os.getenv("MODEL", {repr(model)})
        API_BASE = os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL")

        __LNF_RUNTIME_MODEL_OPTIONS__

        def make_llm(
            *, model: str = MODEL, temperature: float = 0.0,
            reasoning_effort: str | None = None,
        ):
            '''Create a ChatOpenAI client with model-specific API settings.'''
            kwargs = _runtime_model_options(
                model,
                first_party=API_BASE in (None, "", {OPENAI_BASE_URL!r}, {OPENAI_BASE_URL + '/'!r}),
                reasoning_effort=reasoning_effort,
                temperature=temperature,
            )
            if API_BASE:
                kwargs["base_url"] = API_BASE
            return ChatOpenAI(**kwargs)
        
        if not os.environ.get("OPENAI_API_KEY"):
          if userdata.get('OPENAI_API_KEY'):
            os.environ["OPENAI_API_KEY"] = userdata.get('OPENAI_API_KEY')
          else:
            os.environ["OPENAI_API_KEY"] = getpass("Enter OPENAI_API_KEY (kept local): ")
        
        if os.environ.get("OPENAI_API_KEY"):
          print("OPENAI_API_KEY found in environment variables.")
        
        if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("OPENAI_API_KEY"):
            if userdata.get('ANTHROPIC_API_KEY'):
                os.environ["ANTHROPIC_API_KEY"] = userdata.get('ANTHROPIC_API_KEY')
            elif not os.environ.get("OPENAI_API_KEY"):
                os.environ["ANTHROPIC_API_KEY"] = getpass("Enter ANTHROPIC_API_KEY (optional): ")
        
        print(f"Using model: {{MODEL}}")
        print(f"Working directory: {{WORKDIR}}")
        """).strip().replace("__LNF_RUNTIME_MODEL_OPTIONS__", runtime_model_options_source())

    return [
        CellSpec(
            cell_type="markdown",
            content="## Configuration\nSet runtime parameters and secrets.",
            section="config",
        ),
        CellSpec(cell_type="code", content=config_code, section="config"),
    ]


def build_graph_cells() -> List[CellSpec]:
    """Return Build Graph cells."""
    graph_code = dedent("""
        from langgraph.types import Command
        from langgraph.graph import END, START, MessagesState, StateGraph
        from langgraph.checkpoint.memory import InMemorySaver
        from langchain.agents import create_agent
        from langchain_core.messages import HumanMessage

        # Define state using the built-in message reducer
        class WorkflowState(MessagesState):
            pass

        # Configure a simple prebuilt agent loop
        router = create_agent(
            model=make_llm(),
            tools=[],
            system_prompt="You are a router that decides whether to hand off or answer directly.",
        )

        def router_node(state: WorkflowState) -> Command:
            result = router.invoke({"messages": state["messages"]})
            return Command(
                update={"messages": result["messages"]},
                goto=END,
            )

        workflow = StateGraph(WorkflowState)
        workflow.add_node("router_node", router_node)
        workflow.add_edge(START, "router_node")

        memory = InMemorySaver()
        graph = workflow.compile(checkpointer=memory)
        """).strip()

    return [
        CellSpec(
            cell_type="markdown",
            content="## Build Graph\nDefine the LangGraph workflow structure.",
            section="graph",
        ),
        CellSpec(cell_type="code", content=graph_code, section="graph"),
    ]


def _compiled_graph_lookup_code() -> str:
    """Return the shared scaffold code used to resolve the compiled graph."""
    return dedent("""
        if "graph" in globals():
            compiled_graph = globals()["graph"]
        else:
            compiled_graph = globals().get("app")
    """).strip()


def run_graph_cells(architecture_type: str | None = None) -> List[CellSpec]:
    """Return Run Graph cells with an architecture-aware initial state."""
    if architecture_type == "router":
        initial_state_block = dedent("""
            initial_state = {
                "messages": [HumanMessage(content="Route this request to the best specialist and produce a concise answer.")],
                "route": "",
                "results": {},
                "final_output": "",
            }
            """).strip()
    elif architecture_type == "subagents":
        initial_state_block = dedent("""
            initial_state = {
                "messages": [HumanMessage(content="Research the topic, draft a response, and review it before finishing.")],
                "next": "supervisor",
                "instructions": "",
                "task_results": {},
                "task_result_versions": {},
                "task_results_summary": "",
                "task_results_summary_fingerprint": "",
            }
            """).strip()
    elif architecture_type == "autoagent":
        initial_state_block = dedent("""
            initial_state = {
                "messages": [HumanMessage(content="Plan the task, execute it, and critique the result before finishing.")],
                "next_agent": "coordinator",
                "instructions": "",
                "task_results": {},
                "dispatch_log": [],
                "iterations": 0,
            }
            """).strip()
    elif architecture_type == "critique_loop":
        initial_state_block = dedent("""
            initial_state = {
                "messages": [HumanMessage(content="Draft a polished explanation of how this workflow should solve the task.")],
                "current_draft": "",
                "critique_feedback": "",
                "revision_count": 0,
                "quality_score": 0.0,
                "approved": False,
                "criteria": [
                    "Accuracy and correctness",
                    "Clarity and readability",
                    "Completeness",
                ],
            }
            """).strip()
    else:
        initial_state_block = dedent("""
            initial_state = {"messages": [HumanMessage(content="Hi! Show me the LangGraph demo.")]}
            """).strip()

    graph_lookup_code = _compiled_graph_lookup_code()

    run_code = "\n".join(
        [
            graph_lookup_code,
            "",
            dedent("""
                if compiled_graph is None:
                    raise NameError(
                        "`graph` is not defined. Please run the 'Build Graph' cell before this one."
                    )

                config = {"configurable": {"thread_id": "lnf-demo-thread"}, "recursion_limit": 25}
                """).strip(),
            initial_state_block,
            "",
            dedent("""
                print("Streaming updates (per step):")
                for update in compiled_graph.stream(initial_state, config, stream_mode="updates"):
                    print(update)

                final_state = compiled_graph.get_state(config).values
                messages = final_state.get("messages", [])
                if messages:
                    print("Final message:", messages[-1])
                else:
                    print("Final state:", final_state)
                """).strip(),
        ]
    )

    return [
        CellSpec(
            cell_type="markdown",
            content="## Run Graph\nExecute the compiled graph with a sample state.",
            section="execution",
        ),
        CellSpec(cell_type="code", content=run_code, section="execution"),
    ]


def export_results_cells() -> List[CellSpec]:
    """Return Export Results cells."""
    graph_lookup_code = _compiled_graph_lookup_code()
    export_code = "\n".join(
        [
            dedent("""
                import json
                from pathlib import Path
                """).strip(),
            "",
            graph_lookup_code,
            dedent("""
                if compiled_graph is None:
                    raise NameError("`graph` is not defined. Run the 'Build Graph' cell before exporting results.")

                config = {"configurable": {"thread_id": "lnf-demo-thread"}, "recursion_limit": 25}
                final_state_snapshot = globals().get("final_state")
                if final_state_snapshot is not None:
                    output_data = final_state_snapshot
                else:
                    output_data = compiled_graph.get_state(config).values
                output_path = Path("graph_results.json")
                with output_path.open("w", encoding="utf-8") as handle:
                    json.dump(output_data, handle, indent=2, default=str)

                print(f"Saved results to {output_path.resolve()}")
                """).strip(),
        ]
    )

    return [
        CellSpec(
            cell_type="markdown",
            content="## Export Results\nPersist outputs for downstream use.",
            section="export",
        ),
        CellSpec(cell_type="code", content=export_code, section="export"),
    ]


def troubleshooting_cell() -> Iterable[CellSpec]:
    """Return Troubleshooting guidance."""
    return [
        CellSpec(
            cell_type="markdown",
            content=(
                "## Troubleshooting\n"
                "- Restart runtime if imports fail in Colab.\n"
                "- Confirm `OPENAI_API_KEY` is set before running graph cells.\n"
                "- Ensure pip installs complete before executing later cells.\n"
                "- Review output JSON for unexpected schema mismatches."
            ),
            section="troubleshooting",
        )
    ]
