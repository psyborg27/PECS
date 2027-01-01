"""Conservative operation and subject evidence for compact locality cards."""

from __future__ import annotations

import ast
import hashlib
import re
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from pecs_query.evidence_contract import contained_relative_path, words


_INFLECTIONS = {
    "adds": "add", "added": "add", "adding": "add",
    "pastes": "paste", "pasted": "paste", "pasting": "paste",
    "dropping": "drop", "dropped": "drop",
    "rejects": "reject", "rejected": "reject", "rejecting": "reject",
    "dragging": "drag", "dragged": "drag",
    "members": "member", "notes": "note", "pages": "page",
    "entries": "entry", "rows": "row",
    "packages": "package", "portfolios": "portfolio",
    "persisted": "persist", "persisting": "persist",
    "publication": "publish", "published": "publish", "publishing": "publish",
    "normalization": "normalize", "normalizations": "normalize",
    "inference": "infer", "inferences": "infer", "inferred": "infer",
    "corrects": "correct", "correcting": "correct",
    "correction": "correct", "corrections": "correct", "corrected": "correct",
    "repaired": "repair", "repairs": "repair",
    "revises": "revise", "revised": "revise", "revising": "revise",
    "sanitized": "sanitize", "sanitizing": "sanitize",
    "sanitizer": "sanitize", "sanitizers": "sanitize",
    "annotations": "annotation",
    "preceding": "previous", "previously": "previous",
    "saved": "save", "saving": "save", "saves": "save",
    "selected": "select", "selecting": "select", "selection": "select",
    "sending": "send", "sent": "send",
    "writing": "write", "written": "write", "writes": "write",
}
_PERSISTENCE = frozenset({"save", "persist", "write", "commit", "publish"})
_EXCLUSION = re.compile(
    r"\b(?:excluding|exclude|without(?:\s+(?:using|opening|sending\s+to))?|"
    r"(?<=,\s)not)\s+(?:the\s+)?([\w-]+(?:\s+(?:module|feature))?)"
    r"(?=\s*(?:[,;.!?]|$))", re.I,
)
_CONTEXTUAL_IMPLEMENTATION = re.compile(
    r"\bwhere\s+is\s+(?:the\s+)?(?P<object>.+?)\s+for\s+[^?]+?\s+implemented\b",
    re.I,
)


def behavior_terms(text: str) -> set[str]:
    return {_INFLECTIONS.get(term, term) for term in words(text)}


@lru_cache(maxsize=4096)
def _identifier_behavior_terms(identifier: str) -> frozenset[str]:
    return frozenset(behavior_terms(identifier))


