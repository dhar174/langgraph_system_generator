# CLI & API Reference

Complete reference for the LangGraph System Generator command-line interface and REST API.

## Command-Line Interface (CLI)

The `lnf` command provides access to all generation features from the terminal.

### Installation

The CLI is installed automatically with the package:

```bash
pip install -e ".[full]"
```

Verify installation:
```bash
lnf --help
```

### Commands

#### `lnf generate`

Generate a multi-agent system from a text prompt.

**Syntax:**
```bash
lnf generate PROMPT [OPTIONS]
```

**Arguments:**
- `PROMPT`: Natural language description of the desired system (required)

**Options:**

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `--output DIR` | path | `./output` | Output directory for artifacts |
| `--mode MODE` | choice | `stub` | Generation mode: `stub` or `live` |
| `--formats FORMAT [FORMAT ...]` | list | `ipynb html markdown docx zip` | Output formats: `ipynb`, `html`, `markdown`, `pdf`, `docx`, `zip` |
| `--agent-type TYPE` | string | auto | Architecture override: `router`, `subagents`, `hybrid`, `autoagent`, `deepagents` |

**Examples:**

Basic generation (stub mode):
```bash
lnf generate "Create a customer support chatbot" --output ./my_chatbot
```

Live generation:
```bash
lnf generate "Build a research assistant with multiple agents" \
  --output ./research_assistant \
  --mode live \
  --agent-type subagents
```

Experimental Deep Agents stub generation:
```bash
lnf generate "Build a Deep Agents research assistant" \
  --output ./deepagents_assistant \
  --mode stub \
  --agent-type deepagents
```

Specific formats only:
```bash
lnf generate "Create a data analyzer" \
  --output ./analyzer \
  --formats ipynb html
```

Use `--model`, `--custom-endpoint`, `--reasoning-effort`, and `--max-tokens`
for request-scoped model options. Use the API for `temperature` overrides.

#### `lnf build-index`

Build the FAISS vector index from cached documentation.

**Syntax:**
```bash
lnf build-index [OPTIONS]
```

**Options:**

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `--cache DIR` | path | `./data/cached_docs` | Cached documentation directory |
| `--store DIR` | path | `./data/vector_store` | Vector store output directory |
| `--use-openai` | flag | False | Use OpenAI embeddings instead of local fake embeddings |
| `--chunk-size INT` | int | `500` | Chunk size for document splitting |
| `--chunk-overlap INT` | int | `50` | Chunk overlap for document splitting |

**Examples:**

Build with OpenAI embeddings:
```bash
export OPENAI_API_KEY='sk-...'
lnf build-index --use-openai
```

Build with local fake embeddings (testing/default):
```bash
lnf build-index
```

Custom paths:
```bash
lnf build-index \
  --cache ./my_docs \
  --store ./my_vector_store
```

### Environment Variables

The CLI respects these environment variables:

| Variable | Purpose | Default |
|----------|---------|---------|
| `OPENAI_API_KEY` | OpenAI API authentication | None |
| `ANTHROPIC_API_KEY` | Anthropic API authentication | None |
| `LANGSMITH_API_KEY` | LangSmith tracing | None |
| `LANGSMITH_PROJECT` | LangSmith project name | `langgraph-notebook-foundry` |
| `VECTOR_STORE_TYPE` | Vector store backend | `faiss` |
| `VECTOR_STORE_PATH` | Vector store location | `./data/vector_store` |
| `DEFAULT_MODEL` | Default LLM model | `gpt-6-luna` |
| `MAX_REPAIR_ATTEMPTS` | QA repair attempts | `3` |
| `DEFAULT_BUDGET_TOKENS` | Token budget | `100000` |
| `LNF_OUTPUT_BASE` | Base output directory | `.` |
| `LNF_LOG_LEVEL` | App log verbosity (`TRACE`/`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`) | `INFO` |
| `LNF_MAX_CONCURRENT_GENERATIONS` | Async API generation concurrency | `5` |
| `REQUIREMENTS_CONSTRAINT_TYPES` | Extra intake constraint types as JSON/comma list | `[]` |
| `ARCHITECTURE_PATTERN_DOC_QUERIES` | Architecture retrieval query overrides as JSON object | `{}` |
| `ARCHITECTURE_PATTERN_DOC_WEIGHTS` | Architecture retrieval weights as JSON object | `{}` |
| `ARCHITECTURE_PROMPT_DOC_LIMIT` | Max weighted docs snippets included in the architecture selector prompt | `16` |
| `NOTEBOOK_COMPOSER_DEFAULT_MAX_ITERATIONS` | Default generated notebook iteration cap | `10` |
| `NOTEBOOK_COMPOSER_PARALLELISM_MODE` | Notebook LLM generation mode: `parallel` or `sequential` | `parallel` |
| `NOTEBOOK_COMPOSER_MAX_CONCURRENCY` | Notebook composer async fan-out limit | `4` |
| `NOTEBOOK_COMPOSER_PLUGIN_MODULES` | Extra notebook composer registry modules | None |
| `TOOLCHAIN_ENGINEER_PLUGIN_MODULES` | Extra tool registry modules | None |
| `GRAPH_DESIGNER_PLUGIN_MODULES` | Extra graph designer registry modules | None |
| `QA_REPAIR_PLUGIN_MODULES` | Extra QA/repair registry modules | None |

