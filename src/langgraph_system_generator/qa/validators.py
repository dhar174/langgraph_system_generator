"""Notebook validation system for QA checks."""

from __future__ import annotations

import ast
import builtins
import difflib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

import nbformat
from nbformat import NotebookNode

from langgraph_system_generator.generator.canonical_router import canonical_router
from langgraph_system_generator.generator.state import QAReport

_BUILTIN_NAMES = set(dir(builtins))


def _cell_source(cell: NotebookNode) -> str:
    """Return a normalized string source for an nbformat cell."""

    source = cell.source or ""
    if isinstance(source, str):
        return source
    return "".join(source)


def _call_name(node: ast.AST) -> str:
    """Return a dotted best-effort name for a call target."""

    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _target_names(node: ast.AST) -> set[str]:
    """Collect assigned target names from a target node."""

    names: set[str] = set()
    if isinstance(node, ast.Name):
        names.add(node.id)
    elif isinstance(node, ast.Attribute):
        target_name = _call_name(node)
        if target_name:
            names.add(target_name)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for element in node.elts:
            names.update(_target_names(element))
    return names


def _node_is_symbol(node: ast.AST, symbol: str) -> bool:
    """Return True when an AST node refers to a target symbol or literal."""

    if isinstance(node, ast.Name):
        return node.id == symbol
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == symbol
    return False


def _literal_string(node: ast.AST) -> str | None:
    """Return a string literal value when an AST node is a simple string."""

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _literal_python_value(node: ast.AST) -> object | None:
    """Return a literal Python value when an AST node is fully static."""

    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None


def _dict_string_keys(node: ast.AST) -> set[str]:
    """Return literal string keys from a dictionary AST node."""

    if not isinstance(node, ast.Dict):
        return set()
    keys: set[str] = set()
    for key in node.keys:
        value = _literal_string(key) if key is not None else None
        if value:
            keys.add(value)
    return keys


def _referenced_names(node: ast.AST) -> set[str]:
    """Collect best-effort symbol and attribute names referenced by a node."""

    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
            dotted_name = _call_name(child)
            if dotted_name:
                names.add(dotted_name)
    return names


def _has_deny_by_default_http_guard(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    broad_arg_names: set[str],
) -> bool:
    """Return True when a network tool enforces an allowlist-style guard."""

    guard_terms = {
        "allowlist",
        "allow_list",
        "allowlisted",
        "allowed",
        "approved",
        "trusted",
        "deny",
        "block",
        "blocked",
    }
    target_terms = {
        "host",
        "hostname",
        "domain",
        "endpoint",
        "netloc",
        *broad_arg_names,
    }

    for child in ast.walk(node):
        if not isinstance(child, ast.If):
            continue
        test_text = ast.unparse(child.test).lower()
        names = {name.lower() for name in _referenced_names(child.test)}
        references_target = bool(names & target_terms) or any(
            term in test_text for term in target_terms
        )
        references_guard = any(
            term in test_text or any(term in name for name in names)
            for term in guard_terms
        )
        blocks_request = any(
            isinstance(descendant, ast.Raise)
            for statement in child.body
            for descendant in ast.walk(statement)
        )
        if references_target and references_guard and blocks_request:
            return True
    return False


def _dict_value_for_key(node: ast.AST, key_name: str) -> ast.AST | None:
    """Return a dictionary value for a literal string key."""

    if not isinstance(node, ast.Dict):
        return None
    for key, value in zip(node.keys, node.values):
        if key is not None and _literal_string(key) == key_name:
            return value
    return None


def _keyword_value(node: ast.Call, keyword_name: str) -> ast.AST | None:
    """Return a keyword argument value from a call if present."""

    for keyword in node.keywords:
        if keyword.arg == keyword_name:
            return keyword.value
    return None


def _annotation_uses_annotated(node: ast.AST | None) -> bool:
    """Return True when a type annotation uses typing.Annotated."""

    if node is None:
        return False
    if isinstance(node, ast.Subscript):
        call_name = _call_name(node.value)
        return call_name.endswith("Annotated")
    return False


def _class_base_names(node: ast.ClassDef) -> set[str]:
    """Return dotted names for a class' base expressions."""

    return {_call_name(base) for base in node.bases if _call_name(base)}


def _is_graph_boundary_symbol(name: str) -> bool:
    """Return True for START/END symbols, including dotted imports."""

    return name in {"__end__"} or name.rsplit(".", 1)[-1] in {"START", "END"}


@dataclass(frozen=True)
class CodeCellMapping:
    """Line mapping from concatenated notebook code to an originating cell."""

    cell_index: int
    section: Optional[str]
    start_line: int
    end_line: int
    source: str


@dataclass
class NotebookValidationContext:
    """Resolved notebook context shared by validator rules."""

    path: Path
    notebook: NotebookNode
    code_cells: List[NotebookNode]
    code_content: str
    code_mappings: List[CodeCellMapping]
    _ast_tree: ast.Module | None = None
    _syntax_error: SyntaxError | None = None
    _ast_loaded: bool = False

    @classmethod
    def from_notebook(
        cls, notebook_path: str | Path, notebook: NotebookNode
    ) -> "NotebookValidationContext":
        """Build context from an already-loaded notebook."""

        code_cells = [cell for cell in notebook.cells if cell.cell_type == "code"]
        parts: List[str] = []
        mappings: List[CodeCellMapping] = []
        current_line = 1

        for cell_index, cell in enumerate(code_cells):
            source = _cell_source(cell)
            parts.append(source)
            line_count = len(source.splitlines()) or 1
            mappings.append(
                CodeCellMapping(
                    cell_index=cell_index,
                    section=cell.metadata.get("section"),
                    start_line=current_line,
                    end_line=current_line + line_count - 1,
                    source=source,
                )
            )
            current_line += line_count + 1

        return cls(
            path=Path(notebook_path),
            notebook=notebook,
            code_cells=code_cells,
            code_content="\n\n".join(parts),
            code_mappings=mappings,
        )

    def ast_tree(self) -> ast.Module | None:
        """Return the parsed notebook AST, caching syntax failures."""

        if self._ast_loaded:
            return self._ast_tree

        self._ast_loaded = True
        try:
            self._ast_tree = ast.parse(self.code_content or "")
        except SyntaxError as exc:
            self._syntax_error = exc
            self._ast_tree = None
        return self._ast_tree

    @property
    def syntax_error(self) -> SyntaxError | None:
        """Return the cached syntax error, if parsing failed."""

        self.ast_tree()
        return self._syntax_error

    def resolve_line(self, lineno: int | None) -> Dict[str, object]:
        """Map a global AST line back to a notebook code cell."""

        if lineno is None:
            return {}

        for mapping in self.code_mappings:
            if mapping.start_line <= lineno <= mapping.end_line:
                source_lines = mapping.source.splitlines()
                line_in_cell = lineno - mapping.start_line + 1
                source_line = (
                    source_lines[line_in_cell - 1]
                    if 0 < line_in_cell <= len(source_lines)
                    else ""
                )
                return {
                    "line": lineno,
                    "cell_index": mapping.cell_index,
                    "cell_section": mapping.section,
                    "line_in_cell": line_in_cell,
                    "source_line": source_line,
                }

        return {"line": lineno}


class QAValidationRule:
    """Base class for registry-backed notebook validation rules."""

    rule_id = "qa_rule"
    check_name = "QA Rule"
    category = "general"
    failure_severity = "error"
    repairable = False

    def passed_report(
        self, message: str, *, evidence: Dict[str, object] | None = None
    ) -> QAReport:
        """Return a successful QA report."""

        return QAReport(
            check_name=self.check_name,
            passed=True,
            message=message,
            rule_id=self.rule_id,
            severity="info",
            category=self.category,
            repairable=self.repairable,
            evidence=evidence or {},
        )

    def failed_report(
        self,
        message: str,
        *,
        suggestions: Sequence[str] | None = None,
        evidence: Dict[str, object] | None = None,
    ) -> QAReport:
        """Return a failed QA report."""

        return QAReport(
            check_name=self.check_name,
            passed=False,
            message=message,
            rule_id=self.rule_id,
            severity=self.failure_severity,
            category=self.category,
            repairable=self.repairable,
            suggestions=list(suggestions or []),
            evidence=evidence or {},
        )

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        """Validate the notebook and return a structured QA report."""

        raise NotImplementedError


class PlaceholderRule(QAValidationRule):
    """Detect placeholder text that should not ship in notebooks."""

    rule_id = "placeholder_content"
    check_name = "No Placeholders"
    category = "content"
    repairable = True

    def __init__(self, placeholder_patterns: Sequence[str]):
        self.placeholder_patterns = list(placeholder_patterns)

    def validate(self, context: NotebookValidationContext) -> QAReport:
        content = "\n".join(_cell_source(cell) for cell in context.notebook.cells)
        found_placeholders: List[str] = []
        evidence: Dict[str, object] = {"patterns": []}

        for pattern in self.placeholder_patterns:
            if pattern == "...":
                matches = re.findall(r"(?m)^\s*\.\.\.\s*$", content)
                count = len(matches)
            else:
                count = content.count(pattern)

            if count > 0:
                found_placeholders.append(f"{pattern} ({count}x)")
                evidence["patterns"].append({"pattern": pattern, "count": count})

        if found_placeholders:
            return self.failed_report(
                f"Found placeholders: {', '.join(found_placeholders)}",
                suggestions=[
                    "Replace TODO/FIXME markers with real implementation details.",
                    "Remove placeholder ellipsis and scaffold comments from code cells.",
                ],
                evidence=evidence,
            )

        return self.passed_report(
            "No placeholders found in notebook.",
            evidence={"patterns": []},
        )


class RequiredSectionsRule(QAValidationRule):
    """Ensure required notebook sections exist in cell metadata."""

    rule_id = "required_sections"
    check_name = "Required Sections"
    category = "structure"
    repairable = True

    def __init__(self, required_sections: Sequence[str]):
        self.required_sections = list(required_sections)

    def validate(self, context: NotebookValidationContext) -> QAReport:
        present_sections = {
            cell.metadata.get("section")
            for cell in context.notebook.cells
            if cell.metadata.get("section")
        }
        missing_sections = sorted(set(self.required_sections) - present_sections)

        if missing_sections:
            return self.failed_report(
                f"Missing required sections: {', '.join(missing_sections)}",
                suggestions=[
                    f"Add notebook cells tagged with section metadata for: {', '.join(missing_sections)}.",
                    "Ensure setup, config, graph, and execution sections are present.",
                ],
                evidence={
                    "present_sections": sorted(present_sections),
                    "missing_sections": missing_sections,
                },
            )

        return self.passed_report(
            f"All required sections present: {', '.join(sorted(present_sections))}.",
            evidence={"present_sections": sorted(present_sections)},
        )


class RequiredImportsRule(QAValidationRule):
    """Verify required LangGraph import symbols via parsed imports."""

    rule_id = "required_import_symbols"
    check_name = "Required Imports"
    category = "imports"
    repairable = True

    def __init__(self, required_symbols: Sequence[str]):
        self.required_symbols = list(required_symbols)

    def validate(self, context: NotebookValidationContext) -> QAReport:
        imported_modules: set[str] = set()
        imported_names: set[str] = set()

        for cell in context.code_cells:
            try:
                tree = ast.parse(_cell_source(cell))
            except SyntaxError:
                continue

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported_modules.add(alias.name)
                        imported_names.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    imported_modules.add(module)
                    for alias in node.names:
                        imported_names.add(alias.asname or alias.name)

        missing_symbols: List[str] = []
        for symbol in self.required_symbols:
            if symbol == "langgraph":
                if not any(
                    module.startswith("langgraph") for module in imported_modules
                ):
                    missing_symbols.append(symbol)
            elif symbol not in imported_names:
                missing_symbols.append(symbol)

        if missing_symbols:
            return self.failed_report(
                f"Missing required imports: {', '.join(missing_symbols)}",
                suggestions=[
                    f"Add parsed import statements for: {', '.join(missing_symbols)}.",
                    "Import StateGraph and END from langgraph.graph before graph construction.",
                ],
                evidence={
                    "missing_symbols": missing_symbols,
                    "imported_modules": sorted(imported_modules),
                    "imported_names": sorted(imported_names),
                },
            )

        return self.passed_report(
            "All required imports are present via parsed import statements.",
            evidence={
                "imported_modules": sorted(imported_modules),
                "imported_names": sorted(imported_names),
            },
        )


