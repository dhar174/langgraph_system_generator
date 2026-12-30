"""Compare explicit stage declarations with the intake-owned runtime intent."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from langgraph_system_generator.generator.intent import GenerationIntent, RuntimeKind

ObjectiveStage = Literal["architecture_selection", "graph_design"]


class RuntimeObjectiveAdmission(BaseModel):
    """Records a comparison of declared categories, never execution evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: ObjectiveStage
    status: Literal["not_evaluated"] = "not_evaluated"
    reason: Literal[
        "category_agreement_only",
        "intake_runtime_unknown",
        "stage_runtime_unknown",
        "category_disagreement",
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
    """Report category agreement without treating either model claim as proof."""
    if intent is None:
        return None
    expected = intent.runtime_kind
    if expected == "unknown":
        reason = "intake_runtime_unknown"
    elif declared == "unknown":
        reason = "stage_runtime_unknown"
    elif declared != expected:
        reason = "category_disagreement"
    else:
        reason = "category_agreement_only"
    return RuntimeObjectiveAdmission(
        stage=stage,
        reason=reason,
        intent_id=intent.intent_id,
        expected_runtime_kind=expected,
        declared_runtime_kind=declared,
    )


class RuntimeOutputPlan(BaseModel):
    """A proposed graph output, with references to its state channel and writer."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    kind: Literal["application_result", "notebook_artifact"]
    state_field: str = Field(min_length=1, max_length=100)
    producer_node: str = Field(min_length=1, max_length=100)

    @property
    def runtime_kind(self) -> RuntimeKind:
        if self.kind == "notebook_artifact":
            return "notebook_authoring"
        return "application"
