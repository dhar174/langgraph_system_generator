# langgraph_system_generator

Prompt -> full agentic system. LangGraph System Generator, also called LNF,
turns a natural-language request into runnable LangGraph notebook artifacts,
exports, and structured QA feedback.

![LangGraph system generator workflow graphic](docs/langgraph_meta.png "LangGraph meta")

## Features

- **CLI, API, and web UI**: Generate from `lnf`, FastAPI, or the browser UI.
- **Offline-friendly stub mode**: Produce deterministic scaffold artifacts
  without API keys.
- **Live generation mode**: Use an OpenAI-compatible model for requirements,
  architecture, graph, tool, and notebook generation.
- **Registry-backed planning**: Architecture, graph design, tool planning,
  notebook composition, and QA/repair stages expose structured feedback.
- **Truthful graph and artifact contracts**: Manifests carry graph/schema
  exports, actual serialized notebook cell counts, artifact availability, and
  QA validation scope details.
- **Portable notebooks**: Generated notebooks target local Jupyter and Google
  Colab.
- **Private durable worker adapters**: Optional Cloud Tasks, Firestore and GCS
  execution/recovery foundation; [B2 runbook](docs/durable-worker.md). Public
  durable API integration is implemented; activation remains gated on real-cloud
  qualification and owner acceptance. See the [rollout gates](docs/durable-api-rollout.md).
- **Multi-format export**: Write IPYNB, HTML, Markdown, DOCX, ZIP, and optional
  PDF outputs.

## Quickstart

Generation results include a versioned `generation_outcome` describing pipeline
completion, produced artifacts, static QA, trusted environment smoke, generated
execution and usability independently. `completed` / `no_known_blockers` do not
mean functional verification. Ordinary generation writes v1 with generated-notebook
execution `not_run`; the offline stub shortcut also leaves static QA `not_run` and usability `unknown`.

CLI exit codes are **0** for completed, advisory or unverified artifact results,
**2** for blocked diagnostic results, and **1** for failures without a returned
artifact result. Diagnostic paths remain available with exit 2. API `success:true`
and durable job `completed` indicate a returned/committed result, including
diagnostic results; inspect `generation_outcome` for quality. Legacy manifests
remain readable with limited qualification. See the
[generation outcome contract](docs/generation-outcomes.md) for fields, candidate
provenance, compatibility and validation limits.

The repository also provides a separate, offline
[generated-notebook behavioral evaluation harness](docs/generated-notebook-evaluation.md)
for trusted router, supervisor and chatbot/tool fixtures. Its execution receipts
remain separate from ordinary generation. Add `--qualify-outcomes` to the
repository evaluation command to produce candidate-bound version-2 outcomes in
new local evaluated bundles. Original exports remain unchanged; normal CLI/API
generation does not execute notebooks. See the linked guide for exact scope and
isolation limitations. These three controlled fixture families do not verify
arbitrary prompts, live providers or general requirements fidelity. Local v2
evidence is not an automatically accepted cloud attestation. Durable adapters and
Firestore emulator qualification do not establish live GCP deployment acceptance.
The [current v1.1 plan and acceptance matrix](plans/current-plan.md) track the
remaining work.