class PythonSyntaxRule(QAValidationRule):
    """Parse notebook code as Python and surface precise syntax evidence."""

    rule_id = "python_syntax"
    check_name = "Python Syntax"
    category = "syntax"
    repairable = True

    def validate(self, context: NotebookValidationContext) -> QAReport:
        if not context.code_cells:
            return self.failed_report(
                "No code cells found in notebook.",
                suggestions=["Add code cells implementing the workflow graph."],
                evidence={"code_cell_count": 0},
            )

        if context.ast_tree() is None:
            syntax_error = context.syntax_error
            line_evidence = context.resolve_line(getattr(syntax_error, "lineno", None))
            return self.failed_report(
                (
                    f"Syntax error in notebook code: {syntax_error.msg} at line "
                    f"{syntax_error.lineno}"
                ),
                suggestions=[
                    "Fix Python syntax errors before attempting execution.",
                    "Check colons, parentheses, and indentation in code cells.",
                ],
                evidence={
                    "syntax_error": {
                        "message": syntax_error.msg,
                        "offset": syntax_error.offset,
                        **line_evidence,
                    }
                },
            )

        return self.passed_report(
            "Notebook code parses as valid Python.",
            evidence={"code_cell_count": len(context.code_cells)},
        )


class UndefinedNameRule(QAValidationRule):
    """Detect likely undefined-name typos in common top-level notebook code paths."""

    rule_id = "undefined_names"
    check_name = "Undefined Names"
    category = "symbols"
    repairable = True
    failure_severity = "warning"

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        tree = context.ast_tree()
        if tree is None:
            return None

        class _TopLevelLoadNameVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.load_names: List[ast.Name] = []

            def visit_Name(self, node: ast.Name) -> None:
                if isinstance(node.ctx, ast.Load):
                    self.load_names.append(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: ARG002
                return

            def visit_AsyncFunctionDef(
                self, node: ast.AsyncFunctionDef  # noqa: ARG002
            ) -> None:
                return

            def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: ARG002
                return

            def visit_Lambda(self, node: ast.Lambda) -> None:  # noqa: ARG002
                return

            def visit_ListComp(self, node: ast.ListComp) -> None:  # noqa: ARG002
                return

            def visit_SetComp(self, node: ast.SetComp) -> None:  # noqa: ARG002
                return

            def visit_DictComp(self, node: ast.DictComp) -> None:  # noqa: ARG002
                return

            def visit_GeneratorExp(
                self, node: ast.GeneratorExp  # noqa: ARG002
            ) -> None:
                return

        undefined_names: List[Dict[str, object]] = []

        def _record_undefined_from(
            node: ast.AST | None, currently_defined: set[str]
        ) -> None:
            if node is None:
                return

            visitor = _TopLevelLoadNameVisitor()
            visitor.visit(node)
            for load_name in visitor.load_names:
                name = load_name.id
                if name in currently_defined or name in _BUILTIN_NAMES:
                    continue
                if name in {"True", "False", "None"}:
                    continue
                suggestion = difflib.get_close_matches(
                    name, sorted(currently_defined), n=1, cutoff=0.75
                )
                undefined_names.append(
                    {
                        "name": name,
                        "suggestion": suggestion[0] if suggestion else None,
                        **context.resolve_line(getattr(load_name, "lineno", None)),
                    }
                )

        def _scan_block(
            statements: Sequence[ast.stmt], currently_defined: set[str]
        ) -> set[str]:
            scoped_names = set(currently_defined)
            for statement in statements:
                _scan_statement(statement, scoped_names)
            return scoped_names

        def _scan_statement(statement: ast.stmt, currently_defined: set[str]) -> None:
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    currently_defined.add(alias.asname or alias.name.split(".")[0])
                return

            if isinstance(statement, ast.ImportFrom):
                for alias in statement.names:
                    currently_defined.add(alias.asname or alias.name)
                return

            if isinstance(
                statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                currently_defined.add(statement.name)
                return

            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    _record_undefined_from(target, currently_defined)
                _record_undefined_from(statement.value, currently_defined)
                for target in statement.targets:
                    currently_defined.update(_target_names(target))
                return

            if isinstance(statement, ast.AnnAssign):
                _record_undefined_from(statement.target, currently_defined)
                _record_undefined_from(statement.annotation, currently_defined)
                _record_undefined_from(statement.value, currently_defined)
                currently_defined.update(_target_names(statement.target))
                return

            if isinstance(statement, ast.AugAssign):
                _record_undefined_from(statement.target, currently_defined)
                _record_undefined_from(statement.value, currently_defined)
                currently_defined.update(_target_names(statement.target))
                return

            if isinstance(statement, (ast.For, ast.AsyncFor)):
                _record_undefined_from(statement.iter, currently_defined)
                currently_defined.update(_target_names(statement.target))
                currently_defined.update(
                    _scan_block(statement.body, set(currently_defined))
                )
                currently_defined.update(
                    _scan_block(statement.orelse, set(currently_defined))
                )
                return

            if isinstance(statement, (ast.With, ast.AsyncWith)):
                for item in statement.items:
                    _record_undefined_from(item.context_expr, currently_defined)
                    _record_undefined_from(item.optional_vars, currently_defined)
                for item in statement.items:
                    if item.optional_vars is not None:
                        currently_defined.update(_target_names(item.optional_vars))
                currently_defined.update(
                    _scan_block(statement.body, set(currently_defined))
                )
                return

            if isinstance(statement, ast.If):
                _record_undefined_from(statement.test, currently_defined)
                currently_defined.update(
                    _scan_block(statement.body, set(currently_defined))
                )
                currently_defined.update(
                    _scan_block(statement.orelse, set(currently_defined))
                )
                return

            if isinstance(statement, ast.While):
                _record_undefined_from(statement.test, currently_defined)
                currently_defined.update(
                    _scan_block(statement.body, set(currently_defined))
                )
                currently_defined.update(
                    _scan_block(statement.orelse, set(currently_defined))
                )
                return

            if isinstance(statement, ast.Try):
                currently_defined.update(
                    _scan_block(statement.body, set(currently_defined))
                )
                for handler in statement.handlers:
                    handler_scope = set(currently_defined)
                    _record_undefined_from(handler.type, handler_scope)
                    if handler.name:
                        handler_scope.add(handler.name)
                    currently_defined.update(_scan_block(handler.body, handler_scope))
                currently_defined.update(
                    _scan_block(statement.orelse, set(currently_defined))
                )
                currently_defined.update(
                    _scan_block(statement.finalbody, set(currently_defined))
                )
                return

            _record_undefined_from(statement, currently_defined)

        defined_names = _scan_block(tree.body, set())

        if undefined_names:
            first_issue = undefined_names[0]
            name = str(first_issue["name"])
            suggestion = first_issue.get("suggestion")
            suggestion_text = (
                f" Did you mean '{suggestion}'?" if isinstance(suggestion, str) else ""
            )
            return self.failed_report(
                f"Likely undefined name '{name}' detected in notebook code.{suggestion_text}",
                suggestions=[
                    f"Define or import '{name}' before it is used.",
                    "Check for small naming typos between graph objects and execution cells.",
                ],
                evidence={"undefined_names": undefined_names},
            )

        return self.passed_report(
            "No likely undefined-name issues were detected in top-level notebook code.",
            evidence={"defined_names": sorted(defined_names)},
        )


class GraphStructureRule(QAValidationRule):
    """Validate graph construction using parsed AST call structure, not substring search."""

    rule_id = "graph_structure"
    check_name = "Graph Compilation"
    category = "graph_structure"
    repairable = True

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        if not context.code_cells:
            return self.failed_report(
                "No code cells found in notebook.",
                suggestions=["Add code cells to implement the graph."],
                evidence={"code_cell_count": 0},
            )

        tree = context.ast_tree()
        if tree is None:
            return None

        stategraph_calls: List[Dict[str, object]] = []
        compile_calls: List[Dict[str, object]] = []
        entrypoint_calls: List[Dict[str, object]] = []
        terminal_calls: List[Dict[str, object]] = []

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue

            call_name = _call_name(node.func)
            call_evidence = {
                "call_name": call_name,
                **context.resolve_line(getattr(node, "lineno", None)),
            }

            if call_name.endswith("StateGraph"):
                stategraph_calls.append(call_evidence)
            elif call_name.endswith(".compile"):
                compile_calls.append(call_evidence)
            elif call_name.endswith(".set_entry_point"):
                entrypoint_calls.append(call_evidence)
            elif call_name.endswith(".add_edge") and len(node.args) >= 2:
                if _node_is_symbol(node.args[0], "START"):
                    entrypoint_calls.append(call_evidence)
                if _node_is_symbol(node.args[1], "END"):
                    terminal_calls.append(call_evidence)
            elif call_name.endswith(".set_finish_point"):
                terminal_calls.append(call_evidence)
            elif call_name.endswith(".add_conditional_edges"):
                for argument in [
                    *node.args,
                    *(keyword.value for keyword in node.keywords),
                ]:
                    if isinstance(argument, ast.Dict):
                        for value in argument.values:
                            if _node_is_symbol(value, "END"):
                                terminal_calls.append(call_evidence)
                                break

        if not stategraph_calls:
            return self.failed_report(
                "No StateGraph construction found in notebook.",
                suggestions=[
                    "Add StateGraph construction code.",
                    "Instantiate a StateGraph before wiring nodes and edges.",
                ],
                evidence={"stategraph_calls": [], "compile_calls": compile_calls},
            )

        if not compile_calls:
            return self.failed_report(
                "Graph compilation step (.compile()) not found.",
                suggestions=[
                    "Add graph.compile() or workflow.compile() before execution.",
                    "Ensure the built graph is compiled before invoking it.",
                ],
                evidence={
                    "stategraph_calls": stategraph_calls,
                    "compile_calls": [],
                },
            )

        if not entrypoint_calls:
            return self.failed_report(
                "Graph entry point wiring not found (set_entry_point() or START edge).",
                suggestions=[
                    "Configure the graph entry point with set_entry_point() or START routing.",
                ],
                evidence={
                    "stategraph_calls": stategraph_calls,
                    "compile_calls": compile_calls,
                    "entrypoint_calls": [],
                },
            )

        if not terminal_calls:
            return self.failed_report(
                "No terminal path to END found in notebook.",
                suggestions=[
                    "Wire at least one graph path to END or use set_finish_point().",
                ],
                evidence={
                    "stategraph_calls": stategraph_calls,
                    "compile_calls": compile_calls,
                    "entrypoint_calls": entrypoint_calls,
                    "terminal_calls": [],
                },
            )

        return self.passed_report(
            "Notebook code contains parsed StateGraph construction, entry wiring, and compilation.",
            evidence={
                "stategraph_calls": stategraph_calls,
                "compile_calls": compile_calls,
                "entrypoint_calls": entrypoint_calls,
                "terminal_calls": terminal_calls,
            },
        )


class CanonicalSectionOrderRule(QAValidationRule):
    """Ensure generated notebook sections follow the public execution contract."""

    rule_id = "canonical_section_order"
    check_name = "Canonical Section Order"
    category = "notebook_contract"
    failure_severity = "error"
    repairable = False

    CANONICAL_ORDER = [
        "intro",
        "setup",
        "config",
        "state",
        "tools",
        "nodes",
        "graph",
        "execution",
        "export",
        "troubleshooting",
    ]
    SECTION_ALIASES = {"state_definition": "state"}

    def validate(self, context: NotebookValidationContext) -> QAReport:
        section_positions = {
            section: index for index, section in enumerate(self.CANONICAL_ORDER)
        }
        seen_sections: list[dict[str, Any]] = []
        last_position = -1
        violations: list[dict[str, Any]] = []

        for cell_index, cell in enumerate(context.notebook.cells):
            raw_section = cell.metadata.get("section")
            section = self.SECTION_ALIASES.get(raw_section, raw_section)
            if section not in section_positions:
                continue
            position = section_positions[section]
            seen_sections.append(
                {
                    "section": raw_section,
                    "canonical_section": section,
                    "cell_index": cell_index,
                    "position": position,
                }
            )
            if position < last_position:
                violations.append(
                    {
                        "section": raw_section,
                        "canonical_section": section,
                        "cell_index": cell_index,
                    }
                )
            last_position = max(last_position, position)

        if violations:
            return self.failed_report(
                "Notebook sections are not in canonical order.",
                suggestions=[
                    "Render final notebooks in intro, setup, config, state, tools, nodes, graph, execution, export, troubleshooting order.",
                    "Preserve leading unsectioned preamble cells before canonical sections.",
                ],
                evidence={
                    "canonical_order": self.CANONICAL_ORDER,
                    "seen_sections": seen_sections,
                    "violations": violations,
                },
            )

        return self.passed_report(
            "Notebook sections follow the canonical execution order.",
            evidence={
                "canonical_order": self.CANONICAL_ORDER,
                "seen_sections": seen_sections,
            },
        )


class LangGraphTopologyRule(QAValidationRule):
    """Validate final notebook graph topology beyond basic compile presence."""

    rule_id = "langgraph_topology"
    check_name = "LangGraph Topology"
    category = "graph_structure"
    failure_severity = "error"
    repairable = False

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        tree = context.ast_tree()
        if tree is None:
            return None

        function_defs: dict[str, list[dict[str, object]]] = {}
        node_registrations: list[dict[str, object]] = []
        edge_registrations: list[dict[str, object]] = []

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_defs.setdefault(node.name, []).append(
                    context.resolve_line(getattr(node, "lineno", None))
                )
                continue

            if not isinstance(node, ast.Call):
                continue
            call_name = _call_name(node.func)
            if call_name.endswith(".add_node") and node.args:
                node_id = _literal_string(node.args[0])
                if node_id:
                    handler_name = (
                        _call_name(node.args[1]) if len(node.args) > 1 else ""
                    )
                    node_registrations.append(
                        {
                            "node": node_id,
                            "handler": handler_name,
                            **context.resolve_line(getattr(node, "lineno", None)),
                        }
                    )
            elif call_name.endswith(".add_edge") and len(node.args) >= 2:
                source = _literal_string(node.args[0]) or _call_name(node.args[0])
                target = _literal_string(node.args[1]) or _call_name(node.args[1])
                edge_registrations.append(
                    {
                        "source": source,
                        "target": target,
                        **context.resolve_line(getattr(node, "lineno", None)),
                    }
                )
            elif call_name.endswith(".add_conditional_edges"):
                source_arg = (
                    node.args[0] if node.args else _keyword_value(node, "source")
                )
                path_map = (
                    node.args[2]
                    if len(node.args) >= 3
                    else _keyword_value(node, "path_map")
                )
                source = (
                    (_literal_string(source_arg) or _call_name(source_arg))
                    if source_arg is not None
                    else ""
                )
                if isinstance(path_map, ast.Dict):
                    for value in path_map.values:
                        target = _literal_string(value) or _call_name(value)
                        if target:
                            edge_registrations.append(
                                {
                                    "source": source,
                                    "target": target,
                                    "conditional": True,
                                    **context.resolve_line(
                                        getattr(node, "lineno", None)
                                    ),
                                }
                            )

        issues: list[dict[str, object]] = []
        node_counts: dict[str, int] = {}
        for registration in node_registrations:
            node_id = str(registration["node"])
            node_counts[node_id] = node_counts.get(node_id, 0) + 1
        for node_id, count in sorted(node_counts.items()):
            if count > 1:
                issues.append(
                    {
                        "code": "duplicate_node_registration",
                        "message": f"Duplicate graph node registration for '{node_id}'.",
                        "node": node_id,
                        "count": count,
                    }
                )

        for function_name, occurrences in sorted(function_defs.items()):
            if len(occurrences) > 1 and (
                function_name.endswith("_node") or function_name in node_counts
            ):
                issues.append(
                    {
                        "code": "duplicate_node_function",
                        "message": f"Duplicate node function definition '{function_name}'.",
                        "function": function_name,
                        "locations": occurrences,
                    }
                )

        node_ids = set(node_counts)
        edge_pairs: dict[tuple[str, str], int] = {}
        for edge in edge_registrations:
            source = str(edge.get("source") or "")
            target = str(edge.get("target") or "")
            if not source or not target:
                continue
            if not edge.get("conditional"):
                edge_pairs[(source, target)] = edge_pairs.get((source, target), 0) + 1
            if (
                source == target
                and not _is_graph_boundary_symbol(target)
                and not edge.get("conditional")
            ):
                issues.append(
                    {
                        "code": "unguarded_self_loop",
                        "message": f"Unguarded self-loop '{source} -> {target}'.",
                        "source": source,
                        "target": target,
                    }
                )
            if source not in node_ids and not _is_graph_boundary_symbol(source):
                issues.append(
                    {
                        "code": "unknown_edge_source",
                        "message": f"Edge source '{source}' is not a registered graph node.",
                        "source": source,
                    }
                )
            if target not in node_ids and not _is_graph_boundary_symbol(target):
                issues.append(
                    {
                        "code": "unknown_edge_target",
                        "message": f"Edge target '{target}' is not a registered graph node or END.",
                        "target": target,
                    }
                )

        for (source, target), count in sorted(edge_pairs.items()):
            if count > 1:
                issues.append(
                    {
                        "code": "duplicate_edge_registration",
                        "message": f"Duplicate edge registration '{source} -> {target}'.",
                        "source": source,
                        "target": target,
                        "count": count,
                    }
                )

        if issues:
            return self.failed_report(
                "Invalid LangGraph topology detected in generated notebook code.",
                suggestions=[
                    "Generate each node function and workflow.add_node registration exactly once.",
                    "Reject graph specs with unknown edge endpoints or unguarded terminal self-loops before notebook rendering.",
                    "Ensure Mermaid/prose/code are based on the same validated graph spec.",
                ],
                evidence={
                    "issues": issues,
                    "node_registrations": node_registrations,
                    "edge_registrations": edge_registrations,
                },
            )

        return self.passed_report(
            "No duplicate node registrations, invalid endpoints, or unguarded self-loops were detected.",
            evidence={
                "node_registrations": node_registrations,
                "edge_registrations": edge_registrations,
            },
        )


class CanonicalGraphContractRule(QAValidationRule):
    """Validate executable graph code against embedded canonical graph metadata."""

    rule_id = "canonical_graph_contract"
    check_name = "Canonical Graph Contract"
    category = "graph_structure"
    failure_severity = "error"
    repairable = False

    END_ALIASES = {"END", "__end__"}
    START_ALIASES = {"START", "__start__"}

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        tree = context.ast_tree()
        if tree is None:
            return None

        schema = self._canonical_schema(context, tree)
        if not schema:
            return None

        router_source = None
        if schema.get("composition_strategy") != "operation_router":
            try:
                router = canonical_router(schema)
            except ValueError:
                router = None
            if router is not None:
                router_source = router.source
        actual = self._actual_graph_contract(tree, router_source=router_source)
        expected = self._expected_graph_contract(schema)
        issues: list[dict[str, object]] = []
        issues.extend(self._router_decision_issues(schema, tree, actual))

        missing_nodes = sorted(expected["nodes"] - actual["nodes"])
        extra_nodes = sorted(actual["nodes"] - expected["nodes"])
        if missing_nodes:
            issues.append({"code": "missing_nodes", "nodes": missing_nodes})
        if extra_nodes:
            issues.append({"code": "extra_nodes", "nodes": extra_nodes})

        missing_edges = sorted(expected["required_edges"] - actual["direct_edges"])
        extra_edges = sorted(actual["direct_edges"] - expected["allowed_edges"])
        if missing_edges:
            issues.append({"code": "missing_edges", "edges": missing_edges})
        if extra_edges:
            issues.append({"code": "extra_edges", "edges": extra_edges})

        missing_conditional = sorted(
            expected["conditional_routes"] - actual["route_entries"]
        )
        if missing_conditional:
            issues.append(
                {"code": "missing_conditional_routes", "routes": missing_conditional}
            )

        missing_command_destinations = sorted(
            expected["command_destinations"] - actual["route_destinations"]
        )
        if missing_command_destinations:
            issues.append(
                {
                    "code": "missing_command_destinations",
                    "destinations": missing_command_destinations,
                }
            )

        terminal_failures = sorted(
            terminal
            for terminal in expected["terminal_nodes"]
            if (terminal, "END") not in actual["direct_edges"]
            and (terminal, "END") not in actual["route_destinations"]
        )
        if terminal_failures:
            issues.append(
                {"code": "missing_terminal_paths", "nodes": terminal_failures}
            )

        compiled_graph_variable = expected["compiled_graph_variable"]
        if compiled_graph_variable not in actual["compiled_variables"]:
            issues.append(
                {
                    "code": "compiled_graph_variable_mismatch",
                    "expected": compiled_graph_variable,
                    "actual": sorted(actual["compiled_variables"]),
                }
            )

        cycle_sources = self._direct_cycle_sources(
            actual["direct_edges"], actual["nodes"]
        )
        unguarded_cycles = sorted(cycle_sources - expected["guarded_cycle_sources"])
        if unguarded_cycles:
            issues.append(
                {"code": "unguarded_direct_cycles", "sources": unguarded_cycles}
            )

        if issues:
            return self.failed_report(
                "Executable graph code does not match the canonical graph contract.",
                suggestions=[
                    "Render graph cells from graph_exports.schema instead of architecture defaults.",
                    "Keep node ids, route maps, terminal paths, and compiled graph variable names aligned.",
                ],
                evidence={
                    "issues": issues,
                    "expected": self._serializable_contract(expected),
                    "actual": self._serializable_contract(actual),
                },
            )

        return self.passed_report(
            "Executable graph code matches the canonical graph contract.",
            evidence={
                "nodes": sorted(expected["nodes"]),
                "compiled_graph_variable": compiled_graph_variable,
            },
        )

    @classmethod
    def _normalize_boundary(cls, value: object) -> str:
        text = str(value or "").strip()
        if text in cls.START_ALIASES or text.rsplit(".", 1)[-1] == "START":
            return "START"
        if text in cls.END_ALIASES or text.rsplit(".", 1)[-1] == "END":
            return "END"
        return text

    @classmethod
    def _normalize_branch_label(cls, value: object) -> str:
        text = str(value or "").strip()
        return "__end__" if cls._normalize_boundary(text) == "END" else text

    def _canonical_schema(
        self, context: NotebookValidationContext, tree: ast.Module
    ) -> dict[str, object] | None:
        for cell in context.code_cells:
            metadata_schema = cell.metadata.get("canonical_graph_schema")
            if isinstance(metadata_schema, dict):
                return metadata_schema

        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name) and target.id == "CANONICAL_GRAPH_SPEC"
                for target in node.targets
            ):
                continue
            value = _literal_python_value(node.value)
            if isinstance(value, dict):
                return value
        return None

    def _actual_graph_contract(
        self, tree: ast.Module, *, router_source: str | None = None
    ) -> dict[str, object]:
        dict_assignments: dict[str, ast.Dict] = {}
        nodes: set[str] = set()
        direct_edges: set[tuple[str, str]] = set()
        route_entries: set[tuple[str, str, str]] = set()
        route_destinations: set[tuple[str, str]] = set()
        compiled_variables: set[str] = set()
        node_handlers: dict[str, str] = {}
        conditional_sources: set[str] = set()
        command_sources: set[str] = set()
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                for target in node.targets:
                    for name in _target_names(target):
                        dict_assignments[name] = node.value

        def _path_map_entries(
            path_map: ast.AST | None, source: str
        ) -> list[tuple[str, str]]:
            if isinstance(path_map, ast.Name):
                path_map = dict_assignments.get(path_map.id)
            if not isinstance(path_map, ast.Dict):
                return []
            entries: list[tuple[str, str]] = []
            for key, value in zip(path_map.keys, path_map.values):
                label = _literal_string(key) if key is not None else None
                target = _literal_string(value) or _call_name(value)
                if label and target:
                    entries.append(
                        (
                            label if source == router_source else self._normalize_branch_label(label),
                            self._normalize_boundary(target),
                        )
                    )
            return entries

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                if _call_name(node.value.func).endswith(".compile"):
                    for target in node.targets:
                        compiled_variables.update(_target_names(target))
                continue

            if not isinstance(node, ast.Call):
                continue
            call_name = _call_name(node.func)
            if call_name.endswith(".add_node") and node.args:
                node_id = _literal_string(node.args[0])
                if node_id:
                    nodes.add(node_id)
                    if len(node.args) > 1:
                        node_handlers[node_id] = _call_name(node.args[1])
            elif call_name.endswith(".add_edge") and len(node.args) >= 2:
                source = _literal_string(node.args[0]) or _call_name(node.args[0])
                target = _literal_string(node.args[1]) or _call_name(node.args[1])
                if source and target:
                    direct_edges.add(
                        (
                            self._normalize_boundary(source),
                            self._normalize_boundary(target),
                        )
                    )
            elif call_name.endswith(".add_conditional_edges"):
                source_arg = (
                    node.args[0] if node.args else _keyword_value(node, "source")
                )
                path_map = (
                    node.args[2]
                    if len(node.args) >= 3
                    else _keyword_value(node, "path_map")
                )
                source = (
                    (_literal_string(source_arg) or _call_name(source_arg))
                    if source_arg is not None
                    else ""
                )
                source = self._normalize_boundary(source)
                conditional_sources.add(source)
                for label, target in _path_map_entries(path_map, source):
                    route_entries.add((source, label, target))
                    route_destinations.add((source, target))

        # A node-returned Command is executable routing, unlike add_node's
        # visualization-only destinations metadata. Resolve literal route maps
        # used as Command(goto=route_targets[selected_route]).
        for source, handler in node_handlers.items():
            function = functions.get(handler)
            if function is None:
                continue
            for returned in ast.walk(function):
                if not isinstance(returned, ast.Return) or not isinstance(returned.value, ast.Call):
                    continue
                call = returned.value
                if _call_name(call.func) != "Command":
                    continue
                goto = _keyword_value(call, "goto")
                if not isinstance(goto, ast.Subscript) or not isinstance(goto.value, ast.Name):
                    continue
                path_map = next(
                    (assignment.value for assignment in ast.walk(function)
                     if isinstance(assignment, ast.Assign)
                     and any(goto.value.id in _target_names(target) for target in assignment.targets)
                     and isinstance(assignment.value, ast.Dict)),
                    None,
                )
                entries = _path_map_entries(path_map, source)
                if entries:
                    command_sources.add(source)
                for label, target in entries:
                    route_entries.add((source, label, target))
                    route_destinations.add((source, target))

        return {
            "nodes": nodes,
            "direct_edges": direct_edges,
            "route_entries": route_entries,
            "route_destinations": route_destinations,
            "compiled_variables": compiled_variables,
            "conditional_sources": conditional_sources,
            "command_sources": command_sources,
        }

    def _router_decision_issues(
        self, schema: dict[str, object], tree: ast.Module, actual: dict[str, object]
    ) -> list[dict[str, object]]:
        """Detect missing router writers and stale or arbitrary branch selection."""
        if schema.get("composition_strategy") == "operation_router":
            return []
        try:
            contract = canonical_router(schema)
        except ValueError as exc:
            return [{"code": "invalid_router_contract", "message": str(exc)}]
        if contract is None:
            return []

        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        handler = None
        route_handler = None
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not call.args:
                continue
            if _literal_string(call.args[0]) != contract.source:
                continue
            name = _call_name(call.func)
            if name.endswith(".add_node") and len(call.args) > 1:
                handler = functions.get(_call_name(call.args[1]))
            elif name.endswith(".add_conditional_edges") and len(call.args) > 1:
                route_handler = functions.get(_call_name(call.args[1]))

        issues: list[dict[str, object]] = []
        returned_names: set[str] = set()
        direct_writer = False
        if handler is not None:
            for node in ast.walk(handler):
                if not isinstance(node, ast.Return) or node.value is None:
                    continue
                value = node.value
                if isinstance(value, ast.Call) and _call_name(value.func) == "Command":
                    value = _keyword_value(value, "update")
                if isinstance(value, ast.Name):
                    returned_names.add(value.id)
                elif isinstance(value, ast.Dict) and "route" in _dict_string_keys(value):
                    direct_writer = True
            for node in ast.walk(handler):
                if not isinstance(node, ast.Assign):
                    continue
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in returned_names:
                        direct_writer |= "route" in _dict_string_keys(node.value)
                    elif (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in returned_names
                        and _literal_string(target.slice) == "route"
                    ):
                        direct_writer = True
        if not direct_writer:
            issues.append({"code": "missing_router_decision_writer", "node": contract.source})

        expected_sources = actual["command_sources"] if contract.mechanism == "command" else actual["conditional_sources"]
        other_sources = actual["conditional_sources"] if contract.mechanism == "command" else actual["command_sources"]
        if contract.source not in expected_sources or contract.source in other_sources:
            issues.append({"code": "router_mechanism_mismatch", "node": contract.source})
        if contract.mechanism == "conditional_edge" and route_handler is not None:
            reads: set[str] = set()
            for node in ast.walk(route_handler):
                if isinstance(node, ast.Call) and _call_name(node.func) == "state.get" and node.args:
                    value = _literal_string(node.args[0])
                    if value:
                        reads.add(value)
                elif isinstance(node, ast.Subscript) and _call_name(node.value) == "state":
                    value = _literal_string(node.slice)
                    if value:
                        reads.add(value)
            if "route" not in reads or "next_agent" in reads:
                issues.append({"code": "invalid_router_decision_reader", "node": contract.source})
            last = route_handler.body[-1] if route_handler.body else None
            if isinstance(last, ast.Return) and last.value is not None:
                fallback = _literal_string(last.value)
                if fallback is not None and fallback != contract.fallback:
                    issues.append({"code": "invalid_router_fallback", "node": contract.source})
        return issues

    def _expected_graph_contract(self, schema: dict[str, object]) -> dict[str, object]:
        router_source = None
        if schema.get("composition_strategy") != "operation_router":
            try:
                router = canonical_router(schema)
            except ValueError:
                router = None
            if router is not None:
                router_source = router.source
        nodes = {
            str(node.get("name") or "").strip()
            for node in schema.get("nodes", []) or []
            if isinstance(node, dict) and str(node.get("name") or "").strip()
        }
        entry_point = str(schema.get("entry_point") or "").strip()
        compiled_graph_variable = str(schema.get("compiled_graph_variable") or "graph")
        required_edges: set[tuple[str, str]] = set()
        allowed_edges: set[tuple[str, str]] = set()
        conditional_routes: set[tuple[str, str, str]] = set()
        command_destinations: set[tuple[str, str]] = set()
        guarded_cycle_sources: set[str] = set()

        if entry_point:
            required_edges.add(("START", entry_point))
            allowed_edges.add(("START", entry_point))

        for edge in schema.get("edges", []) or []:
            if not isinstance(edge, dict):
                continue
            source = str(edge.get("from") or edge.get("source") or "").strip()
            target = str(edge.get("to") or edge.get("target") or "").strip()
            if source and target:
                normalized = (
                    self._normalize_boundary(source),
                    self._normalize_boundary(target),
                )
                required_edges.add(normalized)
                allowed_edges.add(normalized)

        terminal_nodes = {
            str(node).strip()
            for node in schema.get("terminal_nodes", []) or []
            if str(node).strip()
        }
        allowed_edges.update((node, "END") for node in terminal_nodes)

        for edge in schema.get("conditional_edges", []) or []:
            if not isinstance(edge, dict):
                continue
            source = str(edge.get("from") or edge.get("source") or "").strip()
            branches = edge.get("branches")
            if edge.get("guarded_cycle") and source:
                guarded_cycle_sources.add(source)
            if not source or not isinstance(branches, dict):
                continue
            for label, target in branches.items():
                conditional_routes.add(
                    (
                        source,
                        str(label) if source == router_source else self._normalize_branch_label(label),
                        self._normalize_boundary(target),
                    )
                )

        for route in schema.get("command_routes", []) or []:
            if not isinstance(route, dict):
                continue
            source = str(route.get("source") or route.get("from") or "").strip()
            if route.get("guarded_cycle") and source:
                guarded_cycle_sources.add(source)
            destinations = route.get("destinations")
            if isinstance(destinations, str):
                destinations = [destinations]
            for destination in destinations or []:
                if source:
                    command_destinations.add(
                        (source, self._normalize_boundary(destination))
                    )

        return {
            "nodes": nodes,
            "required_edges": required_edges,
            "allowed_edges": allowed_edges,
            "conditional_routes": conditional_routes,
            "command_destinations": command_destinations,
            "terminal_nodes": terminal_nodes,
            "compiled_graph_variable": compiled_graph_variable,
            "guarded_cycle_sources": guarded_cycle_sources,
        }

    @staticmethod
    def _direct_cycle_sources(
        direct_edges: set[tuple[str, str]], node_ids: set[str]
    ) -> set[str]:
        adjacency: dict[str, set[str]] = {}
        for source, target in direct_edges:
            if source in node_ids and target in node_ids:
                adjacency.setdefault(source, set()).add(target)

        cycle_sources: set[str] = set()

        def _visit(start: str, current: str, seen: set[str]) -> None:
            for target in adjacency.get(current, set()):
                if target == start:
                    cycle_sources.update(seen | {target})
                elif target not in seen:
                    _visit(start, target, seen | {target})

        for node_id in node_ids:
            _visit(node_id, node_id, {node_id})
        return cycle_sources

    @staticmethod
    def _serializable_contract(contract: dict[str, object]) -> dict[str, object]:
        serializable: dict[str, object] = {}
        for key, value in contract.items():
            if isinstance(value, set):
                serializable[key] = sorted(value)
            else:
                serializable[key] = value
        return serializable