The `*_PLUGIN_MODULES` settings are internal extension hooks. Provide a JSON
array or comma-separated list of dotted module paths. Plugin modules should
expose the matching registry entrypoint, such as
`register_graph_designers(registry)`,
`register_notebook_composer_builders(registry)`,
`register_toolchain_tools(registry)`, or
`register_qa_repair_plugins(registry)`. These hooks do not add new CLI/API
request fields.

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Generation failed |
| 2 | Invalid arguments |
| 3 | Configuration error |

## REST API

The FastAPI server exposes HTTP endpoints for programmatic access.

### Starting the Server

**Development:**
```bash
uvicorn langgraph_system_generator.api.server:app --reload
```

**Production:**
```bash
uvicorn langgraph_system_generator.api.server:app \
  --host 0.0.0.0 \
  --port 8000 \
  --workers 1
```

Phase A jobs and artifact registrations belong to one process. Use one worker;
multiple workers do not share job state or download registrations. See
[Web Deployment](../WEB_DEPLOYMENT.md) for the supported hosted operating mode.

**Docker:**
```bash
docker build -t lnf .
docker run -p 8000:8000 \
  -e OPENAI_API_KEY=sk-... \
  -v $(pwd)/output:/app/output \
  lnf
```

### Endpoints

#### `GET /`

Serves the web interface.

**Response:** HTML page

**Example:**
```bash
curl http://localhost:8000/
```

#### `GET /health`

Health check endpoint.

**Response:**
```json
{
  "status": "ok"
}
```

**Example:**
```bash
curl http://localhost:8000/health
```

#### `GET /artifacts`

Downloads a registered API-generated artifact using the manifest's
`artifact_contract.standalone_files[].api_download_path`. Raw filesystem paths
do not authorize access. CLI/package output is local and is not published by the
API. Download references expire and are unavailable after process replacement.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `run_id` | string | Opaque server-assigned API generation namespace |
| `artifact` | string | Registered filename from that run's artifact contract |

**Example:**
```bash
curl "http://localhost:8000/artifacts?run_id=RETURNED_RUN_ID&artifact=notebook.ipynb"
```

#### `POST /generate`

Generate a multi-agent system from a prompt.

API `output_dir` chooses an allowed parent; the server allocates a unique
`generations/<run_id>` child. Direct CLI/package output directory handling is
unchanged. See [the operational runbook](../WEB_DEPLOYMENT.md) for hosted
single-operator admission, request-bound fallback and SSE retention semantics.

**Request Body:**
```json
{
  "prompt": "string (required)",
  "mode": "stub | live (optional, default: stub)",
  "output_dir": "string (optional, default: ./output/api)",
  "formats": ["ipynb", "html", "markdown", "docx", "pdf", "zip"] (optional),
  
  // Advanced options
  "model": "string (optional)",
  "temperature": "float (optional, 0.0-2.0)",
  "max_tokens": "int (optional, provider/model limit applies)",
  "reasoning_effort": "none | low | medium | high | xhigh | max (optional, model-specific)",
  "agent_type": "string (optional)",
  "custom_endpoint": "string (optional)"
}
```