1. Create a Python `3.10+` virtual environment and install the package:

   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   pip install -e ".[full]"
   ```

   Install profiles:

   - `pip install -e .` installs the core Python package/config/types only.
   - `pip install -e ".[api]"` installs the FastAPI/web server.
   - `pip install -e ".[full]"` installs notebook generation, export, and live-mode dependencies.
   - `pip install -e ".[full,dev]"` installs contributor/test tooling.
   - `pip install -e ".[api,full,gcp]"` adds optional private worker cloud SDKs;
     imports remain local and credential-free.

2. Copy `.env.example` to `.env` and add credentials when you need live mode:

   ```bash
   cp .env.example .env
   ```

   Stub mode does not need provider credentials. Live mode requires
   `OPENAI_API_KEY` for the official provider. Custom providers require their own
   credentials; hosted API endpoints must be administrator-registered. See
   [LLM endpoint security](docs/llm-endpoint-security.md) for configuration and migration.

3. Optionally build the vector index from cached docs:

   ```bash
   lnf build-index --cache ./data/cached_docs --store ./data/vector_store
   ```

   The default index build uses local fake embeddings for offline testing. Add
   `--use-openai` when `OPENAI_API_KEY` is configured and you want OpenAI-backed
   semantic retrieval.

4. Generate your first system:

   ```bash
   lnf generate "Create a router-based customer support chatbot" \
     --output ./output/demo \
     --mode stub
   ```

5. Run the test suite when developing:

   ```bash
   python -m pytest --asyncio-mode=auto
   ```

## Optional Requirements/Domain Fidelity Review

Operators can set `LNF_SPECIALIST_QA_MODE=advisory` for one semantic review of the
final candidate after deterministic QA/repair. The default is `off`; stub mode
never constructs a reviewer or client. There is no request field or UI toggle.
Configure a separate durable worker independently of the API process.

The reviewer compares the original request, requirements, candidate cells and
supplied context/docs. Accepted concerns are evidence-referenced warning reports
with `stage=semantic` and `repairable=false`. They cannot trigger repair, block
packaging or cause a durable retry. `qa_summary.semantic_review` distinguishes
reviewed, skipped, unavailable, invalid response and incomplete review. No findings
means the model reported no concerns; requirements remain unverified. Absent docs
mean docs alignment was not assessed. Ordinary execution remains `not_run`.

One call, zero retries, a 30-second review deadline, <=48,000 input characters
including instructions/schema, <=2048 output tokens (or a lower request cap), and
at most eight findings bound this review. Oversized candidates abstain without
dropping executable cells. These are review-call controls, not generation-wide
spending enforcement. Durable re-execution can make a fresh review call.
See [ADR 0003](docs/adr/0003-advisory-requirements-reviewer.md) for evidence limits,
redaction and later blocking/repair gates. The offline labelled corpus tests
contracts and plumbing; no live reviewer accuracy improvement is claimed.

## Usage And Cost Management

LNF does not enforce a per-generation monetary or aggregate token budget.
`DEFAULT_BUDGET_TOKENS` / `settings.default_budget_tokens` is reserved and
unenforced in the generation path. Issue [#383](https://github.com/dhar174/langgraph_system_generator/issues/383)
remains open and deferred by Charles's 2026-10-23 decision; it is not a v1.1
release blocker or a prerequisite for the advisory reviewer in #334 or the
controlled quality comparisons in #129. No usage collector, pricing engine or
general token ledger is supplied by this reconciliation.

Use the provider account's supported spending controls, quotas and alerts as an
interim operating measure. Check which controls that provider actually enforces:

- **Spend alerts** notify an operator; they do not stop requests.
- **Enforced spending limits**, where supported and enabled, apply to the
  provider's account/project scope and period. Enforcement may lag; do not assume
  zero overrun or universal availability.
- **Request/token rate limits** restrict throughput over time, rather than the
  total cost of one generation.
- **Per-call output limits** constrain one response, rather than input usage,
  multiple stages, retries or the full generation's cost.

For example, OpenAI currently documents optional organization/project monthly
hard spend limits separately from alerts, with non-instantaneous enforcement and
possible excess usage. See [OpenAI spend controls](https://developers.openai.com/api/docs/guides/spend-limits)
and [rate limits](https://developers.openai.com/api/docs/guides/rate-limits)
(retrieved 2026-10-23). Verify the active account's settings; an account-wide
monthly limit is not an LNF per-generation cap.

Hosted users normally consume the operator's configured provider account.
Personal provider-account limits do not protect that account: the hosted API has
no supported user BYOK flow. Generated notebooks use their runner's credentials
separately. Existing repair/iteration, timeout, concurrency, worker-attempt and
cancellation limits remain required; deferring accounting does not authorize
unbounded calls. This documentation changes no provider settings.

## How It Works

LNF uses a staged outer LangGraph workflow to turn a prompt into notebook
artifacts.

```mermaid
graph LR
    Prompt[Prompt] --> Requirements[Requirements]
    Requirements --> RAG[RAG]
    RAG --> Architecture[Architecture Select]
    Architecture --> Plan[Plan]
    Plan --> Generate[Generate]
    Generate --> QA[QA / Repair]
    QA --> Export[Export]
