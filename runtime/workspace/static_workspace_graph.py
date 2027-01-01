"""Pure, bounded static Python edge extraction for a scoped workspace graph.

The caller supplies already-scoped source bytes and their expected current hashes.
This module performs no filesystem access, daemon initialization, persistence,
telemetry, history lookup, or runtime observation.
"""
from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from pecs_query.evidence_contract import source_symbols_from_ast


@dataclass(frozen=True)
class StaticWorkspaceGraphData:
    """In-memory nodes and directed static edges for exact source snapshots."""

    runtime_locality_payload: Dict[str, Dict[str, Any]]
    runtime_topology_edges: List[Dict[str, Any]]
    source_sha256_by_file: Dict[str, str]


@dataclass(frozen=True)
class _Unit:
    relative_path: str
    workspace_root: str
    module_id: str
    source: bytes
    source_text: str
    source_sha256: str
    tree: ast.Module
    symbols: Tuple[Dict[str, Any], ...]
    symbols_by_name: Mapping[str, Dict[str, Any]]


@dataclass(frozen=True)
class _Binding:
    kind: str  # "module", "class", or "function"
    relative_path: str
    node_id: str
    qualified_name: str = ""


_FUNCTION_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
_EDGE_TYPES = {"import", "method_call", "signal_slot"}


def _normal_relative_path(value: Any) -> Optional[str]:
    raw = str(value or "").replace("\\", "/")
    path = PurePosixPath(raw)
    if (
        not raw or path.is_absolute() or ".." in path.parts
        or any(part in {"", "."} for part in path.parts)
        or path.suffix.casefold() != ".py"
    ):
        return None
    normalized = path.as_posix()
    return normalized if normalized == raw else None


def _module_id(relative_path: str) -> str:
    path = PurePosixPath(relative_path)
    return "PECS_ID:" + ".".join(path.with_suffix("").parts)


def _line_range(symbol: Mapping[str, Any]) -> Dict[str, int]:
    return {"start": int(symbol.get("line", 0) or 0),
            "end": int(symbol.get("end_line", 0) or 0)}


def _is_callable_binding(symbol: Mapping[str, Any]) -> bool:
    binding = symbol.get("source_binding")
    state = binding.get("state") if isinstance(binding, dict) else "uncertain"
    return state in {"single_definition", "effective"}


def _source_node_id(unit: _Unit, qualified_name: str) -> str:
    return unit.module_id + "." + qualified_name


def _resolve_module_parts(
    parts: Iterable[str], units: Mapping[str, _Unit]
) -> Optional[str]:
    clean = [part for part in parts if part]
    if not clean or any(part in {".", ".."} or "/" in part for part in clean):
        return None
    stem = "/".join(clean)
    matches = [relative for relative in (stem + ".py", stem + "/__init__.py")
               if relative in units]
    return matches[0] if len(matches) == 1 else None


def _resolve_import_module(
    unit: _Unit, module: Optional[str], level: int,
    units: Mapping[str, _Unit],
) -> Optional[str]:
    module_parts = [part for part in (module or "").split(".") if part]
    current_parts = list(PurePosixPath(unit.relative_path).parent.parts)
    if level:
        trim = max(0, int(level) - 1)
        if trim > len(current_parts):
            return None
        base = current_parts[:len(current_parts) - trim] if trim else current_parts
        return _resolve_module_parts([*base, *module_parts], units)
    # When a copied module tree contains its own same-named dependency, keep
    # its static wiring within that physical copy. Fall back to workspace-root
    # imports only when no same-directory module exists.
    local = _resolve_module_parts([*current_parts, *module_parts], units)
    return local or _resolve_module_parts(module_parts, units)


def _top_level_definitions(unit: _Unit) -> Dict[str, List[Dict[str, Any]]]:
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for symbol in unit.symbols:
        if "." not in str(symbol.get("name") or ""):
            by_name.setdefault(str(symbol.get("name") or ""), []).append(symbol)
    return by_name