class StateReducerSemanticsRule(QAValidationRule):
    """Validate state schemas preserve reducer-backed update semantics."""

    rule_id = "state_reducer_semantics"
    check_name = "State Reducer Semantics"
    category = "state"
    failure_severity = "error"
    repairable = False

    STATE_CLASS_NAMES = {"WorkflowState", "GraphState", "State"}

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        tree = context.ast_tree()
        if tree is None:
            return None

        issues: list[dict[str, object]] = []
        warnings: list[dict[str, object]] = []
        state_fields: dict[str, dict[str, object]] = {}

        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            base_names = _class_base_names(node)
            is_state_class = (
                node.name in self.STATE_CLASS_NAMES
                or any(base.endswith("TypedDict") for base in base_names)
                or any(base.endswith("MessagesState") for base in base_names)
            )
            if not is_state_class:
                continue
            if any(base.endswith("MessagesState") for base in base_names):
                state_fields.setdefault(
                    "messages",
                    {
                        "class": node.name,
                        "has_reducer": True,
                        "source": "MessagesState",
                    },
                )

            seen_in_class: dict[str, dict[str, object]] = {}
            for statement in node.body:
                if not isinstance(statement, ast.AnnAssign):
                    continue
                field_names = _target_names(statement.target)
                for field_name in field_names:
                    field_info = {
                        "class": node.name,
                        "field": field_name,
                        "has_reducer": _annotation_uses_annotated(statement.annotation),
                        **context.resolve_line(getattr(statement, "lineno", None)),
                    }
                    if field_name in seen_in_class:
                        issues.append(
                            {
                                "code": "duplicate_state_field",
                                "message": f"Duplicate state field '{field_name}' in {node.name}.",
                                "field": field_name,
                                "class": node.name,
                                "first": seen_in_class[field_name],
                                "duplicate": field_info,
                            }
                        )
                    seen_in_class[field_name] = field_info
                    state_fields[field_name] = field_info

        writer_map: dict[str, set[str]] = {}

        def _command_symbol_names() -> set[str]:
            command_names = {"Command"}
            for module_node in ast.walk(tree):
                if not isinstance(module_node, ast.ImportFrom):
                    continue
                if module_node.module not in {"langgraph.types", "langgraph.graph"}:
                    continue
                for alias in module_node.names:
                    if alias.name == "Command":
                        command_names.add(alias.asname or alias.name)
            return command_names

        command_symbol_names = _command_symbol_names()

        def _is_command_call(value: ast.AST | None) -> bool:
            if not isinstance(value, ast.Call):
                return False
            if isinstance(value.func, ast.Name):
                return value.func.id in command_symbol_names
            if isinstance(value.func, ast.Attribute):
                return value.func.attr == "Command"
            return False

        def _is_state_name(node: ast.AST | None) -> bool:
            return isinstance(node, ast.Name) and node.id == "state"

        def _records_full_state_copy(value: ast.AST | None) -> bool:
            if _is_state_name(value):
                return True
            if isinstance(value, ast.Call) and _call_name(value.func) == "dict":
                return bool(value.args and _is_state_name(value.args[0]))
            if isinstance(value, ast.Dict):
                return any(
                    key is None and _is_state_name(item)
                    for key, item in zip(value.keys, value.values)
                )
            return False

        def _record_return_keys(function_name: str, value: ast.AST | None) -> None:
            if value is None:
                return
            if isinstance(value, ast.Dict):
                for key in _dict_string_keys(value):
                    writer_map.setdefault(key, set()).add(function_name)
                return
            if _is_command_call(value):
                for keyword in value.keywords:
                    if keyword.arg == "update" and isinstance(keyword.value, ast.Dict):
                        for key in _dict_string_keys(keyword.value):
                            writer_map.setdefault(key, set()).add(function_name)

        def _record_update_keys(function_name: str, keys: set[str]) -> None:
            for key in keys:
                writer_map.setdefault(key, set()).add(function_name)

        def _local_update_keys_from_call(call: ast.Call) -> tuple[str, set[str]] | None:
            if not isinstance(call.func, ast.Attribute):
                return None
            if not isinstance(call.func.value, ast.Name):
                return None
            variable_name = call.func.value.id
            method_name = call.func.attr
            keys: set[str] = set()
            if method_name == "update":
                for arg in call.args:
                    if isinstance(arg, ast.Dict):
                        keys.update(_dict_string_keys(arg))
                keys.update(keyword.arg for keyword in call.keywords if keyword.arg)
            elif method_name == "setdefault" and call.args:
                key = _literal_string(call.args[0])
                if key:
                    keys.add(key)
            if not keys:
                return None
            return variable_name, keys

        def _subscript_string_key(target: ast.AST) -> tuple[str, str] | None:
            if not isinstance(target, ast.Subscript) or not isinstance(
                target.value, ast.Name
            ):
                return None
            key = _literal_string(target.slice)
            if not key:
                return None
            return target.value.id, key

        def _registered_node_function_names() -> set[str]:
            node_functions: set[str] = set()
            for call in ast.walk(tree):
                if not isinstance(call, ast.Call):
                    continue
                if not _call_name(call.func).endswith("add_node"):
                    continue
                function_arg = None
                if len(call.args) >= 2:
                    function_arg = call.args[1]
                elif len(call.args) == 1:
                    function_arg = call.args[0]
                if function_arg is None:
                    continue
                function_name = _call_name(function_arg)
                if function_name:
                    node_functions.add(function_name.rsplit(".", 1)[-1])
            return node_functions

        registered_node_functions = _registered_node_function_names()

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            has_state_arg = bool(node.args.args and node.args.args[0].arg == "state")
            is_registered_node = node.name in registered_node_functions
            local_update_keys: dict[str, set[str]] = {}
            for statement in ast.walk(node):
                if isinstance(statement, ast.Assign):
                    for target in statement.targets:
                        if isinstance(target, ast.Name) and isinstance(
                            statement.value, (ast.Dict, ast.Call)
                        ):
                            local_update_keys.setdefault(target.id, set()).update(
                                _dict_string_keys(statement.value)
                            )
                        subscript_key = _subscript_string_key(target)
                        if subscript_key:
                            variable_name, key = subscript_key
                            local_update_keys.setdefault(variable_name, set()).add(key)
                elif isinstance(statement, ast.AnnAssign):
                    if isinstance(statement.target, ast.Name) and isinstance(
                        statement.value, (ast.Dict, ast.Call)
                    ):
                        local_update_keys.setdefault(
                            statement.target.id,
                            set(),
                        ).update(_dict_string_keys(statement.value))
                    subscript_key = _subscript_string_key(statement.target)
                    if subscript_key:
                        variable_name, key = subscript_key
                        local_update_keys.setdefault(variable_name, set()).add(key)
                elif isinstance(statement, ast.Expr) and isinstance(
                    statement.value, ast.Call
                ):
                    call_update_keys = _local_update_keys_from_call(statement.value)
                    if call_update_keys:
                        variable_name, keys = call_update_keys
                        local_update_keys.setdefault(variable_name, set()).update(keys)
                if isinstance(statement, ast.Return):
                    if (
                        is_registered_node
                        and has_state_arg
                        and _records_full_state_copy(statement.value)
                    ):
                        issues.append(
                            {
                                "code": "full_state_overwrite",
                                "message": (
                                    f"Node '{node.name}' returns a full state copy "
                                    "instead of a partial update."
                                ),
                                "function": node.name,
                                **context.resolve_line(
                                    getattr(statement, "lineno", None)
                                ),
                            }
                        )
                    if not registered_node_functions or is_registered_node:
                        _record_return_keys(node.name, statement.value)
                        if isinstance(statement.value, ast.Name):
                            _record_update_keys(
                                node.name,
                                local_update_keys.get(statement.value.id, set()),
                            )
                        if _is_command_call(statement.value):
                            for keyword in statement.value.keywords:
                                if keyword.arg == "update" and isinstance(
                                    keyword.value, ast.Name
                                ):
                                    _record_update_keys(
                                        node.name,
                                        local_update_keys.get(keyword.value.id, set()),
                                    )

        for field_name, writers in sorted(writer_map.items()):
            field = state_fields.get(field_name)
            has_reducer = bool(field and field.get("has_reducer"))
            if field_name == "messages" and writers and not has_reducer:
                issues.append(
                    {
                        "code": "messages_missing_reducer",
                        "message": "State field 'messages' is updated by nodes but does not use add_messages or MessagesState.",
                        "field": field_name,
                        "writers": sorted(writers),
                    }
                )
            elif len(writers) > 1 and field is not None and not has_reducer:
                warnings.append(
                    {
                        "code": "multi_writer_field_without_reducer",
                        "message": f"State field '{field_name}' is updated by multiple nodes without an explicit reducer.",
                        "field": field_name,
                        "writers": sorted(writers),
                    }
                )

        memory_field_markers = {
            "memory",
            "memories",
            "persona",
            "profile",
            "conversation_history",
            "turn_count",
        }
        for field_name, field in sorted(state_fields.items()):
            lowered_name = field_name.lower()
            if field_name == "messages" or field_name in writer_map:
                continue
            if not any(marker in lowered_name for marker in memory_field_markers):
                continue
            issues.append(
                {
                    "code": "declared_memory_field_without_writer",
                    "message": (
                        f"State field '{field_name}' is declared for memory/persona "
                        "behavior but no registered node writes it."
                    ),
                    "field": field_name,
                    **context.resolve_line(field.get("line")),
                }
            )

        if issues:
            return self.failed_report(
                "Invalid LangGraph state reducer semantics detected.",
                suggestions=[
                    "Do not emit duplicate TypedDict field annotations.",
                    "Use MessagesState or Annotated[..., add_messages] for message state.",
                    "Add reducers for state fields that can receive updates from multiple nodes.",
                    "Return partial state updates from nodes instead of returning state or {**state, ...}.",
                ],
                evidence={
                    "issues": issues,
                    "warnings": warnings,
                    "state_fields": state_fields,
                    "writer_map": {
                        key: sorted(value) for key, value in writer_map.items()
                    },
                },
            )

        if warnings:
            return QAReport(
                check_name=self.check_name,
                passed=False,
                message="State reducer advisories detected.",
                rule_id=self.rule_id,
                severity="warning",
                category=self.category,
                repairable=self.repairable,
                suggestions=[
                    "Add reducers for state fields that may receive updates from multiple nodes, or document why writers are mutually exclusive.",
                ],
                evidence={
                    "warnings": warnings,
                    "state_fields": state_fields,
                    "writer_map": {
                        key: sorted(value) for key, value in writer_map.items()
                    },
                },
            )

        return self.passed_report(
            "State schema has no duplicate fields and message reducers are preserved.",
            evidence={
                "state_fields": state_fields,
                "writer_map": {key: sorted(value) for key, value in writer_map.items()},
            },
        )