**Response (Success):**
```json
{
  "success": true,
  "mode": "stub",
  "prompt": "Create a customer support chatbot",
  "output_dir": "./output/api",
  "manifest_path": "./output/api/manifest.json",
  "manifest": {
    "architecture_type": "router",
    "cell_count": 15,
    "cell_count_source": "serialized_notebook",
    "generated_cell_spec_count": 8,
    "requirements_feedback": {"fallback_used": false},
    "architecture_feedback": {"fallback_used": false},
    "graph_design_feedback": {
      "fallback_used": false,
      "validation_errors": [],
      "warnings": []
    },
    "tool_planning_feedback": {
      "fallback_used": false,
      "fallback_reason": null,
      "validation_errors": [],
      "unresolved_tools": [],
      "environment_notes": [],
      "dependency_conflicts": [],
      "available_tool_ids": [
        "web_search",
        "file_reader",
        "http_client",
        "data_processor",
        "schema_validator"
      ],
      "warnings": []
    },
    "graph_exports": {
      "mermaid": "flowchart TD ...",
      "schema": {
        "entry_point": "router",
        "terminal_nodes": ["finish"],
        "validation_summary": {"errors": [], "warnings": []}
      }
    },
    "notebook_dependency_plan": {
      "packages": ["langgraph", "langchain-openai"],
      "install_commands": [
        "pip install -qU langgraph langchain-openai"
      ],
      "runtime_notes": [],
      "conflicts_resolved": [],
      "provider_env_vars": ["OPENAI_API_KEY"]
    },
    "notebook_composition_feedback": {
      "fallback_used": false,
      "warnings": [],
      "fallback_events": [],
      "resolved_model": "gpt-6-luna",
      "resolved_api_base": null,
      "resolved_max_iterations": 10,
      "sections_built": [
        "intro",
        "install",
        "config",
        "state",
        "tools",
        "nodes",
        "graph",
        "execution"
      ]
    },
    "qa_repair_feedback": {
      "repair_attempts": 0,
      "rollback_used": false,
      "unrepaired_failures": [],
      "next_steps": [],
      "warnings": []
    },
    "qa_reports": [],
    "qa_summary": {
      "status": "passed",
      "artifacts_usable": true,
      "validation_scope": "static_notebook_validation",
      "counts": {
        "total": 0,
        "passed": 0,
        "failed": 0,
        "blocking": 0,
        "non_blocking": 0,
        "informational": 0
      },
      "findings": []
    },
    "artifact_contract": {
      "standalone_files": [
        "./output/api/notebook.ipynb",
        "./output/api/notebook.html",
        "./output/api/manifest.json"
      ],
      "zip_members": [
        "notebook.ipynb",
        "notebook.html",
        "manifest.json",
        "notebook_plan.json",
        "generated_cells.json"
      ],
      "path_semantics": "Legacy *_path fields are server-local filesystem paths under output_dir."
    },
    "warnings": [],
    "export_results": {
      "ipynb": {"status": "completed", "path": "./output/api/notebook.ipynb"}
    }
  }
}
```

**Response (Error):**
```json
{
  "success": false,
  "error": "Error message describing what went wrong",
  "mode": "stub",
  "prompt": "User's prompt"
}
```

**Status Codes:**

| Code | Meaning |
|------|---------|
| 200 | Success |
| 400 | Invalid request |
| 503 | Missing dependencies, credentials, or async generation capacity |
| 500 | Server error |

**Examples:**

Basic request (stub mode):
```bash
curl -X POST http://localhost:8000/generate \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "Create a customer support chatbot",
    "mode": "stub"
  }'
```

Full request with options:
```bash
curl -X POST http://localhost:8000/generate \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "Build a research assistant",
    "mode": "live",
    "output_dir": "./output/research",
    "formats": ["ipynb", "html", "docx"],
    "model": "gpt-6-luna",
    "temperature": 0.8,
    "max_tokens": 8192,
    "agent_type": "subagents"
  }'
```

Python client:
```python
import requests

response = requests.post(
    "http://localhost:8000/generate",
    json={
        "prompt": "Create a data analysis agent",
        "mode": "stub",
        "output_dir": "./output/analyzer",
        "formats": ["ipynb", "html"]
    }
)

result = response.json()
if result["success"]:
    print(f"Notebook: {result['manifest']['notebook_path']}")
else:
    print(f"Error: {result['error']}")
```

JavaScript client:
```javascript
const response = await fetch('http://localhost:8000/generate', {
  method: 'POST',
  headers: {
    'Content-Type': 'application/json',
  },
  body: JSON.stringify({
    prompt: 'Create a chatbot',
    mode: 'stub',
    formats: ['ipynb', 'html']
  })
});

const result = await response.json();
if (result.success) {
  console.log('Generated:', result.manifest.notebook_path);
} else {
  console.error('Error:', result.error);
}
```

#### `POST /generate-async`