def query_behavior(query: str) -> tuple[dict[str, tuple[set[str] | frozenset[str], set[str]]], set[str]]:
    """Extract only explicit, locally checkable operation/subject combinations.

    An empty requirement leaves the existing evidence rules in charge. Each
    listed combination can independently support one part of a compound query.
    """
    excluded = set().union(*(behavior_terms(m) for m in _EXCLUSION.findall(query)))
    excluded -= {"module", "feature"}
    terms = behavior_terms(query) - excluded
    requirements = {}
    page_mapping_context = bool(
        re.search(r"\bmap(?:s|ped|ping)?\b", query, re.IGNORECASE)
        and re.search(r"\bprinted\b", query, re.IGNORECASE)
        and re.search(r"\bphysical\b", query, re.IGNORECASE)
        and re.search(r"\bpages?\b", query, re.IGNORECASE)
    )
    if page_mapping_context:
        # Keep the object part of the operation explicit. A generic page
        # mapper (for example bookmark navigation) is not evidence that code
        # copies a printed TOC page value into its physical-page mapping.
        requirements["printed page value mapping"] = (
            {"map", "copy", "assign", "apply"}, {"printed"},
        )
    # A return-mapping request is its own operation. Do not make it depend on
    # the separate printed-to-physical mapping request above; consumers often
    # ask only where a dialog returns the selected values. Keep the same
    # domain anchor so generic UI/PDF selection queries do not qualify.
    page_mapping_dialog_context = bool(
        re.search(r"\b(?:table[\s-]+of[\s-]+contents|toc)\b", query, re.IGNORECASE)
        and re.search(
            r"\b(?:mappings?|page\s+maps?|mapped(?:\s+(?:physical|pdf)){0,2}\s+pages?)\b",
            query, re.IGNORECASE,
        )
    )
    if page_mapping_dialog_context and re.search(
        r"\breturn(?:s|ed|ing)?\b[^.!?]{0,64}\bselected\s+mappings?\b",
        query,
        re.IGNORECASE,
    ):
        requirements["return selected page mappings"] = (
            {"get", "return", "select"}, {"mapping", "page"},
        )
    if page_mapping_dialog_context:
        query_terms = behavior_terms(query)
        if (
            query_terms & {"apply", "assign", "write", "update", "set", "map"}
            and query_terms & {"entry", "row"}
            and "page" in query_terms
        ):
            # The target is a callable that applies the selected physical-page
            # value to a TOC entry. A generic row/entry acceptance routine does
            # not qualify unless the same current callable also handles page
            # mapping.
            apply_subject = {"mapping", "entry", "page"}
            if "manual" in query_terms:
                # Preserve a query's explicit workflow qualifier so a generic
                # physical-page callback cannot stand in for the manual TOC
                # mapping operation. The source callable must also mention it.
                apply_subject.add("manual")
            requirements["apply page mapping to TOC entries"] = (
                {"map", "apply", "assign", "set", "write", "update"},
                apply_subject,
            )
        if (
            query_terms & {"navigate", "navigation", "jump", "click", "enable"}
            and query_terms & {"mapped", "mapping"}
            and "page" in query_terms
        ):
            # Keep selection-to-page navigation separate from editing the
            # mapping. The callable must mention both the mapped page and a
            # navigation action in its exact current source span.
            requirements["navigate to mapped TOC pages"] = (
                {"show", "navigate", "jump", "display", "select"},
                {"mapped", "page", "entry", "toc"},
            )
    if _PERSISTENCE & terms:
        if {"portfolio", "member"} <= terms:
            requirements["portfolio member save"] = (_PERSISTENCE, {"portfolio", "member"})
        if "atwp" in terms and ("publish" in terms or "package" in terms):
            requirements["project package write"] = (_PERSISTENCE, {"package"})
    # Keep a requested positive effect tied to its object. In particular,
    # adding an annotation is not equivalent to rejecting a drop or pasting
    # an existing annotation into another surface.
    explicit_rejection = bool(
        re.search(r"\b(?:reject(?:ed|ing|s)?|rejection|refuse|refusing|denied|denies)\b", query, re.I)
        and re.search(r"\b(?:annotation|drop)\b", query, re.I)
    )
    negated_add = bool(re.search(
        r"\b(?:do\s+not|don't|never|cannot|can't|should\s+not)\s+add\b",
        query, re.I,
    ))
    negated_paste = bool(re.search(
        r"\b(?:do\s+not|don't|never|cannot|can't|should\s+not|must\s+not)\s+"
        r"(?:\w+\s+){0,2}paste(?:s|d|ing)?\b",
        query, re.I,
    ))
    affirmative_paste_annotation = bool(
        re.search(
            r"\bpaste(?:s|d|ing)?\s+(?:(?:a|an|the|selected|pending|pdf|existing|"
            r"copied|highlighted)\s+){0,5}annotations?\b",
            query, re.I,
        )
        or re.search(
            r"\b(?:pending\s+|pdf\s+|selected\s+|existing\s+|copied\s+|"
            r"highlighted\s+){0,5}annotations?\s+"
            r"(?:(?:is|are|was|were|be|being|been)\s+)?pasted\b",
            query, re.I,
        )
    )
    if explicit_rejection:
        if "drop" in terms or "dropping" in terms:
            requirements["reject annotation drop"] = (
                {"reject", "refuse", "prevent"}, {"annotation", "drop"}
            )
        else:
            requirements["reject annotation"] = (
                {"reject", "refuse", "prevent"}, {"annotation"}
            )
    elif "add" in terms and "annotation" in terms and not negated_add:
        requirements["add annotation"] = ({"add", "create", "insert"}, {"annotation"})
    elif affirmative_paste_annotation and not negated_paste:
        requirements["paste annotation"] = ({"paste"}, {"annotation"})
    if {"drag", "select", "page"} <= terms and {"across", "cross"} & terms:
        requirements["cross-page selection"] = ({"select"}, {"cross", "page"})
    if "send" in terms and {"note", "text", "select"} <= terms:
        requirements["send selection to Notes"] = ({"send", "add"}, {"note", "text"})
    if match := _CONTEXTUAL_IMPLEMENTATION.search(query):
        subject = behavior_terms(match["object"]) - {"the", "a", "an"}
        if len(subject) >= 2:
            requirements["requested implementation"] = (set(), subject)
    return requirements, excluded


def supported_behavior(
    requirements: dict[str, tuple[set[str] | frozenset[str], set[str]]],
    evidence: list[set[str]],
) -> list[str]:
    """A single callable or call must support both the operation and its object."""
    non_effect_terms = {
        "cannot", "unable", "validate", "validation", "check", "guard",
        "reject", "rejection", "prevent", "refuse", "denied",
    }
    return [
        label for label, (actions, subject) in requirements.items()
        if any(
            subject <= terms
            and (not actions or actions & terms)
            and not (label in {"add annotation", "paste annotation"} and terms & non_effect_terms)
            for terms in evidence
        )
    ]


