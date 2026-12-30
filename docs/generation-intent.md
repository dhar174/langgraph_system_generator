# Generation intent sidecar

The intake stage produces an optional `generation_intent` snapshot alongside the
existing `constraints` and `requirements_feedback`. It records the deliverable
and the intended behavior of the generated application separately. Its
free-text interpretation remains advisory. A narrow admission check compares
the runtime category declared by the selector and designer with intake.

The schema is `1.0`. A stable `intent_id` identifies the normalized snapshot.
It includes an artifact kind, a runtime classification and objective, inputs,
outputs, explicit constraints, required capabilities, success scenarios,
runtime credential need, requested architecture and inferred strategy. Each
fact carries an `explicit`, `assumed`, `ambiguous`, `unknown` or `unavailable`
status. Known facts can carry a role and one-based turn index; the source contains
no conversation text. An explicit request option has `request_option` provenance.
The runtime credential need is `required`, `not_required` or unknown and does
not describe the credentials used by the generator's model provider.

Values are bounded to 300 characters with an explicit truncation marker; each
list contains at most 12 items. Invalid model intent is discarded independently
of the existing constraint parse, and unextracted fields remain unavailable.
The deterministic offline normalizer makes only narrow interpretations and marks
assumptions; for example it distinguishes an application notebook for a budget
from an assistant that generates notebooks. Quoted, negated and conflicting
wording is handled conservatively. It does not infer other missing requirements.
A separate request summary provides a labeled baseline for intent while dialog
user turns take precedence; the summary is never inserted as a user dialog turn.
An extracted explicit fact must match its cited user text, or it is downgraded.
Credential claims require narrowly recognized runtime-specific wording.

Intake is the only graph-stage writer. Architecture selection reads the snapshot
before the context pack is built. Graph design, tool planning, notebook
composition and the advisory QA context receive the same snapshot. The first
static QA report also records only the intent ID, version and classification as
context; this does not change the check's disposition. The CLI's
standalone stub and the fixed operation-router shortcut use the same normalizer.
Request-scoped architecture overrides remain authoritative and are recorded
separately from inferred strategy.

Outer and CLI/API artifact manifests and serialized results expose only a
categorical projection: version, ID, extraction and runtime classifications,
status, source, truncation, list counts and narrowly allowlisted kind/credential
values. Free-text values and message bodies are not copied into this added
projection. Existing prompt and other legacy fields retain their established
contract and should be handled accordingly. The transient in-graph sidecar
sanitizes recognized credential patterns, but it must not be treated as a
secret store or as a replacement for access controls.

## Runtime objective admission


The model proposes a primary runtime output for a known intake category after
the graph topology is validated. The proposal names a declared state field and
a producer node reachable from the graph entry. It distinguishes an
application result from a notebook produced by an authoring workflow.
A missing or invalid proposal raises `GenerationError` with `status_code=422`
and `code="runtime_objective_unverified"` before tooling or composition
(`cli` `--mode stub` skips admission via `_build_stub_result`). Surface mapping:

- Sync `POST /generate` returns HTTP `422` with the error payload in `detail`.
- `POST /generate-async` returns HTTP `200`, and ephemeral `GET /stream/{job_id}`
  emits an SSE `error` event with `code` and `details.status_code=422`.
- Durable jobs treat `422` as a permanent `FAILED` outcome without retries (per
  `docs/durable-worker.md`, matching `required_tool_graph_invalid`) and emit
  sanitized `code="generation_failed"`.
- The CLI prints the message and hint to stdout (without `code`) and exits `1`.

A model's runtime label alone cannot admit the graph. A missing contract on a
fallback design is also unverified for a known runtime. When `intent` is present
with `runtime_kind != "unknown"` and the proposal is valid, a disagreement
between its own runtime declaration and output kind raises `GenerationError`
with `status_code=422` and `code="runtime_output_contract_conflict"`. A
request-scoped architecture override still chooses the pattern.

Intake and stage classifications are interpretations. Even when the
objective fact quotes the user, the separate category may be inferred.
Feedback records category agreement, disagreement or missing evidence as
`not_evaluated` for semantic correspondence. The validated output
references are retained in workflow design and graph-design feedback.
A reference to a reachable producer does not establish that its generated
code writes the field, or that the resulting value satisfies the user.
