"""Identity and source provenance shared by producers, retrieval and validation.

These helpers do not persist state or infer runtime execution from structure.
"""
from __future__ import annotations

import ast
import hashlib
from functools import lru_cache
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Set, Tuple


# Common action nominalizations use the same lexical concept as the callable
# they describe. Keep the noun as the query's visible concept while allowing
# source identifiers to match the corresponding verb. These are evidence
# aliases only; they do not turn a noun phrase into an action request.
def is_descendant_workspace_source(workspace_root: Any, file_path: Any) -> bool:
    """Return true for a contained source path below its own PECS workspace marker."""
    try:
        root = Path(str(workspace_root)).expanduser().resolve()
        path = Path(str(file_path)).expanduser().resolve()
        path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    for parent in path.parents:
        if parent == root:
            break
        try:
            parent.relative_to(root)
        except ValueError:
            break
        if (parent / ".pecs").is_dir():
            return True
    return False


_FUNCTIONAL_NOMINAL_ALIASES = {
    "completion": "complete",
    "completions": "complete",
    "detection": "detect",
    "detections": "detect",
    "extraction": "extract",
    "extractions": "extract",
    "selection": "select",
    "selections": "select",
    "mappings": "mapping",
}


def identity(value: str) -> str:
    value = str(value or '').replace('\\', '/').lower().removeprefix('pecs_id:')
    if value.endswith('.py'):
        value = value[:-3]
    return re.sub(r'[^a-z0-9]', '', value)


def locality_identity(value: str) -> str:
    """Equivalent file/PECS spellings without collapsing namespace boundaries."""
    value = str(value or '').replace('\\', '/').removeprefix('PECS_ID:')
    if value.endswith('.py'):
        value = value[:-3]
    return value.replace('/', '.').lower()


def words(value: str, *, split_acronym_titlecase: bool = False) -> set:
    original = str(value)
    legacy = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', original)
    tokens = set(re.findall(r'[a-z][a-z0-9]*', legacy.lower()))
    if split_acronym_titlecase:
        # Ownership-only evidence may need the standard acronym boundary:
        # PDFViewer -> PDF Viewer. Keep all legacy tokens as well.
        expanded = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', original)
        expanded = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', expanded)
        tokens.update(re.findall(r'[a-z][a-z0-9]*', expanded.lower()))
    return tokens