Starts generation in the background and returns a job ID plus an SSE stream URL.
The request body is the same `GenerationRequest` used by `/generate`.

**Response:**
```json
{
  "job_id": "uuid",
  "stream_url": "/stream/uuid",
  "status": "started"
}
```

**Example:**
```bash
curl -X POST http://localhost:8000/generate-async \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Create a router chatbot", "mode": "stub"}'
```

Async generation is bounded by `LNF_MAX_CONCURRENT_GENERATIONS` and returns
`503` when the server is at capacity.

#### `GET /stream/{job_id}`

Streams progress for a job created by `/generate-async` using Server-Sent
Events. The stream emits progress/log events plus a final `complete` or `error`
event. Clients may reconnect with `Last-Event-ID` to replay retained events.

**Example:**
```bash
curl -N http://localhost:8000/stream/JOB_ID
```

### API Request Validation

All requests are validated using Pydantic models:

**Validation Rules:**
- `prompt`: Required, max 5000 characters
- `mode`: Must be "stub" or "live"
- `temperature`: Must be 0.0-2.0. Current first-party reasoning profiles omit
  sampling parameters from the provider request.
- `max_tokens`: Optional output limit per response, including reasoning tokens.
  Recognized current OpenAI profiles allow 1-128000; other HTTP models retain
  the 1-32768 limit. Omission uses the provider default.
- `reasoning_effort`: `low`, `medium`, `high`, `xhigh`, or `max` for current
  profiles; `none` is also available for Terra and Luna. Omission keeps Luna
  at Notebook Foundry's low setting and uses the provider default for others.
  Generation options do not configure the generated notebook's runtime calls.
- `formats`: Must be valid format names
- `agent_type`: Must be one of `router`, `subagents`, `hybrid`, `autoagent`, `deepagents`
- `custom_endpoint`: Must be a valid `http` or `https` URL when provided, and requires an explicit model

**Validation Error Response:**
```json
{
  "detail": [
    {
      "loc": ["body", "temperature"],
      "msg": "ensure this value is less than or equal to 2.0",
      "type": "value_error.number.not_le"
    }
  ]
}
```

### Rate Limiting

The API does not currently implement rate limiting. For production deployments, consider:

1. **Reverse Proxy**: Use nginx/Caddy with rate limiting
2. **API Gateway**: AWS API Gateway, Kong, etc.
3. **Application-Level**: Add rate limiting middleware

Example nginx configuration:
```nginx
limit_req_zone $binary_remote_addr zone=api:10m rate=10r/m;

server {
    location /generate {
        limit_req zone=api burst=5 nodelay;
        proxy_pass http://localhost:8000;
    }
}
```

### Authentication

The API does not include built-in authentication. For production:

1. **API Keys**: Add middleware to check `X-API-Key` header
2. **OAuth**: Integrate OAuth2/OIDC provider
3. **JWT**: Use JWT tokens for authentication

Example API key middleware:
```python
from fastapi import Security, HTTPException
from fastapi.security import APIKeyHeader

api_key_header = APIKeyHeader(name="X-API-Key")

def verify_api_key(api_key: str = Security(api_key_header)):
    if api_key != os.getenv("API_SECRET_KEY"):
        raise HTTPException(status_code=403, detail="Invalid API key")
    return api_key

@app.post("/generate", dependencies=[Depends(verify_api_key)])
async def generate_endpoint(request: GenerationRequest):
    # ...
```

## SDK Usage

For programmatic access from Python, use the CLI functions directly:

```python
import asyncio

from langgraph_system_generator.cli import generate_artifacts

# Generate in stub mode
artifacts = asyncio.run(
    generate_artifacts(
        prompt="Create a customer support chatbot",
        mode="stub",
        output_dir="./output/my_system",
        formats=["ipynb", "html", "docx"],
    )
)

print(f"Mode: {artifacts['mode']}")
print(f"Notebook: {artifacts['manifest']['notebook_path']}")
```

For lower-level experiments, use the generator graph directly and provide the
full `GeneratorState` contract. The CLI helper's internal default state builder
is the safest reference because new feedback fields are required by downstream
nodes:

```python
import asyncio

from langgraph_system_generator.generator.graph import create_generator_graph
from langgraph_system_generator.cli import _default_state

app = create_generator_graph()

result = asyncio.run(
    app.ainvoke(_default_state("Create a research assistant", generation_mode="live"))
)
print(f"Generated {len(result['generated_cells'])} cells")
```

## Output Formats

### Generated Artifacts

Every successful generation produces:

| File | Format | Description |
|------|--------|-------------|
| `notebook.ipynb` | Jupyter | Runnable notebook |
| `notebook.html` | HTML | Web-viewable export |
| `notebook.md` | Markdown | Plain-text notebook export |
| `notebook.docx` | DOCX | Word document |
| `notebook.pdf` | PDF | Print-ready (optional) |
| `notebook_bundle.zip` | ZIP | Complete package |
| `manifest.json` | JSON | Generation metadata |
| `notebook_plan.json` | JSON | Notebook structure plan |
| `generated_cells.json` | JSON | Raw cell specifications |

### Manifest Structure

The `manifest.json` contains complete generation metadata, including structured
phase timing, per-format export status, graph-design exports, exact QA
summaries, and non-fatal warnings:

```json
{
  "prompt": "User's original prompt",
  "mode": "stub | live",
  "architecture_type": "router | subagents | hybrid | autoagent | deepagents",
  "plan_title": "LangGraph Workflow: Example",
  "cell_count": 15,
  "cell_count_source": "serialized_notebook",
  "generated_cell_spec_count": 8,
  "requirements_feedback": {"fallback_used": false},
  "architecture_feedback": {"fallback_used": false},
  "graph_design_feedback": {
    "fallback_used": false,
    "validation_errors": [],
    "warnings": []
  },
  "graph_exports": {
    "mermaid": "flowchart TD ...",
    "schema": {
      "entry_point": "router",
      "terminal_nodes": ["finish"],
      "validation_summary": {
        "errors": [],
        "warnings": []
      }
    }
  },
  "tool_planning_feedback": {
    "fallback_used": false,
    "fallback_reason": null,
    "validation_errors": [],
    "unresolved_tools": [],
    "environment_notes": [],
    "dependency_conflicts": [],
    "available_tool_ids": [
      "web_search",
      "file_reader",
      "http_client",
      "data_processor",
      "schema_validator"
    ],
    "warnings": []
  },
  "generation_context_pack": {
    "source_precedence": [
      "langchain-docs-local",
      "context7",
      "cached_repo_docs",
      "rag_index"
    ],
    "request": {
      "prompt_excerpt": "User's original prompt",
      "generation_mode": "live",
      "constraints": []
    },
    "architecture_registry": {
      "supported_architecture_types": [
        "router",
        "subagents",
        "hybrid",
        "autoagent",
        "deepagents"
      ],
      "default_architecture": "router",
      "experimental_architectures": ["deepagents"]
    },
    "notebook_contract": {
      "compiled_graph_variable": "graph",
      "legacy_compiled_graph_fallback": "app",
      "required_invocation_config": {
        "configurable.thread_id": "required",
        "recursion_limit": "required_top_level_key"
      }
    },
    "qa_gates": [
      "json_structure",
      "python_syntax",
      "graph_structure",
      "langgraph_topology",
      "state_reducer_semantics",
      "tool_reachability",
      "invocation_config",
      "runtime_smoke_test"
    ],
    "docs_snippets": [],
    "fallback_used": true,
    "warnings": [
      "No retrieved docs snippets were available; using repo/static context facts only."
    ]
  },
  "notebook_composition_feedback": {
    "fallback_used": false,
    "warnings": [],
    "fallback_events": [],
    "resolved_model": "gpt-6-luna",
    "resolved_api_base": null,
    "resolved_max_iterations": 10,
    "sections_built": [
      "intro",
      "install",
      "config",
      "state",
      "tools",
      "nodes",
      "graph",
      "execution"
    ]
  },
  "notebook_dependency_plan": {
    "packages": ["langgraph", "langchain-openai"],
    "install_commands": [
      "pip install -qU langgraph langchain-openai"
    ],
    "runtime_notes": [],
    "conflicts_resolved": [],
    "provider_env_vars": ["OPENAI_API_KEY"]
  },
  "qa_repair_feedback": {
    "repair_attempts": 0,
    "rollback_used": false,
    "unrepaired_failures": [],
    "next_steps": [],
    "warnings": []
  },
  "qa_reports": [],
  "qa_summary": {
    "status": "passed",
    "artifacts_usable": true,
    "validation_scope": "static_notebook_validation",
    "counts": {
      "total": 0,
      "passed": 0,
      "failed": 0,
      "blocking": 0,
      "non_blocking": 0,
      "informational": 0
    },
    "findings": []
  },
  "notebook_path": "./output/api/notebook.ipynb",
  "html_path": "./output/api/notebook.html",
  "zip_path": "./output/api/notebook_bundle.zip",
  "artifact_contract": {
    "standalone_files": [
      "./output/api/notebook.ipynb",
      "./output/api/notebook.html",
      "./output/api/manifest.json"
    ],
    "zip_members": [
      "notebook.ipynb",
      "notebook.html",
      "manifest.json",
      "notebook_plan.json",
      "generated_cells.json"
    ],
    "path_semantics": "Legacy *_path fields are server-local filesystem paths under output_dir."
  },
  "warnings": [
    {
      "code": "dependency_unavailable",
      "phase": "export_pdf",
      "format": "pdf",
      "message": "PDF export requires nbconvert.",
      "hint": "Install the full extra with: pip install -e \".[full]\""
    }
  ],
  "export_results": {
    "ipynb": {
      "requested": true,
      "status": "completed",
      "path": "./output/api/notebook.ipynb"
    },
    "pdf": {
      "requested": false,
      "status": "failed",
      "path": null,
      "error": {
        "code": "dependency_unavailable",
        "phase": "export_pdf",
        "message": "PDF export requires nbconvert."
      }
    }
  },
  "phase_summary": [
    {
      "phase": "compose",
      "status": "completed",
      "message": "Notebook composed successfully.",
      "duration_ms": 42
    }
  ]
}
```

