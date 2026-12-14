"""Release-readiness metadata and workflow contract tests."""

from __future__ import annotations

import ast
from pathlib import Path
import re


REPO_ROOT = Path(__file__).resolve().parents[2]
ALPHA_RELEASE_STATUS = re.compile(
    r"(?:project|release|development)\s+status\s*[:=-]\s*alpha"
    r"|\balpha\s+(?:baseline|release|status)\b"
    r"|\bdevelopment status :: 3 - alpha\b",
    re.IGNORECASE,
)


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def _setup_call_keywords() -> dict[str, ast.AST]:
    tree = ast.parse(_read("setup.py"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "setup":
            return {keyword.arg: keyword.value for keyword in node.keywords}
    raise AssertionError("setup.py does not call setup()")


def test_package_metadata_is_ready_for_1_0_release() -> None:
    keywords = _setup_call_keywords()

    assert ast.literal_eval(keywords["version"]) == "1.0.0"
    assert ast.literal_eval(keywords["license"]) == "MIT"
    assert (REPO_ROOT / "LICENSE").exists()
    assert (REPO_ROOT / "CHANGELOG.md").exists()

    classifiers = ast.literal_eval(keywords["classifiers"])
    assert "Development Status :: 5 - Production/Stable" in classifiers
    assert "Development Status :: 3 - Alpha" not in classifiers

    init_version = _read("src/langgraph_system_generator/__init__.py")
    assert '__version__ = "1.0.0"' in init_version


def test_package_includes_web_ui_static_assets() -> None:
    keywords = _setup_call_keywords()

    package_data = ast.literal_eval(keywords["package_data"])
    assert package_data["langgraph_system_generator.api"] == ["static/*"]


def test_cloud_run_workflow_mounts_openai_key_from_secret_manager() -> None:
    workflow = _read(".github/workflows/deploy-cloud-run.yml")

    assert "OPENAI_API_KEY_SECRET: ${{ vars.GCP_OPENAI_API_KEY_SECRET }}" in workflow
    assert "GCP_OPENAI_API_KEY_SECRET: ${{ vars.GCP_OPENAI_API_KEY_SECRET }}" in workflow
    assert (
        "GCP_PROJECT_ID GCP_REGION GCP_CLOUD_RUN_SERVICE "
        "GCP_ARTIFACT_REGISTRY_REPOSITORY GCP_OPENAI_API_KEY_SECRET"
    ) in workflow
    assert "OPENAI_API_KEY=${{ env.OPENAI_API_KEY_SECRET }}:latest" in workflow
    assert "secrets_update_strategy: merge" in workflow
    assert (
        "flags: --port=8000 --memory=2Gi --iap --no-allow-unauthenticated"
        in workflow
    )
    assert "secrets.OPENAI_API_KEY" not in workflow


def test_cloud_run_workflow_smoke_checks_private_service_after_deploy() -> None:
    workflow = _read(".github/workflows/deploy-cloud-run.yml")

    deploy_index = workflow.index("- name: Deploy to Cloud Run")
    health_index = workflow.index("- name: Verify Cloud Run health")
    show_url_index = workflow.index("- name: Show service URL")

    assert deploy_index < health_index < show_url_index

    # Deploy contract flags retain port/memory and enforce direct IAP with private access
    assert "--port=8000" in workflow
    assert "--memory=2Gi" in workflow
    assert "--iap" in workflow
    assert "--no-allow-unauthenticated" in workflow

    # Obsolete direct Cloud Run ID-token health step and outputs must be absent
    assert "Mint Cloud Run health identity token" not in workflow
    assert "token_format: id_token" not in workflow
    assert "id_token_audience" not in workflow
    assert "steps.health-auth.outputs.id_token" not in workflow

    # Short-lived service-account-signed JWT via IAM Service Account Credentials API
    assert "gcloud iam service-accounts sign-jwt" in workflow
    assert "--arg iss" in workflow
    assert "--arg sub" in workflow
    assert "--arg aud" in workflow
    assert "--argjson iat" in workflow
    assert "--argjson exp" in workflow
    assert '"${SERVICE_URL}/*"' in workflow
    assert "HEALTH_SERVICE_ACCOUNT: ${{ secrets.GCP_SERVICE_ACCOUNT }}" in workflow

    # Health verification and retry semantics
    assert "Authorization: Bearer" in workflow
    assert '"${SERVICE_URL}/health"' in workflow
    assert "--fail" in workflow
    assert '"200"' in workflow
    assert '"status"[[:space:]]*:[[:space:]]*"ok"' in workflow
    assert "for attempt in {1..30}; do" in workflow

    # Banned proxies, unauthenticated access, and long-lived keys
    assert "gcloud run services proxy" not in workflow
    assert "gcloud auth print-identity-token" not in workflow
    assert "--allow-unauthenticated" not in workflow.replace(
        "--no-allow-unauthenticated", ""
    )
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in workflow
    assert "GCP_SERVICE_ACCOUNT_KEY" not in workflow
    assert "private_key" not in workflow


def test_cloud_run_ephemeral_defaults_require_owner_ack_without_extra_billing() -> None:
    workflow = _read(".github/workflows/deploy-cloud-run.yml")
    assert (
        "LNF_API_ACCESS_MODE=${{ vars.GCP_API_ACCESS_MODE || 'disabled' }}" in workflow
    )
    assert "LNF_EPHEMERAL_ASYNC_ENABLED=false" in workflow
    assert "LNF_JOB_TIMEOUT_SECONDS=240" in workflow
    assert "LNF_MAX_CONCURRENT_GENERATIONS=2" in workflow
    flags = next(
        line for line in workflow.splitlines() if line.strip().startswith("flags:")
    )
    for flag in (
        "--cpu-throttling",
        "--concurrency=8",
        "--max=1",
        "--max-instances=1",
        "--min=0",
        "--min-instances=0",
        "--timeout=300",
    ):
        assert flag in flags
    assert "--no-cpu-throttling" not in flags
    dockerfile = _read("Dockerfile")
    assert '"--timeout-graceful-shutdown", "3"' in dockerfile
    assert '"--workers"' not in dockerfile  # One process owns local job/artifact state.

def test_cloud_run_requirements_include_live_runtime_qa_dependencies() -> None:
    requirements = _read("requirements.txt")

    for dependency in ("jupyter_client", "nbclient", "ipykernel"):
        assert dependency in requirements


def test_public_docs_no_longer_describe_release_as_alpha() -> None:
    checked_paths = [
        "README.md",
        "docs/wiki/README.md",
        "docs/wiki/Home.md",
        "memory-bank/progress.md",
    ]

    for path in checked_paths:
        content = _read(path)
        assert "0.1.1" not in content
        assert ALPHA_RELEASE_STATUS.search(content) is None


def test_diagram_workflow_reserves_dedicated_token_for_publishing() -> None:
    workflow = _read(".github/workflows/diagram.yml")
    _, token_steps = workflow.split("- name: Check diagram PR token", 1)
    check, publish = token_steps.split("- name: Open diagram update PR", 1)
    gate = "if: steps.diagram-token.outputs.available == 'true'"

    assert "GH_PAT" not in workflow
    assert "if: steps.diagram-diff.outputs.changed == 'true'" in check
    assert "DIAGRAM_PR_TOKEN: ${{ secrets.DIAGRAM_PR_TOKEN }}" in check
    assert "Skipping diagram PR publication" in check
    assert "token: ${{ secrets.DIAGRAM_PR_TOKEN }}" in publish
    assert gate in publish
    assert workflow.count(gate) == 1


def test_diagram_workflow_checks_out_and_renders_before_checking_pr_token() -> None:
    workflow = _read(".github/workflows/diagram.yml")
    _, diagram_steps = workflow.split("- name: Checkout code", 1)
    checkout, diagram_steps = diagram_steps.split("- name: Update diagram", 1)
    render, diagram_steps = diagram_steps.split("- name: Compare generated diagram", 1)
    compare, _ = diagram_steps.split("- name: Check diagram PR token", 1)

    assert "uses: actions/checkout@v7.0.1" in checkout
    assert "persist-credentials: false" in checkout
    assert "token:" not in checkout
    assert "if:" not in checkout
    assert "should_push: false" in render
    assert "if:" not in render
    assert "id: diagram-diff" in compare
    assert "git show HEAD:diagram.svg | python3 scripts/compare_diagram_svg.py diagram.svg" in compare


def test_diagram_workflow_does_not_grant_unused_github_token_write_permissions() -> None:
    workflow = _read(".github/workflows/diagram.yml")

    assert "contents: write" not in workflow
    assert "pull-requests: write" not in workflow


def test_codeql_workflow_covers_ruleset_required_languages() -> None:
    workflow = _read(".github/workflows/codeql.yml")

    for language in ("actions", "javascript-typescript", "python"):
        assert f'"{language}"' in workflow
