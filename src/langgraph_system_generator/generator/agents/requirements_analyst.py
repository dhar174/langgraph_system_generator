"""Requirements Analyst agent for extracting structured constraints from user prompts."""

from __future__ import annotations


import json
import logging
from typing import Any, Dict, List, Mapping, Sequence, Set

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from langgraph_system_generator.generator.agents._llm import build_chat_llm
from langgraph_system_generator.generator.intent import (
    normalize_dialog_role,
    normalize_generation_intent,
)
from langgraph_system_generator.generator.state import (
    build_constraint_type_registry,
    Constraint,
    normalize_constraint_type,
    RequirementsAnalysis,
    RequirementsFeedback,
)
from langgraph_system_generator.generator.utils import (
    OutputLimitError,
    extract_json_from_llm_response,
    get_message_text,
)
from langgraph_system_generator.utils.error_handling import safe_exception_summary
from langgraph_system_generator.utils.config import ModelConfig, settings

logger = logging.getLogger(__name__)

CORE_CONSTRAINT_TYPES = ("goal", "runtime", "environment")
CONSTRAINT_TYPE_DESCRIPTIONS = {
    "goal": "The main objective, deliverable, or workflow outcome.",
    "tone": "Style, voice, or presentation constraints.",
    "length": "Length, scope, or detail expectations.",
    "structure": "Structural or organizational requirements.",
    "runtime": "Runtime behavior such as models, latency, budget, or iteration limits.",
    "environment": "Execution environment, dependencies, or platform targets.",
}
MISSING_INPUT_SUGGESTIONS = {
    "goal": "State the primary deliverable or workflow objective explicitly.",
    "runtime": "Add runtime constraints such as model choice, latency, budget, or retry limits.",
    "environment": "Describe the target environment, such as Colab, local Jupyter, deployment target, or required libraries.",
}


