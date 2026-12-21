"""Render the narrow executable paths of explicit required-tool contracts."""

from __future__ import annotations

from langgraph_system_generator.generator.tool_contract import ToolDataContract

RUNTIME_HELPER = '''def _lnf_validate_tool_fields(value, fields, label):
    """Fail closed when tool data is absent or violates the declared type."""
    import math

    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    for key, kind in fields.items():
        if key not in value:
            raise ValueError(f"{label} is missing required field {key}")
        item = value[key]
        valid = {
            "string": lambda x: isinstance(x, str),
            "integer": lambda x: type(x) is int,
            "number": lambda x: type(x) in (int, float) and math.isfinite(x),
            "boolean": lambda x: type(x) is bool,
            "object": lambda x: isinstance(x, dict),
            "array": lambda x: isinstance(x, list),
        }[kind](item)
        if not valid:
            raise ValueError(f"{label} field {key} must be {kind}")
'''


def required_tool_node_code(contract: ToolDataContract, tool_id: str) -> str:
    """Render an explicit call, validation, and state-write for one tool node."""
    tool = next(item for item in contract.tools if item.tool_id == tool_id)
    optional_ids = {item.tool_id for item in contract.tools if not item.required}
    input_bindings = {}
    output_bindings = {}
    for mapping in contract.mappings:
        source, target = mapping.source, mapping.target
        if target.kind == "tool" and target.tool_id == tool_id:
            input_bindings[target.field] = (
                source.field if source.kind == "state" else mapping.state_field
            )
        if source.kind == "tool" and source.tool_id == tool_id:
            if target.kind == "tool" and target.tool_id in optional_ids:
                continue
            state_field = (
                target.field if target.kind == "state" else mapping.state_field
            )
            output_bindings[state_field] = source.field
    argument_entries = ", ".join(
        f"{name!r}: state[{state_field!r}]"
        for name, state_field in input_bindings.items()
    )
    output_entries = ", ".join(
        f"{state_field!r}: result[{name!r}]"
        for state_field, name in output_bindings.items()
    )
    invocation = "result = bound_tool.invoke(arguments)"
    if tool.execution_path == "tool_node":
        invocation = """import json
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.prebuilt import ToolNode

    request = HumanMessage(content="Call the bound tool with exactly these JSON arguments: " + json.dumps(arguments))
    response = make_llm().bind_tools([bound_tool]).invoke([request])
    calls = response.tool_calls if isinstance(response, AIMessage) else []
    if len(calls) != 1 or calls[0].get("name") != bound_tool.name or calls[0].get("args") != arguments or not calls[0].get("id"):
        raise ValueError("The model did not request the required tool with the declared arguments")
    messages = ToolNode([bound_tool], handle_tool_errors=False).invoke({"messages": [response]})["messages"]
    if len(messages) != 1 or messages[0].tool_call_id != calls[0]["id"] or getattr(messages[0], "status", "success") == "error":
        raise ValueError("Required tool execution did not return its matching result")
    content = messages[0].content
    result = json.loads(content) if isinstance(content, str) else content"""
    return f'''def {tool.node.lower()}_node(state: WorkflowState) -> dict:
    """Execute the explicitly mapped required tool and return partial state."""
    arguments = {{{argument_entries}}}
    _lnf_validate_tool_fields(arguments, {tool.inputs!r}, "tool input")
    bound_tool = TOOLS_BY_ID[{tool.tool_id!r}]
    {invocation}
    _lnf_validate_tool_fields(result, {tool.outputs!r}, "tool output")
    return {{{output_entries}}}
'''


def required_state_consumer_code(contract: ToolDataContract, node: str) -> str:
    """Present only the state fields explicitly assigned to this consumer."""
    fields = sorted(
        {
            mapping.target.field
            for mapping in contract.mappings
            if mapping.consumer_node == node
            and mapping.source.kind == "tool"
            and mapping.target.kind == "state"
        }
    )
    entries = ", ".join(f"{field!r}: state[{field!r}]" for field in fields)
    return f'''def {node}_node(state: WorkflowState) -> dict:
    """Present explicitly mapped tool outputs without inferring their meaning."""
    import json

    rendered = json.dumps({{{entries}}}, ensure_ascii=False, sort_keys=True)
    return {{"final_output": rendered, "results": {{{node!r}: rendered}}}}
'''