_CONTEXT_TERMS = frozenset({
    "previous", "prior", "preceding", "prev", "sequence",
    "surrounding", "context", "history", "before",
})
_TRANSFORM_TERMS = frozenset({
    "normalize", "infer", "repair", "fix", "correct", "revise", "sanitize",
    "clean", "standardize", "canonicalize", "derive", "reconstruct",
    "transform",
})
_PAGE_TERMS = frozenset({"page", "label", "token", "number", "range"})
_MAX_BEHAVIOR_SOURCE_BYTES = 2 * 1024 * 1024


def _boolean_status_expression(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return True
    if isinstance(node, (ast.Compare, ast.BoolOp)):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "bool":
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return True
    if isinstance(node, ast.Tuple) and node.elts:
        return _boolean_status_expression(node.elts[0])
    if isinstance(node, ast.Name):
        name = node.id.casefold()
        return name.startswith(("is_", "has_", "valid_", "invalid_", "ok_")) or name in {
            "valid", "invalid", "success", "failed",
        }
    return False


def _computed_value_expression(node: ast.AST | None) -> bool:
    if node is None:
        return False
    computed_types = (
        ast.BinOp, ast.JoinedStr, ast.Call, ast.ListComp, ast.SetComp,
        ast.DictComp, ast.GeneratorExp,
    )
    return any(isinstance(child, computed_types) for child in ast.walk(node))


def _contextual_value_flow(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    context_args: set[str],
) -> list[dict[str, int]]:
    """Return directly evidenced context-to-return dataflow spans only.

    Supports context use in the returned expression or one straight-line local
    assignment with a single definition returned by name. Branch-sensitive
    flow, reassignment and mutation are intentionally unresolved.
    """
    if not context_args:
        return []

    def loaded_names(node: ast.AST) -> set[str]:
        return {
            child.id for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
        }

    def target_names(node: ast.AST) -> set[str]:
        return {
            child.id for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del))
        }

    if target_names(function) & context_args:
        return []

    def is_contextual_computation(value: ast.AST | None) -> bool:
        if value is None or any(isinstance(child, ast.IfExp) for child in ast.walk(value)):
            return False
        return (
            bool(loaded_names(value) & context_args)
            and _computed_value_expression(value)
            and not _boolean_status_expression(value)
        )

    def mutated_names(node: ast.AST) -> set[str]:
        mutated: set[str] = set()
        mutators = {
            "append", "extend", "insert", "pop", "remove", "clear", "update",
            "setdefault", "add", "discard", "sort", "reverse",
        }
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                if (
                    isinstance(child.func.value, ast.Name)
                    and child.func.attr.casefold() in mutators
                ):
                    mutated.add(child.func.value.id)
            if isinstance(child, ast.Subscript) and isinstance(child.ctx, (ast.Store, ast.Del)):
                if isinstance(child.value, ast.Name):
                    mutated.add(child.value.id)
        return mutated

    # A mutation through a known mutator is not evidence of a returned value.
    mutators = {
        "append", "extend", "insert", "pop", "remove", "clear", "update",
        "setdefault", "add", "discard", "sort", "reverse",
    }
    for child in ast.walk(function):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and isinstance(child.func.value, ast.Name)
            and child.func.value.id in context_args
            and child.func.attr.casefold() in mutators
        ):
            return []

    class DirectReturnFinder(ast.NodeVisitor):
        def __init__(self) -> None:
            self.returns: list[ast.Return] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node is function:
                self.generic_visit(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            if node is function:
                self.generic_visit(node)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            return

        def visit_Return(self, node: ast.Return) -> None:
            self.returns.append(node)
            self.generic_visit(node)

    finder = DirectReturnFinder()
    for statement in function.body:
        finder.visit(statement)

    spans: list[dict[str, int]] = []
    for statement in finder.returns:
        if is_contextual_computation(statement.value):
            value = statement.value
            spans.append({
                "dependency_start": int(getattr(value, "lineno", statement.lineno)),
                "dependency_end": int(getattr(value, "end_lineno", statement.lineno)),
                "return_start": int(statement.lineno),
                "return_end": int(getattr(statement, "end_lineno", statement.lineno)),
            })
    if spans:
        return spans

    assignments: list[tuple[int, str, ast.AST]] = []
    all_writes: dict[str, int] = {}
    for index, statement in enumerate(function.body):
        for child in ast.walk(statement):
            if isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                for target in targets:
                    all_writes.update({name: all_writes.get(name, 0) + 1 for name in target_names(target)})
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            if isinstance(target, ast.Name):
                assignments.append((index, target.id, statement.value))
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            if statement.value is not None:
                assignments.append((index, statement.target.id, statement.value))

    for assignment_index, local_name, expression in assignments:
        if all_writes.get(local_name) != 1 or not is_contextual_computation(expression):
            continue
        if local_name in mutated_names(function):
            continue
        for return_index, statement in enumerate(function.body):
            between = function.body[assignment_index + 1:return_index]
            control_flow_types = (
                ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith,
            )
            match_type = getattr(ast, "Match", None)
            if match_type is not None:
                control_flow_types += (match_type,)
            if any(isinstance(item, control_flow_types) for item in between):
                continue
            if (
                isinstance(statement, ast.Return)
                and isinstance(statement.value, ast.Name)
                and statement.value.id == local_name
                and return_index > assignment_index
            ):
                spans.append({
                    "dependency_start": int(getattr(expression, "lineno", statement.lineno)),
                    "dependency_end": int(getattr(expression, "end_lineno", statement.lineno)),
                    "return_start": int(statement.lineno),
                    "return_end": int(getattr(statement, "end_lineno", statement.lineno)),
                })
    if spans:
        return spans
    return _literal_list_selection_context_flow(function, context_args)


def _literal_list_selection_context_flow(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    context_args: set[str],
) -> list[dict[str, int]]:
    if not context_args:
        return []

    class FunctionBody(ast.NodeVisitor):
        def __init__(self, root: ast.AST) -> None:
            self.root = root
            self.nodes: list[ast.AST] = []
            self.parents: dict[ast.AST, ast.AST] = {}
            self.nested_scope = False

        def visit(self, node: ast.AST) -> None:
            self.nodes.append(node)
            super().visit(node)

        def generic_visit(self, node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
                self.visit(child)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node is self.root:
                self.generic_visit(node)
            else:
                self.nested_scope = True

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            if node is self.root:
                self.generic_visit(node)
            else:
                self.nested_scope = True

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.nested_scope = True

        def visit_Lambda(self, node: ast.Lambda) -> None:
            self.nested_scope = True

        def visit_ListComp(self, node: ast.ListComp) -> None:
            self.nested_scope = True

        def visit_SetComp(self, node: ast.SetComp) -> None:
            self.nested_scope = True

        def visit_DictComp(self, node: ast.DictComp) -> None:
            self.nested_scope = True

        def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
            self.nested_scope = True

    body = FunctionBody(function)
    body.visit(function)
    if (
        body.nested_scope
        or any(isinstance(node, ast.NamedExpr) for node in body.nodes)
        or any(
            isinstance(node, ast.Name) and node.id in context_args
            and isinstance(node.ctx, (ast.Store, ast.Del))
            for node in body.nodes
        )
    ):
        return []

    def loaded_names(node: ast.AST | None) -> set[str]:
        if node is None:
            return set()
        return {
            child.id for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
        }

    def target_names(node: ast.AST) -> set[str]:
        return {
            child.id for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del))
        }

    tainted = set(context_args)
    computed = set()
    changed = True
    while changed:
        changed = False
        for node in body.nodes:
            if isinstance(node, (ast.For, ast.AsyncFor)):
                if loaded_names(node.iter) & tainted:
                    new_names = target_names(node.target) - tainted
                    if new_names:
                        tainted.update(new_names)
                        computed.update(new_names)
                        changed = True
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                value = node.value
                if loaded_names(value) & tainted and not isinstance(value, ast.Name):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    new_names = set().union(*(target_names(target) for target in targets)) - tainted
                    if new_names:
                        tainted.update(new_names)
                        computed.update(new_names)
                        changed = True

    list_names = {
        target.id
        for node in body.nodes
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.List)
        and not node.value.elts
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    matches: list[dict[str, int]] = []
    for list_name in list_names:
        initializers = [
            node for node in body.nodes
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.List)
            and not node.value.elts and any(
                isinstance(target, ast.Name) and target.id == list_name
                for target in node.targets
            )
        ]
        writes = [
            node for node in body.nodes
            if isinstance(node, ast.Name) and node.id == list_name
            and isinstance(node.ctx, (ast.Store, ast.Del))
        ]
        arguments = {
            arg.arg for arg in (
                list(function.args.posonlyargs) + list(function.args.args)
                + list(function.args.kwonlyargs)
            )
        }
        if function.args.vararg:
            arguments.add(function.args.vararg.arg)
        if function.args.kwarg:
            arguments.add(function.args.kwarg.arg)
        if len(initializers) != 1 or len(writes) != 1 or list_name in arguments:
            continue

        append_calls = [
            node for node in body.nodes
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == list_name
        ]
        if not append_calls or any(
            not isinstance(node.func, ast.Attribute)
            or node.func.attr != "append" or node.keywords or len(node.args) != 1
            for node in append_calls
        ):
            continue

        def scope_path(node: ast.AST) -> list[ast.AST]:
            scopes = []
            parent = body.parents.get(node)
            while parent is not None and parent is not function:
                if isinstance(parent, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)):
                    scopes.append(parent)
                parent = body.parents.get(parent)
            return list(reversed(scopes))

        valid_appends = []
        for call in append_calls:
            item = call.args[0]
            if not isinstance(item, ast.Tuple) or len(item.elts) != 2:
                continue
            label, value = item.elts
            if not isinstance(label, ast.Constant) or not isinstance(label.value, str):
                continue
            if isinstance(value, ast.Name) and value.id not in context_args:
                value_writes = [
                    node for node in body.nodes
                    if isinstance(node, ast.Name) and node.id == value.id
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and int(getattr(node, "lineno", 0)) < int(call.lineno)
                ]
                preceding = [
                    node for node in body.nodes
                    if isinstance(node, (ast.Assign, ast.AnnAssign))
                    and int(getattr(node, "lineno", 0)) < int(call.lineno)
                    and scope_path(node) == scope_path(call)[:len(scope_path(node))]
                    and (
                        isinstance(node, ast.Assign)
                        and len(node.targets) == 1
                        and isinstance(node.targets[0], ast.Name)
                        and node.targets[0].id == value.id
                        or isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                        and node.target.id == value.id
                    )
                ]
                if not preceding:
                    continue
                definition = max(preceding, key=lambda node: int(getattr(node, "lineno", 0)))
                definition_line = int(getattr(definition, "lineno", 0))
                if any(int(getattr(node, "lineno", 0)) > definition_line for node in value_writes):
                    continue
                value_expression = definition.value
                if (
                    not loaded_names(value_expression).intersection(tainted)
                    or not _computed_value_expression(value_expression)
                ):
                    continue
                valid_appends.append((call, value_expression))
                continue
            value_names = loaded_names(value)
            if not value_names.intersection(tainted) or not _computed_value_expression(value):
                continue
            valid_appends.append((call, value))
        if not valid_appends:
            continue

        unpack_assignments = []
        invalid_list_use = False
        for node in body.nodes:
            if not isinstance(node, ast.Name) or node.id != list_name:
                continue
            parent = body.parents.get(node)
            if isinstance(node.ctx, ast.Store) and node is writes[0]:
                continue
            if (
                isinstance(parent, ast.Attribute) and parent.value is node
                and isinstance(body.parents.get(parent), ast.Call)
                and body.parents[parent] in append_calls
            ):
                continue
            if isinstance(parent, ast.If) and parent.test is node:
                continue
            if isinstance(parent, ast.Subscript) and parent.value is node:
                index = parent.slice
                assignment = body.parents.get(parent)
                target = (
                    assignment.targets[0]
                    if isinstance(assignment, ast.Assign) and len(assignment.targets) == 1
                    else assignment.target if isinstance(assignment, ast.AnnAssign) else None
                )
                if (
                    isinstance(index, ast.Constant) and index.value == 0
                    and isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == 2
                    and all(isinstance(item, ast.Name) for item in target.elts)
                    and getattr(assignment, "value", None) is parent
                ):
                    first_target, second_target = target.elts
                    if isinstance(first_target, ast.Name) and isinstance(second_target, ast.Name):
                        unpack_assignments.append((assignment, first_target.id, second_target.id))
                        continue
            invalid_list_use = True
            break
        if invalid_list_use or len(unpack_assignments) != 1:
            continue

        assignment, label_name, value_name = unpack_assignments[0]
        if label_name == value_name or value_name not in arguments and value_name in context_args:
            continue
        unpack_targets = {label_name, value_name}
        if any(
            isinstance(node, ast.Name) and node.id in unpack_targets
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and node is not assignment.targets[0].elts[0]
            and node is not assignment.targets[0].elts[1]
            for node in body.nodes
        ):
            continue
        parent = body.parents.get(assignment)
        guarded = False
        while parent is not None and parent is not function:
            if isinstance(parent, ast.If) and isinstance(parent.test, ast.Name) and parent.test.id == list_name:
                guarded = True
                break
            parent = body.parents.get(parent)
        if not guarded:
            continue

        returns = [
            node for node in body.nodes
            if isinstance(node, ast.Return) and node.value is not None
            and value_name in loaded_names(node.value)
            and _computed_value_expression(node.value)
            and not _boolean_status_expression(node.value)
        ]
        if not returns:
            continue
        returned_names = {label_name, value_name}
        if any(
            isinstance(node, ast.Name) and node.id in returned_names
            and isinstance(node.ctx, ast.Load)
            and not any(
                node in ast.walk(statement.value)
                for statement in returns if statement.value is not None
            )
            for node in body.nodes
        ):
            continue
        for call, value in valid_appends:
            for statement in returns:
                matches.append({
                    "dependency_start": int(getattr(value, "lineno", call.lineno)),
                    "dependency_end": int(getattr(value, "end_lineno", call.lineno)),
                    "return_start": int(statement.lineno),
                    "return_end": int(getattr(statement, "end_lineno", statement.lineno)),
                })
    return matches