def _make_units(
    workspace_root: str,
    source_bytes_by_relative_path: Mapping[str, bytes],
    expected_source_sha256_by_relative_path: Optional[Mapping[str, str]],
) -> Dict[str, _Unit]:
    units: Dict[str, _Unit] = {}
    for raw_relative, raw_source in sorted(source_bytes_by_relative_path.items()):
        relative = _normal_relative_path(raw_relative)
        if relative is None or not isinstance(raw_source, bytes):
            continue
        digest = hashlib.sha256(raw_source).hexdigest()
        if expected_source_sha256_by_relative_path is not None:
            expected = expected_source_sha256_by_relative_path.get(relative)
            if not expected or expected != digest:
                continue
        try:
            source_text = raw_source.decode("utf-8-sig")
            tree = ast.parse(source_text)
            symbols = tuple(source_symbols_from_ast(tree))
        except (SyntaxError, UnicodeError, ValueError):
            continue
        symbols_by_name: Dict[str, Dict[str, Any]] = {}
        for symbol in symbols:
            name = str(symbol.get("name") or "")
            if name:
                # Preserve the existing `next(...)` lookup's first definition.
                symbols_by_name.setdefault(name, symbol)
        units[relative] = _Unit(
            relative_path=relative,
            workspace_root=workspace_root,
            module_id=_module_id(relative),
            source=raw_source,
            source_text=source_text,
            source_sha256=digest,
            tree=tree,
            symbols=symbols,
            symbols_by_name=symbols_by_name,
        )
    return units


def _locality_payload(units: Mapping[str, _Unit]) -> Dict[str, Dict[str, Any]]:
    payload: Dict[str, Dict[str, Any]] = {}
    for relative, unit in sorted(units.items()):
        payload[unit.module_id] = {
            "file": relative,
            "workspace_root": unit.workspace_root,
            "class": "",
            "method": "",
            "source_sha256": unit.source_sha256,
            "symbol_schema": "pecs.scoped_symbols.v1",
            "symbols": [dict(symbol) for symbol in unit.symbols],
        }
        for symbol in unit.symbols:
            qualified = str(symbol.get("name") or "")
            line_range = _line_range(symbol)
            if not qualified or line_range["start"] < 1 or line_range["end"] < line_range["start"]:
                continue
            payload[_source_node_id(unit, qualified)] = {
                "file": relative,
                "workspace_root": unit.workspace_root,
                "class": str(symbol.get("class") or ""),
                "method": str(symbol.get("method") or ""),
                "symbol_kind": str(symbol.get("kind") or "unknown"),
                "source_sha256": unit.source_sha256,
                "symbol_schema": "pecs.scoped_symbols.v1",
                "line_range": line_range,
                "source_binding": dict(symbol.get("source_binding") or {}),
            }
    return payload


def _edge(
    source: _Unit,
    source_node: str,
    target: _Unit,
    target_node: str,
    edge_type: str,
    derivation: str,
    line: int,
    source_range: Optional[Dict[str, int]],
    target_range: Optional[Dict[str, int]],
) -> Dict[str, Any]:
    return {
        "from": source_node,
        "to": target_node,
        "type": edge_type,
        "derivation": derivation,
        "line": int(line),
        "callsite_workspace_root": source.workspace_root,
        "callsite_file": source.relative_path,
        "callsite_source_sha256": source.source_sha256,
        "source_range": dict(source_range or {}),
        "target_range": dict(target_range or {}),
        "source_workspace_root": source.workspace_root,
        "source_file": source.relative_path,
        "source_sha256": source.source_sha256,
        "target_workspace_root": target.workspace_root,
        "target_file": target.relative_path,
        "target_sha256": target.source_sha256,
        "runtime_observation": "unknown",
        "static_evidence": "ast_possible_wiring",
    }


def _definitions_by_name(units: Mapping[str, _Unit]):
    definitions: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    classes: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for relative, unit in units.items():
        for symbol in unit.symbols:
            name = str(symbol.get("name") or "")
            if not name:
                continue
            definitions.setdefault((relative, name), []).append(symbol)
            if symbol.get("kind") == "class":
                classes.setdefault((relative, name), []).append(symbol)
    return definitions, classes


def _unique_symbol(
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
    relative: str,
    qualified_name: str,
    expected_kind: Optional[str] = None,
) -> Optional[_Binding]:
    unit = units.get(relative)
    symbols = list(definitions.get((relative, qualified_name), []))
    if unit is None or expected_kind and any(s.get("kind") != expected_kind for s in symbols):
        return None
    if len(symbols) != 1 or not _is_callable_binding(symbols[0]):
        return None
    symbol = symbols[0]
    kind = str(symbol.get("kind") or "")
    if kind not in {"class", "function", "method"}:
        return None
    return _Binding(kind="class" if kind == "class" else "function",
                    relative_path=relative,
                    node_id=_source_node_id(unit, qualified_name),
                    qualified_name=qualified_name)


