from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from pecs_query.evidence_contract import (
    contained_relative_path,
    explicit_symbols,
    identity,
    query_term_groups,
    source_snapshot,
    source_symbols,
    words,
)


SOURCE_SYMBOL_INDEX_SCHEMA = "pecs.source_symbol_index.v1"
SOURCE_SYMBOL_INDEX_FILENAME = "source_symbol_index.json"
MAX_SOURCE_CANDIDATES = 12


def _symbol_aliases(symbol: Dict[str, Any]) -> List[str]:
    name = str(symbol.get("name") or "").strip()
    if not name:
        return []
    aliases = {name.casefold(), name.split(".")[-1].casefold()}
    return sorted(alias for alias in aliases if alias)


def _module_qualified_symbol_file(token: str) -> Optional[Set[str]]:
    """Return exact workspace-relative module paths for a module-qualified symbol.

    Only conventional lowercase module/package prefixes are treated as module
    names. Class-qualified symbols continue to use the exact indexed alias.
    """
    parts = str(token or "").split(".")
    if len(parts) < 2 or any(not part for part in parts):
        return None
    module_parts = parts[:-1]
    if any(part != part.casefold() for part in module_parts):
        return None
    module_path = "/".join(module_parts)
    return {f"{module_path}.py", f"{module_path}/__init__.py"}


def _is_test_evidence_path(relative: str) -> bool:
    parts = [part.casefold() for part in relative.replace("\\", "/").split("/") if part]
    file_name = parts[-1] if parts else ""
    return (
        any(part in {"test", "tests", "testing"} or part.startswith("test_")
            for part in parts[:-1])
        or file_name.startswith("test_")
        or file_name.endswith(("_test.py", "_tests.py"))
    )


def _path_compound_terms(relative: str) -> Set[str]:
    """Return adjacent underscore compounds from path components only.

    File/module naming can use ``auto_toc`` for the natural-language phrase
    "Auto-TOC". Keep that secondary path evidence out of the shared identifier
    tokenizer so CamelCase callable names retain their established exact terms.
    """
    terms: Set[str] = set()
    for component in Path(relative).parts:
        stem = Path(component).stem
        parts = [part.casefold() for part in stem.split("_") if part]
        terms.update(f"{left}_{right}" for left, right in zip(parts, parts[1:]))
    return terms