```

Pipeline stages:

1. **Prompt**: The CLI, API, or web UI collects request options.
2. **Requirements**: `RequirementsAnalyst` extracts typed constraints plus
    advisory feedback.
3. **RAG**: `DocsRetriever` provides cached LangChain/LangGraph context.
4. **Architecture**: `ArchitectureSelector` chooses `router`, `subagents`,
   `hybrid`, or `autoagent`; explicit opt-in requests can select the
   experimental `deepagents` architecture.
5. **Plan**: `GraphDesigner` and `ToolchainEngineer` turn the selected
   architecture into a typed workflow design, graph exports, tool plan, and
   planning feedback.
6. **Generate**: `NotebookComposer` builds cells, a dependency plan, fallback
   feedback, and a graph overview section.
7. **QA / Repair**: Static/runtime QA validate the notebook; deterministic
   registry-backed repair runs only when needed and records rollback/no-op
   outcomes.
8. **Export**: The CLI/API export layer writes notebook artifacts and a manifest
   with structured feedback and warnings.

The same pipeline powers all three entry points:

- **CLI** for local generation and index building.
- **FastAPI + web UI** for browser-based generation and downloads.
- **Python package imports** for reuse in scripts and tests.

For stage-by-stage state details, fallback behavior, and repair-loop semantics,
see [docs/wiki/Architecture-Deep-Dive.md](docs/wiki/Architecture-Deep-Dive.md).
For developer-focused onboarding and extension notes, see
[docs/wiki/Developer-Onboarding.md](docs/wiki/Developer-Onboarding.md).
For runnable and text-only workflow examples, see
[examples/cross-cutting-workflows.md](examples/cross-cutting-workflows.md).
For maintainer-focused repository visualizations, including the generator
stage/state map and generated package/module/env snapshots, see
[docs/diagrams/README.md](docs/diagrams/README.md).

## CLI

Generate artifacts:

```bash
# Stub mode, no API key required
lnf generate "Create a router-based chatbot" --output ./output/demo --mode stub

# Force an architecture
lnf generate "Create an autonomous planning assistant" \
  --mode stub \
  --agent-type autoagent

# Opt into the experimental Deep Agents architecture
lnf generate "Create a Deep Agents research assistant" \
  --mode stub \
  --agent-type deepagents

# Select output formats. Default: ipynb html markdown docx zip
lnf generate "Create a chatbot" \
  --output ./output/demo \
  --formats ipynb html markdown docx zip

# Increase CLI verbosity for debugging/tracing fallback/error behavior
lnf --log-level DEBUG generate "Create a router-based chatbot" \
  --output ./output/debug
```

Pass `--mode live` to `lnf generate` when you have `OPENAI_API_KEY` configured and want to invoke the full generator graph.

Use the prompt `Create a credential-free router for operation kg_to_g.` for the
built-in units router. It accepts `operation` and `kilograms`, reports an error
for unknown operations, and runs with preinstalled LangGraph and no network
access. Requests that add requirements outside this recipe receive an
unsupported-requirements error.

For API and CLI default verbosity, set `LNF_LOG_LEVEL` (or `LOG_LEVEL`) to one of:
`TRACE`, `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`.

Build the docs index:

```bash
# Offline test index
lnf build-index