def _module_scope_bindings(
    unit: _Unit, units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
    module_level_stores: set[str],
) -> Tuple[Dict[str, _Binding], List[Dict[str, Any]]]:
    """Resolve only unconditional module-scope import aliases to local AST objects."""
    aliases: Dict[str, _Binding] = {}
    import_edges: List[Dict[str, Any]] = []
    for statement in unit.tree.body:
        if isinstance(statement, ast.Import):
            for item in statement.names:
                if item.asname:
                    module_parts = item.name.split(".")
                    target_relative = _resolve_import_module(unit, item.name, 0, units)
                    local = item.asname
                elif "." not in item.name:
                    target_relative = _resolve_import_module(unit, item.name, 0, units)
                    local = item.name
                else:
                    # Without `as`, Python binds the top-level package name.
                    continue
                if target_relative:
                    target_unit = units[target_relative]
                    aliases[local] = _Binding("module", target_relative, target_unit.module_id)
                    import_edges.append(_edge(
                        unit, unit.module_id, target_unit, target_unit.module_id,
                        "import", "ast_import_alias", statement.lineno, None, None,
                    ))
        elif isinstance(statement, ast.ImportFrom):
            base_relative = _resolve_import_module(unit, statement.module, statement.level, units)
            base_defs = _top_level_definitions(units[base_relative]) if base_relative else {}
            for item in statement.names:
                if item.name == "*":
                    continue
                local = item.asname or item.name
                resolved: Optional[_Binding] = None
                resolved_relative: Optional[str] = None
                if base_relative:
                    candidates = [
                        symbol for symbol in base_defs.get(item.name, [])
                        if symbol.get("kind") in {"class", "function"}
                    ]
                    submodule_relative = _resolve_module_parts(
                        [*PurePosixPath(base_relative).with_suffix("").parts, item.name], units
                    )
                    if len(candidates) == 1 and submodule_relative is None:
                        resolved = _unique_symbol(
                            units, definitions, base_relative, item.name,
                            str(candidates[0].get("kind") or ""),
                        )
                        resolved_relative = base_relative
                    elif not candidates and submodule_relative is not None:
                        target_unit = units[submodule_relative]
                        resolved = _Binding("module", submodule_relative, target_unit.module_id)
                        resolved_relative = submodule_relative
                    # A symbol and same-named submodule, multiple declarations,
                    # or re-export chain are deliberately ambiguous here.
                elif statement.level:
                    package_relative = _resolve_import_module(unit, None, statement.level, units)
                    if package_relative:
                        submodule_relative = _resolve_module_parts(
                            [*PurePosixPath(package_relative).with_suffix("").parts, item.name], units
                        )
                        if submodule_relative:
                            target_unit = units[submodule_relative]
                            resolved = _Binding("module", submodule_relative, target_unit.module_id)
                            resolved_relative = submodule_relative
                if resolved is None or resolved_relative is None:
                    continue
                # Any module-scope store to the alias in another statement can
                # shadow it. Import declarations are the sole supported binding.
                aliases[local] = resolved
                target_unit = units[resolved_relative]
                if resolved.kind == "module":
                    target_node = target_unit.module_id
                    target_symbol = None
                else:
                    target_node = resolved.node_id
                    target_symbol = next((s for s in target_unit.symbols
                                          if s.get("name") == resolved.qualified_name), None)
                import_edges.append(_edge(
                    unit, unit.module_id, target_unit, target_node,
                    "import", "ast_import_alias", statement.lineno, None,
                    _line_range(target_symbol) if target_symbol else None,
                ))
    for name in list(aliases):
        if name in module_level_stores:
            aliases.pop(name, None)
    return aliases, import_edges


def _module_level_stores(tree: ast.Module) -> set[str]:
    stores = set()
    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.ClassDef,) + _FUNCTION_TYPES + (ast.Lambda,)):
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            stores.add(node.id)
        for child in ast.iter_child_nodes(node):
            visit(child)
    for statement in tree.body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            continue
        visit(statement)
    return stores


def _parent_map(tree: ast.AST) -> Dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _scope_records(unit: _Unit):
    records = []
    def walk(body: List[ast.stmt], prefix: str = "", owner_class: Optional[ast.ClassDef] = None):
        for statement in body:
            if isinstance(statement, ast.ClassDef):
                qualified = f"{prefix}.{statement.name}" if prefix else statement.name
                for child in statement.body:
                    if isinstance(child, _FUNCTION_TYPES):
                        child_qualified = f"{qualified}.{child.name}"
                        records.append((child, _source_node_id(unit, child_qualified), statement, child_qualified))
                        walk(child.body, child_qualified, None)
                    elif isinstance(child, ast.ClassDef):
                        walk([child], qualified, statement)
            elif isinstance(statement, _FUNCTION_TYPES):
                qualified = f"{prefix}.{statement.name}" if prefix else statement.name
                records.append((statement, _source_node_id(unit, qualified), owner_class, qualified))
                walk(statement.body, qualified, None)
    walk(unit.tree.body)
    return records


