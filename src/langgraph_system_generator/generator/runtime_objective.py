"""Compare explicit stage declarations with the intake-owned runtime intent."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from langgraph_system_generator.generator.intent import GenerationIntent, RuntimeKind
from langgraph_system_generator.utils.error_handling import GenerationError

ObjectiveStage = Literal["architecture_selection", "graph_design"]


class RuntimeObjectiveAdmission(BaseModel):
    """Records a comparison of declared categories, never execution evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: ObjectiveStage
    status: Literal["aligned", "not_evaluated"]
    reason: Literal[
        "matching_declaration",
        "intake_runtime_unknown",
        "stage_runtime_unknown",
        "assumed_intake_disagreement",
    ]
    intent_id: str
    expected_runtime_kind: RuntimeKind
    declared_runtime_kind: RuntimeKind


def declared_runtime_kind(value: object) -> RuntimeKind:
    """Normalize only recognized categorical claims from model responses."""
    if value == "application":
        return "application"
    if value == "notebook_authoring":
        return "notebook_authoring"
    return "unknown"


def check_runtime_objective(
    intent: GenerationIntent | None, declared: RuntimeKind, *, stage: ObjectiveStage
) -> RuntimeObjectiveAdmission | None:
    """Stop on a categorical contradiction without ranking free-form objectives."""
    if intent is None:
        return None
    expected = intent.runtime_kind
    if expected == "unknown":
        status = "not_evaluated"
        reason = "intake_runtime_unknown"
    elif declared == "unknown":
        status = "not_evaluated"
        reason = "stage_runtime_unknown"
    elif declared != expected and intent.application_objective.status != "explicit":
        status = "not_evaluated"
        reason = "assumed_intake_disagreement"
    elif declared != expected:
        raise GenerationError(
            "The proposed workflow changes the requested runtime objective.",
            code="runtime_objective_conflict",
            phase=stage,
            hint="State what the notebook should do when it runs and retry the request.",
            details={
                "intent_id": intent.intent_id,
                "expected_runtime_kind": expected,
                "declared_runtime_kind": declared,
            },
            status_code=422,
        )
    else:
        status = "aligned"
        reason = "matching_declaration"
    return RuntimeObjectiveAdmission(
        stage=stage,
        status=status,
        reason=reason,
        intent_id=intent.intent_id,
        expected_runtime_kind=expected,
        declared_runtime_kind=declared,
    )


class RuntimeOutputPlan(BaseModel):
    """A proposed graph output, with references to its state channel and writer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["application_result", "notebook_artifact"]
    state_field: str = Field(min_length=1, max_length=100)
    producer_node: str = Field(min_length=1, max_length=100)

    @property
    def runtime_kind(self) -> RuntimeKind:
        if self.kind == "notebook_artifact":
            return "notebook_authoring"
        return "application"