Requested formats are strict by default, but PDF remains best-effort because
the `webpdf` toolchain depends on host Playwright/browser support that may not
be installed in every environment.

## Advanced Usage

### Custom Pipeline Stages

Modify the generation pipeline:

```python
from langgraph_system_generator.generator.graph import create_generator_graph

# Create base graph
workflow = create_generator_graph()

# Add custom node
def custom_validation_node(state):
    # Your custom validation logic
    return {"custom_validated": True}

workflow.add_node("custom_validation", custom_validation_node)
workflow.add_edge("static_qa", "custom_validation")
workflow.add_edge("custom_validation", "runtime_qa")

# Compile and use
app = workflow.compile()
```

### Custom Exporters

Add new export formats:

```python
from langgraph_system_generator.notebook.exporters import NotebookExporter

class CustomExporter(NotebookExporter):
    @staticmethod
    def export_to_custom_format(notebook, output_path):
        # Your export logic
        with open(output_path, 'w') as f:
            f.write(convert_to_custom_format(notebook))
        return str(output_path)

# Use in generation
exporter = CustomExporter()
custom_path = exporter.export_to_custom_format(notebook, "./output/custom.ext")
```

### Pattern Integration

Use patterns in API/CLI generation:

```python
from langgraph_system_generator.patterns import RouterPattern, SubagentsPattern

# Pre-generate pattern code
router_code = RouterPattern.generate_complete_example(
    routes=["tech", "billing", "general"]
)

# Use in custom node
def custom_composition_node(state):
    # Inject pattern code into cells
    cells = [
        {"cell_type": "markdown", "content": "# Router System"},
        {"cell_type": "code", "content": router_code}
    ]
    return {"generated_cells": cells}
```

## Troubleshooting

### Common Issues

**Issue**: API returns 500 error  
**Solution**: Check server logs and ensure all dependencies installed

**Issue**: Generated notebook missing  
**Solution**: Check `manifest.json` for actual paths and QA status

**Issue**: Rate limit exceeded (OpenAI)  
**Solution**: Add delays between requests or use stub mode

**Issue**: CORS errors in browser  
**Solution**: The API includes CORS middleware; ensure Origin header is set

### Debug Mode

Enable debug logging:

```bash
# CLI
export LOG_LEVEL=DEBUG
lnf generate "test prompt" --output ./debug

# API
uvicorn langgraph_system_generator.api.server:app --log-level debug
```

### Validation

Test your installation:

```bash
# Health check
curl http://localhost:8000/health

# Test generation
curl -X POST http://localhost:8000/generate \
  -H "Content-Type: application/json" \
  -d '{"prompt": "test", "mode": "stub"}'

# Check output
ls -la output/api/
cat output/api/manifest.json
```

## Examples

Complete examples available in repository:

- **CLI Examples**: See `README.md` for CLI usage
- **API Examples**: Check `docs/WEB_UI_ENHANCEMENTS.md` for API usage
- **Pattern Examples**: Explore `examples/` directory
- **Integration Tests**: Review `tests/integration/` for advanced usage

---

**Next**: [Back to Home](Home.md) | [Getting Started](Getting-Started.md)
