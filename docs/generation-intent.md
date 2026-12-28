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

A stage declares whether the proposed runtime is an ordinary application or
an assistant that authors notebooks. If a known declaration contradicts a
known intake category, generation ends with HTTP 422 and
`runtime_objective_conflict` before tooling or notebook composition. The
diagnostic gives the phase, intent ID and the two categories. A request-scoped
architecture override still chooses the pattern. The proposed graph must pass
the same runtime category comparison.

Stage feedback records `aligned` when both declarations agree and
`not_evaluated` when intake or the stage cannot supply a category. A
deterministic fallback does not inherit a discarded design's alignment.
Agreement compares categories only. Task-specific inputs, outputs and behavior
require separate evidence.