@lru_cache(maxsize=64)
def _current_python_behavior_index(
    source_path: str, expected_sha256: str
) -> tuple[dict[tuple[str, int, int], dict[str, Any]], dict[str, tuple[int, tuple[int, ...]]]]:
    """Index bounded callable facts from one hash-verified current source file."""
    path = Path(source_path)
    if path.suffix.casefold() not in {".py", ".pyw"} or len(expected_sha256) != 64:
        return {}, {}
    try:
        with path.open("rb") as source_file:
            source = source_file.read(_MAX_BEHAVIOR_SOURCE_BYTES + 1)
        if len(source) > _MAX_BEHAVIOR_SOURCE_BYTES:
            return {}, {}
        if hashlib.sha256(source).hexdigest() != expected_sha256:
            return {}, {}
        tree = ast.parse(source.decode("utf-8"), filename=str(path))
    except (
        OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError,
        MemoryError, OverflowError,
    ):
        return {}, {}

    call_index = _file_wide_callable_call_index(tree)
    functions: dict[tuple[str, int, int], dict[str, Any]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        functions[(
            node.name, int(node.lineno), int(getattr(node, "end_lineno", node.lineno))
        )] = _callable_behavior_facts(node)
    return functions, call_index


def _file_wide_callable_call_index(
    tree: ast.AST,
) -> dict[str, tuple[int, tuple[int, ...]]]:
    """Keep the existing file-wide syntactic call counts and line samples."""
    calls: dict[str, list[int]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        name = callee.attr if isinstance(callee, ast.Attribute) else (
            callee.id if isinstance(callee, ast.Name) else ""
        )
        if name:
            calls.setdefault(str(name).casefold(), []).append(
                int(getattr(node, "lineno", 0) or 0)
            )
    return {
        name: (len(lines), tuple(sorted(lines)[:8]))
        for name, lines in calls.items()
    }


def _callable_behavior_facts(node: Any) -> dict[str, Any]:
    """Compute the established body facts for one exact function definition."""
    class CallableBodyFacts(ast.NodeVisitor):
        def __init__(self, root: ast.AST) -> None:
            self.root = root
            self.terms: set[str] = set()
            self.loaded_names: set[str] = set()
            self.return_values: list[ast.AST | None] = []

        def visit_FunctionDef(self, child: ast.FunctionDef) -> None:
            if child is self.root:
                for statement in child.body:
                    self.visit(statement)

        def visit_AsyncFunctionDef(self, child: ast.AsyncFunctionDef) -> None:
            if child is self.root:
                for statement in child.body:
                    self.visit(statement)

        def visit_ClassDef(self, child: ast.ClassDef) -> None:
            return

        def visit_Name(self, child: ast.Name) -> None:
            self.terms.update(_identifier_behavior_terms(child.id))
            if isinstance(child.ctx, ast.Load):
                self.loaded_names.add(child.id)

        def visit_Attribute(self, child: ast.Attribute) -> None:
            self.terms.update(_identifier_behavior_terms(child.attr))
            self.generic_visit(child)

        def visit_Constant(self, child: ast.Constant) -> None:
            # User-controlled string content is not executable operation evidence.
            return

        def visit_Return(self, child: ast.Return) -> None:
            self.return_values.append(child.value)
            self.generic_visit(child)

    args = [
        arg.arg for arg in (
            list(node.args.posonlyargs) + list(node.args.args)
            + list(node.args.kwonlyargs)
        )
    ]
    if node.args.vararg:
        args.append(node.args.vararg.arg)
    if node.args.kwarg:
        args.append(node.args.kwarg.arg)
    visitor = CallableBodyFacts(node)
    for statement in node.body:
        visitor.visit(statement)
    visitor.terms.update(_identifier_behavior_terms(node.name))
    for argument in args:
        visitor.terms.update(_identifier_behavior_terms(argument))
    context_args = {
        argument for argument in args
        if _identifier_behavior_terms(argument) & _CONTEXT_TERMS
    }
    returns_non_boolean = any(
        value is not None and not _boolean_status_expression(value)
        for value in visitor.return_values
    )
    contextual_spans = _contextual_value_flow(node, context_args)
    return {
        "terms": frozenset(visitor.terms),
        "context_terms": frozenset(
            term for argument in context_args for term in _identifier_behavior_terms(argument)
        ),
        "uses_context_parameter": bool(context_args & visitor.loaded_names),
        "returns_non_boolean": returns_non_boolean,
        "returns_computed_value": (
            any(_computed_value_expression(value) for value in visitor.return_values)
            or bool(contextual_spans)
        ),
        "contextual_value_flow": bool(contextual_spans),
        "contextual_dependency_spans": contextual_spans,
    }


class CurrentSourceBehaviorRequestCache:
    """Bounded, request-local verified AST snapshots with targeted body facts."""

    def __init__(
        self, max_files: int = 64, max_source_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self.max_files = max(1, int(max_files))
        self.max_source_bytes = max(1, int(max_source_bytes))
        self._entries: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._source_bytes = 0

    @staticmethod
    def _stat_signature(path: Path) -> tuple[int, int, int, int, int]:
        stat = path.stat()
        return (
            int(stat.st_dev), int(stat.st_ino), int(stat.st_size),
            int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
            int(getattr(stat, "st_ctime_ns", int(stat.st_ctime * 1_000_000_000))),
        )

    def lookup(
        self, source_path: str, expected_sha256: str,
        function_name: str, start: int, end: int,
    ) -> tuple[dict[str, Any], tuple[int, tuple[int, ...]]]:
        path = Path(source_path)
        if path.suffix.casefold() not in {".py", ".pyw"} or len(expected_sha256) != 64:
            return {}, (0, ())
        try:
            resolved = path.resolve()
            signature = self._stat_signature(resolved)
        except (OSError, RuntimeError, ValueError):
            return {}, (0, ())
        key = (str(resolved), expected_sha256)
        entry = self._entries.get(key)
        if entry is not None and entry.get("stat_signature") == signature:
            self._entries.move_to_end(key)
            return self._lookup_entry(entry, function_name, start, end)
        if entry is not None:
            self._drop(key)

        try:
            with resolved.open("rb") as source_file:
                source = source_file.read(_MAX_BEHAVIOR_SOURCE_BYTES + 1)
            after_signature = self._stat_signature(resolved)
            if (
                len(source) > _MAX_BEHAVIOR_SOURCE_BYTES
                or len(source) != signature[2]
                or signature != after_signature
                or hashlib.sha256(source).hexdigest() != expected_sha256
            ):
                return {}, (0, ())
            tree = ast.parse(source.decode("utf-8"), filename=str(resolved))
        except (
            OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError,
            MemoryError, OverflowError,
        ):
            return {}, (0, ())

        functions: dict[tuple[str, int, int], Any] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions[(
                    node.name, int(node.lineno), int(getattr(node, "end_lineno", node.lineno)),
                )] = node
        entry = {
            "stat_signature": after_signature,
            "source_size": len(source),
            "functions": functions,
            "body_facts": {},
            "calls": _file_wide_callable_call_index(tree),
        }
        if len(source) <= self.max_source_bytes:
            self._entries[key] = entry
            self._source_bytes += len(source)
            while (
                len(self._entries) > self.max_files
                or self._source_bytes > self.max_source_bytes
            ):
                self._drop(next(iter(self._entries)))
        return self._lookup_entry(entry, function_name, start, end)

    def _lookup_entry(
        self, entry: dict[str, Any], function_name: str, start: int, end: int,
    ) -> tuple[dict[str, Any], tuple[int, tuple[int, ...]]]:
        function_key = (function_name, start, end)
        functions = entry.get("functions")
        if not isinstance(functions, dict) or function_key not in functions:
            return {}, (0, ())
        body_facts = entry.get("body_facts")
        if not isinstance(body_facts, dict):
            return {}, (0, ())
        if function_key not in body_facts:
            body_facts[function_key] = _callable_behavior_facts(functions[function_key])
        calls = entry.get("calls")
        calls = calls if isinstance(calls, dict) else {}
        return body_facts[function_key], calls.get(function_name.casefold(), (0, ()))

    def _drop(self, key: tuple[str, str]) -> None:
        entry = self._entries.pop(key, None)
        if isinstance(entry, dict):
            self._source_bytes = max(0, self._source_bytes - int(entry.get("source_size") or 0))


def current_source_callable_behavior(
    candidate: Dict[str, Any], workspace_root: str | Path,
    behavior_cache: Optional[CurrentSourceBehaviorRequestCache] = None,
) -> Dict[str, Any]:
    """Return code-only behavior facts tied to an exact current source span/hash."""
    if not isinstance(candidate, dict):
        return {}
    pointer = candidate.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    relative = str(candidate.get("file") or pointer.get("file") or "")
    source_hash = str(candidate.get("source_sha256") or pointer.get("source_sha256") or "")
    line_range = candidate.get("line_range") or pointer.get("line_range") or {}
    if not isinstance(line_range, dict):
        return {}
    try:
        start, end = int(line_range.get("start")), int(line_range.get("end"))
        root = Path(workspace_root).resolve()
        contained = contained_relative_path(root, relative)
        source_path = (root / contained).resolve() if contained else None
        if source_path is None or not source_path.is_file():
            return {}
        source_path.relative_to(root)
    except (OSError, TypeError, ValueError):
        return {}

    function_name = str(
        candidate.get("probable_method") or candidate.get("method_name")
        or candidate.get("symbol_name") or pointer.get("symbol") or ""
    ).rsplit(".", 1)[-1]
    if behavior_cache is not None:
        facts, call_summary = behavior_cache.lookup(
            str(source_path), source_hash, function_name, start, end,
        )
    else:
        functions, calls = _current_python_behavior_index(str(source_path), source_hash)
        facts = functions.get((function_name, start, end))
        call_summary = calls.get(function_name.casefold(), (0, ()))
    if not isinstance(facts, dict) or not facts:
        return {}
    call_count, call_lines = call_summary
    return {
        "source_state": "hash_verified_current_python",
        "source_sha256": source_hash,
        "line_range": {"start": start, "end": end},
        "source_observed_call_count": call_count,
        "source_observed_call_lines": list(call_lines),
        "terms": set(facts["terms"]),
        "context_terms": set(facts["context_terms"]),
        "uses_context_parameter": bool(facts["uses_context_parameter"]),
        "returns_non_boolean": bool(facts["returns_non_boolean"]),
        "returns_computed_value": bool(facts["returns_computed_value"]),
        "contextual_value_flow": bool(facts["contextual_value_flow"]),
        "contextual_dependency_spans": list(facts["contextual_dependency_spans"]),
    }


def contextual_page_transform_query(query: str) -> bool:
    """Cheaply identify queries that can use the contextual page signal."""
    terms = behavior_terms(query)
    return bool(
        terms & _TRANSFORM_TERMS
        and terms & _CONTEXT_TERMS
        and terms & _PAGE_TERMS
    )


def contextual_page_transform_candidate(
    query: str, candidate: Dict[str, Any], matched_terms: set[str] | list[str],
) -> bool:
    """Cheap identifier prefilter; it never supplies recommendation evidence."""
    if not contextual_page_transform_query(query) or not isinstance(candidate, dict):
        return False
    name_terms: set[str] = set()
    for field in ("probable_method", "method_name", "symbol_name"):
        name_terms.update(behavior_terms(str(candidate.get(field) or "")))
    candidate_terms = name_terms | {
        str(term).casefold() for term in matched_terms if term
    }
    return bool(
        name_terms & _TRANSFORM_TERMS
        and candidate_terms & _PAGE_TERMS
    )


def contextual_page_transform_evidence(
    query: str, source_behavior: Dict[str, Any],
) -> Dict[str, Any]:
    """Recognize contextual parameters in computed returns from current source.

    The effect label records only the syntactic dataflow observed here. The
    operation label comes from executable identifier terms and remains a
    semantic heuristic requiring source inspection. This is static source
    evidence for ranking only; it establishes neither runtime execution nor
    correctness.
    """
    terms = behavior_terms(query)
    query_actions = sorted(terms & _TRANSFORM_TERMS)
    query_context = sorted(terms & _CONTEXT_TERMS)
    query_subject = sorted(terms & _PAGE_TERMS)
    preceding_context_negated = bool(re.search(
        r"\b(?:without|excluding|exclude|not|never)\b[^.!?]{0,48}"
        r"\b(?:previous|preceding|prior|sequence)\b",
        query,
        re.IGNORECASE,
    ))
    if not query_actions or not query_context or not query_subject or preceding_context_negated:
        return {}
    behavior = source_behavior if isinstance(source_behavior, dict) else {}
    if behavior.get("source_state") != "hash_verified_current_python":
        return {}
    source_terms = set(behavior.get("terms") or ())
    source_actions = sorted(source_terms & _TRANSFORM_TERMS)
    source_subject = sorted(source_terms & _PAGE_TERMS)
    source_context = sorted(set(behavior.get("context_terms") or ()) & _CONTEXT_TERMS)
    if (
        not source_actions or not source_subject or not source_context
        or not behavior.get("uses_context_parameter")
        or not behavior.get("returns_non_boolean")
        or not behavior.get("returns_computed_value")
        or not behavior.get("contextual_value_flow")
    ):
        return {}
    return {
        "state": "supported",
        "basis": "hash_verified_current_source_ast_dataflow; operation_terms_are_heuristic",
        "effect": "context_parameter_in_computed_return",
        "query_action_terms": query_actions,
        "source_action_terms": source_actions,
        "query_context_terms": query_context,
        "source_context_terms": source_context,
        "query_subject_terms": query_subject,
        "source_subject_terms": source_subject,
        "source_pointer": {
            "source_sha256": str(behavior.get("source_sha256") or ""),
            "line_range": behavior.get("line_range"),
        },
        "dataflow_spans": list(behavior.get("contextual_dependency_spans") or []),
        "runtime_execution": "not_established",
    }