class ToolReachabilityRule(QAValidationRule):
    """Check that generated LangChain tools are reachable and honestly described."""

    rule_id = "tool_reachability"
    check_name = "Tool Reachability"
    category = "tools"
    failure_severity = "warning"
    repairable = False

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        tree = context.ast_tree()
        if tree is None:
            return None

        function_definitions: dict[str, dict[str, object]] = {}
        tool_functions: dict[str, dict[str, object]] = {}
        reachable_tools: set[str] = set()
        bound_tools: set[str] = set()
        list_assignments: dict[str, set[str]] = {}
        tool_node_tools: dict[str, set[str]] = {}
        registered_tool_node_vars: set[str] = set()
        unwired_tool_node_tools: set[str] = set()
        advisories: list[dict[str, object]] = []

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = {
                    (
                        _call_name(decorator.func)
                        if isinstance(decorator, ast.Call)
                        else _call_name(decorator)
                    )
                    for decorator in node.decorator_list
                }
                docstring = ast.get_docstring(node) or ""
                function_definitions[node.name] = {
                    "name": node.name,
                    "docstring": docstring,
                    **context.resolve_line(getattr(node, "lineno", None)),
                }
                is_tool = "tool" in decorators or any(
                    decorator.endswith(".tool") for decorator in decorators
                )
                if is_tool:
                    tool_functions[node.name] = {
                        "name": node.name,
                        "docstring": docstring,
                        **context.resolve_line(getattr(node, "lineno", None)),
                    }
                    lowered_doc = docstring.lower()
                    if (
                        "placeholder" in lowered_doc
                        or "auxiliary context lookup" in lowered_doc
                    ):
                        advisories.append(
                            {
                                "code": "placeholder_tool_description",
                                "message": f"Tool '{node.name}' is described as placeholder/fallback behavior.",
                                "tool": node.name,
                            }
                        )
                    arg_names = {arg.arg.lower() for arg in node.args.args}
                    broad_network_arg = bool(
                        arg_names & {"url", "uri", "endpoint", "host", "domain"}
                    )
                    broad_network_arg_names = arg_names & {
                        "url",
                        "uri",
                        "endpoint",
                        "host",
                        "domain",
                    }
                    uses_network_client = any(
                        isinstance(child, ast.Call)
                        and _call_name(child.func).rsplit(".", 1)[0]
                        in {"requests", "httpx", "urllib.request"}
                        for child in ast.walk(node)
                    )
                    has_safety_guard = _has_deny_by_default_http_guard(
                        node, broad_network_arg_names
                    )
                    if (
                        broad_network_arg
                        and uses_network_client
                        and not has_safety_guard
                    ):
                        advisories.append(
                            {
                                "code": "unsafe_http_tool",
                                "message": (
                                    f"Tool '{node.name}' accepts broad network targets "
                                    "without enforcing an allowlist or deny-by-default guard."
                                ),
                                "tool": node.name,
                            }
                        )
                elif "placeholder tool" in docstring.lower():
                    advisories.append(
                        {
                            "code": "unmarked_placeholder_tool",
                            "message": f"Function '{node.name}' looks like a placeholder tool but is not decorated as a LangChain tool.",
                            "tool": node.name,
                        }
                    )
            elif isinstance(node, ast.Assign):
                if isinstance(node.value, ast.List):
                    names = {_call_name(element) for element in node.value.elts}
                    names = {name for name in names if name}
                    for target in node.targets:
                        for target_name in _target_names(target):
                            list_assignments[target_name] = names

        declared_tool_names: set[str] = set()
        for assignment_name, assigned_names in list_assignments.items():
            if assignment_name.lower() in {
                "tool",
                "tools",
                "tool_list",
                "available_tools",
            }:
                declared_tool_names.update(assigned_names)

        def _tool_names_from_value(value: ast.AST | None) -> set[str]:
            if isinstance(value, ast.Name):
                return set(list_assignments.get(value.id, set()))
            if isinstance(value, ast.List):
                return {
                    name
                    for name in (_call_name(element) for element in value.elts)
                    if name
                }
            return set()

        def _tool_names_from_tool_node_call(call: ast.Call) -> set[str]:
            names: set[str] = set()
            for argument in call.args[:1]:
                names.update(_tool_names_from_value(argument))
            tools_keyword = _keyword_value(call, "tools")
            if tools_keyword is not None:
                names.update(_tool_names_from_value(tools_keyword))
            return names

        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not (
                isinstance(node.value, ast.Call)
                and _call_name(node.value.func).endswith("ToolNode")
            ):
                continue
            tool_names = _tool_names_from_tool_node_call(node.value)
            for target in node.targets:
                for target_name in _target_names(target):
                    tool_node_tools[target_name] = set(tool_names)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not _call_name(node.func).endswith(".add_node"):
                continue
            node_callable = node.args[1] if len(node.args) >= 2 else None
            if (
                isinstance(node_callable, ast.Name)
                and node_callable.id in tool_node_tools
            ):
                registered_tool_node_vars.add(node_callable.id)
            elif isinstance(node_callable, ast.Call) and _call_name(
                node_callable.func
            ).endswith("ToolNode"):
                reachable_tools.update(_tool_names_from_tool_node_call(node_callable))

        for variable_name, tool_names in tool_node_tools.items():
            if variable_name in registered_tool_node_vars:
                reachable_tools.update(tool_names)
            else:
                unwired_tool_node_tools.update(tool_names)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            call_name = _call_name(node.func)
            tool_args: list[ast.AST] = []
            if call_name.endswith(".bind_tools"):
                for argument in node.args[:1]:
                    if isinstance(argument, ast.Name):
                        bound_tools.update(list_assignments.get(argument.id, set()))
                    elif isinstance(argument, ast.List):
                        bound_tools.update(
                            name
                            for name in (
                                _call_name(element) for element in argument.elts
                            )
                            if name
                        )
            elif call_name.endswith("create_agent"):
                for keyword in node.keywords:
                    if keyword.arg == "tools":
                        tool_args.append(keyword.value)
                if len(node.args) >= 2:
                    tool_args.append(node.args[1])
            elif call_name.endswith("create_react_agent"):
                for keyword in node.keywords:
                    if keyword.arg == "tools":
                        tool_args.append(keyword.value)
                if len(node.args) >= 2:
                    tool_args.append(node.args[1])
                advisories.append(
                    {
                        "code": "deprecated_create_react_agent",
                        "message": (
                            "create_react_agent is a legacy/deprecated prebuilt "
                            "agent constructor; prefer langchain.agents.create_agent "
                            "for new generated notebooks."
                        ),
                    }
                )
            elif call_name.endswith("ToolNode"):
                continue
            elif call_name in tool_functions:
                reachable_tools.add(call_name)
            elif call_name.rsplit(".", 1)[0] in tool_functions and call_name.endswith(
                (".invoke", ".run")
            ):
                reachable_tools.add(call_name.rsplit(".", 1)[0])
            for argument in tool_args:
                if isinstance(argument, ast.Name):
                    reachable_tools.update(list_assignments.get(argument.id, set()))
                elif isinstance(argument, ast.List):
                    reachable_tools.update(
                        name
                        for name in (_call_name(element) for element in argument.elts)
                        if name
                    )
                    declared_tool_names.update(
                        name
                        for name in (_call_name(element) for element in argument.elts)
                        if name
                    )

        for tool_name in sorted(declared_tool_names):
            if tool_name in function_definitions and tool_name not in tool_functions:
                advisories.append(
                    {
                        "code": "undecorated_tool",
                        "message": (
                            f"Function '{tool_name}' is listed as a tool but is not "
                            "decorated with @tool."
                        ),
                        "tool": tool_name,
                    }
                )

        for tool_name in sorted(tool_functions):
            if tool_name not in reachable_tools:
                code = (
                    "unwired_tool_node_executor"
                    if tool_name in unwired_tool_node_tools
                    else (
                        "bound_tool_without_executor"
                        if tool_name in bound_tools
                        else "unreachable_tool"
                    )
                )
                advisories.append(
                    {
                        "code": code,
                        "message": (
                            f"Tool '{tool_name}' is passed to a ToolNode that is never registered in the graph."
                            if code == "unwired_tool_node_executor"
                            else (
                                f"Tool '{tool_name}' is bound to a model but not executed by a ToolNode/manual loop."
                                if code == "bound_tool_without_executor"
                                else f"Tool '{tool_name}' is defined but not called or passed to a documented tool execution pattern."
                            )
                        ),
                        "tool": tool_name,
                    }
                )

        if advisories:
            return self.failed_report(
                "Tool reachability advisories detected.",
                suggestions=[
                    "Bind generated tools with model.bind_tools(...) and execute returned tool calls, or pass tools into a documented LangGraph agent/tool node.",
                    "For prebuilt agent loops, prefer langchain.agents.create_agent over deprecated create_react_agent.",
                    "Label placeholder tools honestly and keep broad external API tools deny-by-default.",
                ],
                evidence={
                    "advisories": advisories,
                    "tool_functions": tool_functions,
                    "reachable_tools": sorted(reachable_tools),
                    "bound_tools": sorted(bound_tools),
                },
            )

        return self.passed_report(
            "Generated tools are either absent or reachable through a documented tool pattern.",
            evidence={
                "declared_tool_names": sorted(declared_tool_names),
                "tool_functions": tool_functions,
                "reachable_tools": sorted(reachable_tools),
                "bound_tools": sorted(bound_tools),
            },
        )