@lru_cache(maxsize=96)
def _current_python_callable_calls(
    source_path: str, expected_sha256: str
) -> Dict[Tuple[str, int, int], frozenset[str]]:
    """Index direct calls for a source snapshot after verifying its exact hash."""
    path = Path(source_path)
    if path.suffix.casefold() not in {".py", ".pyw"}:
        return {}
    try:
        source = path.read_bytes()
    except OSError:
        return {}
    if hashlib.sha256(source).hexdigest() != expected_sha256:
        return {}
    try:
        tree = ast.parse(source.decode("utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return {}

    class DirectCalls(ast.NodeVisitor):
        def __init__(self, root: ast.AST) -> None:
            self.root = root
            self.names: set[str] = set()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node is self.root:
                for statement in node.body:
                    self.visit(statement)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            if node is self.root:
                for statement in node.body:
                    self.visit(statement)

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            return

        def visit_Call(self, node: ast.Call) -> None:
            callee = node.func
            if isinstance(callee, ast.Attribute):
                self.names.add(str(callee.attr).casefold())
            elif isinstance(callee, ast.Name):
                self.names.add(str(callee.id).casefold())
            self.generic_visit(node)

    calls: Dict[Tuple[str, int, int], frozenset[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visitor = DirectCalls(node)
            visitor.visit(node)
            calls[(node.name, node.lineno, getattr(node, "end_lineno", node.lineno))] = frozenset(visitor.names)
    return calls


def current_callable_source_calls(candidate: Dict[str, Any]) -> Set[str]:
    """Return direct call names from one exact, current Python candidate body.

    This is static source evidence only. It does not prove that the call ran or
    that its outcome was accepted. Stale, missing, unreadable, or out-of-root
    source pointers return no calls.
    """
    target = candidate if isinstance(candidate, dict) else {}
    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    provenance = evidence.get("source_provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    objects = provenance.get("source_objects")
    objects = objects if isinstance(objects, dict) else {}
    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
    source_object = objects.get(node_id)
    source_object = source_object if isinstance(source_object, dict) else {}

    root_text = str(pointer.get("workspace_root") or source_object.get("workspace_root") or target.get("workspace_root") or "")
    relative_text = str(pointer.get("file") or source_object.get("source_relative_path") or source_object.get("source_file") or target.get("file") or target.get("probable_file") or "")
    expected_hash = str(pointer.get("source_sha256") or target.get("source_sha256") or source_object.get("current_source_sha256") or "")
    line_range = pointer.get("line_range") or target.get("line_range") or source_object.get("source_range") or {}
    if not root_text or not relative_text or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        return set()
    if not isinstance(line_range, dict):
        return set()
    start, end = line_range.get("start"), line_range.get("end")
    if not isinstance(start, int) or isinstance(start, bool) or not isinstance(end, int) or isinstance(end, bool) or start < 1 or end < start:
        return set()
    method = str(target.get("probable_method") or target.get("method_name") or source_object.get("method_name") or "")
    if not method:
        return set()
    try:
        root = Path(root_text).expanduser().resolve()
        relative = Path(relative_text)
        path = relative.resolve() if relative.is_absolute() else (root / relative).resolve()
        path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return set()
    calls = _current_python_callable_calls(str(path), expected_hash)
    return set(calls.get((method, start, end), frozenset()))


def query_term_groups(
    query_terms: Iterable[str], *, atomic_acronym_compounds: bool = False
) -> List[Tuple[str, Set[str]]]:
    """Group a CamelCase token with parser-added word aliases for scoring.

    QueryParser preserves the whole identifier and appends its CamelCase
    fragments. Those forms improve retrieval recall, but they describe one
    query concept and must count once in comparative ranking.
    """
    values: List[str] = []
    seen = set()
    for raw in query_terms:
        token = str(raw or '').strip()
        if not token:
            continue
        aliases = [token.casefold()]
        if "-" in token:
            parts = [part.casefold() for part in token.split("-") if part]
            aliases.append(token.casefold().replace("-", "_"))
            # Descriptive hyphenated phrases contribute their parts as
            # secondary context within one concept. This does not make a
            # partial match an exact identifier or a full-compound match.
            atomic_technology = (
                any(len(part) <= 3 for part in parts)
                and any(len(part) >= 4 for part in parts)
            )
            if len(parts) > 1 and not atomic_technology:
                aliases.extend(parts)
        expanded = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', token)
        expanded = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', expanded)
        aliases.extend(part.casefold() for part in expanded.split())
        for alias in aliases:
            if len(alias) > 1 and alias not in seen:
                seen.add(alias)
                values.append(alias)

    groups: List[Tuple[str, Set[str]]] = []
    consumed: Set[int] = set()
    for index, token in enumerate(values):
        if index in consumed:
            continue
        match_end = None
        concatenated = ''
        for end in range(index + 1, min(len(values), index + 5)):
            concatenated += values[end]
            if concatenated == token:
                match_end = end
                break
            if len(concatenated) >= len(token):
                break
        if match_end is None and "-" in token:
            parts = [part for part in token.split("-") if part]
            positions = [
                values.index(part, index + 1)
                for part in parts
                if part in values[index + 1:]
            ]
            if len(parts) > 1 and len(positions) == len(parts) and positions == list(
                range(positions[0], positions[0] + len(parts))
            ):
                match_end = positions[-1]
        if match_end is None:
            aliases = {token}
            nominal_alias = _FUNCTIONAL_NOMINAL_ALIASES.get(token)
            if nominal_alias:
                aliases.add(nominal_alias)
            # English action nouns formed with -ization describe the matching
            # -ize operation while remaining one query concept. This lets a
            # query for normalization find a normalize callable without
            # inventing a second score or weakening unrelated word matches.
            if token.endswith("ization") and len(token) > len("ization"):
                aliases.add(token[:-len("ization")] + "ize")
            groups.append((token, aliases))
            continue
        aliases = {token, *values[index + 1:match_end + 1]}
        nominal_alias = _FUNCTIONAL_NOMINAL_ALIASES.get(token)
        if nominal_alias:
            aliases.add(nominal_alias)
        consumed.update(range(index + 1, match_end + 1))
        # A parser-expanded acronym compound such as OpenCV, PaddleOCR, or
        # PDFViewer is one query concept. Letting its short acronym fragment
        # match independently would make any OCR or PDF symbol appear to match
        # PaddleOCR/PDFViewer, even when the complete technology/identifier is
        # absent. Natural-language queries such as "PDF viewer" remain two
        # independent groups and continue to match tokenized source names.
        has_acronym_fragment = atomic_acronym_compounds and any(
            alias != token and 2 <= len(alias) <= 3
            and any(len(other) >= 4 for other in aliases if other != token)
            for alias in aliases
        )
        groups.append((token, {token} if has_acronym_fragment else aliases))
    return groups


def query_functional_action_groups(
    query_terms: Iterable[str], *, raw_query: str = ""
) -> List[Tuple[str, Set[str]]]:
    """Return query groups that express callable action evidence.

    Explicit verbs use the parser's existing action roles. The common event
    nouns ``detection`` and ``extraction`` may also match their callable forms,
    but only while they remain positive functional subjects. Other nouns,
    including ``selection``, remain subjects rather than becoming actions.
    """
    from pecs_query.query_parser import query_term_roles

    terms = [str(value) for value in query_terms if value]
    normalized_terms = {term.casefold() for term in terms}
    roles = query_term_roles(terms, raw_query=raw_query)
    labels = {str(value).casefold() for value in (roles.get("actions") or []) if value}
    positive_subjects = {
        str(value).casefold()
        for value in (roles.get("positive_functional_subjects") or [])
        if value
    }
    labels.update({"detection", "extraction"}.intersection(positive_subjects))
    groups = [
        (label, aliases)
        for label, aliases in query_term_groups(terms)
        if label in labels
    ]
    correction_actions = {"correct", "fix", "repair", "revise"}
    page_subjects = {"page", "label", "token", "number"}
    sequence_context = {"previous", "preceding", "prior", "sequence"}
    preceding_context_negated = bool(
        raw_query
        and re.search(
            r"\b(?:without|excluding|exclude|not|never)\b[^.!?]{0,48}"
            r"\b(?:previous|preceding|prior|sequence)\b",
            raw_query,
            re.IGNORECASE,
        )
    )
    if (
        labels.intersection(correction_actions)
        and positive_subjects.intersection(page_subjects)
        and normalized_terms.intersection(sequence_context)
        and not preceding_context_negated
    ):
        groups.append((
            "contextual page correction",
            {
                "normalize", "infer", "repair", "fix", "correct", "revise",
                "sanitize", "clean", "standardize", "canonicalize", "derive",
                "reconstruct", "transform",
            },
        ))
    page_mapping_context = bool(
        raw_query
        and re.search(r"\bmap(?:s|ped|ping)?\b", raw_query, re.IGNORECASE)
        and re.search(r"\bprinted\b", raw_query, re.IGNORECASE)
        and re.search(r"\bphysical\b", raw_query, re.IGNORECASE)
        and re.search(r"\bpages?\b", raw_query, re.IGNORECASE)
    )
    if page_mapping_context:
        groups.append((
            "printed-to-physical page mapping",
            {"map", "copy", "assign", "apply"},
        ))
        if re.search(
            r"\breturn(?:s|ed|ing)?\b[^.!?]{0,48}\bselected\s+mappings?\b",
            raw_query,
            re.IGNORECASE,
        ):
            groups.append((
                "return selected page mappings",
                {"get", "return", "select"},
            ))
    return groups


def callable_evidence_terms(candidate: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    """Return callable and class/callable terms, excluding file-path evidence.

    Query-term discovery may combine file, class and function matches. Action
    support must come from the callable identity; subject support may also use
    its containing class. This keeps a filename such as ``deskewing_extraction``
    from making an unrelated ``enhanced_toc_detection`` method appear to match
    both actions.
    """
    from pecs_query.query_parser import QueryParser

    target = candidate if isinstance(candidate, dict) else {}
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    context = evidence.get("matched_context")
    context = context if isinstance(context, dict) else {}
    provenance = evidence.get("source_provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    objects = provenance.get("source_objects")
    objects = objects if isinstance(objects, dict) else {}
    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
    source_object = objects.get(node_id)
    source_object = source_object if isinstance(source_object, dict) else {}

    function_values = [
        target.get("matched_function_terms"),
        evidence.get("matched_function_terms"),
        context.get("function"),
    ]
    class_values = [
        target.get("matched_class_terms"),
        evidence.get("matched_class_terms"),
        context.get("class"),
    ]
    function_names = [
        target.get("probable_method"), target.get("method_name"),
        source_object.get("method_name"),
    ]
    if not any(value for value in function_names):
        function_names.extend((target.get("resolved_symbol"), target.get("symbol_name")))
    class_names = [
        target.get("probable_class"), target.get("class_name"),
        source_object.get("class_name"),
    ]

    def normalized(values: Iterable[Any]) -> Set[str]:
        terms: Set[str] = set()
        for value in values:
            if isinstance(value, (list, tuple, set)):
                terms.update(normalized(value))
            elif isinstance(value, str) and value.strip():
                for word in words(value):
                    terms.add(word)
                    terms.update(
                        str(term).casefold() for term in QueryParser.parse(word).terms
                    )
                terms.update(str(term).casefold() for term in QueryParser.parse(value).terms)
        return terms

    function_terms = normalized([*function_values, *function_names])
    class_terms = normalized([*class_values, *class_names])
    return function_terms, function_terms | class_terms


def source_symbols(source: str) -> List[Dict[str, Any]]:
    """Enumerate scoped definitions without pairing unrelated AST nodes."""
    return source_symbols_from_ast(ast.parse(source))


def source_symbols_from_ast(tree: ast.Module) -> List[Dict[str, Any]]:
    """Enumerate scoped definitions from an already parsed module tree."""
    result = []
    def visit(body, prefix='', owner=''):
        for node in body:
            if isinstance(node, ast.ClassDef):
                qualified = prefix + node.name
                result.append({'name': qualified, 'class': qualified, 'method': '',
                               'kind': 'class', 'line': node.lineno, 'end_line': node.end_lineno,
                               '_decorated': bool(node.decorator_list)})
                visit(node.body, qualified + '.', qualified)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = prefix + node.name
                result.append({'name': qualified, 'class': owner, 'method': node.name,
                               'kind': 'method' if owner else 'function',
                               'line': node.lineno, 'end_line': node.end_lineno,
                               '_decorated': bool(node.decorator_list)})
                # Nested definitions retain lexical scope, never the enclosing class.
                visit(node.body, qualified + '.', '')
            else:
                visit(list(ast.iter_child_nodes(node)), prefix, owner)
    visit(tree.body)
    conditional_types = tuple(
        node_type for node_type in (
            ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith,
            getattr(ast, 'Match', None),
        ) if node_type is not None
    )
    conditional_ranges = [
        (node.lineno, getattr(node, 'end_lineno', node.lineno))
        for node in ast.walk(tree)
        if isinstance(node, conditional_types)
    ]
    alias_registration_methods = {"register", "add", "append", "connect", "bind", "subscribe", "on", "setdefault"}
    registration_names = {
        child.id
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call))
        if isinstance(call.func, ast.Attribute) and call.func.attr in alias_registration_methods
        for argument in call.args
        for child in ast.walk(argument)
        if isinstance(child, ast.Name)
    }
    alias_assignments = []
    for assignment in ast.walk(tree):
        if isinstance(assignment, (ast.Assign, ast.AnnAssign)):
            value = assignment.value
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            loaded = {
                node.id for node in ast.walk(value)
                if value is not None and isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
            } if value is not None else set()
            aliases = {node.id for target in targets for node in ast.walk(target) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
            alias_assignments.append((assignment.lineno, loaded, aliases))
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for symbol in result:
        grouped.setdefault(str(symbol['name']), []).append(symbol)
    for name, definitions in grouped.items():
        decorated = any(bool(item.pop('_decorated', False)) for item in definitions)
        conditional = any(
            start <= int(item['line']) <= end
            for item in definitions for start, end in conditional_ranges
        )
        if len(definitions) == 1:
            definitions[0]['source_binding'] = {
                'state': 'uncertain' if decorated or conditional else 'single_definition',
                'scope_key': name.rpartition('.')[0],
                'shadowed_by': None,
                'prior_binding_reference_state': 'unknown' if decorated or conditional else 'not_applicable',
            }
            continue
        uncertain = decorated or conditional or name.rsplit('.', 1)[-1] in registration_names
        ordered = sorted(definitions, key=lambda item: int(item['line']))
        for index, symbol in enumerate(ordered):
            effective = index == len(ordered) - 1
            symbol['source_binding'] = {
                'state': 'uncertain' if uncertain else ('effective' if effective else 'shadowed'),
                'scope_key': name.rpartition('.')[0],
                'shadowed_by': None if effective or uncertain else {
                    'name': name, 'line': int(ordered[-1]['line']),
                    'end_line': int(ordered[-1]['end_line']),
                },
                'prior_binding_reference_state': (
                    'established_alias_before_rebinding'
                    if not effective and any(
                        int(symbol['end_line']) < line < int(ordered[index + 1]['line'])
                        and name.rsplit('.', 1)[-1] in loaded
                        for line, loaded, _aliases in alias_assignments
                    ) else ('unknown' if not effective else 'not_applicable')
                ),
                'basis': ('duplicate_definitions_with_control_flow_decorators_or_registration'
                          if uncertain else 'sequential_same_scope_definition_order'),
            }
    return result


def source_snapshot(root: Path, relative: str) -> Dict[str, Any]:
    root = root.resolve()
    path = (root / relative).resolve()
    try:
        path.relative_to(root)
        data = path.read_bytes()
        return {'file': path.relative_to(root).as_posix(),
                'source_sha256': hashlib.sha256(data).hexdigest(),
                'symbols': source_symbols(data.decode('utf-8-sig'))}
    except (OSError, ValueError, SyntaxError, UnicodeError) as exc:
        return {'file': relative, 'error': type(exc).__name__}


def contained_relative_path(
    root: Path, value: Any, *, root_is_resolved: bool = False
) -> str:
    """Return a workspace-relative POSIX path, or "" when it escapes the workspace.

    Artifact-supplied file paths are untrusted input. Absolute paths, parent
    traversal and symlinks that resolve outside ``root`` are rejected so a
    workspace can never expose files belonging to another workspace.
    """
    # Large candidate manifests validate many paths against one canonical
    # workspace root. Callers that already resolved that root may skip
    # repeating its filesystem walk; candidate paths are still fully resolved
    # below so symlink escapes remain rejected.
    root = root if root_is_resolved else root.resolve()
    raw = str(value or '').strip().replace('\\', '/')
    if not raw:
        return ''
    candidate = Path(raw)
    try:
        resolved = (candidate if candidate.is_absolute() else root / raw).resolve()
        return resolved.relative_to(root).as_posix()
    except (OSError, RuntimeError, ValueError):
        return ''


def is_topology_query(query: str) -> bool:
    return bool(re.search(r'\b(trace|topology|execution path|call chain|wiring|wired)\b', query, re.I))


def explicit_files(query: str) -> List[str]:
    return re.findall(r'[\w./\\-]+\.py\b', query)


def query_requirements(query: str, locality: Dict[str, Any]) -> Dict[str, List[str]]:
    """Resolve explicit references and discovery terms against indexed files.

    A requirement is a set of alternative files, not a presumed correct answer.
    Resolution is discovery evidence; authority is classified separately.
    """
    entries = {}
    identifier_vocabularies = {}
    for key, value in locality.items():
        if not isinstance(value, dict) or not value.get('file'):
            continue
        file = value['file']
        entry = entries.setdefault(file, set())
        entry.update(words(Path(file).stem))
        entry.update(words(value.get('class', '')))
        entry.update(words(value.get('method', '')))
        vocabularies = identifier_vocabularies.setdefault(file, [])
        vocabularies.extend(words(name) for name in
                            (Path(file).stem, value.get('class', ''), value.get('method', '')) if name)
        for symbol in value.get('symbols', []) or []:
            if isinstance(symbol, dict):
                entry.update(words(symbol.get('name', '')))
                vocabularies.append(words(symbol.get('name', '').split('.')[-1]))
    requested = explicit_files(query)
    requirements = {
        item: sorted(
            file for file in entries
            if locality_identity(file) == locality_identity(item)
            or ('/' not in item and Path(file).name.lower() == item.lower())
        )
        for item in requested
    }
    from pecs_query.query_parser import QueryParser
    discovery_query = query
    for item in requested:
        discovery_query = re.sub(re.escape(item), " ", discovery_query, flags=re.I)
    explicit_matches = _explicit_symbol_files(query, locality)
    for token, files in explicit_matches.items():
        terms = QueryParser.parse(token).terms
        requirement = next(
            (term for term in terms if identity(term) == identity(token)),
            token,
        )
        requirements[requirement] = files
    parsed_query = QueryParser.parse(discovery_query)
    terms = QueryParser.search_terms(discovery_query)
    # Keep explicit acronym compounds (for example, OpenCV) as one concept in
    # file requirements too. The ordinary source index still retains parser
    # fragments for natural-language symbol matching.
    for concept in parsed_query.acronym_compounds:
        matches = []
        for file, value in locality.items():
            if not isinstance(value, dict) or not value.get("file"):
                continue
            names = [value.get("class", ""), value.get("method", "")]
            names.extend(
                symbol.get("name", "")
                for symbol in value.get("symbols", []) or []
                if isinstance(symbol, dict)
            )
            if any(identity(concept) in identity(str(name or "")) for name in names):
                matches.append(str(value["file"]))
        if matches:
            requirements[concept] = sorted(set(matches))
    covered = set()
    raw = re.findall(r'[a-z][a-z0-9_]*', discovery_query.lower())
    occupied = set()
    operation_words = {'pages', 'text', 'selection', 'editing', 'recognition', 'navigation'}
    # Resolve the most specific phrase first. Overlapping pairs must not turn
    # "workspace graph builder" into two broader, incompatible obligations.
    for width in range(min(6, len(raw)), 1, -1):
        for start in range(len(raw) - width + 1):
            positions = set(range(start, start + width))
            phrase = raw[start:start + width]
            if occupied.intersection(positions) or phrase[-1] in operation_words:
                continue
            if not all(word in terms for word in phrase) or len(set(phrase)) < 2:
                continue
            matches = sorted(file for file, vocabularies in identifier_vocabularies.items()
                             if any(set(phrase) <= vocab for vocab in vocabularies))
            if matches:
                requirements[' '.join(phrase)] = matches
                covered.update(phrase)
                occupied.update(positions)
    generic = {'trace', 'runtime', 'current', 'live', 'module', 'modules', 'file', 'files',
               'class', 'function', 'method', 'manager', 'service', 'provider', 'builder',
               'factory', 'editing', 'selection', 'navigation', 'recognition', 'applying',
               'recognized', 'linked', 'text', 'pages', 'list', 'structure', 'work'}
    for term in terms:
        if (term in covered or term in generic
                or identity(term) in {identity(name) for name in explicit_matches}):
            continue
        matches = sorted(f for f, vocab in entries.items()
                         if term in vocab or identity(term) == identity(Path(f).stem))
        # CamelCase class identities can be represented as several words.
        matches += [v['file'] for v in locality.values() if isinstance(v, dict)
                    and v.get('file') and identity(term) in {identity(v.get('class', '')), identity(v.get('method', ''))}]
        if matches:
            requirements[term] = sorted(set(matches))
    return requirements


def _explicit_symbol_files(
    query: str,
    locality: Dict[str, Any],
) -> Dict[str, List[str]]:
    """Resolve only code-shaped query tokens that exactly name indexed objects."""
    resolved: Dict[str, List[str]] = {}
    for requested in explicit_symbols(query):
        wanted = identity(requested)
        if not wanted:
            continue
        files = set()
        for object_id, value in locality.items():
            if not isinstance(value, dict) or not value.get('file'):
                continue
            names = [str(object_id).removeprefix('PECS_ID:')]
            class_name = str(value.get('class', '') or '')
            method_name = str(value.get('method', '') or '')
            names.extend((class_name, method_name))
            if class_name and method_name:
                names.append(class_name + '.' + method_name)
            names.extend(
                str(symbol.get('name', ''))
                for symbol in value.get('symbols', []) or []
                if isinstance(symbol, dict)
            )
            if any(identity(name) == wanted for name in names if name):
                files.add(str(value['file']))
        if files:
            resolved[requested] = sorted(files)
    return resolved


# Source-proven structural relations that can connect concrete code identities.
STRUCTURAL_RELATION_TYPES = frozenset({"ownership", "method_call", "callback_execution"})


def _file_identities(locality: Dict[str, Any], include_methods: bool) -> Dict[str, set]:
    identities: Dict[str, set] = {}
    for value in locality.values():
        if not isinstance(value, dict) or not value.get("file"):
            continue
        bucket = identities.setdefault(str(value["file"]), set())
        names = [value.get("class")]
        if include_methods:
            names.append(value.get("method"))
        names.extend(symbol.get("name") for symbol in (value.get("symbols", []) or [])
                     if isinstance(symbol, dict) and symbol.get("name"))
        for name in names:
            if name:
                bucket.add(identity(str(name)))
                bucket.add(identity(str(name).split(".")[-1]))
        bucket.discard("")
    return identities


def _class_identities(locality: Dict[str, Any]) -> Dict[str, set]:
    """Map source file -> identities of its CLASS-level definitions only.

    Member names are excluded on purpose: a name such as ``__init__`` or
    ``to_dict`` is defined in nearly every file, so co-occurrence of such a name
    must not be read as an ownership conflict.  Class scope (or the owning
    module when the file declares no class) is the coarsest CODE LOCALITY that
    can own a responsibility.
    """
    identities: Dict[str, set] = {}
    for value in locality.values():
        if not isinstance(value, dict) or not value.get("file"):
            continue
        bucket = identities.setdefault(str(value["file"]), set())
        names = [value.get("class")]
        names.extend(symbol.get("name") for symbol in (value.get("symbols", []) or [])
                     if isinstance(symbol, dict) and symbol.get("kind") == "class")
        if not any(names):
            names = [Path(str(value["file"])).stem]
        for name in names:
            if name:
                bucket.add(identity(str(name)))
                bucket.add(identity(str(name).split(".")[-1]))
        bucket.discard("")
    return identities


def indexed_file_identities(locality: Dict[str, Any]) -> Dict[str, set]:
    """Map source file -> identities of its indexed class/method/symbol names.

    A method name is a concrete code identity ("strong exact indexed identifier
    resolution").  Duplicate ownership uses :func:`distinctive_file_identities`
    instead, because generic method names recur across unrelated files.
    """
    return _file_identities(locality, include_methods=True)


def distinctive_file_identities(locality: Dict[str, Any]) -> Dict[str, set]:
    """Class-scope identities only — used for competing-owner detection."""
    return _class_identities(locality)


def query_requirement_authority(
    query: str,
    locality: Dict[str, Any],
    structural_adjacency: Any = None,
    structural_evidence: Any = None,
) -> Dict[str, Dict[str, Any]]:
    """Classify only resolved explicit code references as identity authority.

    Indexed phrases and identifiers remain discovery evidence. Structural
    relations are recorded separately and never promote discovery to identity.
    """
    requirements = query_requirements(query, locality)
    explicit_file_ids = {locality_identity(item) for item in explicit_files(query)}
    explicit_symbol_matches = _explicit_symbol_files(query, locality)
    explicit_symbols_by_id = {
        identity(token): set(files)
        for token, files in explicit_symbol_matches.items()
    }
    file_identities = indexed_file_identities(locality)
    code_identities = set().union(*file_identities.values()) if file_identities else set()

    authority: Dict[str, Dict[str, Any]] = {}
    identity_files: set = set()
    for name, raw_alternatives in requirements.items():
        alternatives = sorted(raw_alternatives)
        if alternatives and locality_identity(name) in explicit_file_ids:
            kind, reason = "identity", "explicit_file"
        elif (alternatives and identity(name) in explicit_symbols_by_id
              and set(alternatives) == explicit_symbols_by_id[identity(name)]):
            kind, reason = "identity", "explicit_symbol"
        elif " " in name:
            kind, reason = "supporting", "indexed_phrase"
        elif identity(name) in code_identities:
            kind, reason = "supporting", "indexed_identifier"
        else:
            kind, reason = "supporting", "lexical_word_overlap"

        authority[name] = {
            "kind": kind,
            "alternatives": alternatives,
            "reason": reason,
            "resolution_mechanism": reason,
            "explicit_identity": kind == "identity",
            "coverage_type": "explicit_identity" if kind == "identity" else "discovery",
            "structural_support": [],
        }
        if kind == "identity":
            identity_files.update(alternatives)

    adjacency = {frozenset(pair) for pair in (structural_adjacency or [])}
    edges_by_pair: Dict[frozenset, List[Dict[str, Any]]] = {}
    for edge in structural_evidence or []:
        if not isinstance(edge, dict):
            continue
        left = str(edge.get("source_file", "") or "")
        right = str(edge.get("target_file", "") or "")
        if left and right and left != right:
            edges_by_pair.setdefault(frozenset((left, right)), []).append(dict(edge))

    for info in authority.values():
        if info["kind"] != "supporting":
            continue
        support = []
        for alternative in info["alternatives"]:
            for anchor in sorted(identity_files):
                pair = frozenset((alternative, anchor))
                if alternative != anchor and pair in adjacency:
                    support.append({
                        "alternative_file": alternative,
                        "identity_file": anchor,
                        "edges": sorted(
                            edges_by_pair.get(pair, []),
                            key=lambda edge: str(edge.get("edge_id", "")),
                        ),
                    })
        info["structural_support"] = support

    return authority


def explicit_symbols(query: str) -> List[str]:
    """Identifiers explicitly written as code, not sentence-initial capitals."""
    tokens = re.findall(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*', query)
    result = [t for t in tokens if not t.endswith('.py') and (
        '_' in t or re.search(r'[a-z][A-Z]', t) or '.' in t)]
    # A one-word class name cannot be distinguished from an English noun by
    # capitalization alone. A nearby class/type qualifier makes that intent
    # explicit without promoting ordinary prose such as "annotation".
    class_names = re.findall(
        r'\b(?:class|type)\s+[`\"\']?([A-Za-z_][A-Za-z0-9_]*)',
        query,
        flags=re.IGNORECASE,
    )
    class_names.extend(re.findall(
        r'[`\"\']?([A-Za-z_][A-Za-z0-9_]*)[`\"\']?\s+\b(?:class|type)\b',
        query,
        flags=re.IGNORECASE,
    ))
    for name in class_names:
        if name not in result:
            result.append(name)
    return result


def explicit_class_symbols(query: str) -> List[str]:
    """Return class/type names explicitly identified as such in natural language."""
    names = re.findall(
        r'\b(?:class|type)\s+[`\"\']?([A-Za-z_][A-Za-z0-9_]*)',
        query,
        flags=re.IGNORECASE,
    )
    names.extend(re.findall(
        r'[`\"\']?([A-Za-z_][A-Za-z0-9_]*)[`\"\']?\s+\b(?:class|type)\b',
        query,
        flags=re.IGNORECASE,
    ))
    return list(dict.fromkeys(names))