def _candidate_id(relative: str, symbol: Dict[str, Any]) -> str:
    identity = "\0".join(
        (
            relative,
            str(symbol.get("kind") or ""),
            str(symbol.get("name") or ""),
            str(symbol.get("line") or ""),
        )
    )
    return "PECS_SOURCE_ID:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def _historical_locality_hint(
    relative: str,
    indexed_file: Dict[str, Any],
    current_hash: str,
    current_symbols: List[Dict[str, Any]],
    current_symbol: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Bind a previous indexed range to a unique, live same-file AST identity.

    The old range is navigation context only. The caller's current AST snapshot
    remains authoritative for candidate identity, range and source hash.
    """
    previous_hash = str(indexed_file.get("source_sha256") or "").lower()
    if not previous_hash or previous_hash == str(current_hash or "").lower():
        return None
    name = str(current_symbol.get("name") or "")
    kind = str(current_symbol.get("kind") or "")
    if not name or not kind:
        return None

    previous_symbols = indexed_file.get("symbols")
    if not isinstance(previous_symbols, list):
        return None
    previous_matches = [
        item for item in previous_symbols
        if isinstance(item, dict)
        and str(item.get("name") or "") == name
        and str(item.get("kind") or "") == kind
    ]
    current_matches = [
        item for item in current_symbols
        if isinstance(item, dict)
        and str(item.get("name") or "") == name
        and str(item.get("kind") or "") == kind
    ]
    if len(previous_matches) != 1 or len(current_matches) != 1:
        return None

    previous = previous_matches[0]
    start = previous.get("line")
    end = previous.get("end_line")
    if (
        not isinstance(start, int) or isinstance(start, bool) or start < 1
        or not isinstance(end, int) or isinstance(end, bool) or end < start
    ):
        return None
    return {
        "artifact": ".pecs/source_symbol_index.json",
        "file": relative,
        "qualified_symbol": name,
        "kind": kind,
        "historical_range": {"start": start, "end": end},
        "historical_source_sha256": previous_hash,
        "current_source_sha256": str(current_hash).lower(),
        "identity_basis": "unique_same_path_kind_and_qualified_symbol",
        "use": "search_hint_only",
        "current_source_reverified": True,
    }


class SourceSymbolIndex:
    """Incremental, workspace-scoped index of current Python source identities."""

    def __init__(
        self,
        workspace_root: Path,
        files: Optional[Dict[str, Dict[str, Any]]] = None,
        symbol_lookup: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.files = dict(files or {})
        self.symbol_lookup = {
            str(name): list(records)
            for name, records in (symbol_lookup or {}).items()
            if isinstance(records, list)
        }

    @classmethod
    def from_payload(
        cls, workspace_root: Path, payload: Any
    ) -> "SourceSymbolIndex":
        root = workspace_root.resolve()
        if not isinstance(payload, dict):
            raise ValueError("source symbol index must be an object")
        if payload.get("schema") != SOURCE_SYMBOL_INDEX_SCHEMA:
            raise ValueError("unsupported source symbol index schema")
        try:
            indexed_root = Path(str(payload.get("workspace_root") or "")).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("source symbol index has an invalid workspace root") from exc
        if indexed_root != root:
            raise ValueError("source symbol index workspace root mismatch")
        files = payload.get("files")
        symbols = payload.get("symbol_lookup")
        if not isinstance(files, dict) or not isinstance(symbols, dict):
            raise ValueError("source symbol index payload is incomplete")

        validated_files: Dict[str, Dict[str, Any]] = {}
        for relative, record in files.items():
            path = contained_relative_path(root, relative)
            if not path or path != str(relative).replace("\\", "/"):
                raise ValueError("source symbol index contains an invalid path")
            if not isinstance(record, dict) or not isinstance(record.get("symbols"), list):
                raise ValueError("source symbol index contains an invalid file record")
            validated_files[path] = dict(record)

        validated_lookup: Dict[str, List[Dict[str, Any]]] = {}
        for alias, records in symbols.items():
            if not isinstance(alias, str) or not isinstance(records, list):
                raise ValueError("source symbol index contains an invalid lookup bucket")
            bucket: List[Dict[str, Any]] = []
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError("source symbol index contains an invalid lookup record")
                item_file = item.get("file")
                # Canonical file paths were already containment-checked above.
                relative = (
                    item_file
                    if isinstance(item_file, str) and item_file in validated_files
                    else contained_relative_path(root, item_file)
                )
                if not relative or relative not in validated_files:
                    raise ValueError("source symbol index lookup escapes its workspace")
                bucket.append(dict(item, file=relative))
            validated_lookup[alias] = bucket
        return cls(root, validated_files, validated_lookup)

    @classmethod
    def empty(cls, workspace_root: Path) -> "SourceSymbolIndex":
        return cls(workspace_root)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": SOURCE_SYMBOL_INDEX_SCHEMA,
            "workspace_root": str(self.workspace_root),
            "files": {
                relative: self.files[relative]
                for relative in sorted(self.files)
            },
            "symbol_lookup": {
                alias: sorted(
                    self.symbol_lookup[alias],
                    key=lambda item: (
                        str(item.get("file", "")),
                        str(item.get("name", "")),
                        int(item.get("line", 0) or 0),
                    ),
                )
                for alias in sorted(self.symbol_lookup)
            },
        }

    def rebuild(self, files: Iterable[Path]) -> List[Dict[str, str]]:
        self.files.clear()
        self.symbol_lookup.clear()
        results = []
        for path in sorted(files):
            result = self.update_file(path)
            if result is not None:
                results.append(result)
        return results

    def update_files(self, paths: Iterable[Path]) -> List[Dict[str, str]]:
        results = []
        for path in sorted(set(paths)):
            result = self.update_file(path)
            if result is not None:
                results.append(result)
        return results

    def remove_prefix(self, relative_prefix: str) -> int:
        prefix = str(relative_prefix or "").replace("\\", "/").strip("/")
        if not prefix:
            return 0
        matching = [
            relative for relative in self.files
            if relative == prefix or relative.startswith(prefix + "/")
        ]
        for relative in matching:
            self._remove_file(relative)
        return len(matching)

    def update_file(self, path: Path) -> Optional[Dict[str, str]]:
        relative = contained_relative_path(self.workspace_root, path)
        if not relative:
            return {"path": str(path), "state": "outside_workspace"}
        absolute = self.workspace_root / relative
        removed = self._remove_file(relative)
        if not absolute.is_file() or absolute.suffix.lower() not in {".py", ".pyw"}:
            return {"path": relative, "state": "removed"} if removed else None

        snapshot = source_snapshot(self.workspace_root, relative)
        if snapshot.get("error"):
            return {
                "path": relative,
                "state": "unavailable",
                "reason": str(snapshot["error"]),
            }

        symbols = snapshot.get("symbols")
        if not isinstance(symbols, list):
            return {
                "path": relative,
                "state": "unavailable",
                "reason": "source snapshot did not return symbol records",
            }
        source_hash = str(snapshot.get("source_sha256") or "")
        self.files[relative] = {
            "source_sha256": source_hash,
            "symbols": symbols,
        }
        for symbol in symbols:
            if not isinstance(symbol, dict):
                continue
            lookup_record = {
                "file": relative,
                "name": str(symbol.get("name") or ""),
                "kind": str(symbol.get("kind") or ""),
                "line": int(symbol.get("line", 0) or 0),
                "end_line": int(symbol.get("end_line", 0) or 0),
            }
            for alias in _symbol_aliases(symbol):
                bucket = self.symbol_lookup.setdefault(alias, [])
                if lookup_record not in bucket:
                    bucket.append(lookup_record)
        return {"path": relative, "state": "indexed"}

    def _remove_file(self, relative: str) -> bool:
        previous = self.files.pop(relative, None)
        if not previous:
            return False
        aliases = {
            alias
            for symbol in previous.get("symbols", [])
            if isinstance(symbol, dict)
            for alias in _symbol_aliases(symbol)
        }
        for alias in aliases:
            bucket = self.symbol_lookup.get(alias)
            if bucket is None:
                continue
            self.symbol_lookup[alias] = [
                item for item in self.symbol_lookup[alias]
                if item.get("file") != relative
            ]
            if not self.symbol_lookup[alias]:
                del self.symbol_lookup[alias]
        return True

    def resolve_explicit_symbols(
        self,
        query: str,
        max_candidates: Optional[int] = MAX_SOURCE_CANDIDATES,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        requested = explicit_symbols(query)
        if not requested:
            return [], {
                "state": "no_explicit_symbol",
                "requested_symbol_count": 0,
                "matched_symbol_count": 0,
                "omitted_candidate_count": 0,
            }

        refs: List[Tuple[str, Dict[str, Any], str]] = []
        seen_refs = set()
        for token in requested:
            direct = self.symbol_lookup.get(token.casefold(), [])
            qualified_files = _module_qualified_symbol_file(token) if not direct else None
            lookup_alias = token.casefold()
            matches = direct
            if qualified_files:
                bare_name = token.rsplit(".", 1)[-1].casefold()
                matches = [
                    item for item in self.symbol_lookup.get(bare_name, [])
                    if str(item.get("file") or "").replace("\\", "/") in qualified_files
                ]
                lookup_alias = bare_name
            for item in matches:
                key = (
                    str(item.get("file") or ""),
                    str(item.get("name") or ""),
                    str(item.get("kind") or ""),
                    int(item.get("line", 0) or 0),
                )
                if key not in seen_refs:
                    seen_refs.add(key)
                    refs.append((token, item, lookup_alias))
        refs.sort(
            key=lambda item: (
                str(item[1].get("file", "")),
                str(item[1].get("name", "")),
                int(item[1].get("line", 0) or 0),
                item[0].casefold(),
            )
        )
        total_matches = len(refs)
        selected_refs = (
            refs if max_candidates is None else refs[:max(0, max_candidates)]
        )

        snapshots: Dict[str, Dict[str, Any]] = {}
        candidates: List[Dict[str, Any]] = []
        seen_candidates = set()
        stale_index_count = 0
        for token, indexed, lookup_alias in selected_refs:
            relative = contained_relative_path(
                self.workspace_root, indexed.get("file")
            )
            if not relative:
                continue
            if relative not in snapshots:
                snapshots[relative] = source_snapshot(self.workspace_root, relative)
            snapshot = snapshots[relative]
            if snapshot.get("error"):
                continue
            current_hash = str(snapshot.get("source_sha256") or "")
            indexed_hash = str(
                self.files.get(relative, {}).get("source_sha256") or ""
            )
            if indexed_hash != current_hash:
                stale_index_count += 1

            snapshot_symbols = snapshot.get("symbols", []) or []
            for symbol in snapshot_symbols:
                if not isinstance(symbol, dict) or lookup_alias not in _symbol_aliases(symbol):
                    continue
                candidate_id = _candidate_id(relative, symbol)
                if candidate_id in seen_candidates:
                    continue
                seen_candidates.add(candidate_id)
                line_range = {
                    "start": int(symbol.get("line", 0) or 0),
                    "end": int(symbol.get("end_line", 0) or 0),
                }
                if line_range["start"] < 1 or line_range["end"] < line_range["start"]:
                    continue
                historical_hint = _historical_locality_hint(
                    relative,
                    self.files.get(relative, {}),
                    current_hash,
                    snapshot_symbols,
                    symbol,
                )
                source_pointer = {
                    "schema": "pecs.source_pointer.v1",
                    "workspace_root": str(self.workspace_root),
                    "file": relative,
                    "line_range": line_range,
                    "node_id": candidate_id,
                    "source_sha256": current_hash,
                }
                candidates.append(
                    {
                        "candidate_id": candidate_id,
                        "node_id": candidate_id,
                        "candidate_kind": "current_source",
                        "authority_type": "source_current",
                        "advisory": False,
                        "file": relative,
                        "probable_file": relative,
                        "probable_class": str(symbol.get("class") or ""),
                        "probable_method": (
                            str(symbol.get("method") or "")
                            if symbol.get("kind") in {"method", "function"}
                            else ""
                        ),
                        "node_type": str(symbol.get("kind") or "unknown"),
                        "symbol_name": str(symbol.get("name") or ""),
                        "source_binding": dict(symbol.get("source_binding") or {}),
                        "exact_symbol_matches": [token],
                        "line_range": line_range,
                        "source_sha256": current_hash,
                        "projection_source_sha256": current_hash,
                        "source_index_sha256": indexed_hash,
                        "source_index_currentness": (
                            "index_matches_current_source"
                            if indexed_hash == current_hash
                            else "source_reverified_after_index_change"
                        ),
                        **({"historical_locality_hint": historical_hint}
                           if historical_hint else {}),
                        "runtime_status": "not_established",
                        "runtime_evidence": {
                            "state": "not_established",
                            "reason": "No candidate-bound runtime observation is available.",
                        },
                        "evidence_state": {
                            "code": "current_source_verified",
                            "physical_identity": "exact_symbol",
                            "static_topology": "unknown",
                            "runtime": "not_established",
                            "history": "unknown",
                        },
                        "evidence_summary": (
                            f"Exact source symbol {symbol.get('name')} is present "
                            "in the current file; runtime participation is not established."
                        ),
                        "source_pointer": source_pointer,
                    }
                )
        candidates.sort(
            key=lambda item: (
                item["file"],
                item["symbol_name"],
                item["line_range"]["start"],
            )
        )
        return candidates, {
            "state": "matched" if candidates else "no_current_exact_match",
            "requested_symbol_count": len(requested),
            "matched_symbol_count": len(candidates),
            "stale_index_file_count": stale_index_count,
            "omitted_candidate_count": max(0, total_matches - len(selected_refs)),
        }

    def discover_query_terms(
        self,
        query_terms: Iterable[str],
        max_candidates: Optional[int] = MAX_SOURCE_CANDIDATES,
        priority_candidate_ids: Optional[Iterable[str]] = None,
        explicit_class_names: Optional[Iterable[str]] = None,
        explicit_symbol_names: Optional[Iterable[str]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Find current AST localities by identifier/path term overlap, without scoring authority."""
        priority_ids: Set[str] = {
            str(candidate_id)
            for candidate_id in (priority_candidate_ids or [])
            if candidate_id
        }
        query_values = [str(value) for value in query_terms]
        term_groups = query_term_groups(query_values)
        # Parser-added CamelCase fragments are useful for ordinary compound
        # identifiers, but some names are indivisible concepts (for example,
        # the OpenCV library). Keep such a query concept whole during discovery
        # so "OpenCV" cannot admit unrelated "open" or "cv" symbols. Candidate
        # identifiers are still tokenized for natural-language queries.
        whole_concepts = {
            label for label, aliases in term_groups
            if len(aliases) > 1
            and any(
                alias != label and 2 <= len(alias) <= 3
                and any(len(other) >= 4 for other in aliases if other != label)
                for alias in aliases
            )
        }
        terms = {
            label if label in whole_concepts else alias
            for label, aliases in term_groups
            for alias in aliases
            if len(alias) > 1
        }
        terms = {term for term in terms if len(term) > 1}
        if not terms:
            return [], {
                "state": "no_query_terms",
                "scanned_file_count": len(self.files),
                "matched_candidate_count": 0,
                "omitted_candidate_count": 0,
                "stale_file_count": 0,
            }

        candidates: List[Dict[str, Any]] = []
        # Natural-language concepts can normalize to the same spelling as a
        # private or underscored identifier (for example, "PDF" and "_pdf").
        # Only code-shaped identifiers explicitly present in the query count
        # as exact identity evidence.
        explicit_symbol_identities = {
            identity(value) for value in (explicit_symbol_names or []) if value
        }
        # Parser-preserved compound identifiers (CamelCase or acronym terms)
        # remain exact evidence even for callers that only have parsed terms.
        explicit_symbol_identities.update(
            identity(label) for label, aliases in term_groups
            if label and len(aliases) > 1
        )
        explicit_class_identities = {
            identity(value) for value in (explicit_class_names or []) if value
        }

        word_cache: Dict[str, Set[str]] = {}

        def cached_words(value: str) -> Set[str]:
            """Reuse tokenization for repeated class/path names within this query."""
            key = str(value)
            if key not in word_cache:
                word_cache[key] = words(key)
            # Callers may extend/update their sets for class and function aliases.
            return set(word_cache[key])

        def matched_terms_for(raw_values: Iterable[str], token_terms: Set[str]) -> Set[str]:
            matched = terms.intersection(token_terms)
            normalized_values = [identity(value) for value in raw_values if value]
            for concept in whole_concepts:
                normalized_concept = identity(concept)
                if normalized_concept and any(
                    normalized_concept in value for value in normalized_values
                ):
                    matched.add(concept)
            return matched
        stale_file_count = 0
        for relative, indexed_file in sorted(self.files.items()):
            contained = contained_relative_path(self.workspace_root, relative)
            if not contained or contained != relative:
                stale_file_count += 1
                continue
            path = (self.workspace_root / contained).resolve()
            try:
                path.relative_to(self.workspace_root)
                source_bytes = path.read_bytes()
                current_hash = hashlib.sha256(source_bytes).hexdigest()
            except (OSError, RuntimeError, ValueError):
                stale_file_count += 1
                continue
            indexed_hash = str(indexed_file.get("source_sha256") or "")
            if not current_hash:
                stale_file_count += 1
                continue
            indexed_symbols = indexed_file.get("symbols")
            historical_index_symbols = indexed_symbols
            if current_hash == indexed_hash and isinstance(indexed_symbols, list):
                # The index's AST records are content-bound. A fresh digest
                # match permits reuse without another parse/walk; candidate IDs
                # remain derived from each exact relative path and symbol range.
                symbols = indexed_symbols
            else:
                stale_file_count += 1
                # Preserve prior behavior for a changed file: parse the bytes
                # just hashed and use only this current snapshot, never its stale
                # indexed symbols.
                try:
                    symbols = source_symbols(source_bytes.decode("utf-8-sig"))
                except (SyntaxError, UnicodeError, ValueError):
                    continue
            path_terms = cached_words(relative) | _path_compound_terms(relative)
            matched_path_terms = matched_terms_for([relative], path_terms)
            for symbol in symbols:
                if not isinstance(symbol, dict):
                    continue
                kind = str(symbol.get("kind") or "")
                if kind not in {"class", "function", "method"}:
                    continue
                symbol_name = str(symbol.get("name") or "")
                if (
                    kind == "class"
                    and explicit_class_names is not None
                    and identity(symbol_name) not in explicit_class_identities
                ):
                    # Semantic term overlap identifies functions/methods as
                    # navigation candidates. A class is eligible only when
                    # the query explicitly asks for that class/type.
                    continue
                class_name = str(symbol.get("class") or "")
                function_name = str(symbol.get("method") or "")
                class_terms = cached_words(class_name)
                function_terms = cached_words(function_name)
                name_terms = cached_words(symbol_name)
                if kind == "class":
                    class_terms.update(name_terms)
                elif not function_terms:
                    function_terms.update(name_terms)
                identifier_terms = class_terms | function_terms
                # A path match alone must not turn every object in a file into
                # a candidate. Natural-language terms must identify a real AST
                # class/function/method; path terms then add context.
                matched_class_terms = matched_terms_for(
                    [class_name, symbol_name if kind == "class" else ""], class_terms
                )
                matched_function_terms = matched_terms_for(
                    [function_name, symbol_name if kind != "class" else ""],
                    function_terms,
                )
                matched_identifier_terms = matched_class_terms | matched_function_terms
                if not matched_identifier_terms:
                    continue
                matched_file_terms = matched_path_terms
                matched = sorted(matched_file_terms | matched_identifier_terms)
                if not matched:
                    continue
                matched_set = set(matched)
                matched_concepts = sorted(
                    label for label, aliases in term_groups
                    if aliases.intersection(matched_set)
                )
                matched_context = {
                    "file": sorted(matched_file_terms),
                    "class": sorted(matched_class_terms),
                    "function": sorted(matched_function_terms),
                }
                matched_context_dimensions = [
                    dimension for dimension, values in matched_context.items() if values
                ]
                # Exact symbol identity refers to this AST object, not merely
                # an enclosing class. A method inside an exactly named class
                # remains a useful related candidate but does not outrank the
                # class as an exact match to a class-name query.
                symbol_identities = {
                    identity(symbol_name),
                } if symbol_name else set()
                exact_symbol_match = bool(
                    explicit_symbol_identities.intersection(symbol_identities)
                )
                line_range = {
                    "start": int(symbol.get("line", 0) or 0),
                    "end": int(symbol.get("end_line", 0) or 0),
                }
                if line_range["start"] < 1 or line_range["end"] < line_range["start"]:
                    continue
                candidate_id = _candidate_id(relative, symbol)
                historical_hint = _historical_locality_hint(
                    relative,
                    {"source_sha256": indexed_hash, "symbols": historical_index_symbols},
                    current_hash,
                    symbols,
                    symbol,
                )
                source_pointer = {
                    "schema": "pecs.source_pointer.v1",
                    "workspace_root": str(self.workspace_root),
                    "file": relative,
                    "line_range": line_range,
                    "node_id": candidate_id,
                    "source_sha256": current_hash,
                }
                candidates.append({
                    "candidate_id": candidate_id,
                    "node_id": candidate_id,
                    "candidate_kind": "nested_source_discovery",
                    "authority_type": "advisory",
                    **({"candidate_role": "test_evidence"}
                       if _is_test_evidence_path(relative) else {}),
                    "file": relative,
                    "probable_file": relative,
                    "probable_class": str(symbol.get("class") or ""),
                    "probable_method": (
                        str(symbol.get("method") or "")
                        if symbol.get("kind") in {"method", "function"}
                        else ""
                    ),
                    "node_type": str(symbol.get("kind") or "unknown"),
                    "symbol_name": str(symbol.get("name") or ""),
                    "source_binding": dict(symbol.get("source_binding") or {}),
                    "line_range": line_range,
                    "source_sha256": current_hash,
                    "source_pointer": source_pointer,
                    **({"historical_locality_hint": historical_hint}
                       if historical_hint else {}),
                    "matched_query_terms": matched,
                    "matched_query_concepts": matched_concepts,
                    "matched_term_count": len(matched_concepts),
                    "exact_symbol_match": exact_symbol_match,
                    "matched_file_terms": sorted(matched_file_terms),
                    "matched_class_terms": sorted(matched_class_terms),
                    "matched_function_terms": sorted(matched_function_terms),
                    "matched_identifier_terms": sorted(matched_identifier_terms),
                    "matched_context": matched_context,
                    "matched_context_dimensions": matched_context_dimensions,
                    "context_match_count": len(matched_context_dimensions),
                    "ranking_basis": (
                        "distinct query-term coverage plus matched file/class/function "
                        "dimensions; at least one AST identifier term is required"
                    ),
                    "match_basis": "current_file_path_and_ast_identifier_term_overlap",
                    "source_currentness": "observed_current_at_consultation",
                    "topology_state": "unknown_child_index_missing",
                    "history_state": "candidate_link_not_established",
                    "runtime_state": "unknown",
                    "recommendation": False,
                })

        candidates.sort(key=lambda item: (
            int(item.get("candidate_role") == "test_evidence"),
            -int(item["node_id"] in priority_ids),
            -int(item["exact_symbol_match"]),
            -int(item["matched_term_count"]),
            -int(item["context_match_count"]),
            -len(item["matched_identifier_terms"]),
            -len(item["matched_function_terms"]),
            item["file"],
            item["line_range"]["start"],
            item["symbol_name"],
        ))
        total = len(candidates)
        selected = (
            candidates
            if max_candidates is None
            else candidates[:max(0, int(max_candidates))]
        )
        return selected, {
            "state": "matched" if selected else "no_query_term_match",
            "scanned_file_count": len(self.files),
            "matched_candidate_count": total,
            "returned_candidate_count": len(selected),
            "omitted_candidate_count": max(0, total - len(selected)),
            "stale_file_count": stale_file_count,
            "historical_hint_candidate_count": sum(
                bool(item.get("historical_locality_hint")) for item in candidates
            ),
            "order_basis": (
                "implementation source before behavioral test evidence; then priority "
                "candidates, exact explicit-identifier evidence, distinct query-term coverage, "
                "matched file/class/function dimensions, and stable source identity"
                if priority_ids else
                "implementation source before behavioral test evidence; then exact explicit-identifier "
                "evidence, distinct query-term coverage, matched file/class/function dimensions, "
                "and stable source identity"
            ),
            "score": "not_computed",
        }
