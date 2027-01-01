from __future__ import annotations

import hashlib
import ast
import json
import re
import time
import uuid
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from runtime.runtime_telemetry import emit_runtime_event
from integrations.pecs_forensic_logger import (
    FORENSIC_LOG_NAME,
    append_consultation_record,
)
from pecs_lite_runtime.pecs_lite_runtime_v2 import PECSLiteRuntimeV2
from pecs_pro.persistence_guard import no_write_guarded

try:
    from integrations.pecs_lite_projection_hardener import ProjectionProfile
except Exception:
    ProjectionProfile = None  # type: ignore


class PECSLiteRuntimeAdapter:
    SOURCE_CANDIDATE_MATERIALIZATION_LIMIT = 12
    _CALLABLE_GRAPH_EDGE_TYPES = {
        "method_call", "callback_execution", "signal_slot",
        "dialog_launch", "subprocess_launch",
    }

    @staticmethod
    def _verified_callable_graph_paths(
        target: Dict[str, Any], workspace_root: str,
        *, allowed_edge_types: Optional[set[str]] = None,
        candidate_node_type_from_exact_join: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return candidate-bound directed paths with current endpoint/callsite proof."""
        from pecs_query.evidence_contract import contained_relative_path

        try:
            root = Path(workspace_root).expanduser().resolve()
        except (OSError, RuntimeError, ValueError, TypeError):
            return []
        node_id = str(target.get("node_id") or target.get("candidate_id") or "")
        pointer = target.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        declared_root = pointer.get("workspace_root") or target.get("workspace_root")
        try:
            if declared_root and Path(str(declared_root)).expanduser().resolve() != root:
                return []
        except (OSError, RuntimeError, ValueError, TypeError):
            return []
        relative = contained_relative_path(
            root, pointer.get("file") or target.get("file") or target.get("probable_file")
        )
        span = target.get("line_range")
        span = span if isinstance(span, dict) else pointer.get("line_range")
        digest_values = [
            str(value) for value in (
                target.get("source_sha256"), target.get("projection_source_sha256"),
                pointer.get("source_sha256"),
            ) if value
        ]
        if (not node_id or not relative or not isinstance(span, dict)
            or not isinstance(span.get("start"), int) or isinstance(span.get("start"), bool)
            or not isinstance(span.get("end"), int) or isinstance(span.get("end"), bool)
            or span["start"] < 1 or span["end"] < span["start"]
            or not digest_values or len(set(digest_values)) != 1):
            return []
        expected_hash = digest_values[0]
        if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash):
            return []
        expected_class = str(target.get("probable_class") or target.get("class_name") or "")
        node_type = str(target.get("node_type") or "").casefold()
        expected_method = str(
            target.get("probable_method") or target.get("method_name")
            or (target.get("resolved_symbol") if node_type != "class" else "")
            or ""
        )
        expected_node_type = str(target.get("node_type") or "").casefold()
        evidence = target.get("candidate_bound_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        wiring = evidence.get("candidate_wiring")
        if not isinstance(wiring, dict) or wiring.get("schema") != "pecs.candidate_wiring.v1":
            return []
        if wiring.get("candidate_node_id") != node_id:
            return []
        if wiring.get("runtime_observation") != "unknown":
            return []
        accepted_edge_types = (
            allowed_edge_types
            if allowed_edge_types is not None
            else PECSLiteRuntimeAdapter._CALLABLE_GRAPH_EDGE_TYPES
        )
        raw_paths = wiring.get("paths")
        raw_paths = raw_paths if isinstance(raw_paths, list) else []
        fallback = wiring.get("incoming_edge_fallback")
        if isinstance(fallback, dict) and isinstance(fallback.get("paths"), list):
            raw_paths = [*raw_paths, *fallback["paths"]]
        verified: List[Dict[str, Any]] = []
        for path in raw_paths:
            if not isinstance(path, dict) or path.get("state") != "available_static_possible_wiring":
                continue
            if path.get("candidate_node_id") != node_id or path.get("runtime_observation") != "unknown":
                continue
            node_rows = path.get("nodes")
            node_ids = path.get("node_ids")
            edge_rows = path.get("edges")
            if not isinstance(node_rows, list) or not isinstance(node_ids, list) or not isinstance(edge_rows, list):
                continue
            if len(node_rows) < 2 or len(node_rows) != len(node_ids) or len(edge_rows) != len(node_ids) - 1:
                continue
            nodes: Dict[str, Dict[str, Any]] = {}
            valid_path = True
            for listed_id, row in zip(node_ids, node_rows):
                if not isinstance(row, dict):
                    valid_path = False
                    break
                current_id = str(row.get("node_id") or "")
                node_root = row.get("workspace_root")
                try:
                    node_root_matches = bool(node_root) and Path(str(node_root)).expanduser().resolve() == root
                except (OSError, RuntimeError, ValueError, TypeError):
                    node_root_matches = False
                node_relative = contained_relative_path(
                    root, row.get("source_relative_path") or row.get("source_file")
                )
                source_range = row.get("source_range") or row.get("line_range")
                current_hash = str(row.get("current_source_sha256") or "")
                graph_hash = str(row.get("graph_source_sha256") or "")
                if (current_id != str(listed_id) or current_id in nodes
                    or not node_root_matches
                    or not node_relative
                    or row.get("source_currentness") != "verified_current_graph_source"
                    or not current_hash or current_hash != graph_hash
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", current_hash)
                    or not isinstance(source_range, dict)
                    or not isinstance(source_range.get("start"), int)
                    or isinstance(source_range.get("start"), bool)
                    or not isinstance(source_range.get("end"), int)
                    or isinstance(source_range.get("end"), bool)
                    or source_range["start"] < 1 or source_range["end"] < source_range["start"]):
                    valid_path = False
                    break
                row = dict(row)
                row["_relative"] = node_relative
                row["_range"] = source_range
                nodes[current_id] = row
            if not valid_path or node_id not in nodes:
                continue
            candidate_node = nodes[node_id]
            candidate_class = str(candidate_node.get("class_name") or "")
            candidate_method = str(candidate_node.get("method_name") or "")
            candidate_node_type = str(candidate_node.get("node_type") or "").casefold()
            if (candidate_node["_relative"] != relative
                or candidate_node["current_source_sha256"] != expected_hash
                or candidate_node["_range"] != span
                or (expected_class and candidate_class != expected_class)
                or (expected_method and candidate_method != expected_method)
                or (expected_node_type and candidate_node_type != expected_node_type
                    and not (
                        not candidate_node_type
                        and candidate_node_type_from_exact_join == expected_node_type
                    ))):
                continue
            for index, edge in enumerate(edge_rows):
                if not isinstance(edge, dict):
                    valid_path = False
                    break
                source_id = str(edge.get("source_node_id") or "")
                target_id = str(edge.get("target_node_id") or "")
                if (edge.get("edge_type") not in accepted_edge_types
                    or source_id != str(node_ids[index])
                    or target_id != str(node_ids[index + 1])
                    or source_id not in nodes or target_id not in nodes):
                    valid_path = False
                    break
                metadata = edge.get("metadata")
                metadata = metadata if isinstance(metadata, dict) else {}
                callsite = edge.get("callsite_line") or metadata.get("callsite_line") or metadata.get("line")
                if not isinstance(callsite, int) or isinstance(callsite, bool) or callsite < 1:
                    valid_path = False
                    break
                source_node = nodes[source_id]
                if not source_node["_range"]["start"] <= callsite <= source_node["_range"]["end"]:
                    valid_path = False
                    break
                callsite_file = metadata.get("callsite_file")
                if callsite_file and contained_relative_path(root, callsite_file) != source_node["_relative"]:
                    valid_path = False
                    break
                callsite_hash = metadata.get("callsite_source_sha256")
                if callsite_hash and str(callsite_hash) != source_node["current_source_sha256"]:
                    valid_path = False
                    break
                source_hash = metadata.get("source_sha256")
                target_hash = metadata.get("target_sha256")
                if source_hash and str(source_hash) != source_node["current_source_sha256"]:
                    valid_path = False
                    break
                if target_hash and str(target_hash) != nodes[target_id]["current_source_sha256"]:
                    valid_path = False
                    break
            if valid_path:
                verified.append(path)
        return verified

    @classmethod
    def _preflight_child_current_source_routes(
        cls,
        source_rows: List[Dict[str, Any]],
        graph_rows: List[Dict[str, Any]],
        query: str,
        workspace_root: str,
        graph_builder: Optional[Callable[..., Any]],
        quarantine: Optional[List[str]] = None,
        attempted_candidate_identities: Optional[set[tuple[Any, ...]]] = None,
        behavior_cache: Any = None,
    ) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Refresh a bounded child-only set of stale/missing static routes.

        The preflight is supplied only by a parent-pinned nested-child
        consultation whose child index is ready. It uses current source rows
        that match both a requested callable action and a functional subject,
        and asks the existing no-write child graph producer to inspect only
        their contained source files. It never imports parent graph evidence or
        changes runtime claims.
        """
        summary: Dict[str, Any] = {
            "state": "not_requested", "candidate_limit": 24,
            "file_limit": 8, "byte_limit": 8 * 1024 * 1024,
            "candidate_count": 0, "file_count": 0, "source_bytes": 0,
            "verified_route_count": 0,
        }
        if not callable(graph_builder):
            return graph_rows, summary

        from pecs_query.behavior_grounding import (
            contextual_page_transform_query, contextual_page_transform_candidate,
            contextual_page_transform_evidence, current_source_callable_behavior,
            query_behavior, supported_behavior,
        )
        from pecs_query.evidence_contract import (
            callable_evidence_terms, contained_relative_path,
            query_functional_action_groups, query_term_groups,
        )
        from pecs_query.query_parser import QueryParser, query_term_roles
        from pecs_query.behavior_grounding import behavior_terms
        from integrations.pecs_service_facade import _candidate_path_roles

        root = Path(workspace_root).resolve()
        parsed = QueryParser.parse(query)
        action_groups = query_functional_action_groups(parsed.terms, raw_query=query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        action_labels = {label for label, _aliases in action_groups}
        positive_subjects = {
            str(value).casefold()
            for value in roles.get("positive_functional_subjects", []) if value
        }
        subject_groups = [
            (label, aliases) for label, aliases in query_term_groups(
                parsed.terms, atomic_acronym_compounds=True,
            )
            if label in positive_subjects and label not in action_labels
        ]
        contextual_requirements, _excluded_subjects = query_behavior(query)
        if contextual_requirements:
            summary["candidate_limit"] = min(
                24, max(3, 3 * len(contextual_requirements))
            )
        if not action_groups or not subject_groups:
            if not contextual_requirements:
                summary["state"] = "no_action_subject_query"
                return graph_rows, summary

        excluded = {str(value) for value in (quarantine or []) if value}
        contextual_ids = set()
        if contextual_page_transform_query(query):
            from pecs_query.evidence_contract import is_descendant_workspace_source

            for candidate in source_rows:
                candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
                if (
                    not candidate_id or candidate_id in excluded
                    or not contextual_page_transform_candidate(
                        query, candidate, set(candidate.get("matched_query_terms") or [])
                    )
                    or _candidate_path_roles(candidate.get("file") or candidate.get("probable_file"))
                ):
                    continue
                relative = contained_relative_path(
                    root, candidate.get("file") or candidate.get("probable_file")
                )
                if not relative or relative != str(candidate.get("file") or candidate.get("probable_file") or "").replace("\\", "/"):
                    continue
                if is_descendant_workspace_source(root, root / relative):
                    continue
                facts = current_source_callable_behavior(candidate, root, behavior_cache)
                evidence = contextual_page_transform_evidence(query, facts)
                if evidence.get("state") == "supported":
                    candidate["source_behavior_evidence"] = evidence
                    contextual_ids.add(candidate_id)

        # Some operations are expressed by the callable body rather than its
        # identifier (for example, assigning a mapped page to a TOC entry).
        # Use the existing explicit operation+subject contract to find only
        # those exact current callables, then feed them through the same
        # bounded child-only static graph producer below. This is discovery
        # evidence only; a candidate still needs a verified route to be shown.
        contextual_requirement_ids: set[str] = set()
        contextual_ids_by_requirement: Dict[str, List[str]] = {
            label: [] for label in contextual_requirements
        }
        if contextual_requirements:
            for candidate in source_rows:
                candidate_id = str(
                    candidate.get("candidate_id") or candidate.get("node_id") or ""
                )
                if not candidate_id or candidate_id in excluded:
                    continue
                candidate_path = str(
                    candidate.get("file") or candidate.get("probable_file") or ""
                )
                if set(_candidate_path_roles(candidate_path)) & {
                    "test_evidence", "backup_path", "example_path",
                }:
                    continue
                name_terms = behavior_terms(" ".join(
                    str(value) for value in (
                        candidate.get("probable_class") or candidate.get("class_name") or "",
                        candidate.get("probable_method") or candidate.get("method_name")
                        or candidate.get("symbol_name") or "",
                    ) if value
                ))
                indexed_terms = {
                    str(value).casefold()
                    for value in (candidate.get("matched_query_terms") or [])
                    if isinstance(value, str) and value
                }
                prefilter_terms = name_terms | indexed_terms
                if not any(
                    len(subject.intersection(prefilter_terms)) >= 2
                    or bool(
                        actions.intersection(prefilter_terms)
                        and subject.intersection(prefilter_terms)
                    )
                    for actions, subject in contextual_requirements.values()
                ):
                    continue
                facts = current_source_callable_behavior(candidate, root, behavior_cache)
                matched_requirements = supported_behavior(
                    contextual_requirements,
                    [name_terms, set(facts.get("terms") or set())],
                )
                if matched_requirements:
                    candidate["matched_contextual_requirements"] = sorted(set(
                        candidate.get("matched_contextual_requirements") or []
                    ) | set(matched_requirements))
                    contextual_requirement_ids.add(candidate_id)
                    for label in matched_requirements:
                        contextual_ids_by_requirement.setdefault(label, []).append(candidate_id)

        preflight: List[Dict[str, Any]] = []
        selected_paths: Dict[str, Path] = {}
        source_bytes_by_relative: Dict[str, bytes] = {}
        source_hash_by_relative: Dict[str, str] = {}
        selected_bytes = 0
        byte_limit = int(summary["byte_limit"])
        file_limit = int(summary["file_limit"])
        # Reserve a few candidates for every requested operation before one
        # common operation fills the bounded graph-preflight page. A compound
        # query may need two independent paths (write and navigate); the
        # preflight limit must not let dozens of mapper variants crowd out the
        # navigation callable.
        requirement_priority_ids: List[str] = []
        for label in contextual_requirements:
            requirement_priority_ids.extend(
                contextual_ids_by_requirement.get(label, [])[:3]
            )
        prioritized_ids = contextual_ids | contextual_requirement_ids
        priority_rank = {
            candidate_id: rank
            for rank, candidate_id in enumerate(dict.fromkeys(requirement_priority_ids))
        }
        ordered_source_rows = sorted(
            enumerate(source_rows),
            key=lambda item: (
                0 if str(item[1].get("candidate_id") or item[1].get("node_id") or "") in priority_rank else
                1 if str(item[1].get("candidate_id") or item[1].get("node_id") or "") in prioritized_ids else 2,
                priority_rank.get(
                    str(item[1].get("candidate_id") or item[1].get("node_id") or ""),
                    10**9,
                ),
                item[0],
            ),
        )
        for _source_order, candidate in ordered_source_rows:
            if not isinstance(candidate, dict):
                continue
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            if not candidate_id or candidate_id in excluded:
                continue
            actions, subjects = callable_evidence_terms(candidate)
            matched_actions = any(aliases.intersection(actions) for _, aliases in action_groups)
            matched_subjects = any(aliases.intersection(subjects) for _, aliases in subject_groups)
            if candidate_id in contextual_ids or candidate_id in contextual_requirement_ids:
                matched_actions = True
                matched_subjects = True
            if not (matched_actions and matched_subjects):
                continue
            raw_relative = str(candidate.get("file") or candidate.get("probable_file") or "")
            relative = contained_relative_path(root, raw_relative)
            if not relative or relative != raw_relative.replace("\\", "/"):
                continue
            path = (root / relative).resolve()
            try:
                path.relative_to(root)
                stat_before = path.stat()
                size = stat_before.st_size
            except (OSError, RuntimeError, ValueError):
                continue
            if relative not in selected_paths:
                remaining = byte_limit - selected_bytes
                if len(selected_paths) >= file_limit or size > remaining:
                    continue
                try:
                    with path.open("rb") as source_file:
                        data = source_file.read(remaining + 1)
                    stat_after = path.stat()
                except (OSError, RuntimeError, ValueError):
                    continue
                if (
                    len(data) > remaining
                    or stat_before.st_size != stat_after.st_size
                    or len(data) != stat_after.st_size
                ):
                    continue
                selected_bytes += len(data)
                selected_paths[relative] = path
                source_bytes_by_relative[relative] = data
                source_hash_by_relative[relative] = hashlib.sha256(data).hexdigest()
            candidate_pointer = candidate.get("source_pointer")
            candidate_pointer = candidate_pointer if isinstance(candidate_pointer, dict) else {}
            expected_hash = str(
                candidate.get("source_sha256")
                or candidate_pointer.get("source_sha256") or ""
            )
            if expected_hash and source_hash_by_relative.get(relative) != expected_hash:
                continue
            preflight.append(candidate)
            identity = cls._source_preflight_identity(candidate, root)
            if attempted_candidate_identities is not None and identity is not None:
                attempted_candidate_identities.add(identity)
            if len(preflight) >= int(summary["candidate_limit"]):
                break

        summary.update({
            "candidate_count": len(preflight),
            "file_count": len(selected_paths),
            "source_bytes": selected_bytes,
        })
        if not preflight:
            summary["state"] = "no_bounded_action_subject_candidates"
            return graph_rows, summary

        _builder_summary, by_candidate = graph_builder(
            root, preflight, source_paths=tuple(selected_paths.values()),
            source_bytes_by_relative_path=source_bytes_by_relative,
        )
        if not isinstance(by_candidate, dict):
            summary["state"] = "producer_return_invalid"
            return graph_rows, summary

        refreshed_rows: List[Dict[str, Any]] = []
        for candidate in preflight:
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            wiring = by_candidate.get(candidate_id)
            if not isinstance(wiring, dict) or wiring.get("has_verified_path") is not True:
                continue
            relative = str(candidate.get("file") or candidate.get("probable_file") or "").replace("\\", "/")
            span = wiring.get("candidate_line_range")
            span = span if isinstance(span, dict) else {}
            candidate_span = candidate.get("line_range")
            candidate_span = candidate_span if isinstance(candidate_span, dict) else {}
            pointer = candidate.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            digest = str(candidate.get("source_sha256") or pointer.get("source_sha256") or "")
            if (
                span != candidate_span
                or pointer.get("workspace_root") != str(root)
                or str(pointer.get("file") or "").replace("\\", "/") != relative
                or pointer.get("line_range") != candidate_span
                or str(pointer.get("source_sha256") or "") != digest
                or str(wiring.get("source_sha256") or digest) != digest
                or not digest
            ):
                continue
            graph_id = str(wiring.get("graph_node_id") or "")
            candidate_bound = {
                "candidate_node_id": graph_id,
                "candidate_wiring": wiring.get("candidate_wiring", {}),
                "candidate_wiring_summary": wiring.get("candidate_wiring_summary", {}),
                "current_source_preflight": {
                    "state": "verified_current_static_possible_wiring",
                    "scope": "nested_child",
                    "workspace_root": str(root),
                    "source_sha256": digest,
                    "line_range": dict(span),
                },
                "static_graph_evidence": {
                    "schema": "pecs.candidate_wiring.v1",
                    "state": "available_static_possible_wiring",
                    "workspace_root": str(root),
                    "graph_node_id": graph_id,
                    "runtime_observation": "unknown",
                },
            }
            refreshed_rows.append({
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "same_scope_graph_node_id": graph_id,
                "workspace_root": str(root),
                "file": relative,
                "probable_file": relative,
                "probable_class": str(candidate.get("probable_class") or candidate.get("class_name") or ""),
                "probable_method": str(candidate.get("probable_method") or candidate.get("method_name") or ""),
                "symbol_name": str(candidate.get("symbol_name") or ""),
                "node_type": str(candidate.get("node_type") or "unknown"),
                "line_range": dict(span),
                "source_sha256": digest,
                "projection_source_sha256": digest,
                "source_pointer": {
                    "workspace_root": str(root), "file": relative,
                    "line_range": dict(span), "source_sha256": digest,
                },
                "candidate_bound_evidence": candidate_bound,
                "has_verified_path": True,
                "candidate_line_range": dict(span),
                "graph_node_id": graph_id,
                "candidate_wiring": candidate_bound["candidate_wiring"],
                "candidate_wiring_summary": candidate_bound["candidate_wiring_summary"],
            })
        # New current-source routes replace only the stale same-identity graph
        # row at this exact child path and range. Other physical copies remain.
        replaced = {
            (row["candidate_id"], row["file"], row["line_range"].get("start"), row["line_range"].get("end"))
            for row in refreshed_rows
        }
        kept_graph_rows = [
            row for row in graph_rows
            if not (
                isinstance(row, dict)
                and (
                    str(row.get("candidate_id") or row.get("node_id") or ""),
                    str(row.get("file") or row.get("probable_file") or "").replace("\\", "/"),
                    (row.get("line_range") or {}).get("start") if isinstance(row.get("line_range"), dict) else None,
                    (row.get("line_range") or {}).get("end") if isinstance(row.get("line_range"), dict) else None,
                ) in replaced
            )
        ]
        summary["verified_route_count"] = len(refreshed_rows)
        summary["state"] = "routes_refreshed" if refreshed_rows else "no_verified_routes"
        return [*kept_graph_rows, *refreshed_rows], summary

    @staticmethod
    def _source_preflight_identity(
        candidate: Dict[str, Any], workspace_root: Path,
    ) -> Optional[tuple[Any, ...]]:
        """Return the exact current-source identity used by child graph preflight."""
        if not isinstance(candidate, dict):
            return None
        pointer = candidate.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        root = Path(workspace_root).resolve()
        declared_root = pointer.get("workspace_root") or candidate.get("workspace_root")
        try:
            if declared_root and Path(str(declared_root)).resolve() != root:
                return None
        except (OSError, RuntimeError, ValueError, TypeError):
            return None
        relative = str(candidate.get("file") or candidate.get("probable_file") or "").replace("\\", "/")
        pointer_relative = str(pointer.get("file") or "").replace("\\", "/")
        if not relative or (pointer_relative and pointer_relative != relative):
            return None
        span = candidate.get("line_range")
        span = span if isinstance(span, dict) else {}
        pointer_span = pointer.get("line_range")
        pointer_span = pointer_span if isinstance(pointer_span, dict) else {}
        if (
            not isinstance(span.get("start"), int)
            or isinstance(span.get("start"), bool)
            or not isinstance(span.get("end"), int)
            or isinstance(span.get("end"), bool)
            or span["start"] < 1
            or span["end"] < span["start"]
            or pointer_span != span
        ):
            return None
        digests = [
            str(value) for value in (
                candidate.get("source_sha256"),
                candidate.get("projection_source_sha256"),
                pointer.get("source_sha256"),
            ) if value
        ]
        if not digests or len(set(digests)) != 1 or not re.fullmatch(r"[0-9a-fA-F]{64}", digests[0]):
            return None
        candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
        if not candidate_id:
            return None
        class_name = str(candidate.get("probable_class") or candidate.get("class_name") or "")
        method_name = str(
            candidate.get("probable_method") or candidate.get("method_name") or ""
        )
        node_type = str(candidate.get("node_type") or "").casefold()
        symbol_name = str(candidate.get("symbol_name") or candidate.get("resolved_symbol") or "")
        return (
            str(root), candidate_id, relative, digests[0], span["start"], span["end"],
            class_name, method_name, node_type, symbol_name,
        )

    @classmethod
    def _selected_candidates_needing_preflight(
        cls,
        candidates: List[Dict[str, Any]],
        workspace_root: Path,
        already_attempted: set[tuple[Any, ...]],
    ) -> tuple[List[Dict[str, Any]], int]:
        """Retry only selected candidates absent from the first bounded preflight."""
        needing: List[Dict[str, Any]] = []
        skipped_attempts = 0
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            evidence = candidate.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            current = evidence.get("current_source_preflight")
            if (
                isinstance(current, dict)
                and current.get("state") == "verified_current_static_possible_wiring"
                and current.get("scope") == "nested_child"
                and current.get("source_sha256") == candidate.get("source_sha256")
                and current.get("line_range") == candidate.get("line_range")
            ):
                continue
            identity = cls._source_preflight_identity(candidate, workspace_root)
            if identity is not None and identity in already_attempted:
                skipped_attempts += 1
                continue
            needing.append(candidate)
        return needing, skipped_attempts

    @classmethod
    def _source_manifest_boundary(
        cls,
        candidates: Any,
        runtime_targets: Any,
        query: str,
        workspace_root: str,
        quarantine: Optional[List[str]] = None,
        recovery_offset: int = 0,
        materialization_ids: Optional[List[str]] = None,
        materialization_limit: Optional[int] = None,
        materialize: bool = True,
        behavior_cache: Any = None,
    ) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]], Dict[str, int]]:
        """Compare bounded current-source rows before rich validation/enrichment.

        The manifest retains physical identity and the source index's lightweight
        lexical/context evidence. Graph support is joined only on the same root,
        relative path, digest, AST range, class and method. The existing score
        dimensions and point values are used; no history is inferred or scored.
        """
        from pecs_query.behavior_grounding import (
            behavior_terms,
            contextual_page_transform_candidate, contextual_page_transform_evidence,
            current_source_callable_behavior,
            query_behavior, supported_behavior,
        )
        from pecs_query.evidence_contract import (
            callable_evidence_terms, contained_relative_path, explicit_symbols,
            query_functional_action_groups, query_term_groups,
        )
        from pecs_query.query_parser import (
            QueryParser, query_requests_component_ownership, query_term_roles,
        )

        source_rows = [dict(item) for item in candidates or [] if isinstance(item, dict)]
        graph_rows = [dict(item) for item in runtime_targets or [] if isinstance(item, dict)]
        requested_limit = cls.SOURCE_CANDIDATE_MATERIALIZATION_LIMIT if materialization_limit is None else int(materialization_limit)
        manifest_limit = max(0, min(requested_limit, cls.SOURCE_CANDIDATE_MATERIALIZATION_LIMIT))
        root_path = Path(workspace_root).resolve()
        root = str(root_path)
        parsed_query_terms = QueryParser.parse(query).terms
        query_groups = query_term_groups(
            parsed_query_terms, atomic_acronym_compounds=True
        )
        action_groups = query_functional_action_groups(
            parsed_query_terms, raw_query=query,
        )
        contextual_requirements, _excluded_subjects = query_behavior(query)
        roles = query_term_roles(parsed_query_terms, raw_query=query)
        ownership_lookup = query_requests_component_ownership(query)
        ownership_subjects = {
            str(value).casefold()
            for value in (roles.get("positive_functional_subjects") or [])
            if value
        }
        action_labels = {label for label, _aliases in action_groups}
        positive_subject_labels = {
            str(value).casefold()
            for value in (roles.get("positive_functional_subjects") or []) if value
        }
        subject_groups = [
            (label, aliases) for label, aliases in query_groups
            if label in positive_subject_labels and label not in action_labels
        ]
        explicit = {str(item).casefold() for item in explicit_symbols(query)}
        def compute_locality(item: Dict[str, Any]) -> Optional[tuple]:
            pointer = item.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            evidence = item.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            provenance = evidence.get("source_provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            objects = provenance.get("source_objects")
            objects = objects if isinstance(objects, dict) else {}
            node_id = str(item.get("node_id") or item.get("candidate_id") or "")
            source = objects.get(node_id)
            source = source if isinstance(source, dict) else {}

            declared_roots = [
                value for value in (
                    pointer.get("workspace_root"), item.get("workspace_root"),
                    source.get("workspace_root"),
                ) if value
            ]
            try:
                if any(Path(str(value)).resolve() != root_path for value in declared_roots):
                    return None
            except (OSError, RuntimeError, ValueError):
                return None

            relative_values = [
                value for value in (
                    pointer.get("file"), item.get("file"), item.get("probable_file"),
                    source.get("source_relative_path"), source.get("source_file"),
                ) if value
            ]
            normalized_paths = [
                contained_relative_path(root_path, value, root_is_resolved=True)
                for value in dict.fromkeys(str(value) for value in relative_values)
            ]
            if not normalized_paths or not normalized_paths[0] or len(set(normalized_paths)) != 1:
                return None
            relative = normalized_paths[0]

            range_values = [
                value for value in (
                    source.get("source_range"), item.get("line_range"),
                    pointer.get("line_range"),
                ) if isinstance(value, dict) and value
            ]
            if not range_values or any(value != range_values[0] for value in range_values[1:]):
                return None
            span = range_values[0]
            if (not isinstance(span.get("start"), int) or isinstance(span.get("start"), bool)
                or not isinstance(span.get("end"), int) or isinstance(span.get("end"), bool)
                or span["start"] < 1 or span["end"] < span["start"]):
                return None

            digest_values = [
                str(value) for value in (
                    item.get("source_sha256"), item.get("projection_source_sha256"),
                    pointer.get("source_sha256"), source.get("current_source_sha256"),
                    source.get("indexed_source_sha256"),
                ) if value
            ]
            if not digest_values or len(set(digest_values)) != 1:
                return None
            digest = digest_values[0]
            if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                return None

            class_values = [
                str(value) for value in (
                    item.get("probable_class"), item.get("class_name"), source.get("class_name"),
                ) if value
            ]
            method_values = [
                str(value) for value in (
                    item.get("probable_method"), item.get("method_name"),
                    item.get("resolved_symbol"), source.get("method_name"),
                ) if value
            ]
            if len(set(class_values)) > 1 or len(set(method_values)) > 1:
                return None
            class_name = class_values[0] if class_values else ""
            method = method_values[0] if method_values else ""
            if not class_name and not method:
                return None
            return (root, relative, digest, span["start"], span["end"], class_name, method)

        # Source and graph rows are treated as immutable throughout this
        # boundary. The same row is joined and revisited several times below;
        # resolve and containment-check its exact identity once per request.
        # Later candidate materialization still performs independent current
        # source/hash validation before any row can be projected as wired.
        locality_cache: Dict[int, Optional[tuple]] = {}

        def locality(item: Dict[str, Any]) -> Optional[tuple]:
            key = id(item)
            if key not in locality_cache:
                locality_cache[key] = compute_locality(item)
            return locality_cache[key]

        graph_by_locality: Dict[tuple, Dict[str, Any]] = {}

        def verified_graph_paths(item: Dict[str, Any]) -> List[Dict[str, Any]]:
            """Resolve an exact source-index ID to its verified PECS_ID namespace."""
            graph_node_id = str(item.get("same_scope_graph_node_id") or "")
            evidence = item.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            wiring = evidence.get("candidate_wiring")
            if graph_node_id:
                from runtime.workspace.source_symbol_index import _candidate_id

                pointer = item.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                relative = contained_relative_path(
                    root_path,
                    pointer.get("file") or item.get("file") or item.get("probable_file"),
                    root_is_resolved=True,
                )
                span = item.get("line_range")
                span = span if isinstance(span, dict) else {}
                pointer_span = pointer.get("line_range")
                pointer_span = pointer_span if isinstance(pointer_span, dict) else {}
                digest = str(item.get("source_sha256") or "")
                pointer_digest = str(pointer.get("source_sha256") or "")
                probable_class = str(item.get("probable_class") or "")
                probable_method = str(item.get("probable_method") or "")
                symbol_name = str(item.get("symbol_name") or "")
                if not symbol_name:
                    symbol_name = (
                        f"{probable_class}.{probable_method}"
                        if probable_class and probable_method else probable_method
                    )
                kind = str(item.get("node_type") or "")
                if kind not in {"class", "method", "function"}:
                    kind = "method" if probable_class and probable_method else (
                        "function" if probable_method else "unknown"
                    )
                start = span.get("start")
                if (
                    not isinstance(wiring, dict)
                    or pointer.get("workspace_root") != root
                    or relative != str(item.get("file") or "")
                    or span != pointer_span
                    or not isinstance(start, int)
                    or isinstance(start, bool)
                    or not symbol_name
                    or kind not in {"class", "method", "function"}
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                    or pointer_digest != digest
                ):
                    return []
                source_id = _candidate_id(relative, {
                    "kind": kind, "name": symbol_name, "line": start,
                })
                module = Path(relative).with_suffix("").as_posix().replace("/", ".")
                if module.endswith(".__init__"):
                    module = module[:-len(".__init__")]
                qualified_name = f"{module}.{symbol_name}" if module else symbol_name
                expected_graph_id = f"PECS_ID:{qualified_name}"
                raw_paths = wiring.get("paths")
                raw_paths = raw_paths if isinstance(raw_paths, list) else []
                fallback = wiring.get("incoming_edge_fallback")
                if isinstance(fallback, dict) and isinstance(fallback.get("paths"), list):
                    raw_paths = [*raw_paths, *fallback["paths"]]
                exact_candidate_route = any(
                    isinstance(path, dict)
                    and path.get("candidate_node_id") == graph_node_id
                    and isinstance(path.get("node_ids"), list)
                    and path["node_ids"][-1:] == [graph_node_id]
                    for path in raw_paths
                )
                if (
                    graph_node_id != expected_graph_id
                    or str(item.get("candidate_id") or item.get("node_id") or "") != source_id
                    or str(wiring.get("candidate_node_id") or "") != graph_node_id
                    or not exact_candidate_route
                ):
                    return []
                verification_target = dict(item)
                verification_target["node_id"] = graph_node_id
                if kind == "function":
                    # For a free function the graph uses canonical_name/FQN;
                    # method_name is populated only for class methods.
                    verification_target["probable_method"] = ""
            else:
                verification_target = item
            return cls._verified_callable_graph_paths(
                verification_target,
                root,
                candidate_node_type_from_exact_join=(kind if graph_node_id else None),
            )

        for graph_target in graph_rows:
            key = locality(graph_target)
            if key is None:
                continue
            if verified_graph_paths(graph_target):
                graph_by_locality[key] = graph_target

        manifest: list[Dict[str, Any]] = []
        excluded = {str(item) for item in (quarantine or []) if item}
        source_by_id = {
            str(item.get("node_id") or item.get("candidate_id") or ""): item
            for item in source_rows
            if str(item.get("node_id") or item.get("candidate_id") or "")
        }
        graph_by_id = {
            str(item.get("node_id") or item.get("candidate_id") or ""): item
            for item in graph_rows
            if str(item.get("node_id") or item.get("candidate_id") or "")
        }
        graph_ids_by_locality: Dict[tuple, list[str]] = {}
        for graph_id, graph_item in graph_by_id.items():
            graph_key = locality(graph_item)
            if graph_key is not None:
                graph_ids_by_locality.setdefault(graph_key, []).append(graph_id)
        source_localities = {key for item in source_rows if (key := locality(item)) is not None}
        union_rows = dict(source_by_id)
        union_localities = set(source_localities)

        nested_workspace_roots: set[Path] = set()
        root_path = Path(root).resolve()
        for row in union_rows.values():
            relative = str(row.get("file") or row.get("probable_file") or "")
            try:
                candidate_path = (root_path / relative).resolve()
                candidate_path.relative_to(root_path)
            except (OSError, RuntimeError, ValueError):
                continue
            for parent in candidate_path.parents:
                if parent == root_path:
                    break
                try:
                    parent.relative_to(root_path)
                except ValueError:
                    break
                if (parent / ".pecs").is_dir():
                    nested_workspace_roots.add(parent)

        nested_workspace_role_cache: Dict[str, bool] = {}

        def is_nested_workspace_copy(relative_path: str) -> bool:
            if relative_path not in nested_workspace_role_cache:
                from pecs_query.evidence_contract import is_descendant_workspace_source
                nested_workspace_role_cache[relative_path] = (
                    is_descendant_workspace_source(root_path, root_path / relative_path)
                    and any(
                        child_root in (root_path / relative_path).resolve().parents
                        for child_root in nested_workspace_roots
                    )
                )
            return nested_workspace_role_cache[relative_path]
        for graph_id, graph_item in graph_by_id.items():
            graph_key = locality(graph_item)
            if graph_key is None or graph_key in union_localities:
                continue
            union_rows.setdefault(graph_id, graph_item)
            union_localities.add(graph_key)

        for node_id, item in union_rows.items():
            pointer = item.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            item_key = locality(item)
            relative = str(
                item_key[1] if item_key is not None
                else item.get("file") or item.get("probable_file") or ""
            )
            line_range = (
                {"start": item_key[3], "end": item_key[4]}
                if item_key is not None else item.get("line_range")
            )
            line_range = dict(line_range) if isinstance(line_range, dict) else {}
            digest = str(
                item_key[2] if item_key is not None
                else item.get("source_sha256")
                or item.get("projection_source_sha256")
                or pointer.get("source_sha256") or ""
            )
            item_evidence = item.get("candidate_bound_evidence")
            item_evidence = item_evidence if isinstance(item_evidence, dict) else {}
            raw_terms = item.get("matched_query_terms")
            if not isinstance(raw_terms, list) or not raw_terms:
                raw_terms = item_evidence.get("matched_query_terms")
            raw_terms = raw_terms if isinstance(raw_terms, list) else []
            context = item.get("matched_context")
            if not isinstance(context, dict):
                context = {
                    "file": item.get("matched_file_terms", []),
                    "class": item.get("matched_class_terms", []),
                    "function": item.get("matched_function_terms", []),
                }
            context_terms = {
                str(value).casefold()
                for dimension in ("file", "class", "function")
                for value in (context.get(dimension) or [])
                if isinstance(value, str) and value
            }
            terms = sorted({
                str(value).casefold() for value in raw_terms
                if isinstance(value, str) and value
            } | context_terms)
            concepts = sorted(label for label, aliases in query_groups if aliases.intersection(terms))
            callable_actions, callable_subject_terms = callable_evidence_terms(item)
            callable_name_terms = behavior_terms(" ".join(
                value for value in (
                    str(item.get("probable_class") or item.get("class_name") or ""),
                    str(item.get("probable_method") or item.get("method_name")
                        or item.get("symbol_name") or "").rsplit(".", 1)[-1],
                ) if value
            ))
            source_behavior: Dict[str, Any] = {}
            candidate_context_terms = callable_name_terms | set(terms)
            behavior_prefilter_passes = any(
                len(set(subject).intersection(candidate_context_terms)) >= 2
                or bool(
                    set(actions).intersection(candidate_context_terms)
                    and set(subject).intersection(candidate_context_terms)
                )
                for actions, subject in contextual_requirements.values()
            )
            if behavior_prefilter_passes:
                source_behavior = current_source_callable_behavior(item, root_path, behavior_cache)
            contextual_requirement_hits = supported_behavior(
                contextual_requirements,
                [callable_name_terms, set(source_behavior.get("terms") or set())],
            )
            functional_actions = sorted(
                label for label, aliases in action_groups
                if aliases.intersection(callable_actions)
            )
            functional_subjects = sorted(
                label for label, aliases in subject_groups
                if aliases.intersection(callable_subject_terms)
            )
            contextual_behavior: Dict[str, Any] = {}
            if contextual_page_transform_candidate(query, item, terms):
                if not source_behavior:
                    source_behavior = current_source_callable_behavior(item, root_path, behavior_cache)
                contextual_behavior = contextual_page_transform_evidence(
                    query, source_behavior,
                )
            dimensions = sorted({
                dimension for dimension, values in context.items()
                if dimension in {"file", "class", "function"}
                and isinstance(values, list) and values
            })
            exact_matches = [str(value) for value in item.get("exact_symbol_matches", []) if isinstance(value, str) and value]
            item_key = locality(item)
            graph_target = graph_by_locality.get(item_key)
            item_wired_paths = verified_graph_paths(item)
            if item_wired_paths:
                graph_target = item
            graph_evidence = (graph_target or {}).get("candidate_bound_evidence")
            graph_evidence = graph_evidence if isinstance(graph_evidence, dict) else {}
            graph_wiring = graph_evidence.get("candidate_wiring")
            graph_wiring = graph_wiring if isinstance(graph_wiring, dict) else {}
            graph_node_id = str(
                (graph_target or {}).get("same_scope_graph_node_id")
                or graph_wiring.get("candidate_node_id")
                or (graph_target or {}).get("node_id") or ""
            )
            score = len(concepts or (exact_matches and [exact_matches[0]])) + len(dimensions) + int(bool(digest)) + int(bool(graph_target))
            manifest.append({
                "candidate_id": node_id,
                "node_id": node_id,
                "_manifest_origin": "source_index" if node_id in source_by_id else "navigation_graph",
                "workspace_root": root,
                "file": relative,
                "probable_class": str(item.get("probable_class") or item.get("class_name") or ""),
                "probable_method": str(item.get("probable_method") or item.get("method_name") or ""),
                "symbol_name": str(item.get("symbol_name") or ""),
                "node_type": str(item.get("node_type") or "unknown"),
                "line_range": line_range,
                "source_sha256": digest,
                "source_index_sha256": str(item.get("source_index_sha256") or digest),
                # Preserve the live source-index currentness state so a later,
                # presentation-only cross-lane range refinement can reject
                # deferred or stale graph spans.
                "source_currentness": str(
                    item.get("source_currentness")
                    or item.get("source_index_currentness")
                    or ""
                ),
                **({"historical_locality_hint": dict(item["historical_locality_hint"])}
                   if isinstance(item.get("historical_locality_hint"), dict) else {}),
                "source_pointer": {
                    "schema": "pecs.source_pointer.v1",
                    "workspace_root": root,
                    "file": relative,
                    "line_range": line_range,
                    "node_id": node_id,
                    "source_sha256": digest,
                },
                # The readable card may identify this same physical callable
                # by its graph node id while the retained validation manifest
                # uses the source-index id. Keep the exact graph identity as an
                # alias so the advertised candidate selector remains resolvable.
                "candidate_aliases": sorted(
                    graph_id for graph_id in graph_ids_by_locality.get(item_key, [])
                    if graph_id != node_id
                ),
                "matched_query_terms": terms,
                "matched_query_concepts": concepts,
                "matched_functional_actions": functional_actions,
                "matched_functional_subjects": functional_subjects,
                "matched_contextual_requirements": contextual_requirement_hits,
                **({
                    "current_source_operation_evidence": {
                        "state": source_behavior.get("source_state"),
                        "source_sha256": source_behavior.get("source_sha256"),
                        "line_range": dict(source_behavior.get("line_range") or {}),
                        "matched_requirements": list(contextual_requirement_hits),
                    }
                } if contextual_requirement_hits and source_behavior else {}),
                "source_behavior_evidence": contextual_behavior,
                "matched_context": {
                    dimension: list(context.get(dimension) or [])
                    for dimension in ("file", "class", "function")
                },
                "matched_context_dimensions": dimensions,
                "exact_symbol_matches": exact_matches,
                "lightweight_score": score,
                "lightweight_evidence": {
                    "matched_concept_count": len(concepts),
                    "matched_functional_action_count": len(functional_actions),
                    "matched_functional_subject_count": len(functional_subjects),
                    "matched_context_dimensions": len(dimensions),
                    "physical_digest_available": bool(digest),
                    "exact_same_scope_graph_support": bool(graph_target),
                },
                "same_scope_graph_node_id": graph_node_id or None,
                "same_scope_graph_support": bool(graph_target),
                "same_scope_graph_evidence": (
                    {
                        "graph_node_id": graph_node_id,
                        "candidate_bound_evidence": graph_target.get("candidate_bound_evidence"),
                        "projection_source_sha256": graph_target.get("projection_source_sha256"),
                    }
                    if graph_target else None
                ),
                "materialization_state": "unvalidated_deferred",
                **({"candidate_roles": ["nested_workspace_copy"]}
                   if is_nested_workspace_copy(relative) else {}),
                "recommendation": False,
            })

        # The initial query graph can expose a current, wired callable that the
        # lexical source-candidate shortlist omitted. Admit only such a
        # graph-only row when its exact current identity and a same-callable
        # action/object requirement are both verified; keep every other
        # graph-only row deferred.
        for item in manifest:
            candidate_id = str(item.get("candidate_id") or "")
            if item.get("node_type") not in {"class", "method", "function"}:
                item["node_type"] = (
                    "method" if item.get("probable_class") and item.get("probable_method")
                    else "function" if item.get("probable_method") else "unknown"
                )
            if (
                not candidate_id
                or candidate_id in source_by_id
                or item.get("same_scope_graph_support") is not True
                or not item.get("matched_contextual_requirements")
                or str(item.get("node_type") or "").casefold()
                not in {"method", "function"}
            ):
                continue
            item_locality = locality(item)
            graph_candidate = graph_by_id.get(candidate_id)
            if graph_candidate is None and item_locality is not None:
                graph_candidate = graph_by_locality.get(item_locality)
            if not isinstance(graph_candidate, dict):
                continue
            if item_locality is None or locality(graph_candidate) != item_locality:
                continue
            joined = dict(graph_candidate)
            probable_class = str(item.get("probable_class") or "")
            probable_method = str(item.get("probable_method") or "")
            symbol_name = str(item.get("symbol_name") or "")
            if not symbol_name:
                symbol_name = (
                    f"{probable_class}.{probable_method}"
                    if probable_class and probable_method
                    else probable_method
                )
            node_type = str(item.get("node_type") or "")
            if node_type not in {"class", "method", "function"}:
                node_type = "method" if probable_class and probable_method else (
                    "function" if probable_method else "unknown"
                )
            graph_evidence = graph_candidate.get("candidate_bound_evidence")
            graph_evidence = graph_evidence if isinstance(graph_evidence, dict) else {}
            graph_wiring = graph_evidence.get("candidate_wiring")
            graph_wiring = graph_wiring if isinstance(graph_wiring, dict) else {}
            joined.update({
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "workspace_root": root,
                "file": str(item.get("file") or ""),
                "probable_file": str(item.get("file") or ""),
                "probable_class": probable_class,
                "probable_method": probable_method,
                "symbol_name": symbol_name,
                "node_type": node_type,
                "line_range": dict(item.get("line_range") or {}),
                "source_sha256": str(item.get("source_sha256") or ""),
                "source_index_sha256": str(item.get("source_sha256") or ""),
                "source_currentness": "verified_current_source",
                "source_pointer": dict(item.get("source_pointer") or {}),
                "same_scope_graph_node_id": (
                    item.get("same_scope_graph_node_id")
                    or graph_wiring.get("candidate_node_id")
                ),
            })
            # The graph node ID and source-symbol ID are different namespaces.
            # Validate only after joining the exact source identity to its graph
            # route; validating the graph row alone necessarily rejects this
            # legitimate, hash/range-bound correspondence.
            if verified_graph_paths(joined):
                source_by_id[candidate_id] = joined
                continue

            # Some index/graph join paths retain the exact route on the
            # lightweight manifest row but omit the graph row from the bounded
            # discovery result. Materialize from that row only when its source
            # pointer and hash-bound graph route independently verify. The
            # normal selected-candidate current-source validator still runs
            # before this candidate reaches a consumer.
            graph_evidence = item.get("same_scope_graph_evidence")
            graph_evidence = graph_evidence if isinstance(graph_evidence, dict) else {}
            bound_evidence = graph_evidence.get("candidate_bound_evidence")
            bound_evidence = bound_evidence if isinstance(bound_evidence, dict) else {}
            current_preflight = bound_evidence.get("current_source_preflight")
            current_preflight = current_preflight if isinstance(current_preflight, dict) else {}
            static_graph = bound_evidence.get("static_graph_evidence")
            static_graph = static_graph if isinstance(static_graph, dict) else {}
            bound_wiring = bound_evidence.get("candidate_wiring")
            bound_wiring = bound_wiring if isinstance(bound_wiring, dict) else {}
            graph_node_id = str(graph_evidence.get("graph_node_id") or "")
            incoming = bound_wiring.get("incoming_edge_fallback")
            incoming = incoming if isinstance(incoming, dict) else {}
            route_rows = [
                path for owner in (bound_wiring, incoming)
                for path in (owner.get("paths") or [])
                if isinstance(path, dict)
            ]
            exact_route = any(
                path.get("state") == "available_static_possible_wiring"
                and path.get("route_direction") == "source_to_candidate"
                and path.get("candidate_node_id") == graph_node_id
                and path.get("path_target_node_id") == graph_node_id
                and isinstance(path.get("nodes"), list)
                and len(path["nodes"]) >= 2
                and isinstance(path.get("edges"), list)
                and len(path["edges"]) == len(path["nodes"]) - 1
                and path.get("node_ids") == [
                    str(node.get("node_id") or "")
                    for node in path["nodes"] if isinstance(node, dict)
                ]
                and path.get("node_ids", [])[-1:] == [graph_node_id]
                for path in route_rows
            )
            pointer = item.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            relative = contained_relative_path(root_path, item.get("file") or "")
            span = item.get("line_range")
            span = span if isinstance(span, dict) else {}
            digest = str(item.get("source_sha256") or "")
            if (
                not relative
                or relative != str(item.get("file") or "")
                or pointer.get("workspace_root") != root
                or pointer.get("file") != relative
                or pointer.get("line_range") != span
                or pointer.get("source_sha256") != digest
                or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                or str(item.get("source_currentness") or "")
                not in {"observed_current_at_consultation", "verified_current_source"}
                or not graph_node_id
                or bound_wiring.get("candidate_node_id") != graph_node_id
                or current_preflight.get("state") != "verified_current_static_possible_wiring"
                or current_preflight.get("scope") != "nested_child"
                or current_preflight.get("workspace_root") != root
                or current_preflight.get("source_sha256") != digest
                or current_preflight.get("line_range") != span
                or static_graph.get("state") != "available_static_possible_wiring"
                or static_graph.get("workspace_root") != root
                or static_graph.get("graph_node_id") != graph_node_id
                or not exact_route
            ):
                continue
            fallback = dict(item)
            fallback.update({
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "workspace_root": root,
                "probable_file": relative,
                "candidate_kind": "current_source",
                "runtime_status": "not_established",
                "candidate_bound_evidence": bound_evidence,
                "same_scope_graph_node_id": graph_node_id,
            })
            source_by_id[candidate_id] = fallback

        manifest.sort(key=lambda item: (
            -int(bool(set(item.get("exact_symbol_matches", [])) & explicit)),
            int("nested_workspace_copy" in (item.get("candidate_roles") or [])),
            -int((item.get("source_behavior_evidence") or {}).get("state") == "supported"),
            -len(item.get("matched_contextual_requirements") or []),
            -int(item.get("same_scope_graph_support") is True),
            -len(item.get("matched_functional_actions") or []),
            -len(item.get("matched_functional_subjects") or []),
            -int(item.get("lightweight_score") or 0),
            -len(item.get("matched_query_concepts") or []),
            -len(item.get("matched_context_dimensions") or []),
            str(item.get("file") or ""),
            int((item.get("line_range") or {}).get("start") or 0),
            str(item.get("candidate_id") or ""),
        ))

        # Graph-only component rows may be discoverable and wired while absent
        # from the locality index. For ownership lookups, admit at most a small
        # bounded set only after the exact current file hash and AST class span
        # verify the graph identity. Unknown graph node types are never treated
        # as class definitions on graph metadata alone.
        if ownership_lookup:
            import ast

            rank_by_id = {
                str(item.get("candidate_id") or ""): index
                for index, item in enumerate(manifest)
            }

            def graph_route_count(item: Dict[str, Any]) -> int:
                graph = item.get("same_scope_graph_evidence")
                graph = graph if isinstance(graph, dict) else {}
                evidence = graph.get("candidate_bound_evidence")
                evidence = evidence if isinstance(evidence, dict) else {}
                wiring = evidence.get("candidate_wiring")
                wiring = wiring if isinstance(wiring, dict) else {}
                paths = wiring.get("incoming_edge_fallback", {}).get("paths", [])
                if not isinstance(paths, list):
                    paths = []
                return sum(
                    1
                    for path in paths if isinstance(path, dict)
                    and path.get("route_direction") == "source_to_candidate"
                    for edge in (path.get("edges") or [])
                    if isinstance(edge, dict)
                    and isinstance(edge.get("metadata"), dict)
                    and edge["metadata"].get("derivation") == "ast_constructor_call"
                )

            graph_definition_rows = [
                item for item in manifest
                if item.get("_manifest_origin") == "navigation_graph"
                and item.get("same_scope_graph_support") is True
                and not item.get("probable_method")
                and ownership_subjects.intersection(
                    str(value).casefold()
                    for value in (
                        list(item.get("matched_query_terms") or [])
                        + list(item.get("matched_query_concepts") or [])
                        + [item.get("probable_class") or "", Path(str(item.get("file") or "")).stem]
                    )
                    if value
                )
                and item.get("candidate_id") not in source_by_id
            ]
            graph_definition_rows.sort(key=lambda item: (
                -len(ownership_subjects.intersection(
                    str(value).casefold()
                    for value in (
                        list(item.get("matched_query_terms") or [])
                        + list(item.get("matched_query_concepts") or [])
                        + [item.get("probable_class") or "", Path(str(item.get("file") or "")).stem]
                    )
                    if value
                )),
                -graph_route_count(item),
                rank_by_id.get(str(item.get("candidate_id") or ""), 10**9),
            ))
            for item in graph_definition_rows[:24]:
                candidate_id = str(item.get("candidate_id") or "")
                graph_row = graph_by_id.get(candidate_id)
                if not candidate_id or not isinstance(graph_row, dict):
                    continue
                pointer = graph_row.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                graph_identity = locality(graph_row)
                manifest_identity = locality(item)
                if graph_identity is None or graph_identity != manifest_identity:
                    continue
                relative = contained_relative_path(root_path, item.get("file") or "")
                span = item.get("line_range")
                span = span if isinstance(span, dict) else {}
                expected_hash = str(item.get("source_sha256") or "")
                # The manifest pointer is a normalized rendering of the exact
                # locality key above. Any raw pointer that exists must agree.
                if (
                    not relative
                    or manifest_identity[0] != root
                    or manifest_identity[1] != relative
                    or manifest_identity[2] != expected_hash
                    or span != {"start": manifest_identity[3], "end": manifest_identity[4]}
                    or (
                        pointer
                        and any(
                            value is not None and value != expected
                            for value, expected in (
                                (pointer.get("workspace_root"), root),
                                (pointer.get("file"), relative),
                                (pointer.get("line_range"), span),
                                (pointer.get("source_sha256"), expected_hash),
                            )
                        )
                    )
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash)
                ):
                    continue
                source_path = (root_path / relative).resolve()
                try:
                    source_path.relative_to(root_path)
                    source_bytes = source_path.read_bytes()
                except (OSError, RuntimeError, ValueError):
                    continue
                if hashlib.sha256(source_bytes).hexdigest() != expected_hash:
                    continue
                try:
                    tree = ast.parse(source_bytes.decode("utf-8"), filename=str(source_path))
                except (UnicodeDecodeError, SyntaxError, ValueError):
                    continue
                expected_name = str(
                    graph_row.get("probable_class")
                    or graph_row.get("class_name")
                    or graph_row.get("symbol_name")
                    or ""
                ).split(".")[-1]
                class_node = next((
                    node for node in ast.walk(tree)
                    if isinstance(node, ast.ClassDef)
                    and node.lineno == span.get("start")
                    and getattr(node, "end_lineno", None) == span.get("end")
                    and (not expected_name or node.name == expected_name)
                ), None)
                if class_node is None:
                    continue
                from pecs_query.query_parser import QueryParser
                from runtime.workspace.source_symbol_index import words

                query_terms = {
                    term.casefold()
                    for term in QueryParser.parse(query).terms
                    for term in words(str(term))
                }
                actual_file_terms = set(words(relative))
                actual_class_terms = set(words(
                    class_node.name, split_acronym_titlecase=True
                ))
                matched_file_terms = query_terms.intersection(actual_file_terms)
                matched_class_terms = query_terms.intersection(actual_class_terms)
                matched_terms = matched_file_terms | matched_class_terms
                if not matched_class_terms:
                    continue
                current = dict(graph_row)
                current.update({
                    "candidate_id": candidate_id,
                    "node_id": candidate_id,
                    "workspace_root": root,
                    "file": relative,
                    "probable_file": relative,
                    "probable_class": class_node.name,
                    "class_name": class_node.name,
                    "probable_method": "",
                    "method_name": "",
                    "symbol_name": class_node.name,
                    "node_type": "class",
                    "candidate_kind": "current_source",
                    "runtime_status": "not_established",
                    "source_match_type": "query_term_overlap",
                    "ownership_component_ast_verified": True,
                    "authority_type": "advisory",
                    "advisory": True,
                    "exact_symbol_matches": [],
                    "matched_query_terms": sorted(matched_terms),
                    "matched_file_terms": sorted(matched_file_terms),
                    "matched_class_terms": sorted(matched_class_terms),
                    "matched_function_terms": [],
                    "source_sha256": expected_hash,
                    "source_index_sha256": expected_hash,
                    "source_pointer": {
                        "schema": "pecs.source_pointer.v1",
                        "workspace_root": root,
                        "file": relative,
                        "line_range": span,
                        "node_id": candidate_id,
                        "source_sha256": expected_hash,
                    },
                })
                source_by_id[candidate_id] = current
                item["node_type"] = "class"
                item["probable_class"] = class_node.name
                item["materialization_state"] = "current_ast_definition_verified"

        eligible = [item for item in manifest if item.get("candidate_id") not in excluded]
        materializable = [item for item in eligible if item.get("candidate_id") in source_by_id]
        offset = max(0, int(recovery_offset or 0))
        limit = manifest_limit
        exact_selector_requested = materialization_ids is not None
        requested_ids = list(dict.fromkeys(
            str(item) for item in (materialization_ids or []) if item
        ))
        materializable_by_id = {str(item.get("candidate_id") or ""): item for item in materializable}
        selective_exact_fallback_ids: List[str] = []
        if not materialize and not exact_selector_requested:
            # Indexed nested children defer broad enrichment. A parser-confirmed
            # exact source-symbol hit is the sole exception: validate that exact
            # current identity through the same bounded manifest path.
            from pecs_query.evidence_contract import (
                contained_relative_path, locality_identity,
            )
            from pecs_query.query_parser import query_file_paths

            explicit_keys = {
                locality_identity(value) for value in explicit_symbols(query)
                if value
            }
            requested_paths = query_file_paths(query)
            explicit_paths = []
            for raw_path in requested_paths:
                path_value = Path(raw_path).expanduser()
                if path_value.is_absolute():
                    try:
                        normalized = path_value.resolve().relative_to(root_path).as_posix()
                    except (OSError, RuntimeError, ValueError):
                        continue
                else:
                    normalized = Path(raw_path).as_posix()
                    while normalized.startswith("./"):
                        normalized = normalized[2:]
                if normalized:
                    explicit_paths.append(normalized)
            exact_rows = [
                item for item in manifest
                if item.get("candidate_id") in materializable_by_id
                and explicit_keys.intersection(
                    locality_identity(value)
                    for value in item.get("exact_symbol_matches", [])
                    if value
                )
            ]
            if requested_paths:
                exact_rows = [
                    item for item in exact_rows
                    if explicit_paths
                    and contained_relative_path(root_path, str(item.get("file") or ""))
                    in explicit_paths
                ]
            else:
                # A symbol-only hit among duplicate physical definitions is
                # ambiguous; do not let manifest order choose a workspace copy.
                identities = {
                    (
                        str(item.get("file") or ""),
                        json.dumps(item.get("line_range") or {}, sort_keys=True),
                        str(item.get("probable_class") or ""),
                        str(item.get("probable_method") or ""),
                    )
                    for item in exact_rows
                }
                if len(identities) != 1:
                    exact_rows = []
            selective_exact_fallback_ids = [
                str(exact_rows[0].get("candidate_id") or "")
            ] if len(exact_rows) == 1 else []
        if exact_selector_requested:
            # Exact identity drill-down: preserve caller order and never silently
            # substitute a different locality when an ID is stale or absent.
            selected_manifest = [materializable_by_id[item_id] for item_id in requested_ids
                                 if item_id in materializable_by_id][:limit]
        elif selective_exact_fallback_ids:
            selected_manifest = [
                materializable_by_id[item_id]
                for item_id in selective_exact_fallback_ids
                if item_id in materializable_by_id
            ][:1]
        elif materialize:
            selected_manifest = materializable[offset:offset + limit]
        else:
            selected_manifest = []
        if not materialize and not (
            selective_exact_fallback_ids
            or (exact_selector_requested and requested_ids)
        ):
            selected_manifest = []

        if materialize and not exact_selector_requested and contextual_requirements:
            reserved_labels: set[str] = set()
            rank_by_id = {
                str(item.get("candidate_id") or ""): index
                for index, item in enumerate(manifest)
            }
            for label in contextual_requirements:
                contextual_row = next((
                    item for item in materializable
                    if label in (item.get("matched_contextual_requirements") or [])
                ), None)
                if contextual_row is None:
                    continue
                contextual_id = str(contextual_row.get("candidate_id") or "")
                selected_ids = {
                    str(item.get("candidate_id") or "")
                    for item in selected_manifest
                }
                if contextual_id not in selected_ids:
                    replacement = next((
                        item for item in reversed(selected_manifest)
                        if all(
                            any(
                                other is not item
                                and prior_label in (
                                    other.get("matched_contextual_requirements") or []
                                )
                                for other in selected_manifest
                            )
                            for prior_label in reserved_labels
                        )
                    ), None)
                    if replacement is None and not reserved_labels and selected_manifest:
                        replacement = selected_manifest[-1]
                    if replacement is not None:
                        selected_manifest.remove(replacement)
                        selected_manifest.append(contextual_row)
                if contextual_id in {
                    str(item.get("candidate_id") or "")
                    for item in selected_manifest
                }:
                    reserved_labels.add(label)
            selected_manifest.sort(key=lambda item: rank_by_id.get(
                str(item.get("candidate_id") or ""), 10**9
            ))

        contextual_candidate_id = None
        if materialize and not exact_selector_requested and limit > 0:
            contextual_rows = [
                item for item in materializable
                if (item.get("source_behavior_evidence") or {}).get("state") == "supported"
                and item.get("same_scope_graph_support") is True
            ]
            if contextual_rows:
                rank_by_id = {
                    str(item.get("candidate_id") or ""): index
                    for index, item in enumerate(manifest)
                }
                contextual_row = min(
                    contextual_rows,
                    key=lambda item: rank_by_id.get(
                        str(item.get("candidate_id") or ""), 10**9
                    ),
                )
                contextual_candidate_id = str(
                    contextual_row.get("candidate_id") or ""
                )
                selected_ids = {
                    str(item.get("candidate_id") or "") for item in selected_manifest
                }
                if contextual_candidate_id and contextual_candidate_id not in selected_ids:
                    if len(selected_manifest) >= limit:
                        selected_manifest.pop()
                    selected_manifest.append(contextual_row)
                    selected_manifest.sort(
                        key=lambda item: rank_by_id.get(
                            str(item.get("candidate_id") or ""), 10**9
                        )
                    )

        reserved_component_id = None
        if (
            materialize and not exact_selector_requested and offset == 0
            and ownership_lookup and manifest_limit > 0
        ):
            def component_subject_matches(item: Dict[str, Any]) -> set[str]:
                return ownership_subjects.intersection(
                    str(value).casefold()
                    for value in (
                        list(item.get("matched_functional_subjects") or [])
                        + list(item.get("matched_query_terms") or [])
                        + list(item.get("matched_query_concepts") or [])
                        + [
                            item.get("probable_class") or "",
                            Path(str(item.get("file") or "")).stem,
                        ]
                    )
                    if value
                )

            def component_route_strength(item: Dict[str, Any]) -> int:
                graph = item.get("same_scope_graph_evidence")
                graph = graph if isinstance(graph, dict) else {}
                evidence = graph.get("candidate_bound_evidence")
                evidence = evidence if isinstance(evidence, dict) else {}
                wiring = evidence.get("candidate_wiring")
                wiring = wiring if isinstance(wiring, dict) else {}
                paths = wiring.get("incoming_edge_fallback", {}).get("paths", [])
                if not isinstance(paths, list):
                    paths = []
                return sum(
                    1
                    for path in paths if isinstance(path, dict)
                    and path.get("route_direction") == "source_to_candidate"
                    for edge in (path.get("edges") or [])
                    if isinstance(edge, dict)
                    and isinstance(edge.get("metadata"), dict)
                    and edge["metadata"].get("derivation") == "ast_constructor_call"
                )

            def supported_component(item: Dict[str, Any]) -> bool:
                method = str(item.get("probable_method") or "")
                component = bool(
                    item.get("probable_class")
                    and not method
                    and str(item.get("node_type") or "").casefold()
                    in {"class", "unknown"}
                    and (
                        item.get("_manifest_origin") == "source_index"
                        or item.get("materialization_state")
                        == "current_ast_definition_verified"
                    )
                )
                path_parts = [
                    part.casefold()
                    for part in str(item.get("file") or "").replace("\\", "/").split("/")
                    if part
                ]
                copied_scope = any(
                    part in {
                        "archive", "archived", "backup", "backups", "beta", "beta 2",
                        "test", "tests", "internal_test_builds", "reports",
                    } or part.endswith(".app")
                    for part in path_parts
                )
                return bool(
                    component
                    and component_subject_matches(item)
                    and item.get("same_scope_graph_support") is True
                    and component_route_strength(item) > 0
                    and item.get("materialization_state") != "stale_or_rejected"
                    and not copied_scope
                )

            component_rows = [
                item for item in materializable if supported_component(item)
            ]
            rank_by_id = {
                str(item.get("candidate_id") or ""): index
                for index, item in enumerate(manifest)
            }
            component_row = min(
                component_rows,
                key=lambda item: (
                    -len(component_subject_matches(item)),
                    -component_route_strength(item),
                    -len(
                        set(item.get("matched_query_concepts") or [])
                        .intersection(str(value).casefold() for value in ownership_subjects)
                    ),
                    rank_by_id.get(str(item.get("candidate_id") or ""), 10**9),
                ),
                default=None,
            )
            if component_row is not None:
                reserved_component_id = str(component_row.get("candidate_id") or "")
                selected_ids = {
                    str(item.get("candidate_id") or "") for item in selected_manifest
                }
                if reserved_component_id not in selected_ids:
                    if len(selected_manifest) >= manifest_limit:
                        selected_manifest.pop()
                    selected_manifest.append(component_row)
                    rank_by_id = {
                        str(item.get("candidate_id") or ""): index
                        for index, item in enumerate(manifest)
                    }
                    selected_manifest.sort(
                        key=lambda item: rank_by_id.get(
                            str(item.get("candidate_id") or ""), 10**9
                        )
                    )

        if materialize and not exact_selector_requested and offset > 0 and limit > 1:
            # Runtime recovery must leave room for exact source matches with
            # independently verified caller routes.
            retained = [
                row["candidate_id"] for row in materializable
                if row.get("same_scope_graph_support") is True
                and set(row.get("exact_symbol_matches", [])) & explicit
            ][:min(3, limit - 1)]
            page_ids = [row["candidate_id"] for row in selected_manifest]
            selected_page_ids = set(list(dict.fromkeys(retained + page_ids))[:limit])
            selected_manifest = [
                row for row in materializable if row["candidate_id"] in selected_page_ids
            ]

        selected_ids = [item["candidate_id"] for item in selected_manifest]
        selected = [dict(source_by_id[item_id]) for item_id in selected_ids
                    if item_id in source_by_id]
        selected.sort(key=lambda item: (
            next((i for i, row in enumerate(selected_manifest) if row["candidate_id"] == str(item.get("candidate_id") or item.get("node_id") or "")), 10**9),
            str(item.get("candidate_id") or item.get("node_id") or ""),
        ))
        manifest_by_id = {
            str(row.get("candidate_id") or ""): row for row in selected_manifest
        }
        for candidate in selected:
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            manifest_row = manifest_by_id.get(candidate_id, {})
            if manifest_row.get("matched_query_terms"):
                candidate["matched_query_terms"] = list(
                    manifest_row["matched_query_terms"]
                )
            if manifest_row.get("matched_query_concepts"):
                candidate["matched_query_concepts"] = list(
                    manifest_row["matched_query_concepts"]
                )
            for evidence_key in (
                "matched_functional_actions", "matched_functional_subjects",
                "matched_contextual_requirements",
            ):
                if manifest_row.get(evidence_key):
                    candidate[evidence_key] = list(manifest_row[evidence_key])
            if isinstance(manifest_row.get("current_source_operation_evidence"), dict):
                candidate["current_source_operation_evidence"] = dict(
                    manifest_row["current_source_operation_evidence"]
                )
            if manifest_row.get("source_behavior_evidence"):
                candidate["source_behavior_evidence"] = dict(
                    manifest_row["source_behavior_evidence"]
                )
            if isinstance(manifest_row.get("historical_locality_hint"), dict):
                candidate["historical_locality_hint"] = dict(
                    manifest_row["historical_locality_hint"]
                )
            if manifest_row.get("matched_context"):
                candidate["matched_context"] = dict(manifest_row["matched_context"])
            route_evidence = manifest_row.get("same_scope_graph_evidence")
            route_evidence = route_evidence if isinstance(route_evidence, dict) else {}
            route_candidate_evidence = route_evidence.get("candidate_bound_evidence")
            route_candidate_evidence = (
                route_candidate_evidence
                if isinstance(route_candidate_evidence, dict) else {}
            )
            route_wiring = route_candidate_evidence.get("candidate_wiring")
            if (
                manifest_row.get("same_scope_graph_support") is True
                and isinstance(route_wiring, dict)
            ):
                existing_evidence = candidate.get("candidate_bound_evidence")
                existing_evidence = (
                    dict(existing_evidence)
                    if isinstance(existing_evidence, dict) else {}
                )
                for evidence_key in (
                    "candidate_node_id", "candidate_wiring",
                    "candidate_wiring_summary", "current_source_preflight",
                    "static_graph_evidence",
                ):
                    if evidence_key in route_candidate_evidence:
                        existing_evidence[evidence_key] = route_candidate_evidence[evidence_key]
                candidate["candidate_bound_evidence"] = existing_evidence
                candidate["same_scope_graph_node_id"] = manifest_row.get(
                    "same_scope_graph_node_id"
                )
                candidate["topology_state"] = "current_source_static_possible_wiring"
        counts = {
            "total": len(manifest),
            "eligible": len(eligible),
            "lightweight_scored": len(manifest),
            "materialized": len(selected),
            "deferred_unvalidated": max(0, len(eligible) - len(selected)),
            "rejected_from_materialization": len(manifest) - len(eligible),
            "materialization_offset": offset,
            "materialization_limit": limit,
            "materialization_enabled": bool(
                materialize or selective_exact_fallback_ids
            ),
            "component_definition_slot_reserved": reserved_component_id,
            "selective_exact_fallback": bool(selective_exact_fallback_ids),
            "materialization_reason": (
                "exact_explicit_source_symbol"
                if selective_exact_fallback_ids else "requested"
                if exact_selector_requested else "bounded_ranked_page"
                if materialize else "deferred"
            ),
            "requested_candidate_ids": requested_ids,
            "materialized_candidate_ids": [item["candidate_id"] for item in selected_manifest
                                            if item["candidate_id"] in {
                                                str(row.get("candidate_id") or row.get("node_id") or "")
                                                for row in selected
                                            }],
        }
        return selected, manifest, counts

    @staticmethod
    def _verified_candidate_code_names(
        projection: Dict[str, Any], target: Dict[str, Any],
        source_range: Dict[str, Any], expected_source_hash: str,
        parse_cache: Optional[Dict[tuple, Any]] = None,
        source_snapshot_cache: Optional[Dict[tuple, Any]] = None,
    ) -> set[str]:
        """Read identifiers from a hash-current AST locality.

        Both caches are owned by one scoring invocation. A caller may reuse an
        immutable per-path source snapshot while scoring a bounded child-source
        result; later selected-candidate materialization rechecks current bytes.
        The parsed definition lookup remains bound to the exact resolved
        root/path/digest.
        """
        if not expected_source_hash:
            return set()
        source_pointer = target.get("source_pointer")
        source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
        root_value = projection.get("workspace_root") or source_pointer.get("workspace_root")
        file_value = target.get("file") or target.get("probable_file")
        if not root_value or not file_value:
            return set()
        try:
            root = Path(str(root_value)).expanduser().resolve()
            from pecs_query.evidence_contract import contained_relative_path
            relative = contained_relative_path(root, file_value)
            if not relative:
                return set()
            path = (root / relative).resolve()
            path.relative_to(root)
        except (OSError, RuntimeError, ValueError, SyntaxError, UnicodeError):
            return set()

        start, end = source_range.get("start"), source_range.get("end")
        method_name = str(target.get("probable_method") or target.get("method_name") or "")
        snapshot_key = (str(root), str(path))
        snapshot = (
            source_snapshot_cache.get(snapshot_key)
            if source_snapshot_cache is not None else None
        )
        if source_snapshot_cache is not None and snapshot_key in source_snapshot_cache:
            if not isinstance(snapshot, tuple) or len(snapshot) != 2:
                return set()
            source_bytes, current_hash = snapshot
        else:
            try:
                source_bytes = path.read_bytes()
                current_hash = hashlib.sha256(source_bytes).hexdigest()
            except (OSError, RuntimeError, ValueError):
                if source_snapshot_cache is not None:
                    source_snapshot_cache[snapshot_key] = None
                return set()
            if source_snapshot_cache is not None:
                source_snapshot_cache[snapshot_key] = (source_bytes, current_hash)
        if current_hash != expected_source_hash:
            return set()

        cache_key = (str(root), str(path), current_hash)
        definitions = parse_cache.get(cache_key) if parse_cache is not None else None
        if definitions is None and (parse_cache is None or cache_key not in parse_cache):
            try:
                tree = ast.parse(source_bytes.decode("utf-8-sig"))
                definitions = {}
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        definition_key = (node.lineno, node.end_lineno, node.name)
                        # Match the former ``next(ast.walk(...))`` behavior if
                        # malformed or transformed ASTs contain duplicate keys.
                        definitions.setdefault(definition_key, node)
            except (OSError, RuntimeError, SyntaxError, UnicodeError, ValueError):
                definitions = None
            if parse_cache is not None:
                # Cache parse failures for this exact verified content too.
                parse_cache[cache_key] = definitions

        selected = None
        if isinstance(definitions, dict):
            if isinstance(start, int) and not isinstance(start, bool) and isinstance(end, int) and not isinstance(end, bool):
                if method_name:
                    selected = definitions.get((start, end, method_name))
                else:
                    selected = next((
                        node for (line_start, line_end, _name), node in definitions.items()
                        if line_start == start and line_end == end
                    ), None)
        if selected is None:
            return set()

        names = set()
        for node in ast.walk(selected):
            if isinstance(node, ast.Name):
                names.add(node.id.casefold())
            elif isinstance(node, ast.Attribute):
                names.add(node.attr.casefold())
            elif isinstance(node, ast.alias):
                names.add(node.name.casefold().split(".", 1)[0])
                if node.asname:
                    names.add(node.asname.casefold())
        return names

    @classmethod
    def _normalize_identity(
        cls,
        model_name: str,
        model_source: str,
        provider: str,
        profile_class: str,
        local_vs_frontier: str,
        reasoning_capability_class: str,
        model_size: str = "",
        context_window: int = 0,
    ) -> Dict[str, Any]:
        normalized = {
            "model_name": str(model_name or "").strip(),
            "model_source": str(model_source or "").strip(),
            "provider": str(provider or "").strip(),
            "profile_class": str(profile_class or "").strip().lower(),
            "local_vs_frontier": str(local_vs_frontier or "").strip().lower(),
            "reasoning_capability_class": str(reasoning_capability_class or "").strip().lower(),
        }

        # Infer missing identity hints from model_size and context_window.
        cloud_providers = {"openai", "anthropic", "azure", "cloud"}
        provider_key = normalized["provider"] or normalized["model_source"]
        is_cloud_frontier = (
            int(context_window or 0) >= 120000 and provider_key in cloud_providers
        )
        if not normalized["profile_class"]:
            if model_size == "small":
                normalized["profile_class"] = "small"
            elif model_size == "medium":
                normalized["profile_class"] = "medium"
            elif model_size == "large" and is_cloud_frontier:
                normalized["profile_class"] = "frontier"
        if not normalized["local_vs_frontier"]:
            cloud_providers = {"openai", "anthropic", "azure", "cloud"}
            provider_key = normalized["provider"] or normalized["model_source"]
            if int(context_window or 0) >= 120000 and provider_key in cloud_providers:
                normalized["local_vs_frontier"] = "frontier"
            else:
                normalized["local_vs_frontier"] = "local"
        if not normalized["reasoning_capability_class"]:
            if normalized["profile_class"] in {"large", "large_local", "frontier_online", "reasoning_frontier", "agentic_frontier"}:
                normalized["reasoning_capability_class"] = "very_high"
            elif normalized["profile_class"] in {"medium", "medium_local"}:
                normalized["reasoning_capability_class"] = "medium"
            else:
                normalized["reasoning_capability_class"] = "low"

        missing_fields = []
        if not normalized["model_name"]:
            missing_fields.append("model_name")
        if not (normalized["model_source"] or normalized["provider"]):
            missing_fields.append("provider_or_source")
        if not normalized["profile_class"]:
            missing_fields.append("profile_class")
        if not normalized["local_vs_frontier"]:
            missing_fields.append("local_vs_frontier")

        unknown_model_identity = bool(missing_fields)
        if not normalized["model_source"]:
            normalized["model_source"] = normalized["provider"]
        if not normalized["provider"]:
            normalized["provider"] = normalized["model_source"]

        if unknown_model_identity:
            if not normalized["profile_class"]:
                normalized["profile_class"] = "unknown"
            if not normalized["local_vs_frontier"]:
                normalized["local_vs_frontier"] = "unknown"
            if not normalized["model_source"]:
                normalized["model_source"] = "unknown"
            if not normalized["provider"]:
                normalized["provider"] = "unknown"

        normalized["missing_fields"] = missing_fields
        normalized["unknown_model_identity"] = unknown_model_identity
        return normalized

    @classmethod
    def _build_canonical_query_envelope(
        cls,
        workspace_root: str,
        query: str,
        model_name: str,
        model_source: str,
        context_window: int,
        provider: str,
        profile_class: str,
        local_vs_frontier: str,
        reasoning_capability_class: str,
        query_source: str,
        capability_bundle: Dict[str, Any],
    ) -> Dict[str, Any]:
        now = datetime.utcnow().isoformat() + "Z"
        workspace_id = hashlib.sha256(str(workspace_root).encode("utf-8")).hexdigest()
        query_id = str(uuid.uuid4())

        projection_profile = capability_bundle.get("projection_profile", {})
        normalized_profile = {
            "profile": projection_profile.get("profile", "small_local"),
            "reasoning_budget": projection_profile.get("reasoning_budget", "low"),
            "exploration_constraints": projection_profile.get("exploration_constraints", "strict"),
            "target_count": int(projection_profile.get("max_related_files", 3) or 3),
            "continuity_depth": "deep" if str(projection_profile.get("capability_class", "")).startswith("frontier") else "balanced",
            "include_advisories": True,
        }

        return {
            "query_id": query_id,
            "consumer": query_source,
            "workspace_id": f"sha256:{workspace_id}",
            "projection_profile": normalized_profile,
            "task_type": "inspection",
            "issue": query,
            "execution_mode": "analysis",
            "constraints": {
                "max_targets": int(projection_profile.get("max_related_files", 3) or 3),
                "max_token_budget": int(projection_profile.get("token_budget", 2000) or 2000),
                "allow_workspace_search": False,
            },
            "timestamp": now,
            "model": model_name or "unknown",
            "metadata": {
                "model_source": model_source or provider or "unknown",
                "profile_class": profile_class,
                "local_vs_frontier": local_vs_frontier,
                "reasoning_capability_class": reasoning_capability_class,
                "query_source": query_source,
            },
            "requested_authority": "strict" if normalized_profile["profile"] in {"small", "execution"} else "balanced" if normalized_profile["profile"] == "medium" else "exploratory",
            "requested_locality": "function",
            "requested_fields": [
                "runtime_targets",
                "authority_breakdown",
                "consulted_artifacts",
                "authority_inputs",
                "influential_artifacts",
            ],
        }

    @staticmethod
    def _build_canonical_response_snapshot(projection: Dict[str, Any]) -> Dict[str, Any]:
        target_refs = []
        target_fields = (
            "file", "probable_file", "probable_class", "probable_method", "class_name",
            "method_name", "node_id", "node_type", "line_range", "source_sha256",
            "projection_source_sha256", "relevance_score", "confidence", "integrity",
            "authority_type", "evidence_type", "evidence_basis",
        )
        for target in projection.get("runtime_targets", []):
            if not isinstance(target, dict):
                continue
            summary = {
                key: target[key] for key in target_fields if key in target
            }
            if isinstance(target.get("candidate_bound_evidence"), dict):
                summary["candidate_bound_evidence_ref"] = {
                    "collection": "runtime_targets",
                    "target_node_id": str(target.get("node_id") or ""),
                    "field": "candidate_bound_evidence",
                }
            target_refs.append(summary)
        return {
            "schema": projection.get("schema"),
            "profile": projection.get("profile"),
            "projection_profile": projection.get("projection_profile"),
            "runtime_targets": target_refs,
            "secondary_neighbors": projection.get("secondary_neighbors", []),
            "consulted_artifacts": projection.get("consulted_artifacts", []),
            "authority_inputs_ref": "authority_inputs",
            "authority_breakdown": projection.get("authority_breakdown", []),
            "influential_artifacts": projection.get("influential_artifacts", []),
            "consumer_decision": projection.get("consumer_decision", {}),
        }

    @staticmethod
    def _candidate_evidence_key(target: Dict[str, Any]) -> tuple:
        line_range = target.get("line_range") if isinstance(target.get("line_range"), dict) else {}
        return (
            str(target.get("file") or target.get("probable_file") or "").replace("\\", "/").strip(),
            str(target.get("node_id") or "").strip(),
            str(target.get("probable_class") or target.get("class_name") or "").strip(),
            str(target.get("probable_method") or target.get("method_name") or "").strip(),
            line_range.get("start"),
            line_range.get("end"),
        )

    @staticmethod
    def _forensic_diagnostic(status: Dict[str, Any]) -> Dict[str, Any]:
        """Disclose the diagnostic append so ``read_only`` is not misread as no-write."""
        return {
            "schema": "pecs.forensic_consultation_status.v1",
            "path": f".pecs/logs/{FORENSIC_LOG_NAME}",
            "persisted": bool(status.get("persisted")),
            "record_bytes": int(status.get("record_bytes") or 0),
            "request_id": str(status.get("request_id") or ""),
            "suppressed": bool(status.get("suppressed")),
            "rejected": bool(status.get("rejected")),
            "reason": str(status.get("reason") or ""),
            "note": (
                "Diagnostic consultation record only; not continuity evidence and "
                "not used for ranking or authority."
            ),
        }

    @staticmethod
    def _compact_conversation_episode_evidence(
        evidence: Dict[str, Any],
        runtime_targets: List[Dict[str, Any]],
        limit: int = 8,
    ) -> Dict[str, Any]:
        """Return a bounded list of episode citation references, not chat bodies."""
        if not isinstance(evidence, dict):
            return {}
        episodes = evidence.get("episodes")
        if not isinstance(episodes, list):
            return evidence
        candidate_episode_refs: Dict[str, str] = {}
        for target in runtime_targets:
            if not isinstance(target, dict):
                continue
            node_id = str(target.get("node_id") or "")
            candidate_evidence = target.get("candidate_bound_evidence")
            history = (
                candidate_evidence.get("historical_evidence")
                if isinstance(candidate_evidence, dict)
                else None
            )
            candidate_episodes = (
                history.get("episodes", []) if isinstance(history, dict) else []
            )
            for candidate_episode in candidate_episodes:
                if isinstance(candidate_episode, dict) and candidate_episode.get("episode_id"):
                    candidate_episode_refs[str(candidate_episode["episode_id"])] = node_id
        compacted = []
        referenced_count = 0
        for episode in episodes[:limit]:
            if not isinstance(episode, dict):
                continue
            events = episode.get("events", [])
            first_event = next((item for item in events if isinstance(item, dict)), {})
            episode_id = str(episode.get("episode_id") or "")
            target_node_id = candidate_episode_refs.get(episode_id)
            compact_episode = {
                "episode_id": episode.get("episode_id"),
                "thread_id": episode.get("thread_id"),
                "causality_assessment": episode.get("causality_assessment"),
                "reaction_attribution": episode.get("reaction_attribution"),
                "thread_coverage": episode.get("thread_coverage"),
                "body_omitted": True,
            }
            associations = []
            for target in runtime_targets:
                if not isinstance(target, dict):
                    continue
                node_id = str(target.get("node_id") or "")
                candidate_evidence = target.get("candidate_bound_evidence")
                history = (
                    candidate_evidence.get("historical_evidence")
                    if isinstance(candidate_evidence, dict) else None
                )
                history = history if isinstance(history, dict) else {}
                inferred_episodes = history.get("inferred_episode_associations", [])
                for association in inferred_episodes if isinstance(inferred_episodes, list) else []:
                    if not isinstance(association, dict) or association.get("episode_id") != episode_id:
                        continue
                    if any(
                        item.get("candidate_node_id") == node_id
                        for item in associations if isinstance(item, dict)
                    ):
                        continue
                    associations.append({
                        key: association.get(key)
                        for key in (
                            "association_type", "association_state", "direct_reference_kinds",
                            "matched_candidate_anchors", "matched_query_anchors",
                            "matched_action_concepts", "supporting_roles",
                            "episode_context_ref", "uncertainty",
                        )
                        if key in association
                    } | {"candidate_node_id": node_id})
            if associations:
                compact_episode["candidate_associations"] = associations[:4]
            pairing = episode.get("pairing")
            if isinstance(pairing, dict):
                compact_episode["pairing"] = {
                    key: pairing[key]
                    for key in (
                        "query_similarity", "pair_similarity", "pairing_basis",
                        "subject_transition", "subject_similarity_to_prior_user_turn",
                    )
                    if key in pairing
                }
            candidate_binding = episode.get("candidate_binding")
            if isinstance(candidate_binding, dict):
                compact_episode["candidate_binding"] = {
                    key: candidate_binding[key]
                    for key in (
                        "state", "object_ids", "revision_state", "object_revisions",
                        "semantic_similarity_is_not_locality_attribution",
                    )
                    if key in candidate_binding
                }
            user_event = next((
                event for event in events
                if isinstance(event, dict) and event.get("role") == "user"
            ), {})
            user_pointer = user_event.get("source_pointer")
            if isinstance(user_pointer, dict):
                compact_episode["user_source_pointer"] = {
                    **user_pointer,
                    "role": str(user_event.get("role") or "user"),
                }
            reaction_signals = episode.get("reaction_signals")
            reaction_signals = reaction_signals if isinstance(reaction_signals, list) else []
            compact_episode["reaction_signals"] = [
                {
                    key: signal[key]
                    for key in ("type", "basis", "matched_phrases", "source_reported",
                                "independent_verification")
                    if key in signal
                }
                for signal in reaction_signals[:4]
                if isinstance(signal, dict)
            ]
            progress_cues = episode.get("progress_cues")
            progress_cues = progress_cues if isinstance(progress_cues, list) else []
            compact_episode["progress_cues"] = [
                {
                    key: cue[key]
                    for key in ("type", "basis", "matched_phrases", "source_reported",
                                "independent_verification")
                    if key in cue
                }
                for cue in progress_cues[:4]
                if isinstance(cue, dict)
            ]
            reaction_dimensions = episode.get("reaction_dimensions")
            reaction_dimensions = (
                reaction_dimensions.get("dimensions", [])
                if isinstance(reaction_dimensions, dict)
                else reaction_dimensions if isinstance(reaction_dimensions, list) else []
            )
            compact_episode["reaction_dimensions"] = [
                {
                    key: dimension[key]
                    for key in ("quality", "polarity", "target", "basis", "source_term",
                                "source_reported", "causal_attribution")
                    if key in dimension
                }
                for dimension in reaction_dimensions[:4]
                if isinstance(dimension, dict)
            ]
            # Reaction dimensions carry the compact adjective/polarity signal.
            # Keep the richer qualifier block candidate-bound, where it is
            # selectively retrievable, instead of repeating it in every view.
            if target_node_id:
                referenced_count += 1
                compact_episode["detail_ref"] = {
                    "collection": "runtime_targets",
                    "target_node_id": target_node_id,
                    "field": "candidate_bound_evidence.historical_evidence.episodes",
                    "episode_id": episode_id,
                }
            else:
                compact_episode["source_pointers"] = [
                    {
                        **item.get("source_pointer"),
                        **({"role": item["role"]} if item.get("role") else {}),
                    }
                    for item in events[:2]
                    if isinstance(item, dict) and isinstance(item.get("source_pointer"), dict)
                ]
                first_pointer = first_event.get("source_pointer")
                if not isinstance(first_pointer, dict):
                    first_pointer = {}
                compact_episode["detail_ref"] = {
                    "artifact": ".pecs/continuity/conversation_history_index.json",
                    "thread_id": episode.get("thread_id"),
                    "message_id": first_pointer.get("message_id"),
                    "event_id": first_pointer.get("event_id"),
                }
            compacted.append(compact_episode)
        compact = dict(evidence)
        compact["episodes"] = compacted
        compact["returned_episode_count"] = len(compacted)
        compact["episodes_truncated"] = len(episodes) > len(compacted)
        compact["full_episode_candidate_count"] = len(episodes)
        compact["episode_bodies_omitted"] = True
        compact["episode_bodies_referenced"] = referenced_count
        compact["episode_body_reference"] = (
            "runtime_targets[].candidate_bound_evidence.historical_evidence.episodes"
        )
        return compact

    @staticmethod
    def _compact_history_lookup(history: Dict[str, Any]) -> Dict[str, Any]:
        """Keep message provenance in ordinary responses; text remains drill-down only."""
        compact = dict(history)
        events = history.get("events", [])
        compact["events"] = [
            {
                key: event.get(key)
                for key in (
                    "source", "role", "thread_id", "turn_id", "message_id",
                    "event_id", "ts", "sha256", "text_sha256",
                )
                if key in event
            }
            | {
                "text_omitted": True,
                "detail_ref": {
                    "artifact": ".pecs/continuity/conversation_history_index.json",
                    "thread_id": event.get("thread_id"),
                    "turn_id": event.get("turn_id"),
                    "message_id": event.get("message_id"),
                    "event_id": event.get("event_id"),
                },
            }
            for event in events[:8]
            if isinstance(event, dict)
        ]
        compact["returned_message_count"] = len(compact["events"])
        compact["messages_truncated"] = len(events) > len(compact["events"])
        return compact

    @staticmethod
    def _compact_episode_chain(chain: Dict[str, Any], limit: int = 8) -> Dict[str, Any]:
        episode_ids = list(chain.get("episode_ids", []))
        selected_ids = set(episode_ids[:limit])
        all_edges = chain.get("edges", [])
        edges = []
        if isinstance(all_edges, list):
            for edge in all_edges:
                if not isinstance(edge, dict):
                    continue
                if edge.get("from_episode_id") not in selected_ids:
                    continue
                to_episode_id = edge.get("to_episode_id")
                if to_episode_id is not None and to_episode_id not in selected_ids:
                    continue
                edges.append(edge)
        traversal = chain.get("traversal", {})
        traversal = traversal if isinstance(traversal, dict) else {}
        returned_edges = edges[:16]
        full_edge_count = int(traversal.get("edge_count", len(all_edges)))
        traversal_completed = bool(traversal.get("completed", True))
        return {
            "schema": chain.get("schema"),
            "episode_ids": episode_ids[:limit],
            "edges": returned_edges,
            "full_episode_count": len(episode_ids),
            "full_edge_count": full_edge_count,
            "traversal_completed": traversal_completed,
            "traversal_completed_before_bounded_rendering": traversal_completed,
            "total_relevant_episodes_traversed": int(
                traversal.get("episode_count", len(episode_ids))
            ),
            "total_episode_pairs_traversed": int(
                traversal.get(
                    "episode_pair_count",
                    len(episode_ids) * (len(episode_ids) - 1) // 2,
                )
            ),
            "total_edges_traversed": full_edge_count,
            "returned_episode_count": min(len(episode_ids), limit),
            "returned_edge_count": len(returned_edges),
            "bounds": {
                "episodes": limit,
                "edges": 16,
                "semantic_neighbors_per_episode": (
                    chain.get("semantic_selection", {}).get("max_neighbors_per_episode")
                    if isinstance(chain.get("semantic_selection"), dict)
                    else None
                ),
            },
            "semantic_selection": (
                dict(chain["semantic_selection"])
                if isinstance(chain.get("semantic_selection"), dict)
                else {}
            ),
            "unresolved_links": chain.get("unresolved_links", [])[:16],
            "full_unresolved_link_count": len(chain.get("unresolved_links", [])),
            "unresolved_links_truncated": len(chain.get("unresolved_links", [])) > 16,
            "truncated": (
                len(episode_ids) > limit
                or full_edge_count > 16
                or len(edges) > 16
            ),
            "detail_ref": ".pecs/continuity/conversation_history_index.json",
            "unresolved_identity_policy": chain.get("unresolved_identity_policy"),
        }

    @staticmethod
    def _compact_candidate_bound_evidence(
        evidence: Any, node_id: str, collection: str = "runtime_targets"
    ) -> Any:
        if not isinstance(evidence, dict):
            return evidence
        compact = {
            key: evidence[key]
            for key in (
                "candidate_bound_path", "candidate_wiring_summary",
                "matched_query_terms", "unmatched_query_terms", "unavailable_evidence",
                "optional_authority", "evidence_coverage", "contradictions",
                "source_binding",
                "optional_evidence",
            )
            if key in evidence
        }
        raw_wiring = evidence.get("candidate_wiring")
        if isinstance(raw_wiring, dict):
            wiring_summary = evidence.get("candidate_wiring_summary")
            wiring_summary = wiring_summary if isinstance(wiring_summary, dict) else {}
            compact_wiring = {
                key: raw_wiring[key]
                for key in (
                    "schema", "candidate_node_id", "state", "interpretation",
                    "runtime_observation", "producer_anchor_count",
                    "producer_anchors_truncated", "omitted_producer_anchor_count",
                    "limits",
                )
                if key in raw_wiring
            }
            raw_paths = raw_wiring.get("paths")
            raw_paths = raw_paths if isinstance(raw_paths, list) else []
            useful_paths = [
                path for path in raw_paths
                if isinstance(path, dict) and (
                    path.get("edge_count", len(path.get("edges", []) or []))
                    or path.get("state") != "unavailable_same_node_no_edge"
                )
            ]
            if useful_paths:
                compact_wiring["paths"] = useful_paths
            elif raw_paths:
                path = raw_paths[0]
                compact_wiring["paths"] = [{
                    key: path[key]
                    for key in (
                        "candidate_node_id", "producer_node_id", "state",
                        "unavailable_reason", "node_source_detail_ref",
                        "edge_count", "runtime_observation",
                    )
                    if key in path
                }]
            fallback = raw_wiring.get("incoming_edge_fallback")
            fallback_paths = fallback.get("paths") if isinstance(fallback, dict) else None
            if isinstance(fallback_paths, list) and fallback_paths:
                compact_wiring["incoming_edge_fallback"] = fallback
            compact["candidate_wiring"] = compact_wiring
        wiring = evidence.get("candidate_wiring")
        if isinstance(wiring, dict):
            wiring_summary = evidence.get("candidate_wiring_summary")
            wiring_summary = wiring_summary if isinstance(wiring_summary, dict) else {}
            compact_wiring = {
                key: wiring[key]
                for key in (
                    "schema", "candidate_node_id", "state", "interpretation",
                    "runtime_observation", "producer_anchor_count",
                    "producer_anchors_truncated", "omitted_producer_anchor_count",
                    "limits",
                )
                if key in wiring
            }
            # Summary and detail repeat the aggregate unavailable states. Keep
            # the detailed candidate-bound route only when an actual edge exists;
            # for zero-edge same-node diagnostics the node source detail handle
            # plus the aggregate summary preserves the reason without duplicating
            # a second copy of the same diagnostic object.
            path_rows = wiring.get("paths") if isinstance(wiring.get("paths"), list) else []
            informative_paths = [
                row for row in path_rows
                if isinstance(row, dict) and (
                    row.get("edge_count", len(row.get("edges", []) or []))
                    or row.get("state") not in {"unavailable_same_node_no_edge"}
                )
            ]
            if informative_paths:
                compact_wiring["paths"] = informative_paths
            elif path_rows:
                compact_wiring["paths"] = [{
                    key: value for key, value in path_rows[0].items()
                    if key in {
                        "candidate_node_id", "producer_node_id", "state",
                        "unavailable_reason", "node_source_detail_ref",
                        "edge_count", "runtime_observation",
                    }
                }]
            fallback = wiring.get("incoming_edge_fallback")
            fallback_paths = fallback.get("paths") if isinstance(fallback, dict) else None
            if isinstance(fallback_paths, list) and fallback_paths:
                compact_wiring["incoming_edge_fallback"] = fallback
            compact["candidate_wiring"] = compact_wiring
        compact["clusters"] = []
        for cluster in evidence.get("clusters", [])[:3]:
            if not isinstance(cluster, dict):
                continue
            cluster_summary = {
                key: cluster[key]
                for key in ("cluster_id", "cluster_correlation_score", "node_correlation_score")
                if key in cluster
            }
            artifact_refs = set()
            for contribution in cluster.get("contributions", []) or []:
                if not isinstance(contribution, dict):
                    continue
                references = contribution.get("evidence_artifact_refs")
                if isinstance(references, list):
                    artifact_refs.update(
                        value for value in references
                        if isinstance(value, str) and value
                    )
            if artifact_refs:
                cluster_summary["evidence_artifact_refs"] = sorted(artifact_refs)[:6]
            compact["clusters"].append(cluster_summary)
        provenance = evidence.get("source_provenance")
        if isinstance(provenance, dict):
            source_objects = provenance.get("source_objects")
            source_objects = source_objects if isinstance(source_objects, dict) else {}
            source_record = source_objects.get(node_id)
            if isinstance(source_record, dict):
                compact["source_provenance"] = {
                    "source_objects": {
                        node_id: {
                            key: source_record.get(key)
                            for key in (
                                "state", "node_id", "node_type", "source_file",
                                "class_name", "method_name", "source_range",
                                "current_source_sha256", "indexed_source_sha256",
                                "source_currentness", "workspace_root",
                                "source_relative_path", "source_binding",
                            )
                            if key in source_record
                        }
                    }
                }
        runtime_evidence = evidence.get("runtime_evidence")
        if isinstance(runtime_evidence, dict):
            compact["runtime_evidence"] = {
                "state": runtime_evidence.get("state", "unknown"),
                "detail_ref": {
                    "artifact": ".pecs/continuity/runtime_topology_snapshots/latest_snapshot.json",
                    "node_id": node_id,
                },
            }
        activation = evidence.get("runtime_activation_context")
        if isinstance(activation, dict):
            compact_activation = {
                "state": activation.get("state", "unknown"),
                "application_runtime_confirmation": activation.get(
                    "application_runtime_confirmation", "not_established"
                ),
            }
            for count_key in ("record_count", "invalid_record_count"):
                count = activation.get(count_key)
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                    compact_activation[count_key] = count
            pointer = activation.get("source_pointer")
            if isinstance(pointer, dict):
                safe_pointer = {
                    key: pointer[key]
                    for key in ("artifact", "artifact_sha256")
                    if isinstance(pointer.get(key), str) and pointer[key]
                }
                if safe_pointer:
                    compact_activation["source_pointer"] = safe_pointer
            compact["runtime_activation_context"] = compact_activation
        access = evidence.get("locality_access")
        if isinstance(access, dict):
            compact["locality_access"] = {
                key: access.get(key)
                for key in (
                    "state", "reason", "candidate_range", "candidate_symbol",
                    "lookback_days", "exact_record_count", "file_record_count",
                )
                if key in access
            }
            for name in ("records", "file_level_records"):
                compact["locality_access"][name] = [
                    {
                        key: record.get(key)
                        for key in (
                            "artifact", "event_id", "source", "signal",
                            "producer",
                            "observed_at", "file", "line_range",
                            "source_sha256", "file_mtime_ns",
                            "file_modified_at", "age_days", "attribution",
                        )
                        if key in record
                    }
                    for record in access.get(name, [])[:2]
                    if isinstance(record, dict)
                ]
        edit_recency = evidence.get("edit_recency")
        if isinstance(edit_recency, dict):
            compact["edit_recency"] = {
                key: edit_recency.get(key)
                for key in ("state", "reason", "lookback_days")
                if key in edit_recency
            }
            records = edit_recency.get("records")
            compact["edit_recency"]["records"] = [
                {
                    key: record.get(key)
                    for key in (
                        "artifact", "event_id", "file", "source_sha256",
                        "before_sha256", "after_sha256", "observed_at",
                        "line_range", "symbol", "age_days", "scope",
                    )
                    if key in record
                }
                for record in (records if isinstance(records, list) else [])[:2]
                if isinstance(record, dict)
            ]
            file_mtime = edit_recency.get("file_mtime")
            if isinstance(file_mtime, dict):
                compact["edit_recency"]["file_mtime"] = {
                    key: file_mtime.get(key)
                    for key in (
                        "artifact", "file", "source_sha256", "file_mtime_ns",
                        "file_modified_at", "age_days", "scope", "attribution",
                    )
                    if key in file_mtime
                }
        history = evidence.get("historical_evidence")
        if isinstance(history, dict):
            compact["historical_evidence"] = {
                key: history.get(key)
                for key in ("state", "reason", "total_record_count", "truncated",
                            "episode_count", "episodes_truncated",
                            "association_note",
                            "inferred_episode_association_state",
                            "inferred_episode_association_count",
                            "inferred_episode_associations_truncated")
                if key in history
            }
            compact["historical_evidence"]["records"] = [
                {
                    key: record.get(key)
                    for key in ("source", "role", "candidate_node_id",
                                "thread_id", "turn_id", "message_id",
                                "event_id", "timestamp", "source_pointer",
                                "independent_verification",
                                "source_reported_outcome", "code_revision_state",
                                "source_code_sha256", "current_source_sha256",
                                "superseded_by", "association_type",
                                "association", "relationship", "evidence_kind")
                    if key in record
                }
                for record in history.get("records", [])[:4]
                if isinstance(record, dict)
            ]
            compact["historical_evidence"]["episodes"] = [
                {
                    **{
                        key: episode.get(key)
                        for key in ("episode_id", "causality_assessment",
                                    "reaction_attribution", "thread_coverage",
                                    "source_pointers", "association_type", "association",
                                    "relationship", "evidence_kind")
                        if key in episode
                    },
                    **(
                        {
                            "candidate_binding": {
                                key: episode["candidate_binding"].get(key)
                                for key in (
                                    "state", "object_ids", "revision_state",
                                    "object_revisions",
                                    "semantic_similarity_is_not_locality_attribution",
                                )
                                if key in episode["candidate_binding"]
                            }
                        }
                        if isinstance(episode.get("candidate_binding"), dict)
                        else {}
                    ),
                    "reaction_signals": [
                        {
                            key: signal.get(key)
                            for key in ("type", "basis", "source_reported",
                                        "independent_verification")
                            if key in signal
                        }
                        for signal in episode.get("reaction_signals", [])[:4]
                        if isinstance(signal, dict)
                    ],
                    "progress_cues": [
                        {
                            key: cue.get(key)
                            for key in ("type", "basis", "source_reported",
                                        "independent_verification")
                            if key in cue
                        }
                        for cue in episode.get("progress_cues", [])[:4]
                        if isinstance(cue, dict)
                    ],
                    "reaction_dimensions": [
                        {
                            key: dimension.get(key)
                            for key in ("quality", "polarity", "target", "basis",
                                        "source_reported", "causal_attribution")
                            if key in dimension
                        }
                        for dimension in episode.get("reaction_dimensions", [])[:4]
                        if isinstance(dimension, dict)
                    ],
                    "quality_qualifiers": episode.get("quality_qualifiers", {}),
                    "typed_evidence_events": episode.get(
                        "typed_evidence_events", []
                    )[:3],
                    "subject_transition": episode.get("subject_transition"),
                }
                for episode in history.get("episodes", [])[:4]
                if isinstance(episode, dict)
            ]
            compact["historical_evidence"]["inferred_episode_associations"] = [
                {
                    key: association.get(key)
                    for key in (
                        "episode_id", "association_type", "association_state",
                        "direct_reference_kinds", "matched_candidate_anchors",
                        "matched_query_anchors", "matched_action_concepts",
                        "query_action_concepts", "supporting_roles", "source_pointers",
                        "episode_context_ref", "reported_outcome", "claim_status",
                        "outcome_scope", "attempt_episode_id", "attempt_episode_ref",
                        "edit_event_id", "edit_path", "edit_symbol", "edit_line_range",
                        "edit_source_pointer", "edit_drill_down", "subject_transition",
                        "subject_similarity_to_prior_user_turn", "query_similarity",
                        "typed_evidence_events",
                        "identity", "implementation_causality",
                        "independent_verification", "uncertainty",
                    )
                    if key in association
                }
                for association in history.get("inferred_episode_associations", [])[:4]
                if isinstance(association, dict)
            ]
        compact["detail_ref"] = {
            "collection": collection,
            "target_node_id": node_id,
            "field": "candidate_bound_evidence",
            "detail": "PECS consultation provenance and cited source records",
        }
        return compact

    @classmethod
    def _compact_runtime_targets(
        cls, targets: List[Dict[str, Any]], collection: str = "runtime_targets"
    ) -> None:
        for target in targets:
            if isinstance(target, dict) and isinstance(
                target.get("candidate_bound_evidence"), dict
            ):
                target["candidate_bound_evidence"] = cls._compact_candidate_bound_evidence(
                    target["candidate_bound_evidence"],
                    str(target.get("node_id") or ""),
                    collection,
                )

    @classmethod
    def _apply_candidate_evidence_scores(
        cls,
        projection: Dict[str, Any],
        *,
        source_snapshot_cache: Optional[Dict[tuple, Any]] = None,
    ) -> None:
        """Attach a within-query evidence count; never use it as an acceptance gate."""
        # This cache is intentionally local to one scoring call. The helper still
        # rereads and hashes each candidate's physical source before a cache hit;
        # a changed digest or a different physical copy cannot reuse old AST data.
        source_parse_cache: Dict[tuple, Any] = {}
        canonical_query = projection.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        query_text = str(canonical_query.get("issue") or "")
        acronym_compounds: Dict[str, List[str]] = {}
        if query_text:
            from pecs_query.query_parser import QueryParser
            from pecs_query.evidence_contract import identity, query_term_groups
            parsed_query = QueryParser.parse(query_text)
            query_groups = query_term_groups(
                parsed_query.terms, atomic_acronym_compounds=True
            )
            acronym_compounds = parsed_query.acronym_compounds
        else:
            query_groups = []
            from pecs_query.evidence_contract import identity

        def cite(value: Any) -> Dict[str, Any]:
            if not isinstance(value, dict):
                return {}
            return {
                key: value[key]
                for key in (
                    "artifact", "artifact_sha256", "file", "line_range",
                    "source_sha256", "thread_id", "turn_id", "message_id",
                    "event_id", "observation_id", "record_id", "text_sha256",
                    "before_sha256", "after_sha256", "source", "signal",
                    "age_days", "scope", "attribution", "file_mtime_ns",
                    "file_modified_at",
                )
                if value.get(key) not in (None, "")
            }

        def current_locality_key(target: Dict[str, Any]):
            """Identity for a current, exact physical AST locality."""
            node_id = str(target.get("node_id") or target.get("candidate_id") or "")
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            provenance = evidence.get("source_provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            source_objects = provenance.get("source_objects")
            source_objects = source_objects if isinstance(source_objects, dict) else {}
            source = source_objects.get(node_id)
            source = source if isinstance(source, dict) else {}
            pointer = target.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            source_hash = str(
                target.get("source_sha256")
                or target.get("projection_source_sha256")
                or pointer.get("source_sha256")
                or ""
            )
            source_range = source.get("source_range")
            if not isinstance(source_range, dict):
                source_range = target.get("line_range")
            line_range = target.get("line_range")
            current_hash = str(source.get("current_source_sha256") or "")
            indexed_hash = str(source.get("indexed_source_sha256") or "")
            if (
                source.get("source_currentness") == "matches_indexed_source"
                and current_hash
                and current_hash == indexed_hash == source_hash
                and isinstance(source_range, dict)
            ):
                line_range = source_range
            current = bool(
                (target.get("integrity") == "pass"
                 or target.get("source_currentness") == "observed_current_at_consultation")
                and source_hash
                and pointer.get("source_sha256", source_hash) == source_hash
                and isinstance(line_range, dict)
                and isinstance(source_range, dict)
                and source_range == line_range
            )
            if not current:
                return None
            start, end = line_range.get("start"), line_range.get("end")
            if (
                not isinstance(start, int) or isinstance(start, bool)
                or not isinstance(end, int) or isinstance(end, bool)
                or start < 1 or end < start
            ):
                return None
            file_path = str(target.get("file") or target.get("probable_file") or "")
            from pecs_query.evidence_contract import contained_relative_path
            projection_root = str(projection.get("workspace_root") or "")
            pointer_root = str(pointer.get("workspace_root") or "")
            if projection_root and pointer_root:
                try:
                    if Path(projection_root).resolve() != Path(pointer_root).resolve():
                        return None
                except (OSError, RuntimeError, ValueError):
                    return None
            workspace_root = projection_root or pointer_root
            if workspace_root:
                root_key = str(Path(workspace_root).resolve())
                normalized_path = contained_relative_path(Path(root_key), file_path)
                if not normalized_path:
                    return None
            else:
                # Some legacy in-memory scoring fixtures omit an explicit root.
                # Keep that match local to this projection, require a safe
                # relative path, and never use it for manifest graph authority.
                raw_path = Path(file_path.replace("\\", "/"))
                if raw_path.is_absolute() or ".." in raw_path.parts:
                    return None
                root_key = "projection_scope_unstated"
                normalized_path = raw_path.as_posix()
            class_name = str(target.get("probable_class") or target.get("class_name") or "")
            method_name = str(
                target.get("probable_method") or target.get("method_name")
                or target.get("resolved_symbol") or ""
            )
            if not file_path or not (class_name or method_name):
                return None
            return (
                root_key, normalized_path, source_hash,
                start, end, class_name, method_name
            )

        def available_static_topology_citations(
            target: Dict[str, Any], node_id: str
        ) -> List[Dict[str, Any]]:
            """Cite static coverage for this exact current locality.

            These citations support a static-topology score only. They never
            establish a callable route or observed execution; manifest wiring
            uses the stricter candidate-bound directed-edge validator above.
            """
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            coverage = evidence.get("evidence_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            static = coverage.get("static_topology")
            static = static if isinstance(static, dict) else {}
            try:
                contribution_count = int(static.get("contribution_count") or 0)
            except (TypeError, ValueError):
                contribution_count = 0
            if static.get("state") != "available" or contribution_count <= 0:
                return []
            citations = []
            for cluster in evidence.get("clusters", []) or []:
                if not isinstance(cluster, dict):
                    continue
                cluster_id = str(cluster.get("cluster_id") or "")
                refs = cluster.get("evidence_artifact_refs")
                refs = list(refs) if isinstance(refs, list) else []
                for contribution in cluster.get("contributions", []) or []:
                    if isinstance(contribution, dict):
                        contribution_refs = contribution.get("evidence_artifact_refs")
                        if isinstance(contribution_refs, list):
                            refs.extend(contribution_refs)
                for artifact in refs:
                    if not isinstance(artifact, str) or not artifact:
                        continue
                    citation = {"artifact": artifact, "node_id": node_id}
                    if cluster_id:
                        citation["cluster_id"] = cluster_id
                    citations.append(citation)
            unique = []
            seen = set()
            for citation in citations:
                marker = json.dumps(citation, sort_keys=True, separators=(",", ":"))
                if marker not in seen:
                    seen.add(marker)
                    unique.append(citation)
            return unique[:3]

        # A source-index candidate and a topology candidate can be two records
        # for the same physical locality. Correlate only an exact current path,
        # SHA-256, AST range, class, and function match; history/outcomes are
        # deliberately excluded because their candidate IDs remain authoritative.
        static_by_locality: Dict[tuple, Dict[str, Any]] = {}
        ambiguous_localities = set()
        for runtime_target in projection.get("runtime_targets", []) or []:
            if not isinstance(runtime_target, dict):
                continue
            runtime_node_id = str(
                runtime_target.get("node_id") or runtime_target.get("candidate_id") or ""
            )
            locality_key = current_locality_key(runtime_target)
            citations = available_static_topology_citations(runtime_target, runtime_node_id)
            if not locality_key or not runtime_node_id or not citations:
                continue
            previous = static_by_locality.get(locality_key)
            if previous and previous.get("node_id") != runtime_node_id:
                ambiguous_localities.add(locality_key)
                continue
            if previous:
                previous["citations"].extend(citations)
            else:
                static_by_locality[locality_key] = {
                    "node_id": runtime_node_id,
                    "citations": list(citations),
                }
        for locality_key in ambiguous_localities:
            static_by_locality.pop(locality_key, None)
        for match in static_by_locality.values():
            unique = []
            seen = set()
            for citation in match["citations"]:
                marker = json.dumps(citation, sort_keys=True, separators=(",", ":"))
                if marker not in seen:
                    seen.add(marker)
                    unique.append(citation)
            match["citations"] = unique[:3]

        ranked: Dict[str, tuple] = {}
        for collection in ("runtime_targets", "source_candidates"):
            values = projection.get(collection, [])
            if not isinstance(values, list):
                continue
            for target in values:
                if not isinstance(target, dict):
                    continue
                node_id = str(target.get("node_id") or target.get("candidate_id") or "")
                evidence = target.get("candidate_bound_evidence")
                evidence = evidence if isinstance(evidence, dict) else {}
                coverage = evidence.get("evidence_coverage")
                coverage = coverage if isinstance(coverage, dict) else {}
                provenance = evidence.get("source_provenance")
                provenance = provenance if isinstance(provenance, dict) else {}
                source_objects = provenance.get("source_objects")
                source_objects = source_objects if isinstance(source_objects, dict) else {}
                source = source_objects.get(node_id)
                source = source if isinstance(source, dict) else {}

                source_pointer = target.get("source_pointer")
                source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
                source_hash = str(
                    target.get("source_sha256")
                    or target.get("projection_source_sha256")
                    or source_pointer.get("source_sha256")
                    or ""
                )
                source_range = (
                    source.get("source_range")
                    if isinstance(source.get("source_range"), dict)
                    else target.get("line_range")
                )
                line_range = target.get("line_range")
                current_hash = str(source.get("current_source_sha256") or "")
                indexed_hash = str(source.get("indexed_source_sha256") or "")
                provenance_range_is_current = bool(
                    isinstance(source_range, dict)
                    and source.get("source_currentness") == "matches_indexed_source"
                    and current_hash
                    and current_hash == indexed_hash == source_hash
                    and isinstance(source_range.get("start"), int)
                    and not isinstance(source_range.get("start"), bool)
                    and isinstance(source_range.get("end"), int)
                    and not isinstance(source_range.get("end"), bool)
                    and source_range["start"] >= 1
                    and source_range["end"] >= source_range["start"]
                )
                if provenance_range_is_current:
                    # A stale graph node can carry a whole-file span for a
                    # nested function. Its hash-current AST provenance is the
                    # precise current locality and must drive evidence scoring.
                    line_range = source_range
                current_source = bool(
                    (
                        target.get("integrity") == "pass"
                        or target.get("source_currentness") == "observed_current_at_consultation"
                    )
                    and source_hash
                    and source_pointer.get("source_sha256", source_hash) == source_hash
                    and isinstance(line_range, dict)
                    and isinstance(source_range, dict)
                    and source_range == line_range
                )
                exact_locality_topology = None
                if current_source:
                    exact_locality_topology = static_by_locality.get(
                        current_locality_key(target)
                    )
                raw_terms = (
                    target.get("matched_query_terms")
                    or evidence.get("matched_query_terms")
                    or []
                )
                matched_terms = sorted({
                    str(term).casefold() for term in raw_terms
                    if isinstance(term, str) and term
                })
                if query_groups:
                    matched_concepts = sorted(
                        label for label, aliases in query_groups
                        if aliases.intersection(matched_terms)
                    )
                else:
                    matched_concepts = list(matched_terms)

                candidate_symbol_names = [
                    target.get("symbol_name"), target.get("resolved_symbol"),
                    target.get("probable_class"), target.get("probable_method"),
                    target.get("class_name"), target.get("method_name"),
                ]
                if node_id.startswith("PECS_ID:"):
                    # Nested candidates may be named by their immediate
                    # helper only. Preserve exact enclosing class/function
                    # context from the qualified PECS object identity so a
                    # specific technology term in the verified owner path is
                    # not lost when scoring that nested helper.
                    candidate_symbol_names.append(node_id.split(":", 1)[1])
                code_names = cls._verified_candidate_code_names(
                    projection, target, line_range, source_hash,
                    parse_cache=source_parse_cache,
                    source_snapshot_cache=source_snapshot_cache,
                ) if current_source else set()
                candidate_name_words = set()
                for name in candidate_symbol_names:
                    candidate_name_words.update(
                        re.findall(r"[a-z][a-z0-9]*", re.sub(
                            r"([a-z0-9])([A-Z])", r"\1 \2", str(name or "")
                        ).casefold())
                    )
                code_words = set()
                for name in code_names:
                    code_words.update(re.findall(r"[a-z][a-z0-9]*", str(name).casefold()))
                code_word_equivalents = {
                    "detection": {"detect", "detection", "detected", "detecting"},
                    "detect": {"detect", "detection", "detected", "detecting"},
                    "extraction": {"extract", "extraction", "extracted", "extracting"},
                    "extract": {"extract", "extraction", "extracted", "extracting"},
                    "cell": {"cell", "cells"},
                    "cells": {"cell", "cells"},
                    "line": {"line", "lines"},
                    "lines": {"line", "lines"},
                }
                def concepts_in(words: set[str]) -> set[str]:
                    return {
                        label for label, aliases in query_groups
                        if current_source and (
                            aliases.intersection(words)
                            or code_word_equivalents.get(label, set()).intersection(words)
                        )
                    }
                code_matched_concepts = sorted(concepts_in(code_words))
                symbol_matched_concepts = concepts_in(candidate_name_words)
                matched_concepts = sorted(
                    set(matched_concepts).union(
                        code_matched_concepts, symbol_matched_concepts
                    )
                )
                matched_specific_concepts = sorted(
                    concept for concept in acronym_compounds
                    if concept in matched_concepts
                    and current_source
                    and any(
                        identity(concept) in identity(str(name or ""))
                        for name in candidate_symbol_names
                    )
                )
                opencv_query_concept = any(
                    identity(label) == "opencv"
                    for label, _aliases in query_groups
                )
                has_grid_or_cell_scope = bool(
                    candidate_name_words.intersection({"grid", "cell", "cells", "table"})
                    and candidate_name_words.intersection({"detect", "detection", "extract", "extraction"})
                )
                if (
                    opencv_query_concept
                    and current_source
                    and has_grid_or_cell_scope
                    and code_names.intersection({"cv2", "opencv"})
                ):
                    if "opencv" not in matched_specific_concepts:
                        matched_specific_concepts.append("opencv")
                        matched_specific_concepts.sort()
                    if "opencv" not in matched_concepts:
                        matched_concepts.append("opencv")
                        matched_concepts.sort()
                    code_matched_concepts = sorted(
                        set(code_matched_concepts).union({"opencv"})
                    )
                if code_matched_concepts or symbol_matched_concepts:
                    target["matched_query_terms"] = sorted(set(
                        str(term).casefold()
                        for term in raw_terms if isinstance(term, str) and term
                    ).union(matched_concepts))
                    if code_matched_concepts:
                        target["matched_code_terms"] = code_matched_concepts
                    evidence["matched_query_terms"] = list(target["matched_query_terms"])
                    if code_matched_concepts:
                        evidence["matched_code_terms"] = list(code_matched_concepts)
                if opencv_query_concept and "opencv" in code_matched_concepts:
                    target["matched_code_reference_terms"] = ["opencv via cv2"]
                # An exact acronym/library reference in the code object is a
                # more discriminating locality clue than broad terms such as
                # "table" or "grid". Keep its point explicit and separate.
                specific_concept_points = 2 * len(matched_specific_concepts)
                exact_matches = sorted({
                    str(term) for term in target.get("exact_symbol_matches", [])
                    if isinstance(term, str) and term
                })
                query_match_points = len(matched_concepts) or (
                    len(exact_matches) if current_source else 0
                )
                if not current_source:
                    query_match_points = 0

                context = target.get("matched_context")
                if not isinstance(context, dict):
                    context = {
                        "file": target.get("matched_file_terms", []),
                        "class": target.get("matched_class_terms", []),
                        "function": target.get("matched_function_terms", []),
                    }
                if current_source:
                    # Structural targets and source-index candidates describe
                    # the same verified file/class/function locality. Derive
                    # missing context matches for the structural lane so the
                    # comparative score does not favor a duplicate source copy
                    # merely because that lane precomputed these dimensions.
                    context = {
                        key: list(value) if isinstance(value, list) else []
                        for key, value in context.items()
                    }
                    context_values = {
                        "file": str(target.get("file") or target.get("probable_file") or ""),
                        "class": str(
                            target.get("probable_class") or target.get("class_name") or ""
                        ),
                        "function": str(
                            target.get("probable_method") or target.get("method_name") or ""
                        ),
                    }
                    for dimension, value in context_values.items():
                        words = set(re.findall(
                            r"[a-z][a-z0-9]*",
                            re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value).casefold(),
                        ))
                        found = {
                            label for label, aliases in query_groups
                            if aliases.intersection(words)
                        }
                        context[dimension] = sorted(
                            set(context[dimension]).union(found)
                        )
                    target["matched_context"] = context
                    target["matched_file_terms"] = context["file"]
                    target["matched_class_terms"] = context["class"]
                    target["matched_function_terms"] = context["function"]
                context_dimensions = [
                    dimension
                    for dimension in ("file", "class", "function")
                    if isinstance(context.get(dimension), list)
                    and any(
                        isinstance(term, str) and term
                        for term in context[dimension]
                    )
                ]
                context_match_points = len(context_dimensions) if current_source else 0

                source_lanes: Dict[str, Dict[str, Any]] = {
                    "physical_identity": {
                        "state": "supported" if current_source else "unknown",
                        "citations": [
                            cite(source_pointer) or {
                                "file": target.get("file") or target.get("probable_file"),
                                "line_range": line_range,
                                "source_sha256": source_hash or None,
                            }
                        ] if current_source else [],
                    },
                }

                static = coverage.get("static_topology")
                static = static if isinstance(static, dict) else {}
                cluster_refs = []
                for cluster in evidence.get("clusters", []) or []:
                    if not isinstance(cluster, dict):
                        continue
                    refs = cluster.get("evidence_artifact_refs")
                    if isinstance(refs, list):
                        cluster_refs.extend(
                            {"artifact": ref}
                            for ref in refs
                            if isinstance(ref, str) and ref
                        )
                    for contribution in cluster.get("contributions", []) or []:
                        if not isinstance(contribution, dict):
                            continue
                        refs = contribution.get("evidence_artifact_refs")
                        if isinstance(refs, list):
                            cluster_refs.extend(
                                {"artifact": ref}
                                for ref in refs
                                if isinstance(ref, str) and ref
                            )
                static_supported = bool(
                    current_source and exact_locality_topology
                    and exact_locality_topology.get("citations")
                )
                unique_cluster_refs = []
                seen_cluster_refs = set()
                for ref in cluster_refs:
                    marker = json.dumps(ref, sort_keys=True, separators=(",", ":"))
                    if marker not in seen_cluster_refs:
                        seen_cluster_refs.add(marker)
                        unique_cluster_refs.append(ref)
                correlated_topology_citations = []
                if exact_locality_topology and current_source:
                    correlated_topology_citations = [
                        {
                            **citation,
                            "correlation_basis": (
                                "same_current_file_hash_ast_range_and_symbol"
                            ),
                        }
                        for citation in exact_locality_topology.get("citations", [])
                        if isinstance(citation, dict)
                    ]
                if correlated_topology_citations:
                    static_supported = True
                    unique_cluster_refs = correlated_topology_citations
                source_lanes["static_topology"] = {
                    "state": "supported" if static_supported else "unknown",
                    "citations": unique_cluster_refs[:3] if static_supported else [],
                }

                runtime = evidence.get("runtime_evidence")
                runtime = runtime if isinstance(runtime, dict) else {}
                runtime_records = [
                    item for item in runtime.get("records", []) or []
                    if isinstance(item, dict) and item.get("state") == "confirmed"
                ]
                runtime_supported = bool(
                    current_source
                    and runtime.get("state") == "confirmed"
                    and runtime_records
                )
                source_lanes["runtime_observation"] = {
                    "state": "supported" if runtime_supported else str(runtime.get("state") or "unknown"),
                    "citations": [
                        cite(item.get("source_pointer"))
                        for item in runtime_records[:2]
                        if cite(item.get("source_pointer"))
                    ] if runtime_supported else [],
                }

                access = evidence.get("locality_access")
                access = access if isinstance(access, dict) else {}
                raw_candidate_file = Path(str(
                    target.get("file") or target.get("probable_file") or ""
                ).replace("\\", "/"))
                workspace_root = str(
                    projection.get("workspace_root")
                    or source_pointer.get("workspace_root")
                    or ""
                )
                if raw_candidate_file.is_absolute() and workspace_root:
                    try:
                        candidate_file = raw_candidate_file.resolve().relative_to(
                            Path(workspace_root).resolve()
                        ).as_posix()
                    except (OSError, ValueError):
                        candidate_file = raw_candidate_file.as_posix()
                else:
                    candidate_file = raw_candidate_file.as_posix()
                candidate_start = line_range.get("start") if isinstance(line_range, dict) else None
                candidate_end = line_range.get("end") if isinstance(line_range, dict) else None
                access_records = [
                    item for item in access.get("records", []) or []
                    if isinstance(item, dict)
                    and item.get("attribution") in {
                        "caller_reported", "ide_adapter_reported",
                    }
                    and item.get("source_sha256") == source_hash
                    and Path(str(item.get("file") or "").replace("\\", "/")).as_posix()
                    == candidate_file
                    and isinstance(item.get("line_range"), dict)
                    and isinstance(candidate_start, int)
                    and isinstance(candidate_end, int)
                    and candidate_start <= item["line_range"].get("start", 0)
                    <= item["line_range"].get("end", 0) <= candidate_end
                    and isinstance(item.get("age_days"), (int, float))
                    and 0 <= item["age_days"] <= 30
                ]
                access_supported = bool(
                    current_source
                    and access.get("state") == "candidate_range_supported"
                    and access_records
                )
                source_lanes["recent_locality_access"] = {
                    "state": "supported" if access_supported else str(
                        access.get("state") or "unknown"
                    ),
                    "citations": [
                        {
                            **cite(item),
                            "source": item.get("source"),
                            "signal": item.get("signal"),
                            "age_days": item.get("age_days"),
                            "producer": item.get("producer"),
                            "attribution": item.get("attribution"),
                        }
                        for item in access_records[:2]
                    ] if access_supported else [],
                    "file_level_only_count": int(
                        access.get("file_record_count") or 0
                    ),
                }

                edit_recency = evidence.get("edit_recency")
                edit_recency = edit_recency if isinstance(edit_recency, dict) else {}
                exact_edit_records = [
                    item for item in edit_recency.get("records", []) or []
                    if isinstance(item, dict)
                    and item.get("scope") == "candidate_symbol"
                    and item.get("source_sha256") == source_hash
                    and item.get("after_sha256") == source_hash
                    and isinstance(item.get("before_sha256"), str)
                    and bool(item.get("before_sha256"))
                    and item.get("before_sha256") != item.get("after_sha256")
                    and item.get("file") == candidate_file
                    and item.get("line_range") == line_range
                    and isinstance(item.get("age_days"), (int, float))
                    and 0 <= item["age_days"] <= 30
                ]
                file_mtime = edit_recency.get("file_mtime")
                file_mtime = file_mtime if isinstance(file_mtime, dict) else {}
                path_parts = [part.casefold() for part in candidate_file.split("/")]
                file_name = path_parts[-1] if path_parts else ""
                known_nonactive_copy = any(
                    "backup" in part or "archive" in part
                    or part in {"test", "tests", "testing"}
                    or "migration-package" in part or "migration_package" in part
                    for part in path_parts
                ) or file_name.startswith("test_") or file_name.endswith(("_test.py", "_tests.py")) or (
                    len(path_parts) >= 3
                    and path_parts[0] == "history"
                    and bool(re.fullmatch(r"[0-9a-f]{8,}", path_parts[1]))
                ) or Path(file_name).stem.endswith("_next")
                file_mtime_supported = bool(
                    current_source
                    and not known_nonactive_copy
                    and edit_recency.get("state") == "file_level_recent"
                    and file_mtime.get("attribution") == "filesystem_metadata"
                    and file_mtime.get("source_sha256") == source_hash
                    and isinstance(file_mtime.get("age_days"), (int, float))
                    and 0 <= file_mtime["age_days"] <= 30
                )
                exact_edit_supported = bool(current_source and exact_edit_records)
                recent_edit_supported = exact_edit_supported or file_mtime_supported
                edit_citations = [
                    cite(item) for item in exact_edit_records[:2] if cite(item)
                ] if exact_edit_supported else ([
                    cite(file_mtime) | {"scope": "file_only"}
                ] if file_mtime_supported else [])
                source_lanes["recent_edit"] = {
                    "state": (
                        "supported" if recent_edit_supported
                        else str(edit_recency.get("state") or "unknown")
                    ),
                    "scope": (
                        "candidate_symbol" if exact_edit_supported
                        else "file_only" if file_mtime_supported else "unresolved"
                    ),
                    "citations": edit_citations,
                }

                history = evidence.get("historical_evidence")
                history = history if isinstance(history, dict) else {}
                history_citations = []
                for record in history.get("records", []) or []:
                    if not isinstance(record, dict) or record.get("candidate_node_id") != node_id:
                        continue
                    pointer = cite(record.get("source_pointer"))
                    if pointer:
                        history_citations.append(pointer)
                for episode in history.get("episodes", []) or []:
                    if not isinstance(episode, dict):
                        continue
                    binding = episode.get("candidate_binding")
                    binding = binding if isinstance(binding, dict) else {}
                    if node_id not in (binding.get("object_ids") or []):
                        continue
                    for pointer in episode.get("source_pointers", []) or []:
                        pointer = cite(pointer)
                        if pointer:
                            history_citations.append(pointer)
                history_supported = bool(
                    current_source
                    and history_citations
                    and history.get("state") not in {"unknown", "unavailable", "unattributable"}
                )
                unique_history_citations = []
                seen_history_citations = set()
                for pointer in history_citations:
                    marker = json.dumps(pointer, sort_keys=True, separators=(",", ":"))
                    if marker not in seen_history_citations:
                        seen_history_citations.add(marker)
                        unique_history_citations.append(pointer)
                source_lanes["engineering_history"] = {
                    "state": "supported" if history_supported else str(history.get("state") or "unknown"),
                    "citations": unique_history_citations[:3] if history_supported else [],
                }

                verified_values = {
                    "verified", "independently_verified", "confirmed",
                }
                verified_citations = []
                for record in history.get("records", []) or []:
                    if not isinstance(record, dict) or record.get("candidate_node_id") != node_id:
                        continue
                    verification = str(record.get("independent_verification") or "").casefold()
                    pointer = cite(record.get("source_pointer"))
                    if verification in verified_values and pointer:
                        verified_citations.append(pointer)
                for episode in history.get("episodes", []) or []:
                    if not isinstance(episode, dict):
                        continue
                    binding = episode.get("candidate_binding")
                    binding = binding if isinstance(binding, dict) else {}
                    causality = episode.get("causality_assessment")
                    causality = causality if isinstance(causality, dict) else {}
                    verification = str(causality.get("independent_verification") or "").casefold()
                    if node_id not in (binding.get("object_ids") or []) or verification not in verified_values:
                        continue
                    for pointer in episode.get("source_pointers", []) or []:
                        pointer = cite(pointer)
                        if pointer:
                            verified_citations.append(pointer)
                source_lanes["independent_outcome"] = {
                    "state": "supported" if current_source and verified_citations else "not_established",
                    "citations": verified_citations[:2] if current_source else [],
                }

                # Conversation history guides the consumer's locality decision,
                # but must not change the comparative numeric score. Only
                # current physical, static-topology, runtime, and exact recent
                # access evidence add
                # score corroboration points. History and independently
                # reported outcomes remain attached with their citations below.
                scored_source_names = (
                    "physical_identity", "static_topology", "runtime_observation",
                    "recent_locality_access", "recent_edit",
                )
                supporting_sources = [
                    name for name in scored_source_names
                    if source_lanes.get(name, {}).get("state") == "supported"
                ]
                source_point_contributions = {
                    "physical_identity": (
                        1 if "physical_identity" in supporting_sources else 0
                    ),
                    "static_topology": (
                        1 if "static_topology" in supporting_sources else 0
                    ),
                    "runtime_observation": (
                        3 if "runtime_observation" in supporting_sources else 0
                    ),
                    "recent_locality_access": (
                        1 if "recent_locality_access" in supporting_sources else 0
                    ),
                    "recent_edit": 1 if "recent_edit" in supporting_sources else 0,
                }
                weighted_source_points = sum(source_point_contributions.values())
                points = (
                    query_match_points
                    + context_match_points
                    + weighted_source_points
                    + specific_concept_points
                )
                target["acceptance_state"] = "not_established"
                target["evidence_score"] = {
                    "value": points,
                    "query_match_points": query_match_points,
                    "context_match_points": context_match_points,
                    "specific_concept_points": specific_concept_points,
                    "matched_specific_concepts": matched_specific_concepts,
                    "matched_context_dimensions": context_dimensions,
                    "corroboration_points": len(supporting_sources),
                    "source_point_contributions": source_point_contributions,
                    "weighted_source_points": weighted_source_points,
                    "matched_terms": matched_concepts[:12],
                    "supporting_sources": supporting_sources,
                    "sources": source_lanes,
                    "semantics": (
                        "Within-query comparative count of matched concepts, context "
                        "dimensions, and weighted evidence citations (physical=1, "
                        "static=1, exact recent access=1, recent candidate edit "
                        "or current file-mtime fallback=1, "
                        "confirmed runtime=3; unknown adds no points). "
                        "Conversation history informs locality guidance but does not "
                        "affect this score. "
                        "Not probability or acceptance."
                    ),
                }
                rank_key = (
                    # A whole-identifier resolution is explicit navigation
                    # evidence. Keep it ahead of incidental prose overlap;
                    # the numeric evidence score remains unchanged and visible.
                    -int(bool(exact_matches)),
                    -points,
                    -specific_concept_points,
                    -query_match_points,
                    -context_match_points,
                    str(target.get("file") or target.get("probable_file") or ""),
                    int((line_range or {}).get("start", 0) or 0)
                    if isinstance(line_range, dict) else 0,
                    node_id,
                )
                if node_id and (node_id not in ranked or rank_key < ranked[node_id]):
                    ranked[node_id] = rank_key

        rank_order = {
            node_id: index
            for index, node_id in enumerate(
                sorted(ranked, key=lambda item: ranked[item]), 1
            )
        }
        for collection in ("runtime_targets", "source_candidates"):
            values = projection.get(collection, [])
            if not isinstance(values, list):
                continue
            for target in values:
                if isinstance(target, dict):
                    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
                    if node_id in rank_order:
                        target["evidence_rank"] = rank_order[node_id]

        for collection in ("runtime_targets", "source_candidates"):
            values = projection.get(collection, [])
            if isinstance(values, list):
                values.sort(key=lambda item: (
                    int(item.get("evidence_rank") or 10**9)
                    if isinstance(item, dict) else 10**9,
                    str(item.get("node_id") or item.get("candidate_id") or "")
                    if isinstance(item, dict) else "",
                ))

        assessment = projection.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        evidence_available = any(
            isinstance(target, dict)
            and target.get("integrity") == "pass"
            and "physical_identity" in (
                target.get("evidence_score", {}).get("supporting_sources", [])
                if isinstance(target.get("evidence_score"), dict) else []
            )
            for collection in ("runtime_targets", "source_candidates")
            for target in (projection.get(collection) or [])
        )
        structural_score = float(assessment.get("best_relevance_score") or 0.0)
        threshold = float(assessment.get("threshold") or 0.0)
        assessment["state"] = "candidate" if evidence_available else "insufficient_locality"
        projection["suppressed_candidate_count"] = 0 if evidence_available else int(
            projection.get("suppressed_candidate_count") or 0
        )
        assessment["state_basis"] = "verified_current_source_evidence"
        assessment["structural_relevance_state"] = (
            "above_threshold" if structural_score >= threshold else "below_threshold"
        )
        assessment["acceptance_state"] = "not_established"
        assessment["authority"] = "advisory_evidence"
        assessment["reason"] = (
            "current-source candidate evidence is available; score is comparative only "
            "and does not certify functionality or authorize an edit destination"
            if evidence_available
            else "no integrity-verified current-source candidate is available; "
            "structural relevance score is diagnostic only"
        )
        projection["locality_assessment"] = assessment

    @staticmethod
    def _suppress_insufficient_locality(projection: Dict[str, Any]) -> None:
        assessment = projection.get("locality_assessment", {})
        if not isinstance(assessment, dict) or assessment.get("state") != "insufficient_locality":
            return
        from integrations.pecs_lite_projection_hardener import ProjectionHardener

        runtime_targets = [
            item for item in (projection.get("runtime_targets") or [])
            if isinstance(item, dict)
        ]
        visible_source_targets = [
            item for item in runtime_targets
            if ProjectionHardener._has_current_source_support(item)
        ]
        projection["suppressed_candidate_count"] = (
            len(runtime_targets) - len(visible_source_targets)
        )
        projection["secondary_neighbors"] = []
        source_only_card = (
            len(projection.get("source_candidates") or []) >= 3
            and not projection.get("runtime_targets")
        )
        if source_only_card:
            warning = ""
        elif visible_source_targets:
            warning = ""
        elif projection.get("source_candidates"):
            warning = "Low locality; no execution target."
        else:
            warning = (
                "Insufficient locality score: no current-source-backed candidate "
                "passed integrity checks for advisory display. Candidate details "
                "remain available in structured evidence."
            )
        existing_projection = str(projection.get("human_readable_projection") or "").strip()
        if not source_only_card:
            projection["human_readable_projection"] = (
                f"{warning}\n{existing_projection}"
                if warning and existing_projection and warning not in existing_projection
                else existing_projection or warning
            )
        snapshot = projection.get("canonical_response_snapshot")
        if isinstance(snapshot, dict):
            snapshot["secondary_neighbors"] = []

    @staticmethod
    def _compact_consumer_validation(
        validation: Dict[str, Any],
        detail_ref: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Keep per-candidate integrity results while removing repeated raw cards.

        The complete validation payload is written to the internal forensic
        record before this boundary. Consumer runs retain target identity/hash,
        checks, reasons and explicit omission metadata; each check's repeated
        all-target payload is already represented by ``target_states``.

        Byte-identical subtrees that also exist under ``runtime_targets`` (the
        candidate card) or at the projection top level are replaced by an
        explicit reference. Nothing is inferred and nothing is dropped: the
        referenced copy remains in the same response.
        """
        compact = deepcopy(validation) if isinstance(validation, dict) else {}
        runs = compact.get("runs", [])
        if not isinstance(runs, list):
            return compact
        for run in runs:
            if not isinstance(run, dict):
                continue
            raw_targets = run.get("raw_projection_targets", [])
            if isinstance(raw_targets, list):
                run["raw_projection_target_count"] = run.get(
                    "raw_projection_target_count", len(raw_targets)
                )
                run["raw_projection_targets"] = [
                    {
                        key: target.get(key)
                        for key in (
                            "node_id", "file", "probable_file", "probable_class",
                            "probable_method", "line_range", "source_sha256",
                            "projection_source_sha256",
                        )
                        if target.get(key) is not None
                    }
                    for target in raw_targets[:16]
                    if isinstance(target, dict)
                ]
                run["raw_projection_targets_truncated"] = len(raw_targets) > 16
            checks = run.get("checks", [])
            if isinstance(checks, list):
                for check in checks:
                    if not isinstance(check, dict):
                        continue
                    evidence = check.get("evidence")
                    if not isinstance(evidence, dict):
                        continue
                    if detail_ref and detail_ref.get("source") == "pecs_projection":
                        evidence_count = len(evidence)
                        evidence.clear()
                        evidence.update({
                            "detail_ref": {
                                **detail_ref,
                                "field": "runs[].checks[].evidence",
                            },
                            "field_count": evidence_count,
                        })
                        continue
                    if not isinstance(evidence.get("targets"), list):
                        target_evidence = None
                    else:
                        target_evidence = evidence.pop("targets")
                    if isinstance(target_evidence, list):
                        evidence["target_evidence_count"] = len(target_evidence)
                        evidence["target_evidence_ref"] = "target_states"
                        evidence["target_evidence_truncated"] = bool(target_evidence)
                    if check.get("code") == "locality_sufficient":
                        for key in (
                            "requirements", "requirement_authority", "discovery_requirements",
                            "explicit_identity_requirements",
                            "supporting_concepts", "ambiguous_requirements", "structural_support",
                        ):
                            value = evidence.pop(key, None)
                            if value is not None:
                                evidence[f"{key}_count"] = len(value) if hasattr(value, "__len__") else 1
                                evidence[f"{key}_ref"] = "authority_inputs"
                        for key in ("missing_requirements", "missing_symbols"):
                            value = evidence.get(key)
                            if isinstance(value, list) and len(value) > 8:
                                evidence[f"{key}_count"] = len(value)
                                evidence[f"{key}_truncated"] = True
                                evidence[key] = value[:8]
                # Several mandatory checks carry the identical aggregate
                # evidence block ("n targets, see target_states").  Serialize it
                # once and point the others at it; no per-check fact is lost.
                evidence_blobs: Dict[str, List[Dict[str, Any]]] = {}
                for check in checks:
                    if not isinstance(check, dict):
                        continue
                    block = check.get("evidence")
                    if not isinstance(block, dict):
                        continue
                    evidence_blobs.setdefault(
                        json.dumps(block, sort_keys=True), []
                    ).append(check)
                for blob, sharing in evidence_blobs.items():
                    if len(sharing) < 2:
                        continue
                    # Keep the first verbatim; later copies reference it.  The
                    # block is otherwise byte-identical per check.
                    for check in sharing[1:]:
                        check["evidence"] = {
                            "evidence_ref": "runs[].checks[0].evidence",
                        }
            # Per-target integrity facts are also exposed on the candidate card,
            # but ``target_states`` is a pinned validation contract surface and is
            # left intact; the savings there do not justify changing its shape.
            # Provenance is identical to the projection-level copy.
            if isinstance(run.get("validation_provenance"), dict):
                run["validation_provenance_ref"] = "validation_provenance"
                run["validation_provenance_count"] = len(run["validation_provenance"])
                run.pop("validation_provenance", None)
            if isinstance(run.get("projection_provenance"), dict):
                run["projection_provenance_ref"] = "projection_provenance"
                run["projection_provenance_count"] = len(run["projection_provenance"])
                run.pop("projection_provenance", None)

        # The integrity buckets restate per-candidate checks/reasons already on
        # the candidate card; keep identity + outcome, reference the detail.
        evidence_validation = compact.get("evidence_validation")
        if isinstance(evidence_validation, dict):
            for bucket in ("integrity_pass", "integrity_fail"):
                entries = evidence_validation.get(bucket)
                if not isinstance(entries, list):
                    continue
                compact_entries = []
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    item = {
                        key: entry.get(key)
                        for key in (
                            "file", "node_id", "integrity", "confidence",
                            "evidence_basis", "run_index", "run_attempt",
                        )
                        if entry.get(key) is not None
                    }
                    if "checks" in entry or "reasons" in entry:
                        item["checks_ref"] = "runtime_targets"
                        item["reasons_ref"] = "runtime_targets"
                    compact_entries.append(item)
                evidence_validation[bucket] = compact_entries
        if detail_ref:
            compact["detail_ref"] = dict(detail_ref)
            failures = compact.get("integrity_failures")
            if isinstance(failures, list):
                compact["integrity_failure_count"] = compact.get(
                    "integrity_failure_count", len(failures)
                )
                compact["integrity_failures_truncated"] = (
                    compact.get("integrity_failures_truncated", False)
                    or len(failures) > 8
                )
                compact["integrity_failures_detail_ref"] = dict(detail_ref)
                compact["integrity_failures"] = [
                    {
                        key: item.get(key)
                        for key in (
                            "file", "node_id", "integrity", "code", "reason",
                        )
                        if item.get(key) is not None
                    }
                    for item in failures[:8]
                    if isinstance(item, dict)
                ]
        return compact

    @staticmethod
    def _compact_authority_inputs(value: Dict[str, Any]) -> Dict[str, Any]:
        """Deduplicate per-requirement file lists while preserving their pointer."""
        compact = deepcopy(value) if isinstance(value, dict) else {}
        authority = compact.get("requirement_authority")
        compact_authority = {}
        fields = ("kind", "coverage_type", "explicit_identity", "reason", "resolution_mechanism")
        if isinstance(authority, dict):
            for term, item in authority.items():
                if not isinstance(item, dict):
                    compact_authority[term] = item
                    continue
                summary = {key: item[key] for key in fields if key in item}
                if item.get("alternatives"):
                    summary["alternatives_ref"] = {
                        "field": "query_requirements", "term": term,
                    }
                structural_support = item.get("structural_support")
                if structural_support:
                    summary["structural_support_count"] = len(structural_support)
                compact_authority[term] = summary
            compact["requirement_authority"] = compact_authority
        requirements = compact.get("query_requirements")
        if isinstance(requirements, dict):
            # Long source lists remain available by term through this pointer;
            # consumer response carries only bounded locality samples.
            compact["query_requirements"] = {
                "term_count": len(requirements),
                "terms": list(requirements)[:24],
                "terms_truncated": len(requirements) > 24,
                "sources_by_term_ref": "authority_inputs.query_requirements",
            }
        return compact

    @staticmethod
    def _compact_query_pipeline(
        value: Dict[str, Any],
        detail_ref: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        compact = deepcopy(value) if isinstance(value, dict) else {}
        terms = compact.get("query_terms")
        if isinstance(terms, list):
            compact["query_terms_count"] = compact.get("query_terms_count", len(terms))
            compact["query_terms_truncated"] = (
                compact.get("query_terms_truncated", False) or len(terms) > 24
            )
            compact["query_terms"] = terms[:24]
        edges = compact.get("selected_edges")
        if isinstance(edges, dict):
            compact["selected_edge_count"] = compact.get(
                "selected_edge_count", len(edges)
            )
            compact["selected_edges_truncated"] = (
                compact.get("selected_edges_truncated", False) or len(edges) > 4
            )
            compact["selected_edges"] = dict(list(edges.items())[:4])
        selection_metadata = compact.get("selection_metadata")
        if (
            detail_ref
            and isinstance(selection_metadata, dict)
            and not selection_metadata.get("detail_ref")
        ):
            summary: Dict[str, Any] = {}
            for key, item in selection_metadata.items():
                if item is None or isinstance(item, (bool, int, float)):
                    summary[key] = item
                elif isinstance(item, str):
                    summary[key] = item if len(item) <= 128 else {
                        "character_count": len(item),
                        "truncated": True,
                    }
                elif isinstance(item, dict):
                    summary[key] = {
                        "item_count": len(item),
                        "keys": sorted(str(name) for name in item)[:12],
                        "truncated": len(item) > 12,
                    }
                elif isinstance(item, list):
                    summary[key] = {
                        "item_count": len(item),
                        "sample": item[:3] if all(
                            entry is None or isinstance(entry, (bool, int, float, str))
                            for entry in item[:3]
                        ) else [],
                        "truncated": len(item) > 3,
                    }
            summary["detail_ref"] = dict(detail_ref)
            summary["field_count"] = len(selection_metadata)
            compact["selection_metadata"] = summary
            compact["selection_metadata_detail_ref"] = dict(detail_ref)
        return compact

    @staticmethod
    def _compact_external_consultation(value: Dict[str, Any]) -> Dict[str, Any]:
        compact = deepcopy(value) if isinstance(value, dict) else {}
        attempts = compact.get("attempts")
        if isinstance(attempts, list):
            compact["attempt_count"] = len(attempts)
            compact["attempts"] = [
                {
                    key: attempt[key] for key in (
                        "attempt", "confidence", "integrity_valid", "quality",
                        "internal_run_count", "internal_runs",
                    ) if key in attempt
                } | {"query_ref": "canonical_query.original_query"}
                for attempt in attempts if isinstance(attempt, dict)
            ]
        compact.pop("original_query", None)
        return compact

    @staticmethod
    def _bound_human_projection(text: str, max_chars: int = 4_000) -> Dict[str, Any]:
        """Bound prose at whole-line boundaries and report what was omitted.

        The consumer contract requires that *every* candidate appears with its
        identity, evidence inventory, contradictions and attributed history.
        A plain prefix cut could drop a whole later candidate, so the bound:

        1. always keeps the header;
        2. always keeps every candidate's critical lines;
        3. fills remaining budget with the verbose detail, in order;
        4. points to the structured projection for anything omitted.
        """
        if len(text) <= max_chars:
            return {"text": text, "truncated": False, "omitted_characters": 0}
        marker = "\nAdditional detail: structured candidate_bound_evidence per candidate."
        budget = max(0, max_chars - len(marker))

        lines = text.splitlines()
        import re as _re
        candidate_start = _re.compile(r"^\d+(?:\.\s+|\s+)\S")

        # Priority tiers: 1 = must always appear for every candidate,
        # 2 = should appear, 0 = best-effort detail.
        #
        # Rendering groups a candidate's identity onto a few joined lines, so
        # matching uses substring containment rather than a line-prefix test.
        # A prefix-only test would silently demote identity/history lines to
        # best-effort and let the bound drop them.
        tier_one_markers = (
            "File:", "Code object:", "Resolved symbol reported:",
            "Projected source range:", "PECS identity:",
            "Evidence summary:", "Source correspondence integrity:",
            "Source-reported candidate history", "History source pointer:",
            "Evidence coverage by source", "Contradictory evidence",
            "Linked episode", "Contradictory source-reported outcomes",
            "attempt→reaction link not established",
            "score=cited relevance", "drill=structured candidate_bound_evidence",
            # INSPECTION POINTERS content is the drill-down handle.  A header
            # without pointers is unusable, so these lines are never dropped.
            "inspect ", "Candidate source:", "history index:",
            # Conflict details and the no-precedence statement are the material
            # content of a contradiction; the header alone is not evidence.
            "precedence=none_inferred",
            "Conflicting source-reported evidence",
            # The structural-relationship anchor; contribution bullets are
            # meaningless without the group header that scopes them.
            "Evidence group:",
        )
        tier_two_markers = (
            "Static relationship", "Episode subject continuity",
            "progress cue", "Quality wording",
            "Reaction dimensions",
        )
        _SECTION_HEADERS = {
            "PECS LOCALITY PROJECTION",
            "PRIMARY CANDIDATES",
            "RELATED IMPLEMENTATION",
            "HISTORICAL EVIDENCE",
            "RUNTIME EVIDENCE",
            "UNCERTAINTY",
            "INSPECTION POINTERS",
        }

        def tier(line: str) -> int:
            stripped = line.strip()
            if candidate_start.match(line):
                return 1
            # Section headers anchor the report's structure; dropping one makes
            # the remaining lines ambiguous, so they are never best-effort.
            if stripped in _SECTION_HEADERS:
                return 1
            if any(marker in stripped for marker in tier_one_markers):
                return 1
            if any(marker in stripped for marker in tier_two_markers):
                return 2
            # Contribution bullets are detail tied to an "Evidence group" header;
            # both are handled above, so remaining bullets are best-effort.
            return 0

        header = list(range(min(3, len(lines))))

        def candidate_of(index: int) -> int:
            """Index of the candidate this line belongs to (0 = preamble)."""
            current = 0
            count = 0
            for position, line in enumerate(lines):
                if candidate_start.match(line):
                    count += 1
                if position == index:
                    return count
                current = count
            return current

        chosen = set()
        used = 0
        for index in header:
            chosen.add(index)
            used += len(lines[index]) + 1

        # Reserve each shared (non-candidate) section header plus its first
        # content line BEFORE any candidate draws on the budget.  Candidate
        # blocks are the largest consumers: on a five-candidate projection they
        # exhaust the bound and drop every trailing section at once, erasing
        # uncertainty, attribution and the drill-down pointers for all
        # candidates.  Reserving first guarantees each shared section says
        # something instead of silently vanishing.
        shared_reserved: List[int] = []
        for section in (
            "UNCERTAINTY", "RELATED IMPLEMENTATION", "HISTORICAL EVIDENCE",
            "RUNTIME EVIDENCE", "INSPECTION POINTERS",
        ):
            try:
                header_index = next(
                    index for index, line in enumerate(lines)
                    if line.strip() == section
                )
            except StopIteration:
                continue
            reserve = [header_index]
            for ahead in range(header_index + 1, len(lines)):
                if lines[ahead].strip():
                    reserve.append(ahead)
                    break
            for index in reserve:
                if index in chosen:
                    continue
                chosen.add(index)
                shared_reserved.append(index)
                used += len(lines[index]) + 1

        # Tier-1 lines are reserved for *every* candidate first, so a later
        # candidate's identity/summary can never be starved by an earlier
        # candidate's optional detail.  Allocation is round-robin by candidate:
        # a naive in-order pass lets candidate 1's identity lines consume the
        # whole budget and leaves candidate 5 with a heading and no evidence.
        tier_one_by_candidate: Dict[int, List[int]] = {}
        for index, line in enumerate(lines):
            if index in chosen or tier(line) != 1:
                continue
            tier_one_by_candidate.setdefault(candidate_of(index), []).append(index)

        # Within a candidate, the essentials come first: identity, the relevance
        # reason, the evidence summary, and any citation pointer (a claim whose
        # pointer was dropped is not followable).  Round-robin then spends a
        # limited budget on what every candidate needs before it spends anything
        # on secondary identity/provenance lines.
        def _essential_rank(index: int) -> int:
            text = lines[index].strip()
            # The numbered heading is the candidate's identity anchor: without
            # it the following File:/why: lines are unattributed fragments.
            if candidate_start.match(lines[index]):
                return 0
            if text.startswith("File:"):
                return 1
            if text.startswith("why:"):
                return 2
            if text.startswith("Evidence summary:"):
                return 3
            # Every attributed history record carries its own message/thread
            # pointer; dropping one leaves a cited claim that cannot be
            # followed.  They rank as essential, ahead of provenance detail.
            if "Source-reported candidate history" in text:
                return 4
            if "history index:" in text or "Candidate source:" in text:
                return 5
            # The "causality not established" disclaimer must never be the line
            # dropped: an unattributed episode without it reads as a causal
            # claim, which is exactly what the contract forbids.
            if "attempt→reaction link not established" in text:
                return 5
            return 6

        for bucket in tier_one_by_candidate.values():
            bucket.sort(key=lambda i: (_essential_rank(i), i))

        depth = 0
        while True:
            added_this_round = False
            for owner in sorted(tier_one_by_candidate):
                bucket = tier_one_by_candidate[owner]
                if depth >= len(bucket):
                    continue
                index = bucket[depth]
                addition = len(lines[index]) + 1
                if used + addition > budget:
                    continue
                chosen.add(index)
                used += addition
                added_this_round = True
            if not added_this_round:
                break
            depth += 1
            if all(depth >= len(bucket) for bucket in tier_one_by_candidate.values()):
                break

        # Shared (non-candidate) sections get a guaranteed header plus first
        # content line.  Candidate blocks are the largest consumers, so on a
        # five-candidate projection they can exhaust the bound and drop every
        # trailing section -- erasing uncertainty, attribution and the
        # drill-down pointers for all candidates simultaneously.  Reserving
        # after the tier-1 pass keeps candidate evidence intact while ensuring
        # each shared section still says something rather than vanishing.
        for section in (
            "UNCERTAINTY", "RELATED IMPLEMENTATION", "HISTORICAL EVIDENCE",
            "RUNTIME EVIDENCE", "INSPECTION POINTERS",
        ):
            try:
                header_index = next(
                    index for index, line in enumerate(lines)
                    if line.strip() == section
                )
            except StopIteration:
                continue
            reserve = [header_index]
            for ahead in range(header_index + 1, len(lines)):
                if lines[ahead].strip():
                    reserve.append(ahead)
                    break
            for index in reserve:
                if index in chosen:
                    continue
                addition = len(lines[index]) + 1
                if used + addition > budget:
                    break
                chosen.add(index)
                used += addition

        # Tier 2 is bounded per candidate so one candidate's citations cannot
        # consume the space reserved for another candidate's evidence state.
        per_candidate_tier2: Dict[int, int] = {}
        for index, line in enumerate(lines):
            if index in chosen or tier(line) != 2:
                continue
            owner = candidate_of(index)
            if per_candidate_tier2.get(owner, 0) >= 4:
                continue
            addition = len(line) + 1
            if used + addition > budget:
                continue
            chosen.add(index)
            used += addition
            per_candidate_tier2[owner] = per_candidate_tier2.get(owner, 0) + 1

        # Tier 0 is contiguous and anchor-safe: a line is only eligible if the
        # immediately preceding line is already chosen or is itself eligible.
        # This prevents orphaned bullets whose header was skipped.
        for index, line in enumerate(lines):
            if index in chosen or tier(line) != 0:
                continue
            if index > 0 and (index - 1) not in chosen and tier(lines[index - 1]) == 0:
                # Preceding detail line was skipped; skip this one too so we do
                # not emit a fragment of a block we could not keep whole.
                continue
            addition = len(line) + 1
            if used + addition > budget:
                continue
            chosen.add(index)
            used += addition
        bounded_lines = [line for index, line in enumerate(lines) if index in chosen]

        # Drop a section header whose content was entirely omitted: a bare
        # "RUNTIME EVIDENCE" with no evidence under it reads as "nothing to
        # report", which is a stronger claim than "detail was truncated away".
        section_headers = _SECTION_HEADERS
        cleaned: List[str] = []
        for position, line in enumerate(bounded_lines):
            stripped = line.strip()
            if stripped in section_headers and stripped != "PECS LOCALITY PROJECTION":
                following = None
                for ahead in bounded_lines[position + 1:]:
                    if ahead.strip():
                        following = ahead.strip()
                        break
                if following is None or following in section_headers:
                    continue
            cleaned.append(line)

        # Collapse blank-line runs left behind by omitted blocks.
        collapsed: List[str] = []
        for line in cleaned:
            if not line.strip() and (not collapsed or not collapsed[-1].strip()):
                continue
            collapsed.append(line)

        bounded = "\n".join(collapsed) + marker
        return {
            "text": bounded,
            "truncated": True,
            "omitted_characters": max(0, len(text) - len(bounded)),
        }

    @classmethod
    def _refine_runtime_ranges_from_live_source_manifest(
        cls, projection: Dict[str, Any], workspace_root: Optional[str] = None,
    ) -> int:
        """Refresh selected graph spans from exact live source discoveries.

        This is presentation-only: it runs after candidate ranking/scoring and
        does not change topology or evidence scores. A source-index span is
        eligible only when the same consultation marked it current, the
        content hash still matches on disk, and its exact source ID, graph ID,
        file, node type and pointer all agree. Historical/graph ranges remain
        recorded for audit; stale or ambiguous joins keep the original range.
        """
        root_value = workspace_root or projection.get("workspace_root")
        if not root_value:
            return 0
        try:
            root = Path(str(root_value)).expanduser().resolve()
        except (OSError, RuntimeError, ValueError, TypeError):
            return 0

        targets = projection.get("runtime_targets")
        targets = targets if isinstance(targets, list) else []
        manifest = projection.get("source_candidate_manifest")
        manifest = manifest if isinstance(manifest, list) else []
        target_ids = {
            str(item.get("node_id") or item.get("candidate_id") or "")
            for item in targets if isinstance(item, dict)
        }
        target_ids.discard("")
        if not target_ids:
            return 0

        rows_by_graph_id: Dict[str, List[Dict[str, Any]]] = {}
        for row in manifest:
            if not isinstance(row, dict):
                continue
            graph_id = str(row.get("same_scope_graph_node_id") or "")
            if graph_id in target_ids:
                rows_by_graph_id.setdefault(graph_id, []).append(row)

        from pecs_query.evidence_contract import contained_relative_path
        from runtime.workspace.source_symbol_index import _candidate_id

        hash_cache: Dict[str, str] = {}
        refinements: Dict[str, Dict[str, Any]] = {}
        for target in targets:
            if not isinstance(target, dict):
                continue
            graph_id = str(target.get("node_id") or target.get("candidate_id") or "")
            rows = rows_by_graph_id.get(graph_id, [])
            if len(rows) != 1:
                continue
            row = rows[0]
            if row.get("source_currentness") != "observed_current_at_consultation":
                continue

            pointer = row.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            row_root = pointer.get("workspace_root") or row.get("workspace_root")
            try:
                if not row_root or Path(str(row_root)).expanduser().resolve() != root:
                    continue
            except (OSError, RuntimeError, ValueError, TypeError):
                continue

            relative = contained_relative_path(
                root, pointer.get("file") or row.get("file") or ""
            )
            target_relative = contained_relative_path(
                root, target.get("file") or target.get("probable_file") or ""
            )
            target_pointer = target.get("source_pointer")
            target_pointer = target_pointer if isinstance(target_pointer, dict) else {}
            target_pointer_root = target_pointer.get("workspace_root")
            try:
                target_pointer_root_matches = (
                    not target_pointer_root
                    or Path(str(target_pointer_root)).expanduser().resolve() == root
                )
            except (OSError, RuntimeError, ValueError, TypeError):
                target_pointer_root_matches = False
            target_pointer_relative = (
                contained_relative_path(root, target_pointer.get("file"))
                if target_pointer.get("file") else target_relative
            )
            span = row.get("line_range")
            pointer_span = pointer.get("line_range")
            if (
                not relative or relative != str(row.get("file") or "")
                or relative != target_relative
                or relative != target_pointer_relative
                or not target_pointer_root_matches
                or pointer.get("file") != relative
                or (pointer.get("schema") not in (None, "pecs.source_pointer.v1"))
                or span != pointer_span
                or not isinstance(span, dict)
                or not isinstance(span.get("start"), int)
                or isinstance(span.get("start"), bool)
                or not isinstance(span.get("end"), int)
                or isinstance(span.get("end"), bool)
                or span["start"] < 1 or span["end"] < span["start"]
            ):
                continue

            kind = str(row.get("node_type") or "").casefold()
            symbol_name = str(row.get("symbol_name") or "")
            candidate_id = str(row.get("candidate_id") or "")
            digest = str(row.get("source_sha256") or "")
            pointer_digest = str(pointer.get("source_sha256") or "")
            target_hashes = {
                str(value) for value in (
                    target.get("source_sha256"),
                    target.get("projection_source_sha256"),
                    (target.get("source_pointer") or {}).get("source_sha256")
                    if isinstance(target.get("source_pointer"), dict) else None,
                ) if value
            }
            if (
                kind not in {"class", "function", "method"}
                or not symbol_name
                or not candidate_id
                or pointer.get("node_id") != candidate_id
                or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                or pointer_digest != digest
                or target_hashes != {digest}
                or row.get("source_index_sha256") not in (None, "", digest)
                or row.get("same_scope_graph_support") is not True
            ):
                continue

            module_name = Path(relative).with_suffix("").as_posix().replace("/", ".")
            if module_name.endswith(".__init__"):
                module_name = module_name[:-len(".__init__")]
            qualified_name = f"{module_name}.{symbol_name}" if module_name else symbol_name
            if graph_id != f"PECS_ID:{qualified_name}":
                continue
            if _candidate_id(relative, {
                "kind": kind, "name": symbol_name, "line": span["start"],
            }) != candidate_id:
                continue

            source_path = (root / relative).resolve()
            try:
                source_path.relative_to(root)
                if relative not in hash_cache:
                    hash_cache[relative] = hashlib.sha256(source_path.read_bytes()).hexdigest()
            except (OSError, RuntimeError, ValueError):
                continue
            if hash_cache[relative] != digest:
                continue

            target_kind = str(target.get("node_type") or "").casefold()
            if target_kind and target_kind != kind:
                continue
            old_range = target.get("line_range")
            old_range = dict(old_range) if isinstance(old_range, dict) else {}
            if old_range == span:
                continue
            refinements[graph_id] = {
                "line_range": dict(span),
                "source_pointer": dict(pointer),
                "range_provenance": {
                    "graph_node_id": graph_id,
                    "basis": "live_source_symbol_discovery_and_current_content_hash",
                    "source_currentness": "observed_current_at_consultation",
                    "source_candidate_id": candidate_id,
                    "source_index_pointer": dict(pointer),
                    "source_sha256": digest,
                    "graph_reported_range": old_range,
                },
            }

        for target in targets:
            if not isinstance(target, dict):
                continue
            graph_id = str(target.get("node_id") or target.get("candidate_id") or "")
            refinement = refinements.get(graph_id)
            if not refinement:
                continue
            target["graph_line_range"] = (
                dict(target["line_range"])
                if isinstance(target.get("line_range"), dict) else {}
            )
            target["line_range"] = dict(refinement["line_range"])
            target["source_pointer"] = dict(refinement["source_pointer"])
            target["current_source_range_provenance"] = dict(
                refinement["range_provenance"]
            )

        snapshot = projection.get("canonical_response_snapshot")
        snapshot_targets = snapshot.get("runtime_targets") if isinstance(snapshot, dict) else None
        if isinstance(snapshot_targets, list):
            for target in snapshot_targets:
                if not isinstance(target, dict):
                    continue
                graph_id = str(target.get("node_id") or target.get("candidate_id") or "")
                refinement = refinements.get(graph_id)
                if refinement:
                    target["graph_line_range"] = (
                        dict(target["line_range"])
                        if isinstance(target.get("line_range"), dict) else {}
                    )
                    target["line_range"] = dict(refinement["line_range"])
                    target["source_pointer"] = dict(refinement["source_pointer"])
                    target["current_source_range_provenance"] = dict(
                        refinement["range_provenance"]
                    )
        return len(refinements)

    @staticmethod
    def _initial_source_candidate_evidence(target: Dict[str, Any]) -> Dict[str, Any]:
        node_id = str(target.get("node_id") or target.get("candidate_id") or "")
        pointer = target.get("source_pointer")
        pointer = dict(pointer) if isinstance(pointer, dict) else {}
        source_hash = str(
            pointer.get("source_sha256")
            or target.get("source_sha256")
            or target.get("projection_source_sha256")
            or ""
        )
        source_file = str(pointer.get("file") or target.get("file") or "")
        line_range = pointer.get("line_range") or target.get("line_range") or {}
        source_currentness = str(
            target.get("source_currentness")
            or target.get("source_index_currentness")
            or "observed_current_at_consultation"
        )
        source_record = {
            "state": "available" if source_hash and source_file else "unknown",
            "node_id": node_id or None,
            "node_type": target.get("node_type", "unknown"),
            "source_file": source_file or None,
            "class_name": target.get("probable_class") or None,
            "method_name": target.get("probable_method") or None,
            "source_range": line_range,
            "current_source_sha256": source_hash or None,
            "indexed_source_sha256": target.get("source_index_sha256") or source_hash or None,
            "source_currentness": source_currentness,
        }
        return {
            "candidate_node_id": node_id or None,
            "candidate_bound_path": "current_source_symbol_index",
            "matched_query_terms": list(target.get("matched_query_terms") or []),
            "source_provenance": {
                "source_objects": {node_id: source_record} if node_id else {},
            },
            "evidence_coverage": {
                "physical_identity": {
                    "state": "available" if source_record["state"] == "available" else "unknown",
                    "source_pointer": pointer or None,
                },
                "static_topology": {
                    "state": "unknown",
                    "reason": "no exact candidate-to-topology identity is established",
                },
                "runtime_observation": {
                    "state": "unknown",
                    "reason": "no candidate-bound runtime observation is available",
                },
            },
            "historical_evidence": {
                "state": "unknown",
                "reason": "no exact candidate-correlated history record is available",
                "total_record_count": 0,
                "truncated": False,
                "records": [],
                "episodes": [],
            },
            "optional_evidence": {"history": "unknown", "runtime": "unknown"},
        }

    @classmethod
    def _attach_candidate_evidence(
        cls,
        projection: Dict[str, Any],
        runtime_evidence_reader: Any,
        history_by_node: Dict[str, Any],
        episodes_by_node: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        inferred_episodes_by_node: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        manifest_timer = time.perf_counter()
        runtime_targets = projection.get("runtime_targets", [])
        runtime_targets = runtime_targets if isinstance(runtime_targets, list) else []
        source_candidates = projection.get("source_candidates", [])
        source_candidates = source_candidates if isinstance(source_candidates, list) else []
        runtime_by_id = {
            str(item.get("node_id") or ""): item
            for item in runtime_targets
            if isinstance(item, dict) and item.get("node_id")
        }
        targets = [
            (collection, target)
            for collection, values in (
                ("runtime_targets", runtime_targets),
                ("source_candidates", source_candidates),
            )
            for target in values
            if isinstance(target, dict)
        ]
        for collection, target in targets:
            candidate_evidence = target.get("candidate_bound_evidence")
            if not isinstance(candidate_evidence, dict) and collection == "source_candidates":
                node_id = str(target.get("node_id") or target.get("candidate_id") or "")
                runtime = runtime_by_id.get(node_id)
                source_hash = str(
                    target.get("source_sha256")
                    or target.get("projection_source_sha256")
                    or ""
                )
                runtime_hash = str(
                    (runtime or {}).get("source_sha256")
                    or (runtime or {}).get("projection_source_sha256")
                    or ""
                )
                if runtime and source_hash and source_hash == runtime_hash:
                    candidate_evidence = deepcopy(
                        runtime.get("candidate_bound_evidence") or {}
                    )
                if not candidate_evidence:
                    candidate_evidence = cls._initial_source_candidate_evidence(target)
                target["candidate_bound_evidence"] = candidate_evidence
            if not isinstance(candidate_evidence, dict):
                continue
            node_id = str(target.get("node_id") or "").strip()
            source_hash = str(
                target.get("source_sha256")
                or target.get("projection_source_sha256")
                or ""
            )
            runtime_evidence = runtime_evidence_reader.runtime_evidence_for_target(
                target, source_hash)
            activation_context = (
                runtime_evidence_reader.runtime_activation_context_for_target(target)
            )
            if node_id:
                historical_evidence = history_by_node.get(node_id, {
                    "state": "unknown",
                    "reason": "no explicit candidate-correlated history record is available",
                    "total_record_count": 0,
                    "truncated": False,
                    "records": [],
                })
            else:
                historical_evidence = {
                    "state": "unattributable",
                    "reason": "candidate has no exact node_id for historical correlation",
                    "total_record_count": 0,
                    "truncated": False,
                    "records": [],
                }

            candidate_evidence["runtime_evidence"] = runtime_evidence
            candidate_evidence["runtime_activation_context"] = activation_context
            candidate_evidence["historical_evidence"] = historical_evidence
            exact_episodes = (episodes_by_node or {}).get(node_id, [])
            historical_evidence["episode_count"] = len(exact_episodes)
            historical_evidence["episodes_truncated"] = len(exact_episodes) > 4
            historical_evidence["episodes"] = [
                {
                    "episode_id": episode.get("episode_id"),
                    "causality_assessment": episode.get("causality_assessment"),
                    "candidate_binding": episode.get("candidate_binding"),
                    "reaction_signals": episode.get("reaction_signals", []),
                    "reaction_dimensions": (
                        (episode.get("reaction_dimensions") or {}).get("dimensions", [])[:4]
                        if isinstance(episode.get("reaction_dimensions"), dict)
                        else []
                    ),
                    "progress_cues": episode.get("progress_cues", []),
                    "quality_qualifiers": cls._compact_quality_qualifiers(
                        episode.get("quality_qualifiers")),
                    "typed_evidence_events": episode.get(
                        "typed_evidence_events", []
                    )[:3],
                    "subject_transition": (episode.get("pairing") or {}).get(
                        "subject_transition"),
                    "source_pointers": [
                        {
                            **event.get("source_pointer"),
                            "role": event.get("role"),
                        }
                        for event in episode.get("events", [])[:8]
                        if isinstance(event, dict)
                        and isinstance(event.get("source_pointer"), dict)
                    ],
                    "thread_coverage": episode.get("thread_coverage"),
                }
                for episode in exact_episodes[:4]
            ]
            inferred_associations = (inferred_episodes_by_node or {}).get(node_id, {})
            inferred_associations = (
                inferred_associations if isinstance(inferred_associations, dict) else {}
            )
            historical_evidence["inferred_episode_association_state"] = (
                inferred_associations.get("state", "unknown")
            )
            historical_evidence["inferred_episode_association_count"] = int(
                inferred_associations.get("total_association_count") or 0
            )
            historical_evidence["inferred_episode_associations_truncated"] = bool(
                inferred_associations.get("truncated")
            )
            historical_evidence["inferred_episode_associations"] = [
                {
                    key: association.get(key)
                    for key in (
                        "episode_id", "association_type", "association_state",
                        "direct_reference_kinds", "matched_candidate_anchors",
                        "matched_query_anchors", "matched_action_concepts",
                        "query_action_concepts", "supporting_roles", "source_pointers",
                        "episode_context_ref", "reported_outcome", "claim_status",
                        "outcome_scope", "attempt_episode_id", "attempt_episode_ref",
                        "edit_event_id", "edit_path", "edit_symbol", "edit_line_range",
                        "edit_source_pointer", "edit_drill_down", "subject_transition",
                        "subject_similarity_to_prior_user_turn", "query_similarity",
                        "typed_evidence_events",
                        "identity", "implementation_causality",
                        "independent_verification", "uncertainty",
                    )
                    if key in association
                }
                for association in inferred_associations.get("episodes", [])[:4]
                if isinstance(association, dict)
            ]
            if historical_evidence["inferred_episode_association_count"]:
                historical_evidence["association_note"] = (
                    "Language-based episode links are separate from exact object IDs; "
                    "they do not establish an edit, identity, causality, or outcome."
                )
            optional = candidate_evidence.get("optional_evidence")
            if not isinstance(optional, dict):
                optional = {}
                candidate_evidence["optional_evidence"] = optional
            optional["runtime"] = runtime_evidence.get("state", "unknown")
            optional["history"] = historical_evidence.get("state", "unknown")

            candidate_evidence["contradictions"] = cls._merge_candidate_contradictions(
                candidate_evidence.get("contradictions"),
                cls._candidate_contradictions(historical_evidence, runtime_evidence),
            )
            candidate_evidence["evidence_coverage"] = cls._candidate_evidence_coverage(
                candidate_evidence, historical_evidence, runtime_evidence,
                activation_context,
            )

        manifest = projection.get("source_candidate_manifest")
        manifest = manifest if isinstance(manifest, list) else []
        materialized_ids = {
            str(item.get("candidate_id") or item.get("node_id") or "")
            for item in source_candidates if isinstance(item, dict)
        }
        manifest_by_id = {
            str(item.get("candidate_id") or ""): item
            for item in manifest if isinstance(item, dict)
        }
        for candidate in source_candidates:
            if not isinstance(candidate, dict):
                continue
            node_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            manifest_item = manifest_by_id.get(node_id)
            if manifest_item is not None:
                manifest_item["materialization_state"] = "materialized_pending_validation"
                candidate["manifest_candidate_id"] = node_id

        snapshot = projection.get("canonical_response_snapshot")
        snapshot_targets = snapshot.get("runtime_targets") if isinstance(snapshot, dict) else None
        if not isinstance(snapshot_targets, list):
            return
        source_by_key = {
            cls._candidate_evidence_key(target): (index, target)
            for index, target in enumerate(runtime_targets) if isinstance(target, dict)
        }
        for snapshot_target in snapshot_targets:
            if not isinstance(snapshot_target, dict):
                continue
            source = source_by_key.get(cls._candidate_evidence_key(snapshot_target))
            if source and isinstance(source[1].get("candidate_bound_evidence"), dict):
                snapshot_target.pop("candidate_bound_evidence", None)
                snapshot_target["candidate_bound_evidence_ref"] = {
                    "collection": "runtime_targets",
                    "target_node_id": str(source[1].get("node_id") or ""),
                    "field": "candidate_bound_evidence",
                    "target_index": source[0],
                }
        projection["source_candidate_manifest_summary"] = projection.get(
            "source_candidate_manifest_summary", {}
        )
        summary = projection["source_candidate_manifest_summary"]
        if isinstance(summary, dict):
            summary.update({
                "materialized": len(materialized_ids),
                "deferred_unvalidated": max(0, len(manifest) - len(materialized_ids)),
                "history_enriched": len(materialized_ids),
                "full_scored": len(materialized_ids),
                "validation_state": "materialized_candidates_only",
                "materialization_stage_ms": round((time.perf_counter() - manifest_timer) * 1000.0, 3),
            })

    @classmethod
    def is_available(cls) -> bool:
        return True

    @staticmethod
    def _compact_quality_qualifiers(summary: Any) -> Dict[str, Any]:
        """Reduce a quality-qualifier block for a bounded candidate card.

        Dropped fields are the fixed per-qualifier booleans that always say the
        same thing.  Provenance (source pointer), polarity, negation, context
        and subject scope are retained so a consumer can drill down, and the
        block never asserts causality, acceptance, runtime fact or locality.
        """
        if not isinstance(summary, dict):
            return {
                "state": "unavailable",
                "reason": "no quality qualifier block was supplied",
                "qualifiers": [],
                "mixed_feedback": False,
            }
        qualifiers = []
        for item in (summary.get("qualifiers") or [])[:4]:
            if not isinstance(item, dict):
                continue
            qualifiers.append({
                key: item.get(key)
                for key in (
                    "quality", "polarity", "negated", "negation_marker",
                    "context", "subject_scope", "subject_scope_omitted",
                    "surface_form", "source_pointer",
                )
                if item.get(key) not in (None, "")
            })
        return {
            "state": summary.get("state", "unknown"),
            "reason": summary.get("reason", ""),
            "qualifier_count": summary.get("qualifier_count", len(qualifiers)),
            "truncated": bool(summary.get("truncated")) or len(
                summary.get("qualifiers") or []) > len(qualifiers),
            "polarity_counts": summary.get("polarity_counts", {}),
            "mixed_feedback": bool(summary.get("mixed_feedback")),
            "qualifiers": qualifiers,
            "uncertainty": "adjective wording only; not a verified functional outcome",
        }

    @staticmethod
    def _candidate_contradictions(
        historical_evidence: Dict[str, Any],
        runtime_evidence: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Surface already-attached conflicting evidence; infer nothing new.

        Only contradictions that are directly observable in evidence already
        bound to this candidate are reported.  No score, rank, or validity is
        changed, and no causal relationship is inferred.  Conflicting
        source-reported outcomes are kept visible without precedence.
        """
        observed: List[Dict[str, Any]] = []
        outcomes = sorted({
            str(record.get("source_reported_outcome"))
            for record in historical_evidence.get("records", []) or []
            if isinstance(record, dict) and record.get("source_reported_outcome")
        })
        if len(outcomes) > 1:
            observed.append({
                "kind": "conflicting_source_reported_outcomes",
                "values": outcomes,
                "precedence": "none_inferred",
                "source_class": "source_reported",
            })
        revision_states = sorted({
            str(record.get("code_revision_state"))
            for record in historical_evidence.get("records", []) or []
            if isinstance(record, dict) and record.get("code_revision_state")
        })
        if "stale" in revision_states and "current" in revision_states:
            observed.append({
                "kind": "mixed_history_revision_states",
                "values": revision_states,
                "precedence": "current_source_prevails_for_currentness",
                "source_class": "structural_currentness",
            })
        episode_states = sorted({
            str((episode.get("causality_assessment") or {}).get("state"))
            for episode in historical_evidence.get("episodes", []) or []
            if isinstance(episode, dict) and episode.get("causality_assessment")
        })
        opposing = [
            state for state in episode_states
            if state in {"user_reported_regression", "user_reported_rejection"}
        ]
        accepting = [
            state for state in episode_states
            if state == "user_reported_acceptance"
        ]
        if opposing and accepting:
            observed.append({
                "kind": "conflicting_user_reactions",
                "values": episode_states,
                "precedence": "none_inferred",
                "source_class": "source_reported",
            })
        # A single user turn can report both a regression and an acceptance
        # ("X broke again but Y works now").  The episode assessment picks one
        # by list order; surface that the source turn was itself mixed so the
        # implicit ordering is never mistaken for a settled outcome.
        negative_types = {"regression_report", "failure_report", "rejection"}
        positive_types = {"acceptance_report"}
        for episode in historical_evidence.get("episodes", []) or []:
            if not isinstance(episode, dict):
                continue
            kinds = {
                str(signal.get("type"))
                for signal in episode.get("reaction_signals", []) or []
                if isinstance(signal, dict) and signal.get("type")
            }
            if kinds & negative_types and kinds & positive_types:
                observed.append({
                    "kind": "mixed_reaction_within_one_episode",
                    "values": sorted(kinds),
                    "episode_id": episode.get("episode_id"),
                    "precedence": "none_inferred",
                    "source_class": "source_reported",
                })
                break
        runtime_state = str(runtime_evidence.get("state") or "")
        if runtime_state in {"stale", "expired", "workspace_mismatch", "unverified_source"}:
            observed.append({
                "kind": "runtime_observation_not_current",
                "values": [runtime_state],
                "precedence": "observation_not_current",
                "source_class": "runtime_observation",
            })
        # Supersession is a canonical currentness rule: current workspace state
        # takes precedence over a stale historical locality.  It is surfaced
        # ONLY from an exact `superseded_by` already present on a bound record,
        # and it carries that record's own source pointer and currentness so the
        # claim is auditable through the candidate's drill-down.  No producer,
        # contract, backfill, or inference is introduced here; a record without
        # the field contributes nothing and no precedence is ever invented.
        superseded_sources: List[Dict[str, Any]] = []
        for record in historical_evidence.get("records", []) or []:
            if not isinstance(record, dict):
                continue
            value = record.get("superseded_by")
            values: List[str] = []
            if isinstance(value, str) and value.strip():
                values = [value.strip()]
            elif isinstance(value, (list, tuple)):
                values = [str(item).strip() for item in value if str(item).strip()]
            if not values:
                continue
            pointer = record.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            superseded_sources.append({
                "values": sorted(set(values)),
                "source_pointer": {
                    key: pointer.get(key) for key in (
                        "artifact", "event_id", "thread_id", "turn_id",
                        "message_id", "text_sha256",
                    ) if pointer.get(key) is not None
                },
                "code_revision_state": record.get("code_revision_state"),
                "source_code_sha256": record.get("source_code_sha256"),
                "current_source_sha256": record.get("current_source_sha256"),
                "timestamp": record.get("timestamp"),
            })
        if superseded_sources:
            observed.append({
                "kind": "superseded_locality",
                "values": sorted({
                    item for source in superseded_sources
                    for item in source["values"]
                }),
                "precedence": "current_source_prevails_for_currentness",
                "source_class": "source_reported",
                "sources": superseded_sources,
            })
        return {
            "state": "available" if observed else "none_observed",
            "observed": observed,
            "basis": "evidence already bound to this candidate",
            "independent_verification": "not_established",
        }

    @staticmethod
    def _merge_candidate_contradictions(
        existing: Any, derived: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Preserve direct currentness conflicts while adding history/runtime ones."""
        import json

        existing = existing if isinstance(existing, dict) else {}
        derived = derived if isinstance(derived, dict) else {}
        observations: List[Dict[str, Any]] = []
        seen = set()
        for source in (existing, derived):
            rows = source.get("observed")
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    identity = json.dumps(row, sort_keys=True, ensure_ascii=True)
                except (TypeError, ValueError):
                    continue
                if identity not in seen:
                    seen.add(identity)
                    observations.append(dict(row))
        result = dict(derived)
        result["state"] = "available" if observations else str(
            derived.get("state") or existing.get("state") or "none_observed"
        )
        result["observed"] = observations
        if existing.get("basis") and not result.get("basis"):
            result["basis"] = existing["basis"]
        if existing.get("independent_verification"):
            result["independent_verification"] = existing["independent_verification"]
        return result

    @staticmethod
    def _candidate_evidence_coverage(
        candidate_evidence: Dict[str, Any],
        historical_evidence: Dict[str, Any],
        runtime_evidence: Dict[str, Any],
        activation_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Report what evidence each source did and did not supply.

        Absence is coverage information, never negative evidence: a source with
        no qualifying record is reported ``unknown``/``unavailable``, not
        ``absent``.  This makes selective drill-down possible without turning a
        missing optional producer into a rejection.
        """

        def source_state(value: Dict[str, Any], *fallback_keys: str) -> str:
            state = value.get("state")
            if state:
                return str(state)
            for key in fallback_keys:
                if value.get(key):
                    return str(value[key])
            return "unknown"

        clusters = candidate_evidence.get("clusters")
        clusters = clusters if isinstance(clusters, list) else []
        contributions = sum(
            len(cluster.get("contributions", []) or [])
            for cluster in clusters if isinstance(cluster, dict)
        )
        matched = candidate_evidence.get("matched_query_terms") or []
        unmatched = candidate_evidence.get("unmatched_query_terms") or []
        # Physical identity is the candidate's own ``source_objects`` record.
        # ``source_provenance`` carries no top-level ``state``, so reading it
        # directly always reported ``unknown`` even when the exact candidate
        # source record was present and current.  Fall back to the artifact-level
        # provenance state (and then to ``unknown``) when the candidate has no
        # exact record, so absence still reads as unknown, never as negative.
        provenance = candidate_evidence.get("source_provenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        source_objects = provenance.get("source_objects")
        source_objects = source_objects if isinstance(source_objects, dict) else {}
        candidate_id = str(candidate_evidence.get("candidate_node_id") or "").strip()
        identity_record = source_objects.get(candidate_id) if candidate_id else None
        identity_record = identity_record if isinstance(identity_record, dict) else None
        physical_identity_state = (
            source_state(identity_record) if identity_record
            else source_state(provenance)
        )
        coverage = {
            "schema": "pecs.candidate_evidence_coverage.v1",
            "physical_identity": {
                "state": physical_identity_state,
            },
            "static_topology": {
                "state": "available" if clusters else "unknown",
                "cluster_count": len(clusters),
                "contribution_count": contributions,
            },
            "runtime_observation": {
                "state": source_state(runtime_evidence),
                "record_count": int(runtime_evidence.get("record_count") or 0),
            },
            "runtime_activation": {
                "state": source_state(activation_context),
                "record_count": int(activation_context.get("record_count") or 0),
            },
            "chat_history": {
                "state": source_state(historical_evidence),
                "record_count": int(historical_evidence.get("total_record_count") or 0),
                "truncated": bool(historical_evidence.get("truncated")),
            },
            "conversation_episodes": {
                "state": (
                    "available"
                    if int(historical_evidence.get("episode_count") or 0) > 0
                    else "unknown"
                ),
                "episode_count": int(historical_evidence.get("episode_count") or 0),
                "truncated": bool(historical_evidence.get("episodes_truncated")),
            },
            "query_concept_coverage": {
                "matched_count": len(matched) if isinstance(matched, list) else 0,
                "not_found_count": len(unmatched) if isinstance(unmatched, list) else 0,
                "note": (
                    "not_found is candidate-local absence of qualifying evidence, "
                    "not proof the concept is missing from the workspace"
                ),
            },
            "absent_sources_are_not_negative": True,
        }
        return coverage

    @classmethod
    def _derive_terms(cls, query: str) -> List[str]:
        from pecs_query.query_parser import QueryParser

        return QueryParser.search_terms(str(query or ""))

    @classmethod
    def _profile_limits(cls, profile_name: str) -> Dict[str, int]:
        from integrations.pecs_lite_projection_hardener import ProjectionHardener

        mapping = {
            "small": ProjectionHardener.LIMITS[ProjectionProfile.SMALL],
            "small_local": ProjectionHardener.LIMITS[ProjectionProfile.SMALL],
            "medium": ProjectionHardener.LIMITS[ProjectionProfile.MEDIUM],
            "medium_local": ProjectionHardener.LIMITS[ProjectionProfile.MEDIUM],
            "large": ProjectionHardener.LIMITS[ProjectionProfile.LARGE],
            "large_local": ProjectionHardener.LIMITS[ProjectionProfile.LARGE],
            "frontier_online": ProjectionHardener.LIMITS[ProjectionProfile.FRONTIER_ONLINE],
            "reasoning_frontier": ProjectionHardener.LIMITS[ProjectionProfile.REASONING_FRONTIER],
            "agentic_frontier": ProjectionHardener.LIMITS[ProjectionProfile.AGENTIC_FRONTIER],
        }
        return mapping.get(profile_name, mapping["small_local"])

    @staticmethod
    def _query_graph_node_floor(query: str) -> int:
        """Keep acronym-backed subsystem candidates inside the bounded graph page."""
        from pecs_query.query_parser import QueryParser

        # A 14-node page covers the parent Auto-Toc route, but the real Beta 2
        # graph buries the active extractor behind additional UI wrappers.
        # A bounded 24-node page was measured to include that same-file route
        # while keeping discovery limited for small-profile consumers.
        return 24 if QueryParser.parse(query).acronym_compounds else 10

    @staticmethod
    def _validated_parent_history_context(
        context: Any, workspace_root: str, query: str,
    ) -> Optional[Dict[str, Any]]:
        """Reuse facade history work only for this unchanged source snapshot."""
        if not isinstance(context, dict):
            return None
        try:
            root = Path(workspace_root).resolve()
            if (
                Path(str(context.get("workspace_root") or "")).resolve() != root
                or context.get("query") != query
            ):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
        history_adapter = context.get("history_adapter")
        if not isinstance(history_adapter, PECSProQueryAdapter):
            return None
        if history_adapter.workspace_root != root:
            return None
        history_lookup = context.get("history_lookup")
        episode_evidence = context.get("episode_evidence")
        artifact_status = context.get("artifact_read_status")
        if (
            not isinstance(history_lookup, dict)
            or not isinstance(episode_evidence, dict)
            or not isinstance(artifact_status, dict)
        ):
            return None

        # The context is request-local. Recheck the exact protected artifacts
        # before reuse so a concurrent history update falls back to a fresh
        # adapter/episode build instead of silently using stale evidence.
        from pecs_pro.secure_fs import (
            ManagedArtifactReadError, managed_artifact_max_bytes,
            read_workspace_artifact,
        )
        for relative in (
            ".pecs/continuity/conversation_history_index.json",
            ".pecs/ai_chat_history.json",
        ):
            expected = artifact_status.get(relative)
            expected = expected if isinstance(expected, dict) else {}
            expected_state = expected.get("state")
            if expected_state == "missing":
                try:
                    read_workspace_artifact(
                        root, relative, max_bytes=managed_artifact_max_bytes(relative),
                    )
                except ManagedArtifactReadError as exc:
                    if exc.reason == "artifact_missing":
                        continue
                except (OSError, RuntimeError, ValueError):
                    pass
                return None
            if expected_state != "loaded" or not expected.get("sha256"):
                return None
            try:
                raw, _metadata = read_workspace_artifact(
                    root, relative, max_bytes=managed_artifact_max_bytes(relative),
                )
            except (ManagedArtifactReadError, OSError, RuntimeError, ValueError):
                return None
            if hashlib.sha256(raw).hexdigest() != expected.get("sha256"):
                return None
        return context

    @classmethod
    def _map_profile_name(cls, profile_name: str) -> str:
        canonical = {
            "small": "small_local",
            "medium": "medium_local",
            "large": "large_local",
            "execution": "large_local",
            "frontier": "frontier_online",
        }
        return canonical.get(profile_name, profile_name)

    @classmethod
    def _build_projection_from_pipeline(
        cls,
        workspace_root: str,
        query: str,
        identity: Dict[str, Any],
        query_source: str,
        capability_bundle: Dict[str, Any],
        include_diagnostics: bool,
        search_breadth: int = 0,
        quarantine: Optional[List[str]] = None,
        request_id: str = "",
        materialization_offset: int = 0,
        materialization_ids: Optional[List[str]] = None,
        materialize_source_candidates: bool = True,
        source_manifest_limit: int = 12,
        current_source_graph_preflight: Optional[Callable[..., Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        from pecs_query.pipeline import PECSQueryPipeline
        from pecs_query.behavior_grounding import CurrentSourceBehaviorRequestCache
        from integrations.pecs_context_validation import DEFAULT_ACCEPTANCE_THRESHOLD
        from integrations.pecs_lite_projection_hardener import (
            ProjectionExporter,
            ProjectionHardener,
            ProjectionMetrics,
            ProjectionProfile,
            QueryFlowDiagnostics,
        )

        workspace_path = Path(workspace_root).resolve()
        behavior_cache = CurrentSourceBehaviorRequestCache()
        pipeline = PECSQueryPipeline(workspace_path)
        terms = cls._derive_terms(query)

        profile_name = capability_bundle.get("projection_profile", {}).get("profile", "small_local")
        profile_name = cls._map_profile_name(profile_name)
        limits = cls._profile_limits(profile_name)
        max_nodes = max(10, limits.get("primary_targets", 3) + limits.get("secondary_neighbors", 2) + 5)
        max_nodes = max(max_nodes, cls._query_graph_node_floor(query))

        # Recovery widening: a bounded search_breadth (1 or 2) lets a recovery
        # run look beyond the rejected projection without changing the
        # underlying projection/locality algorithm. Default 0 preserves the
        # existing behaviour exactly.
        search_breadth = max(0, int(search_breadth or 0))
        from pecs_query.query_parser import QueryParser
        has_acronym_concept = bool(QueryParser.parse(query).acronym_compounds)
        # Keep a specific acronym-backed subsystem candidate in the result
        # alongside a higher lexical-overlap cluster. Candidate evidence
        # scoring can then rank the exact concept above broad term matches.
        max_clusters = min(
            3,
            max(1 + search_breadth, 2 if has_acronym_concept else 1),
        )
        max_nodes = max_nodes + (search_breadth * 8)
        max_depth = min(4, 2 + search_breadth)

        result = pipeline.query(
            terms=terms,
            max_clusters=max_clusters,
            max_nodes=max_nodes,
            max_depth=max_depth,
            quarantine=quarantine,
            query_text=query,
        )

        source_index_manifest = result.pop("_source_symbol_index_manifest", None)
        nav_graph = result.get("navigation_graph")
        nav_nodes = nav_graph.get("nodes", {}) if isinstance(nav_graph, dict) else {}
        graph_rows = []
        for node_id, node in nav_nodes.items() if isinstance(nav_nodes, dict) else []:
            if not isinstance(node, dict):
                continue
            metadata = node.get("metadata") if isinstance(node.get("metadata"), dict) else {}
            relative = str(node.get("file_path") or "").replace("\\", "/")
            line_range = node.get("line_range")
            if isinstance(line_range, dict):
                line_range = dict(line_range)
            else:
                line_range = {"start": getattr(line_range, "start", None), "end": getattr(line_range, "end", None)}
            digest = str(metadata.get("source_sha256") or "")
            graph_rows.append({
                "node_id": str(node_id), "file": relative, "line_range": line_range,
                "probable_class": str(metadata.get("class_name") or ""),
                "probable_method": str(metadata.get("method_name") or ""),
                "projection_source_sha256": digest,
                "source_pointer": {
                    "workspace_root": str(Path(workspace_root).resolve()),
                    "file": relative, "line_range": line_range,
                    "source_sha256": digest,
                },
                "candidate_bound_evidence": metadata.get("candidate_bound_evidence"),
            })

        if result.get("source_candidates") and isinstance(nav_graph, dict):
            primary_ids = {
                str(node.get("node_id") or "")
                for node in nav_nodes.values() if isinstance(node, dict)
            }
            primary_source_rows = [
                item for item in result["source_candidates"]
                if isinstance(item, dict) and str(item.get("node_id") or "") in primary_ids
            ]
            if primary_source_rows:
                # Preserve the exact existing static join and evidence dimensions
                # for real graph candidates before trimming rich source details.
                pre_scoring_projection = {
                    "workspace_root": workspace_root,
                    "canonical_query": {"issue": query},
                    "runtime_targets": [graph_rows_by_id for graph_rows_by_id in graph_rows],
                    "source_candidates": primary_source_rows,
                    "locality_assessment": {},
                }
                cls._apply_candidate_evidence_scores(pre_scoring_projection)
                scored_by_id = {
                    str(item.get("candidate_id") or item.get("node_id") or ""): item
                    for item in pre_scoring_projection["source_candidates"]
                }
                for row in primary_source_rows:
                    scored = scored_by_id.get(str(row.get("node_id") or ""))
                    if isinstance(scored, dict):
                        row.update(scored)
            scored_source_rows = primary_source_rows
            deferred_source_rows = [
                item for item in result.get("source_candidates", []) or []
                if isinstance(item, dict) and item not in primary_source_rows
            ]
            result["source_candidates"] = scored_source_rows + deferred_source_rows

        graph_preflight_summary = {"state": "not_requested"}
        first_preflight_identities: set[tuple[Any, ...]] = set()
        if callable(current_source_graph_preflight):
            graph_rows, graph_preflight_summary = cls._preflight_child_current_source_routes(
                result.get("source_candidates", []) or [], graph_rows, query,
                workspace_root, current_source_graph_preflight, quarantine,
                attempted_candidate_identities=first_preflight_identities,
                behavior_cache=behavior_cache,
            )

        manifest_started = time.perf_counter()
        source_candidates, source_manifest, manifest_counts = cls._source_manifest_boundary(
            result.get("source_candidates", []),
            graph_rows,
            query=query,
            workspace_root=workspace_root,
            quarantine=quarantine,
            recovery_offset=materialization_offset,
            materialization_ids=materialization_ids,
            materialization_limit=source_manifest_limit,
            materialize=materialize_source_candidates,
            behavior_cache=behavior_cache,
        )
        materialized_preflight_summary = {"state": "not_requested"}
        selected_needing_preflight, skipped_prior_preflight = (
            cls._selected_candidates_needing_preflight(
                source_candidates, Path(workspace_root), first_preflight_identities,
            )
        )
        materialized_preflight_summary["skipped_prior_exact_identity_count"] = (
            skipped_prior_preflight
        )
        if callable(current_source_graph_preflight) and selected_needing_preflight:
            selected_graph_rows, materialized_preflight_summary = (
                cls._preflight_child_current_source_routes(
                    selected_needing_preflight, graph_rows, query, workspace_root,
                    current_source_graph_preflight, quarantine,
                    behavior_cache=behavior_cache,
                )
            )
            materialized_preflight_summary["skipped_prior_exact_identity_count"] = (
                skipped_prior_preflight
            )
            selected_graph_by_id = {
                str(row.get("candidate_id") or row.get("node_id") or ""): row
                for row in selected_graph_rows
                if isinstance(row, dict) and row.get("has_verified_path") is True
            }
            for candidate in source_candidates:
                if not isinstance(candidate, dict):
                    continue
                candidate_id = str(
                    candidate.get("candidate_id") or candidate.get("node_id") or ""
                )
                refreshed = selected_graph_by_id.get(candidate_id)
                if not isinstance(refreshed, dict):
                    continue
                refreshed_evidence = refreshed.get("candidate_bound_evidence")
                refreshed_evidence = (
                    refreshed_evidence if isinstance(refreshed_evidence, dict) else {}
                )
                existing_evidence = candidate.get("candidate_bound_evidence")
                existing_evidence = (
                    dict(existing_evidence) if isinstance(existing_evidence, dict) else {}
                )
                for key in (
                    "candidate_node_id", "candidate_wiring",
                    "candidate_wiring_summary", "current_source_preflight",
                    "static_graph_evidence",
                ):
                    if key in refreshed_evidence:
                        existing_evidence[key] = refreshed_evidence[key]
                candidate["candidate_bound_evidence"] = existing_evidence
                candidate["same_scope_graph_node_id"] = refreshed.get(
                    "same_scope_graph_node_id"
                )
                candidate["topology_state"] = "current_source_static_possible_wiring"
        result["source_candidates"] = source_candidates
        result["source_candidate_manifest"] = source_manifest
        result["source_candidate_manifest_summary"] = manifest_counts
        if callable(current_source_graph_preflight):
            result["source_graph_preflight_summary"] = graph_preflight_summary
            result["materialized_source_graph_preflight_summary"] = (
                materialized_preflight_summary
            )
        result["_source_symbol_index_manifest"] = source_index_manifest
        manifest_counts["boundary_ms"] = round((time.perf_counter() - manifest_started) * 1000.0, 3)
        if not result.get("navigation_graph"):
            # Keep the normal envelope and telemetry for a no-match result.
            # Never substitute unrelated historical context for an empty search.
            result["navigation_graph"] = {"nodes": {}, "edges": {}}

        nav_graph = result.get("navigation_graph", {})
        nodes = nav_graph.get("nodes", {})

        # Quarantine filter (genuine re-search): PECS_IDs and file paths that
        # were rejected earlier in this query execution are excluded so the
        # pipeline cannot simply rediscover the same invalid evidence.
        from pecs_query.evidence_contract import explicit_symbols, locality_identity
        quarantine_normalized = {locality_identity(item) for item in (quarantine or [])}
        explicit_symbol_identities = {
            locality_identity(value) for value in explicit_symbols(query)
        }

        def _is_quarantined(node_id: str, node: Dict[str, Any]) -> bool:
            return (locality_identity(node_id) in quarantine_normalized
                    or locality_identity(node.get("file_path") or node_id) in quarantine_normalized)

        # Keep correlated seed nodes ahead of uncorrelated locality expansion.
        # Graph confidence describes node validity, not query relevance.
        scored_nodes = []
        for node_id, node in nodes.items():
            if _is_quarantined(str(node_id), node if isinstance(node, dict) else {}):
                continue
            node_metadata = node.get("metadata", {}) if isinstance(node, dict) else {}
            confidence = float(
                node_metadata.get(
                    "correlation_score",
                    0.0,
                )
                or 0.0
            )
            has_correlation = "correlation_score" in node_metadata
            scored_nodes.append((has_correlation, confidence, node_id, node))
        from pecs_query.evidence_contract import locality_identity as canonical_identity, explicit_files
        exact = {canonical_identity(x) for x in explicit_files(query)}
        requirements = result.get("query_requirements", {})
        direct_files = {f for alternatives in requirements.values() for f in alternatives}
        scored_nodes.sort(key=lambda item: (
            -int(canonical_identity(item[3].get("file_path", "")) in exact),
            -int(item[3].get("file_path") in direct_files),
            -int(item[0]), -item[1], item[2]))

        primary_limit = limits.get("primary_targets", 3)
        secondary_limit = limits.get("secondary_neighbors", 2)

        # Never manufacture relevance from the default structural confidence.
        distinct = []
        seen_localities = set()
        for item in scored_nodes:
            file = item[3].get("file_path") or item[2]
            metadata = item[3].get("metadata", {}) if isinstance(item[3], dict) else {}
            line_range = item[3].get("line_range", {}) if isinstance(item[3], dict) else {}
            node_type = str(item[3].get("node_type") or "").casefold()
            class_name = str(metadata.get("class_name") or "")
            if (
                node_type == "class"
                and canonical_identity(class_name) not in explicit_symbol_identities
            ):
                # Keep class-only topology nodes out of ordinary semantic
                # locality candidates. Exact class/type requests still pass.
                continue
            locality = (
                file,
                node_type or "unknown",
                class_name,
                metadata.get("method_name", "") or "",
                line_range.get("start", 1),
                line_range.get("end", 1),
            )
            if (locality not in seen_localities and item[0] and item[1] > 0
                    and (not requirements or file in direct_files)):
                distinct.append(item)
                seen_localities.add(locality)
        primary_nodes = distinct[:primary_limit]
        secondary_nodes = distinct[primary_limit:primary_limit + secondary_limit]
        selected_node_ids = {item[2] for item in distinct}
        advisory_localities: List[Dict[str, Any]] = []
        if requirements and primary_limit > 0:
            for has_correlation, score, node_id, node in scored_nodes:
                if len(advisory_localities) >= min(3, primary_limit):
                    break
                if not has_correlation or score <= 0 or node_id in selected_node_ids:
                    continue
                file_path = str(node.get("file_path") or "")
                if not file_path or file_path in direct_files:
                    continue
                metadata = node.get("metadata", {})
                if not isinstance(metadata, dict):
                    continue
                class_name = str(metadata.get("class_name") or "")
                if (
                    str(node.get("node_type") or "").casefold() == "class"
                    and canonical_identity(class_name) not in explicit_symbol_identities
                ):
                    continue
                source_sha256 = str(metadata.get("source_sha256") or "")
                line_range = node.get("line_range", {})
                if (
                    not source_sha256
                    or not isinstance(line_range, dict)
                    or not isinstance(line_range.get("start"), int)
                    or not isinstance(line_range.get("end"), int)
                    or line_range["start"] < 1
                    or line_range["end"] < line_range["start"]
                ):
                    continue
                evidence = metadata.get("candidate_bound_evidence")
                evidence = evidence if isinstance(evidence, dict) else {}
                provenance = evidence.get("source_provenance")
                provenance = provenance if isinstance(provenance, dict) else {}
                source_objects = provenance.get("source_objects")
                source_objects = source_objects if isinstance(source_objects, dict) else {}
                source_record = source_objects.get(node_id)
                source_record = source_record if isinstance(source_record, dict) else {}
                source_range = source_record.get("source_range")
                if (
                    source_record.get("state") != "available"
                    or source_record.get("current_source_sha256") != source_sha256
                    or source_range != line_range
                ):
                    continue
                advisory_localities.append({
                    "file": file_path,
                    "probable_file": file_path,
                    "probable_class": class_name,
                    "probable_method": str(metadata.get("method_name", "") or ""),
                    "related_objects": list(metadata.get("related_objects", []) or []),
                    "line_range": dict(line_range),
                    "node_type": node.get("node_type", "unknown"),
                    "node_id": node_id,
                    "relevance_score": round(score, 6),
                    "confidence_semantics": "structural_query_relevance_not_probability",
                    "authority_type": "advisory",
                    "recommendation": False,
                    "validation_state": "not_authoritative",
                    "uncertainty_reason": (
                        "correlated source locality did not satisfy direct requirement mapping"
                    ),
                    "source_pointer": {
                        "file": file_path,
                        "line_range": dict(line_range),
                        "source_sha256": source_sha256,
                        "node_id": node_id,
                    },
                })

        primary_targets: List[str] = []
        secondary_neighbors: List[str] = []
        runtime_targets: List[Dict[str, Any]] = []

        for idx, (_has_correlation, confidence, node_id, node) in enumerate(primary_nodes):
            file_path = node.get("file_path") or node_id
            metadata = node.get("metadata", {}) if isinstance(node.get("metadata", {}), dict) else {}
            primary_targets.append(str(file_path))
            target = {
                "file": str(file_path),
                "probable_file": str(file_path),
                "probable_class": str(metadata.get("class_name", "") or ""),
                "probable_method": str(metadata.get("method_name", "") or ""),
                "related_objects": list(metadata.get("related_objects", []) or []),
                "confidence": round(max(0.0, min(1.0, confidence)), 3),
                "line_range": node.get("line_range", {"start": 1, "end": 1}),
                "node_type": node.get("node_type", "unknown"),
                "node_id": node_id,
                "authority_type": "primary" if idx == 0 else "secondary",
                "evidence_type": "structural_correlation",
                "relevance_score": round(confidence, 6),
                "structural_confidence": node.get("metadata", {}).get("confidence", 0.0),
                "resolved_symbol": node.get("metadata", {}).get("resolved_symbol"),
                "projection_source_sha256": node.get("metadata", {}).get("source_sha256"),
                "candidate_bound_evidence": metadata.get("candidate_bound_evidence"),
                "locality_proximity": 0,
            }
            runtime_targets.append(target)

        for _has_correlation, _confidence, node_id, node in secondary_nodes:
            file_path = node.get("file_path") or node_id
            metadata = node.get("metadata", {}) if isinstance(node.get("metadata", {}), dict) else {}
            secondary_neighbors.append(str(file_path))
            runtime_targets.append({
                "file": str(file_path),
                "probable_file": str(file_path),
                "probable_class": str(metadata.get("class_name", "") or ""),
                "probable_method": str(metadata.get("method_name", "") or ""),
                "related_objects": list(metadata.get("related_objects", []) or []),
                "confidence": round(max(0.0, min(1.0, _confidence)), 3),
                "line_range": node.get("line_range", {"start": 1, "end": 1}),
                "node_type": node.get("node_type", "unknown"),
                "node_id": node_id,
                "authority_type": "neighbor",
                "evidence_type": "structural_correlation",
                "relevance_score": round(_confidence, 6),
                "structural_confidence": node.get("metadata", {}).get("confidence", 0.0),
                "resolved_symbol": node.get("metadata", {}).get("resolved_symbol"),
                "projection_source_sha256": node.get("metadata", {}).get("source_sha256"),
                "candidate_bound_evidence": metadata.get("candidate_bound_evidence"),
                "locality_proximity": 1,
            })

        projected_target_count = len(primary_targets)
        projected_secondary_count = len(secondary_neighbors)
        total_nodes = len(scored_nodes)
        max_budget = limits.get("token_budget", 2000)
        projected_token_estimate = min(
            max_budget,
            sum(
                max(1, t.get("line_range", {}).get("end", 1) - t.get("line_range", {}).get("start", 0) + 1)
                for t in runtime_targets
            )
            * 8,
        )
        locality_breadth_score = round(min(1.0, len(runtime_targets) / max(1, max_nodes)), 3)
        entropy_reduction_score = round(1.0 - locality_breadth_score, 3)

        metrics = ProjectionMetrics(
            profile=profile_name,
            projected_target_count=projected_target_count,
            projected_secondary_count=projected_secondary_count,
            projected_token_estimate=projected_token_estimate,
            runtime_zone_count=0,
            locality_breadth_score=locality_breadth_score,
            entropy_reduction_score=entropy_reduction_score,
            inactive_locality_suppressed=max(0, total_nodes - len(runtime_targets)),
            wrapper_expansion_depth=0,
            wrapper_expansion_count=0,
            has_confirmed_neighborhoods=False,
            progressive_locality_disclosure_applied=True,
            diagnostic_timestamp=datetime.utcnow().isoformat() + "Z",
        )

        authority_confidence = 0.0
        if runtime_targets:
            authority_confidence = sum(t.get("confidence", 0.0) for t in runtime_targets) / len(runtime_targets)
        best_relevance_score = max(
            (float(target.get("relevance_score") or 0.0) for target in runtime_targets),
            default=0.0,
        )
        locality_threshold = DEFAULT_ACCEPTANCE_THRESHOLD

        pecs_lite_status = {
            "runtime_observability_used": False,
            "engineering_continuity_used": False,
            "workspace_scan_performed": False,
            "symbol_resolution_used": any(t.get("node_type") in {"method", "function", "class"} for t in runtime_targets),
            "behavioral_analysis_used": False,
            "capability_detection_used": True,
            "authority_confidence": round(max(0.0, min(1.0, authority_confidence)), 3),
            "confidence_semantics": "structural_query_relevance_not_probability",
        }

        diagnostics = QueryFlowDiagnostics(
            queried_pecs_pro=True,
            workspace_scan_performed=False,
            topology_reconstructed=False,
            continuity_state_owned=False,
            projection_mode="query_driven",
            adapter_methods_called=["PECSQueryPipeline.query"],
            artifacts_accessed=[
                ".pecs/locality_index.json",
                ".pecs/topology_compact.json",
                ".pecs/source_symbol_index.json",
            ],
            artifacts_not_generated=[
                ".pecs/active_context.json",
                ".pecs/compact_bundle.json",
            ],
            timestamp=datetime.utcnow().isoformat() + "Z",
        )

        model_identity_input = {
            "model_name": identity["model_name"],
            "model_source": identity["model_source"],
            "provider": identity["provider"],
            "context_window": 0,
            "profile_class": identity["profile_class"],
            "local_vs_frontier": identity["local_vs_frontier"],
            "reasoning_capability_class": identity["reasoning_capability_class"],
        }

        projection = {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "disclaimer": "PECS-LITE is a stateless projection adapter. Edit workspace runtime modules, not .pecs files.",
            "profile": profile_name,
            "projection_profile": capability_bundle.get("projection_profile", {}),
            "model_detection": capability_bundle.get("model_detection", {}),
            "runtime_targets": runtime_targets,
            "advisory_localities": advisory_localities,
            "source_candidates": result.get("source_candidates", []),
            "source_candidate_manifest": result.get("source_candidate_manifest", []),
            "source_candidate_manifest_summary": result.get("source_candidate_manifest_summary", {}),
            "_source_symbol_index_manifest": result.get("_source_symbol_index_manifest"),
            "source_candidate_manifest": result.get("source_candidate_manifest", []),
            "source_candidate_manifest_summary": result.get("source_candidate_manifest_summary", {}),
            "_source_symbol_index_manifest": result.get("_source_symbol_index_manifest"),
            "source_index": result.get("source_index", {"state": "unknown"}),
            "locality_assessment": {
                "state": (
                    "candidate"
                    if result.get("source_candidates")
                    or any(
                        ProjectionHardener._has_current_source_support(target)
                        for target in runtime_targets
                    )
                    else "insufficient_locality"
                ),
                "best_relevance_score": round(best_relevance_score, 6),
                "threshold": locality_threshold,
                "confidence_semantics": "structural_query_relevance_not_probability",
                "state_basis": "current_source_evidence_presence",
                "structural_relevance_state": (
                    "above_threshold" if best_relevance_score >= locality_threshold
                    else "below_threshold"
                ),
                "acceptance_state": "not_established",
                "authority": "advisory_evidence",
                "reason": (
                    "current-source candidate evidence is available; structural score "
                    "is diagnostic only and does not certify functionality"
                    if result.get("source_candidates")
                    or any(
                        ProjectionHardener._has_current_source_support(target)
                        for target in runtime_targets
                    )
                    else "no current-source-backed candidate evidence is available"
                ),
            },
            "secondary_neighbors": secondary_neighbors,
            "likely_execution_cluster": "general_runtime",
            "possible_mutation_owner": "unknown",
            "wrapper_warning": False,
            "deterministic": True,
            "runtime_mode": "read_only",
            "artifact_writes": 0,
            "metrics": asdict(metrics),
            "diagnostics": asdict(diagnostics),
            "continuity_supporting_artifacts": [
                ".pecs/locality_index.json",
                ".pecs/topology_compact.json",
                ".pecs/source_symbol_index.json",
            ],
            "forbidden_mutation_prefixes": [".pecs/"],
            "confidence_projection": {},

            "pecs_lite_status": pecs_lite_status,
            "runtime_context": {
                "unknown_model_identity": identity.get("unknown_model_identity", False),
                "identity_missing_fields": identity.get("missing_fields", []),
                "model_identity_input": model_identity_input,
            },
            "evidence_fusion": {
                "schema": "pecs.evidence_fusion.v1",
                "deterministic": True,
                "weights": {},
                "ranked_files": [],
            },
            "authority_breakdown": [],
            "projection_provenance": result.get("artifact_provenance", {}),
            "authority_inputs": {"query_requirements": requirements,
                                 "requirement_authority": result.get("query_requirement_authority", {}),
                                 "basis": "structural_correlation", "runtime_confirmed": False},
            "consulted_artifacts": [
                ".pecs/locality_index.json",
                ".pecs/topology_compact.json",
                ".pecs/source_symbol_index.json",
            ],
            "influential_artifacts": [],
            "query_pipeline": {
                "query_terms": result.get("query_terms", []),
                "correlation_cluster_count": result.get("correlation_cluster_count", 0),
                "selected_cluster_count": result.get("selected_cluster_count", 0),
                "navigation_graph_node_count": nav_graph.get("node_count", 0),
                "navigation_graph_edge_count": nav_graph.get("edge_count", 0),
                "error": result.get("error", ""),
                "selected_edges": nav_graph.get("edges", {}),
                "selection_metadata": nav_graph.get("metadata", {}),
            },
        }
        projection["_forensic_trace"] = result.get("forensic_trace", {})

        # Serialized size is only needed as a metric; use json.dumps' C-backed
        # encoder while preserving the sorted JSON character-count semantics.
        payload_size = len(json.dumps(projection, sort_keys=True))
        elapsed_ms = 0  # computed by caller
        projection["pecs_lite_telemetry"] = {
            "runtime_invoked": True,
            "adapter_used": "PECSLiteRuntimeAdapter",
            "runtime_available": True,
            "projection_generated": True,
            "projection_schema": projection.get("schema"),
            "projection_generation_time_ms": elapsed_ms,
            "selected_projection_profile": profile_name,
            "model_detection": capability_bundle.get("model_detection", {}),
            "capability_classification": capability_bundle.get("projection_profile", {}),
            "profile_class": "frontier" if profile_name in {"frontier_online", "reasoning_frontier", "agentic_frontier", "large_local"} else "local",
            "reasoning_capability_class": (
                "small" if profile_name == "small_local" else "medium" if profile_name == "medium_local" else "frontier"
            ),
            "unknown_model_identity": identity.get("unknown_model_identity", False),
            "identity_missing_fields": identity.get("missing_fields", []),
            "model_identity_input": model_identity_input,
            "deterministic_narrowing_activated": True,
            "progressive_disclosure_activated": True,
            "token_budget_selected": max_budget,
            "candidate_count": len(runtime_targets),
            "source_candidate_count": len(projection.get("source_candidates", [])),
            "primary_locality_selected": primary_targets,
            "secondary_locality_selected": secondary_neighbors,
            "payload_size": payload_size,
            "export_mode": "in_memory",
            "compressed_continuity_size": 0,
            "topology_size": 0,
            "continuity_size": 0,
            "diagnostics_included": include_diagnostics,
            "projection_delivered": True,
            "fallback_triggered": False,
            "repository_search_allowed": False,
            "pecs_bypass_reason": "",
            "projection_rejected_reason": "",
            "run_index": search_breadth,
        }

        projection["final_emission_observability"] = {
            "profile_class": projection["pecs_lite_telemetry"]["profile_class"],
            "reasoning_capability_class": projection["pecs_lite_telemetry"]["reasoning_capability_class"],
            "token_budget_selected": max_budget,
            "model_identity_input": model_identity_input,
            "locality_entropy_before": locality_breadth_score,
            "locality_entropy_after": max(0.0, locality_breadth_score - entropy_reduction_score),
            "authority_concentration_score": authority_confidence,
            "cognition_survivability_summary": {},
            "preserved_advisory_modes": [],
            "removed_advisory_modes": [],
            "suppression_reason_breakdown": {},
            "advisory_signal_priority": [],
            "authority_confidence_band": "high" if authority_confidence >= 0.7 else "medium" if authority_confidence >= 0.4 else "low",
            "cognition_density_score": 0.0,
            "topology_noise_ratio": 0.0,
        }

        return projection

    @classmethod
    def build_projection(
        cls,
        workspace_root: str,
        query: str,
        model_name: str = "",
        model_source: str = "",
        context_window: int = 0,
        model_size: str = "small",
        provider: str = "",
        profile_class: str = "",
        local_vs_frontier: str = "",
        reasoning_capability_class: str = "",
        query_source: str = "unknown",
        request_id: str = "",
        consumer_decision: Optional[Dict[str, Any]] = None,
        include_diagnostics: bool = True,
        search_breadth: int = 0,
    ) -> Dict[str, Any]:
        """Build a PECS projection without the mandatory validation gate.

        Kept for direct callers that intentionally bypass the safety gate.
        All normal consumer entry points should use ``build_projection_safe``,
        which applies mandatory context validation and bounded recovery.
        """
        return cls._build_projection_inner(
            workspace_root=workspace_root,
            query=query,
            model_name=model_name,
            model_source=model_source,
            context_window=context_window,
            model_size=model_size,
            provider=provider,
            profile_class=profile_class,
            local_vs_frontier=local_vs_frontier,
            reasoning_capability_class=reasoning_capability_class,
            query_source=query_source,
            request_id=request_id,
            consumer_decision=consumer_decision,
            include_diagnostics=include_diagnostics,
            search_breadth=search_breadth,
        )

    @classmethod
    def _build_projection_inner(
        cls,
        workspace_root: str,
        query: str,
        model_name: str = "",
        model_source: str = "",
        context_window: int = 0,
        model_size: str = "small",
        provider: str = "",
        profile_class: str = "",
        local_vs_frontier: str = "",
        reasoning_capability_class: str = "",
        query_source: str = "unknown",
        request_id: str = "",
        consumer_decision: Optional[Dict[str, Any]] = None,
        include_diagnostics: bool = True,
        search_breadth: int = 0,
        quarantine: Optional[List[str]] = None,
        materialization_offset: int = 0,
        materialization_ids: Optional[List[str]] = None,
        materialize_source_candidates: bool = True,
        source_manifest_limit: int = 12,
        current_source_graph_preflight: Optional[Callable[..., Any]] = None,
        parent_history_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from integrations.pecs_lite_projection_hardener import CapabilityClassifier, ProjectionProfile

        identity = cls._normalize_identity(
            model_name=model_name,
            model_source=model_source,
            provider=provider,
            profile_class=profile_class,
            local_vs_frontier=local_vs_frontier,
            reasoning_capability_class=reasoning_capability_class,
            model_size=model_size,
            context_window=context_window,
        )

        if identity["unknown_model_identity"]:
            emit_runtime_event(
                subsystem="PECS_LITE_ADAPTER",
                event="unknown_model_identity",
                payload={
                    "workspace": str(workspace_root),
                    "adapter_used": "PECSLiteRuntimeAdapter",
                    "query": query,
                    "query_source": query_source,
                    "missing_fields": identity.get("missing_fields", []),
                    "model_identity_input": {
                        "model_name": identity.get("model_name", ""),
                        "model_source": identity.get("model_source", ""),
                        "provider": identity.get("provider", ""),
                        "profile_class": identity.get("profile_class", "unknown"),
                        "local_vs_frontier": identity.get("local_vs_frontier", "unknown"),
                        "reasoning_capability_class": identity.get("reasoning_capability_class", "unknown"),
                    },
                    "conservative_shaping": True,
                },
                workspace_root=Path(workspace_root),
            )

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="projection_request_received",
            payload={
                "query_source": query_source,
                "issue_query": query,
                "model_name": identity["model_name"],
                "model_source": identity["model_source"],
                "provider": identity["provider"],
                "context_window": context_window,
                "model_size": model_size,
                "profile_class": identity["profile_class"],
                "local_vs_frontier": identity["local_vs_frontier"],
                "reasoning_capability_class": identity["reasoning_capability_class"],
                "unknown_model_identity": identity["unknown_model_identity"],
                "identity_missing_fields": identity["missing_fields"],
                "model_identity_input": {
                    "model_name": identity["model_name"],
                    "model_source": identity["model_source"],
                    "provider": identity["provider"],
                    "context_window": context_window,
                    "local_vs_frontier": identity["local_vs_frontier"],
                    "profile_class": identity["profile_class"],
                    "reasoning_capability_class": identity["reasoning_capability_class"],
                },
            },
            workspace_root=Path(workspace_root),
        )

        start_time = time.perf_counter()
        classification_model_name = identity["model_name"] if identity["model_name"] else "unknown"
        classification_model_source = identity["model_source"] if identity["model_source"] else "unknown"
        classification_model_size = model_size if model_size else "small"
        capability_bundle = CapabilityClassifier.classify(
            model_name=classification_model_name,
            model_source=classification_model_source,
            context_window=context_window,
            model_size_hint=classification_model_size,
            profile_class_hint=identity["profile_class"],
            local_vs_frontier=identity["local_vs_frontier"],
            reasoning_capability_class=identity["reasoning_capability_class"],
        )

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="capability_classification_completed",
            payload={
                "projection_profile": capability_bundle.get("projection_profile", {}),
                "model_detection": capability_bundle.get("model_detection", {}),
                "profile_class": "frontier" if capability_bundle.get("projection_profile", {}).get("profile") in {"frontier_online", "reasoning_frontier", "agentic_frontier", "large_local"} else "local",
                "reasoning_capability_class": (
                    "small"
                    if capability_bundle.get("projection_profile", {}).get("profile") == "small_local"
                    else "medium"
                    if capability_bundle.get("projection_profile", {}).get("profile") == "medium_local"
                    else "frontier"
                ),
            },
            workspace_root=Path(workspace_root),
        )

        profile_name = capability_bundle.get("projection_profile", {}).get("profile", "small_local")
        limits = cls._profile_limits(profile_name)

        # Primary path: canonical Query Pipeline.
        projection = None
        fallback_reason = ""
        try:
            projection = cls._build_projection_from_pipeline(
                workspace_root=workspace_root,
                query=query,
                identity=identity,
                query_source=query_source,
                capability_bundle=capability_bundle,
                include_diagnostics=include_diagnostics,
                search_breadth=search_breadth,
                quarantine=quarantine,
                request_id=request_id,
                materialization_offset=materialization_offset,
                materialization_ids=materialization_ids,
                materialize_source_candidates=materialize_source_candidates,
                source_manifest_limit=source_manifest_limit,
                current_source_graph_preflight=current_source_graph_preflight,
            )
        except Exception as exc:
            # The controller records pipeline failure as inconclusive diagnostics.
            # A different retrieval path must not silently change its meaning.
            raise RuntimeError(f"query_pipeline_failed:{exc}") from exc

        if projection is None:
            raise RuntimeError("projection build returned no payload")

        manifest_summary = projection.get("source_candidate_manifest_summary")
        manifest_summary = manifest_summary if isinstance(manifest_summary, dict) else {}
        telemetry = projection.get("pecs_lite_telemetry")
        telemetry = telemetry if isinstance(telemetry, dict) else {}
        telemetry["source_manifest_total"] = manifest_summary.get("total", 0)
        telemetry["source_manifest_materialized"] = manifest_summary.get("materialized", 0)
        telemetry["source_manifest_deferred_unvalidated"] = manifest_summary.get("deferred_unvalidated", 0)
        telemetry["source_manifest_boundary_ms"] = manifest_summary.get("boundary_ms", 0.0)
        projection["pecs_lite_telemetry"] = telemetry
        if projection.get("source_candidates"):
            projection["locality_assessment"]["materialized_candidate_count"] = len(projection["source_candidates"])
            projection["locality_assessment"]["deferred_candidate_count"] = manifest_summary.get("deferred_unvalidated", 0)

        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        projection["pecs_lite_telemetry"]["projection_generation_time_ms"] = elapsed_ms
        projection["pecs_lite_status"]["fallback_reason"] = fallback_reason if fallback_reason else ""

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="projection_hardener_completed",
            payload={
                "profile_name": profile_name,
                "raw_targets": projection["pecs_lite_telemetry"].get("candidate_count", 0),
                "primary_targets": len(projection.get("runtime_targets", [])),
                "secondary_neighbors": len(projection.get("secondary_neighbors", [])),
                "token_budget_selected": limits.get("token_budget", 2000),
                "projected_token_estimate": projection.get("metrics", {}).get("projected_token_estimate", 0),
                "locality_breadth_score": projection.get("metrics", {}).get("locality_breadth_score", 0.0),
                "entropy_reduction_score": projection.get("metrics", {}).get("entropy_reduction_score", 0.0),
                "deterministic_narrowing_activated": True,
                "progressive_disclosure_activated": projection.get("metrics", {}).get("progressive_locality_disclosure_applied", False),
                "runtime_zone_count": projection.get("metrics", {}).get("runtime_zone_count", 0),
                "query_pipeline_active": not bool(fallback_reason),
                "fallback_reason": fallback_reason,
            },
            workspace_root=Path(workspace_root),
        )

        projection["consumer_decision"] = consumer_decision or {
            "query_source": query_source,
            "mode": "advisory_evidence",
            "hard_enforcement": False,
            "force_edit_destination": False,
        }
        projection["canonical_query"] = cls._build_canonical_query_envelope(
            workspace_root=workspace_root,
            query=query,
            query_source=query_source,
            model_name=identity["model_name"],
            model_source=identity["model_source"],
            context_window=context_window,
            provider=identity["provider"],
            profile_class=identity["profile_class"],
            local_vs_frontier=identity["local_vs_frontier"],
            reasoning_capability_class=identity["reasoning_capability_class"],
            capability_bundle=capability_bundle,
        )
        projection["canonical_response_snapshot"] = cls._build_canonical_response_snapshot(projection)

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="projection_invocation_completed",
            payload={
                "query_source": query_source,
                "projection_profile": profile_name,
                "runtime_targets": len(projection.get("runtime_targets", [])),
                "secondary_neighbors": len(projection.get("secondary_neighbors", [])),
                "projected_token_estimate": projection.get("metrics", {}).get("projected_token_estimate", 0),
                "deterministic_narrowing_applied": True,
                "progressive_disclosure_applied": projection.get("metrics", {}).get("progressive_locality_disclosure_applied", False),
                "authority_confidence": projection.get("pecs_lite_status", {}).get("authority_confidence"),
                "payload_size": projection["pecs_lite_telemetry"].get("payload_size", 0),
                "token_budget_selected": limits.get("token_budget", 2000),
                "query_pipeline_active": not bool(fallback_reason),
                "fallback_reason": fallback_reason,
                "diagnostics_included": include_diagnostics,
            },
            workspace_root=Path(workspace_root),
        )

        return projection

    @classmethod
    @no_write_guarded
    def build_projection_safe(
        cls,
        workspace_root: str,
        query: str,
        model_name: str = "",
        model_source: str = "",
        context_window: int = 0,
        model_size: str = "small",
        provider: str = "",
        profile_class: str = "",
        local_vs_frontier: str = "",
        reasoning_capability_class: str = "",
        query_source: str = "unknown",
        consumer_decision: Optional[Dict[str, Any]] = None,
        include_diagnostics: bool = True,
        search_breadth: int = 0,
        acceptance_threshold: Optional[float] = None,
        request_id: str = "",
        no_write: bool = False,
        candidate_id: str = "",
        candidate_offset: Optional[int] = None,
        candidate_limit: int = 3,
        materialize_source_candidates: bool = True,
        source_manifest_limit: int = 12,
        candidate_ids: Optional[List[str]] = None,
        current_source_graph_preflight: Optional[Callable[..., Any]] = None,
        parent_history_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a projection through read-only integrity verification.

        Every consumer-facing consultation path (CLI ``pecs consult``, consumer
        adapters, MCP facade) funnels through this method. The projection is
        built from query evidence and annotated against these dimensions:

        1. current code/file correspondence      (integrity)
        2. explicit symbol correspondence         (integrity, when requested)
        3. current topology/implementation        (integrity where factual;
                                                    connectivity is diagnostic)
        4. runtime correspondence                 (optional authority; UNKNOWN if absent)
        5. historical continuity correspondence   (optional outcome evidence; advisory)

        ``validation_state`` is ``read_only`` and the projection is advisory:
        PECS reports evidence and read-only integrity, and does NOT accept/reject
        targets or certify behavioural ownership. Bounded recovery occurs only on
        integrity failure or an empty candidate set (initial + at most 2 recovery
        runs) and preserves the original natural-language query; the absence of
        optional runtime/historical evidence never triggers recovery. The returned
        envelope keeps the projection schema and adds a ``pecs_context_validation``
        block plus a top-level ``validation_state`` and ``status``.

        ``no_write=True`` selects STRICT_NO_WRITE: the same candidate discovery and
        projection run, but no forensic record, telemetry, temporary file or backup
        is persisted. The projection's ``forensic_diagnostic`` reports the
        suppression instead of silently dropping the diagnostic.
        """
        from integrations.pecs_context_validation import ProjectionRecoveryController

        if not request_id:
            request_id = str(uuid.uuid4())
        try:
            controller = ProjectionRecoveryController(
                runner=cls._build_projection_inner,
                workspace_root=Path(workspace_root),
                acceptance_threshold=(
                    float(acceptance_threshold)
                    if acceptance_threshold is not None
                    else 0.0
                ),
                require_acceptance_threshold=acceptance_threshold is not None,
                query=query,
                runtime_available=True,
            )
            controller.materialization_offset = max(0, int(candidate_offset or 0))
            requested_ids = list(dict.fromkeys(
                str(item) for item in ([*(candidate_ids or []), candidate_id]) if item
            ))
            controller.materialization_ids = requested_ids
            controller.materialization_is_targeted = candidate_ids is not None or bool(requested_ids)
            controller.materialize_source_candidates = bool(materialize_source_candidates)
            selector_limit = candidate_limit if (requested_ids or candidate_offset is not None) else source_manifest_limit
            controller.source_manifest_limit = max(1, min(12, int(selector_limit)))
            projection = controller.execute(
                workspace_root=workspace_root,
                query=query,
                model_name=model_name,
                model_source=model_source,
                context_window=context_window,
                model_size=model_size,
                provider=provider,
                profile_class=profile_class,
                local_vs_frontier=local_vs_frontier,
                reasoning_capability_class=reasoning_capability_class,
                query_source=query_source,
                request_id=request_id,
                consumer_decision=consumer_decision,
                include_diagnostics=include_diagnostics,
                materialization_offset=controller.materialization_offset,
                materialization_ids=controller.materialization_ids,
                materialize_source_candidates=controller.materialize_source_candidates,
                source_manifest_limit=controller.source_manifest_limit,
                current_source_graph_preflight=current_source_graph_preflight,
                parent_history_context=parent_history_context,
            )
            # Historical conversation evidence has its own source coverage and
            # must never be gated by current-code authority validation.
            reusable_history = cls._validated_parent_history_context(
                parent_history_context, workspace_root, query,
            )
            if reusable_history is not None:
                history_adapter = reusable_history["history_adapter"]
                history = reusable_history["history_lookup"]
                episode_evidence = deepcopy(reusable_history["episode_evidence"])
                projection["parent_history_context_reused"] = True
            else:
                from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
                history_adapter = PECSProQueryAdapter(
                    Path(workspace_root), no_write=no_write
                )
                history = history_adapter.conversation_history_lookup(
                    query=query, limit=25,
                )
                from integrations.conversation_episodes import build_conversation_episodes
                episode_evidence = build_conversation_episodes(
                    history_adapter.conversation_history_index,
                    query=query,
                    limit=None,
                )
            indexed_history_threads = history_adapter.conversation_history_index.get("threads", {})
            indexed_history_threads = (
                indexed_history_threads if isinstance(indexed_history_threads, dict) else {}
            )
            complete_history_threads = sum(
                1 for thread in indexed_history_threads.values()
                if isinstance(thread, dict) and thread.get("complete") is True
            )
            history_thread_coverage = {
                "indexed_threads": len(indexed_history_threads),
                "complete_threads": complete_history_threads,
                "partial_threads": max(0, len(indexed_history_threads) - complete_history_threads),
            }
            from integrations.conversation_event_chain import (
                attach_edit_events,
                build_episode_chain,
            )
            edit_journal = history_adapter.edit_journal_lookup()
            attach_edit_events(episode_evidence, edit_journal["events"])
            candidate_objects: Dict[str, Dict[str, str]] = {}
            for item in projection.get("runtime_targets", []):
                if not isinstance(item, dict):
                    continue
                node_id = str(item.get("node_id") or "").strip()
                file_path = str(item.get("file") or item.get("probable_file") or "").strip()
                class_name = str(item.get("probable_class") or item.get("class_name") or "").strip()
                method_name = str(item.get("probable_method") or item.get("method_name") or "").strip()
                qualname = ".".join(part for part in (class_name, method_name) if part)
                if node_id and file_path and qualname:
                    candidate_objects[node_id] = {
                        "file": file_path.replace("\\", "/"),
                        "qualname": qualname,
                    }
            full_episode_chain = build_episode_chain(
                episode_evidence.get("episodes", []),
                edit_events=edit_journal["events"],
                candidate_objects=candidate_objects,
            )
            projection["conversation_event_chain"] = cls._compact_episode_chain(
                full_episode_chain
            )
            projection["conversation_episode_evidence"] = episode_evidence
            candidate_inputs = []
            seen_candidate_inputs = set()
            for collection in ("runtime_targets", "source_candidates"):
                for item in projection.get(collection, []) or []:
                    if not isinstance(item, dict):
                        continue
                    node_id = str(item.get("node_id") or item.get("candidate_id") or "")
                    source_hash = str(
                        item.get("source_sha256")
                        or item.get("projection_source_sha256")
                        or ""
                    )
                    key = (node_id, source_hash)
                    if not node_id or key in seen_candidate_inputs:
                        continue
                    seen_candidate_inputs.add(key)
                    candidate_evidence = item.get("candidate_bound_evidence")
                    candidate_evidence = (
                        candidate_evidence if isinstance(candidate_evidence, dict) else {}
                    )
                    provenance = candidate_evidence.get("source_provenance")
                    provenance = provenance if isinstance(provenance, dict) else {}
                    source_objects = provenance.get("source_objects")
                    source_objects = source_objects if isinstance(source_objects, dict) else {}
                    source_record = source_objects.get(node_id)
                    source_record = source_record if isinstance(source_record, dict) else {}
                    exact_range = source_record.get("source_range")
                    if (
                        source_record.get("source_currentness") != "matches_indexed_source"
                        or source_record.get("current_source_sha256") != source_hash
                        or source_record.get("indexed_source_sha256") != source_hash
                        or not isinstance(exact_range, dict)
                    ):
                        exact_range = item.get("line_range")
                    candidate_inputs.append({
                        "file": item.get("file") or item.get("probable_file"),
                        "node_id": node_id,
                        "source_sha256": source_hash,
                        "line_range": exact_range,
                        "symbol_name": item.get("symbol_name") or item.get("resolved_symbol"),
                        "node_type": item.get("node_type"),
                        "probable_class": item.get("probable_class") or item.get("class_name"),
                        "probable_method": item.get("probable_method") or item.get("method_name"),
                    })
            from integrations.edit_journal import historical_locality_hints_by_candidate
            journal_range_hints = historical_locality_hints_by_candidate(
                Path(workspace_root), candidate_inputs, edit_journal.get("events", []),
            )
            for collection in ("runtime_targets", "source_candidates"):
                for item in projection.get(collection, []) or []:
                    if not isinstance(item, dict):
                        continue
                    node_id = str(item.get("node_id") or item.get("candidate_id") or "")
                    hint = journal_range_hints.get(node_id)
                    if hint:
                        item["historical_locality_hint"] = hint
            source_manifest = projection.get("source_candidate_manifest")
            if isinstance(source_manifest, list):
                for item in source_manifest:
                    if not isinstance(item, dict):
                        continue
                    node_id = str(item.get("candidate_id") or item.get("node_id") or "")
                    hint = journal_range_hints.get(node_id)
                    if hint:
                        item["historical_locality_hint"] = hint
            history_by_node = history_adapter.candidate_history_evidence_by_node(
                candidate_inputs, query=query, limit=25)
            from integrations.conversation_history import candidate_episode_associations_by_node
            inferred_episodes_by_node = candidate_episode_associations_by_node(
                history_adapter.conversation_history_index,
                candidate_inputs,
                episode_evidence.get("episodes", []),
                query=query,
                limit=4,
            )
            candidate_ids = {str(item.get("node_id") or "") for item in candidate_inputs}
            episodes_by_node: Dict[str, List[Dict[str, Any]]] = {
                node_id: [] for node_id in candidate_ids if node_id
            }
            for episode in episode_evidence.get("episodes", []):
                if not isinstance(episode, dict):
                    continue
                for object_id in episode.get("candidate_binding", {}).get("object_ids", []):
                    if object_id in episodes_by_node:
                        episodes_by_node[object_id].append(episode)
            from integrations.pecs_context_validation import ProjectionEvidence
            cls._attach_candidate_evidence(
                projection,
                ProjectionEvidence(Path(workspace_root)),
                history_by_node,
                episodes_by_node,
                inferred_episodes_by_node,
            )
            access_by_node = history_adapter.locality_access_evidence_by_node(
                candidate_inputs
            )
            edit_recency_by_node = history_adapter.candidate_edit_recency_by_node(
                candidate_inputs, edit_journal.get("events", [])
            )
            for collection in ("runtime_targets", "source_candidates"):
                for item in projection.get(collection, []) or []:
                    if not isinstance(item, dict):
                        continue
                    node_id = str(item.get("node_id") or item.get("candidate_id") or "")
                    evidence = item.get("candidate_bound_evidence")
                    if node_id and isinstance(evidence, dict):
                        evidence["locality_access"] = access_by_node.get(node_id, {
                            "state": "unknown",
                            "reason": "no recent access event matched this current candidate",
                            "candidate_node_id": node_id,
                            "exact_record_count": 0,
                            "file_record_count": 0,
                            "records": [],
                            "file_level_records": [],
                        })
                        evidence["edit_recency"] = edit_recency_by_node.get(node_id, {
                            "state": "unknown",
                            "reason": "no current candidate-bound edit recency evidence is available",
                            "lookback_days": 30,
                            "records": [],
                            "file_mtime": None,
                        })
            cls._apply_candidate_evidence_scores(projection)
            projection["conversation_episode_evidence"] = (
                cls._compact_conversation_episode_evidence(
                    projection.get("conversation_episode_evidence") or {},
                    (projection.get("runtime_targets") or [])
                    + (projection.get("source_candidates") or []),
                )
            )
            cls._compact_runtime_targets(projection.get("runtime_targets") or [])
            cls._compact_runtime_targets(
                projection.get("source_candidates") or [],
                collection="source_candidates",
            )
            if isinstance(projection.get("pecs_lite_telemetry"), dict):
                telemetry = projection["pecs_lite_telemetry"]
                telemetry["conversation_history_size"] = history["indexed_message_count"]
                telemetry["continuity_size"] = (
                    history["indexed_message_count"] + len(
                        projection.get("engineering_continuity", {}).get("active_engineering_chains", [])
                        if isinstance(projection.get("engineering_continuity"), dict) else []))
            if any(term in query.lower() for term in ("history", "conversation", "audit", "bug tracking", "resolution status")):
                projection["conversation_history_evidence"] = cls._compact_history_lookup(history)
            else:
                projection["conversation_history_coverage"] = {
                    **{
                        key: history[key] for key in
                        ("source_state", "indexed_thread_count", "indexed_message_count")
                    },
                    "thread_coverage_summary": history_thread_coverage,
                }
            # Refresh display/current locality ranges only after scoring and
            # ranking. This does not change candidate order or evidence scores.
            cls._refine_runtime_ranges_from_live_source_manifest(
                projection, workspace_root=workspace_root,
            )
            from integrations.pecs_lite_projection_hardener import ProjectionHardener

            projection["human_readable_projection"] = (
                ProjectionHardener.generate_operational_guidance(projection)
            )
            validation = projection.get("pecs_context_validation", {}) or {}
            trace = projection.pop("_forensic_trace", {}) or {}
            forensic_status = append_consultation_record(
                Path(workspace_root),
                {
                    "request_id": request_id,
                    "workspace_root": str(Path(workspace_root).resolve()),
                    "consumer": query_source,
                    "query": query,
                    "query_terms": cls._derive_terms(query),
                    "model": {
                        "name": model_name,
                        "source": model_source,
                        "provider": provider,
                        "profile": profile_class,
                        "size": model_size,
                    },
                    "candidate_discovery": trace.get("candidate_universe", {}),
                    "evidence_correlation": {
                        "evidence_by_candidate": trace.get("evidence_by_candidate", {}),
                        "initial_ranking": trace.get("initial_ranking", []),
                    },
                    "query_task_reranking": trace.get("query_task_reranking", {
                        "performed": False,
                        "signals": [],
                    }),
                    "final_ranking": {
                        "order": [
                            item.get("file", "")
                            for item in projection.get("runtime_targets", [])
                            if isinstance(item, dict)
                        ],
                        "signals": ["has_correlation", "correlation_score"],
                    },
                    "validation": validation,
                    "query_pipeline": projection.get("query_pipeline", {}),
                    "recovery": {
                        # Runs are serialized canonically under ``validation.runs``.
                        # Keep here only a bounded per-run summary so the same
                        # per-run structures are never serialized twice.
                        "attempts": [
                            {
                                key: run.get(key)
                                for key in ("run_index", "kind", "attempt", "valid", "confidence")
                            }
                            for run in (validation.get("runs") or [])
                        ],
                        "attempts_ref": "validation.runs",
                        "quarantined": validation.get("quarantined_evidence", []),
                    },
                    "final_projection": {
                        "runtime_targets": projection.get("runtime_targets", []),
                        "advisory_localities": projection.get("advisory_localities", []),
                        "secondary_neighbors": projection.get("secondary_neighbors", []),
                        "status": validation.get("status", ""),
                        "surrender_reason": "",
                    },
                    "runtime_evidence": projection.get("runtime_context", {}),
                    "provenance": {
                        "artifacts": projection.get("consulted_artifacts", []),
                        "authority_inputs": projection.get("authority_inputs", {}),
                        "influential_artifacts": projection.get("influential_artifacts", []),
                    },
                    "eventual_outcome": {
                        "status": "unknown",
                        "reason": "PECS response does not establish user or agent acceptance/rejection",
                    },
                },
            )
            projection["forensic_diagnostic"] = cls._forensic_diagnostic(
                forensic_status
            )
            forensic_detail_ref = None
            if forensic_status.get("persisted"):
                forensic_detail_ref = {
                    "source": "forensic_diagnostic",
                    "path": projection["forensic_diagnostic"].get("path"),
                    "request_id": forensic_status.get("request_id") or request_id,
                }
            projection["pecs_context_validation"] = cls._compact_consumer_validation(
                projection.get("pecs_context_validation", {}) or {},
                (
                    {**forensic_detail_ref, "field": "validation"}
                    if forensic_detail_ref else None
                ),
            )
            projection["authority_inputs"] = cls._compact_authority_inputs(
                projection.get("authority_inputs", {}) or {}
            )
            projection["query_pipeline"] = cls._compact_query_pipeline(
                projection.get("query_pipeline", {}) or {},
                (
                    {**forensic_detail_ref, "field": "query_pipeline"}
                    if forensic_detail_ref else None
                ),
            )
            projection["external_consultation"] = cls._compact_external_consultation(
                projection.get("external_consultation", {}) or {}
            )
            external = projection.get("external_consultation")
            if isinstance(external, dict):
                attempts = external.get("attempts")
                if isinstance(attempts, list):
                    for attempt in attempts:
                        if isinstance(attempt, dict):
                            attempt.pop("query", None)
                            attempt.pop("status", None)
                            attempt["query_ref"] = "canonical_query.original_query"
            bounded_text = cls._bound_human_projection(
                str(projection.get("human_readable_projection") or "")
            )
            projection["human_readable_projection"] = bounded_text["text"]
            projection["human_readable_projection_truncated"] = bounded_text["truncated"]
            projection["human_readable_projection_omitted_characters"] = (
                bounded_text["omitted_characters"]
            )
            cls._suppress_insufficient_locality(projection)
            if isinstance(projection.get("pecs_lite_telemetry"), dict):
                projection["pecs_lite_telemetry"].pop("final_response_bytes", None)
                final_bytes = len(
                    json.dumps(projection, sort_keys=True, ensure_ascii=True).encode("utf-8")
                )
                projection["pecs_lite_telemetry"]["final_response_bytes"] = final_bytes
                # Account for the decimal width of the telemetry value itself.
                for _ in range(3):
                    measured = len(
                        json.dumps(projection, sort_keys=True, ensure_ascii=True).encode("utf-8")
                    )
                    if measured == final_bytes:
                        break
                    final_bytes = measured
                    projection["pecs_lite_telemetry"]["final_response_bytes"] = final_bytes
            return projection
        except Exception as exc:
            forensic_status = append_consultation_record(
                Path(workspace_root),
                {
                    "request_id": request_id,
                    "workspace_root": str(Path(workspace_root).resolve()),
                    "consumer": query_source,
                    "query": query,
                    "query_terms": cls._derive_terms(query),
                    "model": {
                        "name": model_name,
                        "source": model_source,
                        "provider": provider,
                        "profile": profile_class,
                        "size": model_size,
                    },
                    "candidate_discovery": {},
                    "evidence_correlation": {},
                    "query_task_reranking": {"performed": False, "signals": []},
                    "final_ranking": {"order": [], "signals": []},
                    "validation": {},
                    "recovery": {"attempts": [], "quarantined": []},
                    "final_projection": {"runtime_targets": [], "secondary_neighbors": []},
                    "runtime_evidence": {},
                    "provenance": {},
                    "error": str(exc),
                    "eventual_outcome": {
                        "status": "unknown",
                        "reason": "PECS response failed; no user or agent outcome is inferred",
                    },
                },
            )
            return {
                "schema": "pecs_lite.runtime_projection.error.v1",
                "adapter": "pecs_lite",
                "query": query,
                "model_name": model_name,
                "model_source": model_source or provider,
                "context_window": context_window,
                "model_size": model_size,
                "profile_class": profile_class,
                "local_vs_frontier": local_vs_frontier,
                "reasoning_capability_class": reasoning_capability_class,
                "query_source": query_source,
                "request_id": request_id,
                "forensic_diagnostic": cls._forensic_diagnostic(forensic_status),
                "human_readable_projection": (
                    "PECS could not generate candidate evidence for this request. "
                    "No locality or edit target is recommended; inspect the reported "
                    "error and independently verify the relevant source."
                ),
                "unknown_model_identity": not bool(model_name and (model_source or provider) and profile_class and local_vs_frontier),
                "error": str(exc),
                "fallback_allowed": True,
                "runtime_targets": [],
                "secondary_neighbors": [],
                "metrics": {
                    "projected_token_estimate": 0,
                    "projected_target_count": 0,
                    "projected_secondary_count": 0,
                },
                "pecs_lite_status": {
                    "runtime_observability_used": False,
                    "engineering_continuity_used": False,
                    "workspace_scan_performed": False,
                    "symbol_resolution_used": False,
                    "behavioral_analysis_used": False,
                    "capability_detection_used": False,
                    "authority_confidence": 0.0,
                    "fallback_reason": str(exc),
                },
                "pecs_lite_telemetry": {
                    "runtime_invoked": False,
                    "adapter_used": "PECSLiteRuntimeAdapter",
                    "runtime_available": True,
                    "projection_generated": False,
                    "fallback_triggered": True,
                    "fallback_reason": str(exc),
                    "run_index": max(0, int(search_breadth or 0)),
                },
                "consumer_decision": consumer_decision or {
                    "query_source": query_source,
                    "mode": "advisory_evidence",
                    "hard_enforcement": False,
                    "force_edit_destination": False,
                },
                "canonical_query": cls._build_canonical_query_envelope(
                    workspace_root=workspace_root,
                    query=query,
                    query_source=query_source,
                    model_name=model_name,
                    model_source=model_source,
                    context_window=context_window,
                    provider=provider,
                    profile_class=profile_class,
                    local_vs_frontier=local_vs_frontier,
                    reasoning_capability_class=reasoning_capability_class,
                    capability_bundle={
                        "projection_profile": {
                            "profile": "small_local",
                            "reasoning_budget": "low",
                            "exploration_constraints": "strict",
                            "max_related_files": 3,
                            "token_budget": 2000,
                            "capability_class": "weak_reasoning_local",
                        }
                    },
                ),
                "canonical_response_snapshot": {
                    "schema": "pecs_lite.runtime_projection.error.v1",
                    "runtime_targets": [],
                    "secondary_neighbors": [],
                },
            }