def _walk_without_nested_scopes(node: ast.AST):
    stack = [node]
    while stack:
        current = stack.pop()
        if current is not node and isinstance(current, (ast.ClassDef,) + _FUNCTION_TYPES + (ast.Lambda,)):
            continue
        yield current
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def _direct_function_bindings(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, _Binding],
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
    relative: str,
    shadowed_names: set[str],
) -> Dict[str, Tuple[_Binding, ast.AST]]:
    """Unique unconditional local instances created from resolvable classes."""
    writes: Dict[str, List[Tuple[ast.AST, _Binding]]] = {}
    direct_statements = set(function.body)
    stores: Dict[str, int] = {}
    for node in _walk_without_nested_scopes(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            stores[node.id] = stores.get(node.id, 0) + 1
        if isinstance(node, ast.Assign) and node in direct_statements:
            value = node.value
            binding = _resolve_constructor(
                value, aliases, units, definitions, relative,
                shadowed_names=shadowed_names,
            )
            if binding:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        writes.setdefault(target.id, []).append((node, binding))
        elif isinstance(node, ast.AnnAssign) and node in direct_statements and node.value is not None:
            binding = _resolve_constructor(
                node.value, aliases, units, definitions, relative,
                shadowed_names=shadowed_names,
            )
            if binding and isinstance(node.target, ast.Name):
                writes.setdefault(node.target.id, []).append((node, binding))
    for arg in (*function.args.posonlyargs, *function.args.args,
                *function.args.kwonlyargs):
        stores[arg.arg] = stores.get(arg.arg, 0) + 1
    if function.args.vararg:
        stores[function.args.vararg.arg] = stores.get(function.args.vararg.arg, 0) + 1
    if function.args.kwarg:
        stores[function.args.kwarg.arg] = stores.get(function.args.kwarg.arg, 0) + 1
    result: Dict[str, Tuple[_Binding, ast.AST]] = {}
    for name, matches in writes.items():
        if len(matches) == 1 and stores.get(name) == 1:
            result[name] = (matches[0][1], matches[0][0])
    return result


def _local_binding_precedes_call(
    binding_record: Optional[Tuple[_Binding, ast.AST]], call: ast.Call,
) -> Optional[_Binding]:
    """Resolve a unique direct local binding only after its initializer ran."""
    if not binding_record:
        return None
    binding, statement = binding_record
    end_line = getattr(statement, "end_lineno", statement.lineno)
    end_column = getattr(statement, "end_col_offset", statement.col_offset)
    if (end_line, end_column) > (call.lineno, call.col_offset):
        return None
    return binding


def _resolve_constructor(
    expression: ast.AST,
    aliases: Mapping[str, _Binding],
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
    relative: str,
    shadowed_names: set[str],
) -> Optional[_Binding]:
    if not isinstance(expression, ast.Call):
        return None
    if isinstance(expression.func, ast.Name):
        name = expression.func.id
        if name in shadowed_names:
            return None
    binding = _resolve_callable(expression.func, aliases, units, definitions)
    if (
        binding is None
        and isinstance(expression.func, ast.Name)
    ):
        binding = _unique_symbol(
            units, definitions, relative, expression.func.id, "class"
        )
    return binding if binding and binding.kind == "class" else None


def _function_local_import_constructors(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
    relative: str,
) -> Dict[int, Tuple[_Binding, int]]:
    """Bind direct imported-class calls within one function statement list.

    Only a direct ``from module import Class`` followed by ``Class()`` in the
    same function body or direct ``try.body`` is accepted. Other block shapes,
    writes/deletes, duplicate aliases, and ambiguous targets stay unresolved.
    """
    block_lists: List[List[ast.stmt]] = [function.body]
    block_lists.extend(
        statement.body
        for statement in function.body
        if isinstance(statement, ast.Try)
    )
    block_lists = [
        statements for statements in block_lists
        if any(isinstance(statement, ast.ImportFrom) for statement in statements)
    ]
    if not block_lists:
        return {}
    imported_names: Dict[str, int] = {}
    function_writes = {
        node.id
        for node in _walk_without_nested_scopes(function)
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
    }
    if isinstance(function, _FUNCTION_TYPES):
        function_writes.update(
            arg.arg for arg in (
                *function.args.posonlyargs, *function.args.args,
                *function.args.kwonlyargs,
            )
        )
        if function.args.vararg:
            function_writes.add(function.args.vararg.arg)
        if function.args.kwarg:
            function_writes.add(function.args.kwarg.arg)
    for statement in _walk_without_nested_scopes(function):
        if isinstance(statement, ast.ImportFrom):
            for item in statement.names:
                if item.name != "*":
                    name = item.asname or item.name
                    imported_names[name] = imported_names.get(name, 0) + 1
        elif isinstance(statement, ast.Import):
            for item in statement.names:
                name = item.asname or item.name.split(".", 1)[0]
                imported_names[name] = imported_names.get(name, 0) + 1
    resolved_calls: Dict[int, Tuple[_Binding, int]] = {}
    for statements in block_lists:
        imported: Dict[str, List[Tuple[Tuple[int, int], _Binding]]] = {}
        local_stores: set[str] = set()
        for statement in statements:
            if isinstance(statement, ast.ImportFrom):
                base_relative = _resolve_import_module(
                    units[relative], statement.module, statement.level, units
                )
                base_defs = _top_level_definitions(units[base_relative]) if base_relative else {}
                for item in statement.names:
                    if item.name == "*" or not base_relative:
                        continue
                    matches = [
                        symbol for symbol in base_defs.get(item.name, [])
                        if symbol.get("kind") == "class"
                    ]
                    if len(matches) != 1:
                        continue
                    binding = _unique_symbol(
                        units, definitions, base_relative, item.name, "class"
                    )
                    if binding is not None:
                        imported.setdefault(item.asname or item.name, []).append(
                            ((statement.lineno, statement.col_offset), binding)
                        )
                continue
            for node in _walk_without_nested_scopes(statement):
                if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    local_stores.add(node.id)

        if not imported:
            continue
        for statement in statements:
            for node in _walk_without_nested_scopes(statement):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                    continue
                name = node.func.id
                candidates = imported.get(name, [])
                if (len(candidates) != 1 or imported_names.get(name) != 1
                        or name in local_stores or name in function_writes):
                    continue
                import_position, binding = candidates[0]
                call_position = (node.lineno, node.func.col_offset)
                if import_position < call_position:
                    resolved_calls[id(node)] = (binding, import_position[0])
    return resolved_calls


def _function_shadowed_names(function: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in _walk_without_nested_scopes(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ImportFrom):
            names.update(
                item.asname or item.name
                for item in node.names if item.name != "*"
            )
        elif isinstance(node, ast.Import):
            names.update(
                item.asname or item.name.split(".", 1)[0]
                for item in node.names
            )
    if isinstance(function, _FUNCTION_TYPES):
        args = [*function.args.posonlyargs, *function.args.args,
                *function.args.kwonlyargs]
        names.update(arg.arg for arg in args)
        if function.args.vararg:
            names.add(function.args.vararg.arg)
        if function.args.kwarg:
            names.add(function.args.kwarg.arg)
    return names


def _resolve_callable(
    expression: ast.AST,
    aliases: Mapping[str, _Binding],
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
) -> Optional[_Binding]:
    if isinstance(expression, ast.Name):
        binding = aliases.get(expression.id)
        return binding if binding and binding.kind in {"class", "function"} else None
    if isinstance(expression, ast.Attribute) and isinstance(expression.value, ast.Name):
        module_binding = aliases.get(expression.value.id)
        if not module_binding or module_binding.kind != "module":
            return None
        return _unique_symbol(
            units, definitions, module_binding.relative_path, expression.attr, "class"
        )
    return None


def _unique_module_function_binding(
    unit: _Unit,
    name: str,
    aliases: Mapping[str, _Binding],
    module_level_stores: set[str],
) -> Optional[_Binding]:
    """Resolve one unconditional module function, excluding competing bindings."""
    if name in aliases or name in module_level_stores:
        return None
    direct = [
        node for node in unit.tree.body
        if isinstance(node, _FUNCTION_TYPES) and node.name == name
    ]
    if len(direct) != 1:
        return None
    symbol = unit.symbols_by_name.get(name)
    if not symbol or symbol.get("kind") != "function":
        return None
    return _Binding(
        "function", unit.relative_path, _source_node_id(unit, name), name,
    )


def _class_attribute_bindings(
    unit: _Unit,
    class_node: ast.ClassDef,
    methods: List[Tuple[ast.AST, str, ast.ClassDef, str]],
    aliases: Mapping[str, _Binding],
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
    parents: Mapping[ast.AST, ast.AST],
    module_level_stores: set[str],
) -> Dict[str, _Binding]:
    writes: Dict[str, List[Tuple[ast.AST, _Binding, bool]]] = {}
    method_nodes = [item[0] for item in methods if item[2] is class_node]
    for method in method_nodes:
        # The shadow set is constant for a method. Compute it once rather than
        # walking the complete method AST for every assignment node below.
        shadowed_names = _function_shadowed_names(method) | module_level_stores
        for node in _walk_without_nested_scopes(method):
            targets: List[ast.AST] = []
            value: Optional[ast.AST] = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, ast.AnnAssign):
                targets, value = [node.target], node.value
            if value is None:
                continue
            binding = _resolve_constructor(
                value, aliases, units, definitions, unit.relative_path,
                shadowed_names=shadowed_names,
            )
            if not binding:
                continue
            for target in targets:
                if (isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"):
                    attr = target.attr
                    direct_init = (
                        isinstance(method, _FUNCTION_TYPES)
                        and method.name == "__init__"
                        and parents.get(node) is method
                    )
                    writes.setdefault(attr, []).append((node, binding, direct_init))
    return {
        name: items[0][1]
        for name, items in writes.items()
        if len(items) == 1 and items[0][2]
    }


def _member_method(
    binding: _Binding,
    method_name: str,
    units: Mapping[str, _Unit],
    definitions: Mapping[Tuple[str, str], List[Dict[str, Any]]],
) -> Optional[_Binding]:
    return _unique_symbol(
        units, definitions, binding.relative_path,
        f"{binding.qualified_name}.{method_name}", "method",
    )


def _edge_metadata_for(
    source: _Unit, target: _Unit, source_range: Optional[Dict[str, int]],
    target_range: Optional[Dict[str, int]],
) -> Tuple[Optional[Dict[str, int]], Optional[Dict[str, int]]]:
    return source_range, target_range


def _extract_edges(
    units: Mapping[str, _Unit],
    locality_payload: Mapping[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    definitions, _classes = _definitions_by_name(units)
    # The pure binder needs these maps while resolving import aliases.
    aliases_by_file: Dict[str, Dict[str, _Binding]] = {}
    module_stores_by_file: Dict[str, set[str]] = {}
    edges: List[Dict[str, Any]] = []
    for relative, unit in sorted(units.items()):
        module_level_stores = _module_level_stores(unit.tree)
        aliases, imports = _module_scope_bindings(
            unit, units, definitions, module_level_stores
        )
        aliases_by_file[relative] = aliases
        module_stores_by_file[relative] = module_level_stores
        edges.extend(imports)

    for relative, unit in sorted(units.items()):
        aliases = aliases_by_file[relative]
        scopes = _scope_records(unit)
        scopes_by_class: Dict[int, List[Tuple[ast.AST, str, ast.ClassDef, str]]] = {}
        for record in scopes:
            if record[2] is not None:
                scopes_by_class.setdefault(id(record[2]), []).append(record)
        parents = _parent_map(unit.tree)
        # Exact class-object bindings are collected only from a single direct
        # initializer assignment; all other receiver forms remain unresolved.
        class_members: Dict[str, Dict[str, _Binding]] = {}
        class_method_writes: Dict[int, set[str]] = {}
        for class_node in (node for node in ast.walk(unit.tree) if isinstance(node, ast.ClassDef)):
            class_methods = scopes_by_class.get(id(class_node), [])
            class_members[class_node.name] = _class_attribute_bindings(
                unit, class_node, class_methods, aliases, units, definitions,
                parents, module_stores_by_file[relative],
            )
            class_method_writes[id(class_node)] = {
                target.attr
                for method, _caller_id, owner, _qualified in class_methods
                if owner is class_node
                for node in _walk_without_nested_scopes(method)
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete))
                for target in (
                    node.targets if isinstance(node, ast.Assign)
                    else [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign))
                    else node.targets
                )
                if isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            }

        for function, caller_id, owner_class, qualified in scopes:
            module_level_stores = module_stores_by_file[relative]
            function_local_imports = _function_local_import_constructors(
                function, units, definitions, relative
            )
            # Local and direct call binding use the same lexical shadow state.
            call_shadowed_names = _function_shadowed_names(function) | module_level_stores
            local_bindings = _direct_function_bindings(
                function, aliases, units, definitions, relative,
                call_shadowed_names,
            )
            local_names = set(local_bindings)
            if isinstance(function, _FUNCTION_TYPES):
                local_names.update(arg.arg for arg in (
                    *function.args.posonlyargs, *function.args.args,
                    *function.args.kwonlyargs,
                ))
                if function.args.vararg:
                    local_names.add(function.args.vararg.arg)
                if function.args.kwarg:
                    local_names.add(function.args.kwarg.arg)
            caller_symbol_name = qualified
            caller_symbol = unit.symbols_by_name.get(caller_symbol_name)
            caller_range = _line_range(caller_symbol) if caller_symbol else None
            direct_statements = set(function.body)
            nested_functions = {
                statement.name
                for statement in function.body
                if isinstance(statement, _FUNCTION_TYPES)
            }
            # Direct constructor edges require an actual AST call and an
            # unshadowed, uniquely resolvable class binding.
            for node in _walk_without_nested_scopes(function):
                if not isinstance(node, ast.Call):
                    continue
                local_import = function_local_imports.get(id(node))
                call_binding = local_import[0] if local_import else None
                if isinstance(node.func, ast.Name):
                    nested_name = f"{qualified}.{node.func.id}"
                    nested_symbol = unit.symbols_by_name.get(nested_name)
                    if (
                        node.func.id in nested_functions
                        and node.func.id not in call_shadowed_names
                        and nested_symbol
                        and nested_symbol.get("kind") == "function"
                    ):
                        call_binding = _Binding(
                            "function", relative,
                            _source_node_id(unit, nested_name), nested_name,
                        )
                    if call_binding is None and node.func.id not in call_shadowed_names:
                        call_binding = _resolve_constructor(
                            node, aliases, units, definitions, relative,
                            shadowed_names=call_shadowed_names,
                        )
                    if call_binding is None and node.func.id not in call_shadowed_names:
                        call_binding = _resolve_callable(
                            node.func, aliases, units, definitions
                        )
                    if (
                        call_binding is None
                        and node.func.id not in call_shadowed_names
                        and owner_class is None
                        and qualified == function.name
                    ):
                        call_binding = _unique_module_function_binding(
                            unit, node.func.id, aliases, module_level_stores,
                        )
                elif isinstance(node.func, ast.Attribute):
                    receiver = node.func.value
                    if not (
                        isinstance(receiver, ast.Name)
                        and receiver.id in call_shadowed_names
                    ):
                        call_binding = _resolve_callable(
                            node.func, aliases, units, definitions
                        )
                if call_binding and call_binding.kind in {"class", "function"}:
                    target_unit = units[call_binding.relative_path]
                    target_symbol = target_unit.symbols_by_name.get(
                        call_binding.qualified_name
                    )
                    target_range = _line_range(target_symbol) if target_symbol else None
                    if call_binding.kind == "class":
                        derivation = "ast_constructor_call"
                    elif call_binding.relative_path == relative and call_binding.qualified_name.startswith(qualified + "."):
                        derivation = "ast_nested_function_call"
                    elif call_binding.relative_path == relative:
                        derivation = "ast_same_module_function_call"
                    else:
                        derivation = "ast_imported_function_call"
                    edge = _edge(
                        unit, caller_id, target_unit, call_binding.node_id,
                        "method_call", derivation,
                        node.lineno, caller_range, target_range,
                    )
                    if local_import is not None:
                        edge["supporting_import_line"] = local_import[1]
                    edges.append(edge)
                    continue
                if not isinstance(node.func, ast.Attribute):
                    continue
                if node.func.attr == "connect" and node.args:
                    callback = node.args[0]
                    callback_binding = None
                    callback_method_name = ""
                    if isinstance(callback, ast.Attribute):
                        callback_method_name = callback.attr
                        callback_receiver = callback.value
                        if isinstance(callback_receiver, ast.Name):
                            if callback_receiver.id == "self" and owner_class is not None:
                                if callback_method_name not in class_method_writes.get(
                                    id(owner_class), set()
                                ):
                                    callback_binding = _Binding(
                                        "class", relative,
                                        _source_node_id(unit, owner_class.name),
                                        owner_class.name,
                                    )
                            else:
                                callback_binding = _local_binding_precedes_call(
                                    local_bindings.get(callback_receiver.id), node
                                )
                        elif (
                            isinstance(callback_receiver, ast.Attribute)
                            and isinstance(callback_receiver.value, ast.Name)
                            and callback_receiver.value.id == "self"
                            and owner_class is not None
                        ):
                            callback_binding = class_members.get(
                                owner_class.name, {}
                            ).get(callback_receiver.attr)

                    callback_method = (
                        _unique_symbol(
                            units, definitions, relative,
                            f"{owner_class.name}.{callback_method_name}", "method",
                        )
                        if callback_binding is not None
                        and callback_binding.kind == "class"
                        and callback_binding.relative_path == relative
                        and callback_binding.qualified_name == getattr(owner_class, "name", None)
                        else _member_method(
                            callback_binding, callback_method_name, units, definitions
                        )
                        if callback_binding is not None
                        else None
                    )
                    if callback_method is not None:
                        target_unit = units[callback_method.relative_path]
                        target_symbol = target_unit.symbols_by_name.get(
                            callback_method.qualified_name
                        )
                        edges.append(_edge(
                            unit, caller_id, target_unit, callback_method.node_id,
                            "signal_slot", "ast_bound_signal_slot_method",
                            node.lineno, caller_range,
                            _line_range(target_symbol) if target_symbol else None,
                        ))
                    continue
                receiver = node.func.value
                binding = None
                derivation = ""
                if (
                    isinstance(receiver, ast.Name)
                    and receiver.id == "self"
                    and owner_class is not None
                ):
                    if node.func.attr in class_method_writes.get(id(owner_class), set()):
                        continue
                    target_method = _unique_symbol(
                        units, definitions, relative,
                        f"{owner_class.name}.{node.func.attr}", "method",
                    )
                    if target_method is None:
                        continue
                    target_unit = units[target_method.relative_path]
                    target_symbol = target_unit.symbols_by_name.get(
                        target_method.qualified_name
                    )
                    edges.append(_edge(
                        unit, caller_id, target_unit, target_method.node_id,
                        "method_call", "ast_same_class_instance_method_call",
                        node.lineno, caller_range,
                        _line_range(target_symbol) if target_symbol else None,
                    ))
                    continue
                if isinstance(receiver, ast.Name):
                    binding = _local_binding_precedes_call(
                        local_bindings.get(receiver.id), node
                    )
                    if binding is not None:
                        derivation = "ast_unique_local_instance_method_call"
                elif (
                    isinstance(receiver, ast.Attribute)
                    and isinstance(receiver.value, ast.Name)
                    and receiver.value.id == "self"
                    and owner_class is not None
                ):
                    binding = class_members.get(owner_class.name, {}).get(receiver.attr)
                    derivation = "ast_unique_instance_member_method_call"
                if not binding:
                    continue
                target_method = _member_method(binding, node.func.attr, units, definitions)
                if not target_method:
                    continue
                target_unit = units[target_method.relative_path]
                target_symbol = target_unit.symbols_by_name.get(
                    target_method.qualified_name
                )
                edges.append(_edge(
                    unit, caller_id, target_unit, target_method.node_id,
                    "method_call", derivation, node.lineno, caller_range,
                    _line_range(target_symbol) if target_symbol else None,
                ))

    # Only known callable/static relation types are emitted. Collapse repeated
    # callsites deterministically while retaining all exact lines as provenance.
    grouped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for edge in edges:
        if edge.get("type") not in _EDGE_TYPES:
            continue
        key = (str(edge.get("from")), str(edge.get("to")),
               str(edge.get("type")), str(edge.get("derivation")))
        current = grouped.get(key)
        if current is None:
            grouped[key] = dict(edge)
            grouped[key]["callsite_lines"] = [int(edge["line"])]
        else:
            current["callsite_lines"] = sorted(set(
                current["callsite_lines"] + [int(edge["line"])]
            ))
    return [grouped[key] for key in sorted(grouped)]


def build_static_workspace_graph_data(
    workspace_root: str,
    source_bytes_by_relative_path: Mapping[str, bytes],
    expected_source_sha256_by_relative_path: Optional[Mapping[str, str]] = None,
) -> StaticWorkspaceGraphData:
    """Build graph nodes and static import/call edges from scoped source bytes.

    Paths must be canonical workspace-relative Python paths. The caller is
    responsible for collecting only reachable files contained by the explicit
    workspace root; optional expected hashes bind each snapshot to its source
    index digest. No filesystem reads, daemon construction, history, persistence,
    telemetry, or observed runtime data occurs here.
    """
    if not isinstance(workspace_root, str) or not workspace_root.strip():
        raise ValueError("workspace_root must be explicit")
    units = _make_units(
        workspace_root, source_bytes_by_relative_path,
        expected_source_sha256_by_relative_path,
    )
    payload = _locality_payload(units)
    edges = _extract_edges(units, payload)
    return StaticWorkspaceGraphData(
        runtime_locality_payload=payload,
        runtime_topology_edges=edges,
        source_sha256_by_file={relative: unit.source_sha256
                               for relative, unit in sorted(units.items())},
    )