class ChatbotNotebookContractRule(QAValidationRule):
    """Check that chatbot/persona notebooks expose the expected execution affordances."""

    rule_id = "chatbot_notebook_contract"
    check_name = "Chatbot Notebook Contract"
    category = "prompt_faithfulness"
    failure_severity = "warning"
    repairable = False

    CHATBOT_CUES = {
        "chatbot",
        "chat bot",
        "interactive chat",
        "chat loop",
        "turn-taking",
    }
    CHARACTER_CUES = {"male", "female", "gender", "character", "persona"}
    VERIFIER_CUES = {"verify", "verifier", "verification", "check", "realism", "revise"}
    MEMORY_CUES = {"memory", "remember", "memories"}

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        content = "\n".join(_cell_source(cell) for cell in context.notebook.cells)
        lowered = content.lower()
        if not any(cue in lowered for cue in self.CHATBOT_CUES):
            return self.passed_report(
                "No strong chatbot cues required an interactive chat contract.",
                evidence={"matched_cues": []},
            )

        issues: list[dict[str, object]] = []
        has_chat_loop = "def chat_once" in content and "def run_chat_loop" in content
        has_input_loop = "input(" in content and all(
            token in lowered for token in ("quit", "exit")
        )
        has_values_stream = (
            'stream_mode="values"' in content
            or "stream_mode='values'" in content
            or (
                "stream_mode" in content
                and '"updates" if show_updates else "values"' in content
                and "stream_mode=stream_mode" in content
            )
            or (
                "stream_mode" in content
                and "'updates' if show_updates else 'values'" in content
                and "stream_mode=stream_mode" in content
            )
        )
        has_state_read = ".get_state(config).values" in content
        has_thread_id = "thread_id" in lowered and "THREAD_ID" in content
        has_bad_update_carryover = "current_state = step" in content
        has_second_initial_invoke = "graph.invoke(initial_state" in content
        has_unconditional_chat_loop = bool(
            re.search(r"(?m)^\s*run_chat_loop\(\)\s*$", content)
        )

        if not has_chat_loop or not has_input_loop:
            issues.append(
                {
                    "code": "missing_chat_loop",
                    "message": "Chatbot notebook does not expose chat_once/run_chat_loop with user input and quit handling.",
                }
            )
        if not has_values_stream:
            issues.append(
                {
                    "code": "missing_values_stream",
                    "message": "Chatbot execution should stream user-facing state with stream_mode='values'.",
                }
            )
        if not has_state_read:
            issues.append(
                {
                    "code": "missing_get_state",
                    "message": "Chatbot execution should read graph.get_state(config).values after streaming.",
                }
            )
        if not has_thread_id:
            issues.append(
                {
                    "code": "missing_thread_id",
                    "message": "Chatbot execution should preserve a stable thread_id.",
                }
            )
        if has_bad_update_carryover:
            issues.append(
                {
                    "code": "stream_update_reused_as_state",
                    "message": "Streamed updates should not be reused as the next turn's input state.",
                }
            )
        if has_second_initial_invoke:
            issues.append(
                {
                    "code": "initial_state_rerun",
                    "message": "Execution should not rerun initial_state after streaming.",
                }
            )
        if has_unconditional_chat_loop and "if RUN_INTERACTIVE_LOOP" not in content:
            issues.append(
                {
                    "code": "blocking_default_chat_loop",
                    "message": "Top-to-bottom chatbot notebooks should not enter an input loop unless RUN_INTERACTIVE_LOOP is enabled.",
                }
            )

        if (
            all(cue in lowered for cue in ("male", "female"))
            or "selected_gender" in lowered
        ):
            if (
                "def select_character_gender" not in content
                or "CHARACTER_GENDER" not in content
            ):
                issues.append(
                    {
                        "code": "missing_character_gate",
                        "message": "Character/persona notebook should gate the first chat turn on male/female selection.",
                    }
                )

        if any(cue in lowered for cue in self.MEMORY_CUES):
            if "InMemorySaver" not in content or "compile(checkpointer=" not in content:
                issues.append(
                    {
                        "code": "missing_short_term_memory",
                        "message": "Memory-oriented chat notebooks should compile with a checkpointer.",
                    }
                )
            memory_write_fields = {
                "memory_summary",
                "persona_profile",
                "character_profile",
                "turn_count",
            }
            for field_name in sorted(memory_write_fields):
                if field_name not in content:
                    continue
                writes_field = any(
                    pattern in content
                    for pattern in (
                        f'updates["{field_name}"]',
                        f"updates['{field_name}']",
                        f'payload["{field_name}"]',
                        f"payload['{field_name}']",
                        f'"{field_name}":',
                        f"'{field_name}':",
                    )
                )
                if not writes_field:
                    issues.append(
                        {
                            "code": "declared_memory_field_without_writer",
                            "message": f"Memory/persona field '{field_name}' is referenced but no generated node/input path writes it.",
                            "field": field_name,
                        }
                    )

        if any(cue in lowered for cue in self.VERIFIER_CUES):
            verifier_fields = {
                "needs_revision",
                "historical_risk_notes",
                "realism_notes",
                "revision_instructions",
            }
            if not verifier_fields & set(
                re.findall(r"[A-Za-z_][A-Za-z0-9_]*", content)
            ):
                issues.append(
                    {
                        "code": "missing_structured_verifier_state",
                        "message": "Verifier/reviser workflows should expose structured pass/fail and revision fields.",
                    }
                )
            if "revision" in lowered and "MAX_ITERATIONS" not in content:
                issues.append(
                    {
                        "code": "missing_bounded_revision",
                        "message": "Verifier/reviser loops should include a bounded retry or iteration cap.",
                    }
                )
            has_revision_route = (
                "add_conditional_edges" in content
                and "revise" in lowered
                and ("revision" in lowered or "reviser" in lowered)
            ) or "Command(" in content
            terminal_verifier = bool(
                re.search(
                    r"add_edge\(\s*[\"'][^\"']*verif[^\"']*[\"']\s*,\s*(END|[\"']END[\"'])",
                    content,
                )
            )
            has_verifier_node = bool(
                re.search(r"def\s+\w*verif\w*_node", lowered)
                or re.search(r"add_node\(\s*[\"'][^\"']*verif", lowered)
            )
            has_reviser_node = bool(
                re.search(r"def\s+\w*revis\w*_node", lowered)
                or re.search(r"add_node\(\s*[\"'][^\"']*revis", lowered)
            )
            if (
                has_verifier_node
                and has_reviser_node
                and (terminal_verifier or not has_revision_route)
            ):
                issues.append(
                    {
                        "code": "missing_executable_verifier_loop",
                        "message": "Verifier/reviser notebooks should route failed drafts to a reviser before accepting or ending.",
                    }
                )

        if issues:
            return self.failed_report(
                "Chatbot notebook contract issues detected.",
                suggestions=[
                    "Generate chat_once/run_chat_loop with values streaming, stable thread_id, and graph.get_state(config).values.",
                    "Gate character/persona prompts before the first turn and expose structured verifier/reviser state.",
                ],
                evidence={"issues": issues},
            )

        return self.passed_report(
            "Chatbot notebook exposes an interactive, persistent execution contract.",
            evidence={"issues": []},
        )


