"""Configuration management for LangGraph Notebook Foundry."""

from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import json
import os
from pathlib import Path
import sys
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from langgraph_system_generator.utils.model_compatibility import DEFAULT_MODEL


class ModelConfig(BaseModel):
    """Configuration for LLM model parameters used in code generation."""

    model: str = Field(
        default=DEFAULT_MODEL,
        description="LLM model identifier (e.g., gpt-6-luna or gpt-5.2)",
    )
    temperature: float = Field(
        default=0.7,
        ge=0.0,
        le=2.0,
        description="Temperature for LLM sampling (0.0-2.0)",
    )
    endpoint_policy: Literal["local", "hosted"] = "local"
    api_base: Optional[str] = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Custom API base URL for self-hosted or alternative providers",
    )
    max_tokens: Optional[int] = Field(
        default=None,
        description="Maximum tokens for LLM response",
    )
    reasoning_effort: Optional[str] = Field(default=None, description="Generation reasoning effort override")
    summary_model: Optional[str] = Field(
        default=None,
        description=(
            "Optional model identifier for lightweight summarization steps. "
            "When omitted, uses the primary model for the default Luna model "
            "and custom api_base configurations; otherwise uses 'gpt-4o-mini'."
        ),
    )

    @classmethod
    def from_dict(cls, config: dict) -> "ModelConfig":
        """Create ModelConfig from a dictionary, filtering unknown keys."""
        known_fields = cls.model_fields.keys()
        filtered = {key: value for key, value in config.items() if key in known_fields}
        return cls(**filtered)


class GenerationConfig(BaseModel):
    """Request-scoped live generation settings."""

    model: Optional[str] = Field(default=None, description="Optional model override")
    temperature: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description="Optional temperature override",
    )
    max_tokens: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional max_tokens override",
    )
    reasoning_effort: Optional[str] = Field(default=None, description="Optional generation reasoning effort override")
    endpoint_policy: Literal["local", "hosted"] = "local"
    api_base: Optional[str] = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Optional OpenAI-compatible base URL override",
    )
    agent_type: Optional[str] = Field(
        default=None,
        description="Optional architecture override",
    )

    def to_model_config(self, default_model: str) -> ModelConfig:
        """Resolve a per-request model configuration for live agents."""
        return ModelConfig(
            model=self.model or default_model,
            temperature=0.0 if self.temperature is None else self.temperature,
            api_base=self.api_base,
            endpoint_policy=self.endpoint_policy,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort,
        )