# OpenAI-backed semantic index
lnf build-index --use-openai
```

CLI generation supports `--model`, `--custom-endpoint`, `--reasoning-effort`,
and `--max-tokens`. Use the API for a `temperature` override. Hosted
custom endpoints require administrator registration; local endpoints require a
dedicated credential or explicit loopback no-auth. See
[LLM endpoint security](docs/llm-endpoint-security.md).

## Expected Outputs And Feedback

Successful generations can include:

- `manifest.json`: Generation metadata, structured feedback, warnings, and
  per-format export status.
- `notebook_plan.json`: Notebook planning metadata.
- `generated_cells.json`: Raw cell specifications.
- `notebook.ipynb`: Runnable Jupyter/Colab notebook.
- `notebook.html`: HTML export.
- `notebook.md`: Markdown export.
- `notebook.docx`: Word document export.
- `notebook.pdf`: Optional PDF export.
- `notebook_bundle.zip`: Bundle with the notebook, requested exports, and JSON
  artifacts.

The manifest includes advisory fields such as `requirements_feedback`,
`architecture_feedback`, `graph_design_feedback`, `graph_exports`,
`tool_planning_feedback`, `generation_context_pack`,
`notebook_composition_feedback`,
`notebook_dependency_plan`, `qa_repair_feedback`, `qa_reports`, and
`qa_summary`. It also distinguishes final serialized notebook cells from raw
generated cell specs through `cell_count`, `cell_count_source`, and
`generated_cell_spec_count`, and records file availability through
`artifact_contract`. These are response/output fields, not new request fields.

Use `manifest.json` as the primary summary for:

- the selected architecture and generation mode
- export success or failure per artifact
- warning surfaces and fallback paths
- the docs, registry, notebook-contract, and QA context made available to the
  generation stages
- repair attempt history, QA findings, and next-step hints
- exact QA advisory details, severity classification, and whether artifacts
  remain usable
- artifact paths and ZIP members, including which standalone paths can be
  downloaded through `GET /artifacts`

## API And Web UI

Start the FastAPI server:

```bash
uvicorn langgraph_system_generator.api.server:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` for the web UI.

REST endpoints:

- `GET /`: Web interface.
- `GET /health`: Health check.
- `POST /generate`: Synchronous generation.
- `POST /generate-async`: Start an async generation job.
- `GET /stream/{job_id}`: Server-Sent Events progress stream. Supports
  `Last-Event-ID` replay.
- `GET /jobs/{job_id}`: Process-local execution status (`durable: false`).
- `GET /jobs/{job_id}/result`: Retained completed result referenced by compact
  SSE completion events.
- `GET /artifacts?run_id=...&artifact=...`: Download a registered API-generated
  artifact using the URL returned in `artifact_contract`. Raw filesystem paths
  do not authorize downloads.

API generations reserve distinct server-assigned output namespaces beneath the
requested `output_dir` parent. CLI and direct package output paths are unchanged.
Jobs, events and download references are **ephemeral and process-local**. Active
jobs have owned tasks and explicit terminal states; completed records default to
five-minute retention and artifacts to fifteen minutes. SSE history is bounded,
replays by event ID and reports omissions. Stream disconnects do not cancel jobs.
Restart or instance replacement can lose all local state; another instance cannot
resume a job. Completion preserves existing artifact QA semantics.

Hosted use supports a trusted single operator/admin boundary, with no per-user
ownership guarantee. On Cloud Run, generation and artifact access fail closed
until `LNF_API_ACCESS_MODE=single-operator` is explicitly configured after reviewing
IAP access. Background admission defaults off; the browser uses request-bound
generation in that mode. Local SSE generation remains available. Optional hosted
background execution needs explicit CPU/billing review and still provides no
durability. See the [operational runbook](docs/WEB_DEPLOYMENT.md) for status,
retention, migration, deployment settings and remaining Phase B work under #380.

Example:

```bash
curl -X POST http://localhost:8000/generate \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "Create a customer support chatbot with routing",
    "mode": "stub",
    "output_dir": "./output/my_system",
    "formats": ["ipynb", "html", "markdown", "docx", "zip"]
  }'
```

Request fields are `prompt`, `messages`, `mode`, `output_dir`, `formats`,
`model`, `custom_endpoint`, `temperature`, `max_tokens`, `reasoning_effort`, and `agent_type`.
Use `prompt` for the legacy single-turn request shape. Use `messages` for an
iterative requirements dialog; when `prompt` is omitted, the API derives the
generation prompt from the latest user message.

Current API request model snapshot:

```mermaid
classDiagram
  class GenerationRequest {
    prompt : Optional[str]
    messages : Optional[list[DialogMessage]]
    mode : Optional[GenerationMode]
    output_dir : Optional[str]
    formats : Optional[list[str]]
    model : Optional[str]
    custom_endpoint : Optional[str]
    temperature : Optional[float]
    max_tokens : Optional[int]
    reasoning_effort : Optional[str]
    agent_type : Optional[str]
  }
  class DialogMessage {
    role : Literal["system", "user", "assistant"]
    content : str
  }
```

The web UI loads OpenAI model choices from the server's `/model-capabilities`
registry: `gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, and `gpt-6-luna`.
The server default remains configurable with `DEFAULT_MODEL`; an exact unlisted
model ID can still be entered. For these four OpenAI models, optional
`reasoning_effort` supports `low`, `medium`, `high`, `xhigh`, and `max`; Terra
and Luna also support `none`. Omission keeps Luna at Notebook Foundry's `low`
setting and leaves the others at the provider default. Explicit `none` is distinct
from omission.

