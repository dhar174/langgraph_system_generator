"""Candidate-bound checks requested through generator stage handoffs."""

import ast

from langgraph_system_generator.generator.state import CellSpec, QAReport, StageHandoff


def _checkpoint_free_report(cells: list[CellSpec], workflow: dict) -> QAReport | None:
    schema = (workflow.get("graph_exports") or {}).get("schema") or {}
    if schema.get("checkpointing", workflow.get("checkpointing")) is not False:
        return None
    graph_name = schema.get(
        "compiled_graph_variable", workflow.get("compiled_graph_variable", "graph")
    )
    graph_methods = set()
    for cell in cells:
        if cell.section != "execution" or cell.cell_type != "code":
            continue
        try:
            tree = ast.parse(cell.content)
        except SyntaxError:
            return None  # The notebook syntax rule reports this separately.
        graph_methods.update(
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == graph_name
        )
    reads_checkpoint = bool(graph_methods & {"get_state", "aget_state"})
    if not reads_checkpoint and not graph_methods & {
        "invoke",
        "ainvoke",
        "stream",
        "astream",
    }:
        return None
    return QAReport(
        check_name="Checkpoint-free notebook execution",
        rule_id="checkpoint_free_execution",
        passed=not reads_checkpoint,
        message=(
            "The execution cell reads checkpointed state from a graph designed without a checkpointer."
            if reads_checkpoint
            else "The execution cell invokes or streams the graph without reading checkpointed state."
        ),
        severity="error" if reads_checkpoint else "info",
        category="docs_alignment",
        suggestions=["Use the invocation result or the final streamed state."]
        if reads_checkpoint
        else [],
    )


def evaluate_stage_handoffs(
    handoffs: list[StageHandoff],
    reports: list[QAReport],
    cells: list[CellSpec],
    workflow: dict,
    candidate: str | None,
) -> tuple[list[QAReport], list[dict]]:
    """Use independent QA evidence to close a concern, or carry it to the manifest."""
    if any(item.check == "checkpoint_free_execution" for item in handoffs):
        checkpoint_report = _checkpoint_free_report(cells, workflow)
        if checkpoint_report is not None:
            reports = [*reports, checkpoint_report]
    dispositions = []
    for item in handoffs:
        matching = [report for report in reports if report.rule_id == item.check]
        status = "carried_forward"
        if matching:
            status = (
                "resolved"
                if all(report.passed for report in matching)
                else "failed_check"
            )
        dispositions.append(
            {
                "concern_id": item.concern_id,
                "status": status,
                "check": item.check,
                "candidate_id": candidate if matching else None,
            }
        )
    return reports, dispositions