class Settings(BaseSettings):
    """Project settings loaded from environment or a `.env` file."""

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        extra="ignore",
    )

    lnf_llm_endpoint_policy: Literal["local", "hosted"] = "local"
    lnf_trusted_llm_endpoints: str = Field(default="{}", repr=False, exclude=True)
    lnf_custom_llm_api_key: SecretStr | None = Field(
        default=None, repr=False, exclude=True
    )
    lnf_custom_llm_no_auth: bool = False

    openai_api_key: Optional[str] = Field(
        default=None,
        description="OpenAI API key used for language model access.",
    )
    anthropic_api_key: Optional[str] = Field(
        default=None,
        description="Anthropic API key for Claude models (optional).",
    )
    langsmith_api_key: Optional[str] = Field(
        default=None,
        description="LangSmith API key for tracing and monitoring (optional).",
    )
    langsmith_project: str = Field(
        default="langgraph-notebook-foundry",
        description="LangSmith project name for tracing runs.",
    )

    vector_store_type: str = Field(
        default="faiss",
        description="Vector store backend to use (e.g., faiss or chromadb).",
    )
    vector_store_path: str = Field(
        default="./data/vector_store",
        description="Filesystem path for storing vector index data.",
    )

    default_model: str = Field(
        default=DEFAULT_MODEL,
        description="Primary model identifier used for generation.",
    )
    max_repair_attempts: int = Field(
        default=3,
        description="Maximum number of automated repair attempts during QA.",
    )
    lnf_specialist_qa_mode: Literal["off", "advisory"] = Field(
        default="off",
        description="Optional final-candidate semantic advisories; never blocking.",
    )
    default_budget_tokens: int = Field(
        default=100000,
        description="Default token budget allocated for a generation run.",
    )
    requirements_constraint_types: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Optional extra requirement constraint types made available during intake.",
    )
    architecture_pattern_doc_queries: Annotated[dict[str, list[str]], NoDecode] = Field(
        default_factory=dict,
        description=(
            "Optional JSON object mapping architecture ids to query lists that override "
            "the default selector docs queries."
        ),
    )
    architecture_pattern_doc_weights: Annotated[dict[str, float], NoDecode] = Field(
        default_factory=dict,
        description=(
            "Optional JSON object mapping architecture ids to docs weighting multipliers."
        ),
    )
    architecture_prompt_doc_limit: int = Field(
        default=16,
        ge=1,
        description="Maximum number of weighted docs snippets included in the architecture selector prompt.",
    )
    architecture_docs_max_concurrency: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum concurrent unique query retrievals executed by ArchitectureSelector.",
    )
    notebook_composer_default_max_iterations: int = Field(
        default=10,
        ge=1,
        description="Default iteration limit embedded in generated notebook cells.",
    )
    notebook_composer_parallelism_mode: str = Field(
        default="parallel",
        description="Internal notebook-composer parallelism mode: parallel or sequential.",
    )
    notebook_composer_max_concurrency: int = Field(
        default=4,
        ge=1,
        description="Maximum concurrent notebook-composer generation tasks when parallel mode is enabled.",
    )
    notebook_composer_plugin_modules: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Optional notebook composer plugin modules loaded to extend internal section builders."
        ),
    )
    toolchain_engineer_plugin_modules: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Optional ToolchainEngineer plugin modules loaded to extend the internal tool registry."
        ),
    )
    graph_designer_plugin_modules: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Optional graph designer plugin modules loaded to extend the graph design registry."
        ),
    )
    qa_repair_plugin_modules: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Optional QA/repair plugin modules loaded to extend internal validator and repair registries."
        ),
    )
    docs_live_sources_enabled: bool = Field(
        default=False,
        description="Whether live docs sources (MCP, Context7) are enabled for generation.",
    )
    langchain_docs_mcp_url: Optional[str] = Field(
        default=None,
        description="Optional URL or endpoint for local LangChain docs MCP server or proxy.",
    )
    context7_docs_enabled: bool = Field(
        default=False,
        description="Whether Context7 live docs integration is enabled.",
    )
    context7_api_key: Optional[str] = Field(
        default=None,
        description="API key for Context7 documentation lookup.",
    )
    context7_mcp_url: Optional[str] = Field(
        default=None,
        description="Optional URL or endpoint for Context7 MCP server.",
    )
    docs_context7_crosscheck: bool = Field(
        default=False,
        description="Whether to query Context7 as a cross-check even when primary source succeeds.",
    )
    docs_source_plugin_modules: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Optional docs source plugin modules loaded to extend internal docs sources."
        ),
    )
    docs_max_snippet_chars: int = Field(
        default=1200,
        ge=100,
        description="Maximum character count per retrieved documentation snippet.",
    )
    docs_max_total_snippets: int = Field(
        default=10,
        ge=1,
        description="Maximum total snippets to keep in docs context.",
    )

    @field_validator("requirements_constraint_types", mode="before")
    @classmethod
    def _parse_requirements_constraint_types(cls, value):
        """Accept JSON arrays or comma-separated strings from the environment."""
        if value in (None, ""):
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in requirements_constraint_types: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError(
                        "requirements_constraint_types must decode to a list"
                    )
                return parsed
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    @field_validator("architecture_pattern_doc_queries", mode="before")
    @classmethod
    def _parse_architecture_pattern_doc_queries(cls, value):
        """Accept JSON objects mapping architecture ids to query lists."""
        if value in (None, ""):
            return {}
        if isinstance(value, dict):
            parsed = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON in architecture_pattern_doc_queries: {exc}"
                ) from exc
        else:
            return value

        if not isinstance(parsed, dict):
            raise ValueError(
                "architecture_pattern_doc_queries must decode to an object"
            )

        normalized: dict[str, list[str]] = {}
        for raw_key, raw_queries in parsed.items():
            key = str(raw_key or "").strip().lower()
            if not key:
                continue
            if isinstance(raw_queries, str):
                queries = [raw_queries]
            elif isinstance(raw_queries, list):
                queries = raw_queries
            else:
                raise ValueError(
                    "architecture_pattern_doc_queries values must be strings or lists"
                )
            normalized[key] = [
                str(query).strip() for query in queries if str(query).strip()
            ]
        return normalized

    @field_validator("architecture_pattern_doc_weights", mode="before")
    @classmethod
    def _parse_architecture_pattern_doc_weights(cls, value):
        """Accept JSON objects mapping architecture ids to weighting multipliers."""
        if value in (None, ""):
            return {}
        if isinstance(value, dict):
            parsed = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON in architecture_pattern_doc_weights: {exc}"
                ) from exc
        else:
            return value

        if not isinstance(parsed, dict):
            raise ValueError(
                "architecture_pattern_doc_weights must decode to an object"
            )

        normalized: dict[str, float] = {}
        for raw_key, raw_weight in parsed.items():
            key = str(raw_key or "").strip().lower()
            if not key:
                continue
            try:
                normalized[key] = float(raw_weight)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"architecture_pattern_doc_weights[{raw_key!r}] must be numeric"
                ) from exc
        return normalized

    @field_validator("graph_designer_plugin_modules", mode="before")
    @classmethod
    def _parse_graph_designer_plugin_modules(cls, value):
        """Accept JSON arrays or comma-separated plugin module strings."""
        if value in (None, ""):
            return []
        if isinstance(value, list):
            raw_items = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in graph_designer_plugin_modules: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError(
                        "graph_designer_plugin_modules must decode to a list"
                    )
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        else:
            return value

        normalized: list[str] = []
        for raw_item in raw_items:
            module_name = str(raw_item or "").strip()
            if module_name and module_name not in normalized:
                normalized.append(module_name)
        return normalized

    @field_validator("qa_repair_plugin_modules", mode="before")
    @classmethod
    def _parse_qa_repair_plugin_modules(cls, value):
        """Accept JSON arrays or comma-separated plugin module strings."""
        if value in (None, ""):
            return []
        if isinstance(value, list):
            raw_items = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in qa_repair_plugin_modules: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("qa_repair_plugin_modules must decode to a list")
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        else:
            return value

        normalized: list[str] = []
        for raw_item in raw_items:
            module_name = str(raw_item or "").strip()
            if module_name and module_name not in normalized:
                normalized.append(module_name)
        return normalized

    @field_validator("toolchain_engineer_plugin_modules", mode="before")
    @classmethod
    def _parse_toolchain_engineer_plugin_modules(cls, value):
        """Accept JSON arrays or comma-separated plugin module strings."""
        if value in (None, ""):
            return []
        if isinstance(value, list):
            raw_items = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in toolchain_engineer_plugin_modules: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError(
                        "toolchain_engineer_plugin_modules must decode to a list"
                    )
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        else:
            return value

        normalized: list[str] = []
        for raw_item in raw_items:
            module_name = str(raw_item or "").strip()
            if module_name and module_name not in normalized:
                normalized.append(module_name)
        return normalized

    @field_validator("notebook_composer_plugin_modules", mode="before")
    @classmethod
    def _parse_notebook_composer_plugin_modules(cls, value):
        """Accept JSON arrays or comma-separated plugin module strings."""
        if value in (None, ""):
            return []
        if isinstance(value, list):
            raw_items = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in notebook_composer_plugin_modules: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError(
                        "notebook_composer_plugin_modules must decode to a list"
                    )
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        else:
            return value

        normalized: list[str] = []
        for raw_item in raw_items:
            module_name = str(raw_item or "").strip()
            if module_name and module_name not in normalized:
                normalized.append(module_name)
        return normalized

    @field_validator("docs_source_plugin_modules", mode="before")
    @classmethod
    def _parse_docs_source_plugin_modules(cls, value):
        """Accept JSON arrays or comma-separated plugin module strings."""
        if value in (None, ""):
            return []
        if isinstance(value, list):
            raw_items = value
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in docs_source_plugin_modules: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("docs_source_plugin_modules must decode to a list")
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        else:
            return value

        normalized: list[str] = []
        for raw_item in raw_items:
            module_name = str(raw_item or "").strip()
            if module_name and module_name not in normalized:
                normalized.append(module_name)
        return normalized

    @field_validator("notebook_composer_parallelism_mode", mode="before")
    @classmethod
    def _validate_notebook_composer_parallelism_mode(cls, value):
        """Normalize and validate notebook composer parallelism mode values."""
        normalized = str(value or "").strip().lower()
        if not normalized:
            return "parallel"
        if normalized not in {"parallel", "sequential"}:
            raise ValueError(
                "notebook_composer_parallelism_mode must be 'parallel' or 'sequential'"
            )
        return normalized