Optional `max_tokens` / `--max-tokens` limits each generation model response,
including reasoning tokens. The four profiles allow up to 128000; HTTP and
durable requests for other models retain their 32768 limit. An omitted value
uses the provider default. Generated notebooks have separate runtime settings.
Set `LNF_NOTEBOOK_MODEL` and `LNF_NOTEBOOK_REASONING_EFFORT` to override their
runtime defaults. See the official [model
catalog](https://developers.openai.com/api/docs/models) and [reasoning
guide](https://developers.openai.com/api/docs/guides/reasoning).

## Deploy to Google Cloud Run

This repository includes `.github/workflows/deploy-cloud-run.yml` to deploy the
containerized FastAPI app to Google Cloud Run on every push to `main`.

The deployment uses **direct Cloud Run Identity-Aware Proxy (IAP)** rather than
an external HTTPS load balancer or public endpoints:
- The Cloud Run service remains private (`--no-allow-unauthenticated`).
- The Cloud Run Invoker IAM check remains enabled.
- End-user browser traffic goes directly to the service URL and authenticates
  via Google/IAP sign-in instead of requiring `gcloud run services proxy`.
- Post-deploy CI `/health` verification authenticates keylessly through IAP using
  a short-lived service-account-signed JWT minted via the IAM Service Account
  Credentials API. No service-account JSON key is required.

### 1) Configure GitHub repository variables

Add these **Repository Variables** in GitHub:

- `GCP_PROJECT_ID`: Your Google Cloud project ID.
- `GCP_REGION`: Cloud Run + Artifact Registry region (for example `us-central1`).
- `GCP_CLOUD_RUN_SERVICE`: Cloud Run service name to deploy.
- `GCP_ARTIFACT_REGISTRY_REPOSITORY`: Artifact Registry Docker repository name.
- `GCP_OPENAI_API_KEY_SECRET`: Secret Manager secret name to mount as
  `OPENAI_API_KEY` for live mode, for example `OPENAI_API_KEY`.

`GCP_OPENAI_API_KEY_SECRET` is a required deployment variable. The workflow
fails during configuration validation when it is missing, even if a specific
deployment will only use stub mode, because the production Cloud Run service is
intended to support both stub and live generation without a separate redeploy.
Use a Secret Manager secret with the expected name instead of a GitHub
`OPENAI_API_KEY` secret.

### 2) Configure GitHub repository secrets

Add these **Repository Secrets** in GitHub:

- `GCP_WORKLOAD_IDENTITY_PROVIDER`: Full Workload Identity Provider resource,
  for example:
  `projects/123456789/locations/global/workloadIdentityPools/github/providers/my-provider`
- `GCP_SERVICE_ACCOUNT`: Service account email used by GitHub Actions, for
  example `github-actions-deployer@my-project.iam.gserviceaccount.com`

### 3) One-time direct IAP and IAM prerequisites

Before the first deployment, complete these one-time configuration steps in Google Cloud.
The deployment workflow does not attempt to recreate or mutate these project-wide IAM
bindings on every run.

#### A. Set environment variables for configuration

```bash
PROJECT_ID="your-gcp-project-id"        # e.g., vars.GCP_PROJECT_ID
REGION="your-cloud-run-region"          # e.g., vars.GCP_REGION
SERVICE="your-cloud-run-service"        # e.g., vars.GCP_CLOUD_RUN_SERVICE
DEPLOY_SA="your-deploy-sa@..."          # e.g., secrets.GCP_SERVICE_ACCOUNT
```

> [!NOTE]
> Example current deployment context:
> - `PROJECT_ID`: `llm-text-adventure-464222`
> - `REGION`: `us-west1`
> - `SERVICE`: `langgraph-system-generator`
> - `DEPLOY_SA`: `github-cloudrun-deployer@llm-text-adventure-464222.iam.gserviceaccount.com`

#### B. Enable required Google Cloud APIs

Direct IAP requires `iap.googleapis.com`, and keyless CI JWT signing requires
`iamcredentials.googleapis.com`:

```bash
gcloud services enable \
  iap.googleapis.com \
  iamcredentials.googleapis.com \
  --project="$PROJECT_ID"
```

#### C. Create the IAP service agent

Create the project's IAP service identity. Some Google Cloud SDK versions
(such as in Cloud Shell) may require the `beta` track:

```bash
# Preferred / current form where available:
gcloud services identity create \
  --service=iap.googleapis.com \
  --project="$PROJECT_ID"

# Fallback observed on some Cloud Shell SDK versions if the above reports "Invalid choice: 'identity'":
gcloud beta services identity create \
  --service=iap.googleapis.com \
  --project="$PROJECT_ID"
```

#### D. Enable direct IAP on the Cloud Run service

Enable direct IAP on the service while preserving private access:

```bash
gcloud run services update "$SERVICE" \
  --region="$REGION" \
  --iap \
  --no-allow-unauthenticated \
  --project="$PROJECT_ID"
```

#### E. Grant the IAP service agent backend Invoker permission

The IAP service agent (`service-PROJECT_NUMBER@gcp-sa-iap.iam.gserviceaccount.com`)
must have `roles/run.invoker` on the Cloud Run service so IAP can invoke the backend
container after user authentication:

```bash
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" \
  --format='value(projectNumber)')"

gcloud run services add-iam-policy-binding "$SERVICE" \
  --region="$REGION" \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
  --role="roles/run.invoker" \
  --project="$PROJECT_ID"
```

#### F. Grant human browser users IAP access

Authorized users require `roles/iap.httpsResourceAccessor` on the IAP-protected
Cloud Run resource to access the web UI:

```bash
gcloud iap web add-iam-policy-binding \
  --member="user:USER_EMAIL" \
  --role="roles/iap.httpsResourceAccessor" \
  --region="$REGION" \
  --resource-type="cloud-run" \
  --service="$SERVICE" \
  --project="$PROJECT_ID"
```

Browser users can simply navigate to the normal `*.run.app` service URL and will be
redirected through Google sign-in/IAP instead of using `gcloud run services proxy`.

> [!IMPORTANT]
> First-time IAP/OAuth configuration (such as the OAuth consent screen and OAuth brand)
> may need to be completed through the Google Cloud Console, particularly for projects
> outside a Google Cloud organization, and external/no-org users may require a custom
> OAuth client configured in the Console. Do not attempt to automate browser OAuth
> client creation in GitHub Actions.

#### G. Authorize the GitHub deployment service account for IAP and keyless JWT signing

For GitHub Actions post-deploy `/health` verification through IAP, the deployment service
account requires two specific permissions:
1. `roles/iap.httpsResourceAccessor` on the Cloud Run resource to traverse IAP.
2. `roles/iam.serviceAccountTokenCreator` on **itself** (scoped specifically to the deployer
   service account resource, not project-wide) so it can sign short-lived JWTs via IAM
   `signJwt`.

```bash
# Allow deployer service account to access the service through IAP
gcloud iap web add-iam-policy-binding \
  --member="serviceAccount:${DEPLOY_SA}" \
  --role="roles/iap.httpsResourceAccessor" \
  --region="$REGION" \
  --resource-type="cloud-run" \
  --service="$SERVICE" \
  --project="$PROJECT_ID"

# Allow deployer service account to sign JWTs for itself (keyless)
gcloud iam service-accounts add-iam-policy-binding "$DEPLOY_SA" \
  --member="serviceAccount:${DEPLOY_SA}" \
  --role="roles/iam.serviceAccountTokenCreator" \
  --project="$PROJECT_ID"
```

No service account private key or JSON key file is needed.

### 4) Grant the service account required deployment roles

At minimum, grant roles needed to push images and deploy Cloud Run:

- Artifact Registry write access (`roles/artifactregistry.writer`)
- Cloud Run admin/developer access (`roles/run.developer` or `roles/run.admin`)
- Service account user (`roles/iam.serviceAccountUser` for the Cloud Run runtime service account if needed)
- Secret Manager Secret Accessor (`roles/secretmanager.secretAccessor`) on the configured OpenAI key secret for the
  deploy identity and Cloud Run runtime service account.

Live mode in Cloud Run reads `OPENAI_API_KEY` from Google Secret Manager at
container startup. The workflow mounts the configured
`GCP_OPENAI_API_KEY_SECRET` as the runtime environment variable
`OPENAI_API_KEY`; it does not use the GitHub repository secret named
`OPENAI_API_KEY` for Cloud Run runtime credentials.

The deployment workflow sets the Cloud Run memory limit to `2Gi`. Live
generation can exceed the Cloud Run default of `512Mi` while loading the app,
running model-backed generation, and packaging notebook artifacts.

Phase A proposes request-based CPU, zero minimum instances, service/revision
maximum one, HTTP concurrency eight and a 300-second HTTP timeout. Generation
concurrency is separately capped at two with a 240-second cooperative deadline.
The repository variable `GCP_API_ACCESS_MODE` defaults to `disabled`; set it to
`single-operator` only after the owner reviews the IAP trust boundary. The browser
then uses request-bound generation. The workflow does not enable billable
background CPU or minimum instances. These are proposed workflow settings until
an owner deploys and verifies them; maximum one and session affinity do not make
jobs durable. Follow [the deployment runbook](docs/WEB_DEPLOYMENT.md) before
enabling hosted asynchronous execution.

### 5) Trigger deployment

- Push to `main` (automatic), or
- Run the **Deploy to Cloud Run** workflow manually from GitHub Actions.

### 6) Configure GitHub Actions environment protections (optional)

The deploy job targets the GitHub Actions environment `production`.

- If `production` has protection rules (required reviewers or wait timers),
  deployments pause until those checks are satisfied.
- If you want fully automatic deploys on push to `main`, keep `production`
  protections disabled or configured to auto-allow your workflow path.

Review or adjust this in **Settings → Environments → production**.

The workflow builds and pushes:

`$GCP_REGION-docker.pkg.dev/$GCP_PROJECT_ID/$GCP_ARTIFACT_REGISTRY_REPOSITORY/langgraph-system-generator:$GITHUB_SHA`

Then it deploys that image to `GCP_CLOUD_RUN_SERVICE` with direct IAP enabled
(`--port=8000 --memory=2Gi --iap --no-allow-unauthenticated`) and performs an
authenticated `/health` smoke check against the deployed Cloud Run URL. The health
check authenticates through IAP using a short-lived service-account-signed JWT
(scoped to `${SERVICE_URL}/*`) generated keylessly via the IAM Service Account
Credentials API (`gcloud iam service-accounts sign-jwt`). A failed health check fails
the GitHub Actions job so operators have an obvious signal that the deployed revision
needs investigation or rollback.

## Colab Usage

Generated notebooks are intended to run in local Jupyter and Google Colab.

1. Generate or download `notebook.ipynb`.
2. Upload it to Google Drive and open it in Colab.
3. Run the generated setup/install cell. It is built from the notebook
   dependency plan, so it only installs the packages the notebook needs.
4. Configure only the provider credentials referenced by the generated
   notebook, usually `OPENAI_API_KEY`.
5. Run the notebook top-to-bottom. Use `--mode stub` when you want an
   offline-friendly scaffold.

For details, see [docs/wiki/Colab-Usage.md](docs/wiki/Colab-Usage.md).

## Pattern Library

The generator-backed core patterns are:

- `RouterPattern`: Dynamic routing to specialized handlers.
- `SubagentsPattern`: Supervisor-based coordination of specialist workers.
- `HybridPattern`: Router plus worker/team composition.
- `AutoAgentPattern`: Planner/executor/critic-style autonomous workflow.
- `DeepAgentsPattern`: Experimental optional Deep Agents SDK harness using
  lazy `create_deep_agent(...)` imports and deterministic offline fallback.
- `CritiqueLoopPattern`: Iterative generation, critique, and revision.

See [docs/patterns.md](docs/patterns.md),
[docs/wiki/Pattern-Library-Guide.md](docs/wiki/Pattern-Library-Guide.md), and
the runnable examples under [examples/](examples/).

## Configuration

Common environment variables:

- `OPENAI_API_KEY`: OpenAI-compatible live-mode credentials.
- `ANTHROPIC_API_KEY`: Optional provider credential for generated notebooks that
  use Anthropic-backed tools.
- `LANGSMITH_API_KEY` and `LANGSMITH_PROJECT`: Optional tracing.
- `VECTOR_STORE_TYPE` and `VECTOR_STORE_PATH`: Retrieval index configuration.
- `DEFAULT_MODEL` selects the live model. On the official OpenAI endpoint,
  the four current profiles use Responses without sampling parameters; Luna
  defaults to low reasoning. Other model selections keep their existing configuration.
- `MAX_REPAIR_ATTEMPTS`: Bounded QA repair loop count.
- `LNF_OUTPUT_BASE`: Constrains production-facing output paths.
- `LNF_MAX_CONCURRENT_GENERATIONS`: Shared sync/async API generation concurrency.
- `LNF_API_ACCESS_MODE`: Hosted access acknowledgment; only `single-operator`
  enables hosted generation/job/artifact access.
- `LNF_EPHEMERAL_ASYNC_ENABLED`: Hosted background execution opt-in (false by
  default on Cloud Run); requires separately reviewed CPU/billing configuration.
- `LNF_JOB_TIMEOUT_SECONDS`: Cooperative API execution deadline (default 240).
- `LNF_MAX_TRACKED_JOBS`, `LNF_MAX_EVENTS_PER_JOB`, `LNF_MAX_JOB_EVENT_BYTES`:
  bounded process-local job/event retention controls.
- `LNF_COMPLETED_JOB_TTL_SECONDS`, `LNF_ARTIFACT_TTL_SECONDS`: Separate terminal
  job/event and artifact retention windows; see the deployment runbook.

Internal extension hooks accept JSON arrays or comma-separated module names:

- `GRAPH_DESIGNER_PLUGIN_MODULES`
- `NOTEBOOK_COMPOSER_PLUGIN_MODULES`
- `TOOLCHAIN_ENGINEER_PLUGIN_MODULES`
- `QA_REPAIR_PLUGIN_MODULES`

These hooks are internal-first extension points; they do not add public CLI/API
request fields.

## Extension Points

The generator keeps runtime extension hooks behind environment variables so the
public CLI/API contract stays stable:

| Surface | Environment variable | Expected registration function |
| --- | --- | --- |
| Graph design | `GRAPH_DESIGNER_PLUGIN_MODULES` | `register_graph_designers(registry)` |
| Notebook composition | `NOTEBOOK_COMPOSER_PLUGIN_MODULES` | `register_notebook_composer_builders(registry)` |
| Tool planning | `TOOLCHAIN_ENGINEER_PLUGIN_MODULES` | `register_toolchain_tools(registry)` |
| QA / repair | `QA_REPAIR_PLUGIN_MODULES` | `register_qa_repair_plugins(registry)` |

Each value can be a JSON array or a comma-separated list of dotted module
paths. These hooks extend internal registries; they do not create new request
fields or change the top-level `lnf generate` flags.

## Logging And Tracing

Use the built-in logging helpers for local debugging and CI runs:

- `LNF_LOG_LEVEL` or `LOG_LEVEL` sets the default log level.
- `lnf ... --log-level DEBUG` overrides logging for CLI runs.
- FastAPI uses the same shared logging configuration during server startup.
- `GET /stream/{job_id}` exposes progress events for async API generations.

For trace collection in live LangChain/LangGraph runs, set
`LANGSMITH_API_KEY` and `LANGSMITH_PROJECT`. The current LangSmith guidance for
LangGraph tracing is documented at
[Trace LangGraph applications](https://docs.langchain.com/langsmith/trace-with-langgraph).

## Developing Locally

Useful local commands:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -e ".[full,dev]"
python -m pytest tests/unit --asyncio-mode=auto -q
python -m pytest --asyncio-mode=auto
black src/ tests/
ruff check src/ tests/
mypy src/
```

Release-readiness checks:

```bash
# Local deterministic LangGraph release evaluation, no LangSmith upload
python scripts/run_release_eval.py --no-upload

# Isolated install matrix smoke tests for the documented package extras
RUN_PACKAGING_SMOKE=1 PACKAGING_SMOKE_SCENARIOS=minimal,api python -m pytest tests/integration/test_packaging_install_smoke.py -q
RUN_PACKAGING_SMOKE=1 PACKAGING_SMOKE_SCENARIOS=full python -m pytest tests/integration/test_packaging_install_smoke.py -q
```

When editing docs only, the narrowest useful validation is:

```bash
python -m pytest tests/unit/test_documentation_coverage.py -q
```

Use stub mode for the fastest local verification loop:

```bash
lnf generate "Create a router-based customer support chatbot" \
  --output ./output/docs-smoke \
  --mode stub
```

More docs:

- [Getting Started](docs/wiki/Getting-Started.md)
- [Architecture Deep Dive](docs/wiki/Architecture-Deep-Dive.md)
- [CLI and API Reference](docs/wiki/CLI-and-API-Reference.md)
- [Developer Onboarding](docs/wiki/Developer-Onboarding.md)
- [Colab Usage](docs/wiki/Colab-Usage.md)
- [Development Guide](docs/dev.md)
- [Repository Visualizations](docs/diagrams/README.md)
- [Changelog](CHANGELOG.md)
- [License](LICENSE)