class DomainArchitectureAlignmentRule(QAValidationRule):
    """Warn when domain-specific notebooks still expose generic architecture names."""

    rule_id = "domain_architecture_alignment"
    check_name = "Domain Architecture Alignment"
    category = "docs_alignment"
    failure_severity = "warning"
    repairable = False

    DOMAIN_CUES = {
        "chatbot": {"chatbot", "chat", "conversation", "turn", "message"},
        "historical": {"historical", "century", "commoner", "anachronism", "period"},
        "persona": {"persona", "character", "male", "female", "gender", "roleplay"},
        "museum": {"museum", "artifact", "catalog", "archive", "collection"},
        "incident": {"incident", "outage", "sre", "remediation", "alert"},
        "support": {"support", "customer", "ticket", "escalation", "case"},
        "research": {"research", "report", "synthesis", "citation", "source"},
        "data": {"data", "dataset", "schema", "validation", "catalog"},
    }
    HIGH_SIGNAL_CUES = {
        "chatbot": {"chatbot", "turn-taking"},
        "historical": {"historical", "century", "commoner", "anachronism"},
        "persona": {"persona", "character"},
        "museum": {"museum", "artifact"},
        "incident": {"incident", "outage", "remediation"},
        "support": {"ticket", "escalation"},
        "research": {"research", "synthesis", "citation"},
        "data": {"dataset", "schema", "validation"},
    }
    GENERIC_NODE_PATTERN = re.compile(
        r"^(specialist|worker|agent|subagent|node|default)_?\d*$"
    )
    OFF_DOMAIN_CHATBOT_FALLBACK_NODES = {
        "data_processor",
        "schema_validator",
        "researcher",
    }

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        content = "\n".join(_cell_source(cell) for cell in context.notebook.cells)
        lowered_content = content.lower()
        content_tokens = set(re.findall(r"[a-z][a-z0-9_]+", lowered_content))
        matched_domains = sorted(
            domain
            for domain, cues in self.DOMAIN_CUES.items()
            if len(content_tokens & cues) >= 2
            or bool(content_tokens & self.HIGH_SIGNAL_CUES.get(domain, set()))
        )
        if {"chatbot", "historical", "persona"} & set(matched_domains):
            strong_data_terms = {"dataset", "database", "analytics", "tabular"}
            if not content_tokens & strong_data_terms:
                matched_domains = [
                    domain for domain in matched_domains if domain != "data"
                ]
        if not matched_domains:
            return self.passed_report(
                "No strong domain-specific cues required architecture-name alignment.",
                evidence={"matched_domains": []},
            )

        tree = context.ast_tree()
        if tree is None:
            return None

        generic_nodes: list[dict[str, object]] = []
        routing_claims: list[str] = []
        uses_command = "Command(" in content
        uses_conditional_edges = ".add_conditional_edges" in content

        if "command" in lowered_content and uses_conditional_edges and not uses_command:
            routing_claims.append(
                "Notebook prose mentions Command routing but code only shows conditional edges."
            )

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                location = context.resolve_line(getattr(node, "lineno", None))
                if location.get("cell_section") == "tools":
                    continue
                function_name = node.name.removesuffix("_node")
                if self.GENERIC_NODE_PATTERN.match(function_name) or (
                    function_name in self.OFF_DOMAIN_CHATBOT_FALLBACK_NODES
                    and {"chatbot", "historical", "persona"} & set(matched_domains)
                ):
                    generic_nodes.append(
                        {
                            "identifier": function_name,
                            "kind": "function",
                            **location,
                        }
                    )
            elif isinstance(node, ast.Call) and _call_name(node.func).endswith(
                ".add_node"
            ):
                node_name = _literal_string(node.args[0]) if node.args else None
                if node_name and (
                    self.GENERIC_NODE_PATTERN.match(node_name)
                    or (
                        node_name in self.OFF_DOMAIN_CHATBOT_FALLBACK_NODES
                        and {"chatbot", "historical", "persona"} & set(matched_domains)
                    )
                ):
                    generic_nodes.append(
                        {
                            "identifier": node_name,
                            "kind": "graph_node",
                            **context.resolve_line(getattr(node, "lineno", None)),
                        }
                    )

        if generic_nodes or routing_claims:
            return self.failed_report(
                "Domain-specific notebook still contains generic or misaligned architecture labels.",
                suggestions=[
                    "Carry request-domain terms into node ids, function names, Mermaid labels, and prose.",
                    "Make routing prose match the actual implementation style: Command routes or conditional edges.",
                ],
                evidence={
                    "matched_domains": matched_domains,
                    "generic_nodes": generic_nodes,
                    "routing_claims": routing_claims,
                },
            )

        return self.passed_report(
            "Domain-specific notebook labels align with the request domain.",
            evidence={"matched_domains": matched_domains, "generic_nodes": []},
        )