_DEFAULT_ENV_FILE = object()
_TEST_SETTINGS_ENV_KEYS = (
    "LNF_LLM_ENDPOINT_POLICY",
    "LNF_TRUSTED_LLM_ENDPOINTS",
    "LNF_CUSTOM_LLM_API_KEY",
    "LNF_CUSTOM_LLM_NO_AUTH",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT",
    "VECTOR_STORE_TYPE",
    "VECTOR_STORE_PATH",
    "DEFAULT_MODEL",
    "MAX_REPAIR_ATTEMPTS",
    "LNF_SPECIALIST_QA_MODE",
    "DEFAULT_BUDGET_TOKENS",
    "REQUIREMENTS_CONSTRAINT_TYPES",
    "ARCHITECTURE_PATTERN_DOC_QUERIES",
    "ARCHITECTURE_PATTERN_DOC_WEIGHTS",
    "ARCHITECTURE_PROMPT_DOC_LIMIT",
    "NOTEBOOK_COMPOSER_DEFAULT_MAX_ITERATIONS",
    "NOTEBOOK_COMPOSER_PARALLELISM_MODE",
    "NOTEBOOK_COMPOSER_MAX_CONCURRENCY",
    "NOTEBOOK_COMPOSER_PLUGIN_MODULES",
    "TOOLCHAIN_ENGINEER_PLUGIN_MODULES",
    "GRAPH_DESIGNER_PLUGIN_MODULES",
    "QA_REPAIR_PLUGIN_MODULES",
    "DOCS_LIVE_SOURCES_ENABLED",
    "LANGCHAIN_DOCS_MCP_URL",
    "CONTEXT7_DOCS_ENABLED",
    "CONTEXT7_API_KEY",
    "CONTEXT7_MCP_URL",
    "DOCS_CONTEXT7_CROSSCHECK",
    "DOCS_SOURCE_PLUGIN_MODULES",
    "DOCS_MAX_SNIPPET_CHARS",
    "DOCS_MAX_TOTAL_SNIPPETS",
)


