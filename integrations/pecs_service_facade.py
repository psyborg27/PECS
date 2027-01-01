"""PECS Service Facade — thin internal API for adapters.

This facade exposes existing PECS functionality through stable Python methods
without duplicating engineering logic. All business logic lives in the owning
core modules (runtime/, topology/, evidence_correlation/, etc.).

Future adapters (MCP, SDK, VS Code, Cursor, etc.) must consume ONLY this
facade and never import core modules directly.
"""

from __future__ import annotations

import hashlib
from collections import Counter, OrderedDict
import json
import math
import os
import re
import time
import uuid
import logging
from datetime import datetime, timezone
import zlib
from pathlib import Path
from typing import Any, Dict, Optional

from integrations.conversation_history import has_unconflicted_accepted_action_followup
from pecs_pro.secure_fs import (
    ManagedArtifactReadError,
    managed_artifact_max_bytes,
    read_workspace_artifact,
)

logger = logging.getLogger(__name__)

_MAX_RETAINED_PROJECTIONS = 16
_MAX_RETAINED_PROJECTION_BYTES = 16 * 1024 * 1024
_MAX_UNCOMPRESSED_PROJECTION_BYTES = 64 * 1024 * 1024
_PROJECTION_CACHE_COMPRESSION_LEVEL = 6
MAX_NESTED_SOURCE_SCAN_FILES = 5000
MAX_NESTED_SOURCE_CANDIDATES = 12
MIN_UNBOUND_HISTORY_QUERY_SIMILARITY = 0.10


def _ordinary_history_relevance(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    binding = item.get("candidate_binding")
    if isinstance(binding, dict):
        binding_state = binding.get("state")
        exact_ids = binding.get("object_ids")
        if binding_state in {"exact", "exact_object_ids_present", "exact_and_inferred"}:
            return True
        if isinstance(exact_ids, list) and exact_ids:
            return True
    elif binding in {"exact", "exact_object_ids_present", "exact_and_inferred"}:
        return True
    relevance = item.get("query_similarity", item.get("relevance"))
    return not (
        isinstance(relevance, (int, float))
        and not isinstance(relevance, bool)
        and math.isfinite(relevance)
        and relevance < MIN_UNBOUND_HISTORY_QUERY_SIMILARITY
    )


def _ordinary_history_report(item: Any) -> bool:
    return _ordinary_history_relevance(item)


def _projection_producer_currentness(workspace_root: str) -> Dict[str, str]:
    """Summarize whether this workspace's graph marker matches this PECS build.

    This is an informational qualifier only. It does not alter candidate scores,
    ranking, or source-hash verification.
    """
    if not workspace_root:
        return {"state": "unknown"}
    try:
        from pecs_pro.artifact_provenance import currentness_status

        repo_root = Path(__file__).resolve().parents[1]
        status = currentness_status(Path(workspace_root), repo_root)
    except Exception:
        return {"state": "unknown"}
    if status.get("current") is True:
        return {"state": "current"}
    reason = str(status.get("reason") or "currentness is not established")
    if reason == "producer fingerprint mismatch":
        return {"state": "producer_revision_mismatch"}
    if reason.startswith("marker unavailable"):
        return {"state": "unknown"}
    return {"state": "not_current"}


def _is_nested_workspace_copy(workspace_root: Any, file_path: Any) -> bool:
    from pecs_query.evidence_contract import is_descendant_workspace_source
    return is_descendant_workspace_source(workspace_root, file_path)


def _candidate_path_roles(file_path: Any) -> list[str]:
    """Expose path-based copy/test clues without asserting active authority."""
    if not isinstance(file_path, str) or not file_path:
        return []
    parts = [part.casefold() for part in re.split(r"[/\\]+", file_path) if part]
    if not parts:
        return []
    file_name = parts[-1]
    roles = []
    if any(part in {"test", "tests", "testing"} or part.startswith("test_")
           for part in parts[:-1]) or file_name.startswith("test_") or file_name.endswith(("_test.py", "_tests.py")):
        roles.append("test_evidence")
    # Packaged internal builds live under this exact directory component.
    # Treat them as test evidence while keeping their source available for
    # diagnostics; do not infer runtime or active-workspace authority from it.
    if "internal_test_builds" in parts[:-1]:
        roles.append("test_evidence")
    if any("backup" in part or "backed up" in part or "archive" in part
           for part in parts):
        roles.append("backup_path")
    # Dated source dumps are retained snapshots, not live implementation
    # candidates. Their own AST call edges can be internally valid, so classify
    # the explicit dump suffix separately from ordinary files that merely use
    # the word "dump" in their name.
    if re.search(
        r"(?:^|[-_ ])dump(?:[ _-]*\d{4}(?:\d{2}){0,2})?\.py$",
        file_name,
    ):
        roles.append("backup_path")
    # Date-stamped files are snapshots only when their name also says they
    # are working/flawed/archived/backup snapshots. A date alone is not enough
    # to demote a possibly active versioned source file.
    if re.search(
        r"(?:working|flawed|snapshot|backup|archived|historical).*20\d{6}",
        file_name,
    ):
        roles.append("backup_path")
    if (
        any(part in {"example", "examples"} for part in parts[:-1])
        or file_name.startswith("example_")
        or file_name.endswith(("_example.py", "_examples.py"))
    ):
        roles.append("example_path")
    if len(parts) >= 3 and parts[0] == "history" and re.fullmatch(r"[0-9a-f]{8,}", parts[1]):
        roles.append("history_snapshot_path")
    if any("migration-package" in part or "migration_package" in part
           for part in parts):
        roles.append("migration_copy_path")
    if Path(file_name).stem.endswith("_next"):
        roles.append("next_variant_path")
    return roles


def _contextual_operation_diverse_prefix(
    candidates: list[Dict[str, Any]], requirements: Dict[str, Any], limit: int,
) -> list[Dict[str, Any]]:
    """Keep separately grounded query operations visible before repeated copies."""
    bound = max(0, int(limit))
    if not requirements or bound == 0:
        return list(candidates[:bound])
    selected: list[Dict[str, Any]] = []
    selected_ids: set[str] = set()
    for label in requirements:
        candidate = next((
            item for item in candidates
            if label in (item.get("term_coverage", {}).get("operation_hits") or [])
            and str(item.get("candidate_id") or "") not in selected_ids
        ), None)
        if candidate is None:
            continue
        selected.append(candidate)
        selected_ids.add(str(candidate.get("candidate_id") or ""))
        if len(selected) >= bound:
            return selected
    selected.extend(
        item for item in candidates
        if str(item.get("candidate_id") or "") not in selected_ids
    )
    return selected[:bound]


def _projected_user_episode_outcome(episode: Dict[str, Any]) -> str:
    """Return a user feedback label only when a cited user source supports it."""
    assessment = episode.get("causality_assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    outcome = str(assessment.get("reported_outcome") or "unclassified")
    state = str(assessment.get("state") or "")
    if not (state.startswith("user_reported_") or outcome in {
        "regression_report", "failure_report", "rejection", "acceptance_report",
        "architectural_constraint", "correction_or_direction",
    }):
        return outcome
    attribution = episode.get("reaction_attribution")
    attribution = attribution if isinstance(attribution, dict) else {}
    if attribution.get("state") == "embedded_material_unattributed":
        return "unclassified"
    pointers = episode.get("source_pointers")
    pointers = pointers if isinstance(pointers, list) else []
    roles = {
        str(pointer.get("role") or "")
        for pointer in pointers if isinstance(pointer, dict) and pointer.get("role")
    }
    user_pointer = episode.get("user_source_pointer")
    user_pointer = user_pointer if isinstance(user_pointer, dict) else {}
    has_explicit_user_pointer = bool(
        user_pointer.get("role") == "user"
        and user_pointer.get("message_id")
        and (user_pointer.get("text_sha256") or user_pointer.get("sha256"))
    )
    if roles:
        has_user_source = "user" in roles or has_explicit_user_pointer
    else:
        events = episode.get("events")
        events = events if isinstance(events, list) else []
        has_user_source = has_explicit_user_pointer or any(
            isinstance(event, dict) and event.get("role") == "user"
            for event in events
        )
    if not has_user_source:
        return "unclassified"
    return outcome


def _candidate_relevance(target: Dict[str, Any]) -> float:
    score = target.get("relevance_score")
    if isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(score):
        return float(score)
    return float("-inf")


def _candidate_graph_node_identity(
    target: Dict[str, Any], candidate_id: str,
) -> str:
    """Resolve a source-index ID to its exact, same-scope graph identity.

    Source-symbol rows use PECS_SOURCE_ID while topology rows use PECS_ID.
    The alias is usable only when the source ID, path, AST span, digest,
    canonical graph name, and attached wiring endpoint all agree.
    """
    alias = str(target.get("same_scope_graph_node_id") or "")
    if not alias or alias == candidate_id:
        return candidate_id

    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    wiring = evidence.get("candidate_wiring")
    wiring = wiring if isinstance(wiring, dict) else {}
    if wiring.get("candidate_node_id") != alias:
        return candidate_id

    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    relative = str(target.get("file") or target.get("probable_file") or "").replace("\\", "/")
    if not relative or pointer.get("file") != relative:
        return candidate_id
    pointer_root = pointer.get("workspace_root")
    target_root = target.get("workspace_root") or pointer_root
    if not pointer_root or pointer_root != target_root:
        return candidate_id
    line_range = target.get("line_range")
    if not isinstance(line_range, dict) or pointer.get("line_range") != line_range:
        return candidate_id
    start = line_range.get("start")
    end = line_range.get("end")
    if (
        not isinstance(start, int) or isinstance(start, bool) or start < 1
        or not isinstance(end, int) or isinstance(end, bool) or end < start
    ):
        return candidate_id
    digest = str(target.get("source_sha256") or "")
    if (
        not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
        or pointer.get("source_sha256") != digest
    ):
        return candidate_id

    kind = str(target.get("node_type") or "")
    symbol = str(target.get("symbol_name") or "")
    source_id = str(target.get("candidate_id") or target.get("node_id") or "")
    if kind not in {"class", "method", "function"} or not symbol or source_id != candidate_id:
        return candidate_id
    from runtime.workspace.source_symbol_index import _candidate_id

    if _candidate_id(relative, {"kind": kind, "name": symbol, "line": start}) != source_id:
        return candidate_id
    module = Path(relative).with_suffix("").as_posix().replace("/", ".")
    if module.endswith(".__init__"):
        module = module[:-len(".__init__")]
    expected_graph_id = f"PECS_ID:{module}.{symbol}" if module else f"PECS_ID:{symbol}"
    return alias if alias == expected_graph_id else candidate_id


def _requested_trace_callers(
    query: str, explicit: set[str], method: str, exact: bool,
    routes: list[Dict[str, Any]],
) -> list[Dict[str, Any]]:
    """Find verified named callers of a requested exact or described callee."""
    if not re.search(r"\b(?:trace|call chain|static routes?)\b", query, re.I):
        return []
    words = re.findall(r"[a-z0-9]+", method.casefold())
    if not exact and (
        len(words) < 2
        or not re.search(r"\b" + r"[ _-]+".join(words[-2:]) + r"\b", query, re.I)
    ):
        return []
    callers = []
    for route in routes:
        nodes = route.get("nodes") or []
        if len(nodes) < 2:
            continue
        caller = nodes[-2]
        name = caller.get("qualified_name") or ".".join(
            str(caller.get(key) or "") for key in ("class_name", "method_name")
        )
        if str(name).casefold() in explicit:
            callers.append(caller)
    return callers


def _candidate_has_static_route(target: Dict[str, Any], node_id: str) -> bool:
    """Whether candidate-bound topology has a directed, callsite-backed route."""
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    wiring = evidence.get("candidate_wiring")
    wiring = wiring if isinstance(wiring, dict) else {}
    static = evidence.get("static_graph_evidence")
    static = static if isinstance(static, dict) else {}
    expected_target = _candidate_graph_node_identity(target, node_id)
    if expected_target == node_id and static.get("graph_node_id") == node_id:
        expected_target = node_id
    execution_types = {
        "method_call", "callback_execution", "signal_slot", "signal_dispatch",
        "callback_dispatch", "dialog_launch", "subprocess_launch",
        "execution_chain", "dispatch_chain", "viewer_propagation",
        "overlay_propagation",
    }
    for owner in (wiring, wiring.get("incoming_edge_fallback")):
        owner = owner if isinstance(owner, dict) else {}
        paths = owner.get("paths")
        if not isinstance(paths, list):
            continue
        for path in paths:
            if not isinstance(path, dict) or path.get("state") != "available_static_possible_wiring":
                continue
            if path.get("route_direction") != "source_to_candidate":
                continue
            if str(path.get("path_target_node_id") or "") != expected_target:
                continue
            nodes, edges = path.get("nodes"), path.get("edges")
            if not isinstance(nodes, list) or len(nodes) < 2 or not isinstance(edges, list) or len(edges) != len(nodes) - 1:
                continue
            if str(nodes[-1].get("node_id") or "") != expected_target:
                continue
            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                metadata = edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {}
                callsite = edge.get("callsite_line") or metadata.get("callsite_line")
                edge_type = str(edge.get("edge_type") or edge.get("type") or "").casefold()
                direction = str(edge.get("direction") or "")
                if (
                    edge_type in execution_types
                    and isinstance(callsite, int) and not isinstance(callsite, bool)
                    and callsite > 0
                    and direction in {"directed", "source_to_target"}
                ):
                    return True
    return False


def _candidate_static_topology_states(target: Dict[str, Any]) -> tuple[str, str, list[dict]]:
    """Keep query/topology correlation distinct from its score contribution."""
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    coverage = evidence.get("evidence_coverage")
    coverage = coverage if isinstance(coverage, dict) else {}
    lane = coverage.get("static_topology")
    lane = lane if isinstance(lane, dict) else {}
    correlation_state = str(lane.get("state") or "unknown")

    score = target.get("evidence_score")
    score = score if isinstance(score, dict) else {}
    sources = score.get("sources")
    sources = sources if isinstance(sources, dict) else {}
    static_score = sources.get("static_topology")
    static_score = static_score if isinstance(static_score, dict) else {}
    citations = [item for item in static_score.get("citations", []) if isinstance(item, dict)]
    score_state = (
        "supported" if static_score.get("state") == "supported" and citations
        else correlation_state
    )
    return score_state, correlation_state, citations[:5]


def _current_v3_routes(
    routes: list[Dict[str, Any]], source_root: Optional[Path],
) -> tuple[list[Dict[str, Any]], str]:
    """Keep cached static routes only while every cited source file is unchanged."""
    if source_root is None:
        return [], "route_source_scope_unavailable"
    from pecs_query.evidence_contract import contained_relative_path

    try:
        root = Path(source_root).expanduser().resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return [], "route_source_scope_unavailable"
    state_cache: Dict[tuple[str, str], str] = {}
    verified_routes = []
    stale_seen = False
    unavailable_seen = False
    for route in routes:
        nodes = route.get("nodes") if isinstance(route, dict) else None
        if not isinstance(nodes, list) or len(nodes) < 2:
            unavailable_seen = True
            continue
        route_current = True
        for node in nodes:
            if not isinstance(node, dict):
                route_current = False
                unavailable_seen = True
                break
            declared_root = node.get("workspace_root")
            if declared_root:
                try:
                    if Path(str(declared_root)).expanduser().resolve() != root:
                        route_current = False
                        unavailable_seen = True
                        break
                except (OSError, RuntimeError, ValueError, TypeError):
                    route_current = False
                    unavailable_seen = True
                    break
            relative = contained_relative_path(
                root, node.get("source_relative_path") or node.get("source_file")
            )
            expected = node.get("current_source_sha256")
            graph_hash = node.get("graph_source_sha256")
            node_id = str(node.get("node_id") or "")
            if (not relative or not node_id
                    or not isinstance(expected, str)
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", expected)
                    or not isinstance(graph_hash, str)
                    or graph_hash.casefold() != expected.casefold()):
                route_current = False
                unavailable_seen = True
                break
            cache_key = (relative, expected.casefold())
            state = state_cache.get(cache_key)
            if state is None:
                node_target = {
                    "node_id": node_id,
                    "file": relative,
                    "probable_file": relative,
                    "source_sha256": expected,
                    "source_pointer": {
                        "workspace_root": str(root),
                        "file": relative,
                        "source_sha256": expected,
                    },
                    "candidate_bound_evidence": {
                        "source_provenance": {
                            "source_objects": {node_id: {
                                "source_file": relative,
                                "current_source_sha256": expected,
                                "indexed_source_sha256": expected,
                            }}
                        }
                    },
                }
                state = _retrieval_source_state(node_target, root)["state"]
                state_cache[cache_key] = state
            if state == "stale_source_changed_since_consultation":
                stale_seen = True
                route_current = False
                break
            if state != "verified_unchanged_since_consultation":
                unavailable_seen = True
                route_current = False
                break
        if route_current:
            verified_routes.append(route)
    if verified_routes:
        return verified_routes, "verified_unchanged_since_consultation"
    if stale_seen:
        return [], "stale_source_changed_since_consultation"
    if unavailable_seen:
        return [], "route_source_currentness_unverified"
    return [], "not_established"


def _decorate_v3_candidate_detail(
    candidate: Dict[str, Any], target: Dict[str, Any], source_root: Optional[Path],
) -> Dict[str, Any]:
    """Align v3 detail axes with its card while preserving route uncertainty."""
    from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

    root = str(source_root) if source_root is not None else ""
    card_route_types = {
        "method_call", "callback_execution", "signal_slot", "signal_dispatch",
        "callback_dispatch", "dialog_launch", "subprocess_launch",
        "execution_chain", "dispatch_chain", "viewer_propagation",
        "overlay_propagation",
    }
    route_target = target
    joined_node_type_proof = None
    join = target.get("projection_evidence_join")
    join = join if isinstance(join, dict) else {}
    if join.get("state") == "exact_same_physical_locality":
        joined_identity = _candidate_physical_identity(target, source_root)
        stored_identity = join.get("identity_key")
        if (joined_identity is not None and isinstance(stored_identity, list)
                and tuple(stored_identity) == joined_identity
                and len(joined_identity) == 8 and joined_identity[7]):
            joined_node_type_proof = str(joined_identity[7])
        bound = target.get("candidate_bound_evidence")
        bound = bound if isinstance(bound, dict) else {}
        wiring = bound.get("candidate_wiring")
        wiring = wiring if isinstance(wiring, dict) else target.get("candidate_wiring")
        wiring = wiring if isinstance(wiring, dict) else {}
        # A source-index selector (PECS_SOURCE_ID) may differ from the
        # graph node ID (PECS_ID). Use the graph identity carried by the
        # exact-joined candidate wiring; the route verifier rechecks its
        # workspace, source identity, and candidate endpoint.
        graph_candidate_id = str(
            wiring.get("candidate_node_id") or join.get("display_candidate_id") or ""
        )
        if graph_candidate_id:
            # The source-symbol index may assign a PECS_SOURCE_ID while the
            # exact same AST locality has a graph PECS_ID. The preceding strict
            # physical join is the only authority for this alias; the route
            # verifier still rechecks root/path/hash/range/class/function.
            route_target = {**target, "node_id": graph_candidate_id}
    cached_routes = PECSLiteRuntimeAdapter._verified_callable_graph_paths(
        route_target, root, allowed_edge_types=card_route_types,
        candidate_node_type_from_exact_join=joined_node_type_proof,
    ) if root else []
    routes, route_currentness = _current_v3_routes(cached_routes, source_root)
    score_state, correlation_state, citations = _candidate_static_topology_states(target)
    states = candidate.get("evidence_state")
    states = dict(states) if isinstance(states, dict) else {}
    if routes:
        static_wiring_state = "available_static_possible_wiring"
    elif route_currentness == "stale_source_changed_since_consultation":
        static_wiring_state = "stale_since_consultation"
    elif route_currentness == "route_source_currentness_unverified":
        static_wiring_state = "route_currentness_unverified"
    else:
        static_wiring_state = "not_established"
    runtime_state = states.get("runtime_observation")
    if not runtime_state or runtime_state == "unknown":
        candidate_runtime = _compact_candidate_evidence(
            target, "source_candidates"
        ).get("runtime_observation")
        if isinstance(candidate_runtime, str) and candidate_runtime:
            runtime_state = candidate_runtime
    states.update({
        "static_wiring": static_wiring_state,
        "static_topology": score_state,
        "static_topology_correlation": correlation_state,
        "runtime_observation": runtime_state or "unknown",
    })
    candidate["evidence_state"] = states
    candidate["static_wiring"] = {
        "state": static_wiring_state,
        "source_currentness": route_currentness,
        "runtime_observation": "unknown",
        "interpretation": "Static possible wiring; this does not establish observed execution.",
        "routes": routes,
    }
    candidate["static_topology_correlation"] = {
        "state": correlation_state,
        "score_state": score_state,
        "score_citations": citations,
    }
    return candidate


def _compact_candidate_evidence(
    target: Dict[str, Any], collection: str
) -> Dict[str, Any]:
    """Expose source-specific evidence states without merging their authority."""
    bound = target.get("candidate_bound_evidence")
    bound = bound if isinstance(bound, dict) else {}
    coverage = bound.get("evidence_coverage")
    coverage = coverage if isinstance(coverage, dict) else {}

    def state_for(name: str, fallback: str) -> str:
        value = coverage.get(name)
        if isinstance(value, dict) and value.get("state"):
            return str(value["state"])
        return fallback

    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    source_hash = str(pointer.get("source_sha256") or target.get("source_sha256") or "")
    checks = target.get("validation_checks")
    checks = checks if isinstance(checks, dict) else {}
    if source_hash and (
        checks.get("current_source_identity") == "pass"
        or target.get("integrity") == "pass"
    ):
        physical_state = "verified_current"
    elif source_hash and (
        collection == "source_candidates"
        or target.get("source_currentness") == "observed_current_at_consultation"
    ):
        physical_state = "verified_current"
    else:
        physical_state = "available" if source_hash else "unknown"

    topology_fallback = (
        "advisory_candidate" if collection == "advisory_localities"
        else "topology_target" if collection == "runtime_targets"
        else "not_established"
    )
    runtime = coverage.get("runtime_observation")
    runtime_state = (
        str(runtime.get("state")) if isinstance(runtime, dict) and runtime.get("state")
        else "unknown"
    )
    static_score_state, _static_correlation_state, _ = _candidate_static_topology_states(target)
    history = bound.get("historical_evidence")
    history = history if isinstance(history, dict) else {}
    history_episodes = history.get("episodes")
    inferred_associations = history.get("inferred_episode_associations")
    has_inferred_associations = (
        isinstance(inferred_associations, list) and bool(inferred_associations)
    )
    history_state = str(history.get("state") or (
        "candidate_linked" if isinstance(history_episodes, list) and history_episodes
        else "unbound"
    ))
    if history_state in {"unknown", "unbound", "unattributable"} and has_inferred_associations:
        history_state = "inferred_language_association"
    contradictions = bound.get("contradictions")
    contradictions = contradictions if isinstance(contradictions, dict) else {}
    return {
        "physical_identity": physical_state,
        "static_topology": (
            static_score_state if static_score_state != "unknown"
            else state_for("static_topology", topology_fallback)
        ),
        "runtime_observation": runtime_state,
        "historical_evidence": history_state,
        "independent_verification": str(
            bound.get("independent_verification") or "not_established"
        ),
        "contradictions": str(contradictions.get("state") or "unknown"),
        "causality": str(bound.get("causality") or "not_established"),
    }


def _reported_feedback_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    """Summarize explicit user reaction labels without inferring identity or cause."""
    labels_by_type = {
        "regression_report": "regression",
        "failure_report": "reported failure",
        "acceptance_report": "acceptance",
        "correction_or_direction": "correction/direction",
        "progress_report": "progress",
    }
    detail = report.get("episode_detail")
    detail = detail if isinstance(detail, dict) else {}
    signal_values = detail.get("reaction_signals")
    if not isinstance(signal_values, list):
        signal_values = report.get("reaction_signals")
    signal_values = signal_values if isinstance(signal_values, list) else []

    labels = []
    for signal in signal_values:
        if not isinstance(signal, dict):
            continue
        signal_type = str(signal.get("type") or "")
        label = labels_by_type.get(signal_type)
        if label and label not in labels:
            labels.append(label)

    outcome = str(report.get("reported_outcome") or "")
    fallback_label = labels_by_type.get(outcome, outcome.replace("_", " ") if outcome else "")
    if fallback_label and fallback_label not in labels:
        labels.insert(0, fallback_label)

    dimensions = detail.get("reaction_dimensions")
    dimensions = dimensions if isinstance(dimensions, dict) else {}
    mixed = dimensions.get("mixed_feedback")
    return {
        "signals": labels,
        "mixed_feedback": mixed if isinstance(mixed, bool) else None,
        "label": (
            "mixed reported feedback (" + ", ".join(labels) + ")"
            if mixed is True and labels
            else "reported signals (" + ", ".join(labels) + ")"
            if labels
            else fallback_label or "user feedback"
        ),
    }


def _candidate_line_range(target: Dict[str, Any]) -> Dict[str, int]:
    """Return the best provenance-backed range for a projected candidate.

    Some topology nodes carry a whole-file span even when their current source
    provenance has the exact AST function/class range. Prefer that AST range
    only when its source hash is confirmed current against the indexed hash.
    """
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    provenance = evidence.get("source_provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    source_objects = provenance.get("source_objects")
    source_objects = source_objects if isinstance(source_objects, dict) else {}
    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
    source_record = source_objects.get(node_id)
    source_record = source_record if isinstance(source_record, dict) else {}

    def valid(value: Any) -> bool:
        return (
            isinstance(value, dict)
            and isinstance(value.get("start"), int)
            and not isinstance(value.get("start"), bool)
            and isinstance(value.get("end"), int)
            and not isinstance(value.get("end"), bool)
            and value["start"] >= 1
            and value["end"] >= value["start"]
        )

    source_range = source_record.get("source_range")
    current_hash = str(source_record.get("current_source_sha256") or "")
    indexed_hash = str(source_record.get("indexed_source_sha256") or "")
    if (
        valid(source_range)
        and source_record.get("source_currentness") == "matches_indexed_source"
        and current_hash
        and current_hash == indexed_hash
    ):
        return {"start": source_range["start"], "end": source_range["end"]}

    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    candidate_range = target.get("line_range")
    if not valid(candidate_range):
        candidate_range = pointer.get("line_range")
    if valid(candidate_range):
        return {
            "start": candidate_range["start"],
            "end": candidate_range["end"],
        }
    return {}


def _candidate_with_current_source_range(target: Dict[str, Any]) -> Dict[str, Any]:
    """Copy a candidate and expose its hash-current source range at top level."""
    result = dict(target)
    candidate_roles = _candidate_path_roles(
        target.get("probable_file") or target.get("file")
    )
    if candidate_roles:
        result["candidate_roles"] = candidate_roles
    line_range = _candidate_line_range(target)
    if line_range:
        result["line_range"] = line_range
    return result


def _retrieval_source_state(
    target: Dict[str, Any], source_root: Optional[Path]
) -> Dict[str, Any]:
    """Compare cached candidate provenance with the source visible at retrieval."""
    if source_root is None:
        return {
            "state": "unavailable_source_scope",
            "cached_source_sha256": None,
            "current_source_sha256": None,
        }

    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    provenance = evidence.get("source_provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    source_objects = provenance.get("source_objects")
    source_objects = source_objects if isinstance(source_objects, dict) else {}
    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
    source_record = source_objects.get(node_id)
    source_record = source_record if isinstance(source_record, dict) else {}
    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}

    declared_root = pointer.get("workspace_root")
    if declared_root:
        try:
            if Path(str(declared_root)).expanduser().resolve() != source_root:
                return {
                    "state": "unknown_source_scope_mismatch",
                    "cached_source_sha256": None,
                    "current_source_sha256": None,
                }
        except (OSError, RuntimeError, ValueError):
            return {
                "state": "unknown_source_scope_mismatch",
                "cached_source_sha256": None,
                "current_source_sha256": None,
            }

    paths = [
        value for value in (
            source_record.get("source_file"),
            target.get("probable_file"),
            target.get("file"),
            pointer.get("file"),
        )
        if isinstance(value, str) and value.strip()
    ]
    if not paths:
        return {
            "state": "unknown_source_path",
            "cached_source_sha256": None,
            "current_source_sha256": None,
        }
    from pecs_query.evidence_contract import contained_relative_path

    relative_paths = [contained_relative_path(source_root, value) for value in paths]
    if any(not value for value in relative_paths):
        return {
            "state": "unavailable_source_path_outside_scope",
            "cached_source_sha256": None,
            "current_source_sha256": None,
        }
    if len(set(relative_paths)) != 1:
        return {
            "state": "unknown_source_path_mismatch",
            "cached_source_sha256": None,
            "current_source_sha256": None,
        }
    relative_path = relative_paths[0]
    resolved_root = source_root.resolve()
    file_path = (resolved_root / relative_path).resolve()
    try:
        file_path.relative_to(resolved_root)
        current_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
    except (OSError, RuntimeError, ValueError):
        return {
            "state": "unavailable_source_file",
            "cached_source_sha256": None,
            "current_source_sha256": None,
        }

    recorded = [
        value for value in (
            source_record.get("current_source_sha256"),
            target.get("source_sha256"),
            pointer.get("source_sha256"),
        )
        if isinstance(value, str) and value
    ]
    if not recorded:
        fallback = target.get("projection_source_sha256")
        if isinstance(fallback, str) and fallback:
            recorded = [fallback]
    if not recorded:
        return {
            "state": "unknown_missing_cached_hash",
            "cached_source_sha256": None,
            "current_source_sha256": current_hash,
        }
    if any(
        len(value) != 64
        or any(character not in "0123456789abcdefABCDEF" for character in value)
        for value in recorded
    ):
        return {
            "state": "unknown_invalid_cached_hash",
            "cached_source_sha256": None,
            "current_source_sha256": current_hash,
        }
    if len(set(value.casefold() for value in recorded)) != 1:
        return {
            "state": "unknown_cached_hash_conflict",
            "cached_source_sha256": None,
            "current_source_sha256": current_hash,
        }
    cached_hash = recorded[0]
    return {
        "state": (
            "verified_unchanged_since_consultation"
            if current_hash.casefold() == cached_hash.casefold()
            else "stale_source_changed_since_consultation"
        ),
        "cached_source_sha256": cached_hash,
        "current_source_sha256": current_hash,
    }


def _candidate_at_retrieval(
    target: Dict[str, Any], source_root: Optional[Path]
) -> Dict[str, Any]:
    """Retain the cached range and separately qualify its retrieval-time status."""
    result = _candidate_with_current_source_range(target)
    cached_range = target.get("line_range")
    if not isinstance(cached_range, dict):
        pointer = target.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        cached_range = pointer.get("line_range")
    cached_range = dict(cached_range) if isinstance(cached_range, dict) else None
    source_state = _retrieval_source_state(target, source_root)
    result["line_range_currentness_at_retrieval"] = source_state["state"]
    result["cached_line_range"] = cached_range
    result["cached_source_sha256"] = source_state["cached_source_sha256"]
    result["current_source_sha256_at_retrieval"] = source_state["current_source_sha256"]
    result["current_line_range"] = (
        cached_range
        if source_state["state"] == "verified_unchanged_since_consultation"
        else None
    )
    result["fresh_selective_consultation_required"] = (
        source_state["state"] != "verified_unchanged_since_consultation"
    )
    return result


def _candidate_physical_identity(
    target: Dict[str, Any], source_root: Optional[Path]
) -> Optional[tuple]:
    """Return the strict physical locality key used for cross-record joins."""
    if source_root is None:
        return None
    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    declared_root = pointer.get("workspace_root") or target.get("workspace_root")
    if declared_root:
        try:
            if Path(str(declared_root)).expanduser().resolve() != source_root.resolve():
                return None
        except (OSError, RuntimeError, ValueError):
            return None
    file_path = (
        target.get("probable_file") or target.get("file")
        or pointer.get("file")
    )
    if not isinstance(file_path, str) or not file_path:
        return None
    from pecs_query.evidence_contract import contained_relative_path
    relative = contained_relative_path(source_root, file_path)
    digest = str(
        pointer.get("source_sha256") or target.get("source_sha256")
        or target.get("projection_source_sha256") or ""
    )
    line_range = _candidate_line_range(target)
    node_type = str(target.get("node_type") or "")
    class_name = str(target.get("probable_class") or target.get("class_name") or "")
    method_name = str(
        target.get("probable_method") or target.get("method_name")
        or (target.get("resolved_symbol") if node_type.casefold() != "class" else "")
        or ""
    )
    if (
        not relative or len(digest) != 64
        or not line_range or not node_type
        or (node_type.casefold() == "class" and not class_name)
        or (node_type.casefold() != "class" and not method_name)
    ):
        return None
    return (
        str(source_root.resolve()), relative, digest.casefold(),
        line_range.get("start"), line_range.get("end"),
        class_name, method_name, node_type,
    )


def _runtime_log_quality_from_targets(targets: Any) -> str:
    """Summarize runtime-log parse quality without attributing events to code."""
    if not isinstance(targets, list):
        return "unknown"
    invalid_counts = []
    unavailable = False
    readable = False
    for target in targets:
        if not isinstance(target, dict):
            continue
        bound = target.get("candidate_bound_evidence")
        bound = bound if isinstance(bound, dict) else {}
        activation = bound.get("runtime_activation_context")
        activation = activation if isinstance(activation, dict) else {}
        invalid_count = activation.get("invalid_record_count")
        if (isinstance(invalid_count, int) and not isinstance(invalid_count, bool)
                and invalid_count > 0):
            invalid_counts.append(invalid_count)
        elif activation.get("state") == "unavailable":
            unavailable = True
        else:
            pointer = activation.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            readable = readable or bool(pointer.get("artifact_sha256"))
    if invalid_counts:
        return f"partial_invalid_records:{max(invalid_counts)}"
    if readable:
        return "readable"
    if unavailable:
        return "unavailable"
    return "unknown"


def _merge_exact_locality_projection_evidence(
    fresh_source: Dict[str, Any], displayed_candidate: Dict[str, Any],
    source_root: Optional[Path], displayed_candidate_id: str,
) -> Dict[str, Any]:
    """Carry displayed graph evidence onto its freshly validated exact source twin."""
    fresh_identity = _candidate_physical_identity(fresh_source, source_root)
    displayed_identity = _candidate_physical_identity(displayed_candidate, source_root)
    if not fresh_identity or fresh_identity != displayed_identity:
        return fresh_source

    merged = dict(fresh_source)
    graph_score = displayed_candidate.get("evidence_score")
    if isinstance(graph_score, dict):
        merged["evidence_score"] = dict(graph_score)
    for key in (
        "topology_state", "candidate_wiring", "candidate_wiring_summary",
        "production_reachability",
    ):
        if key in displayed_candidate:
            merged[key] = displayed_candidate[key]

    source_evidence = displayed_candidate.get("candidate_bound_evidence")
    source_evidence = source_evidence if isinstance(source_evidence, dict) else {}
    merged_evidence = merged.get("candidate_bound_evidence")
    merged_evidence = dict(merged_evidence) if isinstance(merged_evidence, dict) else {}
    for key in (
        "candidate_wiring", "candidate_wiring_summary", "static_graph_evidence",
    ):
        if key in source_evidence:
            merged_evidence[key] = source_evidence[key]
    displayed_coverage = source_evidence.get("evidence_coverage")
    displayed_coverage = displayed_coverage if isinstance(displayed_coverage, dict) else {}
    topology_coverage = displayed_coverage.get("static_topology")
    if isinstance(topology_coverage, dict):
        coverage = merged_evidence.get("evidence_coverage")
        coverage = dict(coverage) if isinstance(coverage, dict) else {}
        coverage["static_topology"] = topology_coverage
        merged_evidence["evidence_coverage"] = coverage
        if topology_coverage.get("state") in {"available", "supported"}:
            merged["topology_state"] = "supported"
    merged["candidate_bound_evidence"] = merged_evidence
    merged["projection_evidence_join"] = {
        "state": "exact_same_physical_locality",
        "display_candidate_id": displayed_candidate_id,
        "identity_key": list(fresh_identity),
        "basis": [
            "workspace_root", "relative_path", "source_sha256",
            "line_range", "class", "function", "node_type",
        ],
        "score_and_static_route": "reused_from_displayed_candidate",
    }
    return merged


def _candidate_source_reference(target: Dict[str, Any]) -> Dict[str, Any]:
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    provenance = evidence.get("source_provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    source_objects = provenance.get("source_objects")
    source_objects = source_objects if isinstance(source_objects, dict) else {}
    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
    source_record = source_objects.get(node_id)
    source_record = source_record if isinstance(source_record, dict) else {}
    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    file_path = target.get("probable_file") or target.get("file") or pointer.get("file")
    line_range = _candidate_line_range(target)
    start = line_range.get("start") if isinstance(line_range, dict) else None
    end = line_range.get("end") if isinstance(line_range, dict) else None
    source_hash = (
        target.get("source_sha256")
        or target.get("projection_source_sha256")
        or pointer.get("source_sha256")
        or source_record.get("current_source_sha256")
    )
    source_hash = str(source_hash) if source_hash else ""
    if len(source_hash) != 64 or any(
        character not in "0123456789abcdefABCDEF" for character in source_hash
    ):
        source_hash = ""
    if (
        not file_path
        or isinstance(start, bool)
        or not isinstance(start, int)
        or isinstance(end, bool)
        or not isinstance(end, int)
        or start < 1
        or end < start
    ):
        return {}
    return {
        "file": str(file_path),
        "line_range": {"start": start, "end": end},
        "source_sha256": source_hash or None,
        "currentness": source_record.get("source_currentness") or "unknown",
    }


def _candidate_v3_physical_identity(
    target: Dict[str, Any], fallback_root: str = "",
) -> Optional[tuple]:
    """Exact current physical callable identity for cross-lane deduplication."""
    reference = _candidate_source_reference(target)
    if not reference or not reference.get("source_sha256"):
        return None
    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    root = str(
        pointer.get("workspace_root") or target.get("workspace_root") or fallback_root
    )
    try:
        root = str(Path(root).resolve()) if root else ""
    except (OSError, RuntimeError, ValueError):
        return None
    file_path = str(reference.get("file") or "").replace("\\", "/")
    try:
        file_object = Path(file_path).expanduser()
        if not file_object.is_absolute():
            if not root:
                return None
            file_object = Path(root) / file_object
        absolute_file = str(file_object.resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    span = reference.get("line_range") or {}
    class_name = str(target.get("probable_class") or target.get("class_name") or "")
    method_name = str(
        target.get("probable_method") or target.get("method_name")
        or target.get("resolved_symbol") or target.get("symbol_name") or ""
    )
    if not file_path or not method_name:
        return None
    qualified = f"{class_name}.{method_name}" if class_name else method_name
    return (
        absolute_file,
        str(reference["source_sha256"]).casefold(),
        qualified.casefold(),
        span.get("start"),
        span.get("end"),
    )


def _retained_source_selector_for_candidate(
    candidate: Dict[str, Any], manifest: Any, workspace_root: str,
) -> str:
    """Return a retained source selector only for an exact path/range/hash twin."""
    if not isinstance(manifest, list):
        return ""
    source = candidate.get("source")
    source = source if isinstance(source, dict) else {}
    pointer = candidate.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    candidate_file = str(
        source.get("file") or source.get("absolute_path")
        or candidate.get("_relative_path") or pointer.get("file") or ""
    )
    candidate_range = source.get("line_range") or source.get("range")
    candidate_range = candidate_range if isinstance(candidate_range, dict) else {}
    candidate_hash = str(
        candidate.get("source_sha256") or source.get("source_sha256")
        or source.get("sha256") or pointer.get("source_sha256") or ""
    ).casefold()
    if (
        not candidate_file or not re.fullmatch(r"[0-9a-f]{64}", candidate_hash)
        or not isinstance(candidate_range.get("start"), int)
        or isinstance(candidate_range.get("start"), bool)
        or not isinstance(candidate_range.get("end"), int)
        or isinstance(candidate_range.get("end"), bool)
    ):
        return ""

    def absolute_file(root_value: Any, file_value: Any) -> str:
        raw = str(file_value or "")
        if not raw:
            return ""
        path = Path(raw)
        if not path.is_absolute():
            root = str(root_value or workspace_root or "")
            if not root:
                return ""
            path = Path(root) / path
        return os.path.normcase(os.path.abspath(str(path)))

    candidate_path = absolute_file(
        pointer.get("workspace_root") or candidate.get("_scope_root") or workspace_root,
        candidate_file,
    )
    if not candidate_path:
        return ""
    matches = []
    for row in manifest:
        if not isinstance(row, dict):
            continue
        row_pointer = row.get("source_pointer")
        row_pointer = row_pointer if isinstance(row_pointer, dict) else {}
        row_range = row.get("line_range")
        row_range = row_range if isinstance(row_range, dict) else {}
        row_path = absolute_file(
            row.get("workspace_root") or row_pointer.get("workspace_root"),
            row.get("file") or row.get("probable_file") or row_pointer.get("file"),
        )
        row_hash = str(
            row.get("source_index_sha256") or row.get("source_sha256")
            or row_pointer.get("source_sha256") or ""
        ).casefold()
        if (
            row_path == candidate_path
            and row_range.get("start") == candidate_range.get("start")
            and row_range.get("end") == candidate_range.get("end")
            and row_hash == candidate_hash
            and str(row.get("candidate_id") or "").startswith("PECS_SOURCE_ID:")
        ):
            matches.append(str(row["candidate_id"]))
    return matches[0] if len(matches) == 1 else ""


def _has_cited_object_history(history: Dict[str, Any], node_id: str) -> bool:
    if not node_id:
        return False
    records = history.get("records")
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict) or record.get("candidate_node_id") != node_id:
                continue
            pointer = record.get("source_pointer")
            if not isinstance(pointer, dict):
                continue
            if (
                pointer.get("thread_id")
                and pointer.get("message_id")
                and (pointer.get("text_sha256") or pointer.get("sha256"))
            ):
                return True
    episodes = history.get("episodes")
    if isinstance(episodes, list):
        for episode in episodes:
            if not isinstance(episode, dict):
                continue
            binding = episode.get("candidate_binding")
            if not isinstance(binding, dict):
                continue
            object_ids = binding.get("object_ids")
            if (
                binding.get("state") == "exact_object_ids_present"
                and isinstance(object_ids, list)
                and node_id in object_ids
            ):
                return True
    return False


def _history_association_present(history: Dict[str, Any], labels: set[str]) -> bool:
    entries = []
    for key in ("records", "episodes"):
        value = history.get(key)
        if isinstance(value, list):
            entries.extend(item for item in value if isinstance(item, dict))
    for entry in entries:
        values = {
                value for value in (
                    entry.get("association_type"),
                    entry.get("association"),
                    entry.get("relationship"),
                    entry.get("evidence_kind"),
                )
                if isinstance(value, str)
        }
        if values & labels:
            return True
    return False


def _candidate_evidence_priority(target: Dict[str, Any]) -> int:
    evidence = target.get("candidate_bound_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    history = evidence.get("historical_evidence")
    history = history if isinstance(history, dict) else {}
    node_id = str(target.get("node_id") or target.get("candidate_id") or "")
    if _has_cited_object_history(history, node_id):
        return 2
    return int(bool(_candidate_source_reference(target).get("source_sha256")))


def _has_navigable_locality_symbol(target: Dict[str, Any]) -> bool:
    """Only expose a current symbol range as a locality candidate."""
    pointer = target.get("source_pointer")
    pointer = pointer if isinstance(pointer, dict) else {}
    file_path = str(
        pointer.get("file") or target.get("file")
        or target.get("probable_file") or ""
    )
    line_range = _candidate_line_range(target)
    start, end = line_range.get("start"), line_range.get("end")
    if (
        target.get("integrity") == "fail"
        or not file_path
        or not isinstance(start, int) or isinstance(start, bool)
        or not isinstance(end, int) or isinstance(end, bool)
        or start < 1 or end < start
    ):
        return False
    class_name = str(target.get("probable_class") or target.get("class_name") or "")
    method_name = str(
        target.get("probable_method") or target.get("method_name")
        or target.get("resolved_symbol") or ""
    )
    symbol_name = str(target.get("symbol_name") or "")
    node_type = str(target.get("node_type") or "").casefold()
    if not (class_name or method_name or symbol_name):
        return False
    if node_type in {"file", "module"} and not (class_name or method_name):
        return False
    if not (class_name or method_name) and symbol_name:
        if Path(symbol_name).name.casefold() in {
            Path(file_path).name.casefold(), Path(file_path).stem.casefold(),
        }:
            return False
    return True


def _candidate_evidence_score(target: Dict[str, Any]) -> float:
    evidence = target.get("evidence_score")
    evidence = evidence if isinstance(evidence, dict) else {}
    value = evidence.get("value")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return float("-inf")


def _ranked_locality_candidates(
    projection: Dict[str, Any], *, navigable_only: bool = True,
    deduplicate_physical: bool = False,
    fallback_workspace_root: str = "",
) -> list[tuple[Dict[str, Any], str, str]]:
    """Return candidates in the same order used by the readable locality card."""
    candidates = []
    seen_ids = set()
    canonical_query = projection.get("canonical_query")
    canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
    query_text = str(canonical_query.get("issue") or canonical_query.get("query") or "")
    from pecs_query.query_parser import (
        QueryParser, query_requests_callable_locality,
        query_requests_component_ownership, query_term_roles,
    )
    from pecs_query.evidence_contract import (
        callable_evidence_terms, current_callable_source_calls,
        query_functional_action_groups,
    )
    from pecs_query.behavior_grounding import query_behavior, supported_behavior
    require_callable = query_requests_callable_locality(query_text)
    ownership_lookup = query_requests_component_ownership(query_text)
    parsed_terms = QueryParser.parse(query_text).terms
    query_roles = query_term_roles(parsed_terms, raw_query=query_text)
    ownership_subjects = {
        str(value).casefold()
        for value in query_roles.get("positive_functional_subjects", [])
        if value
    }
    query_concepts = set(query_roles["concepts"])
    query_actions = set(query_roles["actions"])
    action_groups = query_functional_action_groups(parsed_terms, raw_query=query_text)
    contextual_requirements, _excluded_subjects = query_behavior(query_text)
    from pecs_query.evidence_contract import explicit_symbols
    explicit_query_symbols = {
        str(value).casefold() for value in explicit_symbols(query_text)
    }
    workspace_scope = projection.get("workspace_evidence_scope")
    workspace_scope = workspace_scope if isinstance(workspace_scope, dict) else {}
    child_code = workspace_scope.get("child_code")
    child_code = child_code if isinstance(child_code, dict) else {}
    child_index = child_code.get("index")
    child_index = child_index if isinstance(child_index, dict) else {}
    nested_source_candidates = projection.get("nested_source_candidates")
    nested_source_fallback = (
        child_index.get("state") in {"missing", "invalid"}
        and isinstance(nested_source_candidates, list)
        and any(
            isinstance(candidate, dict)
            and candidate.get("candidate_kind") == "nested_source_discovery"
            for candidate in nested_source_candidates
        )
    )
    # A missing or invalid child index has an explicit source-only fallback. Keep
    # incomplete index candidates in the underlying projection for diagnostics,
    # but do not let them outrank or supply evidence to that child-only card.
    collections = (
        ("nested_source_candidates",)
        if nested_source_fallback else (
            "source_candidates", "runtime_targets", "advisory_localities",
            "nested_source_candidates",
        )
    )
    for collection in collections:
        values = projection.get(collection)
        if not isinstance(values, list):
            continue
        for target in values:
            if not isinstance(target, dict):
                continue
            if require_callable:
                node_type = str(target.get("node_type") or "").casefold()
                callable_name = str(
                    target.get("probable_method") or target.get("method_name") or ""
                )
                if not (callable_name or node_type in {"method", "function"}):
                    continue
            if navigable_only and not _has_navigable_locality_symbol(target):
                continue
            node_id = str(target.get("node_id") or target.get("candidate_id") or "")
            if node_id and node_id in seen_ids:
                continue
            if node_id:
                seen_ids.add(node_id)
            candidates.append((target, node_id, collection))

    def candidate_order_key(item: tuple[Dict[str, Any], str, str]) -> tuple:
        target, node_id, _collection = item
        evidence = target.get("candidate_bound_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        matched = set()
        for field in (
            "matched_query_terms", "matched_query_concepts",
            "matched_identifier_terms", "matched_file_terms",
            "matched_class_terms", "matched_function_terms",
        ):
            values = evidence.get(field) or target.get(field) or []
            if isinstance(values, list):
                matched.update(str(value).casefold() for value in values if value)
        matched_concepts = len(query_concepts.intersection(matched))
        exact_values = set(
            str(value).casefold()
            for value in target.get("exact_symbol_matches") or []
        )
        if target.get("exact_symbol_match") or target.get("match_basis") in {
            "exact_symbol", "exact_whole_identifier", "explicit_symbol"
        }:
            exact_values.add(str(target.get("symbol_name") or "").casefold())
        exact_symbol = bool(exact_values.intersection(explicit_query_symbols))

        current_source_action_hits = source_action_hits.get(node_id, set())
        callable_terms, _callable_subjects = callable_evidence_terms(target)
        contextual_requirement_hits = supported_behavior(
            contextual_requirements,
            [callable_terms],
        )
        source_behavior = target.get("source_behavior_evidence")
        source_behavior = source_behavior if isinstance(source_behavior, dict) else {}
        contextual_behavior_support = bool(
            source_behavior.get("state") == "supported"
            and _candidate_has_static_route(target, node_id)
        )

        history = evidence.get("historical_evidence")
        history = history if isinstance(history, dict) else {}
        associations = history.get("inferred_episode_associations") or []
        associations = associations if isinstance(associations, list) else []
        action_support = int(
            has_unconflicted_accepted_action_followup(associations, query_actions)
        )
        score = _candidate_evidence_score(target)
        path = str(target.get("file") or target.get("probable_file") or "")
        path_parts = [
            part for part in path.replace("\\", "/").split("/")
            if part and part != "."
        ]
        path_roles = set(_candidate_path_roles(path))
        is_test_evidence = "test_evidence" in path_roles
        is_backup = any("backup" in segment.casefold() for segment in path_parts)
        component_definition = bool(
            ownership_lookup
            and bool(
                target.get("probable_class") or target.get("class_name")
            )
            and not str(
                target.get("probable_method") or target.get("method_name") or ""
            )
            and str(target.get("node_type") or "unknown").casefold()
            in {"class", "unknown"}
            and ownership_subjects.intersection(matched)
            and _candidate_has_static_route(target, node_id)
            and not path_roles.intersection({
                "backup_path", "history_snapshot_path", "migration_copy_path",
                "next_variant_path", "test_evidence", "example_path",
            })
        )
        evidence_rank = target.get("evidence_rank")
        evidence_rank_key = (
            int(evidence_rank) if isinstance(evidence_rank, int) else 10**9
        )
        relevance = _candidate_relevance(target)
        score_key = -score if math.isfinite(score) else float("inf")
        route_strength = 0
        if ownership_lookup:
            wiring = evidence.get("candidate_wiring")
            wiring = wiring if isinstance(wiring, dict) else {}
            incoming = wiring.get("incoming_edge_fallback")
            incoming = incoming if isinstance(incoming, dict) else {}
            paths = incoming.get("paths")
            paths = paths if isinstance(paths, list) else []
            route_strength = sum(
                1
                for route in paths if isinstance(route, dict)
                and route.get("route_direction") == "source_to_candidate"
                for edge in (route.get("edges") or [])
                if isinstance(edge, dict)
                and isinstance(edge.get("metadata"), dict)
                and edge["metadata"].get("derivation") == "ast_constructor_call"
            )
        return (
            int(is_test_evidence), -int(component_definition), -route_strength,
            -len(contextual_requirement_hits),
            -int(contextual_behavior_support), -matched_concepts,
            -len(current_source_action_hits), -action_support,
            -int(exact_symbol), score_key, int(is_backup), len(path_parts),
            evidence_rank_key,
            -int(target.get("candidate_kind") == "current_source"),
            -relevance, node_id,
        )

    source_action_hits: Dict[str, set[str]] = {}
    if action_groups:
        for target, node_id, _collection in candidates:
            if not node_id or not _candidate_has_static_route(target, node_id):
                continue
            callable_calls = current_callable_source_calls(target)
            matched_actions = {
                label for label, aliases in action_groups
                if aliases.intersection(callable_calls)
            }
            if matched_actions:
                source_action_hits[node_id] = matched_actions
    candidates.sort(key=candidate_order_key)
    if not deduplicate_physical:
        return candidates
    # Different graph/source IDs can describe the same exact physical callable.
    # Keep the best already-ranked row once, but retain same-named copies from
    # distinct paths, revisions, ranges, or workspaces as separate candidates.
    deduplicated = []
    seen_physical = set()
    fallback_root = str(
        workspace_scope.get("source_workspace")
        or projection.get("workspace_root")
        or fallback_workspace_root
        or ""
    )
    for item in candidates:
        identity = _candidate_v3_physical_identity(item[0], fallback_root)
        if identity is not None and identity in seen_physical:
            continue
        if identity is not None:
            seen_physical.add(identity)
        deduplicated.append(item)
    return deduplicated


class PECSServiceFacade:
    """Internal service facade for PECS.

    Each method delegates to existing PECS modules. No business logic lives here.
    """

    def __init__(self, workspace_root: Optional[str] = None):
        resolved = Path(workspace_root or Path.cwd()).resolve()
        self.workspace_root: Path = resolved
        self._artifact_read_status: Dict[str, Dict[str, Any]] = {}
        if not resolved.is_dir():
            raise ValueError(f"Workspace is not a directory: {resolved}")
        self._pecs_dir = self.workspace_root / ".pecs"
        # Ephemeral response handles, not continuity state or current authority.
        self._projections = OrderedDict()
        self._projection_response_views = OrderedDict()
        self._projection_runtime_log_quality = OrderedDict()
        self._projection_bytes = 0

    @staticmethod
    def _encode_retained_projection(encoded: str) -> tuple[bytes, int]:
        """Compress a complete JSON response for bounded in-memory retention."""
        raw = encoded.encode("utf-8")
        if len(raw) > _MAX_UNCOMPRESSED_PROJECTION_BYTES:
            raise ValueError("Projection exceeds the uncompressed retention limit")
        compressed = zlib.compress(raw, level=_PROJECTION_CACHE_COMPRESSION_LEVEL)
        if len(compressed) > _MAX_RETAINED_PROJECTION_BYTES:
            raise ValueError("Projection exceeds the compressed retention limit")
        return compressed, len(compressed)

    @staticmethod
    def _decode_retained_projection(entry: Any) -> str:
        """Decode current compressed entries and legacy in-process JSON strings."""
        payload = entry[0] if isinstance(entry, tuple) and entry else entry
        if isinstance(payload, str):
            return payload
        if not isinstance(payload, bytes):
            raise LookupError("Retained projection has an unsupported cache representation")
        decoder = zlib.decompressobj()
        raw = decoder.decompress(payload, _MAX_UNCOMPRESSED_PROJECTION_BYTES + 1)
        if (
            len(raw) > _MAX_UNCOMPRESSED_PROJECTION_BYTES
            or decoder.unconsumed_tail
            or not decoder.eof
            or decoder.unused_data
        ):
            raise LookupError("Retained projection exceeds its safe decode bounds")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise LookupError("Retained projection is not valid UTF-8") from exc

    def _retain_projection(self, projection_id: str, encoded: str) -> bool:
        """Retain a lossless compressed response within count and byte budgets."""
        try:
            payload, compressed_size = self._encode_retained_projection(encoded)
        except ValueError:
            return False
        if compressed_size > _MAX_RETAINED_PROJECTION_BYTES:
            return False
        while self._projections and (
            len(self._projections) >= _MAX_RETAINED_PROJECTIONS
            or self._projection_bytes + compressed_size > _MAX_RETAINED_PROJECTION_BYTES
        ):
            old_id, (_, old_size) = self._projections.popitem(last=False)
            self._projection_response_views.pop(old_id, None)
            self._projection_runtime_log_quality.pop(old_id, None)
            self._projection_bytes -= old_size
        self._projections[projection_id] = (payload, compressed_size)
        self._projection_bytes += compressed_size
        return True

    def _remember_projection_response_view(self, projection_id: str, response_view: str) -> None:
        """Keep a bounded transport-view marker for correct selective paging."""
        if projection_id not in self._projections:
            return
        self._projection_response_views.pop(projection_id, None)
        self._projection_response_views[projection_id] = response_view
        while len(self._projection_response_views) > _MAX_RETAINED_PROJECTIONS:
            self._projection_response_views.popitem(last=False)

    def retained_runtime_log_quality(self, projection_id: str) -> str:
        """Return the bounded log-health summary captured for this session."""
        return str(self._projection_runtime_log_quality.get(projection_id) or "unknown")

    def _resolve_source_workspace_root(
        self, source_workspace_root: Optional[str]
    ) -> tuple[Path, str]:
        if source_workspace_root is None:
            return self.workspace_root, "service_workspace"
        if not isinstance(source_workspace_root, str) or not source_workspace_root.strip():
            raise ValueError("source_workspace_root must be a nonblank path")
        source_root = Path(source_workspace_root).expanduser().resolve()
        if not source_root.is_dir():
            raise ValueError("source_workspace_root must be an existing directory")
        if source_root == self.workspace_root:
            return source_root, "service_workspace"
        try:
            source_root.relative_to(self.workspace_root)
        except ValueError as exc:
            raise ValueError(
                "source_workspace_root must be the pinned workspace or an existing nested child"
            ) from exc
        return source_root, "nested_child"

    @staticmethod
    def _source_index_summary(health: Dict[str, Any]) -> Dict[str, Any]:
        # A healthy daemon can serve the child topology and source symbol
        # index from its current in-memory/alternate representations without
        # materializing these two optional JSON snapshots. Treating their
        # absent files as a missing child index forces a costly full source
        # rescan and discards usable, workspace-local evidence.
        required_artifacts = {
            "locality_index.json": health.get("locality_index_artifact_present"),
            "topology_compact.json": health.get("topology_artifact_present"),
            "source_symbol_index.json": health.get("source_symbol_index_artifact_present"),
        }
        artifact_states = health.get("artifact_read_states", {})
        artifact_states = artifact_states if isinstance(artifact_states, dict) else {}
        unavailable = [
            name for name in required_artifacts
            if artifact_states.get(name) not in (None, "loaded", "missing")
        ]
        missing = [
            name for name, present in required_artifacts.items()
            if not present and name not in unavailable
        ]
        optional_artifacts = {
            "workspace_graph.json": health.get("workspace_graph_artifact_present"),
            "workspace_registry.json": health.get("workspace_registry_artifact_present"),
        }
        optional_unavailable = [
            name for name in optional_artifacts
            if artifact_states.get(name) not in (None, "loaded", "missing")
        ]
        optional_missing = [
            name for name, present in optional_artifacts.items()
            if not present and name not in optional_unavailable
        ]
        unavailable.extend(optional_unavailable)
        graph_valid = bool(health.get("workspace_graph_valid"))
        registry_valid = bool(health.get("workspace_registry_valid"))
        ready = bool(
            not missing
            and health.get("topology_ready")
            and health.get("source_symbol_index_valid")
            and graph_valid
            and registry_valid
            and health.get("locality_entry_count", 0) > 0
        )
        state = "ready" if ready else "invalid" if unavailable else "missing" if missing else "invalid"
        return {
            "state": state,
            "missing_artifacts": missing,
            "unavailable_artifacts": unavailable,
            "optional_artifacts_missing": optional_missing,
            "workspace_graph_valid": graph_valid,
            "workspace_registry_valid": registry_valid,
            "topology_ready": bool(health.get("topology_ready")),
            "locality_entry_count": health.get("locality_entry_count", 0),
            "currentness": "unknown" if not ready else "not_verified",
        }

    @staticmethod
    def _nested_source_discovery(
        source_root: Path, query: str, max_candidates: int = 12
    ) -> tuple[Dict[str, Any], list[Dict[str, Any]]]:
        """Read current child source in memory; never borrow or write a parent graph."""
        from pecs_query.query_parser import QueryParser, query_term_roles
        from runtime.workspace.source_symbol_index import SourceSymbolIndex
        from runtime.workspace.workspace_scanner import scan_workspace_source_files

        root = source_root.resolve()
        discovered_files = scan_workspace_source_files(root)
        files = discovered_files[:MAX_NESTED_SOURCE_SCAN_FILES]
        scan_truncated = len(discovered_files) > len(files)
        source_index = SourceSymbolIndex.empty(root)
        build_events = source_index.rebuild(files)
        query_terms = QueryParser.parse(query).terms
        candidate_limit = min(max_candidates, MAX_NESTED_SOURCE_CANDIDATES)
        exact_candidates, exact_search = source_index.resolve_explicit_symbols(
            query,
            max_candidates=None,
        )
        # Preserve explicit current-source symbol matches as first-class
        # candidates, then fill the remaining bounded pool with natural-language
        # term matches. Exact identity is useful retrieval evidence, but does
        # not establish runtime participation or locality authority.
        exact_by_id: Dict[str, Dict[str, Any]] = {}
        for candidate in exact_candidates:
            node_id = str(candidate.get("node_id") or "")
            if not node_id:
                continue
            candidate["candidate_kind"] = "nested_source_discovery"
            candidate["authority_type"] = "advisory"
            candidate["advisory"] = True
            candidate["match_basis"] = "exact_current_source_symbol"
            candidate["source_currentness"] = "observed_current_at_consultation"
            candidate["topology_state"] = "unknown_child_index_missing"
            candidate["history_state"] = "candidate_link_not_established"
            candidate["runtime_state"] = "unknown"
            candidate["recommendation"] = False
            candidate["exact_symbol_matches"] = list(
                candidate.get("exact_symbol_matches") or []
            )
            exact_by_id[node_id] = candidate

        term_candidates, search = source_index.discover_query_terms(
            query_terms,
            # The file scan is already bounded. Preserve every matching
            # physical locality until current-source evidence scoring below;
            # only that ranked result may be paged to the consumer limit.
            max_candidates=None,
            priority_candidate_ids=exact_by_id,
        )

        candidates: List[Dict[str, Any]] = list(exact_by_id.values())
        seen_candidate_ids = set(exact_by_id)
        for candidate in term_candidates:
            node_id = str(candidate.get("node_id") or "")
            if not node_id:
                continue
            if node_id in exact_by_id:
                # Keep exact-source provenance while retaining the contextual
                # term evidence discovered for the same AST object.
                exact_by_id[node_id]["matched_query_terms"] = list(
                    candidate.get("matched_query_terms") or []
                )
                exact_by_id[node_id]["matched_term_count"] = int(
                    candidate.get("matched_term_count") or 0
                )
                continue
            if node_id in seen_candidate_ids:
                continue
            candidates.append(candidate)
            seen_candidate_ids.add(node_id)
        unavailable_file_count = sum(
            item.get("state") == "unavailable" for item in build_events
            if isinstance(item, dict)
        )
        observed_at = datetime.now(timezone.utc).isoformat()
        for candidate in candidates:
            node_id = str(candidate.get("node_id") or "")
            pointer = candidate.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            pointer["observed_at"] = observed_at
            candidate["source_observed_at"] = observed_at
            candidate["candidate_bound_evidence"] = {
                "candidate_node_id": node_id,
                "matched_query_terms": list(candidate.get("matched_query_terms") or []),
                "evidence_coverage": {
                    "physical_identity": {
                        "state": "available",
                        "source_pointer": pointer,
                    },
                    "static_topology": {
                        "state": "unknown",
                        "reason": "the nested child workspace index is missing",
                    },
                    "runtime_observation": {
                        "state": "unknown",
                        "reason": "no child-scoped runtime observation is available",
                    },
                },
                "historical_evidence": {
                    "state": "unknown",
                    "reason": (
                        "parent campaign history is reported separately; an exact "
                        "candidate link to this child source was not established"
                    ),
                    "records": [],
                    "episodes": [],
                },
                "contradictions": {"state": "unknown", "observed": []},
                "independent_verification": "not_established",
                "causality": "not_established",
            }
        summary = {
            "state": "available" if candidates else "no_source_match",
            "scope": "nested_child_current_source_only",
            "persisted": False,
            "observed_at": observed_at,
            "source_file_count": len(discovered_files),
            "scanned_source_file_count": len(files),
            "indexed_source_file_count": len(source_index.files),
            "unavailable_source_file_count": unavailable_file_count,
            "query_terms": query_terms,
            "matched_candidate_count": search.get("matched_candidate_count", 0),
            "exact_symbol_match_count": exact_search.get("matched_symbol_count", 0),
            "exact_symbol_omitted_candidate_count": exact_search.get(
                "omitted_candidate_count", 0
            ),
            "returned_candidate_count": len(candidates),
            "omitted_candidate_count": 0,
            "candidate_limit": candidate_limit,
            "truncated": bool(scan_truncated),
            "source_scan_truncated": scan_truncated,
            "term_candidates_scored_before_page": len(term_candidates),
            "order_basis": (
                "all exact and term-matched current-source identities are passed "
                "to the evidence scorer before the bounded response page"
            ),
            "score": "not_computed",
            "static_topology": "unknown_child_index_missing",
            "runtime_observation": "unknown",
            "parent_graph_used": False,
        }
        # Keep the exact bounded discovery set for the graph pass. This is
        # removed before any response is serialized and prevents a second
        # lexical scan or a separate graph-file cap.
        summary["_scoped_source_paths"] = tuple(files)
        summary["_source_symbol_index"] = source_index
        return summary, candidates

    @staticmethod
    def _nested_static_graph_evidence(
        source_root: Path, candidates: list[Dict[str, Any]],
        source_paths: Optional[Iterable[Path]] = None,
        source_bytes_by_relative_path: Optional[Dict[str, bytes]] = None,
        *,
        trace_query: str = "",
    ) -> tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
        """Build exact child-only graph evidence for every discovered row."""
        from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data
        from runtime.workspace.source_symbol_index import SourceSymbolIndex
        from runtime.workspace.workspace_scanner import scan_workspace_source_files
        from execution_graph.graph.workspace_graph import (
            AuthorityLevel, Edge, EdgeDirection, EdgeType, Graph, Node, NodeType,
        )
        from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
        from pecs_query.evidence_contract import contained_relative_path

        root = source_root.resolve()
        discovered = list(source_paths) if source_paths is not None else scan_workspace_source_files(root)
        bytes_by_path: Dict[str, bytes] = {}
        hashes: Dict[str, str] = {}
        supplied_bytes = source_bytes_by_relative_path or {}
        for raw_path in sorted(discovered):
            try:
                path = Path(raw_path).resolve()
                path.relative_to(root)
                relative = path.relative_to(root).as_posix()
                data = supplied_bytes.get(relative)
                if data is None:
                    data = path.read_bytes()
                if not isinstance(data, bytes):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            bytes_by_path[relative] = data
            hashes[relative] = hashlib.sha256(data).hexdigest()
        graph_data = build_static_workspace_graph_data(
            str(root), bytes_by_path, expected_source_sha256_by_relative_path=hashes,
        )
        nodes = graph_data.runtime_locality_payload
        # Index graph symbols once by their complete physical identity. The
        # source-index candidate is joined only when every scope/path/hash/
        # range/object component agrees with the static graph snapshot.
        graph_node_by_identity: Dict[tuple, tuple[str, Dict[str, Any]]] = {}
        for graph_id, value in nodes.items():
            if not isinstance(value, dict):
                continue
            kind = str(value.get("symbol_kind") or "")
            relative = str(value.get("file") or "")
            line_range = value.get("line_range")
            line_range = line_range if isinstance(line_range, dict) else {}
            try:
                graph_root = str(Path(str(value.get("workspace_root") or "")).resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            if (graph_root != str(root) or kind not in {"class", "method", "function"}
                    or relative not in bytes_by_path):
                continue
            key = (
                graph_root, relative, str(value.get("source_sha256") or ""),
                int(line_range.get("start") or 0), int(line_range.get("end") or 0),
                str(value.get("class") or ""), str(value.get("method") or ""), kind,
            )
            graph_node_by_identity[key] = (graph_id, value)

        graph = Graph(workspace_root=str(root))
        node_type_by_kind = {
            "class": NodeType.CLASS, "method": NodeType.METHOD,
            "function": NodeType.FUNCTION,
        }
        for graph_id, value in nodes.items():
            if not isinstance(value, dict):
                continue
            relative = str(value.get("file") or "")
            if relative not in bytes_by_path:
                continue
            kind = str(value.get("symbol_kind") or "")
            node_type = node_type_by_kind.get(kind, NodeType.MODULE)
            class_name = str(value.get("class") or "")
            method_name = str(value.get("method") or "")
            canonical_name = method_name or class_name or Path(relative).stem
            metadata = {
                "file": relative,
                "source_sha256": value.get("source_sha256"),
                "graph_source_sha256": value.get("source_sha256"),
                "line_range": value.get("line_range"),
                "source_binding": value.get("source_binding") or {},
            }
            graph.register_node(Node(
                node_id=graph_id, node_type=node_type,
                canonical_name=canonical_name, module_path=relative,
                class_name=class_name or None, method_name=method_name or None,
                authority_level=AuthorityLevel.WORKSPACE_STATE,
                source_file=relative, metadata=metadata,
            ))
        for raw_edge in graph_data.runtime_topology_edges:
            source_id = str(raw_edge.get("from") or "")
            target_id = str(raw_edge.get("to") or "")
            if source_id not in graph.nodes or target_id not in graph.nodes:
                continue
            edge_type = str(raw_edge.get("type") or "")
            if edge_type not in {
                EdgeType.IMPORT.value,
                EdgeType.METHOD_CALL.value,
                EdgeType.SIGNAL_SLOT.value,
            }:
                continue
            metadata = {
                "line": raw_edge.get("line"),
                "callsite_line": raw_edge.get("line"),
                "derivation": raw_edge.get("derivation"),
                "static_evidence": raw_edge.get("static_evidence"),
                "runtime_observation": "unknown",
                "callsite_file": raw_edge.get("callsite_file"),
                "source_sha256": raw_edge.get("source_sha256"),
                "target_sha256": raw_edge.get("target_sha256"),
                "supporting_import_line": raw_edge.get("supporting_import_line"),
            }
            edge_key = json.dumps(
                [source_id, target_id, edge_type, raw_edge.get("line"),
                 raw_edge.get("derivation"), raw_edge.get("source_sha256"),
                 raw_edge.get("target_sha256")],
                ensure_ascii=True, separators=(",", ":"),
            )
            graph.register_edge(Edge(
                edge_id=hashlib.sha256(edge_key.encode("utf-8")).hexdigest(),
                source_node_id=source_id, target_node_id=target_id,
                edge_type=EdgeType(edge_type), direction=EdgeDirection.DIRECTED,
                runtime_verified=False, metadata=metadata,
            ))

        # Navigation will freshly hash each used file before it can reuse the
        # exact AST symbol records already emitted by this child graph build.
        source_index = SourceSymbolIndex.empty(root)
        source_index.files.update({
            str(row["file"]): row
            for row in nodes.values()
            if isinstance(row, dict) and row.get("file") in hashes
            and isinstance(row.get("symbols"), list)
        })
        preferred_route_callers = set()
        if re.search(r"\b(?:trace|call chain|static routes?)\b", trace_query, re.I):
            from pecs_query.evidence_contract import explicit_symbols

            named_callers = {name.casefold() for name in explicit_symbols(trace_query)}
            for graph_id, row in nodes.items():
                qualified = ".".join(
                    str(row[key]) for key in ("class", "method") if row.get(key)
                ).casefold()
                if qualified and qualified in named_callers:
                    preferred_route_callers.add(graph_id)
        nav_builder = NavigationGraphBuilder(
            root, graph, source_symbol_index=source_index, cache_path_provenance=True,
            preferred_route_callers=preferred_route_callers,
        )
        by_candidate: Dict[str, Dict[str, Any]] = {}
        wired_candidate_count = 0
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            node_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            pointer = candidate.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            declared_root = candidate.get("workspace_root") or pointer.get("workspace_root")
            try:
                candidate_root = str(Path(str(declared_root or "")).resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            if candidate_root != str(root):
                continue
            raw_relative = str(candidate.get("file") or candidate.get("probable_file") or "").replace("\\", "/")
            relative = contained_relative_path(root, raw_relative)
            if not relative or relative != raw_relative or relative not in bytes_by_path:
                continue
            span = candidate.get("line_range")
            span = span if isinstance(span, dict) else {}
            pointer_range = pointer.get("line_range")
            pointer_range = pointer_range if isinstance(pointer_range, dict) else {}
            if span != pointer_range:
                continue
            digest = str(candidate.get("source_sha256") or pointer.get("source_sha256") or "")
            if not digest or hashes.get(relative) != digest:
                continue
            key = (
                str(root), relative, digest,
                int(span.get("start") or 0), int(span.get("end") or 0),
                str(candidate.get("probable_class") or ""),
                str(candidate.get("probable_method") or ""),
                str(candidate.get("node_type") or ""),
            )
            graph_match = graph_node_by_identity.get(key)
            if graph_match is None:
                # Some validated runtime wrappers carry the correct PECS_ID,
                # file and source hash, but only a file-wide line range. Resolve
                # the exact current AST range only when that node ID identifies
                # the unique graph node with the same physical source identity
                # and symbol fields.
                candidate_graph_id = str(candidate.get("node_id") or "")
                graph_node = nodes.get(candidate_graph_id)
                graph_range = graph_node.get("line_range") if isinstance(graph_node, dict) else None
                graph_range = graph_range if isinstance(graph_range, dict) else {}
                graph_kind = str(graph_node.get("symbol_kind") or "") if isinstance(graph_node, dict) else ""
                graph_matches_identity = bool(
                    graph_node
                    and graph_node.get("file") == relative
                    and graph_node.get("source_sha256") == digest
                    and graph_kind == str(candidate.get("node_type") or "")
                    and str(graph_node.get("method") or "") == str(candidate.get("probable_method") or "")
                    and str(graph_node.get("class") or "") == str(candidate.get("probable_class") or "")
                    and graph_range.get("start")
                    and graph_range.get("end")
                )
                if not graph_matches_identity:
                    continue
                graph_match = (candidate_graph_id, graph_node)
            graph_id, graph_node = graph_match
            detail, summary = nav_builder._candidate_wiring(graph_id, [])
            incoming = detail.get("incoming_edge_fallback")
            incoming = incoming if isinstance(incoming, dict) else {}
            paths = [
                item for item in incoming.get("paths", [])
                if isinstance(item, dict)
                and item.get("state") == "available_static_possible_wiring"
            ]
            if not paths:
                regular_wiring = detail.get("candidate_wiring")
                regular_wiring = regular_wiring if isinstance(regular_wiring, dict) else {}
                regular_paths = regular_wiring.get("paths")
                regular_paths = regular_paths if isinstance(regular_paths, list) else []
                paths = [
                    item for item in regular_paths
                    if isinstance(item, dict)
                    and item.get("state") == "available_static_possible_wiring"
                    and item.get("route_direction") == "source_to_candidate"
                ]
            by_candidate[node_id] = {
                "candidate_node_id": node_id,
                "graph_node_id": graph_id,
                "candidate_line_range": dict(graph_node.get("line_range") or {}),
                "state": "available" if paths else detail.get("state", "unavailable"),
                "has_verified_path": bool(paths),
                # Preserve the legacy private helper shape while exposing the
                # complete v1 wiring envelope for new consumers.
                "paths": paths,
                "runtime_observation": "unknown",
                "candidate_wiring": detail,
                "candidate_wiring_summary": summary,
            }
            if paths:
                wired_candidate_count += 1
        summary = {
            "state": "available" if graph_data.runtime_topology_edges else "no_static_edges",
            "scope": "nested_child_exact_source_snapshots_only",
            "source_file_count": len(discovered),
            "scanned_source_file_count": len(bytes_by_path),
            "source_scan_truncated": False,
            "node_count": len(nodes),
            "edge_count": len(graph_data.runtime_topology_edges),
            "wired_candidate_count": wired_candidate_count,
            "runtime_observation": "unknown",
            "parent_graph_used": False,
        }
        return summary, by_candidate

    @staticmethod
    def _attach_selected_current_source_routes(
        projection: Dict[str, Any], source_root: Path, *, limit: int = 12,
    ) -> int:
        """Attach freshly derived static routes to already selected, validated candidates.

        The source scan is limited to candidate files already present in this
        projection. Every route is joined by exact workspace, relative path,
        SHA-256, AST range and symbol identity. Static edges never claim runtime
        execution and this helper does not change candidate selection or scores.
        """
        root = source_root.resolve()
        selected: list[tuple[str, Dict[str, Any]]] = []
        seen: set[str] = set()
        for collection in ("source_candidates", "runtime_targets"):
            rows = projection.get(collection)
            if not isinstance(rows, list):
                continue
            for target in rows:
                if not isinstance(target, dict):
                    continue
                node_id = str(target.get("candidate_id") or target.get("node_id") or "")
                checks = target.get("validation_checks")
                checks = checks if isinstance(checks, dict) else {}
                if (
                    not node_id
                    or node_id in seen
                    or not (
                        target.get("integrity") == "pass"
                        or checks.get("current_source_identity") == "pass"
                    )
                ):
                    continue
                pointer = target.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                declared_root = pointer.get("workspace_root") or target.get("workspace_root")
                if declared_root:
                    try:
                        if Path(str(declared_root)).expanduser().resolve() != root:
                            continue
                    except (OSError, RuntimeError, ValueError):
                        continue
                # Runtime target records are scoped by the adapter invocation,
                # even when their compact wrapper omits workspace_root.
                raw_path = str(target.get("file") or target.get("probable_file") or pointer.get("file") or "")
                from pecs_query.evidence_contract import contained_relative_path
                relative = contained_relative_path(root, raw_path)
                if not relative:
                    continue
                span = target.get("line_range") or pointer.get("line_range")
                if not isinstance(span, dict) or not span.get("start") or not span.get("end"):
                    continue
                digest = str(
                    target.get("source_sha256")
                    or target.get("projection_source_sha256")
                    or pointer.get("source_sha256")
                    or ""
                )
                if len(digest) != 64:
                    continue
                normalized = dict(target)
                normalized.update({
                    "candidate_id": node_id,
                    "node_id": node_id,
                    "file": relative,
                    "probable_file": relative,
                    "source_sha256": digest,
                    "line_range": dict(span),
                    "source_pointer": {
                        "workspace_root": str(root),
                        "file": relative,
                        "source_sha256": digest,
                        "line_range": dict(span),
                    },
                })
                selected.append((collection, normalized))
                seen.add(node_id)
                if len(selected) >= max(1, min(int(limit), 12)):
                    break
            if len(selected) >= max(1, min(int(limit), 12)):
                break
        if not selected:
            return 0

        files = sorted({
            (root / candidate["file"]).resolve()
            for _, candidate in selected
        })
        graph_summary, graph_by_candidate = PECSServiceFacade._nested_static_graph_evidence(
            root, [candidate for _, candidate in selected], source_paths=files,
        )
        del graph_summary
        attached = 0
        for collection, normalized in selected:
            node_id = normalized["candidate_id"]
            wiring = graph_by_candidate.get(node_id)
            if not isinstance(wiring, dict):
                continue
            target = next(
                (
                    row for row in projection.get(collection, [])
                    if isinstance(row, dict)
                    and str(row.get("candidate_id") or row.get("node_id") or "") == node_id
                ),
                None,
            )
            if target is None:
                continue
            # Keep already verified candidate-bound paths from the canonical
            # graph even when this bounded source-only rebuild finds a valid
            # direct caller. Replacing the existing wiring here can erase a
            # longer launch route and leave the consumer with only the final
            # callsite. The existing path is retained only after the shared
            # same-scope hash/range/callsite validator checks it against the
            # current candidate identity. The fresh route is not merged here;
            # preserving one validated route set is safer than combining
            # independently produced summaries with different path budgets.
            existing_graph_id = _candidate_graph_node_identity(target, node_id)
            retained = dict(target)
            retained["node_id"] = existing_graph_id
            from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

            verified_existing = PECSLiteRuntimeAdapter._verified_callable_graph_paths(
                retained,
                str(root),
                candidate_node_type_from_exact_join=str(target.get("node_type") or "") or None,
            )
            if verified_existing:
                continue
            normalized["candidate_bound_evidence"] = target.get("candidate_bound_evidence")
            PECSServiceFacade._attach_nested_static_graph_evidence(
                root, [normalized], {node_id: wiring},
            )
            evidence = normalized.get("candidate_bound_evidence")
            if isinstance(evidence, dict):
                target["candidate_bound_evidence"] = evidence
                target["topology_state"] = normalized.get("topology_state")
                exact_range = wiring.get("candidate_line_range")
                if (
                    isinstance(exact_range, dict)
                    and exact_range.get("start")
                    and exact_range.get("end")
                ):
                    target["line_range"] = dict(exact_range)
                    target["source_pointer"] = {
                        "node_id": node_id,
                        "workspace_root": str(root),
                        "file": normalized["file"],
                        "line_range": dict(exact_range),
                        "source_sha256": normalized["source_sha256"],
                    }
                attached += 1
        return attached

    @staticmethod
    def _attach_nested_static_graph_evidence(
        source_root: Path,
        candidates: list[Dict[str, Any]],
        graph_by_candidate: Dict[str, Dict[str, Any]],
    ) -> None:
        """Attach only exact child-scope, hash-current static wiring details."""
        root = str(source_root.resolve())
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            node_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            wiring = graph_by_candidate.get(node_id)
            if not isinstance(wiring, dict):
                continue
            evidence = candidate.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            evidence["candidate_wiring"] = wiring.get("candidate_wiring", {})
            evidence["candidate_wiring_summary"] = wiring.get("candidate_wiring_summary", {})
            evidence["static_graph_evidence"] = {
                "schema": "pecs.candidate_wiring.v1",
                "state": (
                    "available_static_possible_wiring"
                    if wiring.get("has_verified_path") else "no_verified_incoming_edge"
                ),
                "workspace_root": root,
                "graph_node_id": wiring.get("graph_node_id"),
                "runtime_observation": "unknown",
            }
            candidate["candidate_bound_evidence"] = evidence
            if wiring.get("has_verified_path"):
                candidate["same_scope_graph_node_id"] = wiring.get("graph_node_id")
            candidate["topology_state"] = (
                "child_scoped_static_possible_wiring"
                if wiring.get("has_verified_path") else "unknown_child_index_missing"
            )

    @staticmethod
    def _attach_indexed_child_exact_graph_evidence(
        projection: Dict[str, Any], source_root: Path, query: str
    ) -> Dict[str, Any]:
        """Derive child-only static wiring for one exact, already materialized source identity."""
        from pecs_query.evidence_contract import contained_relative_path, explicit_symbols, locality_identity

        manifest = projection.get("source_candidate_manifest")
        manifest = manifest if isinstance(manifest, list) else []
        explicit_keys = {
            locality_identity(value) for value in explicit_symbols(query) if value
        }
        exact_ids = {
            str(row.get("candidate_id") or "")
            for row in manifest
            if isinstance(row, dict)
            and explicit_keys.intersection(
                locality_identity(value)
                for value in row.get("exact_symbol_matches") or []
                if value
            )
        }
        if not exact_ids:
            return {}

        candidates = projection.get("source_candidates")
        candidates = candidates if isinstance(candidates, list) else []
        selected = [
            row for row in candidates
            if isinstance(row, dict)
            and str(row.get("candidate_id") or row.get("node_id") or "") in exact_ids
        ][:1]
        if not selected:
            return {
                "state": "exact_source_match_not_materialized",
                "candidate_count": 0,
                "runtime_observation": "unknown",
            }

        root = source_root.resolve()
        target = selected[0]
        candidate_id = str(target.get("candidate_id") or target.get("node_id") or "")
        pointer = target.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        declared_root = str(pointer.get("workspace_root") or target.get("workspace_root") or "")
        try:
            root_matches = bool(declared_root) and Path(declared_root).resolve() == root
        except (OSError, RuntimeError, ValueError):
            root_matches = False
        relative = contained_relative_path(
            root, pointer.get("file") or target.get("file") or target.get("probable_file")
        )
        if not candidate_id or not root_matches or not relative:
            target["recommendation"] = False
            target["nested_child_static_wiring_state"] = "unavailable_unverified_scope"
            return {
                "state": "exact_source_identity_scope_unverified",
                "candidate_count": 1,
                "runtime_observation": "unknown",
            }
        source_path = (root / relative).resolve()
        try:
            source_path.relative_to(root)
        except (OSError, RuntimeError, ValueError):
            target["recommendation"] = False
            target["nested_child_static_wiring_state"] = "unavailable_unverified_scope"
            return {
                "state": "exact_source_identity_scope_unverified",
                "candidate_count": 1,
                "runtime_observation": "unknown",
            }

        graph_summary, graph_by_candidate = PECSServiceFacade._nested_static_graph_evidence(
            root, selected, source_paths=[source_path],
        )
        PECSServiceFacade._attach_nested_static_graph_evidence(
            root, selected, graph_by_candidate,
        )
        graph_row = graph_by_candidate.get(candidate_id)
        wired = bool(
            isinstance(graph_row, dict) and graph_row.get("has_verified_path")
        )
        if not wired:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            evidence["candidate_wiring"] = {
                "schema": "pecs.candidate_wiring.v1",
                "candidate_node_id": candidate_id,
                "runtime_observation": "unknown",
                "paths": [],
                "incoming_edge_fallback": {
                    "state": "no_verified_child_static_route",
                    "paths": [],
                },
            }
            evidence["static_graph_evidence"] = {
                "schema": "pecs.candidate_wiring.v1",
                "state": "no_verified_child_static_route",
                "workspace_root": str(root),
                "runtime_observation": "unknown",
            }
            target["candidate_bound_evidence"] = evidence
            target["topology_state"] = "no_verified_child_static_route"
            target["recommendation"] = False
            target["nested_child_static_wiring_state"] = "advisory_route_unavailable"
        else:
            target["recommendation"] = False
            target["nested_child_static_wiring_state"] = "available_static_possible_wiring"

        target["nested_child_graph_scope"] = "nested_child_exact_source_snapshots_only"
        return {
            "state": (
                "available_static_possible_wiring"
                if wired else "advisory_route_unavailable"
            ),
            "candidate_id": candidate_id,
            "candidate_count": 1,
            "static_route_count": 1 if wired else 0,
            "scope": "nested_child_exact_source_snapshots_only",
            "runtime_observation": "unknown",
            "graph": {
                key: graph_summary.get(key)
                for key in (
                    "state", "source_file_count", "scanned_source_file_count",
                    "node_count", "edge_count", "wired_candidate_count",
                    "parent_graph_used",
                )
            },
        }

    @staticmethod
    def _score_and_page_nested_source_candidates(
        query: str,
        candidates: list[Dict[str, Any]],
        candidate_limit: int,
        workspace_root: Optional[str] = None,
    ) -> tuple[list[Dict[str, Any]], Dict[str, Any]]:
        """Rank all bounded-scan candidates before selecting a response page."""
        from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

        scoring_view = {
            "workspace_root": workspace_root or "",
            "canonical_query": {"issue": query},
            "source_candidates": candidates,
            "runtime_targets": [],
            "locality_assessment": {},
        }
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(
            scoring_view, source_snapshot_cache={}
        )
        ranked = list(scoring_view["source_candidates"])
        ranked.sort(key=lambda item: (
            int(item.get("evidence_rank") or 10**9),
            str(item.get("node_id") or item.get("candidate_id") or ""),
        ))
        limit = max(0, int(candidate_limit))
        selected = ranked[:limit]
        return selected, {
            "scored_candidate_count": len(ranked),
            "returned_candidate_count": len(selected),
            "omitted_candidate_count": max(0, len(ranked) - len(selected)),
            "candidate_limit": limit,
            "truncated": len(ranked) > len(selected),
            "order_basis": "current-source evidence score before bounded response page",
        }

    @staticmethod
    def _nested_source_manifest_boundary(
        query: str,
        candidates: list[Dict[str, Any]],
        workspace_root: Path,
        *,
        offset: int,
        limit: int,
        materialization_ids: Optional[list[str]] = None,
        graph_by_candidate: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]], Dict[str, int]]:
        """Order child physical rows on lightweight evidence before enrichment."""
        from pecs_query.behavior_grounding import (
            CurrentSourceBehaviorRequestCache, behavior_terms, contextual_page_transform_evidence,
            current_source_callable_behavior,
            query_behavior, supported_behavior,
        )
        from pecs_query.evidence_contract import (
            callable_evidence_terms, contained_relative_path, explicit_symbols,
            query_functional_action_groups, query_term_groups,
        )
        from pecs_query.query_parser import QueryParser, query_term_roles

        parsed_query_terms = QueryParser.parse(query).terms
        groups = query_term_groups(parsed_query_terms, atomic_acronym_compounds=True)
        action_groups = query_functional_action_groups(
            parsed_query_terms, raw_query=query,
        )
        roles = query_term_roles(parsed_query_terms, raw_query=query)
        contextual_requirements, _excluded_subjects = query_behavior(query)
        action_labels = {label for label, _aliases in action_groups}
        positive_subject_labels = {
            str(value).casefold()
            for value in (roles.get("positive_functional_subjects") or []) if value
        }
        subject_groups = [
            (label, aliases) for label, aliases in groups
            if label in positive_subject_labels and label not in action_labels
        ]
        explicit = {item.casefold() for item in explicit_symbols(query)}
        root = str(workspace_root.resolve())
        manifest = []
        behavior_cache = CurrentSourceBehaviorRequestCache()

        def copy_penalty(relative: str) -> int:
            normalized = relative.replace("\\", "/").strip("/").casefold()
            segments = [segment for segment in normalized.split("/") if segment]
            if not segments:
                return 0
            penalty_segments = {
                "archive", "archived", "backup", "backups", "beta", "beta 2",
                "working", "flawed", "historical", "candidate_sources",
                "internal_test_builds", "reports", "swift port",
            }
            penalty = sum(
                1 for segment in segments
                if segment in penalty_segments
                or "backup" in segment
                or "working_backup" in segment
                or "flawed" in segment
                or segment.startswith("git_")
            )
            return penalty
        # Visit candidates from the same source snapshot together so the
        # bounded AST cache does not evict a file between its callables.
        source_order = sorted(
            (item for item in candidates if isinstance(item, dict)),
            key=lambda item: (str(item.get("file") or ""), str(item.get("source_sha256") or "")),
        )
        for candidate in source_order:
            context = candidate.get("matched_context")
            if not isinstance(context, dict):
                context = {
                    "file": candidate.get("matched_file_terms", []),
                    "class": candidate.get("matched_class_terms", []),
                    "function": candidate.get("matched_function_terms", []),
                }
            context_terms = {
                str(value).casefold()
                for dimension in ("file", "class", "function")
                for value in (context.get(dimension) or [])
                if isinstance(value, str) and value
            }
            matched = sorted({
                str(item).casefold()
                for item in candidate.get("matched_query_terms", [])
                if isinstance(item, str) and item
            } | context_terms)
            concepts = sorted(label for label, aliases in groups if aliases.intersection(matched))
            callable_actions, callable_subject_terms = callable_evidence_terms(candidate)
            callable_name_terms = behavior_terms(" ".join(
                value for value in (
                    str(candidate.get("probable_class") or candidate.get("class_name") or ""),
                    str(candidate.get("probable_method") or candidate.get("method_name")
                        or candidate.get("symbol_name") or "").rsplit(".", 1)[-1],
                ) if value
            ))
            source_behavior = current_source_callable_behavior(candidate, workspace_root, behavior_cache)
            contextual_requirement_hits = supported_behavior(
                contextual_requirements,
                [callable_name_terms, set(source_behavior.get("terms") or set())],
            )
            contextual_behavior = contextual_page_transform_evidence(query, source_behavior)
            functional_actions = sorted(
                label for label, aliases in action_groups
                if aliases.intersection(callable_actions)
            )
            functional_subjects = sorted(
                label for label, aliases in subject_groups
                if aliases.intersection(callable_subject_terms)
            )
            if contextual_behavior:
                functional_actions = sorted({*functional_actions, "contextual page transformation"})
                functional_subjects = sorted({
                    *functional_subjects,
                    *(
                        set(contextual_behavior.get("query_subject_terms") or [])
                        & set(contextual_behavior.get("source_subject_terms") or [])
                    ),
                })
            dimensions = list(candidate.get("matched_context_dimensions") or [])
            exact = list(candidate.get("exact_symbol_matches") or [])
            range_value = candidate.get("line_range")
            range_value = dict(range_value) if isinstance(range_value, dict) else {}
            pointer = candidate.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            node_id = str(candidate.get("node_id") or candidate.get("candidate_id") or "")
            digest = str(candidate.get("source_sha256") or pointer.get("source_sha256") or "")
            relative = str(candidate.get("file") or "").replace("\\", "/")
            source_call_count = int(source_behavior.get("source_observed_call_count") or 0)
            source_call_lines = list(
                source_behavior.get("source_observed_call_lines") or []
            )
            manifest.append({
                "candidate_id": node_id,
                "node_id": node_id,
                "workspace_root": root,
                "file": relative,
                "symbol_name": str(candidate.get("symbol_name") or ""),
                "probable_class": str(candidate.get("probable_class") or ""),
                "probable_method": str(candidate.get("probable_method") or ""),
                "node_type": str(candidate.get("node_type") or "unknown"),
                "line_range": range_value,
                "source_sha256": digest,
                "source_pointer": {
                    "schema": "pecs.source_pointer.v1", "workspace_root": root,
                    "file": relative, "line_range": range_value,
                    "node_id": node_id, "source_sha256": digest,
                },
                "matched_query_terms": matched,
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
                "matched_context_dimensions": sorted(str(x) for x in dimensions),
                "exact_symbol_matches": [str(x) for x in exact],
                "source_observed_call_count": source_call_count,
                "source_observed_call_lines": source_call_lines[:8],
                "lightweight_evidence": {
                    "matched_concept_count": len(concepts),
                    "matched_functional_action_count": len(functional_actions),
                    "matched_functional_subject_count": len(functional_subjects),
                    "matched_context_dimensions": len(dimensions),
                    "physical_digest_available": bool(digest),
                    "source_observed_call_count": source_call_count,
                    "source_observed_call_lines": source_call_lines[:8],
                    "same_scope_graph_support": bool(
                        (graph_by_candidate or {}).get(node_id, {}).get("has_verified_path")
                    ),
                },
                "same_scope_graph_support": bool(
                    (graph_by_candidate or {}).get(node_id, {}).get("has_verified_path")
                ),
                "same_scope_graph_node_id": (
                    (graph_by_candidate or {}).get(node_id, {}).get("graph_node_id")
                    if (graph_by_candidate or {}).get(node_id, {}).get("has_verified_path")
                    else None
                ),
                "materialization_state": "unvalidated_deferred",
                "recommendation": False,
            })
        manifest.sort(key=lambda item: (
            -int(
                (item.get("source_behavior_evidence") or {}).get("state") == "supported"
            ),
            -len(item.get("matched_contextual_requirements") or []),
            -(
                len(item.get("matched_functional_actions") or []) * 4
                + len(item.get("matched_functional_subjects") or []) * 2
                + len(item.get("matched_query_concepts") or [])
            ),
            -int(item.get("source_observed_call_count") or 0),
            copy_penalty(str(item.get("file") or "")),
            -len(item.get("matched_functional_actions") or []),
            -len(item.get("matched_functional_subjects") or []),
            -int(bool(item.get("same_scope_graph_support"))),
            -int(bool({str(x).casefold() for x in item.get("exact_symbol_matches", [])} & explicit)),
            -len(item.get("matched_query_concepts") or []),
            -len(item.get("matched_context_dimensions") or []),
            str(item.get("file") or ""),
            int((item.get("line_range") or {}).get("start") or 0),
            str(item.get("candidate_id") or ""),
        ))
        forced = {str(item) for item in (materialization_ids or []) if item}
        selected_manifest = [item for item in manifest if item["candidate_id"] in forced][:limit]
        if len(selected_manifest) < limit:
            selected_ids = {item["candidate_id"] for item in selected_manifest}
            selected_manifest.extend(
                item for item in manifest[max(0, offset):]
                if item["candidate_id"] not in selected_ids
            )
            selected_manifest = selected_manifest[:limit]
        if not materialization_ids:
            preservation = next(
                (
                    item for item in manifest
                    if int(item.get("source_observed_call_count") or 0) > 0
                    and item.get("matched_functional_actions")
                    and item.get("matched_functional_subjects")
                ),
                None,
            )
            if preservation is not None:
                selected_ids = {item["candidate_id"] for item in selected_manifest}
                if preservation["candidate_id"] not in selected_ids:
                    replacement = next(
                        (
                            item for item in reversed(selected_manifest)
                            if not (
                                item.get("matched_functional_actions")
                                and item.get("matched_functional_subjects")
                                and int(item.get("source_observed_call_count") or 0) > 0
                            )
                        ),
                        None,
                    )
                    if replacement is not None:
                        selected_manifest.remove(replacement)
                    elif len(selected_manifest) >= limit:
                        selected_manifest.pop()
                    selected_manifest.append(preservation)
                    selected_manifest.sort(key=lambda item: next(
                        (i for i, row in enumerate(manifest)
                         if row["candidate_id"] == item["candidate_id"]),
                        10**9,
                    ))
        if (
            offset == 0 and not materialization_ids and graph_by_candidate and explicit
            and re.search(r"\b(?:trace|call chain|static routes?)\b", query, re.I)
        ):
            # Preserve requested siblings from one verified physical caller
            # before spending the bounded page on copies of one destination.
            # Keep every physical copy in the ranked, pageable manifest.
            destinations_by_caller: Dict[tuple, Dict[str, Dict[str, Any]]] = {}
            for item in manifest:
                method = str(item.get("probable_method") or "")
                symbol = str(item.get("symbol_name") or method).casefold()
                if not symbol:
                    continue
                exact = bool({symbol, method.casefold()} & explicit)
                wiring = graph_by_candidate.get(item["candidate_id"], {})
                if not wiring.get("has_verified_path"):
                    continue
                direct_routes = [
                    route for route in wiring.get("paths", [])
                    if route.get("state") == "available_static_possible_wiring"
                    and len(route.get("edges") or []) == 1
                ]
                for caller in _requested_trace_callers(query, explicit, method, exact, direct_routes):
                    span = caller.get("source_range") or {}
                    identity = (
                        caller.get("workspace_root"), caller.get("source_relative_path"),
                        caller.get("node_id"), caller.get("current_source_sha256"),
                        span.get("start"), span.get("end"),
                    )
                    destinations_by_caller.setdefault(identity, {}).setdefault(symbol, item)
            siblings = max(destinations_by_caller.values(), key=len, default={})
            if len(siblings) > 1:
                reserved_ids = {
                    item["candidate_id"] for item in list(siblings.values())[:limit]
                }
                remaining = [item for item in selected_manifest if item["candidate_id"] not in reserved_ids]
                page_ids = reserved_ids | {
                    item["candidate_id"] for item in remaining[:max(0, limit - len(reserved_ids))]
                }
                selected_manifest = [item for item in manifest if item["candidate_id"] in page_ids]

        # Scoring may reuse one immutable source snapshot per physical file.
        # Recheck the bounded selected page against current bytes before it is
        # returned; deferred manifest rows remain explicitly unvalidated.
        current_hash_by_file: Dict[str, Optional[str]] = {}
        stale_ids = set()
        for item in selected_manifest:
            candidate_id = str(item.get("candidate_id") or "")
            relative = str(item.get("file") or "")
            expected_hash = str(item.get("source_sha256") or "")
            line_range = item.get("line_range")
            pointer = item.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            pointer_range = pointer.get("line_range")
            safe_relative = contained_relative_path(workspace_root, relative)
            current_hash = None
            if safe_relative and safe_relative == relative:
                if safe_relative not in current_hash_by_file:
                    try:
                        current_path = (workspace_root / safe_relative).resolve()
                        current_path.relative_to(workspace_root.resolve())
                        current_hash_by_file[safe_relative] = hashlib.sha256(
                            current_path.read_bytes()
                        ).hexdigest()
                    except (OSError, RuntimeError, ValueError):
                        current_hash_by_file[safe_relative] = None
                current_hash = current_hash_by_file[safe_relative]
            if (
                not candidate_id
                or not expected_hash
                or current_hash != expected_hash
                or not isinstance(line_range, dict)
                or pointer_range != line_range
            ):
                stale_ids.add(candidate_id)
                item["materialization_state"] = "stale_or_rejected"
                item["integrity"] = "fail"
                item["source_currentness"] = "stale_source_changed_during_consultation"
                item["current_source_sha256_at_materialization"] = current_hash
                item["recommendation"] = False
        selected_ids = {item["candidate_id"] for item in selected_manifest}
        selected_rows = [
            dict(item) for item in candidates
            if str(item.get("candidate_id") or item.get("node_id") or "")
            in selected_ids - stale_ids
        ]
        by_id = {item["candidate_id"]: item for item in selected_manifest}
        for row in selected_rows:
            node_id = str(row.get("candidate_id") or row.get("node_id") or "")
            operation = by_id[node_id].get("current_source_operation_evidence")
            if operation:
                row["current_source_operation_evidence"] = operation
        selected_rows.sort(key=lambda item: next((i for i, row in enumerate(selected_manifest) if row["candidate_id"] == str(item.get("candidate_id") or item.get("node_id") or "")), 10**9))
        counts = {
            "total": len(manifest), "eligible": len(manifest) - len(stale_ids),
            "lightweight_scored": len(manifest), "materialized": len(selected_rows),
            "deferred_unvalidated": max(
                0, len(manifest) - len(stale_ids) - len(selected_rows)
            ),
            "rejected_from_materialization": len(stale_ids),
            "materialization_offset": max(0, offset),
            "materialization_limit": limit,
            "full_validation": "materialized_candidates_only",
        }
        return selected_rows, manifest, counts

    @staticmethod
    def _nested_source_card(
        query: str,
        source_root: Path,
        source_role: str,
        candidates: list[Dict[str, Any]],
        scan_summary: Dict[str, Any],
        parent_history: Dict[str, Any],
        child_index_state: str = "missing",
    ) -> str:
        concise_query = " ".join(str(query or "").split())
        if len(concise_query) > 100:
            concise_query = concise_query[:97].rstrip() + "..."
        ranked_candidates = sorted(
            candidates,
            key=lambda candidate: (
                -(
                    len(
                        candidate.get("matched_functional_actions")
                        if isinstance(candidate.get("matched_functional_actions"), list)
                        else candidate.get("matched_function_terms") or []
                    ) * 4
                    + len(candidate.get("matched_functional_subjects") or []) * 2
                    + len(candidate.get("matched_context_dimensions") or []) * 2
                    + len(candidate.get("matched_query_terms") or [])
                ),
                -int(candidate.get("source_observed_call_count") or 0),
                0 if str(candidate.get("file") or "").replace("\\", "/").casefold().startswith(
                    ("backup", "beta 2/", "reports/", "swift port/", "ar backed up")
                ) else 1,
                str(candidate.get("file") or ""),
            ),
        )
        lines = [
            "PECS LOCALITY PROJECTION",
            f"Query: {concise_query or 'not supplied'}",
            f"Scope: {source_root.name} child; role={source_role or 'unspecified'}.",
        ]
        for index, candidate in enumerate(ranked_candidates[:3], 1):
            symbol = str(candidate.get("symbol_name") or "file-level symbol")
            file_path = str(candidate.get("file") or "unknown")
            line_range = candidate.get("line_range")
            line_range = line_range if isinstance(line_range, dict) else {}
            exact = ",".join(candidate.get("exact_symbol_matches") or [])
            matched = ",".join(candidate.get("matched_query_terms") or [])
            if exact:
                match_note = f"exact symbol: {exact}"
                if matched:
                    match_note += f"; contextual terms: {matched}"
            else:
                match_note = f"matched terms: {matched or 'none'}"
            pointer = candidate.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            source_hash = str(pointer.get("source_sha256") or "")
            evidence_score = candidate.get("evidence_score")
            evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
            score = evidence_score.get("value")
            score_label = (
                f"evidence={score}"
                if isinstance(score, int) and not isinstance(score, bool)
                else "evidence=not computed"
            )
            context_dimensions = evidence_score.get("matched_context_dimensions") or []
            context_label = (
                f"; fields={','.join(str(item) for item in context_dimensions[:3])}"
                if context_dimensions else ""
            )
            lines.append(
                f"{index}. {file_path} → {symbol} "
                f"lines {line_range.get('start', '?')}-{line_range.get('end', '?')} "
                f"({match_note}); {score_label}{context_label}"
            )
            lines.append(
                "   Evidence: child source/AST; "
                f"sha256:{source_hash[:12] or 'unknown'}; "
                "topology=unknown; runtime=unknown."
            )
        if not candidates:
            lines.append(
                "No current child-source symbol matched an explicit identifier "
                "or query terms; no locality recommendation."
            )
        history_state = str(parent_history.get("source_state") or "unknown")
        citations = int(parent_history.get("returned_citation_count") or 0)
        lines.append(
            f"Parent history: {history_state}; {citations} query-matched citations; "
            "kept separate from child-code identity."
        )
        decision_history = parent_history.get("decision_history")
        decision_history = decision_history if isinstance(decision_history, dict) else {}
        reports = decision_history.get("reports")
        reports = reports if isinstance(reports, list) else []
        reports = [report for report in reports if isinstance(report, dict)]
        low_relevance_history_omitted = int(
            decision_history.get("low_relevance_unbound_omitted") or 0
        )
        low_relevance_omitted_ids = set()
        human_reports = []
        for report in reports:
            if _ordinary_history_report(report):
                human_reports.append(report)
            else:
                episode_id = str(report.get("episode_id") or "")
                if episode_id and episode_id not in low_relevance_omitted_ids:
                    low_relevance_history_omitted += 1
                    low_relevance_omitted_ids.add(episode_id)
        if human_reports:
            feedback = _reported_feedback_summary(human_reports[0])["label"]
            lines.append(
                f"Historical feedback: {feedback}; user-reported, not independently "
                "verified, and not linked to Beta 2 candidates."
            )
        else:
            lines.append(
                f"Parent history: {parent_history.get('source_state', 'unknown')}; "
                "candidate-linked reports remain available through history detail."
            )
        if low_relevance_history_omitted:
            lines.append(
                f"History reads omitted for low relevance={low_relevance_history_omitted}; "
                "original messages remain available through pecs_history_audit."
            )


        lines.append(
            f"Uncertainty: child PECS index {child_index_state}; no parent topology used; "
            f"source scan score={scan_summary.get('score', 'not_computed')}."
        )
        lines.append(
            "Inspection: candidate source pointers and parent history citations "
            "are available through selective PECS retrieval."
        )
        return "\n".join(lines)

    def _workspace_evidence_scope(
        self, query: str, source_root: Path, relation: str,
        history_context_out: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        child_health = PECSServiceFacade(str(source_root)).health()
        decision_history = self._parent_history_decision_reports(
            query, history_context_out=history_context_out,
        )
        parent_history = self.history_audit(
            query=query, limit=25, offset=0, full_text=False
        )
        if isinstance(history_context_out, dict):
            history_context_out["history_lookup"] = parent_history
        events = parent_history.get("events")
        events = events if isinstance(events, list) else []
        citations = []
        for event in events:
            if not isinstance(event, dict):
                continue
            citation = {
                "thread_id": event.get("thread_id"),
                "turn_id": event.get("turn_id"),
                "message_id": event.get("message_id"),
                "text_sha256": event.get("text_sha256") or event.get("sha256"),
            }
            if all(citation.values()):
                citations.append(citation)
            if len(citations) == 3:
                break
        matched = parent_history.get("matched_message_count", len(events))
        source_role, role_basis, role_pointer = self._nested_source_role(
            source_root, query,
        )
        return {
            "service_workspace": str(self.workspace_root),
            "source_workspace": str(source_root),
            "relationship": relation,
            "source_role": source_role,
            "source_role_basis": role_basis,
            "source_role_pointer": role_pointer,
            "cross_workspace_code_link": "not_established",
            "child_code": {
                "workspace": str(source_root),
                "index": self._source_index_summary(child_health),
            },
            "parent_history": {
                "workspace": str(self.workspace_root),
                "evidence_class": parent_history.get(
                    "evidence_class", "historical_conversation"
                ),
                "source_state": parent_history.get("source_state", "unknown"),
                "indexed_thread_count": parent_history.get("indexed_thread_count", 0),
                "indexed_message_count": parent_history.get("indexed_message_count", 0),
                "matched_message_count": matched,
                "returned_citation_count": len(citations),
                "omitted_message_count": max(0, int(matched or 0) - len(citations)),
                "thread_coverage_summary": decision_history.get(
                    "thread_coverage_summary", {}
                ),
                "association": "query-matched conversation only; no child-code link",
                "currentness": "history_snapshot",
                "citations": citations,
                "decision_history": decision_history,
            },
        }

    def _parent_history_decision_reports(
        self, query: str, max_reports: int = 3,
        history_context_out: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return bounded parent-history feedback episodes, never child-code links."""
        from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
        from integrations.conversation_episodes import build_conversation_episodes, citation_key, cited_user_matches
        from pecs_query.behavior_grounding import query_behavior

        history_adapter = PECSProQueryAdapter(self.workspace_root, no_write=True)
        history_index = history_adapter.conversation_history_index
        indexed_threads = history_index.get("threads", {})
        indexed_threads = indexed_threads if isinstance(indexed_threads, dict) else {}
        complete_thread_count = sum(
            1 for thread in indexed_threads.values()
            if isinstance(thread, dict) and thread.get("complete") is True
        )
        thread_coverage_summary = {
            "indexed_threads": len(indexed_threads),
            "complete_threads": complete_thread_count,
            "partial_threads": max(0, len(indexed_threads) - complete_thread_count),
        }
        requirements, _excluded = query_behavior(query)
        user_matches = cited_user_matches(history_index, query)
        episode_result = build_conversation_episodes(
            history_index,
            query=query,
            limit=None,
        )
        if isinstance(history_context_out, dict):
            history_context_out.update({
                "workspace_root": str(self.workspace_root.resolve()),
                "query": query,
                "history_adapter": history_adapter,
                "episode_evidence": episode_result,
                "artifact_read_status": {
                    path: dict(history_adapter.artifact_read_status.get(path, {}))
                    for path in (
                        ".pecs/continuity/conversation_history_index.json",
                        ".pecs/ai_chat_history.json",
                    )
                },
            })
        episodes = episode_result.get("episodes")
        episodes = episodes if isinstance(episodes, list) else []
        allowed = {
            "regression_report", "failure_report", "rejection", "acceptance_report",
            "architectural_constraint", "correction_or_direction",
        }
        reports = []
        low_relevance_unbound_omitted = 0
        for episode in episodes:
            if not isinstance(episode, dict):
                continue
            assessment = episode.get("causality_assessment")
            assessment = assessment if isinstance(assessment, dict) else {}
            outcome = str(assessment.get("reported_outcome") or "")
            signals = episode.get("reaction_signals")
            signals = [
                signal for signal in signals
                if isinstance(signal, dict) and signal.get("type") in allowed
            ] if isinstance(signals, list) else []
            if outcome not in allowed or not signals:
                continue
            pairing = episode.get("pairing")
            pairing = pairing if isinstance(pairing, dict) else {}
            source_pointers = []
            for event in episode.get("events", []):
                if not isinstance(event, dict):
                    continue
                pointer = event.get("source_pointer")
                if not isinstance(pointer, dict):
                    continue
                compact_pointer = {
                    key: pointer[key]
                    for key in (
                        "thread_id", "turn_id", "message_id", "event_id",
                        "text_sha256",
                    )
                    if pointer.get(key)
                }
                pointer_thread = indexed_threads.get(
                    str(compact_pointer.get("thread_id") or "")
                )
                if isinstance(pointer_thread, dict):
                    compact_pointer["thread_coverage"] = (
                        "complete" if pointer_thread.get("complete") is True else "partial"
                    )
                if compact_pointer:
                    compact_pointer["role"] = event.get("role")
                    source_pointers.append(compact_pointer)
            user_pointer = next((p for p in source_pointers if p.get("role") == "user"), {})
            match = user_matches.get(citation_key(user_pointer))
            if match is None or (requirements and match[0][0] == 0):
                continue
            source_rank, source_match = match
            binding = episode.get("candidate_binding")
            binding = binding if isinstance(binding, dict) else {}
            query_similarity = pairing.get("query_similarity")
            query_similarity = (
                float(query_similarity)
                if isinstance(query_similarity, (int, float))
                and not isinstance(query_similarity, bool)
                else 0.0
            )
            binding_state = str(binding.get("state") or "unbound")
            if (
                binding_state not in {
                    "exact", "exact_object_ids_present", "exact_and_inferred",
                }
                and query_similarity < MIN_UNBOUND_HISTORY_QUERY_SIMILARITY
            ):
                low_relevance_unbound_omitted += 1
                continue
            reports.append({
                "episode_id": episode.get("episode_id"),
                "reported_outcome": outcome,
                "query_similarity": query_similarity,
                "pairing_basis": pairing.get("basis"),
                "claim_status": assessment.get(
                    "claim_status", "source_reported_not_independently_verified"
                ),
                "implementation_causality": assessment.get(
                    "implementation_causality", "not_established"
                ),
                "independent_verification": assessment.get(
                    "independent_verification", "not_established"
                ),
                "candidate_binding": binding.get("state", "unbound"),
                "reaction_signals": signals[:2],
                "source_pointers": [user_pointer, *[p for p in source_pointers if p != user_pointer][:3]],
                "source_match": source_match,
                "_source_rank": source_rank,
            })

        def relevance(item):
            return (
                *item["_source_rank"], float(item.get("query_similarity") or 0.0),
                str(item.get("episode_id") or ""),
            )

        reports.sort(key=relevance, reverse=True)
        # The episode builder can emit both an exact user/consumer pair and a
        # nearby contextual pair for the same user message. Keep the strongest
        # episode for each cited user message in this bounded projection.
        unique_reports = {}
        for report in reports:
            user_pointer = next((
                pointer for pointer in report["source_pointers"]
                if pointer.get("role") == "user"
            ), {})
            key = str(user_pointer.get("message_id") or report.get("episode_id"))
            prior = unique_reports.get(key)
            if prior is None:
                unique_reports[key] = report
        selected = list(unique_reports.values())[:max(0, max_reports)]
        for report in selected:
            report.pop("_source_rank")
        episode_by_id = {
            str(episode.get("episode_id")): episode
            for episode in episodes
            if isinstance(episode, dict) and episode.get("episode_id")
        }
        for report in selected:
            episode_detail = episode_by_id.get(str(report.get("episode_id") or ""))
            if episode_detail is not None:
                report["episode_detail"] = episode_detail
        return {
            "state": "available" if selected else "no_matching_reported_outcomes",
            "episode_count": len(episodes),
            "qualifying_report_count": len(unique_reports),
            "returned_report_count": len(selected),
            "low_relevance_unbound_omitted": low_relevance_unbound_omitted,
            "selection": "cited_user_message_then_episode_similarity",
            "thread_coverage_summary": thread_coverage_summary,
            "reports": selected,
            "causality": "not_established",
            "child_candidate_link": "not_established",
        }

    def _nested_source_role(
        self, source_root: Path, query: str,
    ) -> tuple[str, str, Optional[Dict[str, Any]]]:
        """Use cited user history for role claims; consumer query is not user evidence."""
        # A generic testing or branch mention elsewhere in the same message
        # does not establish the child's role. Require the child's name to be
        # part of an explicit role phrase such as "Beta 2 is the test branch"
        # or "the temporary branch named Beta 2".
        child_phrase = re.escape(source_root.name.strip())
        child_phrase = child_phrase.replace(r"\ ", r"\s+")
        child_phrase = rf"(?<![a-z0-9]){child_phrase}(?![a-z0-9])"
        role_noun = (
            r"(?:(?:temporary|temp|test|testing)\s+){0,2}"
            r"(?:branch|branching|sub[ -]?workspace|workspace|worktree|copy|environment)"
        )
        child_as_role = re.compile(
            child_phrase
            + r"\s+(?:(?:is|was|will be|serves as|used as|acts as)\s+)?"
            + r"(?:(?:the|a|an)\s+)?"
            + role_noun
            + r"\b",
            re.IGNORECASE,
        )
        role_as_child = re.compile(
            role_noun + r"\s+(?:(?:named|called|for)\s+)?" + child_phrase,
            re.IGNORECASE,
        )

        def explicitly_names_child_role(text: str) -> bool:
            return bool(child_as_role.search(text) or role_as_child.search(text))

        role_history = self.history_audit(
            query=source_root.name, limit=25, offset=0, full_text=True
        )
        events = role_history.get("events")
        for event in events if isinstance(events, list) else []:
            if not isinstance(event, dict) or event.get("role") != "user":
                continue
            text = str(event.get("text") or "")
            if not explicitly_names_child_role(text):
                continue
            pointer = {
                "thread_id": event.get("thread_id"),
                "turn_id": event.get("turn_id"),
                "message_id": event.get("message_id"),
                "text_sha256": event.get("text_sha256") or event.get("sha256"),
            }
            # History-derived roles are usable only when the source event can
            # be retrieved and verified. Do not project an uncited inference.
            if not all(pointer.values()):
                continue
            return "branch_or_test_child", "explicit_parent_history_user_message", pointer
        if re.fullmatch(
            r"(?i)(?:beta(?:[\s._-]+[a-z0-9_-]+)?|test(?:[\s._-]+[a-z0-9_-]+)?|staging|preview|sandbox)",
            source_root.name.strip(),
        ):
            # A folder name remains a tentative label only when stronger
            # user-history evidence for this child is not available.
            return "possible_beta_or_test_child", "workspace_path_label_only", None
        return "unspecified", "no_explicit_user_role_evidence", None

    # ------------------------------------------------------------------
    # Helpers (delegating to existing loading utilities)
    # ------------------------------------------------------------------

    def _load_json(self, path: Path, default: Any = None) -> Any:
        if default is None:
            default = {}
        try:
            relative = Path(path).absolute().relative_to(self.workspace_root).as_posix()
        except ValueError:
            return default
        try:
            raw, metadata = read_workspace_artifact(
                self.workspace_root, relative,
                max_bytes=managed_artifact_max_bytes(relative),
            )
        except ManagedArtifactReadError as exc:
            state = "missing" if exc.reason == "artifact_missing" else "unavailable"
            self._artifact_read_status[relative.removeprefix(".pecs/")] = {
                "state": state, "reason": exc.reason,
            }
            return default
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._artifact_read_status[relative.removeprefix(".pecs/")] = {
                "state": "invalid", "reason": "malformed_json",
            }
            return default
        self._artifact_read_status[relative.removeprefix(".pecs/")] = {
            "state": "loaded", "mtime_ns": metadata.st_mtime_ns,
            "size_bytes": len(raw),
        }
        return value

    @classmethod
    def _resolve_adapter(cls) -> Any:
        """Import and return a PECSLiteRuntimeAdapter instance."""
        try:
            from integrations.pecs_lite_runtime_adapter import (
                PECSLiteRuntimeAdapter,
            )
        except ImportError:
            try:
                from pecs_pro.integrations.pecs_lite_runtime_adapter import (
                    PECSLiteRuntimeAdapter,
                )
            except ImportError:
                raise RuntimeError("PECS-LITE runtime adapter not available")
        return PECSLiteRuntimeAdapter

    # ------------------------------------------------------------------
    # Tool 1 — pecs_consult
    # ------------------------------------------------------------------

    def consult(
        self,
        query: str,
        profile: str = "medium",
        no_write: bool = False,
        source_workspace_root: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return the current PECS consult response.

        Delegates to PECSLiteRuntimeAdapter.build_projection_safe() — the same
        code path as ``pecs consult`` on the CLI. ``no_write=True`` runs the
        consultation under STRICT_NO_WRITE (no forensic record, telemetry or
        temporary file is persisted).
        """
        return self._consult(
            query, profile, no_write=no_write,
            source_workspace_root=source_workspace_root,
        )

    def _consult(
        self,
        query: str,
        profile: str,
        acceptance_threshold=None,
        no_write: bool = False,
        source_workspace_root: Optional[str] = None,
        candidate_id: str = "",
        candidate_offset: Optional[int] = None,
        candidate_limit: int = 3,
    ) -> Dict[str, Any]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a nonblank string")
        if profile not in {"small", "medium", "large"}:
            raise ValueError("profile must be small, medium or large")
        source_root, source_relation = self._resolve_source_workspace_root(
            source_workspace_root
        )
        workspace_scope = None
        parent_history_context: Dict[str, Any] = {}
        child_index_state = None
        nested_child_source_fallback = False
        if source_relation == "nested_child":
            workspace_scope = self._workspace_evidence_scope(
                query, source_root, source_relation,
                history_context_out=parent_history_context,
            )
            child_index = workspace_scope.get("child_code", {}).get("index", {})
            child_index_state = child_index.get("state") if isinstance(child_index, dict) else None
            nested_child_source_fallback = child_index_state in {"missing", "invalid"}
        options = {}
        if acceptance_threshold is not None:
            if (isinstance(acceptance_threshold, bool)
                or not isinstance(acceptance_threshold, (int, float))
                or not math.isfinite(acceptance_threshold)
                or not 0 <= acceptance_threshold <= 1):
                raise ValueError("acceptance_threshold must be a finite number between 0 and 1")
            options["acceptance_threshold"] = acceptance_threshold
        if no_write:
            options["no_write"] = True
        if parent_history_context:
            options["parent_history_context"] = parent_history_context
        if source_relation == "nested_child":
            child_code = (workspace_scope or {}).get("child_code", {})
            child_index = child_code.get("index", {}) if isinstance(child_code, dict) else {}
            # A ready child index is the child's own evidence source, not the
            # parent's graph. Allow its existing bounded manifest to materialize
            # candidates so current child symbols and their exact child routes
            # can reach the compact card. A missing or invalid index takes
            # the explicit source-scan fallback below and remains unvalidated.
            options["materialize_source_candidates"] = (
                isinstance(child_index, dict) and child_index.get("state") == "ready"
            )
            options["source_manifest_limit"] = 12
            if options["materialize_source_candidates"]:
                # A stale child graph is a search hint only. Refresh static
                # routes for a bounded action+subject source subset from the
                # child's current bytes before manifest ordering; never use the
                # parent's graph or persist the derived evidence.
                options["current_source_graph_preflight"] = (
                    self._nested_static_graph_evidence
                )
        if candidate_id:
            options["candidate_id"] = candidate_id
        if candidate_offset is not None:
            options["candidate_offset"] = candidate_offset
            options["candidate_limit"] = candidate_limit
        if nested_child_source_fallback:
            # The source-only fallback below owns discovery and exact child graph
            # construction without a ready child index. Avoid using invalid
            # stored child evidence or borrowing the parent graph.
            from integrations.pecs_forensic_logger import append_consultation_record
            from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
            from pecs_pro.persistence_guard import strict_no_write

            request_id = uuid.uuid4().hex
            forensic_record = {
                "request_id": request_id,
                "workspace_root": str(source_root.resolve()),
                "consumer": "mcp",
                "query": query,
                "query_terms": [],
                "candidate_discovery": {
                    "method": "nested_source_discovery",
                    "child_index": child_index_state,
                },
                "final_projection": {
                    "status": "partial",
                    "surrender_reason": f"child index {child_index_state}; current-source fallback",
                },
            }
            if no_write:
                with strict_no_write():
                    forensic_status = append_consultation_record(
                        self.workspace_root, forensic_record
                    )
            else:
                forensic_status = append_consultation_record(
                    self.workspace_root, forensic_record
                )
            projection = {
                "schema": "pecs_lite.runtime_projection.locality_authority.v3",
                "adapter": "pecs_lite",
                "query": query,
                "query_source": "mcp",
                "request_id": request_id,
                "workspace_root": str(source_root),
                "model_size": profile,
                "profile_class": profile,
                "status": "partial",
                "runtime_targets": [],
                "source_candidates": [],
                "advisory_localities": [],
                "forensic_diagnostic": PECSLiteRuntimeAdapter._forensic_diagnostic(
                    forensic_status
                ),
                "pecs_lite_telemetry": {
                    "runtime_invoked": False,
                    "runtime_available": True,
                    "projection_generated": True,
                    "projection_delivered": True,
                    "fallback_triggered": True,
                    "fallback_reason": f"nested_child_index_{child_index_state}",
                    "selected_projection_profile": profile,
                },
            }
        else:
            projection = self._resolve_adapter().build_projection_safe(
                workspace_root=str(source_root), query=query,
                model_name="", model_source="", context_window=32768,
                model_size=profile, provider="", profile_class=profile,
                local_vs_frontier="unknown", reasoning_capability_class="unknown",
                query_source="mcp", **options,
            )
        canonical_query = projection.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        if not canonical_query.get("issue"):
            canonical_query["issue"] = query
        projection["canonical_query"] = canonical_query
        self._attach_selected_current_source_routes(projection, source_root)
        if source_relation == "nested_child":
            workspace_scope = workspace_scope or self._workspace_evidence_scope(
                query, source_root, source_relation
            )
            projection["workspace_evidence_scope"] = workspace_scope
            if not nested_child_source_fallback:
                exact_child_graph = self._attach_indexed_child_exact_graph_evidence(
                    projection, source_root, query,
                )
                if exact_child_graph:
                    projection["indexed_child_exact_candidate"] = exact_child_graph
                    child_code = workspace_scope.get("child_code")
                    if isinstance(child_code, dict):
                        child_code["exact_source_candidate_graph"] = exact_child_graph
            if nested_child_source_fallback:
                scan_summary, all_candidates = self._nested_source_discovery(
                    source_root, query, max_candidates=12
                )
                source_paths = scan_summary.pop("_scoped_source_paths", ())
                scan_summary.pop("_source_symbol_index", None)
                graph_summary, graph_by_candidate = self._nested_static_graph_evidence(
                    source_root, all_candidates, source_paths=source_paths, trace_query=query,
                )
                self._attach_nested_static_graph_evidence(
                    source_root, all_candidates, graph_by_candidate,
                )
                all_candidates, score_summary = self._score_and_page_nested_source_candidates(
                    query, all_candidates, max(1, len(all_candidates)),
                    workspace_root=str(source_root),
                )
                scan_summary["candidate_score_summary"] = score_summary
                scan_summary["child_index_state"] = child_index_state
                if child_index_state == "invalid":
                    scan_summary["static_topology"] = "unknown_child_index_invalid"
                    for candidate in all_candidates:
                        if candidate.get("topology_state") == "unknown_child_index_missing":
                            candidate["topology_state"] = "unknown_child_index_invalid"
                            topology = candidate["candidate_bound_evidence"]["evidence_coverage"]["static_topology"]
                            topology["reason"] = "the nested child workspace index is invalid"
                candidates, manifest, manifest_counts = self._nested_source_manifest_boundary(
                    query, all_candidates, workspace_root=source_root,
                    offset=0, limit=12, graph_by_candidate=graph_by_candidate,
                )
                scan_summary.update(manifest_counts)
                scan_summary["child_static_graph"] = graph_summary
                scan_summary.update({
                    "matched_candidate_count": manifest_counts["eligible"],
                    "returned_candidate_count": manifest_counts["materialized"],
                    "omitted_candidate_count": manifest_counts["deferred_unvalidated"],
                    "candidate_limit": manifest_counts["materialization_limit"],
                    "truncated": bool(
                        scan_summary.get("source_scan_truncated")
                        or manifest_counts["deferred_unvalidated"]
                    ),
                    "order_basis": "lightweight current-source evidence before bounded full validation",
                })
                workspace_scope["child_code"]["source_scan"] = scan_summary
                projection["nested_source_candidates"] = candidates
                projection["source_candidate_manifest"] = manifest
                projection["source_candidate_manifest_summary"] = manifest_counts
                projection["advisory_localities"] = candidates[:3]
                projection["status"] = "partial"
                projection["validation_state"] = "source_scan_fallback_not_validated"
                projection["validated_confidence"] = None
                projection["locality_assessment"] = {
                    "state": "insufficient_locality",
                    "best_relevance_score": None,
                    "threshold": None,
                    "confidence_semantics": "source_scan_fallback_has_no_structural_score",
                    "reason": (
                        f"Current child source was scanned; the child PECS index is {child_index_state}. "
                        "Indexed topology and runtime evidence remain unknown."
                    ),
                }
                projection["human_readable_projection"] = self._nested_source_card(
                    query,
                    source_root,
                    workspace_scope.get("source_role", "unspecified"),
                    candidates,
                    scan_summary,
                    workspace_scope.get("parent_history", {}),
                    child_index_state=child_index_state,
                )
        # The projection is freshly constructed for this call and is not shared,
        # so it is serialized once (no defensive deep copy of the full response).
        projection_id = uuid.uuid4().hex
        projection["projection_id"] = projection_id
        encoded = json.dumps(projection, ensure_ascii=True, allow_nan=False)
        size = len(encoded.encode("utf-8"))
        if not self._retain_projection(projection_id, encoded):
            projection["projection_cache_status"] = "not_cached_response_exceeds_retention_bounds"
            return projection
        runtime_targets = projection.get("runtime_targets")
        runtime_targets = runtime_targets if isinstance(runtime_targets, list) else []
        source_candidates = projection.get("source_candidates")
        source_candidates = source_candidates if isinstance(source_candidates, list) else []
        self._projection_runtime_log_quality[projection_id] = (
            _runtime_log_quality_from_targets([*runtime_targets, *source_candidates])
        )

        ordinary = json.loads(encoded)
        from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

        detail_ref = {
            "source": "pecs_projection",
            "projection_id": projection_id,
        }
        validation = ordinary.get("pecs_context_validation")
        if isinstance(validation, dict):
            ordinary["pecs_context_validation"] = (
                PECSLiteRuntimeAdapter._compact_consumer_validation(
                    validation,
                    {**detail_ref, "field": "pecs_context_validation"},
                )
            )
        query_pipeline = ordinary.get("query_pipeline")
        if isinstance(query_pipeline, dict):
            ordinary["query_pipeline"] = (
                PECSLiteRuntimeAdapter._compact_query_pipeline(
                    query_pipeline,
                    {**detail_ref, "field": "query_pipeline"},
                )
            )
        return ordinary

    @staticmethod
    def _compact_ordinary_response(
        ordinary: Dict[str, Any], projection_id: str
    ) -> Dict[str, Any]:
        """Return a compact ordinary consumer-facing consult response.

        Preserves essential locality/status semantics and provides explicit
        selective-retrieval handles for full machine-readable diagnostics and
        candidate/episode/source evidence. Existing consumers needing full
        structured payloads can fetch ``pecs_projection(projection_id)`` or
        targeted selectors (compatible migration path, no silent field-meaning
        changes in retained fields).
        """
        detail_ref = {"source": "pecs_projection", "projection_id": projection_id}
        compact: Dict[str, Any] = {
            "response_view": "compact_ordinary",
            "schema": ordinary.get("schema"),
            "projection_id": projection_id,
            "status": ordinary.get("status"),
            "validation_state": ordinary.get("validation_state"),
            "validated_confidence": ordinary.get("validated_confidence"),
            "locality_assessment": ordinary.get("locality_assessment"),
            "suppressed_candidate_count": ordinary.get("suppressed_candidate_count"),
            "human_readable_projection": ordinary.get("human_readable_projection"),
            "human_readable_projection_truncated": ordinary.get(
                "human_readable_projection_truncated"
            ),
            "human_readable_projection_omitted_characters": ordinary.get(
                "human_readable_projection_omitted_characters"
            ),
            "projection_detail_handle": dict(detail_ref),
            "selective_retrieval": {
                "projection_id": projection_id,
                "full_diagnostics": {"source": "pecs_projection", "projection_id": projection_id},
                "candidate": {
                    "source": "pecs_projection",
                    "projection_id": projection_id,
                    "candidate_id": "<node_id>",
                },
                "episode": {
                    "source": "pecs_projection",
                    "projection_id": projection_id,
                    "episode_id": "<episode_id>",
                },
                "source_message": {
                    "source": "pecs_projection",
                    "projection_id": projection_id,
                    "source_thread_id": "<thread_id>",
                    "source_turn_id": "<turn_id>",
                    "source_message_id": "<message_id>",
                    "source_sha256": "<sha256>",
                },
            },
        }
        if "projection_cache_status" in ordinary:
            compact["projection_cache_status"] = ordinary.get("projection_cache_status")
        workspace_scope = ordinary.get("workspace_evidence_scope")
        if isinstance(workspace_scope, dict):
            compact_scope = dict(workspace_scope)
            parent_history = compact_scope.get("parent_history")
            if isinstance(parent_history, dict):
                parent_history = dict(parent_history)
                compact_scope["parent_history"] = parent_history
                decision_history = parent_history.get("decision_history")
                if isinstance(decision_history, dict):
                    decision_history = dict(decision_history)
                    parent_history["decision_history"] = decision_history
                    decision_history["reports"] = [
                        {key: value for key, value in report.items() if key != "episode_detail"}
                        if isinstance(report, dict) else report
                        for report in decision_history.get("reports", [])
                    ]
            compact["workspace_evidence_scope"] = compact_scope

        # Compact validation summary; full per-run diagnostics via handle.
        val = ordinary.get("pecs_context_validation")
        if isinstance(val, dict):
            compact["pecs_context_validation"] = {
                "status": val.get("status"),
                "validation_state": val.get("validation_state"),
                "recovery_count": val.get("recovery_count"),
                "max_recovery_runs": val.get("max_recovery_runs"),
                "confidence_progression": val.get("confidence_progression"),
                "integrity_failure_count": val.get("integrity_failure_count"),
                "integrity_failures_truncated": val.get("integrity_failures_truncated"),
                "integrity_failures_detail_ref": val.get("integrity_failures_detail_ref"),
                "evidence_validation": val.get("evidence_validation"),
                "quarantined_evidence_count": len(val.get("quarantined_evidence") or [])
                if isinstance(val.get("quarantined_evidence"), list) else None,
                "detail_ref": {**detail_ref, "field": "pecs_context_validation"},
            }

        # Compact query pipeline summary.
        qp = ordinary.get("query_pipeline")
        if isinstance(qp, dict):
            compact["query_pipeline"] = {
                k: qp.get(k) for k in (
                    "error", "query_terms_count", "query_terms_truncated",
                    "correlation_cluster_count", "selected_cluster_count",
                    "navigation_graph_node_count", "navigation_graph_edge_count",
                    "selected_edge_count", "selection_metadata_detail_ref",
                ) if k in qp
            }
            compact["query_pipeline"]["detail_ref"] = {
                **detail_ref, "field": "query_pipeline"
            }

        # Conversation/history summaries only (detail via selectors/handle).
        for key in (
            "conversation_episode_evidence", "conversation_event_chain",
            "conversation_history_evidence", "conversation_history_coverage",
        ):
            v = ordinary.get(key)
            if not isinstance(v, dict):
                continue
            summary = {"detail_ref": {**detail_ref, "field": key}}
            for k in (
                "schema", "source_state", "episode_candidate_count",
                "returned_episode_count", "full_episode_candidate_count",
                "episode_ids", "returned_edge_count", "full_edge_count",
                "indexed_thread_count", "indexed_message_count",
                "matched_thread_count", "matched_message_count",
                "causality_policy",
            ):
                if k in v:
                    summary[k] = v[k]
            compact[key] = summary

        # Essential telemetry/forensic handles.
        tel = ordinary.get("pecs_lite_telemetry")
        if isinstance(tel, dict):
            compact["pecs_lite_telemetry"] = {
                k: tel[k] for k in (
                    "runtime_invoked", "runtime_available", "projection_generated",
                    "projection_delivered", "fallback_triggered", "fallback_reason",
                    "selected_projection_profile", "profile_class",
                ) if k in tel
            }
        fd = ordinary.get("forensic_diagnostic")
        if isinstance(fd, dict):
            compact["forensic_diagnostic"] = {
                k: fd[k] for k in (
                    "schema", "persisted", "suppressed", "rejected", "reason",
                    "request_id", "path"
                ) if k in fd
            }
            compact["forensic_diagnostic"]["detail_ref"] = dict(detail_ref)

        # Compact targets: candidate/range, source states, material history findings,
        # uncertainty, and selective evidence handles. Full per-candidate
        # candidate_bound_evidence available via selective retrieval.
        for key in (
            "runtime_targets", "advisory_localities", "source_candidates",
            "nested_source_candidates",
        ):
            targets = ordinary.get(key)
            if not isinstance(targets, list):
                continue
            compacted_targets = []
            for target in targets:
                if not isinstance(target, dict):
                    continue
                node_id = str(target.get("node_id") or target.get("candidate_id") or "")
                if key == "source_candidates":
                    source_item = {
                        field: target[field]
                        for field in (
                            "file", "probable_class", "probable_method",
                            "symbol_name", "line_range", "node_id",
                            "candidate_id", "candidate_kind", "authority_type",
                            "integrity", "source_currentness", "runtime_status",
                            "source_sha256", "source_index_currentness",
                            "evidence_summary", "source_pointer",
                        )
                        if field in target
                    }
                    if "line_range" in source_item:
                        source_item["line_range"] = _candidate_line_range(target)
                    if node_id:
                        source_item["detail_ref"] = {
                            **detail_ref,
                            "kind": "candidate",
                            "collection": "source_candidates",
                            "candidate_id": node_id,
                        }
                    compacted_targets.append(source_item)
                    continue
                cbe = target.get("candidate_bound_evidence") if isinstance(
                    target.get("candidate_bound_evidence"), dict
                ) else {}
                coverage = cbe.get("evidence_coverage") if isinstance(
                    cbe.get("evidence_coverage"), dict
                ) else {}
                hist = cbe.get("historical_evidence") if isinstance(
                    cbe.get("historical_evidence"), dict
                ) else {}
                contradictions = cbe.get("contradictions") if isinstance(
                    cbe.get("contradictions"), dict
                ) else {}
                runtime_ev = cbe.get("runtime_evidence") if isinstance(
                    cbe.get("runtime_evidence"), dict
                ) else {}
                activation = cbe.get("runtime_activation_context") if isinstance(
                    cbe.get("runtime_activation_context"), dict
                ) else {}

                def _state(v: Any) -> str:
                    return v.get("state", "unknown") if isinstance(v, dict) else "unknown"

                material_history: Dict[str, Any] = {
                    "state": hist.get("state", "unknown"),
                    "total_record_count": hist.get("total_record_count", 0),
                    "episode_count": hist.get("episode_count", 0),
                }
                if isinstance(hist.get("reason"), str) and hist.get("reason"):
                    material_history["reason"] = hist.get("reason")
                records = []
                for rec in (hist.get("records") or [])[:2]:
                    if not isinstance(rec, dict):
                        continue
                    records.append({
                        k: rec.get(k) for k in (
                            "source_reported_outcome", "independent_verification",
                            "code_revision_state", "source_pointer",
                        ) if rec.get(k) not in (None, "", [])
                    })
                if records:
                    material_history["records"] = records
                eps = []
                for ep in (hist.get("episodes") or [])[:2]:
                    if not isinstance(ep, dict):
                        continue
                    eps.append({
                        k: ep.get(k) for k in (
                            "episode_id", "causality_assessment",
                            "source_pointers",
                        ) if ep.get(k) not in (None, "", [])
                    })
                if eps:
                    material_history["episodes"] = eps
                inferred_eps = []
                for association in (hist.get("inferred_episode_associations") or [])[:2]:
                    if not isinstance(association, dict):
                        continue
                    inferred_eps.append({
                        key: association.get(key)
                        for key in (
                            "episode_id", "association_type", "association_state",
                            "matched_candidate_anchors", "matched_query_anchors",
                            "source_pointers", "episode_context_ref", "uncertainty",
                            "outcome_scope", "attempt_episode_id", "attempt_episode_ref",
                            "edit_event_id", "edit_path", "edit_symbol", "edit_line_range",
                            "edit_source_pointer", "edit_drill_down", "subject_transition",
                            "subject_similarity_to_prior_user_turn", "query_similarity",
                            "implementation_causality",
                        )
                        if key in association
                    })
                if inferred_eps:
                    material_history["inferred_episode_associations"] = inferred_eps

                item: Dict[str, Any] = {
                    k: target.get(k) for k in (
                        "file", "probable_file", "probable_class", "probable_method",
                        "resolved_symbol", "line_range", "node_id", "authority_type",
                        "relevance_score", "confidence", "integrity", "evidence_basis",
                        "optional_authority", "validation_checks",
                    ) if k in target
                }
                item["source_states"] = {
                    "physical_identity": _state(coverage.get("physical_identity")),
                    "static_topology": _state(coverage.get("static_topology")),
                    "history": material_history.get("state", "unknown"),
                    "runtime_observation": _state(coverage.get("runtime_observation") or runtime_ev),
                }
                item["currentness"] = "unknown"
                src_obj = (cbe.get("source_provenance") or {}).get("source_objects", {}) if isinstance(cbe.get("source_provenance"), dict) else {}
                if isinstance(src_obj, dict) and node_id and isinstance(src_obj.get(node_id), dict):
                    item["currentness"] = src_obj[node_id].get("source_currentness", "unknown")
                item["material_history_findings"] = material_history
                item["uncertainty"] = {
                    "runtime": runtime_ev.get("reason") or _state(runtime_ev),
                    "history": hist.get("reason") or material_history.get("state"),
                    "contradictions": contradictions.get("state", "none_observed"),
                }
                if contradictions.get("observed"):
                    item["contradictions"] = {
                        "state": contradictions.get("state"),
                        "observed": contradictions.get("observed"),
                    }
                if isinstance(target.get("_advisory_only"), bool):
                    item["_advisory_only"] = target["_advisory_only"]
                if node_id:
                    item["detail_ref"] = {
                        **detail_ref, "kind": "candidate", "candidate_id": node_id
                    }
                compacted_targets.append(item)
            compact[key] = compacted_targets

        return compact

    @staticmethod
    def compact_ordinary_response_v2(
        ordinary: Dict[str, Any], projection_id: str
    ) -> Dict[str, Any]:
        """Build the bounded MCP view; full evidence stays in projection handles."""
        detail_ref = {"source": "pecs_projection", "projection_id": projection_id}
        assessment = ordinary.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        locality_state = assessment.get("state", "unknown")
        canonical_query = ordinary.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        query_text = str(canonical_query.get("issue") or "")
        query_groups = []
        if query_text:
            from pecs_query.evidence_contract import query_term_groups
            from pecs_query.query_parser import QueryParser
            query_groups = query_term_groups(
                QueryParser.parse(query_text).terms, atomic_acronym_compounds=True
            )

        def grouped_query_terms(values: Any) -> list[str]:
            raw = {
                str(value).casefold()
                for value in values if isinstance(value, str) and value
            } if isinstance(values, list) else set()
            if query_groups:
                return sorted(
                    label for label, aliases in query_groups
                    if aliases.intersection(raw)
                )
            return sorted(raw)

        ranked_candidates = _ranked_locality_candidates(ordinary)
        candidates = [(target, node_id) for target, node_id, _collection in ranked_candidates]

        def compact_candidate(
            target: Dict[str, Any], node_id: str, candidate_offset: int
        ) -> Dict[str, Any]:
            if target.get("candidate_kind") == "nested_source_discovery":
                source_score = target.get("evidence_score")
                source_score = source_score if isinstance(source_score, dict) else {}
                source_matches = grouped_query_terms(
                    target.get("matched_query_terms")
                    or source_score.get("matched_terms")
                    or []
                )
                return {
                    "candidate_id": node_id or None,
                    "file": target.get("file"),
                    **({"candidate_roles": _candidate_path_roles(target.get("probable_file") or target.get("file"))}
                       if _candidate_path_roles(target.get("probable_file") or target.get("file")) else {}),
                    "probable_class": target.get("probable_class") or None,
                    "probable_method": target.get("probable_method") or None,
                    "symbol_name": target.get("symbol_name"),
                    "line_range": _candidate_line_range(target),
                    "candidate_offset": candidate_offset,
                    "candidate_kind": "nested_source_discovery",
                    "advisory_only": True,
                    "match_basis": target.get("match_basis"),
                    "exact_symbol_matches": list(
                        target.get("exact_symbol_matches") or []
                    ),
                    "matched_query_terms": target.get("matched_query_terms", []),
                    "matched_term_count": target.get("matched_term_count", 0),
                    **({
                        "candidate_term_coverage": {
                            "matched": source_matches,
                            "unmatched": [
                                label for label, _aliases in query_groups
                                if label not in source_matches
                            ],
                            "basis": "current_source_ast",
                        }
                    } if query_groups else {}),
                    "matched_context_dimensions": target.get("matched_context_dimensions", []),
                    "evidence_score": {
                        "value": (target.get("evidence_score") or {}).get("value")
                        if isinstance(target.get("evidence_score"), dict) else None,
                        "query_match_points": (target.get("evidence_score") or {}).get("query_match_points")
                        if isinstance(target.get("evidence_score"), dict) else None,
                        "context_match_points": (target.get("evidence_score") or {}).get("context_match_points")
                        if isinstance(target.get("evidence_score"), dict) else None,
                        "matched_context_dimensions": (target.get("evidence_score") or {}).get("matched_context_dimensions", [])
                        if isinstance(target.get("evidence_score"), dict) else [],
                        "supporting_sources": (target.get("evidence_score") or {}).get("supporting_sources", [])
                        if isinstance(target.get("evidence_score"), dict) else [],
                        "semantics": (target.get("evidence_score") or {}).get("semantics")
                        if isinstance(target.get("evidence_score"), dict) else None,
                    },
                    "source_currentness": "observed_current_at_consultation",
                    "evidence_state": {
                        "physical_identity": "current_child_source_scan",
                        "static_topology": target.get("topology_state", "unknown"),
                        "runtime_observation": "unknown",
                        "history": "parent_history_not_candidate_linked",
                    },
                    "source_pointer": target.get("source_pointer"),
                    "uncertainty": {
                        "topology": "child indexed topology unavailable",
                        "runtime": "unknown",
                        "history": "parent history is separate; exact child candidate link not established",
                        "functional_outcome": "not_established",
                    },
                    "detail_ref": {
                        **detail_ref,
                        "kind": "candidate",
                        "collection": "nested_source_candidates",
                        "candidate_id": node_id,
                    },
                }
            if target.get("candidate_kind") == "current_source":
                source_score = target.get("evidence_score")
                source_score = source_score if isinstance(source_score, dict) else {}
                current_source_matches = grouped_query_terms(
                    target.get("matched_query_terms")
                    or target.get("exact_symbol_matches")
                    or source_score.get("matched_terms")
                    or []
                )
                return {
                    "candidate_id": node_id or None,
                    "file": target.get("file"),
                    **({"candidate_roles": _candidate_path_roles(target.get("probable_file") or target.get("file"))}
                       if _candidate_path_roles(target.get("probable_file") or target.get("file")) else {}),
                    "probable_class": target.get("probable_class") or None,
                    "probable_method": target.get("probable_method") or None,
                    "symbol_name": target.get("symbol_name"),
                    "line_range": _candidate_line_range(target),
                    "candidate_offset": candidate_offset,
                    "candidate_kind": "current_source",
                    "evidence_rank": target.get("evidence_rank"),
                    "matched_query_terms": list(target.get("matched_query_terms") or []),
                    "matched_context_dimensions": list(
                        target.get("matched_context_dimensions") or []
                    ),
                    **({
                        "candidate_term_coverage": {
                            "matched": current_source_matches,
                            "unmatched": [
                                label for label, _aliases in query_groups
                                if label not in current_source_matches
                            ],
                            "basis": "current_source_ast",
                        }
                    } if query_groups else {}),
                    "evidence_score": {
                        "value": (target.get("evidence_score") or {}).get("value")
                        if isinstance(target.get("evidence_score"), dict) else None,
                        "matched_terms": list(
                            (target.get("evidence_score") or {}).get("matched_terms") or []
                        ) if isinstance(target.get("evidence_score"), dict) else [],
                        "query_match_points": (target.get("evidence_score") or {}).get("query_match_points")
                        if isinstance(target.get("evidence_score"), dict) else None,
                        "context_match_points": (target.get("evidence_score") or {}).get("context_match_points")
                        if isinstance(target.get("evidence_score"), dict) else None,
                        "matched_context_dimensions": (target.get("evidence_score") or {}).get("matched_context_dimensions", [])
                        if isinstance(target.get("evidence_score"), dict) else [],
                        "supporting_sources": (target.get("evidence_score") or {}).get("supporting_sources", [])
                        if isinstance(target.get("evidence_score"), dict) else [],
                        "semantics": (target.get("evidence_score") or {}).get("semantics")
                        if isinstance(target.get("evidence_score"), dict) else None,
                    },
                    "advisory_only": True,
                    "evidence_state": {
                        "physical_identity": "current_source_verified",
                        "static_topology": "unknown",
                        "runtime_observation": "not_established",
                        "history": "unknown",
                    },
                    "source_currentness": target.get("source_currentness", "unknown"),
                    "runtime_status": "not_established",
                    "evidence_summary": target.get("evidence_summary"),
                    "source_pointer": target.get("source_pointer"),
                    "uncertainty": {
                        "static_ranking": "not used to suppress this exact source match",
                        "runtime": "not established",
                        "history": "unknown",
                    },
                    "detail_ref": {
                        **detail_ref,
                        "kind": "candidate",
                        "collection": "source_candidates",
                        "candidate_id": node_id,
                    },
                }
            cbe = target.get("candidate_bound_evidence")
            cbe = cbe if isinstance(cbe, dict) else {}
            history = cbe.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            coverage = cbe.get("evidence_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            code_reference = _candidate_source_reference(target)
            provenance = cbe.get("source_provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            source_objects = provenance.get("source_objects")
            source_objects = source_objects if isinstance(source_objects, dict) else {}
            physical_source = source_objects.get(node_id)
            physical_source = physical_source if isinstance(physical_source, dict) else {}
            clusters = cbe.get("clusters")
            cluster_ids = [
                cluster.get("cluster_id")
                for cluster in clusters if isinstance(cluster, dict)
                and cluster.get("cluster_id")
            ] if isinstance(clusters, list) else []

            citations = []
            seen_citations = set()

            def add_citation(pointer: Any) -> None:
                if not isinstance(pointer, dict):
                    return
                citation = {
                    key: pointer[key]
                    for key in ("thread_id", "turn_id", "message_id")
                    if pointer.get(key) not in (None, "")
                }
                text_hash = pointer.get("text_sha256") or pointer.get("sha256")
                if text_hash:
                    citation["text_sha256"] = text_hash
                marker = tuple(citation.get(key) for key in (
                    "thread_id", "turn_id", "message_id", "text_sha256"
                ))
                if citation and marker not in seen_citations:
                    seen_citations.add(marker)
                    citations.append(citation)

            all_records = history.get("records")
            all_records = all_records if isinstance(all_records, list) else []
            records = [
                record for record in all_records[:2]
                if isinstance(record, dict)
            ]
            for record in records:
                add_citation(record.get("source_pointer"))
            for episode in (history.get("episodes") or [])[:2]:
                if isinstance(episode, dict):
                    pointers = episode.get("source_pointers") or []
                    if isinstance(pointers, list):
                        for pointer in pointers:
                            add_citation(pointer)
            inferred_associations = history.get("inferred_episode_associations")
            for association in (
                inferred_associations[:2] if isinstance(inferred_associations, list) else []
            ):
                if not isinstance(association, dict):
                    continue
                for pointer in association.get("source_pointers", []) or []:
                    add_citation(pointer)

            result: Dict[str, Any] = {}
            file_path = target.get("probable_file") or target.get("file")
            if file_path:
                result["file"] = file_path
                candidate_roles = _candidate_path_roles(file_path)
                if candidate_roles:
                    result["candidate_roles"] = candidate_roles
            line_range = _candidate_line_range(target)
            if line_range:
                result["line_range"] = line_range
            if target.get("relevance_score") is not None:
                result["relevance_score"] = target["relevance_score"]
            if isinstance(target.get("evidence_rank"), int):
                result["evidence_rank"] = target["evidence_rank"]
            evidence_score = target.get("evidence_score")
            evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
            if evidence_score:
                result["evidence_score"] = {
                    key: evidence_score[key]
                    for key in (
                        "value", "query_match_points", "context_match_points",
                        "corroboration_points", "source_point_contributions",
                        "weighted_source_points", "matched_terms",
                        "matched_context_dimensions", "supporting_sources",
                        "semantics",
                    )
                    if key in evidence_score
                }
            bound_term_matches = (
                target.get("matched_query_terms")
                or cbe.get("matched_query_terms")
                or evidence_score.get("matched_terms")
            )
            bound_term_matches = (
                bound_term_matches if isinstance(bound_term_matches, list) else []
            )
            bound_term_misses = (
                target.get("unmatched_query_terms")
                or cbe.get("unmatched_query_terms")
            )
            bound_term_misses = (
                bound_term_misses if isinstance(bound_term_misses, list) else []
            )
            if bound_term_matches or bound_term_misses:
                matched_concepts = grouped_query_terms(bound_term_matches)
                unmatched_concepts = grouped_query_terms(bound_term_misses)
                term_basis = (
                    "current_source_ast"
                    if target.get("candidate_kind") in {
                        "current_source", "nested_source_discovery",
                    }
                    or target.get("source_currentness") == "observed_current_at_consultation"
                    or target.get("integrity") == "pass"
                    else "candidate_bound_evidence"
                )
                if term_basis == "current_source_ast" and not unmatched_concepts:
                    unmatched_concepts = [
                        label for label, _aliases in query_groups
                        if label not in matched_concepts
                    ]
                result["candidate_term_coverage"] = {
                    "matched": matched_concepts,
                    "unmatched": [
                        term for term in unmatched_concepts
                        if term not in matched_concepts
                    ],
                    "basis": term_basis,
                }
            if target.get("candidate_kind") == "nested_source_discovery":
                result["candidate_kind"] = "nested_source_discovery"
                result["matched_query_terms"] = target.get("matched_query_terms", [])
                result["matched_term_count"] = target.get("matched_term_count", 0)
                result["source_currentness"] = target.get("source_currentness")
                result["source_pointer"] = target.get("source_pointer")
            for key in ("probable_class", "probable_method"):
                if target.get(key):
                    result[key] = target[key]
            if target.get("resolved_symbol") and not any(
                target.get(key) for key in ("probable_class", "probable_method")
            ):
                result["resolved_symbol"] = target["resolved_symbol"]
            if node_id:
                result["candidate_id"] = node_id
            evidence_priority = _candidate_evidence_priority(target)
            advisory_only = bool(
                target.get("_advisory_only")
                or locality_state == "insufficient_locality"
                or evidence_priority == 0
            )
            result["advisory_only"] = advisory_only
            result["evidence_state"] = {
                "physical_identity": (
                    coverage.get("physical_identity", {}).get("state", "unknown")
                    if isinstance(coverage.get("physical_identity"), dict) else "unknown"
                ),
                "static_topology": (
                    coverage.get("static_topology", {}).get("state", "unknown")
                    if isinstance(coverage.get("static_topology"), dict) else "unknown"
                ),
                "independent_verification": "not_established",
            }
            if (
                result["evidence_state"]["physical_identity"] == "available"
                and not physical_source
            ):
                result["evidence_state"]["physical_identity"] = "uncited"
            if (
                result["evidence_state"]["static_topology"] == "available"
                and not cluster_ids
            ):
                result["evidence_state"]["static_topology"] = "uncited"
            evidence_citations = {}
            if physical_source:
                evidence_citations["physical_identity"] = "source_provenance"
            if cluster_ids:
                evidence_citations["static_topology"] = cluster_ids
            if evidence_citations:
                result["evidence_citations"] = evidence_citations
            result["history_findings"] = {
                "state": history.get("state", "unknown"),
                "records": history.get("total_record_count", 0),
                "episodes": history.get("episode_count", 0),
            }
            inferred_associations = history.get("inferred_episode_associations")
            inferred_associations = (
                inferred_associations if isinstance(inferred_associations, list) else []
            )
            if inferred_associations:
                result["history_findings"]["inferred_association_count"] = history.get(
                    "inferred_episode_association_count", len(inferred_associations)
                )
                result["history_findings"]["inferred_associations"] = [
                    {
                        key: association.get(key)
                        for key in (
                            "episode_id", "association_type", "association_state",
                            "matched_candidate_anchors", "matched_query_anchors",
                            "source_pointers", "episode_context_ref", "uncertainty",
                            "outcome_scope", "attempt_episode_id", "attempt_episode_ref",
                            "edit_event_id", "edit_path", "edit_symbol", "edit_line_range",
                            "edit_source_pointer", "edit_drill_down", "subject_transition",
                            "subject_similarity_to_prior_user_turn", "query_similarity",
                            "implementation_causality",
                        )
                        if key in association
                    }
                    for association in inferred_associations[:2]
                    if isinstance(association, dict)
                ]
            reported_outcomes = [
                record.get("source_reported_outcome")
                for record in records
                if record.get("source_reported_outcome") not in (None, "", [])
            ]
            if reported_outcomes:
                result["history_findings"]["source_reported_outcomes"] = reported_outcomes
            verified = [
                record.get("independent_verification")
                for record in records
                if record.get("independent_verification") not in (None, "", [])
            ]
            if verified:
                result["history_findings"]["independent_verification"] = verified[:2]
            if citations:
                result["citations"] = citations
            recency_evidence: Dict[str, Any] = {}
            locality_access = cbe.get("locality_access")
            if isinstance(locality_access, dict):
                exact_access = locality_access.get("records")
                file_access = locality_access.get("file_level_records")
                exact_access = exact_access if isinstance(exact_access, list) else []
                file_access = file_access if isinstance(file_access, list) else []
                if exact_access or file_access:
                    recency_evidence["access"] = {
                        "state": locality_access.get("state", "unknown"),
                        "scope": "candidate_range" if exact_access else "file_only",
                        "citations": [
                            {
                                key: record.get(key)
                                for key in (
                                    "artifact", "event_id", "source", "signal",
                                    "producer",
                                    "observed_at", "file", "line_range",
                                    "source_sha256", "age_days", "attribution",
                                )
                                if key in record
                            }
                            for record in (exact_access or file_access)[:2]
                            if isinstance(record, dict)
                        ],
                    }
            edit_recency = cbe.get("edit_recency")
            if isinstance(edit_recency, dict):
                edit_records = edit_recency.get("records")
                edit_records = edit_records if isinstance(edit_records, list) else []
                file_mtime = edit_recency.get("file_mtime")
                if edit_records or isinstance(file_mtime, dict):
                    recency_evidence["edit"] = {
                        "state": edit_recency.get("state", "unknown"),
                        "scope": "candidate_symbol" if edit_records else "file_only",
                        "citations": [
                            {
                                key: record.get(key)
                                for key in (
                                    "artifact", "event_id", "file", "source_sha256",
                                    "before_sha256", "after_sha256", "observed_at",
                                    "line_range", "symbol", "age_days", "scope",
                                )
                                if key in record
                            }
                            for record in edit_records[:2]
                            if isinstance(record, dict)
                        ] or ([{
                            key: file_mtime.get(key)
                            for key in (
                                "artifact", "file", "source_sha256",
                                "file_mtime_ns", "file_modified_at", "age_days",
                                "scope", "attribution",
                            )
                            if key in file_mtime
                        }] if isinstance(file_mtime, dict) else []),
                    }
            if recency_evidence:
                result["recency_evidence"] = recency_evidence
            episodes = history.get("episodes")
            inferred_associations = history.get("inferred_episode_associations")
            has_inferred_associations = (
                isinstance(inferred_associations, list) and bool(inferred_associations)
            )
            exact_history = _has_cited_object_history(history, node_id)
            evidence_axes = {
                "code": (
                    "source_backed" if code_reference.get("source_sha256")
                    else "range_only" if code_reference else "unknown"
                ),
                "object_history": "linked" if exact_history else "unlinked",
                "text_history": (
                    "mentioned" if _history_association_present(
                        history, {"text_mentioned", "text_mention"}
                    ) else "inferred_candidate_association"
                    if has_inferred_associations else "unlinked"
                ),
                "temporal_edit": "unlinked",
                "semantic_episode": (
                    "related" if _history_association_present(
                        history, {"semantic_episode_association", "semantic_relatedness_only"}
                    ) else "inferred_candidate_association"
                    if has_inferred_associations else "unlinked"
                ),
                "feedback": "reported" if reported_outcomes else "none",
                "verification": "not_established",
                "contradictions": (
                    (cbe.get("contradictions") or {}).get("state", "unknown")
                    if isinstance(cbe.get("contradictions"), dict) else "unknown"
                ),
                "currentness": code_reference.get("currentness", "unknown"),
            }
            axis_defaults = {
                "code": "unknown",
                "object_history": "unlinked",
                "text_history": "unlinked",
                "temporal_edit": "unlinked",
                "semantic_episode": "unlinked",
                "feedback": "none",
                "verification": "not_established",
                "contradictions": "unknown",
                "currentness": "unknown",
            }
            result["evidence_axes"] = {
                key: value for key, value in evidence_axes.items()
                if axis_defaults[key] != value
            }
            if advisory_only and evidence_priority > 0:
                result["evidence_backed_advisory"] = True
            contradictions = cbe.get("contradictions")
            if isinstance(contradictions, dict):
                observed = contradictions.get("observed")
                if isinstance(observed, list):
                    for item in observed:
                        if isinstance(item, dict):
                            add_citation(item.get("source_pointer"))
                if citations:
                    result["citations"] = citations
            return result

        page_size = 3
        shown = candidates[:page_size]
        omitted = max(0, len(candidates) - len(shown))
        compact: Dict[str, Any] = {
            "response_view": "compact_ordinary.v2",
            "schema": ordinary.get("schema"),
            "projection_id": projection_id,
            "status": ordinary.get("status"),
            "validation_state": ordinary.get("validation_state"),
            "acceptance_status": "not_established",
            "evidence_axis_order": [
                "code", "object_history", "text_history", "temporal_edit",
                "semantic_episode", "feedback", "verification",
                "contradictions", "currentness",
            ],
            "evidence_axis_defaults": [
                "unknown", "unlinked", "unlinked", "unlinked", "unlinked",
                "none", "not_established", "unknown", "unknown",
            ],
            "locality_assessment": {
                key: assessment[key]
                for key in ("state", "best_relevance_score", "threshold", "confidence_semantics", "reason")
                if key in assessment
            },
            "candidates": [
                compact_candidate(target, node_id, offset)
                for offset, (target, node_id) in enumerate(shown)
            ],
            "candidate_coverage": {
                "total": len(candidates),
                "returned": len(shown),
                "omitted": omitted,
            },
            "candidate_page_handle": {
                **detail_ref,
                "selector": "candidate_offset",
            },
            "diagnostics_handle": {
                "source": "pecs_projection",
                "projection_id": projection_id,
            },
        }
        if "source_index" in ordinary:
            compact["source_index"] = ordinary["source_index"]
        if "source_candidates" in ordinary:
            source_candidates = ordinary.get("source_candidates")
            compact["source_candidate_count"] = (
                len(source_candidates) if isinstance(source_candidates, list) else 0
            )
        if omitted:
            compact["candidate_coverage"]["next_offset"] = len(shown)
        workspace_scope = ordinary.get("workspace_evidence_scope")
        if isinstance(workspace_scope, dict):
            compact_scope = dict(workspace_scope)
            parent_history = compact_scope.get("parent_history")
            if isinstance(parent_history, dict):
                parent_history = dict(parent_history)
                compact_scope["parent_history"] = parent_history
                decision_history = parent_history.get("decision_history")
                if isinstance(decision_history, dict):
                    decision_history = dict(decision_history)
                    parent_history["decision_history"] = decision_history
                    decision_history["reports"] = [
                        {key: value for key, value in report.items() if key != "episode_detail"}
                        if isinstance(report, dict) else report
                        for report in decision_history.get("reports", [])
                    ]
            compact["workspace_evidence_scope"] = compact_scope
        return compact

    @staticmethod
    def compact_locality_card_v1(
        ordinary: Dict[str, Any], projection_id: str,
        *, include_history_cues: bool = False,
    ) -> Dict[str, Any]:
        """Return a small readable locality card with exact drill-down refs.

        This opt-in view keeps the existing v2 wire shape available while the
        full projection remains cached behind ``pecs_projection``.
        """
        detail_ref = {"source": "pecs_projection", "projection_id": projection_id}
        assessment = ordinary.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        ranked = _ranked_locality_candidates(ordinary)
        candidates = [(target, node_id) for target, node_id, _collection in ranked]
        candidate_collections = {node_id: collection for _target, node_id, collection in ranked}

        scope = ordinary.get("workspace_evidence_scope")
        scope = scope if isinstance(scope, dict) else {}
        child_scope = scope.get("child_code")
        child_scope = child_scope if isinstance(child_scope, dict) else {}
        child_index = child_scope.get("index")
        child_index = child_index if isinstance(child_index, dict) else {}
        scan = child_scope.get("source_scan")
        scan = scan if isinstance(scan, dict) else {}
        parent_history = scope.get("parent_history")
        parent_history = parent_history if isinstance(parent_history, dict) else {}

        compact_candidates = []
        card_lines = ["PECS LOCALITY PROJECTION"]
        canonical_query = ordinary.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        query = " ".join(str(canonical_query.get("issue") or "").split())
        if not query:
            query = "not supplied"
        if len(query) > 80:
            query = query[:77].rstrip() + "..."
        card_lines.append(f"Query: {query}")
        workspace_root = str(scope.get("source_workspace") or ordinary.get("workspace_root") or "")
        if not workspace_root:
            workspace_root = next((
                str((target.get("source_pointer") or {}).get("workspace_root"))
                for target, _node_id in candidates
                if isinstance(target.get("source_pointer"), dict)
                and target["source_pointer"].get("workspace_root")
            ), "")
        scope_name = Path(workspace_root).name or "workspace"
        role = str(scope.get("source_role") or ("primary_workspace" if not scope else "unspecified"))
        card_lines.append(f"Scope: {scope_name}; role={role}.")

        # An exact identifier hit can be useful context even when the named
        # object has no directed route. Keep it as a separately labeled source
        # reference, never as an implementation recommendation or a way around
        # the wiring requirement for locality candidates.
        exact_symbol_references = []
        nested_rows = ordinary.get("nested_source_candidates")
        for target in nested_rows if isinstance(nested_rows, list) else []:
            if not isinstance(target, dict):
                continue
            exact_matches = [
                str(value) for value in target.get("exact_symbol_matches", [])
                if isinstance(value, str) and value
            ]
            if not exact_matches or target.get("source_currentness") != "observed_current_at_consultation":
                continue
            pointer = target.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            relative = str(pointer.get("file") or target.get("file") or "")
            line_range = _candidate_line_range(target)
            if not relative or not line_range:
                continue
            absolute = str(Path(workspace_root) / relative) if workspace_root else relative
            node_id = str(target.get("node_id") or target.get("candidate_id") or "")
            ref = {
                "symbol": str(target.get("symbol_name") or ".".join(
                    str(target.get(key) or "")
                    for key in ("probable_class", "probable_method")
                ).strip(".")),
                "exact_symbol_matches": exact_matches[:3],
                "source_ref": {
                    "absolute_path": absolute,
                    "range": line_range,
                    "sha256": pointer.get("source_sha256") or target.get("source_sha256"),
                },
                "status": "exact_current_source_reference_only",
                "wiring": "not_established",
            }
            if node_id:
                ref["detail_ref"] = {
                    "source": "pecs_projection", "projection_id": projection_id,
                    "kind": "candidate", "candidate_id": node_id,
                }
            exact_symbol_references.append(ref)
            if len(exact_symbol_references) >= 3:
                break
        if exact_symbol_references:
            first = exact_symbol_references[0]
            first_source = first["source_ref"]
            span = first_source["range"]
            card_lines.append(
                "Exact symbol reference (context only; wiring not established): "
                f"{first['symbol']} at {first_source['absolute_path']}:{span.get('start')}-{span.get('end')}."
            )

        shared_terms = None
        if candidates:
            term_sets = [
                tuple(target.get("matched_query_terms") or [])
                for target, _node_id in candidates[:3]
            ]
            if term_sets and all(value == term_sets[0] for value in term_sets):
                shared_terms = term_sets[0]
        previous_file = None
        for offset, (target, node_id) in enumerate(candidates[:3]):
            file_path = str(target.get("file") or target.get("probable_file") or "unknown")
            symbol = str(
                target.get("symbol_name")
                or target.get("resolved_symbol")
                or ".".join(str(target.get(key) or "") for key in ("probable_class", "probable_method")).strip(".")
                or "file-level symbol"
            )
            line_range = _candidate_line_range(target)
            source_pointer = target.get("source_pointer")
            source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
            source_hash = str(
                source_pointer.get("source_sha256")
                or target.get("source_sha256")
                or target.get("projection_source_sha256")
                or ""
            )
            target_score = target.get("evidence_score")
            target_score = target_score if isinstance(target_score, dict) else {}
            bound_for_terms = target.get("candidate_bound_evidence")
            bound_for_terms = bound_for_terms if isinstance(bound_for_terms, dict) else {}
            matched_terms = list(
                target.get("matched_query_terms")
                or bound_for_terms.get("matched_query_terms")
                or target_score.get("matched_terms")
                or []
            )
            score = target.get("relevance_score")
            start = line_range.get("start", "?")
            end = line_range.get("end", "?")
            evidence_score = target.get("evidence_score")
            evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
            compact_candidates.append({
                "candidate_id": node_id or None,
                "evidence_rank": target.get("evidence_rank"),
                "evidence_score": {
                    "value": evidence_score.get("value"),
                    "supporting_sources": list(evidence_score.get("supporting_sources") or []),
                },
                "relevance_score": score,
                "match_basis": target.get("match_basis"),
                "exact_symbol_matches": list(
                    target.get("exact_symbol_matches") or []
                ),
                "matched_query_terms": matched_terms,
                "matched_context_dimensions": list(
                    evidence_score.get("matched_context_dimensions") or []
                ),
                "source_sha256_prefix": source_hash[:16] or None,
                "source_ref": {
                    "file": file_path,
                    "line_range": {"start": start, "end": end},
                },
                "evidence": _compact_candidate_evidence(
                    target, candidate_collections.get(node_id, "unknown")
                ),
            })
            evidence_value = evidence_score.get("value")
            score_text = (
                f"evidence={evidence_value}"
                if isinstance(evidence_value, int) and not isinstance(evidence_value, bool)
                else "evidence=not computed"
            )
            context_dimensions = evidence_score.get("matched_context_dimensions")
            context_dimensions = context_dimensions if isinstance(context_dimensions, list) else []
            match_text = ",".join(matched_terms[:5])
            if context_dimensions:
                match_text += ("; " if match_text else "") + "in=" + ",".join(
                    str(item) for item in context_dimensions[:3]
                )
            source_citation = f"{scope_name}/{file_path}:{start}-{end}"
            if source_hash:
                source_citation += f"#sha256:{source_hash[:12]}"
            display_symbol = (
                f"{file_path}::{symbol}"
                if file_path != previous_file else f"↳ {symbol}"
            )
            card_lines.append(
                f"{offset + 1}. {display_symbol} [{source_citation}]; "
                f"{score_text}"
                + (f"; match={match_text}" if match_text else "")
                + (
                    f"; match=exact({','.join(target.get('exact_symbol_matches') or [])})"
                    if target.get("exact_symbol_matches") else ""
                )
                + "."
            )
            previous_file = file_path

        if shared_terms:
            card_lines.append(f"Matched terms: {','.join(shared_terms[:6])}.")
        else:
            for offset, (target, _node_id) in enumerate(candidates[:3]):
                matched = ",".join(target.get("matched_query_terms") or [])
                if matched:
                    card_lines.append(f"Match {offset + 1}: {matched}.")

        if not compact_candidates:
            card_lines.append("No current child-source candidate matched; no locality recommendation.")
        decision_history = parent_history.get("decision_history")
        decision_history = decision_history if isinstance(decision_history, dict) else {}
        reports = decision_history.get("reports")
        reports = reports if isinstance(reports, list) else []
        reports = [report for report in reports if _ordinary_history_report(report)]
        if reports:
            first_report = next(
                (report for report in reports if isinstance(report, dict)), {}
            )
            feedback = _reported_feedback_summary(first_report)["label"]
            episode_id = str(first_report.get("episode_id") or "")
            first_report_pointers = first_report.get("source_pointers")
            first_report_pointers = (
                first_report_pointers if isinstance(first_report_pointers, list) else []
            )
            user_pointer = next((
                pointer for pointer in first_report_pointers
                if isinstance(pointer, dict) and pointer.get("role") == "user"
            ), {})
            history_citation = f"; cite=episode:{episode_id}" if episode_id else ""
            if user_pointer.get("message_id"):
                pointer_label = "/".join(str(user_pointer.get(key) or "") for key in (
                    "thread_id", "turn_id", "message_id",
                ))
                pointer_hash = str(user_pointer.get("text_sha256") or "")
                if pointer_hash:
                    pointer_label += f"#sha256:{pointer_hash[:12]}"
                history_citation += f"; source={pointer_label}"
            card_lines.append(
                f"History: {feedback}; user-reported/unverified, no child-code link"
                f"{history_citation}."
            )
        else:
            card_lines.append(
                f"Parent history: {parent_history.get('source_state', 'unknown')}; "
                f"{int(parent_history.get('indexed_thread_count') or 0)} threads/"
                f"{int(parent_history.get('indexed_message_count') or 0)} messages."
            )
        card_lines.append(
            f"Evidence gap: child index {child_index.get('state', 'missing')}; topology, runtime, contradictions, "
            "and verified outcome unknown."
        )

        if scope:
            compact_scope = {
                "source_workspace": scope.get("source_workspace"),
                "relationship": scope.get("relationship"),
                "role": scope.get("source_role", "unspecified"),
                "role_basis": scope.get("source_role_basis"),
                "child_index": child_index.get("state", "unknown"),
                "topology": (
                    "unknown" if child_index.get("state") in {"missing", "invalid"}
                    else "not_verified"
                ),
                "runtime": "unknown",
            }
        else:
            source_index = ordinary.get("source_index")
            source_index = source_index if isinstance(source_index, dict) else {}
            advisory = ordinary.get("advisory_localities")
            advisory = advisory if isinstance(advisory, list) else []
            compact_scope = {
                "source_workspace": workspace_root or None,
                "relationship": "primary_workspace",
                "role": "primary_workspace",
                "child_index": "not_applicable",
                "source_index": {
                    "state": source_index.get("state", "unknown"),
                    "matched_symbols": source_index.get("matched_symbol_count", 0),
                },
                "topology": (
                    "advisory_candidates_available" if advisory else "not_established"
                ),
                "runtime": "unknown",
            }
        role_pointer = scope.get("source_role_pointer")
        if isinstance(role_pointer, dict):
            compact_scope["role_citation"] = {
                key: (
                    str(role_pointer[key])[:16]
                    if key == "text_sha256" else role_pointer[key]
                )
                for key in ("thread_id", "turn_id", "message_id", "text_sha256")
                if role_pointer.get(key)
            }
        if child_scope:
            if scan:
                scan_match_count = scan.get("matched_candidate_count")
                retained_scan_candidates = len(candidates)
                retained_term_match_count = len({
                    node_id for target, node_id in candidates
                    if target.get("matched_query_terms")
                })
                unretained_scan_matches = (
                    max(0, scan_match_count - retained_term_match_count)
                    if isinstance(scan_match_count, int)
                    and not isinstance(scan_match_count, bool)
                    else None
                )
                compact_scope["source_scan"] = {
                    "files": scan.get("source_file_count"),
                    "indexed": scan.get("indexed_source_file_count"),
                    "unavailable": scan.get("unavailable_source_file_count"),
                    "matches": scan_match_count,
                    "exact_symbol_matches": scan.get("exact_symbol_match_count", 0),
                    "retained_candidates": retained_scan_candidates,
                    "unretained_matches": unretained_scan_matches,
                    "parent_graph_used": scan.get("parent_graph_used", False),
                }
                if scan_match_count is not None:
                    candidate_word = "candidate" if retained_scan_candidates == 1 else "candidates"
                    card_lines.append(
                        f"Source scan: {retained_scan_candidates} {candidate_word} retained "
                        f"from {scan_match_count} term matches; "
                        f"{scan.get('exact_symbol_match_count', 0)} exact symbols; "
                        "first 3 shown."
                    )
        if parent_history:
            compact_scope["parent_history"] = {
                "workspace": parent_history.get("workspace"),
                "state": parent_history.get("source_state", "unknown"),
                **({"source_state": parent_history.get("source_state", "unknown")}
                   if include_history_cues else {}),
                "threads": parent_history.get("indexed_thread_count", 0),
                "messages": parent_history.get("indexed_message_count", 0),
                "query_matches": parent_history.get("matched_message_count", 0),
                "currentness": parent_history.get("currentness", "unknown"),
            }
            decision_history = parent_history.get("decision_history")
            if isinstance(decision_history, dict):
                compact_reports = []
                report_limit = 3 if include_history_cues else 1
                for report in decision_history.get("reports", [])[:report_limit]:
                    if not isinstance(report, dict):
                        continue
                    report_pointers = report.get("source_pointers")
                    report_pointers = (
                        report_pointers if isinstance(report_pointers, list) else []
                    )
                    feedback = _reported_feedback_summary(report)
                    compact_reports.append({
                        "episode_id": report.get("episode_id"),
                        "outcome": report.get("reported_outcome"),
                        "reported_signals": feedback["signals"],
                        "mixed_feedback": feedback["mixed_feedback"],
                        "relevance": report.get("query_similarity"),
                        **({
                            "candidate_binding": report.get("candidate_binding", "unbound"),
                            "source_match": report.get("source_match", []),
                        } if include_history_cues else {}),
                        "citation": {
                            key: value
                            for key, value in next((
                                pointer for pointer in report_pointers
                                if isinstance(pointer, dict) and pointer.get("role") == "user"
                            ), {}).items()
                            if key in {"thread_id", "turn_id", "message_id", "text_sha256"}
                        },
                    })
                compact_scope["parent_history"]["decision_history"] = {
                    "episodes_scanned": decision_history.get("episode_count", 0),
                    "reports_found": decision_history.get("qualifying_report_count", 0),
                    "reports_shown": len(compact_reports),
                    **({"low_relevance_unbound_omitted": int(
                        decision_history.get("low_relevance_unbound_omitted") or 0
                    )} if int(decision_history.get(
                        "low_relevance_unbound_omitted") or 0
                    ) > 0 else {}),
                    "verification": "not_established",
                    "child_candidate_link": "not_established",
                    "reports": [
                        {
                            key: report[key]
                            for key in (
                                "episode_id", "outcome", "reported_signals",
                                "mixed_feedback", "relevance", "citation",
                            ) + (("candidate_binding", "source_match") if include_history_cues else ())
                        }
                        for report in compact_reports
                    ],
                }

        if child_index.get("state") in {"missing", "invalid"} and scan:
            # Keep the nested-child fallback readable as a short locality note.
            # Exact candidate IDs and complete history source pointers remain
            # available in the structured fields and selective detail API.
            short_lines = [
                "PECS LOCALITY PROJECTION | "
                f"Query: {query} | {scope_name} ({role}) | locality={assessment.get('state', 'unknown')}"
            ]
            for offset, (target, node_id) in enumerate(candidates[:3], 1):
                file_path = str(target.get("file") or target.get("probable_file") or "unknown")
                symbol = str(
                    target.get("symbol_name")
                    or target.get("resolved_symbol")
                    or ".".join(
                        str(target.get(key) or "")
                        for key in ("probable_class", "probable_method")
                    ).strip(".")
                    or "file-level symbol"
                )
                line_range = _candidate_line_range(target)
                source_pointer = target.get("source_pointer")
                source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
                source_hash = str(
                    source_pointer.get("source_sha256")
                    or target.get("source_sha256")
                    or target.get("projection_source_sha256")
                    or ""
                )
                candidate_ref = node_id.rsplit(":", 1)[-1][:8] or "unknown"
                hits = ",".join(target.get("matched_query_terms") or []) or "none"
                exact_hits = ",".join(target.get("exact_symbol_matches") or [])
                if exact_hits:
                    hits = f"exact:{exact_hits}" + (
                        f"; terms:{hits}" if hits != "none" else ""
                    )
                score = target.get("relevance_score")
                score_text = str(score) if score is not None else "not computed"
                evidence_score = target.get("evidence_score")
                evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
                evidence_value = evidence_score.get("value")
                evidence_text = (
                    f"evidence={evidence_value}"
                    if isinstance(evidence_value, int) and not isinstance(evidence_value, bool)
                    else "evidence=not computed"
                )
                context_dimensions = evidence_score.get("matched_context_dimensions") or []
                context_text = (
                    f" fields={','.join(str(item) for item in context_dimensions[:3])}"
                    if context_dimensions else ""
                )
                hash_text = f"#sha256:{source_hash[:12]}" if source_hash else "#sha256:unknown"
                relevance_text = (
                    f"; relevance={score_text} diagnostic" if score is not None else ""
                )
                short_lines.append(
                    f"{offset}. {file_path}::{symbol} "
                    f"L{line_range.get('start', '?')}-{line_range.get('end', '?')}"
                    f"{hash_text} ref={candidate_ref} {evidence_text}{context_text}"
                    f"{relevance_text} hits={hits}"
                )

            source_state = (
                "current child-source candidates cited"
                if candidates else "no current child-source candidate matched"
            )
            short_lines.append(
                f"Evidence: {source_state}; topology/runtime unknown; "
                "history unlinked; outcome/contradictions/causality unknown."
            )
            report = next((item for item in reports if isinstance(item, dict)), {})
            episode_id = str(report.get("episode_id") or "unknown")
            feedback = _reported_feedback_summary(report)["label"]
            report_pointers = report.get("source_pointers")
            report_pointers = report_pointers if isinstance(report_pointers, list) else []
            user_pointer = next((
                pointer for pointer in report_pointers
                if isinstance(pointer, dict) and pointer.get("role") == "user"
            ), {})
            message_id = str(user_pointer.get("message_id") or "")
            message_ref = f" msg={message_id[:12]}" if message_id else ""
            shown = min(3, len(candidates))
            scan_matches = scan.get("matched_candidate_count")
            coverage = (
                f"{shown}/{len(candidates)} shown/{scan_matches} term matches; "
                f"{scan.get('exact_symbol_match_count', 0)} exact symbols"
                if isinstance(scan_matches, int) and not isinstance(scan_matches, bool)
                else (
                    f"{shown}/{len(candidates)} shown; "
                    f"{scan.get('exact_symbol_match_count', 0)} exact symbols"
                )
            )
            short_lines.append(
                f"Parent history: {feedback}, user-reported/unverified, no child link; "
                f"episode={episode_id}{message_ref}. Coverage: {coverage}; "
                "more via candidate/source detail."
            )
            card_lines = short_lines

        episode_block = ordinary.get("conversation_episode_evidence")
        episode_block = episode_block if isinstance(episode_block, dict) else {}
        history_coverage = ordinary.get("conversation_history_coverage")
        history_coverage = history_coverage if isinstance(history_coverage, dict) else {}
        raw_episodes = episode_block.get("episodes")
        raw_episodes = raw_episodes if isinstance(raw_episodes, list) else []
        linked_episode_candidates: Dict[str, set[str]] = {}
        inferred_episode_candidates: Dict[str, List[Dict[str, Any]]] = {}
        for target, node_id in candidates:
            bound = target.get("candidate_bound_evidence")
            bound = bound if isinstance(bound, dict) else {}
            history = bound.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            linked = history.get("episodes")
            if not isinstance(linked, list):
                continue
            for episode in linked:
                if isinstance(episode, dict) and episode.get("episode_id") and node_id:
                    linked_episode_candidates.setdefault(
                        str(episode["episode_id"]), set()
                    ).add(node_id)
            inferred = history.get("inferred_episode_associations")
            for association in inferred if isinstance(inferred, list) else []:
                if not isinstance(association, dict) or not association.get("episode_id") or not node_id:
                    continue
                inferred_episode_candidates.setdefault(
                    str(association["episode_id"]), []
                ).append({
                    key: association.get(key)
                    for key in (
                        "association_type", "association_state", "matched_candidate_anchors",
                        "matched_query_anchors", "matched_action_concepts",
                        "episode_context_ref", "uncertainty",
                        "outcome_scope", "attempt_episode_id", "edit_event_id",
                        "edit_symbol", "edit_line_range", "subject_transition",
                        "subject_similarity_to_prior_user_turn",
                    )
                    if key in association
                } | {"candidate_node_id": node_id})

        compact_episodes = []
        outcome_counts = Counter()
        for episode in raw_episodes:
            if not isinstance(episode, dict):
                continue
            outcome_assessment = episode.get("causality_assessment")
            outcome_assessment = (
                outcome_assessment if isinstance(outcome_assessment, dict) else {}
            )
            outcome_counts[_projected_user_episode_outcome(episode)] += 1
        for episode in raw_episodes[:3]:
            if not isinstance(episode, dict):
                continue
            assessment_for_episode = episode.get("causality_assessment")
            assessment_for_episode = (
                assessment_for_episode
                if isinstance(assessment_for_episode, dict) else {}
            )
            outcome = _projected_user_episode_outcome(episode)
            episode_id = str(episode.get("episode_id") or "")
            binding = episode.get("candidate_binding")
            binding = binding if isinstance(binding, dict) else {}
            exact_ids = binding.get("object_ids")
            exact_ids = exact_ids if isinstance(exact_ids, list) else []
            exact_candidate_ids = sorted({
                str(value) for value in exact_ids if value
            } | linked_episode_candidates.get(episode_id, set()))
            inferred_associations = inferred_episode_candidates.get(episode_id, [])
            inferred_candidate_ids = sorted({
                str(item.get("candidate_node_id"))
                for item in inferred_associations
                if item.get("candidate_node_id")
            })
            pointers = episode.get("source_pointers")
            pointers = pointers if isinstance(pointers, list) else []
            compact_pointers = []
            for pointer in pointers[:2]:
                if not isinstance(pointer, dict):
                    continue
                compact_pointers.append({
                    key: pointer[key]
                    for key in (
                        "thread_id", "turn_id", "message_id", "event_id",
                        "text_sha256", "thread_coverage", "role",
                    )
                    if key in pointer
                })
            compact_episode = {
                "episode_id": episode_id or None,
                "reported_outcome": outcome,
                "claim_status": assessment_for_episode.get("claim_status", "unknown"),
                "implementation_causality": assessment_for_episode.get(
                    "implementation_causality", "not_established"
                ),
                "independent_verification": assessment_for_episode.get(
                    "independent_verification", "not_established"
                ),
                "candidate_ids": exact_candidate_ids,
                "source_pointers": compact_pointers,
                "detail_ref": {
                    "source": "pecs_projection",
                    "projection_id": projection_id,
                    "episode_id": episode_id,
                },
            }
            if inferred_candidate_ids:
                compact_episode["inferred_candidate_ids"] = inferred_candidate_ids
                compact_episode["candidate_associations"] = inferred_associations[:4]
            compact_episodes.append(compact_episode)
        linked_episode_count = 0
        inferred_link_count = 0
        for episode in raw_episodes:
            if not isinstance(episode, dict):
                continue
            binding = episode.get("candidate_binding")
            binding = binding if isinstance(binding, dict) else {}
            exact_ids = binding.get("object_ids")
            has_exact_ids = isinstance(exact_ids, list) and any(exact_ids)
            episode_id = str(episode.get("episode_id") or "")
            if has_exact_ids or linked_episode_candidates.get(episode_id):
                linked_episode_count += 1
            elif inferred_episode_candidates.get(episode_id):
                inferred_link_count += 1
        episode_returned_count = int(
            episode_block.get("returned_episode_count", len(raw_episodes)) or 0
        )
        conversation_evidence = {
            "source_state": episode_block.get(
                "source_state", history_coverage.get("source_state", "unknown")
            ),
            "indexed_threads": episode_block.get(
                "thread_count", history_coverage.get("indexed_thread_count", 0)
            ),
            "indexed_messages": episode_block.get(
                "message_count", history_coverage.get("indexed_message_count", 0)
            ),
            "episode_candidates": episode_block.get(
                "full_episode_candidate_count",
                episode_block.get("episode_candidate_count", len(raw_episodes)),
            ),
            "episodes_returned": episode_block.get(
                "returned_episode_count", len(compact_episodes)
            ),
            "episode_summaries_shown": len(compact_episodes),
            "episode_summaries_omitted": max(
                0, episode_returned_count - len(compact_episodes)
            ),
            "truncated": bool(episode_block.get("episodes_truncated", False)),
            "candidate_linkage": (
                "exact_ids_present" if linked_episode_count else
                "inferred_language_association_present" if inferred_link_count else
                "not_established"
            ),
            "outcome_counts_returned": dict(outcome_counts),
            "episodes": compact_episodes,
        }
        if not scope:
            source_index = ordinary.get("source_index")
            source_index = source_index if isinstance(source_index, dict) else {}
            exact_source_matches = int(source_index.get("matched_symbol_count") or 0)
            runtime_targets = ordinary.get("runtime_targets")
            runtime_targets = runtime_targets if isinstance(runtime_targets, list) else []
            parent_lines = [
                "PECS LOCALITY PROJECTION | "
                f"Query: {query} | {scope_name} | locality={assessment.get('state', 'unknown')}"
            ]
            for offset, (target, node_id) in enumerate(candidates[:3], 1):
                file_path = str(target.get("file") or target.get("probable_file") or "unknown")
                symbol = str(
                    target.get("symbol_name")
                    or target.get("resolved_symbol")
                    or ".".join(
                        str(target.get(key) or "")
                        for key in ("probable_class", "probable_method")
                    ).strip(".")
                    or "file-level symbol"
                )
                line_range = _candidate_line_range(target)
                source_pointer = target.get("source_pointer")
                source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
                source_hash = str(
                    source_pointer.get("source_sha256")
                    or target.get("source_sha256")
                    or target.get("projection_source_sha256")
                    or ""
                )
                score = target.get("relevance_score")
                score_text = str(score) if score is not None else "not computed"
                evidence_score = target.get("evidence_score")
                evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
                evidence_value = evidence_score.get("value")
                evidence_text = (
                    f"evidence={evidence_value}"
                    if isinstance(evidence_value, int) and not isinstance(evidence_value, bool)
                    else "evidence=not computed"
                )
                context_dimensions = evidence_score.get("matched_context_dimensions") or []
                context_text = (
                    f" fields={','.join(str(item) for item in context_dimensions[:3])}"
                    if context_dimensions else ""
                )
                matched_terms = evidence_score.get("matched_terms") or target.get("matched_query_terms") or []
                matched_text = ",".join(str(item) for item in matched_terms[:5])
                matched_text = f" matched={matched_text}" if matched_text else ""
                hash_text = f"#sha256:{source_hash[:12]}" if source_hash else "#sha256:unknown"
                relevance_text = (
                    f"; structural-relevance={score_text}"
                    if score is not None else ""
                )
                parent_lines.append(
                    f"{offset}. {file_path}::{symbol} "
                    f"L{line_range.get('start', '?')}-{line_range.get('end', '?')}"
                    f"{hash_text} {evidence_text}{context_text}"
                    f"{matched_text}{relevance_text}"
                )

            runtime_evidence_states = [
                _compact_candidate_evidence(item, "runtime_targets")["runtime_observation"]
                for item in runtime_targets if isinstance(item, dict)
            ]
            runtime_state = (
                "available" if any(state not in {"unknown", "not_established"}
                                   for state in runtime_evidence_states)
                else "unknown"
            )
            evidence_values = []
            source_supported_count = 0
            topology_supported_count = 0
            for target, _node_id in candidates:
                score = target.get("evidence_score")
                score = score if isinstance(score, dict) else {}
                sources = score.get("supporting_sources")
                sources = sources if isinstance(sources, list) else []
                sources = [str(item) for item in sources if item]
                pointer = target.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                has_current_source_ref = bool(
                    pointer.get("source_sha256")
                    or target.get("source_sha256")
                    or target.get("projection_source_sha256")
                )
                if "physical_identity" in sources or has_current_source_ref:
                    source_supported_count += 1
                if "static_topology" in sources:
                    topology_supported_count += 1
                value = score.get("value")
                if isinstance(value, int) and not isinstance(value, bool):
                    evidence_values.append(str(value))
            evidence_score_text = ",".join(evidence_values[:3]) or "not computed"
            parent_lines.append(
                f"Evidence: source matches={source_supported_count}; "
                f"topology advisory={len(advisory)}; "
                f"static-topology citations={topology_supported_count}; "
                f"runtime={runtime_state}; "
                f"comparative scores={evidence_score_text}; "
                f"exact-symbol matches={exact_source_matches}."
            )
            returned_count = int(conversation_evidence.get("episodes_returned") or 0)
            total_count = int(conversation_evidence.get("episode_candidates") or 0)
            outcomes = ", ".join(
                f"{count} {name}"
                for name, count in sorted(outcome_counts.items())
            ) or "no query-matched outcome labels"
            episode_refs = [
                str(episode.get("episode_id"))
                for episode in compact_episodes[:2]
                if episode.get("episode_id")
            ]
            episode_ref_text = ",".join(episode_refs) or "none"
            feedback_status = (
                "user-reported/unverified"
                if any(item.get("reported_outcome") != "unclassified" for item in compact_episodes)
                else "reaction attribution unclassified"
            )
            parent_lines.append(
                f"History: {returned_count}/{total_count} episodes; {outcomes}; "
                f"{feedback_status}; candidate link="
                f"{conversation_evidence['candidate_linkage']}; cite={episode_ref_text}."
            )
            parent_lines.append(
                f"Coverage: {len(compact_candidates)}/{len(candidates)} candidates shown; "
                "more candidates and episode pointers via detail handles."
            )
            card_lines = parent_lines

        result = {
            "response_view": "locality_card.v1",
            "projection_id": projection_id,
            "status": ordinary.get("status"),
            "locality_assessment": {
                key: assessment[key]
                for key in ("state", "best_relevance_score")
                if key in assessment
            },
            "human_readable_projection": "\n".join(card_lines),
            "candidates": compact_candidates,
            "candidate_coverage": {
                "total": len(candidates),
                "returned": len(compact_candidates),
                "omitted": max(0, len(candidates) - len(compact_candidates)),
                "next_offset": len(compact_candidates) if len(candidates) > len(compact_candidates) else None,
                "pagination_scope": "retained_candidate_pool",
            },
            "candidate_page_handle": {
                "source": "pecs_projection",
                "selector": "candidate_offset/candidate_limit",
            },
            "diagnostics_handle": {"source": "pecs_projection"},
            "workspace_evidence_scope": compact_scope,
            "conversation_evidence": conversation_evidence,
        }
        if exact_symbol_references:
            result["exact_symbol_references"] = exact_symbol_references
        return result

    @staticmethod
    def compact_locality_card_v3(
        ordinary: Dict[str, Any], projection_id: str,
        service_workspace_root: Optional[str] = None,
        *, include_verified_routes: bool = False,
        include_history_cues: bool = False,
    ) -> Dict[str, Any]:
        """Opt-in compact locality card with copy-aware grounding and routes."""
        import html
        from pecs_query.evidence_contract import (
            callable_evidence_terms, current_callable_source_calls, explicit_symbols,
            query_functional_action_groups, query_term_groups,
        )
        from pecs_query.query_parser import (
            QueryParser, query_requests_component_ownership, query_term_roles,
        )

        canonical = ordinary.get("canonical_query")
        canonical = canonical if isinstance(canonical, dict) else {}
        query = " ".join(str(canonical.get("issue") or canonical.get("query") or "not supplied").split())
        from pecs_query.behavior_grounding import behavior_terms, query_behavior, supported_behavior

        parsed_query = QueryParser.parse(query)
        parsed_terms = parsed_query.terms
        requirements, excluded_subjects = query_behavior(query)
        groups = query_term_groups(parsed_terms, atomic_acronym_compounds=True)
        query_roles = query_term_roles(parsed_terms, raw_query=query)
        required_compound_concepts = {
            str(label).casefold()
            for label, fragments in parsed_query.acronym_compounds.items()
            if isinstance(fragments, list) and len(fragments) >= 2
        }
        functional_anchors = {
            str(value).casefold()
            for value in [*(query_roles.get("actions") or []),
                          *(query_roles.get("positive_functional_subjects") or [])]
            if value
        }
        functional_action_groups = query_functional_action_groups(
            parsed_terms, raw_query=query,
        )
        requires_functional_grounding = bool(query_roles.get("requires_functional_grounding"))
        explicit = {str(value).casefold() for value in explicit_symbols(query)}
        scope = ordinary.get("workspace_evidence_scope")
        scope = scope if isinstance(scope, dict) else {}
        scope_root = str(scope.get("source_workspace") or ordinary.get("workspace_root") or service_workspace_root or "")
        producer_currentness = _projection_producer_currentness(scope_root)
        scope_role = str(scope.get("source_role") or "unspecified")
        ranked = _ranked_locality_candidates(
            ordinary,
            deduplicate_physical=True,
            fallback_workspace_root=scope_root,
        )
        assessment = ordinary.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        projection_ref = {"source": "pecs_projection", "projection_id": projection_id}

        def location(target: Dict[str, Any], node_id: str = "") -> Dict[str, Any]:
            pointer = target.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            provenance = evidence.get("source_provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            objects = provenance.get("source_objects")
            objects = objects if isinstance(objects, dict) else {}
            source_obj = objects.get(node_id) if node_id else {}
            source_obj = source_obj if isinstance(source_obj, dict) else {}
            relative = str(target.get("source_relative_path") or pointer.get("file") or target.get("file") or target.get("probable_file") or source_obj.get("source_relative_path") or source_obj.get("source_file") or "").replace("\\", "/")
            root = str(pointer.get("workspace_root") or target.get("workspace_root") or source_obj.get("workspace_root") or scope_root)
            absolute = relative if Path(relative).is_absolute() else str(Path(root) / relative) if root and relative else relative or "unknown"
            line_range = _candidate_line_range(target) or target.get("source_range") or source_obj.get("source_range") or {}
            if not isinstance(line_range, dict):
                line_range = {}
            source_hash = str(pointer.get("source_sha256") or target.get("current_source_sha256") or target.get("source_sha256") or target.get("projection_source_sha256") or source_obj.get("current_source_sha256") or "")
            location = {"absolute_path": absolute, "range": {"start": line_range.get("start"), "end": line_range.get("end")} if line_range else None, "sha256": source_hash or None, "workspace_root": root or None}
            historical_hint = target.get("historical_locality_hint")
            historical_hint = historical_hint if isinstance(historical_hint, dict) else {}
            old_range = historical_hint.get("historical_range")
            historical_identity_bases = {
                "unique_same_path_kind_and_qualified_symbol",
                "exact_path_kind_qualified_symbol_and_current_revision",
            }
            historical_source_hash = str(
                historical_hint.get("current_source_sha256") or ""
            ).lower()
            historical_artifact = str(historical_hint.get("artifact") or "")
            historical_event_id = str(historical_hint.get("event_id") or "")
            valid_event_pointer = (
                not historical_event_id
                or bool(re.fullmatch(r"edit-[0-9a-f]{64}", historical_event_id))
            )
            if (
                historical_hint.get("use") == "search_hint_only"
                and historical_hint.get("identity_basis") in historical_identity_bases
                and historical_hint.get("current_source_reverified") is True
                and historical_source_hash == source_hash.lower()
                and historical_artifact in {
                    ".pecs/source_symbol_index.json",
                    ".pecs/continuity/edit_journal.jsonl",
                }
                and valid_event_pointer
                and isinstance(old_range, dict)
                and isinstance(old_range.get("start"), int)
                and isinstance(old_range.get("end"), int)
            ):
                location["historical_range_hint"] = {
                    "range": {"start": old_range["start"], "end": old_range["end"]},
                    "artifact": historical_artifact,
                    "identity_basis": historical_hint.get("identity_basis"),
                    "current_source_reverified": bool(
                        historical_hint.get("current_source_reverified")
                    ),
                    **({"event_id": historical_hint.get("event_id")}
                       if historical_event_id else {}),
                }
            return location

        def exact_match(target: Dict[str, Any]) -> bool:
            if target.get("exact_symbol_match"):
                return True
            names = [str(target.get(key) or "") for key in ("symbol_name", "resolved_symbol", "probable_method", "method_name")]
            cls = str(target.get("probable_class") or target.get("class_name") or "")
            method = str(target.get("probable_method") or target.get("method_name") or "")
            if cls and method:
                names.append(f"{cls}.{method}")
            values = {name.casefold() for name in names if name}
            values.update(str(value).casefold() for value in target.get("exact_symbol_matches", []) if value)
            values.update(value.rsplit(".", 1)[-1] for value in tuple(values))
            return bool(values.intersection(explicit))

        action_labels = {label for label, _aliases in functional_action_groups}
        positive_subject_labels = {
            str(value).casefold()
            for value in (query_roles.get("positive_functional_subjects") or [])
            if value
        }
        functional_subject_groups = [
            (label, aliases) for label, aliases in groups
            if label in positive_subject_labels and label not in action_labels
        ]

        def coverage(
            target: Dict[str, Any], node_id: str, verified_routes: list[Dict[str, Any]]
        ) -> Dict[str, list[str]]:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            score = target.get("evidence_score")
            score = score if isinstance(score, dict) else {}
            raw = target.get("matched_query_terms") or evidence.get("matched_query_terms") or score.get("matched_terms") or []
            matched_set = set()
            for value in raw:
                if not value:
                    continue
                matched_set.add(str(value).casefold())
                # Candidate evidence may retain an inflected verb while the
                # query parser canonicalizes that verb (for example,
                # "selected" -> "select").
                matched_set.update(
                    str(term).casefold()
                    for term in QueryParser.parse(str(value)).terms if term
                )
            matched = [label for label, aliases in groups if aliases.intersection(matched_set)]
            unmatched = [label for label, _aliases in groups if label not in matched]
            # Match functional subjects/actions through the same bounded
            # aliases used by source discovery. This preserves the query noun
            # (e.g. "extraction") while recognizing its callable identifier
            # form ("extract"); it does not promote unrelated action terms.
            callable_action_terms, callable_subject_terms = callable_evidence_terms(target)
            functional_action_hits = sorted(
                label
                for label, aliases in functional_action_groups
                if aliases.intersection(callable_action_terms)
            )
            calls = current_callable_source_calls(target) if verified_routes and (requirements or functional_action_groups) else set()
            symbol_terms = behavior_terms(
                str(target.get("probable_method") or target.get("method_name")
                    or target.get("resolved_symbol") or target.get("symbol_name") or "").rsplit(".", 1)[-1]
            )
            call_terms = [behavior_terms(call) for call in calls]
            operation_hits = supported_behavior(requirements, [symbol_terms, *call_terms])
            operation_evidence = target.get("current_source_operation_evidence")
            operation_evidence = operation_evidence if isinstance(operation_evidence, dict) else {}
            operation_pointer = target.get("source_pointer")
            operation_pointer = operation_pointer if isinstance(operation_pointer, dict) else {}
            target_digest = str(
                target.get("source_sha256")
                or target.get("projection_source_sha256")
                or operation_pointer.get("source_sha256") or ""
            )
            target_span = target.get("line_range")
            target_span = target_span if isinstance(target_span, dict) else {}
            if (
                operation_evidence.get("state") == "hash_verified_current_python"
                and operation_evidence.get("source_sha256") == target_digest
                and operation_evidence.get("line_range") == target_span
            ):
                operation_hits = sorted(set(operation_hits) | {
                    str(label) for label in (operation_evidence.get("matched_requirements") or [])
                    if str(label) in requirements
                })
            source_action_hits = sorted(
                label for label, aliases in functional_action_groups
                if (
                    any(
                        label in requirements
                        and supported_behavior({label: requirements[label]}, [terms])
                        for terms in call_terms
                    )
                    if label in requirements else
                    any(
                        aliases & terms
                        and (label not in {"add", "update", "remove", "create", "fix"} or len(terms) > 1)
                        for terms in call_terms
                    )
                )
            )
            supported_action_hits = set(functional_action_hits) | set(source_action_hits)
            missing_required_actions = sorted(
                set(str(value).casefold() for value in (query_roles.get("actions") or []))
                - supported_action_hits
            )
            functional_subject_hits = sorted(
                label
                for label, aliases in functional_subject_groups
                if aliases.intersection(callable_subject_terms)
            )
            functional_hits = sorted(
                label
                for label, aliases in groups
                if label in functional_anchors and (
                    aliases.intersection(matched_set)
                    or label in supported_action_hits
                )
            )
            matched_concepts = {str(label).casefold() for label in matched}
            missing_compound_concepts = sorted(
                required_compound_concepts - matched_concepts
            )
            return {
                "matched": matched,
                "unmatched": unmatched,
                "functional_hits": functional_hits,
                "functional_action_hits": functional_action_hits,
                "missing_required_actions": missing_required_actions,
                "functional_subject_hits": functional_subject_hits,
                "missing_compound_concepts": missing_compound_concepts,
                "operation_hits": operation_hits,
                "excluded_subject_hits": sorted(symbol_terms & excluded_subjects),
                **({"source_action_hits": source_action_hits}
                   if source_action_hits else {}),
            }

        def has_registered_entrypoint_anchor(routes: list[Dict[str, Any]]) -> bool:
            for route in routes:
                nodes = route.get("nodes")
                if not isinstance(nodes, list):
                    continue
                by_id = {
                    str(node.get("node_id") or ""): node
                    for node in nodes if isinstance(node, dict)
                }
                anchors = route.get("registered_entrypoint_anchors")
                if not isinstance(anchors, list):
                    continue
                for anchor in anchors:
                    if not isinstance(anchor, dict) or anchor.get("state") != "verified_current_graph_entrypoint":
                        continue
                    node_id = str(anchor.get("node_id") or "")
                    node = by_id.get(node_id)
                    if not node or node.get("source_currentness") != "verified_current_graph_source":
                        continue
                    span = node.get("source_range") or node.get("line_range") or {}
                    relative = str(node.get("source_relative_path") or node.get("source_file") or "").replace("\\", "/")
                    if (anchor.get("source_relative_path") == relative
                            and anchor.get("source_range") == span
                            and anchor.get("source_sha256") == node.get("current_source_sha256")
                            and re.fullmatch(r"[0-9a-f]{64}", str(anchor.get("source_sha256") or ""))):
                        return True
            return False

        def binding(target: Dict[str, Any], node_id: str) -> Dict[str, Any]:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            value = target.get("source_binding") or evidence.get("source_binding")
            if not isinstance(value, dict):
                provenance = evidence.get("source_provenance")
                provenance = provenance if isinstance(provenance, dict) else {}
                objects = provenance.get("source_objects")
                source_obj = objects.get(node_id) if isinstance(objects, dict) else None
                value = source_obj.get("source_binding") if isinstance(source_obj, dict) else None
            if not isinstance(value, dict):
                return {"state": "not_reported"}
            keys = ["state", "group_id", "shadowed_by", "evidence_basis", "independent_reference_state"]
            if value.get("state") in {"shadowed", "uncertain"}:
                keys.extend(("definition_index", "definition_count"))
            return {key: value[key] for key in keys if key in value}

        def own_routes(target: Dict[str, Any], node_id: str) -> list[Dict[str, Any]]:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            wiring = evidence.get("candidate_wiring")
            wiring = wiring if isinstance(wiring, dict) else {}
            incoming = wiring.get("incoming_edge_fallback")
            incoming = incoming if isinstance(incoming, dict) else {}
            static = evidence.get("static_graph_evidence")
            static = static if isinstance(static, dict) else {}
            target_graph_id = _candidate_graph_node_identity(target, node_id)
            if (
                target_graph_id == node_id
                and static.get("graph_node_id") == node_id
            ):
                target_graph_id = node_id
            candidate_loc = location(target, node_id)
            candidate_root = str(candidate_loc.get("workspace_root") or "")
            candidate_path = str(candidate_loc.get("absolute_path") or "")
            candidate_hash = str(candidate_loc.get("sha256") or "")
            candidate_range = candidate_loc.get("range")
            if (not candidate_root or not scope_root or not candidate_path
                    or not candidate_hash or not isinstance(candidate_range, dict)
                    or not candidate_range.get("start") or not candidate_range.get("end")):
                return []
            try:
                candidate_root_path = Path(candidate_root).expanduser().resolve()
                if candidate_root_path != Path(scope_root).expanduser().resolve():
                    return []
                candidate_relative = Path(candidate_path).resolve().relative_to(candidate_root_path).as_posix()
            except (OSError, RuntimeError, ValueError):
                return []
            result = []
            seen = set()
            execution_types = {
                "method_call", "callback_execution", "signal_slot",
                "signal_dispatch", "callback_dispatch", "dialog_launch",
                "subprocess_launch", "execution_chain", "dispatch_chain",
                "viewer_propagation", "overlay_propagation",
            }
            for owner in (wiring, incoming):
                for path in owner.get("paths", []) if isinstance(owner.get("paths"), list) else []:
                    if (not isinstance(path, dict)
                            or path.get("state") != "available_static_possible_wiring"
                            or path.get("route_direction") not in {
                                "source_to_candidate", "producer_to_candidate",
                            }):
                        continue
                    nodes, edges, node_ids = path.get("nodes"), path.get("edges"), path.get("node_ids")
                    if (not isinstance(nodes, list) or len(nodes) < 2
                            or not isinstance(edges, list) or len(edges) != len(nodes) - 1
                            or not isinstance(node_ids, list)
                            or node_ids != [str(item.get("node_id") or "") for item in nodes]
                            or len(set(node_ids)) != len(node_ids)
                            or str(path.get("path_source_node_id") or "") != node_ids[0]
                            or str(path.get("path_target_node_id") or "") != target_graph_id):
                        continue
                    valid = True
                    for node in nodes:
                        if not isinstance(node, dict):
                            valid = False
                            break
                        node_root = str(node.get("workspace_root") or "")
                        relative = str(node.get("source_relative_path") or node.get("source_file") or "").replace("\\", "/")
                        if set(_candidate_path_roles(relative)).intersection({
                            "backup_path", "history_snapshot_path", "migration_copy_path",
                            "next_variant_path", "test_evidence", "example_path",
                        }):
                            valid = False
                            break
                        span = node.get("source_range") or node.get("line_range") or {}
                        current_hash = str(node.get("current_source_sha256") or "")
                        graph_hash = str(node.get("graph_source_sha256") or node.get("source_sha256") or "")
                        try:
                            if Path(node_root).expanduser().resolve() != candidate_root_path:
                                valid = False
                            resolved = (candidate_root_path / relative).resolve()
                            resolved.relative_to(candidate_root_path)
                            canonical_relative = resolved.relative_to(candidate_root_path).as_posix()
                        except (OSError, RuntimeError, ValueError):
                            valid = False
                            break
                        if (not relative or relative != canonical_relative
                                or not isinstance(span, dict)
                                or not isinstance(span.get("start"), int) or isinstance(span.get("start"), bool)
                                or not isinstance(span.get("end"), int) or isinstance(span.get("end"), bool)
                                or span["start"] < 1 or span["end"] < span["start"]
                                or not re.fullmatch(r"[0-9a-f]{64}", current_hash)
                                or current_hash != graph_hash
                                or node.get("source_currentness") != "verified_current_graph_source"):
                            valid = False
                            break
                    if not valid:
                        continue
                    target_node = nodes[-1]
                    target_span = target_node.get("source_range") or target_node.get("line_range") or {}
                    target_relative = str(target_node.get("source_relative_path") or target_node.get("source_file") or "").replace("\\", "/")
                    if (target_relative != candidate_relative or target_span != candidate_range
                            or str(target_node.get("current_source_sha256") or "") != candidate_hash):
                        continue
                    has_executable_edge = False
                    for edge_index, edge in enumerate(edges):
                        if not isinstance(edge, dict):
                            valid = False
                            break
                        edge_type = str(edge.get("edge_type") or edge.get("type") or "").casefold()
                        metadata = edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {}
                        callsite = edge.get("callsite_line") or metadata.get("callsite_line") or metadata.get("line")
                        source_id = str(edge.get("source_node_id") or edge.get("source") or "")
                        target_id = str(edge.get("target_node_id") or edge.get("target") or "")
                        direction = str(edge.get("direction") or "")
                        source_node = nodes[edge_index]
                        source_relative = str(source_node.get("source_relative_path") or source_node.get("source_file") or "").replace("\\", "/")
                        source_span = source_node.get("source_range") or source_node.get("line_range") or {}
                        declared_callsite_file = str(metadata.get("callsite_file") or "").replace("\\", "/")
                        # AST graph edges may omit a duplicate callsite file;
                        # their exact source node already supplies the file,
                        # range, current hash and source identity validated above.
                        callsite_file = declared_callsite_file or source_relative
                        if (source_id != node_ids[edge_index] or target_id != node_ids[edge_index + 1]
                                or direction not in {"directed", "source_to_target"}
                                or edge_type not in execution_types
                                or not isinstance(callsite, int) or isinstance(callsite, bool) or callsite < 1
                                or not isinstance(source_span, dict)
                                or callsite < source_span.get("start", 1)
                                or callsite > source_span.get("end", 0)
                                or callsite_file != source_relative):
                            valid = False
                            break
                        try:
                            resolved_callsite = (candidate_root_path / callsite_file).resolve()
                            resolved_callsite.relative_to(candidate_root_path)
                        except (OSError, RuntimeError, ValueError):
                            valid = False
                            break
                        has_executable_edge = True
                    identity = tuple(node_ids)
                    if valid and has_executable_edge and identity not in seen:
                        seen.add(identity)
                        result.append(path)
            return result

        def has_topology_only_route(target: Dict[str, Any]) -> bool:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            wiring = evidence.get("candidate_wiring")
            wiring = wiring if isinstance(wiring, dict) else {}
            incoming = wiring.get("incoming_edge_fallback")
            incoming = incoming if isinstance(incoming, dict) else {}
            execution_types = {
                "method_call", "callback_execution", "signal_slot",
                "signal_dispatch", "callback_dispatch", "dialog_launch",
                "subprocess_launch", "execution_chain", "dispatch_chain",
                "viewer_propagation", "overlay_propagation",
            }
            has_edges = False
            has_executable_edge = False
            for owner in (wiring, incoming):
                for path in owner.get("paths", []) if isinstance(owner.get("paths"), list) else []:
                    edges = path.get("edges") if isinstance(path, dict) else None
                    if not isinstance(edges, list) or not edges:
                        continue
                    has_edges = True
                    for edge in edges:
                        if not isinstance(edge, dict):
                            continue
                        edge_type = str(edge.get("edge_type") or edge.get("type") or "").casefold()
                        metadata = edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {}
                        if edge_type in execution_types and (edge.get("callsite_line") or metadata.get("callsite_line")):
                            has_executable_edge = True
            return has_edges and not has_executable_edge

        prepared = []
        weak = []
        ranked_offset_by_id = {
            node_id: offset
            for offset, (_target, node_id, _collection) in enumerate(ranked)
            if node_id
        }
        behavioral = []
        for target, node_id, collection in ranked:
            if not node_id:
                continue
            roles = list(target.get("candidate_roles") or _candidate_path_roles(target.get("file") or target.get("probable_file") or ""))
            if scope_role == "branch_or_test_child" and not roles:
                roles.append("branch_or_test_child")
            if "test_evidence" in roles or target.get("candidate_role") == "test_evidence":
                if len(behavioral) < 3:
                    behavioral.append({"candidate_id": node_id, "detail_ref": {**projection_ref, "candidate_id": node_id}})
                continue
            loc = location(target, node_id)
            if loc.get("workspace_root") and _is_nested_workspace_copy(
                loc["workspace_root"], loc.get("absolute_path"),
            ):
                roles.append("nested_workspace_copy")
            candidate_scope_role = scope_role
            if loc.get("workspace_root") and scope_root:
                try:
                    candidate_root = Path(str(loc["workspace_root"])).expanduser().resolve()
                    requested_root = Path(scope_root).expanduser().resolve()
                    if candidate_root != requested_root:
                        candidate_scope_role = "parent_workspace" if candidate_root == requested_root.parent else "other_workspace"
                except (OSError, RuntimeError, ValueError):
                    candidate_scope_role = "unknown_scope"
            routes = own_routes(target, node_id)
            matched = coverage(target, node_id, routes)
            exact = exact_match(target)
            action_object_supported = bool(matched["operation_hits"])
            explicit_behavior_missing = bool(requirements and not action_object_supported)
            excluded_behavior = bool(matched["excluded_subject_hits"])
            unsupported_query_action = bool(
                functional_action_groups
                and not (
                    matched.get("functional_action_hits")
                    or matched.get("source_action_hits")
                )
                and not exact
            )
            # In a trace, a named caller and a named callee phrase can
            # ground a direct static branch without matching the other branch.
            named_direct_callee = bool(_requested_trace_callers(
                query, explicit, str(target.get("probable_method") or ""), exact, routes,
            ))
            weak_grounding = bool(
                not exact and not named_direct_callee and (
                    (requires_functional_grounding and not matched["functional_hits"])
                    or (len(groups) >= 2 and len(matched["matched"]) == 1 and matched["unmatched"])
                    or matched["missing_compound_concepts"]
                )
            )
            if action_object_supported:
                unsupported_query_action = False
                matched["missing_required_actions"] = []
            weak_grounding = weak_grounding or explicit_behavior_missing or excluded_behavior
            evidence = _compact_candidate_evidence(target, collection)
            bind = binding(target, node_id)
            entrypoint_anchor = has_registered_entrypoint_anchor(routes)
            topology_only_route = has_topology_only_route(target)
            physical_current = evidence.get("physical_identity") == "verified_current"
            source_binding_state = str(bind.get("state") or "not_reported")
            non_primary_path = bool(set(roles).intersection({
                "backup_path", "history_snapshot_path", "migration_copy_path",
                "next_variant_path", "test_evidence", "example_path",
                "nested_workspace_copy",
            }))
            primary = (
                physical_current and bool(routes)
                and source_binding_state not in {"shadowed", "uncertain"}
                and not weak_grounding and not unsupported_query_action and not non_primary_path
                and not (matched["missing_required_actions"] and not exact)
            )
            provisional = (
                physical_current and bool(routes) and not primary and not weak_grounding
                and not unsupported_query_action and not non_primary_path
            )
            tier = "primary" if primary else "provisional" if provisional else "advisory"
            score = _candidate_evidence_score(target)
            symbol = ".".join(part for part in (str(target.get("probable_class") or target.get("class_name") or ""), str(target.get("probable_method") or target.get("method_name") or "")) if part) or str(target.get("resolved_symbol") or target.get("symbol_name") or "unresolved symbol")
            relative_path = str(target.get("source_relative_path") or (target.get("source_pointer") or {}).get("file") or target.get("file") or target.get("probable_file") or "").replace("\\", "/")
            item = {
                "candidate_id": node_id,
                "tier": tier,
                "source": {
                    "absolute_path": loc["absolute_path"],
                    "range": loc["range"],
                    "sha256": loc["sha256"],
                    **({"historical_range_hint": loc["historical_range_hint"]}
                       if isinstance(loc.get("historical_range_hint"), dict) else {}),
                },
                "_scope_root": str(loc.get("workspace_root") or ""),
                "_relative_path": relative_path,
                "_dominance_scope": (
                    str(loc.get("workspace_root") or ""),
                    str(loc.get("absolute_path") or "").replace("\\", "/").casefold(),
                    candidate_scope_role,
                ),
                "symbol": symbol,
                "role": candidate_scope_role,
                "score": None if not math.isfinite(score) else score,
                "term_coverage": matched,
                "_missing_required_action_support": bool(
                    matched["missing_required_actions"] and not exact
                ),
                "production_reachability": (
                    "registered_entrypoint_static_route"
                    if entrypoint_anchor else "not_established"
                ),
                "evidence": {
                    "physical": evidence.get("physical_identity"),
                    "topology": evidence.get("static_topology"),
                    "topology_correlation": _candidate_static_topology_states(target)[1],
                    "static_wiring": (
                        "available_static_possible_wiring" if routes else "not_established"
                    ),
                    "runtime": evidence.get("runtime_observation"),
                    "history": evidence.get("historical_evidence"),
                    "verification": evidence.get("independent_verification"),
                    "conflicts": evidence.get("contradictions"),
                    "causality": evidence.get("causality"),
                },
                "source_binding": bind,
                "wiring": f"static_route:{len(routes)};runtime:unknown" if routes else "topology_only_no_call_or_activation;runtime:unknown" if topology_only_route else "no_verified_route;runtime:unknown",
                "_routes": routes,
                "_entrypoint_anchor": entrypoint_anchor,
                "_physical_current": physical_current,
                "_functional_relevant": bool(exact or matched["functional_hits"]),
                "_named_direct_callee": named_direct_callee,
            }
            # Keep one bounded, candidate-specific history pointer for the
            # human projection. These associations remain reports/references;
            # they never affect locality ranking or assert causality.
            bound_history = target.get("candidate_bound_evidence", {})
            bound_history = bound_history if isinstance(bound_history, dict) else {}
            bound_history = bound_history.get("historical_evidence", {})
            bound_history = bound_history if isinstance(bound_history, dict) else {}
            associations = bound_history.get("inferred_episode_associations", [])
            read_rows = []
            if isinstance(associations, list):
                for association in associations:
                    if not isinstance(association, dict) or not association.get("episode_id"):
                        continue
                    pointers = association.get("source_pointers")
                    pointers = pointers if isinstance(pointers, list) else []
                    user_pointer = next((
                        pointer for pointer in pointers
                        if isinstance(pointer, dict)
                        and pointer.get("role") == "user"
                        and pointer.get("thread_id")
                        and pointer.get("message_id")
                        and (pointer.get("text_sha256") or pointer.get("sha256"))
                    ), None)
                    if user_pointer is None:
                        continue
                    read_row = {
                        "episode_id": str(association["episode_id"])[:96],
                        "association_type": str(association.get("association_type") or "unknown")[:64],
                        "association_state": str(association.get("association_state") or "unknown")[:48],
                        "reported_outcome": str(association.get("reported_outcome") or "association_only")[:64],
                        "outcome_scope": str(association.get("outcome_scope") or "unknown")[:96],
                        "source_pointer": {
                            key: str(user_pointer[key])[:128]
                            for key in ("thread_id", "turn_id", "message_id", "text_sha256", "sha256")
                            if user_pointer.get(key)
                        },
                        "identity": str(association.get("identity") or "not_established")[:64],
                        "implementation_causality": str(association.get("implementation_causality") or "not_established")[:64],
                        "independent_verification": str(association.get("independent_verification") or "not_established")[:64],
                        "uncertainty": str(association.get("uncertainty") or "Association is not proof of an edit or outcome.")[:280],
                    }
                    typed_events = association.get("typed_evidence_events", [])
                    typed_events = typed_events if isinstance(typed_events, list) else []
                    if typed_events:
                        evidence = typed_events[0]
                        if isinstance(evidence, dict):
                            pointer = evidence.get("source_pointer")
                            pointer = pointer if isinstance(pointer, dict) else {}
                            read_row["typed_evidence_events"] = [{
                                "event_id": str(evidence.get("event_id") or "")[:80],
                                "event_type": str(evidence.get("event_type") or "")[:40],
                                "source_reported_label": str(
                                    evidence.get("source_reported_label") or "unknown"
                                )[:48],
                                "exact_pairing": evidence.get("exact_pairing", {}),
                                "source_pointer": {
                                    key: pointer[key]
                                    for key in ("file", "line", "event_hash")
                                    if pointer.get(key) is not None
                                },
                                "candidate_binding": "unbound",
                                "implementation_causality": "not_established",
                                "independent_verification": "not_established",
                                "establishes_functional_success": False,
                            }]
                    read_rows.append(read_row)
                    if len(read_rows) >= 1:
                        break
            if not read_rows:
                exact_episodes = bound_history.get("episodes", [])
                if isinstance(exact_episodes, list):
                    for episode in exact_episodes:
                        if not isinstance(episode, dict):
                            continue
                        typed_events = episode.get("typed_evidence_events", [])
                        typed_events = typed_events if isinstance(typed_events, list) else []
                        reactions = episode.get("reaction_signals", [])
                        reactions = reactions if isinstance(reactions, list) else []
                        if not typed_events and not reactions:
                            continue
                        pointers = episode.get("source_pointers", [])
                        pointers = pointers if isinstance(pointers, list) else []
                        user_pointer = next((
                            pointer for pointer in pointers
                            if isinstance(pointer, dict)
                            and pointer.get("role") == "user"
                            and pointer.get("thread_id")
                            and pointer.get("message_id")
                            and (pointer.get("text_sha256") or pointer.get("sha256"))
                        ), None)
                        if user_pointer is None:
                            continue
                        causality_assessment = episode.get("causality_assessment")
                        causality_assessment = (
                            causality_assessment
                            if isinstance(causality_assessment, dict) else {}
                        )
                        read_row = {
                            "episode_id": str(episode.get("episode_id") or "")[:96],
                            "association_type": "exact_candidate_object_marker",
                            "association_state": "candidate_identity_attributed",
                            "reported_outcome": str(
                                causality_assessment.get("state", "association_only")
                            )[:64],
                            "outcome_scope": "exact_prompt_completion_pair",
                            "source_pointer": {
                                key: str(user_pointer[key])[:128]
                                for key in (
                                    "thread_id", "turn_id", "message_id",
                                    "text_sha256", "sha256",
                                )
                                if user_pointer.get(key)
                            },
                            "identity": "explicit_candidate_id_marker",
                            "implementation_causality": "not_established",
                            "independent_verification": "not_established",
                            "uncertainty": (
                                "The final assistant marker identifies this PECS candidate "
                                "for the exact interaction; it does not prove a code change, "
                                "causal outcome, or independently verified behavior."
                            ),
                        }
                        if typed_events and isinstance(typed_events[0], dict):
                            read_row["typed_evidence_events"] = typed_events[:1]
                        read_rows.append(read_row)
                        break
            if read_rows:
                item["history_reads"] = read_rows
            if roles:
                item["path_role"] = roles
            prepared.append(item)
            if tier == "advisory":
                advisory_reason = (
                    "explicit_subject_exclusion" if excluded_behavior
                    else "requested_operation_not_supported" if unsupported_query_action
                    else "requested_operation_not_supported" if explicit_behavior_missing
                    else "weak_query_term_overlap" if weak_grounding
                    else "non_primary_path_role" if non_primary_path
                    else "wiring_not_established" if not routes
                    else "current_source_not_established"
                )
                weak.append({"candidate_id": node_id, "reason": advisory_reason, "matched": matched["matched"], "unmatched": matched["unmatched"], "detail_id": node_id, "detail_ref": {**projection_ref, "candidate_id": node_id}})

        # Same-symbol physical copies are ambiguous without a current graph
        # entrypoint anchor that distinguishes one exact copy. Keep every copy
        # and its own route evidence; this is source-level reachability only.
        copy_groups: Dict[tuple[str, str], list[Dict[str, Any]]] = {}
        for item in prepared:
            if (item.get("_physical_current") and item.get("_functional_relevant")
                    and item["tier"] in {"primary", "provisional"}):
                key = (str(item.get("_scope_root") or ""), item["symbol"].casefold())
                copy_groups.setdefault(key, []).append(item)
        for copies in copy_groups.values():
            physical_paths = {str(item.get("source", {}).get("absolute_path") or "") for item in copies}
            if len(physical_paths) < 2:
                continue
            anchored = [item for item in copies if item.get("_entrypoint_anchor")]
            for item in copies:
                if anchored and item in anchored:
                    continue
                item["tier"] = "provisional"
                item["production_reachability"] = (
                    "ambiguous_same_symbol_copies" if not anchored
                    else "another_copy_has_registered_entrypoint_anchor"
                )
            for item in anchored:
                if not item.get("_missing_required_action_support"):
                    item["tier"] = "primary"
                    item["production_reachability"] = "registered_entrypoint_static_route"

        # A shared caller/route does not make siblings equally relevant. When a
        # current candidate strictly covers another candidate's query concepts
        # without losing any, retain the narrower sibling as advisory rather
        # than presenting it as an equally supported implementation locality.
        dominated_ids = set()
        dominance_reasons = {}
        for candidate in prepared:
            if candidate["tier"] not in {"primary", "provisional"}:
                continue
            candidate_terms = set(candidate["term_coverage"]["matched"])
            candidate_score = candidate.get("score")
            for other in prepared:
                if other is candidate or other["tier"] not in {"primary", "provisional"}:
                    continue
                other_terms = set(other["term_coverage"]["matched"])
                other_score = other.get("score")
                if (
                    candidate.get("_dominance_scope") == other.get("_dominance_scope")
                    and
                    candidate_terms > other_terms
                    and set(other["term_coverage"]["operation_hits"]) <= set(candidate["term_coverage"]["operation_hits"])
                    and (candidate_score is None or other_score is None
                         or candidate_score >= other_score)
                ):
                    dominated_ids.add(other["candidate_id"])
                    dominance_reasons[other["candidate_id"]] = other

        if dominated_ids:
            prepared = [
                item for item in prepared
                if item["candidate_id"] not in dominated_ids
            ]
            weak.extend({
                "candidate_id": node_id,
                "reason": "dominated_query_concept_coverage",
                "matched": item["term_coverage"]["matched"],
                "unmatched": item["term_coverage"]["unmatched"],
                "detail_id": node_id,
                "detail_ref": {**projection_ref, "candidate_id": node_id},
            } for node_id, item in dominance_reasons.items())

        prepared_by_id = {item["candidate_id"]: item for item in prepared}
        weak_ids = {item["candidate_id"] for item in weak}
        primaries = [item for item in prepared if item["tier"] == "primary"]
        redundant_copies: list[Dict[str, Any]] = []
        weak_ids = {item["candidate_id"] for item in weak}
        strong_pool = [
            item for item in prepared
            if item["tier"] in {"primary", "provisional"}
            and item not in redundant_copies
        ]
        # The bounded source-manifest reservation identifies one component
        # definition only after exact current AST and same-scope route checks.
        # Let that already-validated definition lead an ownership lookup only
        # while it remains a current, wired primary candidate in this card.
        reserved_component_id = ""
        if query_requests_component_ownership(query):
            manifest_summary = ordinary.get("source_candidate_manifest_summary")
            manifest_summary = manifest_summary if isinstance(manifest_summary, dict) else {}
            requested_id = str(
                manifest_summary.get("component_definition_slot_reserved") or ""
            )
            target_by_id = {candidate_id: target for target, candidate_id, _kind in ranked}
            reserved_target = target_by_id.get(requested_id)
            reserved_row = next((
                item for item in strong_pool
                if item.get("candidate_id") == requested_id
                and item.get("tier") == "primary"
                and item.get("_physical_current") is True
                and bool(item.get("_routes"))
            ), None)
            if (
                reserved_row is not None
                and isinstance(reserved_target, dict)
                and reserved_target.get("ownership_component_ast_verified") is True
                and str(reserved_target.get("node_type") or "").casefold() == "class"
                and bool(reserved_target.get("probable_class") or reserved_target.get("class_name"))
                and not str(
                    reserved_target.get("probable_method")
                    or reserved_target.get("method_name") or ""
                )
                and _candidate_has_static_route(reserved_target, requested_id)
            ):
                reserved_component_id = requested_id

        # A current, wired route takes precedence over equally lexical source
        # copies. The single reserved ownership component leads only when it
        # passed the checks above; other ties keep deterministic source order.
        strong_pool.sort(key=lambda item: (
            -int(bool(reserved_component_id)
                 and item.get("candidate_id") == reserved_component_id),
            # A route that happens to contain the requested verb is not enough
            # to outrank a callable that also matches the requested object.
            # Keep action/object support together at the front of the existing
            # evidence order; static caller actions remain useful corroboration
            # after the callable's own query-grounded evidence.
            -len(item["term_coverage"].get("operation_hits") or []),
            -len(item["term_coverage"].get("functional_action_hits") or []),
            -len(item["term_coverage"].get("functional_subject_hits") or []),
            item["tier"] != "primary",
            -float(item.get("score") or 0.0),
            -len(item["term_coverage"].get("source_action_hits") or []),
            ranked_offset_by_id.get(item["candidate_id"], 10**9),
        ))
        strong = _contextual_operation_diverse_prefix(
            strong_pool, requirements, 3,
        )
        # When the trace names sibling callees, reserve space for distinct
        # verified destinations before repeating a physical copy of one.
        # Keep the source ordering and scores for all displayed candidates.
        if not requirements:
            trace_destinations = {}
            for item in strong_pool:
                if item.get("_named_direct_callee"):
                    trace_destinations.setdefault(item["symbol"].casefold(), item)
            for symbol, destination in trace_destinations.items():
                if any(item["symbol"].casefold() == symbol for item in strong):
                    continue
                copies = {}
                for item in strong:
                    if item.get("_named_direct_callee"):
                        copies.setdefault(item["symbol"].casefold(), []).append(item)
                duplicate = next((
                    item for item in reversed(strong)
                    if len(copies.get(item["symbol"].casefold(), ())) > 1
                ), None)
                if duplicate is None:
                    break
                strong.remove(duplicate)
                strong.append(destination)
            if trace_destinations:
                display_ids = {item["candidate_id"] for item in strong}
                strong = [item for item in strong_pool if item["candidate_id"] in display_ids]
        shown_ids = {item["candidate_id"] for item in strong}
        weak_ids.update(
            node_id for node_id, item in prepared_by_id.items()
            if item["tier"] == "advisory"
        )
        weak_ids.update(dominated_ids)
        weak_ids.difference_update(shown_ids)
        advisory_reason_counts: Dict[str, int] = {}
        for node_id in sorted(weak_ids):
            item = next((entry for entry in weak if entry["candidate_id"] == node_id), None)
            reason = str(
                item.get("reason") if item else
                "dominated_query_concept_coverage" if node_id in dominated_ids else
                "current_source_not_established"
            )
            advisory_reason_counts[reason] = advisory_reason_counts.get(reason, 0) + 1
        advisory_total = len(weak_ids)
        advisory_reason_rows = [
            {"reason": reason, "count": count}
            for reason, count in sorted(advisory_reason_counts.items())
        ]
        route_sources = {item["candidate_id"]: item["_routes"] for item in strong}
        for item in strong:
            item.pop("_routes", None)
            item.pop("_dominance_scope", None)
            item.pop("_entrypoint_anchor", None)
            item.pop("_physical_current", None)
            item.pop("_functional_relevant", None)
            item.pop("_named_direct_callee", None)
            item.pop("_missing_required_action_support", None)

        # Render only complete, current, directed paths from each candidate's
        # own evidence. Path nodes retain their own physical copy paths.
        node_labels: Dict[str, str] = {}
        mermaid_ids_by_node_id: Dict[str, str] = {}
        arrows: list[str] = []
        node_counter = 0
        omitted_routes = 0
        verified_route_summaries: Dict[str, list[Dict[str, Any]]] = {}
        def named_direct_route(route: Dict[str, Any]) -> bool:
            nodes = route["nodes"]
            if len(nodes) != 2:
                return False
            caller = nodes[0]
            name = caller.get("qualified_name") or ".".join(
                str(caller.get(key) or "") for key in ("class_name", "method_name")
            )
            return str(name).casefold() in explicit

        # Allocate a short route to each candidate before spending the
        # shared graph budget on alternative paths to the same candidate.
        route_pairs = []
        for item in strong:
            routes = sorted(
                route_sources.get(item["candidate_id"], []),
                key=lambda route: (not named_direct_route(route), len(route["nodes"])),
            )
            route_pairs.extend((index, item, route) for index, route in enumerate(routes))
        route_pairs.sort(key=lambda pair: (not named_direct_route(pair[2]), pair[0]))
        for _, item, route in route_pairs:
            nodes, edges = route.get("nodes", []), route.get("edges", [])
            if len(node_labels) + len(nodes) > 10 or len(arrows) + len(edges) > 10:
                omitted_routes += 1
                continue
            id_map = {}
            for node in nodes:
                node_id = str(node.get("node_id") or "")
                if node_id in mermaid_ids_by_node_id:
                    id_map[node_id] = mermaid_ids_by_node_id[node_id]
                    continue
                loc = location(node, node_id)
                span = node.get("source_range") or node.get("line_range") or {}
                name = str(
                    node.get("qualified_name") or node.get("canonical_name")
                    or node.get("symbol_name") or node.get("method_name")
                    or node.get("function_name")
                    or node_id.split(":", 1)[-1].rsplit(".", 1)[-1]
                )
                bind = binding(node, node_id)
                suffix = f" [{bind['state']}]" if bind.get("state") in {"effective", "shadowed", "uncertain", "single_definition"} else ""
                mermaid_id = f"n{node_counter}"
                node_counter += 1
                id_map[node_id] = mermaid_id
                mermaid_ids_by_node_id[node_id] = mermaid_id
                node_labels[mermaid_id] = f"{loc['absolute_path']}:{span.get('start')}-{span.get('end')} :: {name}{suffix}"
            edge_lines = []
            for edge in edges:
                source_id = str(edge.get("source_node_id") or edge.get("source") or "")
                target_id = str(edge.get("target_node_id") or edge.get("target") or "")
                if source_id not in id_map or target_id not in id_map:
                    edge_lines = []
                    break
                metadata = edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {}
                callsite = edge.get("callsite_line") or metadata.get("callsite_line")
                label = str(edge.get("edge_type") or edge.get("type") or "edge")
                if callsite:
                    source_node = next((node for node in nodes if str(node.get("node_id") or "") == source_id), {})
                    source_rel = str(source_node.get("source_relative_path") or source_node.get("source_file") or "").replace("\\", "/")
                    label += f" @ call {callsite} {source_rel}:{callsite}"
                edge_lines.append(f"  {id_map[source_id]} -->|{html.escape(label, quote=True)}| {id_map[target_id]}")
            if edge_lines:
                arrows.extend(edge_lines)
                if include_verified_routes:
                    route_nodes = []
                    for node in nodes:
                        node_id = str(node.get("node_id") or "")
                        loc = location(node, node_id)
                        span = node.get("source_range") or node.get("line_range") or {}
                        route_symbol = str(
                            node.get("qualified_name") or node.get("canonical_name")
                            or node.get("symbol_name") or node.get("method_name")
                            or node.get("function_name") or node.get("node_id") or ""
                        )
                        if route_symbol.startswith("PECS_ID:"):
                            route_symbol = route_symbol.split(":", 1)[1].rsplit(".", 1)[-1]
                        route_nodes.append({
                            "node_id": node_id,
                            "path": loc["absolute_path"],
                            "range": {"start": span.get("start"), "end": span.get("end")},
                            "symbol": route_symbol,
                        })
                    route_edges = []
                    for edge_index, edge in enumerate(edges):
                        metadata = edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {}
                        source_node = nodes[edge_index]
                        source_location = location(source_node, str(source_node.get("node_id") or ""))
                        callsite = edge.get("callsite_line") or metadata.get("callsite_line")
                        callsite_file = str(metadata.get("callsite_file") or source_node.get("source_relative_path") or source_node.get("source_file") or "").replace("\\", "/")
                        absolute_callsite = str(Path(str(source_location.get("workspace_root") or "")) / callsite_file) if callsite_file else ""
                        route_edges.append({
                            "type": str(edge.get("edge_type") or edge.get("type") or "edge"),
                            "from_node_id": route_nodes[edge_index]["node_id"],
                            "to_node_id": route_nodes[edge_index + 1]["node_id"],
                            "callsite": f"{absolute_callsite}:{callsite}" if callsite and absolute_callsite else None,
                        })
                    verified_route_summaries.setdefault(item["candidate_id"], []).append({
                        "nodes": route_nodes,
                        "edges": route_edges,
                    })
            else:
                omitted_routes += 1

        locality = {key: assessment[key] for key in ("state", "acceptance_state", "authority", "best_relevance_score", "threshold", "structural_relevance_state") if key in assessment}
        if strong:
            # This bounded card has already revalidated current source and
            # candidate-bound static routes. Reflect that evidence in the
            # locality state even when the upstream generic correlation score
            # is below its diagnostic threshold; acceptance stays separate.
            locality.update(state="candidate", acceptance_state="not_established")
        elif requirements or excluded_subjects:
            locality.update(state="insufficient_locality", acceptance_state="not_established")
        runtime_targets = ordinary.get("runtime_targets")
        runtime_targets = runtime_targets if isinstance(runtime_targets, list) else []
        source_candidates = ordinary.get("source_candidates")
        source_candidates = source_candidates if isinstance(source_candidates, list) else []
        runtime_log_quality = _runtime_log_quality_from_targets(
            [*runtime_targets, *source_candidates]
        )
        progress_notes = []
        progress_event_count = 0
        progress_note_state = "unknown"
        history_workspace = str(service_workspace_root or scope_root or "").strip()
        nested_history_scope = (
            scope_role == "branch_or_test_child"
            or scope.get("relationship") == "nested_child"
        )
        parent_history = scope.get("parent_history")
        parent_history = parent_history if isinstance(parent_history, dict) else {}
        if nested_history_scope and parent_history.get("workspace"):
            history_workspace = str(parent_history["workspace"])
        if history_workspace:
            try:
                from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
                history_lookup = PECSProQueryAdapter(Path(history_workspace)).conversation_history_lookup(
                    query=query, limit=25,
                )
                progress_event_count = int(history_lookup.get("progress_event_count") or 0)
                progress_note_state = (
                    "available" if history_lookup.get("progress_notes") else
                    "no_query_match" if progress_event_count else
                    str(history_lookup.get("progress_note_state") or "no_progress_events_indexed")
                )
                for note in history_lookup.get("progress_notes", [])[:1]:
                    if not isinstance(note, dict):
                        continue
                    pointer = note.get("source_pointer")
                    pointer = pointer if isinstance(pointer, dict) else {}
                    if not pointer.get("event_id") or not pointer.get("artifact"):
                        continue
                    note_summary = " ".join(str(note.get("summary") or "").split())
                    if len(note_summary) > 240:
                        note_summary = (note_summary[:239].rsplit(" ", 1)[0].rstrip(" ,;:")
                                        or note_summary[:239].rstrip()) + "…"
                    progress_notes.append({
                        "event_id": str(note.get("event_id") or "")[:96],
                        "source": str(note.get("source") or "unknown")[:40],
                        "timestamp": note.get("timestamp"),
                        "relevance": note.get("relevance"),
                        "summary": note_summary,
                        "candidate_binding": str(note.get("candidate_binding") or "unbound")[:48],
                        "candidate_ids": [str(value)[:160] for value in note.get("candidate_ids", [])[:4]],
                        "outcome": "not_classified",
                        "implementation_causality": "not_established",
                        "independent_verification": "not_established",
                        "source_pointer": {
                            key: pointer[key]
                            for key in ("artifact", "event_id", "workspace_root", "source", "text_sha256", "pointer_basis")
                            if pointer.get(key)
                        },
                        "source_scope": "parent_workspace" if nested_history_scope else "workspace",
                    })
            except Exception:
                # Progress notes are optional; an unavailable history facet
                # must not fail otherwise valid current-locality projection.
                progress_notes = []
                progress_note_state = "unavailable"
        history_v2 = PECSServiceFacade.compact_locality_card_v2(
            ordinary, projection_id, service_workspace_root,
            include_history_cues=include_history_cues,
        ).get("history_evidence", {})
        history_v2 = history_v2 if isinstance(history_v2, dict) else {}
        low_relevance_unbound_omitted = 0
        history_index = {}
        if include_history_cues and history_workspace:
            try:
                from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
                history_index = PECSProQueryAdapter(
                    Path(history_workspace), no_write=True
                ).conversation_history_index
                history_index = history_index if isinstance(history_index, dict) else {}
            except Exception:
                history_index = {}

        def cited_history_metadata(pointer: Dict[str, Any]) -> Dict[str, Any]:
            """Resolve coverage/cap metadata only from the exact indexed message."""
            thread_id = str(pointer.get("thread_id") or "")
            message_id = str(pointer.get("message_id") or "")
            if not thread_id or not message_id or not history_index:
                return {}
            threads = history_index.get("threads")
            threads = threads if isinstance(threads, dict) else {}
            thread = threads.get(thread_id)
            if not isinstance(thread, dict):
                return {}
            events = thread.get("events")
            events = events if isinstance(events, list) else []
            matches = [event for event in events
                       if isinstance(event, dict)
                       and str(event.get("message_id") or "") == message_id]
            if len(matches) != 1:
                return {}
            event = matches[0]
            if (pointer.get("turn_id") and event.get("turn_id")
                    and str(pointer["turn_id"]) != str(event["turn_id"])):
                return {}
            expected_hash = str(pointer.get("text_sha256") or "")
            event_hash = str(event.get("sha256") or event.get("text_sha256") or "")
            if expected_hash and event_hash and expected_hash != event_hash:
                return {}
            if pointer.get("role") == "user" and event.get("role") != "user":
                return {}
            metadata = {}
            if thread.get("complete") is True:
                metadata["thread_coverage"] = "complete"
            elif thread.get("complete") is False:
                metadata["thread_coverage"] = "partial"
            if event.get("text_truncated") is True:
                metadata["text_truncated"] = True
                if event.get("text_hash_scope") == "retrieved_text":
                    metadata["text_hash_scope"] = "retrieved_text"
            elif event.get("source_text_sha256"):
                metadata["text_hash_scope"] = "source_text"
                metadata["source_text_sha256"] = str(event["source_text_sha256"])
            return metadata

        coverage_by_message: Dict[tuple[str, str], str] = {}
        episode_block = ordinary.get("conversation_episode_evidence")
        episode_block = episode_block if isinstance(episode_block, dict) else {}
        raw_episodes = episode_block.get("episodes")
        raw_episodes = raw_episodes if isinstance(raw_episodes, list) else []
        low_relevance_episode_ids = {
            str(episode.get("episode_id"))
            for episode in raw_episodes
            if isinstance(episode, dict)
            and episode.get("episode_id")
            and not _ordinary_history_relevance({
                "candidate_binding": episode.get("candidate_binding"),
                "query_similarity": (episode.get("pairing") or {}).get("query_similarity")
                if isinstance(episode.get("pairing"), dict) else None,
            })
        }
        raw_decision_history = scope.get("parent_history")
        raw_decision_history = raw_decision_history if isinstance(raw_decision_history, dict) else {}
        raw_decision_history = raw_decision_history.get("decision_history")
        raw_decision_history = raw_decision_history if isinstance(raw_decision_history, dict) else {}
        low_relevance_unbound_omitted = max(
            len(low_relevance_episode_ids),
            int(raw_decision_history.get("low_relevance_unbound_omitted") or 0),
        )
        for episode in episode_block.get("episodes", []):
            if not isinstance(episode, dict):
                continue
            for pointer in episode.get("source_pointers", []):
                if not isinstance(pointer, dict) or not pointer.get("message_id"):
                    continue
                coverage = pointer.get("thread_coverage")
                if coverage in {"complete", "partial"}:
                    coverage_by_message[(
                        str(pointer.get("thread_id") or ""),
                        str(pointer.get("message_id") or ""),
                    )] = coverage
        raw_parent_history = scope.get("parent_history")
        raw_parent_history = raw_parent_history if isinstance(raw_parent_history, dict) else {}
        decision_history = raw_parent_history.get("decision_history")
        decision_history = decision_history if isinstance(decision_history, dict) else {}
        for report in decision_history.get("reports", []):
            if not isinstance(report, dict):
                continue
            for pointer in report.get("source_pointers", []):
                if not isinstance(pointer, dict) or not pointer.get("message_id"):
                    continue
                coverage = pointer.get("thread_coverage")
                if coverage in {"complete", "partial"}:
                    coverage_by_message[(
                        str(pointer.get("thread_id") or ""),
                        str(pointer.get("message_id") or ""),
                    )] = coverage
        episodes = [{
            key: row[key]
            for key in ("episode_id", "reported_outcome", "subject_transition", "candidate_binding")
            if key in row
        } for row in history_v2.get("episodes", [])
            if isinstance(row, dict)
            and str(row.get("episode_id") or "") not in low_relevance_episode_ids
        ][:3]
        # Keep a small, citation-backed selector for low-relevance unbound
        # reports even though their content is omitted from the readable card.
        # This lets consumers request a deliberate drill-down without treating
        # the episode as locality evidence or copying its text into the card.
        included_episode_ids = {
            str(row.get("episode_id")) for row in episodes if row.get("episode_id")
        }
        omitted_selectors = []
        for report in decision_history.get("reports", []):
            if not isinstance(report, dict):
                continue
            episode_id = str(report.get("episode_id") or "")
            if not episode_id or episode_id in included_episode_ids:
                continue
            binding = report.get("candidate_binding")
            if isinstance(binding, str):
                binding = {"state": binding}
            if not _ordinary_history_relevance({
                "candidate_binding": binding,
                "query_similarity": report.get("query_similarity", report.get("relevance")),
            }):
                citation = report.get("citation")
                if not isinstance(citation, dict):
                    pointers = report.get("source_pointers")
                    pointers = pointers if isinstance(pointers, list) else []
                    citation = next((p for p in pointers if isinstance(p, dict)), {})
                selector = {
                    "episode_id": episode_id,
                    "availability": "drill_down_only_low_relevance",
                    "candidate_binding": "unbound",
                }
                similarity = report.get("query_similarity", report.get("relevance"))
                if (isinstance(similarity, (int, float))
                        and not isinstance(similarity, bool)
                        and math.isfinite(similarity)):
                    selector["query_similarity"] = similarity
                pointer = {
                    key: citation[key]
                    for key in ("thread_id", "turn_id", "message_id", "text_sha256")
                    if citation.get(key)
                }
                if pointer:
                    selector["source_pointer"] = pointer
                omitted_selectors.append(selector)
                included_episode_ids.add(episode_id)
                if len(omitted_selectors) >= 3:
                    break
        if len(omitted_selectors) < 3:
            for episode in raw_episodes:
                if not isinstance(episode, dict):
                    continue
                episode_id = str(episode.get("episode_id") or "")
                if (
                    not episode_id
                    or episode_id in included_episode_ids
                    or episode_id not in low_relevance_episode_ids
                ):
                    continue
                binding = episode.get("candidate_binding")
                pairing = episode.get("pairing")
                pairing = pairing if isinstance(pairing, dict) else {}
                similarity = pairing.get("query_similarity")
                if _ordinary_history_relevance({
                    "candidate_binding": binding,
                    "query_similarity": similarity,
                }):
                    continue
                pointer = episode.get("user_source_pointer")
                if not isinstance(pointer, dict):
                    source_pointers = episode.get("source_pointers")
                    source_pointers = source_pointers if isinstance(source_pointers, list) else []
                    pointer = next((
                        item for item in source_pointers
                        if isinstance(item, dict) and item.get("role") == "user"
                    ), {})
                selector = {
                    "episode_id": episode_id,
                    "availability": "drill_down_only_low_relevance",
                    "candidate_binding": "unbound",
                }
                if (isinstance(similarity, (int, float))
                        and not isinstance(similarity, bool)
                        and math.isfinite(similarity)):
                    selector["query_similarity"] = similarity
                pointer_citation = {
                    key: pointer[key]
                    for key in ("thread_id", "turn_id", "message_id", "text_sha256")
                    if isinstance(pointer, dict) and pointer.get(key)
                }
                if pointer_citation:
                    selector["source_pointer"] = pointer_citation
                omitted_selectors.append(selector)
                included_episode_ids.add(episode_id)
                if len(omitted_selectors) >= 3:
                    break
        # Keep low-relevance unbound records out of the episode evidence list;
        # their bounded, source-backed selectors are available only for an
        # explicit drill-down and are never presented as locality evidence.
        history = {"source_state": history_v2.get("source_state", "unknown"), "candidate_linkage": history_v2.get("candidate_linkage", "not_established"), "episodes": episodes, "verification": "source_reported_not_independently_verified", "causality": "not_established"}
        if omitted_selectors:
            history["detail_selectors"] = omitted_selectors
        if low_relevance_unbound_omitted:
            history["low_relevance_unbound_omitted"] = low_relevance_unbound_omitted
        coverage_summary = ordinary.get("conversation_history_coverage")
        coverage_summary = coverage_summary if isinstance(coverage_summary, dict) else {}
        if coverage_summary:
            history["coverage"] = {
                key: coverage_summary[key]
                for key in (
                    "source_state", "indexed_thread_count", "indexed_message_count",
                    "thread_coverage_summary",
                ) if key in coverage_summary
            }
        if progress_event_count or progress_notes:
            history["progress_note_state"] = progress_note_state
            history["progress_event_count"] = progress_event_count
        if progress_notes:
            history["progress_notes"] = progress_notes
        outcome_counts = history_v2.get("outcome_counts")
        if outcome_counts:
            history["outcome_counts"] = outcome_counts
        if history_v2.get("detail_ref") or episodes:
            history["detail_ref"] = {**projection_ref, "selector": "episode_id"}
        if include_history_cues and isinstance(history_v2.get("cues"), list):
            history["cues"] = [
                cue for cue in history_v2["cues"][:2]
                if not isinstance(cue, dict)
                or str(cue.get("episode_id") or "") not in low_relevance_episode_ids
            ]
            for cue in history["cues"]:
                if not isinstance(cue, dict):
                    continue
                pointer = cue.get("source_pointer")
                if not isinstance(pointer, dict):
                    continue
                coverage = coverage_by_message.get((
                    str(pointer.get("thread_id") or ""),
                    str(pointer.get("message_id") or ""),
                ))
                if coverage:
                    pointer["thread_coverage"] = coverage
                pointer.update(cited_history_metadata(pointer))
            history["cues_available"] = max(
                len(history["cues"]), int(history_v2.get("cues_available") or 0)
            )
            for key in ("source_scope", "child_candidate_linkage"):
                if history_v2.get(key):
                    history[key] = history_v2[key]
            history["cue_thread_ids"] = sorted({
                str((row.get("source_pointer") or {}).get("thread_id"))
                for row in history_v2["cues"]
                if isinstance(row, dict)
                and isinstance(row.get("source_pointer"), dict)
                and row["source_pointer"].get("thread_id")
            })[:2]

        human = ["PECS LOCALITY CARD v3", f"Query: {query}"]
        relationship = str(scope.get("relationship") or "service_workspace")
        role_basis = str(scope.get("source_role_basis") or "not_reported")
        child_index = scope.get("child_code")
        child_index = child_index if isinstance(child_index, dict) else {}
        child_index = child_index.get("index")
        child_index = child_index if isinstance(child_index, dict) else {}
        parent_history = scope.get("parent_history")
        parent_history = parent_history if isinstance(parent_history, dict) else {}
        human.append(
            f"Scope: {relationship}; role={scope_role} ({role_basis}); "
            f"child index={child_index.get('state', 'not_applicable')}; "
            f"parent history={parent_history.get('source_state', 'not_applicable')} "
            "kept separate from child code."
        )
        freshness_state = producer_currentness["state"]
        if freshness_state == "producer_revision_mismatch":
            human.append("Index producer mismatch; candidate source hashes checked separately.")
        elif freshness_state == "not_current":
            human.append("Index producer not current.")
        elif freshness_state == "current":
            human.append("Index producer: " + freshness_state + ".")
        if not any(item["tier"] == "primary" for item in strong):
            human.append("No candidate meets all primary criteria; routed provisional candidates follow.")
        for index, item in enumerate(strong, 1):
            src, span, evidence = item["source"], item["source"].get("range") or {}, item["evidence"]
            role_labels = item.get("path_role") or []
            role_text = ",".join("child" if label == "branch_or_test_child" else label.removesuffix("_path") for label in role_labels) or ("child_scope" if item["role"] == "branch_or_test_child" else item["role"])
            wire_text = ("static route " + str(item["wiring"].split(":")[1].split(";")[0])
                         if item["tier"] == "primary" else "topology only" if "topology_only" in item["wiring"] else "unverified")
            source_root = str(item.get("_scope_root") or scope_root)
            relative_path = str(item.get("_relative_path") or "")
            span_text = f"{span.get('start')}-{span.get('end')}" if span else "range unknown"
            route_match = re.search(r"static_route:(\d+)", str(item.get("wiring") or ""))
            wire_short = (
                f"route={route_match.group(1)}" if route_match else
                "topology only" if "topology_only" in str(item.get("wiring") or "") else
                "unverified"
            )
            source_action_hits = item["term_coverage"].get("source_action_hits") or []
            source_action_text = (
                "static source call matches=" + ",".join(source_action_hits)
                if source_action_hits else ""
            )
            human.append(
                f"{index} {item['tier']} {item['symbol']} {relative_path}:{span_text} "
                f"[{role_text}] score={item.get('score')}; "
                f"matches={','.join(item['term_coverage'].get('matched') or [])}; "
                f"{source_action_text + '; ' if source_action_text else ''}"
                f"physical={evidence.get('physical')}; topology={evidence.get('topology')}; "
                f"runtime={evidence.get('runtime')}; history={evidence.get('history')}; "
                f"verification={evidence.get('verification')}; "
                f"conflicts={evidence.get('conflicts')}; causality={evidence.get('causality')}; "
                f"{wire_short}"
            )
            for read in item.get("history_reads", [])[:1]:
                pointer = read.get("source_pointer", {})
                human.append(
                    f"  Chat read: {read['episode_id']} {read['association_type']} "
                    f"{read['reported_outcome']} user-report/unverified; "
                    f"message={pointer.get('message_id', 'unknown')}; "
                    f"identity/cause/verification not established."
                )
        if advisory_total:
            human.append(
                f"Advisory: {advisory_total} weaker match(es); not locality recommendations."
            )
        if redundant_copies:
            human.append(f"{len(redundant_copies)} child/backup copy match(es); omitted inline, detail handles retained.")
        roots_by_role = {}
        for item in strong:
            role = str(item.get("role") or "unspecified")
            root = str(item.get("_scope_root") or scope_root)
            roots_by_role.setdefault((role, root), None)
        if roots_by_role:
            human.append("Roots: " + "; ".join(f"{role}={root}" for role, root in sorted(roots_by_role)))
        history_state = history.get("source_state", "unknown")
        history_linkage = history.get("candidate_linkage", "not_established")
        human.append(
            f"History: {history_state}; linkage={history_linkage}; "
            "user reports unverified; causality unknown."
        )
        if low_relevance_unbound_omitted:
            human.append(
                f"History reads omitted for low relevance={low_relevance_unbound_omitted}; "
                "available through pecs_history_audit."
            )
        if arrows:
            human.extend(["```mermaid", "flowchart LR"])
            human.extend(f"  {node_id}[\"{html.escape(label, quote=True)}\"]" for node_id, label in node_labels.items())
            human.extend(arrows)
            human.append("```")
        if omitted_routes:
            human.append(f"{omitted_routes} complete route(s) omitted by display bounds; inspect exact candidate handles.")

        primary_count = sum(item["tier"] == "primary" for item in strong)
        provisional_count = sum(item["tier"] == "provisional" for item in strong)
        if not strong:
            locality["state"] = "insufficient_locality"
        omitted_candidate_count = max(
            0, len(ranked) - len(strong) - advisory_total
        )
        manifest_summary = ordinary.get("source_candidate_manifest_summary")
        manifest_summary = manifest_summary if isinstance(manifest_summary, dict) else {}
        deferred_unvalidated = manifest_summary.get("deferred_unvalidated")
        retained_source_manifest = ordinary.get("source_candidate_manifest")
        retained_source_manifest = (
            retained_source_manifest if isinstance(retained_source_manifest, list) else []
        )
        compact_candidates = []
        for item in strong:
            source_record = item.get("source")
            source_record = source_record if isinstance(source_record, dict) else {}
            source_pointer = item.get("source_pointer")
            source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
            source_currentness = (
                item.get("source_currentness") or item.get("currentness")
            )
            if not source_currentness and item.get("evidence", {}).get("physical") == "verified_current":
                source_currentness = "verified_current_at_consultation"
            detail_selector = _retained_source_selector_for_candidate(
                item, retained_source_manifest, str(source_root or "")
            )
            compact_candidate = {
                "candidate_id": item["candidate_id"],
                "tier": item["tier"],
                "symbol": item["symbol"],
                "role": item["role"],
                "score": item["score"],
                "source": item["source"],
                "source_currentness": source_currentness or "unknown",
                "source_sha256": item.get("source_sha256")
                or source_record.get("sha256")
                or source_pointer.get("source_sha256"),
                "term_coverage": {
                    key: item["term_coverage"][key]
                    for key in (
                        "matched", "functional_hits", "functional_action_hits",
                        "source_action_hits", "functional_subject_hits",
                        "missing_required_actions", "operation_hits",
                    ) if key in item.get("term_coverage", {})
                    and (key != "operation_hits" or item["term_coverage"][key])
                },
                "evidence": item["evidence"],
                "source_binding": {
                    key: item["source_binding"][key]
                    for key in ("state", "shadowed_by", "evidence_basis")
                    if key in item.get("source_binding", {})
                },
                "wiring": item["wiring"],
                "production_reachability": item["production_reachability"],
                "detail_ref": {
                    **projection_ref, "kind": "candidate",
                    **({"candidate_id": detail_selector} if detail_selector else {}),
                },
            }
            if detail_selector:
                compact_candidate["detail_id"] = detail_selector
            if item.get("path_role"):
                compact_candidate["path_role"] = item["path_role"]
            if item.get("history_reads"):
                compact_candidate["history_reads"] = item["history_reads"][:1]
            compact_candidates.append(compact_candidate)
            item.pop("_scope_root", None)
            item.pop("_relative_path", None)
        result = {
            "response_view": "locality_card.v3",
            "projection_id": projection_id,
            "status": ordinary.get("status", "unknown"),
            "locality_assessment": locality,
            "implementation_candidate_state": "wired_candidates_available" if primary_count else "provisional_candidates_only" if provisional_count else "insufficient_grounding" if weak else "none_supported",
            "grounding": {"state": "sufficient" if primary_count or provisional_count else "insufficient" if advisory_total else "not_assessed", "weak_match_count": advisory_total, "rule": "one_of_multiple_concepts_without_exact_symbol=advisory"},
            "score_semantics": "comparative_not_probability",
            "producer_currentness": producer_currentness,
            "runtime_log_quality": runtime_log_quality,
            **({"workspace_evidence_scope": {
                key: scope[key]
                for key in (
                    "service_workspace", "source_workspace", "relationship",
                    "source_role", "source_role_basis", "source_role_pointer",
                    "cross_workspace_code_link",
                ) if key in scope
            } | ({
                "child_code_index": {
                    key: child_index[key]
                    for key in (
                        "state", "missing_artifacts", "optional_artifacts_missing",
                        "topology_ready", "locality_entry_count", "currentness",
                    ) if key in child_index
                },
            } if child_index else {}) | ({
                "parent_history": {
                    **{
                        key: parent_history[key]
                        for key in (
                            "source_state", "indexed_thread_count", "indexed_message_count",
                            "matched_message_count", "returned_citation_count",
                            "omitted_message_count", "association",
                            "thread_coverage_summary",
                        ) if key in parent_history
                    },
                    "low_relevance_unbound_omitted": max(
                        int(((parent_history.get("decision_history") or {}).get(
                            "low_relevance_unbound_omitted"
                        ) or 0)),
                        low_relevance_unbound_omitted,
                    ),
                },
            } if parent_history else {})} if scope else {}),
            "human_readable_projection": "\n".join(human),
            "candidates": compact_candidates,
            "advisory_matches": (
                {
                    "count": advisory_total,
                    "reasons": advisory_reason_rows,
                }
                if advisory_total else {"count": 0, "reasons": []}
            ),
            "behavioral_evidence": behavioral,
            "candidate_coverage": {
                "total": len(ranked),
                "returned": len(strong),
                "advisory": advisory_total,
                "omitted": omitted_candidate_count,
                **({"deferred_unvalidated": deferred_unvalidated}
                   if isinstance(deferred_unvalidated, int)
                   and not isinstance(deferred_unvalidated, bool) else {}),
                "omitted_redundant_copy_count": len(redundant_copies),
                "omitted_advisory_count": advisory_total,
                # The card has a deliberate three-recommendation ceiling;
                # advisory rows are counted separately and are not paged as
                # locality candidates.
                "next_offset": None,
            },
            "candidate_page_handle": {
                **projection_ref,
                "selector": "candidate_offset/candidate_limit or candidate_id",
            },
            "history_evidence": history,
            "mermaid_routes_omitted": omitted_routes,
        }
        if include_verified_routes:
            result["candidate_routes"] = verified_route_summaries
        return result

    @staticmethod
    def compact_locality_card_v2(
        ordinary: Dict[str, Any], projection_id: str,
        service_workspace_root: Optional[str] = None,
        *, include_history_cues: bool = False,
    ) -> Dict[str, Any]:
        """Return concise locality recommendations with evidence drill-downs.

        The v1 response remains unchanged for existing consumers. This view
        removes repeated presentation metadata while retaining per-candidate
        evidence states, comparative score, and source/artifact citations.
        """
        v1 = PECSServiceFacade.compact_locality_card_v1(
            ordinary, projection_id, include_history_cues=include_history_cues
        )
        compact_ordinary = PECSServiceFacade.compact_ordinary_response_v2(
            ordinary, projection_id
        )
        term_coverage_by_id = {
            str(item.get("candidate_id")): item.get("candidate_term_coverage")
            for item in compact_ordinary.get("candidates", [])
            if isinstance(item, dict) and item.get("candidate_id")
            and isinstance(item.get("candidate_term_coverage"), dict)
        }
        collections = (
            "source_candidates", "runtime_targets", "advisory_localities",
            "nested_source_candidates",
        )
        ranked_candidates = _ranked_locality_candidates(ordinary)
        source_by_id = {
            node_id: (target, collection)
            for target, node_id, collection in ranked_candidates
            if node_id
        }

        candidates = []
        human_lines = ["PECS LOCALITY PROJECTION"]
        canonical_query = ordinary.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        query = " ".join(str(canonical_query.get("issue") or "").split()) or "not supplied"
        if len(query) > 100:
            query = query[:97].rstrip() + "..."
        human_lines.append(f"Query: {query}")

        scope = ordinary.get("workspace_evidence_scope")
        scope = scope if isinstance(scope, dict) else {}
        source_root = str(
            scope.get("source_workspace") or ordinary.get("workspace_root")
            or service_workspace_root or ""
        )
        if not source_root:
            for collection in collections:
                values = ordinary.get(collection)
                if not isinstance(values, list):
                    continue
                source_root = next((
                    str(target.get("source_pointer", {}).get("workspace_root"))
                    for target in values if isinstance(target, dict)
                    and isinstance(target.get("source_pointer"), dict)
                    and target["source_pointer"].get("workspace_root")
                ), "")
                if source_root:
                    break
        scope_name = Path(source_root).name if source_root else "workspace"
        role = str(scope.get("source_role") or ("primary_workspace" if not scope else "unspecified"))
        assessment = ordinary.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        locality_state = str(assessment.get("state") or "unknown")
        if role != "primary_workspace":
            role_pointer = scope.get("source_role_pointer")
            role_pointer = role_pointer if isinstance(role_pointer, dict) else {}
            role_citation_parts = [
                str(role_pointer.get(key))
                for key in ("thread_id", "turn_id", "message_id")
                if role_pointer.get(key)
            ]
            if role_citation_parts:
                role_source = f"; role source {'/'.join(role_citation_parts)}"
            elif scope.get("source_role_basis") == "explicit_user_query":
                role_source = "; role source current query"
            else:
                role_source = ""
            human_lines.append(
                f"Scope: {scope_name} ({role}); locality={locality_state}"
                f"{role_source}."
            )

        v1_candidate_records = [
            item for item in v1.get("candidates", []) if isinstance(item, dict)
        ]
        def is_test_candidate_record(item: Dict[str, Any]) -> bool:
            if item.get("candidate_role") == "test_evidence" or (
                "test_evidence" in (item.get("candidate_roles") or [])
            ):
                return True
            source = source_by_id.get(str(item.get("candidate_id") or ""))
            target = source[0] if isinstance(source, tuple) and source else {}
            path = target.get("file") or target.get("probable_file") if isinstance(target, dict) else ""
            return "test_evidence" in _candidate_path_roles(path)

        shown_ids = [
            str(item.get("candidate_id"))
            for item in v1_candidate_records
            if item.get("candidate_id") and not is_test_candidate_record(item)
        ]
        behavioral_evidence = []
        for target, node_id, collection in ranked_candidates:
            file_path = str(target.get("file") or target.get("probable_file") or "")
            if "test_evidence" not in _candidate_path_roles(file_path):
                continue
            line_range = _candidate_line_range(target)
            evidence_score = target.get("evidence_score")
            evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
            pointer = target.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            source_hash = str(
                pointer.get("source_sha256") or target.get("source_sha256")
                or target.get("projection_source_sha256") or ""
            )
            behavioral_evidence.append({
                "candidate_id": node_id,
                "candidate_role": "test_evidence",
                "source_ref": {
                    "file": file_path,
                    "line_range": line_range,
                    "source_sha256_prefix": source_hash[:16] or None,
                },
                "matched_query_terms": list(
                    target.get("matched_query_terms")
                    or evidence_score.get("matched_terms") or []
                ),
                "evidence_score": {
                    "value": evidence_score.get("value"),
                    "supporting_sources": list(evidence_score.get("supporting_sources") or []),
                },
                "evidence": _compact_candidate_evidence(target, collection),
            })
            if len(behavioral_evidence) == 3:
                break
        for index, node_id in enumerate(shown_ids, start=1):
            item = source_by_id.get(node_id)
            if not item:
                continue
            target, collection = item
            line_range = _candidate_line_range(target)
            file_path = str(target.get("file") or target.get("probable_file") or "unknown")
            path_parts = [
                part.casefold()
                for part in re.split(r"[/\\]+", file_path)
                if part
            ]
            path_roles = _candidate_path_roles(file_path)
            test_source = "test_evidence" in path_roles
            scope_labels = []
            if "backup_path" in path_roles:
                scope_labels.append("backup/archive path; active authority unverified")
            if "history_snapshot_path" in path_roles:
                scope_labels.append("History snapshot path; active authority unverified")
            if "migration_copy_path" in path_roles:
                scope_labels.append("migration copy path; active authority unverified")
            if "next_variant_path" in path_roles:
                scope_labels.append("next variant path; active authority unverified")
            if any(part in {"beta 2", "beta_2", "beta-2"} for part in path_parts):
                scope_labels.append("Beta 2 subfolder; possible branch/test copy by path label; role/version unverified")
            source_scope = "; ".join(scope_labels) or "workspace"
            class_name = str(target.get("probable_class") or target.get("class_name") or "")
            node_type = str(target.get("node_type") or "").casefold()
            if node_type == "class":
                # Some legacy locality records encode a class node's own name
                # in ``method_name``. The verified AST node type and current
                # class range take precedence, so do not render a fake method.
                class_name = class_name or str(
                    target.get("symbol_name") or target.get("resolved_symbol") or ""
                )
                method_name = ""
            else:
                method_name = str(
                    target.get("probable_method") or target.get("method_name")
                    or target.get("resolved_symbol") or ""
                )
            symbol = ".".join(part for part in (class_name, method_name) if part)
            if not symbol:
                symbol = str(target.get("symbol_name") or "unresolved symbol")
            source_pointer = target.get("source_pointer")
            source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
            source_hash = str(
                source_pointer.get("source_sha256") or target.get("source_sha256")
                or target.get("projection_source_sha256") or ""
            )
            start, end = line_range.get("start", "?"), line_range.get("end", "?")
            score = _candidate_evidence_score(target)
            score_value = None if score == float("-inf") else score
            score_text = str(int(score_value)) if isinstance(score_value, float) and score_value.is_integer() else (
                str(score_value) if score_value is not None else "not computed"
            )
            evidence_score_label = (
                f"evidence score {score_text} (comparative)"
                if score_value is not None else "evidence score not computed"
            )
            target_score = target.get("evidence_score")
            target_score = target_score if isinstance(target_score, dict) else {}
            bound_for_terms = target.get("candidate_bound_evidence")
            bound_for_terms = bound_for_terms if isinstance(bound_for_terms, dict) else {}
            matched_terms = list(
                target.get("matched_query_terms")
                or bound_for_terms.get("matched_query_terms")
                or target_score.get("matched_terms")
                or []
            )
            matched_text = ",".join(str(term) for term in matched_terms[:5])
            term_coverage = term_coverage_by_id.get(node_id)
            term_coverage = term_coverage if isinstance(term_coverage, dict) else {}
            coverage_matched = term_coverage.get("matched")
            coverage_matched = coverage_matched if isinstance(coverage_matched, list) else []
            coverage_unmatched = term_coverage.get("unmatched")
            coverage_unmatched = coverage_unmatched if isinstance(coverage_unmatched, list) else []
            if coverage_matched:
                matched_text = ",".join(str(term) for term in coverage_matched[:5])
            unmatched_preview = [str(term) for term in coverage_unmatched[:4]]
            if len(coverage_unmatched) > len(unmatched_preview):
                unmatched_preview.append(f"+{len(coverage_unmatched) - len(unmatched_preview)}")
            unmatched_text = ",".join(unmatched_preview)
            state = _compact_candidate_evidence(target, collection)
            physical_label = (
                "current" if state["physical_identity"] == "verified_current"
                else state["physical_identity"]
            )
            outcome_label = (
                "unknown" if state["independent_verification"] == "not_established"
                else state["independent_verification"]
            )
            conflict_label = (
                "none" if state["contradictions"] == "none_observed"
                else state["contradictions"]
            )
            evidence_summary = (
                f"Evidence sources: physical {physical_label}; topology {state['static_topology']}; "
                f"runtime/history {state['runtime_observation']}/{state['historical_evidence']}; "
                f"outcome/conflicts {outcome_label}/{conflict_label}"
            )
            bound = target.get("candidate_bound_evidence")
            bound = bound if isinstance(bound, dict) else {}
            topology_citations = []
            for cluster in bound.get("clusters", []) if isinstance(bound.get("clusters"), list) else []:
                if not isinstance(cluster, dict):
                    continue
                refs = cluster.get("evidence_artifact_refs")
                if isinstance(refs, list):
                    topology_citations.extend(
                        {"cluster_id": str(cluster.get("cluster_id") or ""),
                         "artifact": str(ref)}
                        for ref in refs if ref
                    )
            score_sources = target_score.get("sources")
            score_sources = score_sources if isinstance(score_sources, dict) else {}
            static_topology = score_sources.get("static_topology")
            static_topology = static_topology if isinstance(static_topology, dict) else {}
            for citation in static_topology.get("citations", []):
                if not isinstance(citation, dict):
                    continue
                compact_citation = {
                    key: citation[key] for key in (
                        "artifact", "node_id", "cluster_id", "file", "line_range",
                        "correlation_basis",
                    ) if key in citation
                }
                cited_artifacts = {
                    item.get("artifact") for item in topology_citations
                    if item.get("artifact")
                }
                if compact_citation and compact_citation.get("artifact") not in cited_artifacts:
                    topology_citations.append(compact_citation)
            unique_topology_citations = []
            seen_topology_citations = set()
            for citation in topology_citations:
                citation_key = json.dumps(citation, sort_keys=True, ensure_ascii=False)
                if citation_key in seen_topology_citations:
                    continue
                seen_topology_citations.add(citation_key)
                unique_topology_citations.append(citation)
                if len(unique_topology_citations) == 5:
                    break
            topology_citations = unique_topology_citations
            history = bound.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            history_records = history.get("records")
            history_records = [
                record for record in history_records[:2]
                if isinstance(record, dict)
            ] if isinstance(history_records, list) else []
            history_episodes = history.get("episodes")
            history_episodes = history_episodes if isinstance(history_episodes, list) else []
            history_citations = []
            for record in history_records:
                pointer = record.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                source_pointer = {
                    key: pointer[key] for key in (
                        "thread_id", "turn_id", "message_id", "event_id", "text_sha256",
                    ) if key in pointer
                }
                if source_pointer:
                    history_citations.append({
                        "reported_outcome": record.get("source_reported_outcome") or "unclassified",
                        "role": record.get("role") or "unknown",
                        "verification": record.get("independent_verification") or "not_established",
                        "source_pointer": source_pointer,
                    })
            for episode in history_episodes[:2]:
                if not isinstance(episode, dict):
                    continue
                pointers = episode.get("source_pointers")
                pointers = pointers if isinstance(pointers, list) else []
                history_citations.append({
                    "episode_id": episode.get("episode_id"),
                    "source_pointers": [
                        {key: pointer[key] for key in (
                            "thread_id", "turn_id", "message_id", "event_id", "text_sha256",
                        ) if key in pointer}
                        for pointer in pointers[:2] if isinstance(pointer, dict)
                    ],
                })
            source_citation = f"{file_path}:{start}-{end}"
            if source_hash:
                source_citation += f"#sha256:{source_hash[:12]}"
            candidate_record = {
                "candidate_id": node_id,
                "evidence_score": score_value,
                **({"source_scope": source_scope} if source_scope != "workspace" else {}),
                **({"candidate_roles": path_roles} if path_roles else {}),
                **({"candidate_term_coverage": term_coverage} if term_coverage else {}),
            }
            score_sources = target_score.get("sources")
            score_sources = score_sources if isinstance(score_sources, dict) else {}
            recency_evidence: Dict[str, Any] = {}
            for lane_name, label in (
                ("recent_locality_access", "access"),
                ("recent_edit", "edit"),
            ):
                if lane_name not in score_sources:
                    continue
                lane = score_sources.get(lane_name)
                lane = lane if isinstance(lane, dict) else {}
                raw_citations = lane.get("citations")
                raw_citations = raw_citations if isinstance(raw_citations, list) else []
                citation_keys = (
                    "artifact", "event_id", "source", "signal", "observed_at",
                    "line_range", "age_days", "scope", "attribution",
                    "file_modified_at",
                )
                citations = []
                for citation in raw_citations[:1]:
                    if not isinstance(citation, dict):
                        continue
                    compact_citation = {
                        key: citation[key]
                        for key in citation_keys if key in citation
                    }
                    source_hash = citation.get("source_sha256")
                    if isinstance(source_hash, str) and source_hash:
                        compact_citation["source_sha256_prefix"] = source_hash[:12]
                    citations.append(compact_citation)
                scope_value = lane.get("scope")
                if label == "access":
                    if citations:
                        scope_value = "candidate_range"
                    elif lane.get("file_level_only_count"):
                        scope_value = "file_only"
                    else:
                        scope_value = "unknown"
                if not citations and str(lane.get("state") or "unknown") == "unknown":
                    continue
                recency_evidence[label] = {
                    "state": str(lane.get("state") or "unknown"),
                    "scope": str(scope_value or "unknown"),
                    "citations": citations,
                }
            if recency_evidence:
                candidate_record["recency_evidence"] = recency_evidence
            if test_source:
                candidate_record["candidate_role"] = "test_evidence"
            if topology_citations:
                candidate_record["static_topology_citations"] = topology_citations
            exact_symbol_matches = [
                str(value) for value in target.get("exact_symbol_matches", [])
                if isinstance(value, str) and value
            ][:3]
            if exact_symbol_matches:
                candidate_record["exact_symbol_matches"] = exact_symbol_matches
            code_reference_matches = target.get("matched_code_reference_terms")
            if isinstance(code_reference_matches, list) and code_reference_matches:
                candidate_record["code_reference_matches"] = [
                    str(value) for value in code_reference_matches[:3]
                ]
            code_term_matches = target.get("matched_code_terms")
            if isinstance(code_term_matches, list) and code_term_matches:
                candidate_record["code_term_matches"] = [
                    str(value) for value in code_term_matches[:8]
                ]
            if history_citations:
                candidate_record["history_citations"] = history_citations
            candidates.append(candidate_record)
            recency_labels = []
            for lane_name in ("access", "edit"):
                lane = recency_evidence.get(lane_name, {})
                if not lane:
                    if recency_evidence:
                        recency_labels.append(f"{lane_name}=unknown")
                    continue
                citations = lane.get("citations", [])
                citation = citations[0] if citations else {}
                scope_value = lane.get("scope", "unknown")
                if scope_value != "unknown":
                    description = f"{lane_name}={scope_value}"
                    if isinstance(citation.get("age_days"), (int, float)):
                        description += f" {citation['age_days']:g}d"
                    citation_pointer = (
                        citation.get("event_id")
                        or citation.get("artifact")
                    )
                    if citation_pointer:
                        description += f" [{citation_pointer}]"
                else:
                    description = f"{lane_name}=unknown"
                recency_labels.append(description)
            if not recency_labels:
                recency_labels.append("unknown")
            topology_citation_text = ", ".join(
                str(citation.get("cluster_id") or citation.get("node_id") or citation.get("artifact"))
                + (f" ({citation.get('artifact')})" if citation.get("artifact") else "")
                for citation in topology_citations[:2]
                if isinstance(citation, dict)
            )
            human_lines.append(
                f"{index}. {source_citation} → {symbol}; {source_scope}; "
                + ("test evidence (behavioral context; edit target unresolved); " if test_source else "")
                + f"{evidence_score_label}; "
                f"matched here {matched_text or 'none'}"
                + (
                    f"; code ref {','.join(str(value) for value in code_reference_matches[:2])}"
                    if isinstance(code_reference_matches, list) and code_reference_matches
                    else ""
                )
                + (
                    f"; code terms {','.join(str(value) for value in code_term_matches[:5])}"
                    if isinstance(code_term_matches, list) and code_term_matches
                    else ""
                )
                + (f"; not evidenced here {unmatched_text}" if unmatched_text else "")
                + (f"; topology citation {topology_citation_text}" if topology_citation_text else "")
                + (f"; recency {', '.join(recency_labels)}" if recency_labels else "")
                + f"; {evidence_summary}."
                + (
                    " Exact identifier match: "
                    + ", ".join(str(value) for value in target.get("exact_symbol_matches", [])[:3])
                    + "."
                    if isinstance(target.get("exact_symbol_matches"), list)
                    and target.get("exact_symbol_matches") else ""
                )
                + (
                    " Candidate-linked history: "
                    + str(len(history_records)) + " source message(s); "
                    + (
                        "user-reported outcome(s) unverified"
                        if any(record.get("source_reported_outcome") for record in history_records)
                        else "outcome unclassified"
                    )
                    + "; citations "
                    + ", ".join(
                        str((record.get("source_pointer") or {}).get("message_id")
                            or (record.get("source_pointer") or {}).get("turn_id")
                            or "source")
                        for record in history_records
                    ) + "."
                    if history_records and not history_episodes else ""
                )
            )

        term_coverage_records = [
            item.get("candidate_term_coverage")
            for item in candidates
            if isinstance(item.get("candidate_term_coverage"), dict)
        ]
        term_coverage_bases = {
            item.get("basis") for item in term_coverage_records
        }
        shared_term_coverage_basis = None
        if (
            term_coverage_records
            and all(item.get("basis") for item in term_coverage_records)
            and len(term_coverage_bases) == 1
        ):
            shared_term_coverage_basis = next(iter(term_coverage_bases))
            for item in term_coverage_records:
                item.pop("basis", None)

        candidate_coverage = v1.get("candidate_coverage")
        candidate_coverage = candidate_coverage if isinstance(candidate_coverage, dict) else {}
        primary_ranked = [
            (target, node_id, collection)
            for target, node_id, collection in ranked_candidates
            if "test_evidence" not in _candidate_path_roles(
                target.get("file") or target.get("probable_file")
            )
        ]
        test_ranked = [
            (target, node_id, collection)
            for target, node_id, collection in ranked_candidates
            if "test_evidence" in _candidate_path_roles(
                target.get("file") or target.get("probable_file")
            )
        ]
        next_candidate_offset = candidate_coverage.get("next_offset")
        if not primary_ranked and test_ranked:
            human_lines.append(
                "No supported implementation candidate identified; test sources are "
                "retained separately as behavioral evidence."
            )
        human_lines.append(
            f"Implementation candidates: {len(candidates)} of {len(primary_ranked)} shown."
        )
        if behavioral_evidence:
            human_lines.append(
                f"Behavioral evidence: {len(behavioral_evidence)} test source(s) shown separately; "
                "additional results remain available through the candidate page handle."
            )
            for index, item in enumerate(behavioral_evidence, start=1):
                source_ref = item.get("source_ref") or {}
                line_range = source_ref.get("line_range") or {}
                human_lines.append(
                    f"Test evidence {index}: {source_ref.get('file', 'unknown')}:{line_range.get('start', '?')}-"
                    f"{line_range.get('end', '?')}; behavioral evidence, not an implementation candidate."
                )
        if next_candidate_offset is not None:
            human_lines.append(
                f"Candidate page handle: offset {next_candidate_offset}; includes behavioral evidence."
            )

        if any(
            isinstance(item.get("candidate_term_coverage"), dict)
            and item["candidate_term_coverage"].get("unmatched")
            for item in candidates
        ):
            human_lines.append(
                "Not evidenced locally; not proof of workspace absence."
            )

        conversation = v1.get("conversation_evidence")
        conversation = conversation if isinstance(conversation, dict) else {}
        history_items = []
        history_human_items = []
        v1_scope = v1.get("workspace_evidence_scope")
        v1_scope = v1_scope if isinstance(v1_scope, dict) else {}
        v1_parent_history = v1_scope.get("parent_history")
        v1_parent_history = v1_parent_history if isinstance(v1_parent_history, dict) else {}
        decision_history = v1_parent_history.get("decision_history")
        decision_history = decision_history if isinstance(decision_history, dict) else {}
        report_outcomes = set()
        report_episode_ids = set()
        raw_reports = decision_history.get("reports")
        raw_reports = raw_reports if isinstance(raw_reports, list) else []
        low_relevance_omitted_ids = {
            str(report.get("episode_id"))
            for report in raw_reports
            if isinstance(report, dict)
            and not _ordinary_history_report(report)
            and report.get("episode_id")
        }
        low_relevance_human_items_omitted = max(
            int(decision_history.get("low_relevance_unbound_omitted") or 0),
            len(low_relevance_omitted_ids),
        )
        for report in raw_reports:
            if not isinstance(report, dict):
                continue
            citation = report.get("citation") if isinstance(report.get("citation"), dict) else {}
            if include_history_cues:
                report_id = str(report.get("episode_id") or citation.get("message_id") or "")
                if not report_id or report_id in report_episode_ids:
                    continue
                report_episode_ids.add(report_id)
            else:
                outcome = report.get("outcome") or "unclassified"
                if outcome in report_outcomes:
                    continue
                report_outcomes.add(outcome)
            outcome = report.get("outcome") or "unclassified"
            binding_state = str(report.get("candidate_binding") or "unbound")
            history_item = {
                "episode_id": report.get("episode_id"),
                "reported_outcome": outcome,
                "reported_signals": report.get("reported_signals", []),
                "mixed_feedback": report.get("mixed_feedback", False),
                "verification": "not_established",
                "candidate_linkage": binding_state if binding_state in {
                    "exact", "inferred", "exact_and_inferred", "unbound", "not_established"
                } else "not_established",
                "candidate_binding": {"state": binding_state},
                "implementation_causality": "not_established",
                "source_role": "user",
                "source_match": report.get("source_match", []),
                "source_thread_id": citation.get("thread_id"),
                "user_source_pointer": citation,
                "source_messages": ([{
                    key: citation[key] for key in ("turn_id", "message_id", "text_sha256")
                    if key in citation
                }] if citation else []),
            }
            history_items.append(history_item)
            if _ordinary_history_report(report):
                history_human_items.append(history_item)
        if not history_items and not raw_reports and low_relevance_human_items_omitted == 0:
            episode_outcomes = set()
            episode_block = ordinary.get("conversation_episode_evidence")
            episode_block = episode_block if isinstance(episode_block, dict) else {}
            raw_episodes = episode_block.get("episodes")
            raw_episodes = raw_episodes if isinstance(raw_episodes, list) else []
            for episode in raw_episodes:
                if not isinstance(episode, dict):
                    continue
                episode_claim = episode.get("causality_assessment")
                episode_claim = episode_claim if isinstance(episode_claim, dict) else {}
                pairing = episode.get("pairing")
                pairing = pairing if isinstance(pairing, dict) else {}
                binding = episode.get("candidate_binding")
                binding = binding if isinstance(binding, dict) else {}
                outcome = _projected_user_episode_outcome(episode)
                attribution = episode.get("reaction_attribution")
                attribution = attribution if isinstance(attribution, dict) else {}
                raw_outcome_state = str(episode_claim.get("state") or "")
                suppress_reaction = (
                    attribution.get("state") == "embedded_material_unattributed"
                    or (raw_outcome_state.startswith("user_reported_")
                        and outcome == "unclassified")
                )
                if not include_history_cues and outcome in episode_outcomes:
                    continue
                episode_outcomes.add(outcome)
                pointers = episode.get("source_pointers", [])
                pointers = pointers if isinstance(pointers, list) else []
                user_pointer = episode.get("user_source_pointer")
                if not isinstance(user_pointer, dict):
                    user_pointer = next((
                        pointer for pointer in pointers
                        if isinstance(pointer, dict) and pointer.get("role") == "user"
                    ), {})
                pairing = episode.get("pairing")
                pairing = pairing if isinstance(pairing, dict) else {}
                binding = episode.get("candidate_binding")
                binding = binding if isinstance(binding, dict) else {}
                quality = episode.get("quality_qualifiers")
                quality = quality if isinstance(quality, dict) else {}
                reaction_dimensions = episode.get("reaction_dimensions")
                reaction_dimensions = reaction_dimensions if isinstance(reaction_dimensions, dict) else {}
                thread_id = next((p.get("thread_id") for p in pointers if isinstance(p, dict) and p.get("thread_id")), None)
                history_item = {
                    "episode_id": episode.get("episode_id"),
                    "reported_outcome": outcome,
                    "reaction_attribution": episode.get("reaction_attribution"),
                    "claim_status": episode_claim.get("claim_status") or episode.get("claim_status"),
                    "implementation_causality": episode_claim.get("implementation_causality") or episode.get("implementation_causality"),
                    "source_thread_id": thread_id,
                    "user_source_pointer": user_pointer,
                    "query_similarity": pairing.get("query_similarity"),
                    "subject_transition": pairing.get("subject_transition") or episode.get("subject_transition"),
                    "candidate_binding": {
                        key: binding[key] for key in ("state", "object_ids", "revision_state")
                        if key in binding
                    },
                    "candidate_associations": episode.get("candidate_associations", []),
                    "mixed_feedback": reaction_dimensions.get("mixed_feedback"),
                    "reaction_signals": [] if suppress_reaction else episode.get("reaction_signals", [])[:3],
                    "progress_cues": [] if suppress_reaction else episode.get("progress_cues", [])[:3],
                    "reaction_dimensions": [] if suppress_reaction else episode.get("reaction_dimensions", [])[:3],
                    "quality_qualifiers": [
                        {key: qualifier[key] for key in (
                            "quality", "polarity", "surface_form", "context", "subject_scope",
                        ) if key in qualifier}
                        for qualifier in quality.get("qualifiers", [])[:3]
                        if isinstance(qualifier, dict)
                    ],
                    "source_messages": [
                        {key: pointer[key] for key in ("turn_id", "message_id", "text_sha256") if key in pointer}
                        for pointer in pointers[:2] if isinstance(pointer, dict)
                    ],
                }
                history_items.append(history_item)
                if _ordinary_history_relevance(history_item):
                    history_human_items.append(history_item)
                else:
                    low_relevance_human_items_omitted += 1
        def outcome_group(outcome: Any) -> str:
            label = str(outcome or "").casefold()
            if any(term in label for term in ("regression", "reject", "broken", "negative")):
                return "negative"
            if any(term in label for term in ("accept", "success", "positive", "working")):
                return "positive"
            if any(term in label for term in ("correction", "direction", "constraint", "modular")):
                return "direction"
            return "other"

        if not include_history_cues:
            # Preserve the legacy outcome-diverse selection for existing views.
            explicit = [item for item in history_items if outcome_group(item.get("reported_outcome")) != "other"]
            if explicit:
                explicit.sort(key=lambda item: (
                    {"positive": 0, "negative": 1, "direction": 2}.get(
                        outcome_group(item.get("reported_outcome")), 3
                    ),
                    str(item.get("episode_id") or ""),
                ))
                chosen, groups = [], set()
                for item in explicit:
                    group = outcome_group(item.get("reported_outcome"))
                    if group in groups:
                        continue
                    chosen.append(item)
                    groups.add(group)
                    if len(chosen) == 2:
                        break
                history_items = chosen
            else:
                history_items = history_items[:1]

        episode_block = ordinary.get("conversation_episode_evidence")
        episode_block = episode_block if isinstance(episode_block, dict) else {}
        raw_episodes = episode_block.get("episodes")
        raw_episodes = raw_episodes if isinstance(raw_episodes, list) else []
        selected_episode_ids = {
            str(item.get("episode_id")) for item in history_items
            if item.get("episode_id")
        }
        for episode in raw_episodes:
            if not isinstance(episode, dict):
                continue
            episode_id = str(episode.get("episode_id") or "")
            if not episode_id or episode_id in selected_episode_ids:
                continue
            claim = episode.get("causality_assessment")
            claim = claim if isinstance(claim, dict) else {}
            outcome = _projected_user_episode_outcome(episode)
            if outcome not in (None, "", "none_classified", "unclassified"):
                continue
            pointers = episode.get("source_pointers")
            pointers = pointers if isinstance(pointers, list) else []
            user_pointer = episode.get("user_source_pointer")
            if not isinstance(user_pointer, dict):
                user_pointer = next((
                    pointer for pointer in pointers
                    if isinstance(pointer, dict) and pointer.get("role") == "user"
                ), {})
            episode_attribution = episode.get("reaction_attribution")
            episode_attribution = episode_attribution if isinstance(episode_attribution, dict) else {
                "state": "source_role_unverified"
            }
            embedded_material = episode_attribution.get("state") == "embedded_material_unattributed"
            history_items.append({
                "episode_id": episode_id,
                "reported_outcome": "unclassified",
                "reaction_attribution": episode_attribution,
                "claim_status": claim.get("claim_status") or episode.get("claim_status"),
                "implementation_causality": (
                    claim.get("implementation_causality")
                    or episode.get("implementation_causality")
                    or "not_established"
                ),
                "source_thread_id": episode.get("thread_id"),
                "user_source_pointer": user_pointer,
                "candidate_binding": episode.get("candidate_binding", {}),
                "candidate_associations": episode.get("candidate_associations", []),
                "reaction_signals": [] if embedded_material else episode.get("reaction_signals", [])[:3],
                "progress_cues": [] if embedded_material else episode.get("progress_cues", [])[:3],
                "reaction_dimensions": [] if embedded_material else episode.get("reaction_dimensions", [])[:3],
                "quality_qualifiers": (
                    {"state": "embedded_material_unattributed", "qualifiers": []}
                    if embedded_material else episode.get("quality_qualifiers", {})
                ),
                "source_messages": [
                    {key: pointer[key] for key in (
                        "turn_id", "message_id", "text_sha256",
                    ) if key in pointer}
                    for pointer in pointers[:2] if isinstance(pointer, dict)
                ],
            })
            break

        if include_history_cues and history_items and not raw_reports:
            from integrations.conversation_episodes import citation_key, cited_user_matches
            from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
            from pecs_query.behavior_grounding import query_behavior

            query = str((ordinary.get("canonical_query") or {}).get("issue") or "")
            history_root = scope.get("source_workspace") or service_workspace_root or ordinary.get("workspace_root")
            if query and history_root:
                index = PECSProQueryAdapter(Path(history_root), no_write=True).conversation_history_index
                if index.get("threads"):
                    requirements, _excluded = query_behavior(query)
                    matches = cited_user_matches(index, query)
                    ranked_reads = []
                    for item in history_items:
                        match = matches.get(citation_key(item.get("user_source_pointer") or {}))
                        if match and (not requirements or match[0][0]):
                            rank, source_match = match
                            item["source_match"] = source_match
                            ranked_reads.append((rank, item))
                    ranked_reads.sort(key=lambda row: row[0], reverse=True)
                    history_items = [item for _rank, item in ranked_reads]
        if include_history_cues:
            history_items = history_items[:3]

        if history_items:
            def history_label(item: Dict[str, Any]) -> str:
                attribution = item.get("reaction_attribution")
                attribution = attribution if isinstance(attribution, dict) else {}
                if attribution.get("state") == "embedded_material_unattributed":
                    return f"embedded material unattributed [{item.get('episode_id') or 'unknown'}]"
                raw_outcome = str(item.get("reported_outcome") or "feedback")
                outcome = {
                    "user_reported_regression": "regression",
                    "user_reported_failure": "reported failure",
                    "user_reported_rejection": "rejection",
                    "user_reported_acceptance": "acceptance",
                }.get(raw_outcome, raw_outcome.replace("_report", "").replace("_", " "))
                dimensions = item.get("reaction_dimensions")
                dimensions = dimensions if isinstance(dimensions, list) else []
                quality_labels = [
                    f"{dimension.get('quality')}:{dimension.get('polarity')}"
                    + (f"({dimension.get('target')})" if dimension.get("target") else "")
                    for dimension in dimensions[:3]
                    if isinstance(dimension, dict) and dimension.get("quality")
                ]
                if not quality_labels:
                    qualities = item.get("quality_qualifiers")
                    qualities = qualities if isinstance(qualities, list) else []
                    quality_labels = [
                        f"{value.get('surface_form') or value.get('quality')}:{value.get('polarity')}"
                        for value in qualities[:2] if isinstance(value, dict)
                    ]
                signals = item.get("reaction_signals")
                signals = signals if isinstance(signals, list) else []
                signal_labels = [
                    f"{signal.get('type')}"
                    + (
                        f"({','.join(str(value) for value in signal.get('matched_phrases', [])[:2])})"
                        if isinstance(signal.get("matched_phrases"), list)
                        and signal.get("matched_phrases") else ""
                    )
                    for signal in signals[:3]
                    if isinstance(signal, dict) and signal.get("type")
                ]
                cues = item.get("progress_cues")
                cues = cues if isinstance(cues, list) else []
                progress_labels = [
                    str(cue.get("type")) for cue in cues[:1]
                    if isinstance(cue, dict) and cue.get("type")
                ]
                descriptors = quality_labels or signal_labels or progress_labels
                suffix = f"; cues={','.join(descriptors)}" if descriptors else ""
                association = []
                similarity = item.get("query_similarity")
                if (isinstance(similarity, (int, float))
                        and not isinstance(similarity, bool)
                        and math.isfinite(similarity)):
                    association.append(f"retrieval-only similarity={similarity:.2f}")
                transition = item.get("subject_transition")
                if isinstance(transition, str) and transition:
                    association.append(transition.replace("_", " "))
                binding = item.get("candidate_binding")
                binding = binding if isinstance(binding, dict) else {}
                candidate_associations = item.get("candidate_associations")
                candidate_associations = (
                    candidate_associations if isinstance(candidate_associations, list) else []
                )
                if candidate_associations:
                    for candidate_association in candidate_associations[:2]:
                        if not isinstance(candidate_association, dict):
                            continue
                        association_type = candidate_association.get("association_type")
                        if association_type == "reported_code_reference":
                            association.append("chat names code path/symbol; edit unverified")
                        elif association_type == "inferred_language_match":
                            anchors = candidate_association.get("matched_query_anchors")
                            anchors = anchors if isinstance(anchors, list) else []
                            anchor_text = ",".join(str(anchor) for anchor in anchors[:3])
                            association.append(
                                "candidate link inferred" + (f" ({anchor_text})" if anchor_text else "")
                            )
                elif binding.get("state") == "unbound":
                    association.append("candidate unbound")
                if association:
                    suffix += f"; {' / '.join(association)}"
                user_pointer = item.get("user_source_pointer")
                user_pointer = user_pointer if isinstance(user_pointer, dict) else {}
                pointer_parts = [
                    str(user_pointer.get(key))
                    for key in ("thread_id", "turn_id", "message_id")
                    if user_pointer.get(key)
                ]
                if not pointer_parts:
                    source_messages = item.get("source_messages")
                    source_messages = source_messages if isinstance(source_messages, list) else []
                    pointer = next((p for p in source_messages if isinstance(p, dict)), {})
                    pointer_parts = [
                        str(pointer.get(key))
                        for key in ("thread_id", "turn_id", "message_id")
                        if pointer.get(key)
                    ]
                citation = f"; source {'/'.join(pointer_parts)}" if pointer_parts else ""
                return f"{outcome} [{item.get('episode_id') or 'unknown'}]{suffix}{citation}"

            history_labels = ", ".join(
                history_label(item)
                for item in history_human_items
            )
            nested_child_scope = (
                role == "branch_or_test_child"
                or scope.get("relationship") == "nested_child"
            )
            history_heading = "Parent history" if nested_child_scope else "History"
            parent_history = scope.get("parent_history")
            parent_history = parent_history if isinstance(parent_history, dict) else {}
            history_state = parent_history.get("source_state") or conversation.get("source_state", "unknown")
            history_summary = (
                f"user-reported {history_labels}" if history_labels
                else str(history_state or "unknown")
            )
            human_lines.append(
                f"{history_heading}: {history_summary}; "
                "source pointers retained; candidate links labeled by basis; "
                "outcomes unverified; cause unknown."
                + (
                    f" Low-relevance unbound reads omitted={low_relevance_human_items_omitted}."
                    if low_relevance_human_items_omitted else ""
                )
            )
        else:
            parent_history = scope.get("parent_history")
            parent_history = parent_history if isinstance(parent_history, dict) else {}
            human_lines.append(
                f"History: {parent_history.get('source_state', conversation.get('source_state', 'unknown'))}; "
                "candidate linkage not established."
                + (
                    f" Low-relevance unbound reads omitted={low_relevance_human_items_omitted}."
                    if low_relevance_human_items_omitted else ""
                )
            )
        human_lines.append("Uncertainty: acceptance, runtime and outcomes unverified.")

        provenance = ordinary.get("projection_provenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        artifact_citations = {
            str(name): str(value.get("sha256") or "")[:16]
            for name, value in sorted(provenance.items())
            if isinstance(value, dict) and value.get("sha256")
        }
        compact_scope = {
            "workspace_root": source_root or None,
            "role": role,
            "child_index": None,
        }
        child_code = scope.get("child_code")
        if isinstance(child_code, dict):
            child_index = child_code.get("index")
            if isinstance(child_index, dict):
                compact_scope["child_index"] = child_index.get("state")
        if isinstance(scope.get("source_role_pointer"), dict):
            compact_scope["role_citation"] = {
                key: value for key, value in scope["source_role_pointer"].items()
                if key in {"thread_id", "turn_id", "message_id", "text_sha256"}
            }
        parent_history_scope = scope.get("parent_history")
        if not isinstance(parent_history_scope, dict):
            parent_history_scope = v1_parent_history
        nested_child_scope = (
            role == "branch_or_test_child"
            or scope.get("relationship") == "nested_child"
        )
        if nested_child_scope and parent_history_scope:
            compact_scope["parent_history"] = {
                "workspace": parent_history_scope.get("workspace"),
                "threads": parent_history_scope.get("indexed_thread_count")
                    or parent_history_scope.get("threads", 0),
                "messages": parent_history_scope.get("indexed_message_count")
                    or parent_history_scope.get("messages", 0),
                "currentness": parent_history_scope.get("currentness", "unknown"),
            }

        compact_history_episodes = []
        compact_history_cues = []
        v1_conversation = v1.get("conversation_evidence")
        v1_conversation = v1_conversation if isinstance(v1_conversation, dict) else {}
        v1_episodes = v1_conversation.get("episodes")
        v1_episodes = v1_episodes if isinstance(v1_episodes, list) else []
        v1_episodes_by_id = {
            str(row.get("episode_id")): row for row in v1_episodes
            if isinstance(row, dict) and row.get("episode_id")
        }
        history_items_for_card = []
        history_episode_ids_for_card = set()
        raw_parent_history = scope.get("parent_history")
        raw_parent_history = raw_parent_history if isinstance(raw_parent_history, dict) else {}
        v3_decision_history = raw_parent_history.get("decision_history")
        v3_decision_history = v3_decision_history if isinstance(v3_decision_history, dict) else {}
        v3_low_relevance_unbound_omitted = int(
            v3_decision_history.get("low_relevance_unbound_omitted") or 0
        )
        v3_omitted_episode_ids = {
            str(report.get("episode_id"))
            for report in v3_decision_history.get("reports", [])
            if isinstance(report, dict)
            and not _ordinary_history_report(report)
            and report.get("episode_id")
        }
        for item in history_items:
            if not item.get("episode_id"):
                continue
            episode_id = str(item.get("episode_id") or "")
            if episode_id:
                history_episode_ids_for_card.add(episode_id)
            if _ordinary_history_relevance(item):
                history_items_for_card.append(item)
            entry = {
                "episode_id": str(item.get("episode_id")),
                "reported_outcome": str(item.get("reported_outcome") or "unclassified"),
                **({"query_similarity": item["query_similarity"]}
                   if isinstance(item.get("query_similarity"), (int, float))
                   and not isinstance(item.get("query_similarity"), bool)
                   and math.isfinite(item["query_similarity"]) else {}),
                **({"subject_transition": item["subject_transition"]}
                   if isinstance(item.get("subject_transition"), str)
                   and item["subject_transition"] else {}),
                **({"candidate_binding": item["candidate_binding"].get("state")}
                   if isinstance(item.get("candidate_binding"), dict)
                   and item["candidate_binding"].get("state") else {}),
            }
            pointer = item.get("user_source_pointer")
            if not isinstance(pointer, dict):
                source_messages = item.get("source_messages")
                source_messages = source_messages if isinstance(source_messages, list) else []
                pointer = next((p for p in source_messages if isinstance(p, dict)), {})
            pointer_citation = {
                key: pointer[key]
                for key in (
                    "thread_id", "turn_id", "message_id", "text_sha256",
                    "role", "text_truncated", "text_hash_scope",
                    "source_text_sha256",
                )
                if key in pointer
            }
            # These pointers are selected specifically as the episode's user
            # source. Preserve that attribution even when an older exporter
            # omitted the redundant role field from the pointer itself.
            if item.get("user_source_pointer") and not pointer_citation.get("role"):
                pointer_citation["role"] = "user"
            if pointer_citation:
                entry["source_pointer"] = pointer_citation
            episode_id = str(item.get("episode_id") or "")
            if not _ordinary_history_relevance(item):
                if episode_id not in v3_omitted_episode_ids:
                    v3_low_relevance_unbound_omitted += 1
                    v3_omitted_episode_ids.add(episode_id)
                continue
            compact_history_episodes.append(entry)
            if not include_history_cues or len(compact_history_cues) >= 2:
                continue
            episode_id = str(item.get("episode_id") or "")
            v1_episode = v1_episodes_by_id.get(episode_id, {})
            if not isinstance(v1_episode, dict):
                v1_episode = {}
            binding = item.get("candidate_binding")
            binding = binding if isinstance(binding, dict) else {}
            exact_ids = binding.get("object_ids")
            if not isinstance(exact_ids, list) or not exact_ids:
                exact_ids = v1_episode.get("candidate_ids")
            exact_ids = sorted({str(value) for value in exact_ids or [] if value})[:8]
            inferred_ids = v1_episode.get("inferred_candidate_ids")
            inferred_ids = sorted({str(value) for value in inferred_ids or [] if value})[:8]
            raw_associations = v1_episode.get("candidate_associations")
            if not isinstance(raw_associations, list):
                raw_associations = item.get("candidate_associations")
            associations = []
            for association in raw_associations if isinstance(raw_associations, list) else []:
                if not isinstance(association, dict):
                    continue
                selected = {
                    key: association[key]
                    for key in (
                        "candidate_node_id", "association_type", "association_state",
                        "identity", "claim_status", "implementation_causality",
                        "independent_verification",
                    )
                    if isinstance(association.get(key), str) and association[key]
                }
                if selected:
                    associations.append(selected)
                if len(associations) == 4:
                    break
            if not inferred_ids:
                inferred_ids = sorted({
                    str(association.get("candidate_node_id"))
                    for association in associations
                    if association.get("candidate_node_id")
                })[:8]
            linkage = (
                "exact_and_inferred" if exact_ids and inferred_ids else
                "exact" if exact_ids else
                "inferred" if inferred_ids or associations else
                "unbound" if binding.get("state") == "unbound" else
                "not_established"
            )
            attribution = item.get("reaction_attribution")
            attribution = attribution if isinstance(attribution, dict) else {}
            source_role = "user" if item.get("user_source_pointer") else None
            if item.get("source_role") == "user":
                source_role = "user"
            signals = item.get("reported_signals")
            if not isinstance(signals, list):
                signals = item.get("reaction_signals")
            compact_signals = []
            for signal in signals if isinstance(signals, list) else []:
                if isinstance(signal, str) and signal in {
                    "regression_report", "failure_report", "rejection", "acceptance_report",
                    "architectural_constraint", "correction_or_direction",
                    "progress_cue",
                }:
                    compact_signals.append(signal)
                elif isinstance(signal, dict):
                    selected = {
                        key: signal[key]
                        for key in ("type", "basis", "source_reported", "independent_verification")
                        if isinstance(signal.get(key), (str, bool))
                    }
                    if selected:
                        compact_signals.append(selected)
                if len(compact_signals) == 3:
                    break
            cue = {
                "episode_id": episode_id,
                "reported_outcome": str(item.get("reported_outcome") or "unclassified"),
                **({"query_similarity": item["query_similarity"]}
                   if isinstance(item.get("query_similarity"), (int, float))
                   and not isinstance(item.get("query_similarity"), bool)
                   and math.isfinite(item["query_similarity"]) else {}),
                "candidate_linkage": linkage,
                "candidate_binding": binding.get("state") or v1_episode.get("candidate_binding"),
                "candidate_ids": exact_ids,
                "inferred_candidate_ids": inferred_ids,
                "candidate_associations": associations,
                "reaction_attribution": {
                    key: (attribution[key][:160] if key == "uncertainty" else attribution[key])
                    for key in ("state", "basis", "uncertainty")
                    if isinstance(attribution.get(key), str)
                } or ({"state": "source_role_user"} if source_role == "user" else {}),
                "source_role": source_role,
                **({"source_match": item["source_match"]} if item.get("source_match") else {}),
                "subject_transition": item.get("subject_transition") or v1_episode.get("subject_transition"),
                "signals": compact_signals,
                "mixed_feedback": bool(item.get("mixed_feedback"))
                if isinstance(item.get("mixed_feedback"), bool) else None,
                "claim_status": item.get("claim_status") or v1_episode.get("claim_status") or "source_reported_not_independently_verified",
                "independent_verification": item.get("independent_verification") or v1_episode.get("independent_verification") or "not_established",
                "implementation_causality": item.get("implementation_causality") or v1_episode.get("implementation_causality") or "not_established",
                "source_pointer": pointer_citation,
            }
            if cue["source_role"] == "user" and pointer_citation.get("message_id"):
                compact_history_cues.append(cue)
        history_source_state = str(conversation.get("source_state") or "unknown")
        raw_parent_history = scope.get("parent_history")
        raw_parent_history = raw_parent_history if isinstance(raw_parent_history, dict) else {}
        parent_history_source_state = str(
            raw_parent_history.get("source_state")
            or v1_parent_history.get("source_state")
            or ""
        )
        if v3_low_relevance_unbound_omitted:
            human_lines.append(
                f"History reads omitted for low relevance={v3_low_relevance_unbound_omitted}; "
                "available through pecs_history_audit."
            )

        if (
            history_items
            and history_source_state in {"no_conversations_ingested", "unknown", "unavailable"}
            and parent_history_source_state
            and parent_history_source_state not in {"no_conversations_ingested", "unknown", "unavailable"}
        ):
            # The child may have no local history while the card includes a
            # separately attributed, cited parent-history report. Report the
            # source that actually supplied those episodes.
            history_source_state = parent_history_source_state

        return {
            "response_view": "locality_card.v2",
            "projection_id": projection_id,
            "status": ordinary.get("status", "unknown"),
            "locality_assessment": {
                key: assessment[key]
                for key in ("state", "acceptance_state", "authority")
                if key in assessment
            },
            "implementation_candidate_state": (
                "available" if primary_ranked else "none_supported"
            ),
            "human_readable_projection": "\n".join(human_lines),
            "candidates": candidates,
            **({"candidate_term_coverage_basis": shared_term_coverage_basis}
               if shared_term_coverage_basis else {}),
            "behavioral_evidence": behavioral_evidence,
            "behavioral_evidence_coverage": {
                "total": len(test_ranked),
                "returned": len(behavioral_evidence),
                "next_offset": next_candidate_offset if len(test_ranked) > len(behavioral_evidence) else None,
            },
            "candidate_coverage": {
                "total": len(primary_ranked),
                "returned": len(candidates),
                "next_offset": next_candidate_offset,
            },
            "candidate_page_handle": {
                "source": "pecs_projection",
                "selector": "candidate_offset",
            },
            "workspace_evidence_scope": compact_scope,
            "history_evidence": {
                "source_state": history_source_state,
                **({
                    "source_scope": "parent_workspace",
                } if nested_child_scope and parent_history_scope else {}),
                **({
                    "child_candidate_linkage": decision_history.get(
                        "child_candidate_link", "not_established"
                    ),
                } if include_history_cues and nested_child_scope and parent_history_scope else {}),
                "candidate_linkage": conversation.get("candidate_linkage", "not_established"),
                "episodes_available": conversation.get("episode_candidates", 0),
                "truncated": bool(conversation.get("truncated")) or (
                    isinstance(conversation.get("episodes"), list)
                    and len(history_items) < len(conversation["episodes"])
                ),
                "outcome_counts": conversation.get("outcome_counts_returned", {}),
                "episodes": compact_history_episodes,
                **({
                    "cues": compact_history_cues,
                    "cues_available": max(len(compact_history_cues), len(history_items)),
                } if include_history_cues else {}),
                "verification": "source_reported_not_independently_verified",
                "implementation_causality": "not_established",
                "detail_selector": "pecs_projection episode_id",
            },
            **({"artifact_citations": artifact_citations} if artifact_citations else {}),
        }


    # ------------------------------------------------------------------
    # Tool 1b — pecs_consult_validated (context-validation/recovery)
    # ------------------------------------------------------------------

    def consult_validated(
        self,
        query: str,
        profile: str = "medium",
        acceptance_threshold: float = 0.70,
        no_write: bool = False,
        source_workspace_root: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return a context-validated PECS consult response.

        The mandatory context-validity gate now lives inside the shared
        consultation path (``PECSLiteRuntimeAdapter.build_projection_safe``),
        so every consumer is protected. This method is the MCP-visible alias:
        it runs the same gated path and surfaces the ``pecs_context_validation``
        envelope (confidence progression, validation failures, recovery count,
        quarantine, surrender reason).

        Behaviour of the underlying consult is unchanged; the gate is
        mandatory and additive.
        """
        return self._consult(
            query, profile, acceptance_threshold, no_write=no_write,
            source_workspace_root=source_workspace_root,
        )

    def history_audit(self, query: str = "", thread_ids=None, limit: int = 25,
                      offset: int = 0, full_text: bool = False) -> Dict[str, Any]:
        """Return sourced conversation evidence independently of code validation."""
        from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
        return PECSProQueryAdapter(self.workspace_root).conversation_history_lookup(
            query=query, thread_ids=thread_ids or (), limit=limit,
            offset=offset, full_text=full_text)

    def record_locality_access(
        self,
        *,
        source: str,
        signal: str,
        file: str,
        line_range: Optional[Dict[str, int]] = None,
        source_sha256: Optional[str] = None,
        observed_at: Optional[str] = None,
        source_event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Append a caller-reported access event to the canonical chat history."""
        from append_ai_chat_history import append_history_event

        if not isinstance(source, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]{0,63}", source.strip().casefold()
        ):
            raise ValueError("source must be a short client identifier")
        source = source.strip().casefold()
        if not isinstance(file, str) or not file.strip():
            raise ValueError("file must be a nonblank workspace-relative path")
        access = {
            "schema": "pecs.locality_access.v1",
            "signal": signal,
            "path": file,
            "line_range": line_range,
            "source_sha256": source_sha256,
            "observed_at": observed_at,
            "source_event_id": source_event_id,
        }
        return append_history_event(
            self.workspace_root,
            {
                "source": source,
                "event_type": "locality_access",
                "message": "Explicit file-access observation",
                "locality_access": access,
            },
        )

    # ------------------------------------------------------------------
    # Tool 2 — pecs_projection
    # ------------------------------------------------------------------

    def _projection_source_root(self, projection: Dict[str, Any]) -> Optional[Path]:
        scope = projection.get("workspace_evidence_scope")
        scope = scope if isinstance(scope, dict) else {}
        scoped_root = scope.get("source_workspace")
        try:
            if scoped_root:
                root, _relation = self._resolve_source_workspace_root(str(scoped_root))
            else:
                root = self.workspace_root.resolve()
            return root
        except (OSError, RuntimeError, ValueError):
            return None

    def retained_candidate_manifest(self, projection_id: str) -> list[Dict[str, Any]]:
        """Return exact candidate selectors from a retained session projection."""
        if not isinstance(projection_id, str) or not projection_id:
            return []
        entry = self._projections.get(projection_id)
        if entry is None:
            return []
        try:
            projection = json.loads(self._decode_retained_projection(entry))
        except (LookupError, ValueError, TypeError):
            return []
        manifest = projection.get("source_candidate_manifest")
        return [dict(row) for row in manifest if isinstance(row, dict)] if isinstance(manifest, list) else []

    def projection(
        self,
        projection_id: str = "",
        *,
        candidate_id: str = "",
        candidate_offset: Optional[int] = None,
        candidate_limit: Optional[int] = None,
        episode_id: str = "",
        source_thread_id: str = "",
        source_turn_id: str = "",
        source_message_id: str = "",
        source_sha256: str = "",
        source_workspace_root: str = "",
        _materialize_child: bool = True,
    ) -> Dict[str, Any]:
        """Retrieve a full cached response or one explicitly selected detail."""
        selector_values = {
            "candidate_id": candidate_id,
            "episode_id": episode_id,
            "source_thread_id": source_thread_id,
            "source_turn_id": source_turn_id,
            "source_message_id": source_message_id,
            "source_sha256": source_sha256,
        }
        if any(not isinstance(value, str) for value in (projection_id, *selector_values.values())):
            raise ValueError("projection and selector values must be strings")
        if candidate_offset is not None and (
            isinstance(candidate_offset, bool) or not isinstance(candidate_offset, int)
            or candidate_offset < 0
        ):
            raise ValueError("candidate_offset must be a nonnegative integer")
        if candidate_limit is not None and (
            isinstance(candidate_limit, bool) or not isinstance(candidate_limit, int)
            or not 1 <= candidate_limit <= 10
        ):
            raise ValueError("candidate_limit must be an integer from 1 through 10")
        candidate_page_selected = candidate_offset is not None or candidate_limit is not None
        if candidate_page_selected:
            candidate_offset = candidate_offset or 0
            candidate_limit = candidate_limit or 3
        source_selected = any(
            selector_values[key]
            for key in ("source_thread_id", "source_turn_id", "source_message_id", "source_sha256")
        )
        selected_kinds = sum(bool(value) for value in (
            candidate_id, episode_id, source_selected, candidate_page_selected
        ))
        if selected_kinds > 1:
            raise ValueError("select exactly one candidate, episode or source detail")
        if selected_kinds and not projection_id:
            raise ValueError("projection_id is required for selective detail retrieval")
        key = projection_id or next(reversed(self._projections), "")
        if key not in self._projections:
            raise LookupError("Projection unavailable in this session (missing, expired or evicted); consult again explicitly")
        projection = json.loads(
            self._decode_retained_projection(self._projections[key])
        )
        source_root = self._projection_source_root(projection)
        if source_workspace_root:
            requested_root, _relation = self._resolve_source_workspace_root(
                source_workspace_root
            )
            if source_root is None or requested_root != source_root:
                raise LookupError("Requested source workspace does not match the cached projection scope")
            source_root = requested_root
        elif source_root is None and (
            source_selected
            or candidate_page_selected
            or (candidate_id and self._projection_response_views.get(key) == "locality_card.v3")
        ):
            # Candidate pages and v3 candidate selectors require a resolvable
            # workspace for fresh source checks. Legacy cached candidate detail
            # can still be returned with current_line_range=None; episode detail
            # is already bounded to the retained projection and reads no source.
            raise LookupError("Cached projection scope is unavailable; consult the source workspace again")
        if candidate_page_selected and self._projection_response_views.get(key) == "locality_card.v3":
            scoped_root = source_root
            card = self.compact_locality_card_v3(
                projection, key, str(scoped_root),
                include_verified_routes=True, include_history_cues=False,
            )
            all_rows = card.get("candidates") if isinstance(card.get("candidates"), list) else []
            # The user-facing card intentionally shows at most three locality
            # recommendations. Never turn this handle into a page over the
            # much larger raw source manifest or its backup/test copies.
            start = candidate_offset or 0
            limit = candidate_limit or 3
            selected_rows = all_rows[start:start + limit] if start < len(all_rows) else []
            ranked_by_id = {
                node_id: target
                for target, node_id, _collection in _ranked_locality_candidates(projection)
                if node_id
            }
            route_map = card.get("candidate_routes")
            route_map = route_map if isinstance(route_map, dict) else {}
            page_rows = []
            for row in selected_rows:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                node_id = str(item.get("candidate_id") or "")
                target = ranked_by_id.get(node_id)
                if isinstance(target, dict):
                    currentness = _candidate_at_retrieval(target, scoped_root)
                    item["source_currentness_at_retrieval"] = currentness[
                        "line_range_currentness_at_retrieval"
                    ]
                    item["current_line_range"] = currentness.get("current_line_range")
                    item["fresh_selective_consultation_required"] = currentness[
                        "fresh_selective_consultation_required"
                    ]
                else:
                    item["source_currentness_at_retrieval"] = "unknown_candidate_identity"
                    item["current_line_range"] = None
                    item["fresh_selective_consultation_required"] = True
                item["route_evidence"] = route_map.get(node_id, [])
                item["route_currentness"] = "validated_at_consultation"
                page_rows.append(item)
            coverage = card.get("candidate_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            return {
                "schema": "pecs.projection_detail.v1",
                "selection": {
                    "projection_id": key,
                    "kind": "candidate_page",
                    "candidate_offset": start,
                    "candidate_limit": limit,
                    "candidate_scope": "locality_card_recommendations_only",
                },
                "total_candidates": len(all_rows),
                "candidates": page_rows,
                "next_offset": None,
                "advisory_matches": card.get("advisory_matches", {"count": 0}),
                "candidate_coverage": coverage,
                "workspace_evidence_scope": card.get("workspace_evidence_scope", {}),
            }
        child_source_fallback = (
            isinstance(projection.get("workspace_evidence_scope"), dict)
            and projection["workspace_evidence_scope"].get("child_code", {}).get("index", {}).get("state") in {"missing", "invalid"}
            and isinstance(projection.get("source_candidate_manifest"), list)
        )
        if child_source_fallback and (candidate_id or candidate_page_selected):
            scope = projection.get("workspace_evidence_scope", {})
            scope = scope if isinstance(scope, dict) else {}
            query_data = projection.get("canonical_query", {})
            query_data = query_data if isinstance(query_data, dict) else {}
            query = str(query_data.get("issue") or "")
            if not query or source_root is None:
                raise LookupError("Child source scope is unavailable for fresh candidate materialization")
            cached_manifest = projection.get("source_candidate_manifest")
            if not isinstance(cached_manifest, list):
                raise LookupError("Cached child source manifest is unavailable; consult the child workspace again")
            cached_by_id = {
                str(item.get("candidate_id") or ""): item
                for item in cached_manifest
                if isinstance(item, dict) and item.get("candidate_id")
            }
            for item in cached_manifest:
                if not isinstance(item, dict):
                    continue
                for alias in item.get("candidate_aliases", []) or []:
                    if isinstance(alias, str) and alias:
                        cached_by_id.setdefault(alias, item)
            offset = candidate_offset or 0
            limit = candidate_limit or 3
            if candidate_id:
                expected_rows = [cached_by_id[candidate_id]] if candidate_id in cached_by_id else []
                if not expected_rows:
                    raise LookupError(f"Candidate not found in retained manifest: {candidate_id}")
            else:
                expected_rows = cached_manifest[offset:offset + limit]

            scan_summary, all_candidates = self._nested_source_discovery(
                source_root, query, max_candidates=12,
            )
            source_paths = scan_summary.pop("_scoped_source_paths", ())
            fresh_source_index = scan_summary.pop("_source_symbol_index", None)
            graph_summary, graph_by_candidate = self._nested_static_graph_evidence(
                source_root, all_candidates, source_paths=source_paths,
            )
            self._attach_nested_static_graph_evidence(
                source_root, all_candidates, graph_by_candidate,
            )
            _ranked_rows, fresh_manifest, counts = self._nested_source_manifest_boundary(
                query, all_candidates, source_root,
                offset=0, limit=12, graph_by_candidate=graph_by_candidate,
            )
            fresh_by_id = {
                str(item.get("candidate_id") or ""): item
                for item in all_candidates
                if isinstance(item, dict) and item.get("candidate_id")
            }
            fresh_manifest_by_id = {
                str(item.get("candidate_id") or ""): item
                for item in fresh_manifest
                if isinstance(item, dict) and item.get("candidate_id")
            }

            def _manifest_identity(item: Dict[str, Any]) -> tuple:
                return (
                    str(item.get("workspace_root") or ""),
                    str(item.get("file") or ""),
                    str(item.get("source_sha256") or ""),
                    dict(item.get("line_range") or {}),
                    str(item.get("probable_class") or ""),
                    str(item.get("probable_method") or ""),
                    str(item.get("node_type") or ""),
                )

            selected: list[Dict[str, Any]] = []
            requested_ids: list[str] = []
            for cached_row in expected_rows:
                row_id = str(cached_row.get("candidate_id") or "")
                current_row = fresh_manifest_by_id.get(row_id)
                current_candidate = fresh_by_id.get(row_id)
                stale_reason = None
                if current_row is None or current_candidate is None:
                    stale_reason = "stale_or_missing_from_current_child_source"
                elif _manifest_identity(cached_row) != _manifest_identity(current_row):
                    stale_reason = "source_identity_changed_since_consultation"
                expected_root = str(source_root.resolve())
                if stale_reason is None:
                    pointer = current_candidate.get("source_pointer")
                    pointer = pointer if isinstance(pointer, dict) else {}
                    if str(pointer.get("workspace_root") or "") != expected_root:
                        stale_reason = "source_scope_changed_since_consultation"
                if stale_reason is not None:
                    if candidate_id:
                        stale = _candidate_at_retrieval(cached_row, source_root)
                        stale.update({
                            "integrity": "fail",
                            "source_currentness": "stale_or_rejected",
                            "validation_checks": {"current_source_identity": "fail"},
                            "validation_reasons": [stale_reason],
                            "recommendation": False,
                            "materialization_state": "stale_or_rejected",
                        })
                        stale_summary = {
                            **counts,
                            "total": len(cached_manifest),
                            "requested_candidate_ids": [row_id],
                            "materialized_candidate_ids": [],
                            "materialized": 0,
                            "fully_validated": 0,
                            "accepted_current": 0,
                            "rejected_or_stale": 1,
                            "stale_candidate_id": row_id,
                            "stale_reason": stale_reason,
                            "fresh_materialization": True,
                            "static_graph": graph_summary,
                            "history_scope": "parent_history_separate_no_child_candidate_link_inferred",
                            "runtime_observation": "unknown",
                        }
                        return {
                            "schema": "pecs.projection_detail.v1",
                            "selection": {"projection_id": key, "kind": "candidate", "candidate_id": row_id, "fresh_materialization": True},
                            "candidate": stale,
                            "materialization_summary": stale_summary,
                            "workspace_evidence_scope": scope,
                        }
                    raise LookupError(
                        f"Candidate page includes stale or missing child source: {row_id}"
                    )
                pointer = current_candidate.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                if str(pointer.get("workspace_root") or "") != expected_root:
                    raise LookupError(
                        f"Candidate source scope changed since consultation: {row_id}"
                    )
                selected.append(current_candidate)
                requested_ids.append(row_id)

            counts = dict(counts)
            counts.update({
                "requested_candidate_ids": requested_ids,
                "materialized_candidate_ids": requested_ids,
                "materialized": len(selected),
                "deferred_unvalidated": max(0, len(cached_manifest) - len(selected)),
                "materialization_offset": offset,
                "materialization_limit": limit,
                "full_validation": "materialized_candidates_only",
            })
            from integrations.pecs_context_validation import ContextValidityChecker
            from runtime.workspace.source_symbol_index import SourceSymbolIndex
            from runtime.workspace.workspace_scanner import scan_workspace_source_files
            if fresh_source_index is None:
                fresh_source_index = SourceSymbolIndex.empty(source_root)
                fresh_source_index.rebuild(list(source_paths) or scan_workspace_source_files(source_root))
            checker = ContextValidityChecker(
                source_root, query=query, source_symbol_index=fresh_source_index,
            )
            validation_projection = {"source_candidates": selected}
            states = checker.classify_source_candidates(validation_projection)
            state_by_id = {state["candidate_id"]: state for state in states}
            for item in selected:
                node_id = str(item.get("candidate_id") or item.get("node_id") or "")
                state = state_by_id.get(node_id, {})
                item["integrity"] = state.get("integrity", "unknown")
                item["source_currentness"] = state.get("source_currentness", "unverified")
                item["validation_checks"] = state.get("checks", {})
                item["validation_reasons"] = state.get("reasons", [])
                item["source_sha256"] = state.get("source_sha256") or item.get("source_sha256")
                item["recommendation"] = False
                item["materialization_state"] = (
                    "verified_current_source" if item["integrity"] == "pass"
                    else "stale_or_rejected"
                )
            summary = {
                **counts,
                "total": len(cached_manifest),
                "fully_validated": len(states),
                "accepted_current": sum(state.get("integrity") == "pass" for state in states),
                "rejected_or_stale": sum(state.get("integrity") != "pass" for state in states),
                "static_graph": graph_summary,
                "history_scope": "parent_history_separate_no_child_candidate_link_inferred",
                "runtime_observation": "unknown",
            }
            if candidate_id:
                selected_item = selected[0]
                candidate_detail = _candidate_at_retrieval(selected_item, source_root)
                if self._projection_response_views.get(key) == "locality_card.v3":
                    candidate_detail = _decorate_v3_candidate_detail(
                        candidate_detail, selected_item, source_root,
                    )
                return {
                    "schema": "pecs.projection_detail.v1",
                    "selection": {"projection_id": key, "kind": "candidate", "candidate_id": candidate_id, "fresh_materialization": True},
                    "candidate": candidate_detail,
                    "materialization_summary": summary,
                    "workspace_evidence_scope": scope,
                }
            stop = offset + limit
            return {
                "schema": "pecs.projection_detail.v1",
                "selection": {"projection_id": key, "kind": "candidate_page", "candidate_offset": offset, "candidate_limit": limit, "fresh_materialization": True},
                "total_candidates": len(cached_manifest),
                "candidates": [_candidate_at_retrieval(item, source_root) for item in selected],
                "next_offset": stop if stop < len(cached_manifest) else None,
                "materialization_summary": summary,
                "workspace_evidence_scope": scope,
            }
        if (not child_source_fallback and (candidate_id or candidate_page_selected)
                and isinstance(projection.get("source_candidate_manifest"), list)):
            cached_manifest = projection["source_candidate_manifest"]
            cached_by_id = {
                str(item.get("candidate_id") or ""): item
                for item in cached_manifest
                if isinstance(item, dict) and item.get("candidate_id")
            }
            for item in cached_manifest:
                if not isinstance(item, dict):
                    continue
                for alias in item.get("candidate_aliases", []) or []:
                    if isinstance(alias, str) and alias:
                        cached_by_id.setdefault(alias, item)
            offset = candidate_offset or 0
            limit = candidate_limit or 3
            if candidate_id:
                cached_rows = [cached_by_id[candidate_id]] if candidate_id in cached_by_id else []
                if not cached_rows:
                    raise LookupError(f"Candidate not found in retained manifest: {candidate_id}")
            else:
                cached_rows = cached_manifest[offset:offset + limit]
            requested_ids = [str(item.get("candidate_id") or "") for item in cached_rows]
            if any(not item for item in requested_ids):
                raise LookupError("Cached candidate page contains an invalid identity")
            query_data = projection.get("canonical_query", {})
            query_data = query_data if isinstance(query_data, dict) else {}
            query = str(query_data.get("issue") or "")
            if not query or source_root is None:
                raise LookupError("Cached candidate query or workspace scope is unavailable")
            profile = str(projection.get("profile_class") or projection.get("model_size") or "small")
            adapter = self._resolve_adapter()
            fresh_projection = adapter.build_projection_safe(
                workspace_root=str(source_root), query=query,
                model_name="", model_source="", context_window=32768,
                model_size=profile, provider="", profile_class=profile,
                local_vs_frontier="unknown", reasoning_capability_class="unknown",
                query_source="mcp", no_write=True,
                candidate_ids=requested_ids,
                candidate_id=requested_ids[0] if candidate_id and requested_ids else candidate_id,
                candidate_offset=offset,
                candidate_limit=limit if candidate_page_selected else 1,
            )
            fresh_rows = fresh_projection.get("source_candidates")
            if not isinstance(fresh_rows, list):
                raise LookupError("Fresh candidate materialization was unavailable")
            fresh_by_id = {
                str(item.get("candidate_id") or item.get("node_id") or ""): item
                for item in fresh_rows if isinstance(item, dict)
            }
            selected = []
            from pecs_query.evidence_contract import contained_relative_path
            for cached_row in cached_rows:
                node_id = str(cached_row.get("candidate_id") or "")
                fresh = fresh_by_id.get(node_id)
                if fresh is None:
                    raise LookupError(f"Candidate is stale or missing from current source: {node_id}")
                pointer = fresh.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                fresh_root = str(pointer.get("workspace_root") or fresh.get("workspace_root") or "")
                try:
                    fresh_root = str(Path(fresh_root).expanduser().resolve())
                except (OSError, RuntimeError, ValueError):
                    fresh_root = ""
                relative = str(fresh.get("file") or fresh.get("probable_file") or pointer.get("file") or "")
                relative = relative.replace("\\", "/")
                if (fresh_root != str(source_root.resolve())
                        or contained_relative_path(source_root, relative) != relative
                        or relative != str(cached_row.get("file") or "")
                        or str(fresh.get("source_sha256") or pointer.get("source_sha256") or "") != str(cached_row.get("source_sha256") or "")
                        or dict(fresh.get("line_range") or pointer.get("line_range") or {}) != dict(cached_row.get("line_range") or {})
                        or str(fresh.get("probable_class") or "") != str(cached_row.get("probable_class") or "")
                        or str(fresh.get("probable_method") or "") != str(cached_row.get("probable_method") or "")
                        or str(fresh.get("node_type") or "") != str(cached_row.get("node_type") or "")):
                    raise LookupError(f"Candidate source identity changed since consultation: {node_id}")
                if fresh.get("integrity") != "pass":
                    # The retained selector and current source identity have
                    # already matched exactly above. Keep the validator's
                    # rejection visible in the detail payload so a consumer
                    # can inspect why a candidate did not validate; do not
                    # turn a semantic/context failure into a stale-source
                    # lookup error or promote it to a recommendation.
                    fresh["recommendation"] = False
                    fresh["detail_validation_state"] = "validator_rejected"
                else:
                    fresh["recommendation"] = False
                selected.append(fresh)
            summary = fresh_projection.get("source_candidate_manifest_summary")
            summary = summary if isinstance(summary, dict) else {}
            summary = {
                **summary,
                "requested_candidate_ids": requested_ids,
                "materialized_candidate_ids": [
                    str(item.get("candidate_id") or item.get("node_id") or "")
                    for item in selected
                ],
                "history_scope": "parent_history_separate_no_child_candidate_link_inferred",
                "runtime_observation": "unknown",
            }
            if candidate_id:
                displayed_target = next((
                    target for target, presented_id, _collection
                    in _ranked_locality_candidates(projection)
                    if presented_id == candidate_id
                ), None)
                if isinstance(displayed_target, dict):
                    selected[0] = _merge_exact_locality_projection_evidence(
                        selected[0], displayed_target, source_root, candidate_id,
                    )
                candidate_detail = _candidate_at_retrieval(selected[0], source_root)
                if self._projection_response_views.get(key) == "locality_card.v3":
                    candidate_detail = _decorate_v3_candidate_detail(
                        candidate_detail, selected[0], source_root,
                    )
                return {
                    "schema": "pecs.projection_detail.v1",
                    "selection": {"projection_id": key, "kind": "candidate", "candidate_id": candidate_id, "fresh_materialization": True},
                    "candidate": candidate_detail,
                    "materialization_summary": summary,
                    "workspace_evidence_scope": projection.get("workspace_evidence_scope", {}),
                }
            stop = offset + limit
            return {
                "schema": "pecs.projection_detail.v1",
                "selection": {"projection_id": key, "kind": "candidate_page", "candidate_offset": offset, "candidate_limit": limit, "fresh_materialization": True},
                "total_candidates": len(cached_manifest),
                "candidates": [_candidate_at_retrieval(item, source_root) for item in selected],
                "next_offset": stop if stop < len(cached_manifest) else None,
                "materialization_summary": summary,
                "workspace_evidence_scope": projection.get("workspace_evidence_scope", {}),
            }
        if not selected_kinds:
            currentness_states = []
            for collection in (
                "runtime_targets", "advisory_localities", "source_candidates",
                "nested_source_candidates",
            ):
                targets = projection.get(collection)
                if not isinstance(targets, list):
                    continue
                qualified = []
                for target in targets:
                    if not isinstance(target, dict):
                        qualified.append(target)
                        continue
                    item = _candidate_at_retrieval(target, source_root)
                    currentness_states.append(
                        item["line_range_currentness_at_retrieval"]
                    )
                    qualified.append(item)
                projection[collection] = qualified
            if any(state == "stale_source_changed_since_consultation"
                   for state in currentness_states):
                projection_state = "stale_cached_source_ranges"
            elif currentness_states and all(
                state == "verified_unchanged_since_consultation"
                for state in currentness_states
            ):
                projection_state = "verified_unchanged_since_consultation"
            elif currentness_states:
                projection_state = "currentness_unverified"
            else:
                projection_state = "unknown_no_source_candidates"
            projection["source_currentness_at_retrieval"] = projection_state
            projection["human_readable_projection_currentness_at_retrieval"] = {
                "state": projection_state,
                "note": (
                    "The readable text is preserved from consultation time; use "
                    "candidate current_line_range only when its retrieval currentness "
                    "is verified_unchanged_since_consultation. A stale or unknown "
                    "range requires a fresh selective consultation."
                ),
            }
            return projection

        selection = {"projection_id": key}
        if candidate_page_selected:
            candidates = [
                item for item, _node_id, _collection
                in _ranked_locality_candidates(projection)
            ]
            start = candidate_offset or 0
            stop = start + (candidate_limit or 3)
            return {
                "schema": "pecs.projection_detail.v1",
                "selection": {
                    **selection, "kind": "candidate_page",
                    "candidate_offset": start, "candidate_limit": candidate_limit,
                },
                "total_candidates": len(candidates),
                "candidates": [
                    _candidate_at_retrieval(item, source_root)
                    for item in candidates[start:stop]
                ],
                "next_offset": stop if stop < len(candidates) else None,
            }
        if candidate_id:
            target = next(
                (
                    item for item in projection.get("runtime_targets", [])
                    if isinstance(item, dict) and item.get("node_id") == candidate_id
                ),
                None,
            )
            if target is None:
                target = next(
                    (
                        item for item in projection.get("advisory_localities", [])
                        if isinstance(item, dict)
                        and (item.get("node_id") or item.get("candidate_id")) == candidate_id
                    ),
                    None,
                )
            if target is None:
                target = next(
                    (
                        item for item in projection.get("source_candidates", [])
                        if isinstance(item, dict)
                        and (item.get("candidate_id") or item.get("node_id")) == candidate_id
                    ),
                    None,
                )
            if target is None:
                target = next(
                    (
                        item for item in projection.get("nested_source_candidates", [])
                        if isinstance(item, dict)
                        and (item.get("candidate_id") or item.get("node_id")) == candidate_id
                    ),
                    None,
                )
            if target is None:
                raise LookupError(f"Candidate not found in projection: {candidate_id}")
            candidate_detail = _candidate_at_retrieval(target, source_root)
            if self._projection_response_views.get(key) == "locality_card.v3":
                candidate_detail = _decorate_v3_candidate_detail(
                    candidate_detail, target, source_root,
                )
            return {
                "schema": "pecs.projection_detail.v1",
                "selection": {**selection, "kind": "candidate", "candidate_id": candidate_id},
                "locality_assessment": projection.get("locality_assessment"),
                "candidate": candidate_detail,
            }

        if episode_id:
            episode_matches = []
            for target in projection.get("runtime_targets", []):
                if not isinstance(target, dict):
                    continue
                evidence = target.get("candidate_bound_evidence", {})
                history = evidence.get("historical_evidence", {}) if isinstance(evidence, dict) else {}
                if not isinstance(history, dict):
                    continue
                for episode in history.get("episodes", []):
                    if isinstance(episode, dict) and episode.get("episode_id") == episode_id:
                        episode_matches.append((target.get("node_id"), episode))
            if not episode_matches:
                episode_evidence = projection.get("conversation_episode_evidence", {})
                if isinstance(episode_evidence, dict):
                    for episode in episode_evidence.get("episodes", []):
                        if isinstance(episode, dict) and episode.get("episode_id") == episode_id:
                            episode_matches.append((None, episode))
            if not episode_matches:
                workspace_scope = projection.get("workspace_evidence_scope", {})
                parent_history = workspace_scope.get("parent_history", {}) if isinstance(workspace_scope, dict) else {}
                decision_history = parent_history.get("decision_history", {}) if isinstance(parent_history, dict) else {}
                for report in decision_history.get("reports", []) if isinstance(decision_history, dict) else []:
                    if not isinstance(report, dict) or report.get("episode_id") != episode_id:
                        continue
                    episode = report.get("episode_detail")
                    if isinstance(episode, dict):
                        episode_matches.append((None, episode))
            if not episode_matches:
                raise LookupError(f"Episode not found in projection: {episode_id}")
            chain = projection.get("conversation_event_chain", {})
            edges = chain.get("edges", []) if isinstance(chain, dict) else []
            selected_edges = [
                edge for edge in edges
                if isinstance(edge, dict)
                and episode_id in (edge.get("from_episode_id"), edge.get("to_episode_id"))
            ]
            return {
                "schema": "pecs.projection_detail.v1",
                "selection": {**selection, "kind": "episode", "episode_id": episode_id},
                "episodes": [
                    {"candidate_id": node_id, "episode": episode}
                    for node_id, episode in episode_matches
                ],
                "edges": selected_edges,
                "edge_slice_truncated": bool(
                    isinstance(chain, dict) and chain.get("truncated")
                ),
            }

        required_source_fields = (
            source_thread_id,
            source_turn_id,
            source_message_id,
            source_sha256,
        )
        if not all(required_source_fields):
            raise ValueError(
                "source detail requires source_thread_id, source_turn_id, "
                "source_message_id and source_sha256"
            )
        expected_pointer = {
            "thread_id": source_thread_id,
            "turn_id": source_turn_id,
            "message_id": source_message_id,
            "text_sha256": source_sha256,
        }

        def pointer_is_present(value: Any) -> bool:
            if isinstance(value, dict):
                identities_match = all(
                    value.get(field) == expected
                    for field, expected in expected_pointer.items()
                    if field != "text_sha256"
                )
                hash_matches = (
                    value.get("text_sha256") or value.get("sha256")
                ) == expected_pointer["text_sha256"]
                if identities_match and hash_matches:
                    return True
                return any(pointer_is_present(child) for child in value.values())
            if isinstance(value, list):
                return any(pointer_is_present(child) for child in value)
            return False

        if not pointer_is_present(projection):
            raise LookupError("Source pointer is not present in the selected projection")
        offset = 0
        source_event = None
        coverage = None
        while True:
            page = self.history_audit(
                thread_ids=[source_thread_id],
                limit=100,
                offset=offset,
                full_text=False,
            )
            coverage = page.get("requested_thread_coverage", {}).get(source_thread_id)
            source_event = next(
                (
                    event for event in page.get("events", [])
                    if isinstance(event, dict)
                    and event.get("thread_id") == source_thread_id
                    and event.get("turn_id") == source_turn_id
                    and event.get("message_id") == source_message_id
                ),
                None,
            )
            if source_event is not None:
                break
            next_offset = page.get("next_offset")
            if next_offset is None:
                raise LookupError("Cited source message was not found in its thread")
            if not isinstance(next_offset, int) or next_offset <= offset:
                raise RuntimeError("History pagination did not advance")
            offset = next_offset
        if source_event.get("sha256") != source_sha256:
            raise ValueError("Cited source message hash does not match the projection pointer")
        return {
            "schema": "pecs.projection_detail.v1",
            "selection": {
                **selection,
                "kind": "source",
                "source_pointer": expected_pointer,
            },
            "source_state": page.get("source_state"),
            "thread_coverage": coverage,
            "source_event": source_event,
            "hash_verified": True,
            "history_paging": {
                "pages_scanned": offset // 100 + 1,
                "records_in_thread": page.get("matched_message_count"),
            },
        }

    # ------------------------------------------------------------------
    # Tool 3 — pecs_explain
    # ------------------------------------------------------------------

    def explain(self, query: str) -> Dict[str, Any]:
        """Delegate diagnostic explanation to the same owner as the CLI."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a nonblank string")
        from pecs_query.explain import explain_query
        return explain_query(self.workspace_root, query)

    # ------------------------------------------------------------------
    # Tool 4 — pecs_health
    # ------------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        """Return diagnostic health information for the current workspace."""
        pecs_dir = self._pecs_dir

        health_state = self._load_json(pecs_dir / "daemon_health.json", {})
        daemon_state = self._load_json(pecs_dir / "daemon_state.json", {})
        graph_validation = self._load_json(
            pecs_dir / "workspace_graph_validation.json", {}
        )
        registry_validation = self._load_json(
            pecs_dir / "workspace_registry_validation.json", {}
        )

        daemon_pid_file = pecs_dir / "daemon.pid"
        daemon_running = False
        daemon_pid = None
        try:
            raw, _pid_metadata = read_workspace_artifact(
                self.workspace_root, ".pecs/daemon.pid", max_bytes=256,
            )
            daemon_pid_present = True
            self._artifact_read_status["daemon.pid"] = {"state": "loaded"}
        except ManagedArtifactReadError as exc:
            daemon_pid_present = exc.reason != "artifact_missing"
            self._artifact_read_status["daemon.pid"] = {
                "state": "missing" if exc.reason == "artifact_missing" else "unavailable",
                "reason": exc.reason,
            }
            raw = b""
        if daemon_pid_present:
            try:
                raw = raw.decode("utf-8").strip()
                if raw.isdigit():
                    daemon_pid = int(raw)
                    if daemon_pid > 0:
                        if os.name == "nt":
                            # os.kill(pid, 0) is not a safe liveness probe on Windows.
                            import ctypes
                            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                            kernel.OpenProcess.restype = ctypes.c_void_p
                            kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
                            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                            kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
                            handle = kernel.OpenProcess(0x1000, False, daemon_pid)
                            if handle:
                                try:
                                    code = ctypes.c_ulong()
                                    daemon_running = bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
                                finally:
                                    kernel.CloseHandle(handle)
                            else:
                                daemon_running = None  # Access denied or unavailable, not proof of death.
                        else:
                            try:
                                os.kill(daemon_pid, 0)
                                daemon_running = True
                            except PermissionError:
                                daemon_running = None
                            except ProcessLookupError:
                                daemon_running = False
            except Exception:
                daemon_running = None

        from pecs_pro.daemon_authority import authoritative_daemon_status

        daemon_authority = authoritative_daemon_status(
            self.workspace_root, health_state
        )
        daemon_identity_verified = bool(daemon_authority.get("running"))
        reported_daemon_status = health_state.get("status", "unknown")
        if daemon_identity_verified:
            # A live workspace lease plus its matching health generation is
            # authoritative even when the caller cannot inspect the PID due to
            # OS permissions.
            daemon_running = True
            daemon_status = reported_daemon_status
        elif daemon_running is False:
            daemon_status = "stopped"
        else:
            daemon_status = "unverified"

        locality_index = self._load_json(pecs_dir / "locality_index.json", {})
        topology = self._load_json(pecs_dir / "topology_compact.json", {})
        source_index = self._load_json(
            pecs_dir / "source_symbol_index.json", {}
        )
        source_index_valid = bool(
            isinstance(source_index, dict)
            and source_index.get("schema") == "pecs.source_symbol_index.v1"
            and source_index.get("workspace_root") == str(self.workspace_root)
            and isinstance(source_index.get("files"), dict)
            and isinstance(source_index.get("symbol_lookup"), dict)
        )
        for artifact_name in ("workspace_graph.json", "workspace_registry.json"):
            self._load_json(pecs_dir / artifact_name, {})
        artifact_presence = {
            "workspace_graph_artifact_present": self._artifact_read_status.get("workspace_graph.json", {}).get("state") == "loaded",
            "workspace_registry_artifact_present": self._artifact_read_status.get("workspace_registry.json", {}).get("state") == "loaded",
            "locality_index_artifact_present": self._artifact_read_status.get("locality_index.json", {}).get("state") == "loaded",
            "topology_artifact_present": self._artifact_read_status.get("topology_compact.json", {}).get("state") == "loaded",
            "source_symbol_index_artifact_present": self._artifact_read_status.get("source_symbol_index.json", {}).get("state") == "loaded",
        }
        artifact_read_states = {
            name: str(status.get("state") or "unknown")
            for name, status in self._artifact_read_status.items()
        }

        return {
            "daemon_running": daemon_running,
            "daemon_pid": daemon_pid,
            "daemon_pid_file_present": daemon_pid_present,
            "daemon_identity_verified": daemon_identity_verified,
            "daemon_status": daemon_status,
            "daemon_reported_status": reported_daemon_status,
            "daemon_authority_reason": daemon_authority.get("reason"),
            "artifact_read_states": artifact_read_states,
            "daemon_version": health_state.get("daemon_version", "unknown"),
            "topology_ready": bool(health_state.get("topology_ready", False)),
            "retrieval_ready": bool(health_state.get("retrieval_ready", False)),
            "continuity_ready": bool(health_state.get("continuity_ready", False)),
            "workspace": str(self.workspace_root),
            "workspace_graph_valid": bool(
                graph_validation.get("valid", False)
            ),
            "workspace_registry_valid": bool(
                registry_validation.get("valid", False)
            ),
            "locality_entry_count": (
                len(locality_index) if isinstance(locality_index, dict) else 0
            ),
            "source_symbol_index_file_count": (
                len(source_index.get("files", {}))
                if isinstance(source_index, dict)
                and isinstance(source_index.get("files"), dict)
                else 0
            ),
            "source_symbol_index_valid": source_index_valid,
            "topology_edge_count": len(topology.get("edges", [])),
            "runtime_reachable_count": daemon_state.get(
                "runtime_reachable_count", 0
            ),
            "version": "1.0.0-alpha1",
            **artifact_presence,
        }