class GeneratedLLMConfigRule(QAValidationRule):
    """Ensure generated notebook nodes use centralized LLM configuration."""

    rule_id = "generated_llm_config"
    check_name = "Generated LLM Config"
    category = "configuration"
    failure_severity = "error"
    repairable = False

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        if "def make_llm(" not in context.code_content:
            return None

        issues: list[dict[str, object]] = []
        for mapping in context.code_mappings:
            if mapping.section != "nodes":
                continue
            try:
                tree = ast.parse(mapping.source or "")
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if _call_name(node.func) != "ChatOpenAI":
                    continue
                issues.append(
                    {
                        "cell_index": mapping.cell_index,
                        "line": getattr(node, "lineno", None),
                        "source_line": (
                            mapping.source.splitlines()[getattr(node, "lineno", 1) - 1]
                            if mapping.source.splitlines()
                            and 0
                            < getattr(node, "lineno", 1)
                            <= len(mapping.source.splitlines())
                            else ""
                        ),
                    }
                )

        if issues:
            return self.failed_report(
                "Generated node cells instantiate ChatOpenAI directly instead of using make_llm(...).",
                suggestions=[
                    "Pass use_notebook_helper=True when composing notebook node cells.",
                    "Keep model, token, and API base settings centralized in the notebook config cell.",
                ],
                evidence={"hardcoded_constructors": issues},
            )

        return self.passed_report(
            "Generated node cells use centralized make_llm(...) configuration.",
            evidence={"checked_sections": ["nodes"]},
        )


class InvocationConfigRule(QAValidationRule):
    """Validate generated graph invocations include documented runtime config."""

    rule_id = "invocation_config"
    check_name = "Invocation Config"
    category = "docs_alignment"
    failure_severity = "error"
    repairable = False

    def validate(self, context: NotebookValidationContext) -> Optional[QAReport]:
        tree = context.ast_tree()
        if tree is None:
            return None

        config_assignments: dict[str, ast.Dict] = {}
        graph_references: set[str] = {"app", "compiled_graph", "graph"}
        invocations: list[dict[str, object]] = []
        issues: list[dict[str, object]] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                for target in node.targets:
                    for name in _target_names(target):
                        config_assignments[name] = node.value
            elif (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and _call_name(node.value.func).endswith(".compile")
            ):
                for target in node.targets:
                    graph_references.update(_target_names(target))

        def _config_status(config_node: ast.AST | None) -> dict[str, object]:
            if config_node is None:
                return {
                    "has_config": False,
                    "has_thread_id": False,
                    "has_recursion_limit": False,
                    "config_source": None,
                }
            source = "literal"
            resolved = config_node
            if isinstance(config_node, ast.Name):
                source = config_node.id
                resolved = config_assignments.get(config_node.id)
            if not isinstance(resolved, ast.Dict):
                return {
                    "has_config": True,
                    "has_thread_id": False,
                    "has_recursion_limit": False,
                    "config_source": source,
                    "unresolved": True,
                }
            keys = _dict_string_keys(resolved)
            configurable = _dict_value_for_key(resolved, "configurable")
            configurable_keys = (
                _dict_string_keys(configurable) if configurable else set()
            )
            return {
                "has_config": True,
                "has_thread_id": "thread_id" in configurable_keys,
                "has_recursion_limit": "recursion_limit" in keys,
                "config_source": source,
            }

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            call_name = _call_name(node.func)
            method = call_name.rsplit(".", 1)[-1]
            if method not in {
                "invoke",
                "ainvoke",
                "stream",
                "astream",
                "get_state",
                "aget_state",
            }:
                continue
            target_name = call_name.rsplit(".", 1)[0]
            if target_name not in graph_references:
                continue

            config_node: ast.AST | None = None
            for keyword in node.keywords:
                if keyword.arg == "config":
                    config_node = keyword.value
                    break
            if config_node is None:
                if method in {"get_state", "aget_state"} and node.args:
                    config_node = node.args[0]
                elif (
                    method in {"invoke", "ainvoke", "stream", "astream"}
                    and len(node.args) >= 2
                ):
                    config_node = node.args[1]

            status = _config_status(config_node)
            invocation = {
                "call_name": call_name,
                "method": method,
                **status,
                **context.resolve_line(getattr(node, "lineno", None)),
            }
            invocations.append(invocation)
            if not status["has_config"]:
                issues.append(
                    {
                        "code": "missing_config",
                        "message": f"{call_name}(...) does not pass a config object.",
                        "call_name": call_name,
                    }
                )
            else:
                if not status["has_thread_id"]:
                    issues.append(
                        {
                            "code": "missing_thread_id",
                            "message": f"{call_name}(...) config does not include configurable.thread_id.",
                            "call_name": call_name,
                            "config_source": status["config_source"],
                        }
                    )
                if not status["has_recursion_limit"]:
                    issues.append(
                        {
                            "code": "missing_recursion_limit",
                            "message": f"{call_name}(...) config does not include top-level recursion_limit.",
                            "call_name": call_name,
                            "config_source": status["config_source"],
                        }
                    )

        if not invocations:
            issues.append(
                {
                    "code": "missing_graph_invocation",
                    "message": "No graph invocation or state-read call was found to validate.",
                    "graph_references": sorted(graph_references),
                }
            )

        if issues:
            return self.failed_report(
                "Graph invocation config is missing required LangGraph runtime keys.",
                suggestions=[
                    'Use config = {"configurable": {"thread_id": "lnf-demo-thread"}, "recursion_limit": 25}.',
                    "Pass the same config object to graph.invoke(...), graph.stream(...), and graph.get_state(...).",
                ],
                evidence={
                    "issues": issues,
                    "invocations": invocations,
                    "graph_references": sorted(graph_references),
                },
            )

        return self.passed_report(
            "Graph invocation examples include configurable.thread_id and top-level recursion_limit.",
            evidence={
                "invocations": invocations,
                "graph_references": sorted(graph_references),
            },
        )