def _pytest_is_active() -> bool:
    """Return True when running under pytest collection or execution."""
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def _resolve_default_env_file() -> Optional[str]:
    """Resolve the default dotenv path for application usage."""
    if _pytest_is_active():
        return None

    configured_env_file = os.environ.get("LNF_ENV_FILE")
    if configured_env_file is not None:
        return configured_env_file or None

    if os.environ.get("LNF_DISABLE_DOTENV", "").lower() in {"1", "true", "yes", "on"}:
        return None

    candidate = Path(".env")
    if candidate.exists():
        return str(candidate)

    return None


@contextmanager
def _suspend_project_env_for_pytest(env_file: Optional[str]):
    """Temporarily remove project settings env vars during default pytest loads."""
    if not (_pytest_is_active() and env_file is None):
        yield
        return

    removed_values = {
        key: os.environ.pop(key) for key in _TEST_SETTINGS_ENV_KEYS if key in os.environ
    }
    try:
        yield
    finally:
        os.environ.update(removed_values)


@lru_cache(maxsize=8)
def _cached_settings(env_file: Optional[str]) -> Settings:
    """Create and cache settings instances by env file path."""
    init_kwargs: dict[str, Any] = {}
    if env_file is not None:
        init_kwargs["_env_file"] = env_file
        init_kwargs["_env_file_encoding"] = "utf-8"

    with _suspend_project_env_for_pytest(env_file):
        return Settings(**init_kwargs)


def get_settings(
    env_file: Union[str, Path, None, object] = _DEFAULT_ENV_FILE,
) -> Settings:
    """Return a cached settings instance."""
    if env_file is _DEFAULT_ENV_FILE:
        resolved_env_file = None if _pytest_is_active() else _resolve_default_env_file()
    elif env_file is None:
        resolved_env_file = None
    else:
        resolved_env_file = str(Path(env_file))

    return _cached_settings(resolved_env_file)


def reset_settings_cache(
    env_file: Union[str, Path, None, object] = _DEFAULT_ENV_FILE,
) -> Settings:
    """Clear and refresh the cached settings instance."""
    _cached_settings.cache_clear()
    refreshed = get_settings(env_file)
    globals()["settings"] = refreshed
    return refreshed


settings = get_settings()
