# Required tool data contracts

Graph designs can carry an optional `tool_data_contract` in addition to the
existing `tool_reachability` metadata. The contract is versioned and applies
only to entries explicitly marked `required: true`. Existing notebooks and
optional or demo tools do not become required merely because a node lists them
in `required_tools`.

Each required tool declares its canonical registry ID, its graph node and
execution path (`deterministic_node` or `tool_node`), plus exact typed input
and output field names. Every required input has exactly one explicit source;
every required output has an explicit consumer. Endpoints refer to a state
field or to a tool field. A tool-to-tool mapping also names the intermediate
`state_field` that carries the value. All contract state fields must also
appear in the graph's `state_schema`. Supported primitive field types are
`string`, `integer`, `number`, `boolean`, `object`, and `array`; an integer
producer may feed a number consumer. Names are not inferred or aliased.
Units and time frequencies are not represented by these primitive types; the
contract cannot infer or convert undeclared units or frequencies.
Contract fields use their own lowercase state names: existing pattern-owned
control, output, and reducer fields are reserved. When another tool produces a
field, map that producer directly instead of treating the field as an
independent initial-state source.

For example, the following fragment maps the output of `data_processor` to the
input of `schema_validator` without assuming the field names are identical:

```json
{
  "schema_version": 1,
  "state_fields": {"processed_income": "number"},
  "tools": [
    {"tool_id": "data_processor", "node": "calculate", "required": true,
     "execution_path": "deterministic_node", "inputs": {"income": "number"},
     "outputs": {"monthly_income": "number"}},
    {"tool_id": "schema_validator", "node": "validate", "required": true,
     "execution_path": "deterministic_node", "inputs": {"total_income": "number"},
     "outputs": {"valid": "boolean"}}
  ],
  "mappings": [
    {"from": {"kind": "tool", "tool_id": "data_processor", "field": "monthly_income"},
     "to": {"kind": "tool", "tool_id": "schema_validator", "field": "total_income"},
     "state_field": "processed_income"}
  ]
}
```

This is a fragment: a complete contract must also map the processor input and
validator output, declare their state fields, and identify the same tool nodes
and paths in graph reachability metadata. A required tool cannot depend on an
optional producer or use an optional consumer as its only required output path.
Every required tool-to-tool mapping requires the producer to run before its
consumer. Static QA checks that the emitted path cannot bypass the producer
and that intermediate nodes preserve the mapped values.
An additional optional consumer does not block an otherwise valid required path.
Invalid required bindings or incompatible mappings fail with structured
planning evidence before notebook composition. Unsupported optional-only
contracts remain advisory. A malformed optional consumer is omitted with an
advisory only when its ID is unique and no mapping uses it as a producer.
Missing or ambiguous required flags, duplicate IDs, and malformed optional
producers remain blocking rather than being silently discarded.

The composer binds each required tool by canonical ID and emits a node that
checks input and output field types and writes only explicitly mapped state.
The `tool_node` form binds the declared tool to the configured model, sends the
declared input arguments to that model, and invokes a LangGraph `ToolNode` only
when the model requests that tool with the exact arguments. A mismatched call or
result raises an error. This does not change endpoint or credential policy.

A required tool-to-state mapping can opt in to a generated result presenter by
declaring `consumer_node`, for example:

```json
{"from": {"kind": "tool", "tool_id": "schema_validator", "field": "valid"},
 "to": {"kind": "state", "field": "validated"}, "consumer_node": "result"}
```

That named node must be downstream of the producer and cannot be reached by
bypassing it; it cannot be a router, terminal, or required tool node. The
generated consumer presents exactly its explicitly mapped state fields as a
JSON string in `final_output` and in its `results` entry, including false
validation values without interpreting them as success. Existing mappings
without `consumer_node` retain their previous requirement for a proven
downstream read. Static QA currently requires a single, non-reentrant emitted
path from each producer to the generated consumer. Intermediate nodes must be
exact required-tool wrappers or undecorated, unmodified nodes returning empty
updates. After the consumer, the single path through the terminal must consist
of undecorated, unmodified empty-update nodes. Conditional routes must use a
declared source and a verifiable scalar-label callback. Nested graph mutations,
extra or unresolved routes, and overwritten or rebound handlers remain
unproven and block qualification.

Static QA checks the final candidate's declared types, tool binding, node
registration, emitted graph paths, mapped dataflow, and a downstream read of
tool outputs mapped to state. It recognizes a deliberately narrow subset of
tool return expressions; other valid Python can remain unproven and be reported
as blocking until a verifiable implementation is supplied. QA does not prove
the correctness of the tool's domain logic, all conditional paths, provider
behavior, or full notebook execution. No automatic mapping repair is attempted.
The manifest distinguishes static structural evidence from execution, and does
not promote a report belonging to a different candidate.

LangChain references: [Tools](https://docs.langchain.com/oss/python/langchain/tools)
and [Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api).