class ValidatorRegistry:
    """Simple ordered registry for built-in and future validation rules."""

    def __init__(self, rules: Optional[Iterable[QAValidationRule]] = None):
        self._rules: Dict[str, QAValidationRule] = {}
        for rule in rules or []:
            self.register(rule)

    def register(self, rule: QAValidationRule) -> None:
        """Register a validation rule."""

        self._rules[rule.rule_id] = rule

    def disable(self, rule_id: str) -> bool:
        """Disable a validation rule by id."""

        return self._rules.pop(rule_id.strip(), None) is not None

    def get(self, rule_id: str) -> QAValidationRule:
        """Return a registered validation rule."""

        return self._rules[rule_id]

    def rule_ids(self) -> List[str]:
        """Return registered validation rule ids in execution order."""

        return list(self._rules)

    def rules(self) -> List[QAValidationRule]:
        """Return the ordered list of registered validation rules."""

        return list(self._rules.values())

    def clone(self) -> "ValidatorRegistry":
        """Return a shallow clone of the current registry."""

        return ValidatorRegistry(self.rules())


@runtime_checkable
class SupportsValidatorRegistry(Protocol):
    """Structural typing contract for objects that can provide a validator registry."""

    def validator_registry(self) -> ValidatorRegistry: ...


class NotebookValidator:
    """Validates generated notebooks for quality and correctness."""

    PLACEHOLDER_PATTERNS = [
        "TODO",
        "FIXME",
        "PLACEHOLDER",
        "...",
        "# Your code here",
        "pass  # implement",
    ]
    REQUIRED_SECTIONS = ["setup", "config", "graph", "execution"]
    REQUIRED_IMPORTS = ["langgraph", "StateGraph", "END"]

    def __init__(
        self,
        registry: ValidatorRegistry | SupportsValidatorRegistry | None = None,
    ):
        if registry is None:
            from langgraph_system_generator.qa.registry import get_qa_repair_registry

            self.registry = get_qa_repair_registry().validator_registry()
        elif isinstance(registry, ValidatorRegistry):
            self.registry = registry.clone()
        elif isinstance(registry, SupportsValidatorRegistry):
            self.registry = registry.validator_registry()
        else:
            raise TypeError(
                "NotebookValidator registry must be a ValidatorRegistry or implement "
                "validator_registry()."
            )

    def _load_notebook(self, notebook_path: str | Path) -> NotebookNode:
        """Load a notebook from disk as v4."""

        path = Path(notebook_path)
        with path.open("r", encoding="utf-8") as handle:
            return nbformat.read(handle, as_version=4)

    def _context_from_path(
        self, notebook_path: str | Path
    ) -> NotebookValidationContext:
        """Load a notebook and build a reusable validation context."""

        notebook = self._load_notebook(notebook_path)
        return NotebookValidationContext.from_notebook(notebook_path, notebook)

    def _validate_loaded_notebook_json(
        self,
        notebook: NotebookNode,
        source: str | Path,
    ) -> QAReport:
        """Validate an already-loaded notebook object's nbformat structure."""

        try:
            nbformat.validate(notebook)
            return QAReport(
                check_name="JSON Validity",
                passed=True,
                message="Notebook JSON is valid and properly structured.",
                rule_id="json_structure",
                severity="info",
                category="serialization",
                repairable=False,
                evidence={"path": str(source)},
            )
        except nbformat.ValidationError as exc:
            return QAReport(
                check_name="JSON Validity",
                passed=False,
                message=f"Invalid notebook structure: {exc}",
                rule_id="json_structure",
                severity="error",
                category="serialization",
                repairable=False,
                suggestions=[
                    "Verify all required notebook fields and cell metadata are present.",
                ],
                evidence={
                    "path": str(source),
                    "error_type": "nbformat",
                    "message": str(exc),
                },
            )

    def _load_and_validate_notebook_json(
        self,
        notebook_path: str | Path,
    ) -> tuple[QAReport, NotebookNode | None]:
        """Load a notebook once and validate its nbformat structure."""

        try:
            path = Path(notebook_path)
            if not path.exists():
                return (
                    QAReport(
                        check_name="JSON Validity",
                        passed=False,
                        message=f"Notebook file not found: {notebook_path}",
                        rule_id="json_structure",
                        severity="error",
                        category="serialization",
                        repairable=False,
                        suggestions=[
                            "Ensure the notebook was generated and saved correctly."
                        ],
                        evidence={"path": str(path)},
                    ),
                    None,
                )

            notebook = self._load_notebook(path)
            json_report = self._validate_loaded_notebook_json(notebook, path)
            return json_report, notebook if json_report.passed else None
        except (json.JSONDecodeError, nbformat.reader.NotJSONError) as exc:
            return (
                QAReport(
                    check_name="JSON Validity",
                    passed=False,
                    message=f"Invalid JSON: {exc}",
                    rule_id="json_structure",
                    severity="error",
                    category="serialization",
                    repairable=False,
                    suggestions=[
                        "Check for malformed JSON syntax in the notebook file.",
                        "Ensure the file is encoded as UTF-8 and fully written.",
                    ],
                    evidence={"error_type": "json", "message": str(exc)},
                ),
                None,
            )
        except nbformat.ValidationError as exc:
            return (
                QAReport(
                    check_name="JSON Validity",
                    passed=False,
                    message=f"Invalid notebook structure: {exc}",
                    rule_id="json_structure",
                    severity="error",
                    category="serialization",
                    repairable=False,
                    suggestions=[
                        "Verify all required notebook fields and cell metadata are present.",
                    ],
                    evidence={
                        "path": str(notebook_path),
                        "error_type": "nbformat",
                        "message": str(exc),
                    },
                ),
                None,
            )
        except Exception as exc:
            return (
                QAReport(
                    check_name="JSON Validity",
                    passed=False,
                    message=f"Error reading notebook: {exc}",
                    rule_id="json_structure",
                    severity="error",
                    category="serialization",
                    repairable=False,
                    suggestions=[
                        "Check file permissions and notebook path resolution."
                    ],
                    evidence={"error_type": type(exc).__name__, "message": str(exc)},
                ),
                None,
            )

    def _validate_notebook_rules(
        self,
        notebook: NotebookNode,
        source: str | Path,
        json_report: QAReport,
    ) -> List[QAReport]:
        """Run registry-backed rules after JSON structure has already passed."""

        reports: List[QAReport] = [json_report]
        context = NotebookValidationContext.from_notebook(source, notebook)
        syntax_report: QAReport | None = None
        for rule in self.registry.rules():
            if isinstance(rule, PythonSyntaxRule):
                report = rule.validate(context)
                syntax_report = report
                if report is not None:
                    reports.append(report)
                continue

            if isinstance(rule, (UndefinedNameRule, GraphStructureRule)) and (
                syntax_report is not None and not syntax_report.passed
            ):
                continue
            report = rule.validate(context)
            if report is not None:
                reports.append(report)

        return reports

    def validate_json_structure(self, notebook_path: str | Path) -> QAReport:
        """Check that notebook JSON is valid and can be loaded."""

        json_report, _ = self._load_and_validate_notebook_json(notebook_path)
        return json_report

    def validate_notebook(
        self,
        notebook: NotebookNode,
        source: str = "<memory>",
    ) -> List[QAReport]:
        """Run all validation checks against an already-loaded notebook."""

        json_report = self._validate_loaded_notebook_json(notebook, source)
        if not json_report.passed:
            return [json_report]

        return self._validate_notebook_rules(notebook, source, json_report)

    def check_no_placeholders(self, notebook_path: str | Path) -> QAReport:
        """Ensure no placeholder text remains in the notebook."""

        try:
            context = self._context_from_path(notebook_path)
            return self.registry.get("placeholder_content").validate(
                context
            ) or QAReport(
                check_name="No Placeholders",
                passed=True,
                message="No placeholders found in notebook.",
                rule_id="placeholder_content",
                severity="info",
                category="content",
                repairable=True,
            )
        except Exception as exc:
            return QAReport(
                check_name="No Placeholders",
                passed=False,
                message=f"Error checking placeholders: {exc}",
                rule_id="placeholder_content",
                severity="error",
                category="content",
                repairable=True,
                suggestions=["Verify the notebook file is readable before validation."],
                evidence={"error_type": type(exc).__name__},
            )

    def check_required_sections(
        self, notebook_path: str | Path, required_sections: Optional[List[str]] = None
    ) -> QAReport:
        """Verify that notebook has all required sections."""

        try:
            context = self._context_from_path(notebook_path)
            rule = (
                self.registry.get("required_sections")
                if required_sections is None
                else RequiredSectionsRule(required_sections)
            )
            return rule.validate(context) or rule.passed_report(
                "All required sections present."
            )
        except Exception as exc:
            return QAReport(
                check_name="Required Sections",
                passed=False,
                message=f"Error checking sections: {exc}",
                rule_id="required_sections",
                severity="error",
                category="structure",
                repairable=True,
                suggestions=["Verify notebook structure and section metadata."],
                evidence={"error_type": type(exc).__name__},
            )

    def check_imports_present(
        self, notebook_path: str | Path, required_imports: Optional[List[str]] = None
    ) -> QAReport:
        """Ensure necessary imports are present in the notebook."""

        try:
            context = self._context_from_path(notebook_path)
            rule = (
                self.registry.get("required_import_symbols")
                if required_imports is None
                else RequiredImportsRule(required_imports)
            )
            return rule.validate(context) or rule.passed_report(
                "All required imports are present."
            )
        except Exception as exc:
            return QAReport(
                check_name="Required Imports",
                passed=False,
                message=f"Error checking imports: {exc}",
                rule_id="required_import_symbols",
                severity="error",
                category="imports",
                repairable=True,
                suggestions=[
                    "Verify notebook code cells can be parsed for import analysis."
                ],
                evidence={"error_type": type(exc).__name__},
            )

    def check_graph_compiles(self, notebook_path: str | Path) -> QAReport:
        """Check if the graph construction code compiles and is structurally valid."""

        try:
            context = self._context_from_path(notebook_path)
            syntax_rule = self.registry.get("python_syntax")
            syntax_report = syntax_rule.validate(context)
            if syntax_report is not None and not syntax_report.passed:
                return QAReport(
                    check_name="Graph Compilation",
                    passed=False,
                    message=syntax_report.message,
                    rule_id=syntax_report.rule_id,
                    severity=syntax_report.severity,
                    category=syntax_report.category,
                    repairable=syntax_report.repairable,
                    suggestions=syntax_report.suggestions,
                    evidence=syntax_report.evidence,
                )

            graph_rule = self.registry.get("graph_structure")
            graph_report = graph_rule.validate(context)
            return graph_report or QAReport(
                check_name="Graph Compilation",
                passed=True,
                message="Notebook code compiles and contains proper graph construction.",
                rule_id="graph_structure",
                severity="info",
                category="graph_structure",
                repairable=True,
            )
        except Exception as exc:
            return QAReport(
                check_name="Graph Compilation",
                passed=False,
                message=f"Error checking graph compilation: {exc}",
                rule_id="graph_structure",
                severity="error",
                category="graph_structure",
                repairable=True,
                suggestions=["Verify notebook structure and graph code cells."],
                evidence={"error_type": type(exc).__name__},
            )

    def validate_all(self, notebook_path: str | Path) -> List[QAReport]:
        """Run all validation checks on a notebook."""

        json_report, notebook = self._load_and_validate_notebook_json(notebook_path)
        if not json_report.passed or notebook is None:
            return [json_report]

        return self._validate_notebook_rules(
            notebook,
            source=str(notebook_path),
            json_report=json_report,
        )