class RequirementsAnalyst:
    """Extracts structured constraints from user prompt."""

    def __init__(
        self,
        model: str | None = None,
        model_config: ModelConfig | None = None,
    ):
        self.llm = build_chat_llm(
            model=model,
            model_config=model_config,
            chat_openai_class=ChatOpenAI,
        )
        self.constraint_types = self._constraint_type_registry()

    def _constraint_type_registry(self) -> List[str]:
        """Return the current ordered registry of supported constraint types."""
        return build_constraint_type_registry(settings.requirements_constraint_types)

    def _build_analysis_prompt(self, *, dialog_mode: bool = False) -> SystemMessage:
        """Return the system prompt used for requirements extraction."""

        type_lines = []
        for constraint_type in self.constraint_types:
            description = CONSTRAINT_TYPE_DESCRIPTIONS.get(
                constraint_type,
                "Project-specific requirement category configured for this repository.",
            )
            type_lines.append(f'- "{constraint_type}": {description}')

        return SystemMessage(
            content=(
                "You are a requirements analyst. Extract structured constraints from the user's project description.\n\n"
                "Available constraint types:\n"
                f"{chr(10).join(type_lines)}\n\n"
                "Return a JSON object with this shape:\n"
                "{\n"
                '  "constraints": [\n'
                "    {\n"
                '      "type": "goal",\n'
                '      "value": "description",\n'
                '      "priority": 5,\n'
                '      "confidence": 0.0,\n'
                '      "explanation": "why this constraint was extracted"\n'
                "    }\n"
                "  ],\n"
                '  "clarification_questions": ["question to ask only if needed"],\n'
                '  "intent": {\n'
                '    "artifact_kind": {"value": null, "status": "unknown", "source": null},\n'
                '    "runtime_kind": "unknown",\n'
                '    "application_objective": {"value": null, "status": "unknown", "source": null},\n'
                '    "inputs": {"items": [], "status": "unknown"},\n'
                '    "outputs": {"items": [], "status": "unknown"},\n'
                '    "explicit_constraints": {"items": [], "status": "unknown"},\n'
                '    "required_capabilities": {"items": [], "status": "unknown"},\n'
                '    "success_scenarios": {"items": [], "status": "unknown"},\n'
                '    "runtime_credential_need": {"value": null, "status": "unknown", "source": null},\n'
                '    "requested_architecture": {"value": null, "status": "unknown", "source": null},\n'
                '    "inferred_strategy": {"value": null, "status": "unknown", "source": null}\n'
                '  }\n'
                "}\n\n"
                'FACT is {"value": "short description or null", "status": "explicit|assumed|ambiguous|unknown|unavailable", "source": {"role": "user|assistant|system|request_summary", "turn": 1} or null}.\n'
                'FACTS is {"items": [FACT], "status": "explicit|assumed|ambiguous|unknown|unavailable"}; use [] for unknown or unavailable.\n'
                "Use at most 12 items per list and 300 characters per value. Only mark free-text facts explicit when their value appears verbatim in the cited user turn; use assumed for paraphrases. Do not include credentials or raw dialog.\n"
                "Use runtime_kind application, notebook_authoring, or unknown. Separate the notebook deliverable from what its application does at runtime. An assistant that generates notebooks is a different runtime objective.\n"
                "The generated runtime's credential need is separate from the generation provider: value must be required or not_required; use status unknown and null when not specified. Do not infer an architecture from the word notebook.\n"
                "Rules:\n"
                "- Use only the available constraint types listed above.\n"
                "- Omit any constraint type that is not justified by the prompt.\n"
                "- Preserve prior constraints unless the latest dialog turn clearly supersedes them.\n"
                "- Priority is 1 (low) to 5 (high). Goals are usually priority 5.\n"
                "- Confidence is optional and should be between 0.0 and 1.0.\n"
                "- Explanations should be short and actionable.\n"
                "- Return valid JSON only."
                + (
                    "\n- Treat the input as a multi-turn requirements dialog. "
                    "Combine the latest user request with earlier turns and prior constraints."
                    if dialog_mode
                    else ""
                )
            )
        )

    def _normalize_dialog_messages(
        self,
        messages: Sequence[Mapping[str, Any] | str | Any],
    ) -> List[Dict[str, str]]:
        """Normalize supported dialog message shapes into role/content dictionaries."""

        normalized: List[Dict[str, str]] = []
        for message in messages:
            if isinstance(message, str):
                role = "user"
                content = message
            elif isinstance(message, Mapping):
                role = str(message.get("role") or message.get("type") or "user")
                content = str(message.get("content") or "")
            else:
                role = str(
                    getattr(message, "role", None)
                    or getattr(message, "type", None)
                    or message.__class__.__name__
                )
                content = str(getattr(message, "content", ""))

            role = normalize_dialog_role(role)
            content = content.strip()
            if content:
                normalized.append({"role": role, "content": content})

        return normalized

    def _dialog_to_prompt(self, messages: Sequence[Dict[str, str]]) -> str:
        """Render dialog turns into a compact model-facing transcript."""

        if not messages:
            return ""
        return "\n".join(
            f"{message['role']}: {message['content']}" for message in messages
        )

    def _constraint_merge_key(self, constraint: Constraint) -> tuple[str, str]:
        """Return the key used to de-duplicate constraints across dialog turns."""

        return (
            normalize_constraint_type(constraint.type),
            constraint.value.strip().lower(),
        )

    def _merge_constraints(
        self,
        prior_constraints: Sequence[Constraint] | None,
        extracted_constraints: Sequence[Constraint],
    ) -> tuple[List[Constraint], List[str]]:
        """Merge prior and newly extracted constraints with latest unique semantics."""

        prior = list(prior_constraints or [])
        extracted = list(extracted_constraints)
        merged: List[Constraint] = []
        seen: set[tuple[str, str]] = set()
        for constraint in [*prior, *extracted]:
            key = self._constraint_merge_key(constraint)
            if key in seen:
                continue
            seen.add(key)
            merged.append(constraint)

        changes: List[str] = []
        if prior:
            changes.append(f"Retained {len(prior)} prior constraint(s).")
        if extracted:
            changes.append(f"Added or refreshed {len(extracted)} dialog constraint(s).")
        if not prior and not extracted:
            changes.append("No constraints were extracted from the dialog.")

        return merged, changes

    def _parse_constraints_payload(self, payload: Any) -> List[Constraint]:
        """Convert model JSON into a list of constraints."""

        if isinstance(payload, dict):
            if "constraints" in payload:
                payload = payload["constraints"]
            elif {"type", "value"}.issubset(payload):
                payload = [payload]
            else:
                raise ValueError(
                    "Requirements payload did not contain a constraints array."
                )

        if not isinstance(payload, list):
            raise ValueError("Requirements payload must be a list of constraints.")

        constraints: List[Constraint] = []
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("Each extracted constraint must be an object.")
            raw_type = item.get("type")
            normalized_type = normalize_constraint_type(raw_type)
            if not normalized_type:
                raise ValueError(
                    "Each extracted constraint must include a non-empty type."
                )
            if normalized_type not in self.constraint_types:
                raise ValueError(
                    f"Unsupported constraint type '{raw_type}'. "
                    "Use one of the configured intake registry types."
                )
            constraint = Constraint(
                **{
                    **item,
                    "type": normalized_type,
                }
            )
            constraints.append(constraint)

        return constraints

    def _fallback_constraint(self, prompt: str) -> Constraint:
        """Create a conservative fallback constraint from the raw prompt."""

        return Constraint(
            type="goal",
            value=prompt[:200] if len(prompt) > 200 else prompt,
            priority=5,
            confidence=0.15,
            explanation=(
                "Fallback goal created from the raw prompt because structured "
                "requirements extraction was unavailable."
            ),
        )

    def _extract_clarification_questions(self, payload: Any) -> List[str]:
        """Return optional clarification questions from a model payload."""

        if not isinstance(payload, dict):
            return []
        raw_questions = payload.get("clarification_questions") or []
        if isinstance(raw_questions, str):
            raw_questions = [raw_questions]
        if not isinstance(raw_questions, list):
            return []
        questions: List[str] = []
        for raw_question in raw_questions:
            question = str(raw_question or "").strip()
            if question and question not in questions:
                questions.append(question)
        return questions

    def _detect_conflicts(self, constraints: List[Constraint]) -> List[str]:
        """Return conflicts where the same constraint type has divergent values."""

        values_by_type: Dict[str, Set[str]] = {}
        for constraint in constraints:
            values_by_type.setdefault(constraint.type, set()).add(
                constraint.value.strip().lower()
            )

        conflicts = []
        for constraint_type, distinct_values in values_by_type.items():
            if len(distinct_values) > 1:
                conflicts.append(
                    f"Conflicting {constraint_type} constraints were extracted from the prompt."
                )
        return conflicts

    def _missing_core_inputs(self, constraints: List[Constraint]) -> List[str]:
        """Return missing core requirement categories."""

        present = {
            normalize_constraint_type(constraint.type) for constraint in constraints
        }
        return [
            constraint_type
            for constraint_type in CORE_CONSTRAINT_TYPES
            if constraint_type not in present
        ]

    def _build_feedback(
        self,
        constraints: List[Constraint],
        *,
        fallback_used: bool,
        fallback_reason: str | None,
        dialog_turn_count: int = 1,
        clarification_questions: List[str] | None = None,
        constraint_changes: List[str] | None = None,
    ) -> RequirementsFeedback:
        """Build structured advisory feedback from parsed constraints."""

        missing_inputs = self._missing_core_inputs(constraints)
        conflicts = self._detect_conflicts(constraints)

        suggestions: List[str] = []
        if fallback_used:
            suggestions.append(
                "Clarify the main goal, runtime expectations, and target environment to improve requirements extraction."
            )
        for missing_input in missing_inputs:
            suggestion = MISSING_INPUT_SUGGESTIONS.get(missing_input)
            if suggestion and suggestion not in suggestions:
                suggestions.append(suggestion)
        if conflicts:
            suggestions.append(
                "Resolve conflicting prompt instructions so the generator can pick a single interpretation."
            )
        for question in clarification_questions or []:
            suggestions.append(f"Clarify: {question}")

        return RequirementsFeedback(
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            missing_inputs=missing_inputs,
            conflicts=conflicts,
            suggestions=suggestions,
            available_constraint_types=list(self.constraint_types),
            dialog_turn_count=max(dialog_turn_count, 1),
            clarification_questions=list(clarification_questions or []),
            constraint_changes=list(constraint_changes or []),
        )

    async def analyze(self, prompt: str) -> RequirementsAnalysis:
        """Extract structured constraints and feedback from a user prompt."""

        analysis_prompt = self._build_analysis_prompt()
        user_message = HumanMessage(content=prompt)

        fallback_used = False
        fallback_reason: str | None = None
        clarification_questions: List[str] = []
        constraints_data: Any = None
        response_received = False

        try:
            response = await self.llm.ainvoke([analysis_prompt, user_message])
            response_received = True
            constraints_data = extract_json_from_llm_response(
                get_message_text(response)
            )
            clarification_questions = self._extract_clarification_questions(
                constraints_data
            )
            constraints = self._parse_constraints_payload(constraints_data)
            if not constraints:
                raise ValueError(
                    "No constraints were extracted from the model response."
                )
        except (ValueError, KeyError, TypeError) as exc:
            if not response_received and not isinstance(exc, OutputLimitError):
                raise
            fallback_used = True
            fallback_reason = (
                f"Requirements extraction fallback used: {safe_exception_summary(exc)}"
            )
            logger.warning(fallback_reason)
            constraints = [self._fallback_constraint(prompt)]

        feedback = self._build_feedback(
            constraints,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            clarification_questions=clarification_questions,
        )
        intent = normalize_generation_intent(
            prompt,
            payload=constraints_data.get("intent") if isinstance(constraints_data, dict) else None,
            unavailable=not isinstance(constraints_data, dict) or constraints_data.get("intent") is None,
        )
        return RequirementsAnalysis(constraints=constraints, feedback=feedback, generation_intent=intent)

    async def analyze_dialog(
        self,
        messages: Sequence[Mapping[str, Any] | str | Any],
        *,
        existing_constraints: Sequence[Constraint] | None = None,
        prompt_summary: str | None = None,
    ) -> RequirementsAnalysis:
        """Extract constraints from the dialog and use the summary only for intent."""

        normalized_messages = self._normalize_dialog_messages(messages)
        dialog_text = self._dialog_to_prompt(normalized_messages)
        if not dialog_text:
            analysis = await self.analyze("")
            if prompt_summary:
                intent = normalize_generation_intent(
                    prompt_summary, messages, unavailable=True
                )
                return analysis.model_copy(update={"generation_intent": intent})
            return analysis

        summary_note = ""
        if prompt_summary and not any(
            message["role"] == "user" and message["content"] == prompt_summary.strip()
            for message in normalized_messages
        ):
            summary_note = (
                "\n\nSeparate request summary for intent only (not a dialog turn):\n"
                f"{prompt_summary}\n"
                "Use this only to interpret intent, never to add or alter constraints. "
                "Actual user dialog turns take precedence on conflict. "
                "If cited, its role is request_summary and its turn is "
                f"{len(normalized_messages) + 1}; it is not user-turn provenance."
            )

        prior_payload = [
            constraint.model_dump(mode="json")
            for constraint in (existing_constraints or [])
        ]
        user_message = HumanMessage(
            content=(
                "Requirements dialog transcript:\n"
                f"{dialog_text}\n\n"
                "Prior constraints already accepted by the generator:\n"
                f"{json.dumps(prior_payload, indent=2)}\n\n"
                "Return the full refined constraint set that should drive generation."
                f"{summary_note}"
            )
        )

        fallback_used = False
        fallback_reason: str | None = None
        clarification_questions: List[str] = []
        constraints_data: Any = None
        response_received = False

        try:
            response = await self.llm.ainvoke(
                [self._build_analysis_prompt(dialog_mode=True), user_message]
            )
            response_received = True
            constraints_data = extract_json_from_llm_response(
                get_message_text(response)
            )
            clarification_questions = self._extract_clarification_questions(
                constraints_data
            )
            parsed_constraints = self._parse_constraints_payload(constraints_data)
            if not parsed_constraints and not existing_constraints:
                raise ValueError(
                    "No constraints were extracted from the model response."
                )
        except (ValueError, KeyError, TypeError) as exc:
            if not response_received and not isinstance(exc, OutputLimitError):
                raise
            fallback_used = True
            fallback_reason = (
                f"Requirements dialog fallback used: {safe_exception_summary(exc)}"
            )
            logger.warning(fallback_reason)
            parsed_constraints = [self._fallback_constraint(dialog_text)]

        constraints, changes = self._merge_constraints(
            existing_constraints,
            parsed_constraints,
        )
        if len(normalized_messages) > 1 and not clarification_questions:
            changes.append(
                f"Analyzed {len(normalized_messages)} dialog turn(s) for refinement."
            )

        feedback = self._build_feedback(
            constraints,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            dialog_turn_count=len(normalized_messages),
            clarification_questions=clarification_questions,
            constraint_changes=changes,
        )
        intent = normalize_generation_intent(
            prompt_summary or "",
            normalized_messages,
            payload=constraints_data.get("intent") if isinstance(constraints_data, dict) else None,
            unavailable=not isinstance(constraints_data, dict) or constraints_data.get("intent") is None,
        )
        return RequirementsAnalysis(constraints=constraints, feedback=feedback, generation_intent=intent)
