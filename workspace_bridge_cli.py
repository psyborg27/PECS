from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional

from pecs_pro.persistence_guard import strict_no_write

from dataclasses import asdict
from pecs_pro.install_workspace_integration import (
    install_workspace,
    print_install_root_guidance,
    read_registered_workspaces,
    validate_dependencies,
)
from pecs_pro.upgrade_workspace_pipeline import (
    UpgradeWorkspacePipeline,
    retire_obsolete_workspace_assets,
)
from pecs_pro.secure_fs import atomic_write_text, ensure_private_dir, private_open
from pecs_pro.workspace_assets_manager import WorkspaceAssetsManager

logger = logging.getLogger(__name__)


def _workspace_has_existing_assets(workspace_root: Path) -> bool:
    if not (workspace_root / ".pecs").exists():
        return False

    markers = [
        workspace_root / ".pecs" / "config" / "install_root.json",
        workspace_root / ".vscode" / "tasks.json",
        workspace_root / ".continue" / "config.yaml",
        workspace_root / ".github" / "copilot-instructions.md",
    ]
    return any(path.exists() for path in markers)


def _append_bounded_jsonl(path: Path, record: Dict[str, Any], max_records: int) -> None:
    ensure_private_dir(path.parent)
    payload = json.dumps(record, ensure_ascii=True, sort_keys=True)
    with private_open(path, "a") as handle:
        handle.write(payload + "\n")

    if max_records <= 0:
        return

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return

    if len(lines) <= max_records:
        return

    trimmed = lines[-max_records:]
    atomic_write_text(path, "\n".join(trimmed) + "\n")


def _write_cli_output(path: Path, contents: str) -> None:
    atomic_write_text(path, contents)


def _new_stable_id() -> str:
    return str(uuid.uuid4())


def _append_lifecycle_record(
    workspace_root: Path,
    event: str,
    payload: Dict[str, Any],
    max_records: int = 1000,
) -> None:
    record = {
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "workspace_root": str(workspace_root),
        "event": event,
        "payload": payload,
    }
    _append_bounded_jsonl(
        workspace_root / ".pecs" / "logs" / "lifecycle_commands.jsonl",
        record,
        max_records,
    )


def _ensure_correlation_context(args: argparse.Namespace) -> None:
    if not getattr(args, "trace_id", None):
        args.trace_id = _new_stable_id()
    if not getattr(args, "request_id", None):
        args.request_id = _new_stable_id()
    if not getattr(args, "causality_chain_id", None):
        args.causality_chain_id = args.trace_id


def _build_session_lineage(args: argparse.Namespace) -> Dict[str, Any]:
    workspace_root = Path(args.workspace_root).resolve()
    return {
        "workspace_id": hashlib.sha256(str(workspace_root).encode("utf-8")).hexdigest(),
        "session_id": str(args.session_id or ""),
        "query_source": str(args.query_source or ""),
        "profile_class": str(args.profile_class or ""),
        "local_vs_frontier": str(args.local_vs_frontier or ""),
        "request_id": str(getattr(args, "request_id", "")),
        "trace_id": str(getattr(args, "trace_id", "")),
        "causality_chain_id": str(getattr(args, "causality_chain_id", "")),
    }


def _capture_projection_observation(args: argparse.Namespace) -> Dict[str, Any]:
    try:
        from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
    except Exception:
        try:
            from PECS.integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
        except Exception:
            from pecs_pro.integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

    workspace_root = Path(args.workspace_root).resolve()
    missing_identity_fields: List[str] = []
    if not str(args.model_name or "").strip():
        missing_identity_fields.append("model_name")
    if not str(args.model_source or args.provider or "").strip():
        missing_identity_fields.append("provider_or_source")
    if not str(args.profile_class or "").strip():
        missing_identity_fields.append("profile_class")
    if not str(args.local_vs_frontier or "").strip():
        missing_identity_fields.append("local_vs_frontier")

    unknown_model_identity = bool(missing_identity_fields)
    if unknown_model_identity:
        logger.warning(
            "unknown_model_identity: missing=%s; conservative shaping will be used",
            ",".join(missing_identity_fields),
        )

    projection = PECSLiteRuntimeAdapter.build_projection_safe(
        str(workspace_root),
        query=args.query,
        model_name=args.model_name,
        model_source=args.model_source,
        context_window=args.context_window,
        model_size=args.model_size,
        provider=args.provider,
        profile_class=str(args.profile_class or ""),
        local_vs_frontier=str(args.local_vs_frontier or ""),
        reasoning_capability_class=str(args.reasoning_capability_class or ""),
        query_source=args.query_source,
    )

    observability = projection.get("final_emission_observability", {}) or {}
    telemetry = projection.get("pecs_lite_telemetry", {}) or {}
    runtime_targets = projection.get("runtime_targets", []) or []
    secondary_neighbors = projection.get("secondary_neighbors", []) or []
    emitted = projection.get("emitted_advisory_cognition", {}) or {}
    discarded = projection.get("discarded_cognition_summary", {}) or {}
    shaping_losses = projection.get("shaping_losses", {}) or {}
    advisories = emitted.get("advisories", []) if isinstance(emitted, dict) else []

    workspace_id = hashlib.sha256(str(workspace_root).encode("utf-8")).hexdigest()
    snapshot = {
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "session_lineage": {
            "workspace_id": workspace_id,
            "session_id": str(observability.get("session_id", "") or args.session_id),
            "query_source": args.query_source,
        },
        "workspace_root": str(workspace_root),
        "query": args.query,
        "adapter": "PECSLiteRuntimeAdapter",
        "model": {
            "name": args.model_name,
            "source": args.model_source,
            "provider": args.provider,
            "provider_or_source": str(args.model_source or args.provider or ""),
            "runtime_origin": str(args.provider or args.model_source or ""),
            "size": args.model_size,
            "context_window": args.context_window,
            "profile_class": str(args.profile_class or ""),
            "local_vs_frontier": str(args.local_vs_frontier or ""),
            "reasoning_capability_class": str(args.reasoning_capability_class or ""),
            "unknown_model_identity": unknown_model_identity,
            "identity_missing_fields": missing_identity_fields,
        },
        "profile": observability.get("selected_projection_profile", "unknown"),
        "runtime_targets": runtime_targets,
        "secondary_neighbors": secondary_neighbors,
        "runtime_target_count": len(runtime_targets),
        "secondary_neighbor_count": len(secondary_neighbors),
        "emitted_advisory_cognition": emitted,
        "discarded_cognition_summary": discarded,
        "shaping_losses": shaping_losses,
        "advisory_reasoning": advisories,
        "payload_size_exact": len(json.dumps(projection, sort_keys=True, default=str)),
        "payload_compression": {
            "continuity_size": telemetry.get("continuity_size", 0),
            "compressed_continuity_size": telemetry.get("compressed_continuity_size", 0),
        },
        "projection_size": telemetry.get("payload_size", 0),
        "token_budget_selected": observability.get("token_budget_selected", 0),
        "suppression_reason_breakdown": observability.get("suppression_reason_breakdown", {}),
        "advisory_signal_priority": observability.get("advisory_signal_priority", []),
        "authority_confidence_band": observability.get("authority_confidence_band", "low"),
        "cognition_density_score": observability.get("cognition_density_score", 0.0),
        "topology_noise_ratio": observability.get("topology_noise_ratio", 0.0),
        "reconstructed_lineage_density": observability.get("reconstructed_lineage_density", 0.0),
        "continuity_reconstruction_confidence": observability.get("continuity_reconstruction_confidence", 0.0),
        "historical_engineering_gravity": observability.get("historical_engineering_gravity", 0.0),
        "continuity_condensation_score": observability.get("continuity_condensation_score", 0.0),
        "protected_authority_reinforcement": observability.get("protected_authority_reinforcement", {}),
        "lineage_fragmentation_score": observability.get("lineage_fragmentation_score", 0.0),
        "canonical_authority_clusters": observability.get("canonical_authority_clusters", []),
    }
    return snapshot


def _cmd_observe_projection_snapshot(args: argparse.Namespace) -> None:
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    _ensure_correlation_context(args)
    projection_id = _new_stable_id()
    snapshot_event_id = _new_stable_id()
    _append_lifecycle_record(
        workspace_root,
        "observe_projection_snapshot_started",
        {
            "event_id": snapshot_event_id,
            "parent_event_id": getattr(args, "parent_event_id", ""),
            "request_id": args.request_id,
            "trace_id": args.trace_id,
            "causality_chain_id": args.causality_chain_id,
            "projection_id": projection_id,
            "query": args.query,
            "query_source": args.query_source,
            "model_name": args.model_name,
            "profile_class": args.profile_class,
            "local_vs_frontier": args.local_vs_frontier,
            "session_id": args.session_id,
            "workspace_root": str(workspace_root),
        },
    )
    try:
        snapshot = _capture_projection_observation(args)
        snapshot["request_id"] = args.request_id
        snapshot["trace_id"] = args.trace_id
        snapshot["causality_chain_id"] = args.causality_chain_id
        snapshot["projection_id"] = projection_id
        snapshot["parent_event_id"] = snapshot_event_id
        snapshot["session_lineage"] = _build_session_lineage(args)
        observation_dir = workspace_root / ".pecs" / "logs" / "observation"
        projection_log = observation_dir / "projection_snapshot.jsonl"
        emitted_log = observation_dir / "emitted_envelope.jsonl"

        _append_bounded_jsonl(projection_log, snapshot, args.max_records)
        _append_bounded_jsonl(
            emitted_log,
            {
                "timestamp": snapshot["timestamp"],
                "session_lineage": snapshot["session_lineage"],
                "query": snapshot["query"],
                "adapter": snapshot["adapter"],
                "model": snapshot["model"],
                "profile": snapshot["profile"],
                "request_id": snapshot["request_id"],
                "trace_id": snapshot["trace_id"],
                "projection_id": snapshot["projection_id"],
                "causality_chain_id": snapshot["causality_chain_id"],
                "parent_event_id": snapshot["parent_event_id"],
                "emitted_advisory_cognition": snapshot["emitted_advisory_cognition"],
                "discarded_cognition_summary": snapshot["discarded_cognition_summary"],
                "shaping_losses": snapshot["shaping_losses"],
                "suppression_reason_breakdown": snapshot.get("suppression_reason_breakdown", {}),
                "advisory_signal_priority": snapshot.get("advisory_signal_priority", []),
                "authority_confidence_band": snapshot.get("authority_confidence_band", "low"),
                "cognition_density_score": snapshot.get("cognition_density_score", 0.0),
                "topology_noise_ratio": snapshot.get("topology_noise_ratio", 0.0),
                "reconstructed_lineage_density": snapshot.get("reconstructed_lineage_density", 0.0),
                "continuity_reconstruction_confidence": snapshot.get("continuity_reconstruction_confidence", 0.0),
                "historical_engineering_gravity": snapshot.get("historical_engineering_gravity", 0.0),
                "continuity_condensation_score": snapshot.get("continuity_condensation_score", 0.0),
                "protected_authority_reinforcement": snapshot.get("protected_authority_reinforcement", {}),
                "lineage_fragmentation_score": snapshot.get("lineage_fragmentation_score", 0.0),
                "canonical_authority_clusters": snapshot.get("canonical_authority_clusters", []),
                "payload_size_exact": snapshot["payload_size_exact"],
            },
            args.max_records,
        )
        logger.info(f"Projection observation snapshot written: {projection_log}")
        logger.info(f"Emitted envelope snapshot written: {emitted_log}")
        _append_lifecycle_record(
            workspace_root,
            "observe_projection_snapshot_completed",
            {
                "event_id": _new_stable_id(),
                "parent_event_id": snapshot_event_id,
                "request_id": args.request_id,
                "trace_id": args.trace_id,
                "causality_chain_id": args.causality_chain_id,
                "projection_id": projection_id,
                "query": args.query,
                "query_source": args.query_source,
                "model_name": args.model_name,
                "profile_class": args.profile_class,
                "local_vs_frontier": args.local_vs_frontier,
                "session_id": args.session_id,
                "projection_log": str(projection_log),
                "emitted_log": str(emitted_log),
                "workspace_root": str(workspace_root),
            },
        )
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "observe_projection_snapshot_failed",
            {
                "event_id": _new_stable_id(),
                "parent_event_id": snapshot_event_id,
                "request_id": args.request_id,
                "trace_id": args.trace_id,
                "causality_chain_id": args.causality_chain_id,
                "projection_id": projection_id,
                "query": args.query,
                "query_source": args.query_source,
                "model_name": args.model_name,
                "profile_class": args.profile_class,
                "local_vs_frontier": args.local_vs_frontier,
                "session_id": args.session_id,
                "error": str(e),
                "workspace_root": str(workspace_root),
            },
        )
        logger.error(f"Projection observation snapshot failed: {e}")
        sys.exit(1)


def _cmd_observe_projection_daemon(args: argparse.Namespace) -> None:
    if args.iterations <= 0:
        logger.error("--iterations must be greater than 0")
        sys.exit(1)

    workspace_root = Path(args.workspace_root).resolve()
    request_id = _new_stable_id()
    trace_id = _new_stable_id()
    causality_chain_id = trace_id
    args.request_id = request_id
    args.trace_id = trace_id
    args.causality_chain_id = causality_chain_id
    daemon_event_id = _new_stable_id()
    args.parent_event_id = daemon_event_id
    _append_lifecycle_record(
        workspace_root,
        "observe_projection_daemon_started",
        {
            "event_id": daemon_event_id,
            "request_id": request_id,
            "trace_id": trace_id,
            "causality_chain_id": causality_chain_id,
            "query": args.query,
            "query_source": args.query_source,
            "model_name": args.model_name,
            "profile_class": args.profile_class,
            "local_vs_frontier": args.local_vs_frontier,
            "session_id": args.session_id,
            "iterations": args.iterations,
            "interval_seconds": args.interval_seconds,
            "workspace_root": str(workspace_root),
        },
    )

    for iteration in range(args.iterations):
        _cmd_observe_projection_snapshot(args)
        if iteration < args.iterations - 1:
            time.sleep(args.interval_seconds)

    _append_lifecycle_record(
        Path(args.workspace_root).resolve(),
        "observe_projection_daemon_completed",
        {
            "event_id": _new_stable_id(),
            "parent_event_id": daemon_event_id,
            "request_id": args.request_id,
            "trace_id": args.trace_id,
            "causality_chain_id": args.causality_chain_id,
            "query": args.query,
            "query_source": args.query_source,
            "session_id": args.session_id,
            "profile_class": args.profile_class,
            "local_vs_frontier": args.local_vs_frontier,
            "iterations": args.iterations,
            "workspace_root": args.workspace_root,
        },
    )


def _cmd_history_audit(args: argparse.Namespace) -> None:
    from integrations.pecs_service_facade import PECSServiceFacade
    result = PECSServiceFacade(str(Path(args.workspace_root).resolve())).history_audit(
        query=args.query, thread_ids=args.thread_id, limit=args.limit,
        offset=args.offset, full_text=args.full_text)
    print(json.dumps(result, indent=2, ensure_ascii=False))


def _source_identity_diagnostic(workspace_root: Path, projection: Dict[str, Any],
                                trace_source_ids: List[str]) -> Dict[str, Any]:
    """Trace requested identities across same-run candidate lanes only."""
    manifest = projection.get("source_candidate_manifest", [])
    manifest = manifest if isinstance(manifest, list) else []
    lanes: Dict[str, List[Any]] = {}
    lanes["source_candidate_manifest"] = manifest
    for lane in (
        "source_candidates", "runtime_targets", "advisory_localities",
        "nested_source_candidates",
    ):
        rows = projection.get(lane, [])
        lanes[lane] = rows if isinstance(rows, list) else []

    def details(row: Any) -> Dict[str, Any]:
        if not isinstance(row, dict):
            return {}
        pointer = row.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        candidate_id = str(
            row.get("candidate_id") or row.get("node_id")
            or pointer.get("node_id") or ""
        )
        aliases = row.get("candidate_aliases")
        checks = row.get("validation_checks")
        checks = checks if isinstance(checks, dict) else {}
        evidence = row.get("source_behavior_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        roles = row.get("candidate_roles")
        actions = row.get("matched_functional_actions")
        subjects = row.get("matched_functional_subjects")
        concepts = row.get("matched_query_concepts")
        context_dimensions = row.get("matched_context_dimensions")
        graph_support = row.get("same_scope_graph_support")
        lightweight = row.get("lightweight_evidence")
        lightweight = lightweight if isinstance(lightweight, dict) else {}

        def recorded(value: Any, key_present: bool) -> Dict[str, Any]:
            if not key_present:
                return {"state": "not_recorded", "value": None}
            return {"state": "available", "value": value}

        integrity = row.get("integrity")
        source_currentness = row.get("source_currentness")
        if integrity in {"pass", "fail"}:
            validation_state = str(integrity)
        elif checks.get("current_source_identity") in {"pass", "fail"}:
            validation_state = str(checks["current_source_identity"])
        elif row.get("materialization_state") == "unvalidated_deferred":
            validation_state = "not_reached"
        else:
            validation_state = "unknown"

        lexical_score = row.get("lightweight_score")
        if lexical_score is None:
            lexical_score = lightweight.get("matched_concept_count")
        behavior_state = evidence.get("state")
        behavior_effective = (
            behavior_state == "supported" if behavior_state is not None else None
        )
        return {
            "candidate_id": candidate_id or None,
            "candidate_aliases": list(aliases) if isinstance(aliases, list) else None,
            "file": str(row.get("file") or row.get("file_path") or pointer.get("file") or ""),
            "symbol": str(
                row.get("symbol_name") or row.get("probable_method")
                or row.get("method_name") or row.get("symbol") or ""
            ),
            "sha256": str(row.get("source_sha256") or pointer.get("source_sha256") or ""),
            "line_range": row.get("line_range") or pointer.get("line_range"),
            "materialization_state": row.get("materialization_state") or "not_recorded",
            "validation": {
                "state": validation_state,
                "integrity": integrity if integrity in {"pass", "fail"} else "unknown",
                "source_currentness": source_currentness or "unknown",
                "current_source_identity": checks.get("current_source_identity", "not_recorded"),
            },
            "manifest_rank_features": {
                "contextual_behavior": {
                    "state": behavior_state or "not_recorded",
                    "effective_sort_value": behavior_effective,
                },
                "same_scope_graph_support": {
                    **recorded(graph_support, isinstance(graph_support, bool)),
                    "effective_sort_value": graph_support if isinstance(graph_support, bool) else None,
                },
                "nested_copy_role": {
                    **recorded(
                        "nested_workspace_copy" in roles if isinstance(roles, list) else None,
                        isinstance(roles, list),
                    ),
                    "effective_sort_value": (
                        "nested_workspace_copy" in roles if isinstance(roles, list) else None
                    ),
                },
                "functional_actions": {
                    **recorded(actions, isinstance(actions, list)),
                    "effective_match_count": len(actions) if isinstance(actions, list) else None,
                },
                "functional_subjects": {
                    **recorded(subjects, isinstance(subjects, list)),
                    "effective_match_count": len(subjects) if isinstance(subjects, list) else None,
                },
                "lexical_context": {
                    "state": "available" if (
                        isinstance(concepts, list) and isinstance(context_dimensions, list)
                    ) else "not_recorded",
                    "lightweight_score": lexical_score,
                    "matched_concepts": concepts if isinstance(concepts, list) else None,
                    "matched_context_dimensions": (
                        context_dimensions if isinstance(context_dimensions, list) else None
                    ),
                },
            },
        }

    workspace_path = str(workspace_root.resolve()).replace("\\", "/").rstrip("/")

    def workspace_relative(path: str) -> str:
        normalized = path.replace("\\", "/")
        prefix = workspace_path + "/"
        if normalized.startswith(prefix):
            return normalized[len(prefix):]
        return normalized.removeprefix("./")

    def matches(identity: str, rows: List[Any]) -> List[tuple[int, Dict[str, Any]]]:
        requested, separator, digest = identity.partition("|")
        expected_path, sep, expected_symbol = requested.rpartition("::")
        if not sep:
            expected_path, expected_symbol = "", requested
        expected_path = workspace_relative(expected_path)
        expected_symbol = expected_symbol.rsplit(".", 1)[-1].casefold()
        found = []
        for index, row in enumerate(rows, 1):
            item = details(row)
            if not item:
                continue
            actual_symbol = item["symbol"].rsplit(".", 1)[-1].casefold()
            actual_path = workspace_relative(item["file"])
            path_matches = not expected_path or actual_path == expected_path
            hash_matches = not separator or item["sha256"].casefold() == digest.casefold()
            if expected_symbol and actual_symbol == expected_symbol and path_matches and hash_matches:
                found.append((index, item))
        return found

    compact = (
        projection.get("human_readable_projection")
        or projection.get("projection_card")
        or projection.get("compact_projection")
        or ""
    )
    compact_text = compact if isinstance(compact, str) else json.dumps(compact, ensure_ascii=False)
    compact_lines = compact_text.replace("\\", "/").splitlines()

    trace: Dict[str, Any] = {
        "opt_in": True,
        "scope": "same_run_projection",
        "workspace_root": str(workspace_root.resolve()),
        "identities": {},
    }

    for identity in trace_source_ids[:10]:
        manifest_hits = matches(identity, manifest)
        lane_hits = {
            lane: matches(identity, rows)
            for lane, rows in lanes.items()
        }
        present_lanes = {
            lane: hits for lane, hits in lane_hits.items() if hits
        }
        discovery_hits = manifest_hits or [
            hit for hits in present_lanes.values() for hit in hits
        ]
        if discovery_hits:
            discovery = {
                "identity": identity, "rank": None, "disposition": "retained",
                "evidence": [
                    {"collection": "source_candidate_manifest", **manifest_hits[0][1]}
                    if manifest_hits else
                    {"collection": next(iter(present_lanes)), **discovery_hits[0][1]}
                ],
                "reason": "identity is present in same-run manifest or candidate lane",
            }
        else:
            discovery = {
                "identity": identity, "rank": None, "disposition": "not_retained",
                "evidence": [],
                "reason": "identity is absent from the returned same-run manifest and candidate lanes",
            }

        if manifest_hits:
            manifest_rank, manifest_item = manifest_hits[0]
            ordering = {
                "identity": identity,
                "rank": manifest_item.get("manifest_rank") or manifest_rank,
                "disposition": "retained", "evidence": [manifest_item],
                "reason": "rank is this run's one-based source-manifest position",
            }
            declared_state = manifest_item.get("materialization_state")
            source_lane_hits = lane_hits["source_candidates"] or lane_hits["nested_source_candidates"]
            if source_lane_hits:
                materialization = {
                    "identity": identity, "rank": ordering["rank"],
                    "disposition": "materialized",
                    "evidence": [{"collection": (
                        "source_candidates" if lane_hits["source_candidates"]
                        else "nested_source_candidates"
                    ), **source_lane_hits[0][1]}],
                    "reason": "identity is present in a materialized source-candidate lane",
                }
                validation = {
                    "identity": identity, "rank": ordering["rank"],
                    "disposition": source_lane_hits[0][1]["validation"]["state"],
                    "evidence": [{"collection": (
                        "source_candidates" if lane_hits["source_candidates"]
                        else "nested_source_candidates"
                    ), **source_lane_hits[0][1]}],
                    "reason": "validation state is from that same source-candidate record",
                }
            elif declared_state in {"unvalidated_deferred", "deferred"}:
                materialization = {
                    "identity": identity, "rank": ordering["rank"],
                    "disposition": "deferred", "evidence": [manifest_item],
                    "reason": "manifest marks this source-candidate row deferred",
                }
                validation = {
                    "identity": identity, "rank": ordering["rank"],
                    "disposition": "not_reached", "evidence": [],
                    "reason": "source-manifest materialization did not reach validation",
                }
            else:
                materialization = {
                    "identity": identity, "rank": ordering["rank"],
                    "disposition": "not_established", "evidence": [manifest_item],
                    "reason": "manifest has no recognized materialization state",
                }
                validation = {
                    "identity": identity, "rank": ordering["rank"],
                    "disposition": "unknown", "evidence": [],
                    "reason": "no same-lane validation state was recorded",
                }
        else:
            ordering = {
                "identity": identity, "rank": None, "disposition": "not_reached",
                "evidence": [], "reason": "no source-manifest row was returned",
            }
            materialization = {
                "identity": identity, "rank": None, "disposition": "unknown",
                "evidence": [], "reason": "source-manifest rank/materialization unavailable",
            }
            validation = {
                "identity": identity, "rank": None, "disposition": "unknown",
                "evidence": [], "reason": "no source-manifest validation state available",
            }

        requested_value, hash_separator, _ = identity.partition("|")
        requested_path, separator, requested_symbol = requested_value.rpartition("::")
        if not separator:
            requested_path, requested_symbol = "", requested_value
        requested_path = workspace_relative(requested_path)
        requested_symbol = requested_symbol.rsplit(".", 1)[-1]
        symbol_pattern = re.compile(r"\b" + re.escape(requested_symbol) + r"\b")
        path_pattern = None
        if requested_path:
            path_prefix = "" if requested_path.startswith("/") else rf"(?:{re.escape(workspace_path)}/|\./)?"
            path_pattern = re.compile(
                rf"(?<![\w./-]){path_prefix}{re.escape(requested_path)}(?![\w./-])"
            )
        card_matches = [
            (int(match.group(1)), line)
            for line in compact_lines
            if (match := re.match(r"^\s*(\d+)\.\s+", line))
            and requested_symbol
            and symbol_pattern.search(line)
            and (path_pattern is None or path_pattern.search(line))
        ]
        identity_lane_hits = [
            (lane, hits[0][1])
            for lane, hits in lane_hits.items()
            if lane != "source_candidate_manifest" and hits
        ]
        if card_matches:
            rank, _card_line = card_matches[0]
            lane_names = [lane for lane, _item in identity_lane_hits]
            contributing_lane = lane_names[0] if len(lane_names) == 1 else (
                "multiple_lanes" if lane_names else "not_recorded"
            )
            final_item = identity_lane_hits[0][1] if identity_lane_hits else {}
            selection = {
                "identity": identity, "rank": rank, "disposition": "selected",
                "contributing_lane": contributing_lane,
                "candidate_id": final_item.get("candidate_id"),
                "evidence": [final_item] if final_item else [
                    {"projection_field": "human_readable_projection"}
                ],
                "reason": (
                    "rank is read from the already-produced compact candidate card; "
                    "lane is reported only when recorded"
                ),
            }
        else:
            selection = {
                "identity": identity, "rank": None, "disposition": "not_selected",
                "contributing_lane": None, "evidence": [],
                "reason": (
                    "identity is absent from numbered entries in the already-produced "
                    "compact candidate card"
                ),
            }

        compact_has_identity = bool(
            requested_symbol
            and (not hash_separator or manifest_hits or any(present_lanes.values()))
            and any(
                symbol_pattern.search(line) and (path_pattern is None or path_pattern.search(line))
                for line in compact_text.splitlines()
            )
        )
        compaction = {
            "identity": identity, "rank": selection.get("rank"),
            "disposition": "present" if compact_has_identity else "omitted",
            "evidence": [{"projection_field": "human_readable_projection"}] if compact_has_identity else [],
            "reason": "identity appears in compact projection" if compact_has_identity else "identity does not appear in compact projection",
        }

        lane_trace: Dict[str, Any] = {}
        for lane, rows in lane_hits.items():
            if rows:
                lane_trace[lane] = {
                    "disposition": "present",
                    "rank": rows[0][0],
                    "candidate": rows[0][1],
                }
            else:
                lane_trace[lane] = {
                    "disposition": "not_present",
                    "rank": None,
                    "candidate": None,
                }
        trace["identities"][identity] = {
            "discovery": discovery,
            "manifest_ordering": ordering,
            "materialization": materialization,
            "validation": validation,
            "selection": selection,
            "compaction": compaction,
            "collection_lanes": lane_trace,
        }
    return trace

def _cmd_consult(args: argparse.Namespace) -> None:
    """
    Canonical consumer-facing PECS query command.

    Hides all implementation detail from AI consumers. The consumer executes
    ONE command::

        pecs consult <workspace> --query "what does this module do" --source continue

    Returns a JSON projection with runtime targets, secondary neighbors,
    status, and telemetry.
    """
    workspace_root = (
        Path(args.workspace_root).resolve()
        if args.workspace_root
        else Path.cwd()
    )
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    response_view = str(getattr(args, "response_view", "") or "")
    if response_view and getattr(args, "output", ""):
        logger.error("--response-view cannot be combined with --output")
        sys.exit(2)

    query = args.query or "runtime locality"
    query_source = args.source or "consumer"
    profile = args.profile or "medium"
    request_id = _new_stable_id()

    try:
        from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
        from integrations.consumer_integration_core import run_external_consultations
    except ImportError:
        try:
            from pecs_pro.integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
        except ImportError:
            logger.error("PECS-LITE runtime adapter not available")
            sys.exit(1)

    no_write = bool(getattr(args, "no_write", False))
    # STRICT_NO_WRITE must cover the whole CLI consultation, including the
    # downstream telemetry emitted by run_external_consultations().
    try:
        with (strict_no_write() if no_write else nullcontext()):
            projection = run_external_consultations(
                PECSLiteRuntimeAdapter.build_projection_safe,
                query=query,
                workspace_root=str(workspace_root),
                model_name=args.model_name or "",
                model_source=args.model_source or "",
                context_window=args.context_window,
                model_size=args.model_size or "medium",
                provider=args.provider or "",
                profile_class=profile,
                local_vs_frontier=args.local_vs_frontier or "unknown",
                reasoning_capability_class=args.reasoning_capability_class or "unknown",
                query_source=query_source,
                request_id=request_id,
                no_write=no_write,
            )
    except Exception:
        from integrations.consumer_output import failure_consult_result
        projection = failure_consult_result()

    trace_source_ids = list(getattr(args, "trace_source_ids", []) or [])
    if trace_source_ids and isinstance(projection, dict):
        projection = dict(projection)
        projection["source_identity_diagnostic"] = _source_identity_diagnostic(
            workspace_root,
            projection,
            trace_source_ids,
        )

    full_response = bool(getattr(args, "full_response", False) or args.output)
    if full_response:
        output = json.dumps(projection, indent=2, sort_keys=True)
    elif response_view == "locality_card.v3":
        from integrations.consumer_output_v3 import (
            compact_locality_card_v3_for_mcp,
            locality_card_v3_text,
        )
        try:
            with (strict_no_write() if no_write else nullcontext()):
                card = compact_locality_card_v3_for_mcp(
                    projection,
                    projection_id=str(projection.get("projection_id") or ""),
                    workspace_root=str(workspace_root),
                )
                output = locality_card_v3_text(card)
        except Exception:
            output = "PECS LOCALITY v3 unavailable: safe projection rendering failed."
    else:
        from integrations.consumer_output import compact_consult_result, failure_consult_result
        try:
            # Compact card assembly may perform additional read-only evidence
            # lookups (including artifact-load diagnostics). Keep strict
            # no-write active through this final projection stage too.
            with (strict_no_write() if no_write else nullcontext()):
                output = json.dumps(
                    compact_consult_result(
                        projection,
                        workspace_root=str(workspace_root),
                    ),
                    ensure_ascii=True,
                    separators=(",", ":"),
                )
        except Exception:
            output = json.dumps(failure_consult_result(), ensure_ascii=True, separators=(",", ":"))
    if getattr(args, "no_write", False):
        if args.output:
            logger.warning(
                "--no-write takes precedence over --output; writing to stdout instead"
            )
        print(output)
    elif args.output:
        _write_cli_output(Path(args.output), output)
    else:
        print(output)


def _run_workspace_bridge(workspace_root: Path, command: str) -> None:
    """Run workspace bridge command by importing from installed PECS runtime.

    Breaks the circular dependency pattern: instead of calling the workspace-local
    bridge runner (which then called local copies of the scripts), this imports
    directly from the installed ``scripts`` package. The workspace-local bridge
    runner (run_bridge.py) is a thin CLI for VS Code task invocation that also
    delegates to the installed runtime via ``python -m workspace_bridge_cli``.
    """
    if command == "refresh":
        from scripts.export_workspace_continuity import export_workspace_continuity
        result = export_workspace_continuity(workspace_root)
        logger.debug("Bridge refresh completed: %d artifacts written", len(result) if isinstance(result, dict) else 0)
    elif command == "validate":
        from scripts.validate_workspace_continuity import validate_workspace_continuity
        result = validate_workspace_continuity(workspace_root)
        logger.debug("Bridge validate completed")
    else:
        raise ValueError(f"Unknown bridge command: {command}")


def _run_producer_topology_refresh(workspace_root: Path) -> Dict[str, Any]:
    """Rebuild bounded producer topology through a generation-bound transaction.

    The daemon's maintenance authority owns the complete publication:
    acquire generation G, produce locality/topology, publish the currentness
    marker bound to G, verify the marker against G, then release G.  Only after
    that transaction is conclusively verified is the persistent daemon restarted,
    so no replacement producer can acquire a new generation mid-flight.  A
    failed transaction is never converted into success by a replacement daemon.
    """
    from run_pecs_pro import PECSProRuntime
    from runtime.daemon.workspace_continuity_daemon import WorkspaceContinuityDaemon

    from pecs_pro.daemon_authority import discover_workspace_daemons

    daemon_was_running = bool(discover_workspace_daemons(workspace_root))

    if daemon_was_running:
        _stop_workspace_daemon(workspace_root)

    components = PECSProRuntime(workspace_root=workspace_root).initialize()
    daemon = WorkspaceContinuityDaemon(
        workspace_root=workspace_root,
        runtime_session=components["runtime_session"],
        compact_builder=components["compact_builder"],
    )
    marker = daemon.run_maintenance_publication()
    # The transient producer's health payload must never be mistaken for
    # readiness of a subsequently launched service.
    (workspace_root / ".pecs" / "daemon_health.json").unlink(missing_ok=True)
    # Only after the maintenance transaction is conclusively verified may the
    # persistent daemon acquire a new authority generation.
    if daemon_was_running:
        _start_workspace_daemon(workspace_root)
    return marker


def _is_process_running(pid: int) -> bool:
    if os.name == "nt":
        from pecs_pro.daemon_authority import process_start_identity

        return process_start_identity(pid) is not None
    try:
        subprocess.run(["kill", "-0", str(pid)], check=True, capture_output=True)
        return True
    except Exception:
        return False


def _read_pid_file(pid_file: Path) -> Optional[int]:
    try:
        raw = pid_file.read_text(encoding="utf-8")
    except OSError:
        return None

    pid_text = raw.strip()
    if (pid_text.startswith('"') and pid_text.endswith('"')) or (
        pid_text.startswith("'") and pid_text.endswith("'")
    ):
        pid_text = pid_text[1:-1].strip()

    pid_text = pid_text.strip()
    if pid_text.isdigit():
        return int(pid_text)
    return None


def _start_workspace_daemon(workspace_root: Path) -> None:
    from pecs_pro.daemon_authority import (
        WorkspaceAuthority,
        authority_lock_is_held,
        discover_workspace_daemons,
    )

    existing_daemons = discover_workspace_daemons(workspace_root)
    if existing_daemons:
        logger.info(
            "Verified PECS daemon already owns %s (PID(s) %s)",
            workspace_root,
            ", ".join(str(item.pid) for item in existing_daemons),
        )
        return

    authority = WorkspaceAuthority.active_record(workspace_root)
    if (
        authority.get("kind") == "daemon"
        and authority.get("workspace_root") == str(workspace_root.resolve())
        and isinstance(authority.get("pid"), int)
        and authority_lock_is_held(workspace_root)
    ):
        pid_file = workspace_root / ".pecs" / "daemon.pid"
        atomic_write_text(pid_file, str(authority["pid"]))
        logger.info(
            "Verified live PECS daemon authority for %s (PID %s); restored legacy PID file",
            workspace_root,
            authority["pid"],
        )
        return
    shell_daemon = workspace_root / ".pecs" / "run_pecs_daemon.sh"
    cmd_daemon = workspace_root / ".pecs" / "run_pecs_daemon.cmd"
    ps1_daemon = workspace_root / ".pecs" / "run_pecs_daemon.ps1"

    if not shell_daemon.exists() and not cmd_daemon.exists() and not ps1_daemon.exists():
        raise FileNotFoundError(
            "Workspace daemon launcher missing: .pecs/run_pecs_daemon.(sh|cmd|ps1). Run install-workspace-assets or bootstrap-workspace first."
        )

    pid_file = workspace_root / ".pecs" / "daemon.pid"
    if pid_file.exists():
        try:
            pid = _read_pid_file(pid_file)
            if pid is not None and _is_process_running(pid):
                logger.info(f"Daemon already running (PID {pid})")
                return
            logger.warning("Stale daemon PID file found. Removing and restarting daemon.")
            pid_file.unlink(missing_ok=True)
        except Exception:
            pid_file.unlink(missing_ok=True)

    launch_cmd = None
    if os.name == "nt":
        if cmd_daemon.exists():
            launch_cmd = [str(cmd_daemon), str(workspace_root)]
        elif ps1_daemon.exists():
            powershell_exe = shutil.which("powershell") or shutil.which("pwsh")
            if not powershell_exe:
                raise RuntimeError("Cannot start daemon: PowerShell is not available on PATH.")
            launch_cmd = [
                powershell_exe,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps1_daemon),
                str(workspace_root),
            ]
    else:
        bash_path = shutil.which("bash")
        if not bash_path:
            raise RuntimeError("Cannot start daemon: bash is not available on PATH.")
        launch_cmd = [bash_path, str(shell_daemon), str(workspace_root)]

    if launch_cmd is None:
        raise RuntimeError("No supported daemon launcher found for this platform.")

    logger.info(f"Starting workspace daemon for {workspace_root}")
    subprocess.Popen(
        launch_cmd,
        cwd=str(workspace_root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    time.sleep(2)
    if pid_file.exists():
        try:
            pid = _read_pid_file(pid_file)
            if pid is not None and _is_process_running(pid):
                logger.info(f"Daemon started successfully (PID {pid})")
                return
        except Exception:
            pass
    logger.warning(
        "Daemon launch requested, but PID file was not written within startup window. "
        "Check .pecs/daemon.pid and workspace logs if startup failed."
    )


def _stop_workspace_daemon_for_asset_refresh(workspace_root: Path) -> None:
    """Stop this workspace's daemon before replacing assets or runtime bindings."""
    from pecs_pro.daemon_authority import (
        WorkspaceAuthority,
        discover_workspace_daemons,
    )

    pid_file = workspace_root / ".pecs" / "daemon.pid"
    pid_before = _read_pid_file(pid_file)
    authority_before = WorkspaceAuthority.active_record(workspace_root)
    authority_pid = (
        authority_before.get("pid")
        if isinstance(authority_before, dict)
        and isinstance(authority_before.get("pid"), int)
        else None
    )
    _stop_workspace_daemon(workspace_root)
    live_unverified = sorted({
        pid for pid in (pid_before, authority_pid)
        if isinstance(pid, int) and _is_process_running(pid)
    })
    if live_unverified:
        raise RuntimeError(
            "Workspace bootstrap aborted before asset changes: daemon process "
            "identity could not be safely verified as stopped for PID(s) "
            + ", ".join(str(pid) for pid in live_unverified)
        )
    remaining = discover_workspace_daemons(workspace_root)
    if remaining:
        raise RuntimeError(
            "Workspace bootstrap aborted: confirmed PECS daemon(s) remain: "
            + ", ".join(str(item.pid) for item in remaining)
        )
    (workspace_root / ".pecs" / "daemon_health.json").unlink(missing_ok=True)


def _wait_for_workspace_daemon_health(
    workspace_root: Path,
    repo_root: Path,
    launched_after: float,
    timeout_seconds: int = 180,
) -> Dict[str, str]:
    """Require fresh readiness from a daemon running this exact producer build."""
    from pecs_pro.artifact_provenance import producer_identity

    expected_identity = producer_identity(repo_root)
    health_path = workspace_root / ".pecs" / "daemon_health.json"
    deadline = time.time() + timeout_seconds
    missing_identity = False
    while time.time() < deadline:
        pid = _read_pid_file(workspace_root / ".pecs" / "daemon.pid")
        if pid is not None and not _is_process_running(pid):
            raise RuntimeError(f"Workspace daemon PID {pid} exited before readiness")
        health = _load_health_state(workspace_root)
        fresh_health = (
            health_path.exists()
            and health_path.stat().st_mtime >= launched_after
        )
        if pid is not None and _is_process_running(pid) and fresh_health:
            actual_identity = health.get("producer_build_identity")
            if isinstance(actual_identity, dict):
                if actual_identity != expected_identity:
                    raise RuntimeError(
                        "Workspace daemon build identity does not match the "
                        "installed PECS producer"
                    )
                if (
                    health.get("status") == "healthy"
                    and health.get("continuity_ready") is True
                    and health.get("authority_current") is True
                    and health.get("producer_currentness", {}).get("current") is True
                ):
                    return dict(actual_identity)
            else:
                missing_identity = True
        time.sleep(1)
    detail = (
        "daemon health did not report a producer build identity"
        if missing_identity else "daemon did not reach healthy state"
    )
    raise RuntimeError(
        f"Workspace daemon did not verify within {timeout_seconds} seconds: {detail}"
    )


def _load_json(path: Path, default=None):
    if default is None:
        default = {}
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _format_timestamp(timestamp: object) -> str:
    if timestamp is None:
        return "n/a"
    try:
        timestamp = float(timestamp)
        return datetime.datetime.fromtimestamp(timestamp).isoformat()
    except Exception:
        return str(timestamp)


def _load_health_state(workspace_root: Path) -> Dict[str, object]:
    return _load_json(workspace_root / ".pecs" / "daemon_health.json", {})


def _load_daemon_state(workspace_root: Path) -> Dict[str, object]:
    return _load_json(workspace_root / ".pecs" / "daemon_state.json", {})


def _load_daemon_cycle_validation(workspace_root: Path) -> Dict[str, object]:
    return _load_json(workspace_root / ".pecs" / "daemon_cycle_validation.json", {})


def _load_validation_report(workspace_root: Path, name: str) -> Dict[str, object]:
    return _load_json(workspace_root / ".pecs" / name, {})


def _format_health_summary(health_state: Dict[str, object]) -> str:
    lines = []
    lines.append(f"  Daemon version: {health_state.get('daemon_version', 'unknown')}")
    lines.append(f"  Health status: {health_state.get('status', 'unknown')}")
    lines.append(f"  Uptime (s): {health_state.get('uptime_seconds', 0.0)}")
    lines.append(f"  Retrieval ready: {health_state.get('retrieval_ready', False)}")
    lines.append(f"  Topology ready: {health_state.get('topology_ready', False)}")
    lines.append(f"  Continuity ready: {health_state.get('continuity_ready', False)}")
    lines.append(
        f"  Last rebuild: {_format_timestamp(health_state.get('last_rebuild_timestamp'))}"
    )
    lines.append(
        f"  Last health update: {_format_timestamp(health_state.get('last_health_update'))}"
    )
    return "\n".join(lines)


def _setup_logging(verbose: bool) -> None:
    """Setup logging for CLI."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s",
    )


def _run_canonical_verification_or_exit(workspace_root: Path, repo_root: Path) -> None:
    from validation.canonical_workspace_validator import run_canonical_workspace_validation

    report = run_canonical_workspace_validation(workspace_root, repo_root)
    if not bool(report.get("valid", False)):
        logger.error("Canonical workspace verification failed")
        print(json.dumps(report, indent=2, sort_keys=True))
        sys.exit(1)


def _cmd_init(args: argparse.Namespace) -> None:
    """Initialize PECS workspace (legacy command)."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        install_workspace(workspace_root, repo_root)
        _run_workspace_bridge(workspace_root, "refresh")
        logger.info(f"PECS initialized for workspace: {workspace_root}")
    except Exception as e:
        logger.error(f"Initialization failed: {e}")
        sys.exit(1)


def _cmd_install_workspace_assets(args: argparse.Namespace) -> None:
    """Install PECS workspace assets."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        manager = WorkspaceAssetsManager(repo_root, workspace_root)
        preserve_existing = bool(getattr(args, 'preserve', False) or _workspace_has_existing_assets(workspace_root))
        _append_lifecycle_record(
            workspace_root,
            "install_workspace_assets_started",
            {
                "preserve_existing": preserve_existing,
                "workspace_root": str(workspace_root),
            },
        )
        result = manager.install_assets(upgrade=preserve_existing, verify=False)

        logger.info(f"Status: {result['status']}")
        logger.info(f"Installed: {len(result.get('installed_assets', []))} asset(s)")

        if result.get("errors"):
            for error in result["errors"]:
                logger.error(f"  - {error}")
            sys.exit(1)

        logger.info("Applying PECS workspace integration configuration")
        install_workspace(workspace_root, repo_root, preserve_existing=True)

        verification = manager.verify_installation()
        if not verification["valid"]:
            logger.error("Workspace verification failed after installation")
            for error in verification.get("errors", []):
                logger.error(f"  - {error}")
            sys.exit(1)
        _run_canonical_verification_or_exit(workspace_root, repo_root)

        _append_lifecycle_record(
            workspace_root,
            "install_workspace_assets_completed",
            {
                "status": result.get("status"),
                "installed_assets": len(result.get("installed_assets", [])),
                "workspace_root": str(workspace_root),
            },
        )
        logger.info("Workspace assets installed successfully")
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "install_workspace_assets_failed",
            {
                "error": str(e),
                "workspace_root": str(workspace_root),
            },
        )
        logger.error(f"Asset installation failed: {e}")
        sys.exit(1)


def _cmd_bootstrap_workspace(args: argparse.Namespace) -> None:
    """Bootstrap a workspace end-to-end: install assets, start daemon, refresh continuity, and validate."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )
    mcp_service_root = (
        Path(args.mcp_service_root).resolve()
        if getattr(args, "mcp_service_root", "")
        else None
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    print_install_root_guidance(repo_root)
    missing = [dep for dep, status in validate_dependencies().items() if status != "ok"]
    if missing:
        logger.error(
            f"Missing required dependencies: {missing}. "
            "Activate the PECS repo venv and install requirements before bootstrapping."
        )
        sys.exit(1)

    try:
        # The installer may be rerun against an existing workspace. Stop the
        # old process before replacing launchers or runtime bindings; the old
        # daemon must not keep writing after its implementation is superseded.
        _stop_workspace_daemon_for_asset_refresh(workspace_root)
        manager = WorkspaceAssetsManager(repo_root, workspace_root)
        preserve_existing = bool(getattr(args, 'preserve', False) or _workspace_has_existing_assets(workspace_root))
        _append_lifecycle_record(
            workspace_root,
            "bootstrap_workspace_started",
            {
                "preserve_existing": preserve_existing,
                "workspace_root": str(workspace_root),
            },
        )
        result = manager.install_assets(upgrade=preserve_existing, verify=False)

        logger.info(f"Status: {result['status']}")
        logger.info(f"Installed: {len(result.get('installed_assets', []))} asset(s)")

        if result.get("errors"):
            for error in result["errors"]:
                logger.error(f"  - {error}")
            sys.exit(1)

        retirement = retire_obsolete_workspace_assets(workspace_root)
        _append_lifecycle_record(
            workspace_root,
            "bootstrap_workspace_retired_obsolete_assets",
            {
                "removed_paths": retirement["removed"],
                "errors": retirement["errors"],
                "workspace_root": str(workspace_root),
            },
        )
        if retirement["errors"]:
            raise RuntimeError("Could not safely retire deprecated PECS assets: "
                               + "; ".join(retirement["errors"]))

        logger.info("Applying PECS workspace integration configuration")
        install_workspace(
            workspace_root,
            repo_root,
            preserve_existing=True,
            mcp_service_root=mcp_service_root,
        )
        daemon_launch_started = time.time()
        _start_workspace_daemon(workspace_root)
        daemon_build_identity = _wait_for_workspace_daemon_health(
            workspace_root, repo_root, daemon_launch_started
        )
        _run_workspace_bridge(workspace_root, "refresh")

        verification = manager.verify_installation()
        if not verification["valid"]:
            logger.error("Workspace verification failed after bootstrap")
            for error in verification.get("errors", []):
                logger.error(f"  - {error}")
            sys.exit(1)
        _run_canonical_verification_or_exit(workspace_root, repo_root)

        _append_lifecycle_record(
            workspace_root,
            "bootstrap_workspace_completed",
            {
                "status": result.get("status"),
                "installed_assets": len(result.get("installed_assets", [])),
                "workspace_root": str(workspace_root),
                "daemon_build_identity": daemon_build_identity,
            },
        )
        logger.info("Workspace bootstrap completed successfully")
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "bootstrap_workspace_failed",
            {
                "error": str(e),
                "workspace_root": str(workspace_root),
            },
        )
        logger.error(f"Workspace bootstrap failed: {e}")
        sys.exit(1)


def _cmd_interactive_setup(args: argparse.Namespace) -> None:
    """Interactively configure and bootstrap a workspace."""
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    workspace_root = None
    if args.workspace_root:
        workspace_root = Path(args.workspace_root).resolve()
    else:
        user_input = input("Enter the target workspace root path: ").strip()
        if user_input:
            workspace_root = Path(user_input).resolve()

    if not workspace_root:
        logger.error("Workspace root is required for interactive setup.")
        sys.exit(1)

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    logger.info(f"Interactive workspace bootstrap: {workspace_root}")
    inner_args = argparse.Namespace(
        workspace_root=str(workspace_root),
        repo_root=str(repo_root),
        preserve=getattr(args, 'preserve', False),
        mcp_service_root=getattr(args, "mcp_service_root", ""),
    )
    _cmd_bootstrap_workspace(inner_args)


def _cmd_rebind_workspace(args: argparse.Namespace) -> None:
    """Rebind workspace integration to the current PECS install root."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        manager = WorkspaceAssetsManager(repo_root, workspace_root)
        preserve_existing = bool(getattr(args, 'preserve', False) or _workspace_has_existing_assets(workspace_root))
        _append_lifecycle_record(
            workspace_root,
            "rebind_workspace_started",
            {
                "preserve_existing": preserve_existing,
                "command": getattr(args, "command", "rebind-workspace"),
                "workspace_root": str(workspace_root),
            },
        )
        result = manager.install_assets(upgrade=preserve_existing, verify=False)

        if result.get("errors"):
            logger.error("Workspace rebind encountered errors:")
            for error in result["errors"]:
                logger.error(f"  - {error}")
            sys.exit(1)

        install_workspace(workspace_root, repo_root, preserve_existing=True)
        verification = manager.verify_installation()
        if not verification["valid"]:
            logger.error("Workspace verification failed after rebind")
            for error in verification.get("errors", []):
                logger.error(f"  - {error}")
            sys.exit(1)
        _run_canonical_verification_or_exit(workspace_root, repo_root)

        _run_workspace_bridge(workspace_root, "refresh")
        _append_lifecycle_record(
            workspace_root,
            "rebind_workspace_completed",
            {
                "status": result.get("status"),
                "workspace_root": str(workspace_root),
            },
        )
        logger.info("Workspace rebind completed successfully")
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "rebind_workspace_failed",
            {
                "error": str(e),
                "workspace_root": str(workspace_root),
            },
        )
        logger.error(f"Workspace rebind failed: {e}")
        sys.exit(1)


def _cmd_upgrade_workspace(args: argparse.Namespace) -> None:
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    print_install_root_guidance(repo_root)
    missing = [dep for dep, status in validate_dependencies().items() if status != "ok"]
    if missing:
        logger.error(
            f"Missing required dependencies: {missing}. Activate the PECS repo venv and install requirements before upgrading."
        )
        sys.exit(1)

    _append_lifecycle_record(
        workspace_root,
        "upgrade_workspace_started",
        {
            "workspace_root": str(workspace_root),
            "repo_root": str(repo_root),
        },
    )

    try:
        pipeline = UpgradeWorkspacePipeline(
            workspace_root,
            repo_root,
            mcp_service_root=(
                Path(args.mcp_service_root).resolve()
                if getattr(args, "mcp_service_root", "")
                else None
            ),
        )
        report = pipeline.run()

        if report.warnings:
            for warning in report.warnings:
                logger.warning(warning)

        _append_lifecycle_record(
            workspace_root,
            "upgrade_workspace_completed",
            {
                "success": report.success,
                "elapsed_seconds": report.elapsed_seconds,
                "rollback_location": report.rollback_location,
            },
        )

        logger.info("Workspace upgrade completed successfully")
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        if not report.success:
            sys.exit(1)
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "upgrade_workspace_failed",
            {
                "error": str(e),
                "workspace_root": str(workspace_root),
            },
        )
        logger.error(f"Workspace upgrade failed: {e}", exc_info=True)
        sys.exit(1)


def _cmd_migrate_workspace(args: argparse.Namespace) -> None:
    """Migrate a workspace by regenerating bindings and refresh bridge paths."""
    _cmd_rebind_workspace(args)


def _cmd_rebind_all_workspaces(args: argparse.Namespace) -> None:
    """Rebind all registered PECS workspaces to the current install root."""
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    workspace_paths = read_registered_workspaces(repo_root)
    if not workspace_paths:
        logger.error("No registered workspaces found to rebind.")
        sys.exit(1)

    failures = []
    for workspace_root in workspace_paths:
        try:
            logger.info(f"Rebinding workspace: {workspace_root}")
            inner_args = argparse.Namespace(
                workspace_root=str(workspace_root),
                repo_root=str(repo_root),
                preserve=getattr(args, 'preserve', False),
            )
            _cmd_rebind_workspace(inner_args)
            logger.info(f"Successfully rebound: {workspace_root}")
        except SystemExit as e:
            if e.code != 0:
                failures.append((workspace_root, e.code))
        except Exception as e:
            failures.append((workspace_root, str(e)))

    if failures:
        logger.error("Some workspaces failed to rebind:")
        for workspace_root, reason in failures:
            logger.error(f"  - {workspace_root}: {reason}")
        sys.exit(1)
    logger.info("Rebind-all-workspaces completed successfully.")


def _cmd_verify_workspace(args: argparse.Namespace) -> None:
    """Verify PECS workspace installation."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        manager = WorkspaceAssetsManager(repo_root, workspace_root)
        result = manager.verify_installation()

        if args.json:
            print(json.dumps(result, indent=2))
        else:
            logger.info(f"Verification: {'PASSED' if result['valid'] else 'FAILED'}")

            for asset, exists in result.get("checks", {}).items():
                status = "✓" if exists else "✗"
                logger.info(f"  {status} {asset}")

            if result.get("errors"):
                logger.error("Errors found:")
                for error in result["errors"]:
                    logger.error(f"  - {error}")

        sys.exit(0 if result["valid"] else 1)

    except Exception as e:
        logger.error(f"Verification failed: {e}")
        sys.exit(1)


def _cmd_repair_workspace(args: argparse.Namespace) -> None:
    """Repair broken PECS workspace installation."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        manager = WorkspaceAssetsManager(repo_root, workspace_root)
        _append_lifecycle_record(
            workspace_root,
            "repair_workspace_started",
            {"workspace_root": str(workspace_root)},
        )
        result = manager.repair_installation()

        logger.info(f"Repair status: {result['status']}")
        logger.info(f"Repaired: {len(result.get('repairs', []))} item(s)")

        if result.get("repairs"):
            for repair in result["repairs"]:
                logger.info(f"  ✓ {repair}")

        _append_lifecycle_record(
            workspace_root,
            "repair_workspace_completed",
            {
                "status": result.get("status"),
                "repaired_items": len(result.get("repairs", [])),
                "workspace_root": str(workspace_root),
            },
        )
        if result.get("errors"):
            logger.warning("Repair encountered errors:")
            for error in result["errors"]:
                logger.warning(f"  - {error}")

        sys.exit(0 if result["status"] != "failed" else 1)

    except Exception as e:
        logger.error(f"Repair failed: {e}")
        sys.exit(1)


def _cmd_status(args: argparse.Namespace) -> None:
    """Show PECS daemon and workspace status."""
    workspace_root = (
        Path(args.workspace_root).resolve() if args.workspace_root else Path.cwd()
    )

    try:
        if not workspace_root.exists():
            logger.error(f"Workspace does not exist: {workspace_root}")
            sys.exit(1)

        daemon_pid_file = workspace_root / ".pecs" / "daemon.pid"
        daemon_state = _load_daemon_state(workspace_root)
        health_state = _load_health_state(workspace_root)
        cycle_validation = _load_daemon_cycle_validation(workspace_root)
        graph_validation = _load_validation_report(
            workspace_root, "workspace_graph_validation.json"
        )
        registry_validation = _load_validation_report(
            workspace_root, "workspace_registry_validation.json"
        )

        logger.info(f"Workspace: {workspace_root}")
        logger.info(
            "Runtime locality payload count: %s",
            daemon_state.get("runtime_locality_payload_count", 0),
        )
        logger.info(
            "Runtime reachable count: %s",
            daemon_state.get("runtime_reachable_count", 0),
        )
        logger.info(
            "Topology edge count: %s",
            daemon_state.get("topology_edge_count", 0),
        )
        logger.info(
            "Daemon health: %s",
            health_state.get("status", "unknown"),
        )
        logger.info(
            "Workspace graph validation: %s",
            "healthy" if graph_validation.get("valid", False) else "unhealthy",
        )
        logger.info(
            "Workspace registry validation: %s",
            "healthy" if registry_validation.get("valid", False) else "unhealthy",
        )
        if cycle_validation:
            logger.info("Cycle validation: present")
        else:
            logger.info("Cycle validation: missing")

        from pecs_pro.daemon_authority import authoritative_daemon_status
        authority_status = authoritative_daemon_status(workspace_root, health_state)
        if authority_status["authority_present"]:
            if authority_status["running"]:
                pid = authority_status["pid"]
                legacy_pid = _read_pid_file(daemon_pid_file) if daemon_pid_file.exists() else None
                logger.info("Daemon: RUNNING (PID %s; workspace authority)", pid)
                if legacy_pid != pid:
                    logger.info("Legacy daemon.pid is subordinate and stale (%s).", legacy_pid)
                logger.info("Daemon health: %s", health_state.get("status", "unknown"))
                logger.info(_format_health_summary(health_state))
            else:
                logger.info("Daemon: NOT RUNNING (authority invalid: %s)", authority_status["reason"])
            return

        if not daemon_pid_file.exists():
            logger.info("Daemon: NOT RUNNING (no PID file)")
            if health_state:
                logger.info("Daemon health artifact exists but daemon is not running.")
            return

        try:
            pid = _read_pid_file(daemon_pid_file)
            if pid is None:
                raise ValueError("invalid PID file")
            if not _is_process_running(pid):
                raise ValueError("stale daemon PID")
            logger.info(f"Daemon: RUNNING (PID {pid})")
            if health_state:
                logger.info("Daemon health: %s", health_state.get("status", "unknown"))
                logger.info(_format_health_summary(health_state))
            else:
                logger.info("Daemon health: NONE (health artifact missing)")
        except (ValueError, subprocess.CalledProcessError):
            logger.info("Daemon: STOPPED (stale PID file)")
            if health_state:
                logger.info("Daemon health artifact exists but PID is stale.")

    except Exception as e:
        logger.error(f"Status check failed: {e}")
        sys.exit(1)


def _cmd_health(args: argparse.Namespace) -> None:
    """Show authoritative PECS daemon health status."""
    workspace_root = (
        Path(args.workspace_root).resolve() if args.workspace_root else Path.cwd()
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    daemon_pid_file = workspace_root / ".pecs" / "daemon.pid"
    health_state = _load_health_state(workspace_root)

    if not daemon_pid_file.exists():
        logger.error("Daemon health: NOT RUNNING (no PID file)")
        sys.exit(1)

    try:
        pid = _read_pid_file(daemon_pid_file)
        if pid is None:
            raise ValueError("invalid PID file")
    except Exception:
        logger.error("Daemon health: invalid PID file")
        sys.exit(1)

    if not _is_process_running(pid):
        logger.error(f"Daemon health: process {pid} is not running")
        sys.exit(1)

    if not health_state:
        logger.error("Daemon health: health artifact missing (.pecs/daemon_health.json)")
        sys.exit(1)

    if health_state.get("status") != "healthy":
        logger.error("Daemon health: UNHEALTHY")
        logger.error(_format_health_summary(health_state))
        sys.exit(1)

    logger.info(f"Workspace: {workspace_root}")
    logger.info(f"Daemon PID: {pid}")
    logger.info(_format_health_summary(health_state))
    sys.exit(0)


def _cmd_refresh_workspace(args: argparse.Namespace) -> None:
    """Refresh continuity state using the workspace bridge."""
    workspace_root = Path(args.workspace_root).resolve()

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        _append_lifecycle_record(
            workspace_root,
            "refresh_workspace_started",
            {"workspace_root": str(workspace_root)},
        )
        _run_workspace_bridge(workspace_root, "refresh")
        _append_lifecycle_record(
            workspace_root,
            "refresh_workspace_completed",
            {"workspace_root": str(workspace_root)},
        )
        logger.info(f"Continuity refresh completed: {workspace_root}")
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "refresh_workspace_failed",
            {"workspace_root": str(workspace_root), "error": str(e)},
        )
        logger.error(f"Continuity refresh failed: {e}")
        sys.exit(1)

def _cmd_refresh_topology_workspace(args: argparse.Namespace) -> None:
    """Rebuild bounded topology before deriving continuity state."""
    workspace_root = Path(args.workspace_root).resolve()

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        _append_lifecycle_record(
            workspace_root,
            "refresh_topology_workspace_started",
            {"workspace_root": str(workspace_root)},
        )
        # The producer's maintenance authority owns locality/topology production
        # and the currentness commit together.  Do not publish a second,
        # authority-less marker here; that is not a valid publication.
        marker = _run_producer_topology_refresh(workspace_root)
        committed_authority = marker.get("authority", {}) if isinstance(marker, dict) else {}
        _append_lifecycle_record(
            workspace_root,
            "refresh_topology_workspace_completed",
            {
                "workspace_root": str(workspace_root),
                "generation": committed_authority.get("generation"),
                "lease_id": committed_authority.get("lease_id"),
            },
        )
        logger.info(f"Topology refresh completed: {workspace_root}")
    except Exception as exc:
        _append_lifecycle_record(
            workspace_root,
            "refresh_topology_workspace_failed",
            {"workspace_root": str(workspace_root), "error": str(exc)},
        )
        logger.error(f"Topology refresh failed: {exc}")
        sys.exit(1)


def _cmd_workspace_ready(args: argparse.Namespace) -> None:
    """Evaluate workspace readiness using the canonical Workspace Readiness Authority."""
    workspace_root_value = args.workspace_root_override or args.workspace_root
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root_value:
        logger.error("Workspace root is required. Use --workspace <path> or provide the workspace path argument.")
        sys.exit(2)

    workspace_root = Path(workspace_root_value).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        from validation.workspace_readiness_authority import (
            generate_workspace_readiness_report,
            write_workspace_readiness_json,
        )

        _append_lifecycle_record(
            workspace_root,
            "workspace_ready_started",
            {"workspace_root": str(workspace_root)},
        )
        report = generate_workspace_readiness_report(workspace_root, repo_root)
        write_workspace_readiness_json(workspace_root, report)

        _append_lifecycle_record(
            workspace_root,
            "workspace_ready_completed",
            {"workspace_root": str(workspace_root), "ready": report.get("ready", False)},
        )

        if getattr(args, "json", False):
            print(json.dumps(report, indent=2, sort_keys=True))
            sys.exit(0 if report.get("ready", False) else 1)

        print("PECS Workspace Readiness")
        print("Workspace:", workspace_root)
        print()

        component_keys = [
            ("Installation", "installation"),
            ("Workspace Assets", "workspace_assets"),
            ("Bridge", "bridge"),
            ("Daemon Health", "daemon"),
            ("Topology", "topology"),
            ("Workspace Graph", "workspace_graph"),
            ("Workspace Registry", "workspace_registry"),
            ("Validation Status", "canonical_validation"),
            ("Consumer Integration", "consumer_integration"),
        ]

        blocking_errors = []
        missing_artifacts = []
        warnings = []

        for label, key in component_keys:
            component = report.get(key, {})
            status = component.get("status", "UNKNOWN")
            print(f"{label:24} {status}")
            if status != "PASS":
                reason = str(component.get("reason", "n/a"))
                action = str(component.get("recommended_action", "n/a"))
                print(f"  reason: {reason}")
                print(f"  recommended_action: {action}")
                blocking_errors.append(f"{label}: {reason}")
                if "missing" in reason.lower() or "artifact" in reason.lower():
                    missing_artifacts.append(f"{label}: {reason}")
            elif component.get("warnings"):
                warnings.extend(component.get("warnings", []))

        print()
        if missing_artifacts:
            print("Missing Artifacts:")
            for artifact in missing_artifacts:
                print(f"  - {artifact}")
            print()

        if blocking_errors:
            print("Blocking Errors:")
            for error in blocking_errors:
                print(f"  - {error}")
            print()

        if warnings:
            print("Warnings:")
            for warning in warnings:
                print(f"  - {warning}")
            print()

        print("Overall")
        print(report.get("overall", {}).get("status", "NOT READY"))

        if not bool(report.get("ready", False)):
            sys.exit(1)
        sys.exit(0)
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "workspace_ready_failed",
            {"workspace_root": str(workspace_root), "error": str(e)},
        )
        logger.error(f"Workspace readiness evaluation failed: {e}")
        sys.exit(1)


def _cmd_validate_workspace(args: argparse.Namespace) -> None:
    """Run canonical read-only validation for a target workspace."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error("Workspace does not exist: %s", workspace_root)
        sys.exit(1)

    from validation.canonical_workspace_validator import (
        run_canonical_workspace_validation,
    )

    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )
    report = run_canonical_workspace_validation(workspace_root, repo_root)
    print(json.dumps(report, indent=2, sort_keys=True))
    if not report.get("valid", False):
        sys.exit(1)


def _load_json_or_default(path: Path, default=None):
    if default is None:
        default = {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _load_query_pipeline_artifacts(
    workspace_root: Path,
    use_dumps: bool,
) -> tuple:
    """
    Load or build the Workspace Graph and Workspace Registry needed by the
    query pipeline.

    When ``use_dumps`` is True and the daemon has written
    ``workspace_graph.json`` / ``workspace_registry.json``, those are loaded
    directly. Otherwise the graph is rebuilt deterministically from the
    legacy ``locality_index.json`` and ``topology_compact.json`` artifacts,
    and the registry is loaded from its dump or rebuilt from the graph.
    """
    pecs_dir = workspace_root / ".pecs"
    locality_path = pecs_dir / "locality_index.json"
    topology_path = pecs_dir / "topology_compact.json"
    graph_path = pecs_dir / "workspace_graph.json"
    registry_path = pecs_dir / "workspace_registry.json"

    if not locality_path.exists() or not topology_path.exists():
        raise FileNotFoundError(
            f"Required PECS artifacts missing: {locality_path} or {topology_path}. "
            "Run 'pecs refresh' first."
        )

    locality_payload = _load_json_or_default(locality_path)
    topology_payload = _load_json_or_default(topology_path)

    from execution_graph.builders.workspace_graph_builder import (
        WorkspaceGraphBuilder,
    )
    from execution_graph.graph.workspace_graph import Graph
    from workspace_registry.builders.workspace_registry_builder import (
        WorkspaceRegistryBuilder,
    )
    from workspace_registry.models import WorkspaceRegistry

    graph: Graph
    if use_dumps and graph_path.exists():
        graph = Graph.from_dict(_load_json_or_default(graph_path))
    else:
        entrypoint_paths = []
        for ep in topology_payload.get("entrypoints", []):
            try:
                candidate = _pecs_id_to_path(workspace_root, ep)
                if candidate.exists():
                    entrypoint_paths.append(candidate)
            except Exception:
                continue

        graph_builder = WorkspaceGraphBuilder(workspace_root)
        graph = graph_builder.build(
            reachable_files=set(),
            runtime_locality_payload=locality_payload,
            runtime_topology_edges=topology_payload.get("edges", []),
            entrypoints=entrypoint_paths,
        )

    registry: WorkspaceRegistry
    if use_dumps and registry_path.exists():
        registry = WorkspaceRegistry.from_dict(
            _load_json_or_default(registry_path)
        )
    else:
        registry_builder = WorkspaceRegistryBuilder(workspace_root)
        registry = registry_builder.build(graph)

    return graph, registry


def _cmd_query_pipeline(args: argparse.Namespace) -> None:
    """
    Run the PECS Query Pipeline.

    Correlates architectural query terms against deterministic workspace
    evidence, selects the strongest Evidence Clusters, and projects a bounded
    Navigation Graph with live line ranges.
    """
    workspace_root = (
        Path(args.workspace_root).resolve()
        if args.workspace_root
        else Path.cwd()
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    query_terms = [
        token.strip()
        for raw_term in args.terms
        for token in raw_term.split()
        if token.strip()
    ]
    if not query_terms:
        logger.error("At least one query term is required (--terms).")
        sys.exit(1)

    try:
        _append_lifecycle_record(
            workspace_root,
            "query_pipeline_started",
            {
                "workspace_root": str(workspace_root),
                "query_terms": query_terms,
            },
        )

        graph, registry = _load_query_pipeline_artifacts(
            workspace_root,
            use_dumps=getattr(args, "use_dumps", False),
        )

        from evidence_correlation.engines.evidence_correlator import (
            EvidenceCorrelator,
        )
        from navigation_builder.builders.navigation_graph_builder import (
            NavigationGraphBuilder,
        )

        correlator = EvidenceCorrelator(
            workspace_root=workspace_root,
            graph=graph,
            registry=registry,
        )
        correlator.build_index()
        correlation_result = correlator.correlate(
            query_terms=query_terms,
            max_clusters=args.max_clusters,
        )

        nav_builder = NavigationGraphBuilder(
            workspace_root=workspace_root,
            graph=graph,
            max_nodes=args.max_nodes,
            max_depth=args.max_depth,
        )
        navigation_graph = nav_builder.build(
            clusters=correlation_result.clusters,
            query_terms=query_terms,
        )

        response = {
            "schema": "pecs.query_pipeline.v1",
            "workspace_root": str(workspace_root),
            "query_terms": sorted(query_terms),
            "deterministic": True,
            "correlation": correlation_result.to_dict(),
            "navigation_graph": navigation_graph.to_dict(),
        }

        payload = json.dumps(response, indent=2, sort_keys=True)
        if args.output:
            output_path = Path(args.output)
            _write_cli_output(output_path, payload)
            logger.debug(f"Query pipeline result written to {output_path}")
        else:
            print(payload)

        _append_lifecycle_record(
            workspace_root,
            "query_pipeline_completed",
            {
                "workspace_root": str(workspace_root),
                "query_terms": query_terms,
                "cluster_count": len(correlation_result.clusters),
                "navigation_node_count": len(navigation_graph.nodes),
                "navigation_edge_count": len(navigation_graph.edges),
            },
        )
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "query_pipeline_failed",
            {
                "workspace_root": str(workspace_root),
                "query_terms": query_terms,
                "error": str(e),
            },
        )
        logger.error(f"Query pipeline failed: {e}")
        sys.exit(1)


def _stop_workspace_daemon(workspace_root: Path) -> None:
    from pecs_pro.daemon_authority import terminate_workspace_daemons

    legacy_or_current = terminate_workspace_daemons(workspace_root)
    if legacy_or_current:
        logger.info(
            "Stopped verified PECS daemon PID(s) %s",
            ", ".join(str(item.pid) for item in legacy_or_current),
        )
    pid_file = workspace_root / ".pecs" / "daemon.pid"
    if not pid_file.exists():
        logger.info("No daemon PID file found; nothing to stop.")
        return

    pid = _read_pid_file(pid_file)
    if pid is None:
        logger.warning("Invalid daemon PID file; removing stale PID file.")
        pid_file.unlink(missing_ok=True)
        return

    if _is_process_running(pid):
        logger.warning(
            "PID file references a live process that was not positively identified "
            "as this workspace's PECS daemon; leaving it untouched."
        )
    pid_file.unlink(missing_ok=True)
    logger.info("Daemon stopped.")


def _cmd_restart_daemon(args: argparse.Namespace) -> None:
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    try:
        _append_lifecycle_record(
            workspace_root,
            "restart_daemon_started",
            {"workspace_root": str(workspace_root)},
        )
        _stop_workspace_daemon(workspace_root)
        _start_workspace_daemon(workspace_root)
        _append_lifecycle_record(
            workspace_root,
            "restart_daemon_completed",
            {"workspace_root": str(workspace_root)},
        )
        logger.info(f"Daemon restarted: {workspace_root}")
    except Exception as e:
        _append_lifecycle_record(
            workspace_root,
            "restart_daemon_failed",
            {"workspace_root": str(workspace_root), "error": str(e)},
        )
        logger.error(f"Daemon restart failed: {e}")
        sys.exit(1)


def _cmd_doctor(args: argparse.Namespace) -> None:
    """Diagnose PECS installation and environment."""
    workspace_root = (
        Path(args.workspace_root).resolve() if args.workspace_root else Path.cwd()
    )
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    try:
        logger.info("PECS Diagnostics Report")
        logger.info("=" * 60)

        # Check environment
        logger.info(f"Python: {sys.executable}")
        logger.info(f"PECS Repository: {repo_root}")
        logger.info(f"Workspace: {workspace_root}")

        if not workspace_root.exists():
            logger.error(f"Workspace does not exist: {workspace_root}")
            sys.exit(1)

        # Check assets
        logger.info("\nAssets:")
        required_files = [
            ".pecs/README.md",
            ".pecs/tools/append_ai_chat_history.py",
            ".pecs/bridge/run_bridge.py",
            ".pecs/bridge/run_bridge.sh",
            ".pecs/run_pecs.sh",
            ".pecs/run_pecs.cmd",
            ".pecs/run_pecs_daemon.sh",
            ".pecs/run_pecs_daemon.cmd",
            ".github/copilot-instructions.md",
            ".continue/rules/pecs-first-routing.yaml",
            ".vscode/tasks.json",
        ]

        for file_path in required_files:
            full_path = workspace_root / file_path
            exists = full_path.exists()
            status = "✓" if exists else "✗"
            logger.info(f"  {status} {file_path}")

        # Check daemon
        logger.info("\nDaemon:")
        daemon_pid_file = workspace_root / ".pecs" / "daemon.pid"
        health_state = _load_health_state(workspace_root)
        if daemon_pid_file.exists():
            try:
                pid = _read_pid_file(daemon_pid_file)
                if pid is None:
                    raise ValueError("invalid PID file")
                if not _is_process_running(pid):
                    raise ValueError("stale daemon PID")
                logger.info(f"  ✓ Running (PID {pid})")
                if health_state:
                    logger.info(f"  ✓ Health status: {health_state.get('status', 'unknown')}")
                    logger.info(
                        f"    Retrieval ready: {health_state.get('retrieval_ready', False)}"
                    )
                    logger.info(
                        f"    Topology ready: {health_state.get('topology_ready', False)}"
                    )
                    logger.info(
                        f"    Continuity ready: {health_state.get('continuity_ready', False)}"
                    )
                else:
                    logger.info("  - Health artifact missing: .pecs/daemon_health.json")
            except:
                logger.info(f"  ✗ Stale PID file (PID {pid} not running)")
                if health_state:
                    logger.info("  ✗ Health artifact present but daemon process is stale.")
        else:
            logger.info("  ✗ Not running")

        # Check venv
        logger.info("\nVirtual Environment:")
        venv_path = workspace_root / ".venv"
        if venv_path.exists():
            logger.info(f"  ✓ Found: {venv_path}")
        else:
            logger.info("  - Not found (optional)")

        # Check installation and entrypoints
        logger.info("\nPECS Environment:")
        try:
            dist = importlib.metadata.distribution("pecs_pro")
            logger.info(f"  ✓ Installed distribution: {dist.metadata['Name']}")
            console_scripts = [
                ep for ep in dist.entry_points if ep.group == "console_scripts"
            ]
            for ep in console_scripts:
                logger.info(f"    - console script: {ep.name} -> {ep.value}")
        except importlib.metadata.PackageNotFoundError:
            logger.info("  ✗ Installed distribution 'pecs_pro' not found")

        pecs_path = shutil.which("pecs")
        if pecs_path:
            logger.info(f"  ✓ 'pecs' entrypoint found: {pecs_path}")
        else:
            logger.info("  ✗ 'pecs' entrypoint missing from PATH")

        install_root_config = workspace_root / ".pecs" / "config" / "install_root.json"
        if install_root_config.exists():
            try:
                config = json.loads(install_root_config.read_text(encoding="utf-8"))
                install_root = Path(config.get("install_root", "")).resolve()
                if install_root == repo_root:
                    logger.info(
                        f"  ✓ Workspace is bound to current PECS install root: {install_root}"
                    )
                else:
                    logger.info(
                        f"  ✗ Workspace is bound to stale PECS install root: {install_root}"
                    )
            except Exception:
                logger.info(
                    "  ✗ Workspace install root config is invalid: .pecs/config/install_root.json"
                )
        else:
            logger.info(
                "  ✗ Workspace install root config missing: .pecs/config/install_root.json"
            )

        repo_venv = Path(__file__).resolve().parent / ".venv"
        if (
            repo_venv.exists()
            and Path(sys.executable).resolve() == repo_venv / "bin" / "python"
        ):
            logger.info("  ✓ Running from repository venv Python")
        else:
            logger.info(
                "  - Current Python is not the repository venv Python; "
                "editable install recovery may require activating .venv"
            )

        # Runtime authority checks
        logger.info("\nRuntime Authority Health:")
        daemon_state = _load_daemon_state(workspace_root)
        cycle_validation = _load_daemon_cycle_validation(workspace_root)
        graph_validation = _load_validation_report(
            workspace_root, "workspace_graph_validation.json"
        )
        registry_validation = _load_validation_report(
            workspace_root, "workspace_registry_validation.json"
        )

        logger.info(
            "  Runtime locality payload count: %s",
            daemon_state.get("runtime_locality_payload_count", 0),
        )
        logger.info(
            "  Runtime reachable count: %s",
            daemon_state.get("runtime_reachable_count", 0),
        )
        logger.info(
            "  Topology edge count: %s",
            daemon_state.get("topology_edge_count", 0),
        )
        logger.info(
            "  Daemon health: %s",
            health_state.get("status", "unknown"),
        )
        logger.info(
            "  Workspace graph validation: %s",
            "healthy" if graph_validation.get("valid", False) else "unhealthy",
        )
        logger.info(
            "  Workspace registry validation: %s",
            "healthy" if registry_validation.get("valid", False) else "unhealthy",
        )
        logger.info(
            "  Cycle validation present: %s",
            bool(cycle_validation),
        )

        if not getattr(args, "skip_canonical_validation", False):
            logger.info("\nCanonical Validation:")
            try:
                from validation.canonical_workspace_validator import (
                    run_canonical_workspace_validation,
                )

                canonical = run_canonical_workspace_validation(workspace_root, repo_root)
                logger.info(
                    "  Canonical validation: %s",
                    "PASSED" if canonical.get("valid", False) else "FAILED",
                )
            except Exception as exc:
                logger.info("  Canonical validation unavailable: %s", exc)

        logger.info("\n" + "=" * 60)

    except Exception as e:
        logger.error(f"Diagnostic failed: {e}")
        sys.exit(1)


def _cmd_daemon_start(args: argparse.Namespace) -> None:
    """Start the PECS daemon."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)
    _start_workspace_daemon(workspace_root)


def _cmd_daemon_stop(args: argparse.Namespace) -> None:
    """Stop the PECS daemon."""
    workspace_root = Path(args.workspace_root).resolve()
    _stop_workspace_daemon(workspace_root)


def _cmd_daemon_restart(args: argparse.Namespace) -> None:
    """Restart the PECS daemon."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)
    _stop_workspace_daemon(workspace_root)
    _start_workspace_daemon(workspace_root)
    logger.info(f"Daemon restarted: {workspace_root}")


def _cmd_daemon_status_sub(args: argparse.Namespace) -> None:
    """Show daemon status (subcommand variant)."""
    workspace_root = Path(args.workspace_root).resolve()
    daemon_pid_file = workspace_root / ".pecs" / "daemon.pid"
    health_state = _load_health_state(workspace_root)

    try:
        from pecs_pro.daemon_authority import authoritative_daemon_status
        authority_status = authoritative_daemon_status(workspace_root, health_state)
        if authority_status["authority_present"]:
            if authority_status["running"]:
                pid = authority_status["pid"]
                print(f"Daemon: RUNNING (PID {pid})")
                if health_state:
                    print(f"Health: {health_state.get('status', 'unknown')}")
                    print(f"Topology ready: {health_state.get('topology_ready', False)}")
                    print(f"Retrieval ready: {health_state.get('retrieval_ready', False)}")
                    print(f"Continuity ready: {health_state.get('continuity_ready', False)}")
                return
            print("Daemon: STOPPED (authority invalid)")
            return
    except Exception:
        pass

    if not daemon_pid_file.exists():
        print("Daemon: STOPPED (no PID file)")
        return

    pid = _read_pid_file(daemon_pid_file)
    if pid is None or not _is_process_running(pid):
        print("Daemon: STOPPED (stale PID file)")
        return

    print(f"Daemon: RUNNING (PID {pid})")
    if health_state:
        status = health_state.get("status", "unknown")
        print(f"Health: {status}")
        print(f"Topology ready: {health_state.get('topology_ready', False)}")
        print(f"Retrieval ready: {health_state.get('retrieval_ready', False)}")
        print(f"Continuity ready: {health_state.get('continuity_ready', False)}")


def _cmd_clean(args: argparse.Namespace) -> None:
    """Remove generated PECS artifacts from a workspace."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    remove_all = args.all
    remove_artifacts = args.artifacts or remove_all
    remove_runtime = args.runtime or remove_all

    # Stop daemon if running
    _stop_workspace_daemon(workspace_root)

    pecs_dir = workspace_root / ".pecs"
    removed = []

    if remove_artifacts:
        generated_patterns = [
            "workspace_graph_validation.json",
            "workspace_registry_validation.json",
            "workspace_graph.json",
            "workspace_registry.json",
            "active_context.json",
            "compact_bundle.json",
            "session_context.json",
            "continuity_refresh_state.json",
            "daemon_health.json",
            "daemon_cycle_validation.json",
            "daemon_state.json",
            "daemon.pid",
            "runtime_activation.jsonl",
            "chat_history_state.json",
        ]
        for pattern in generated_patterns:
            target = pecs_dir / pattern
            if target.exists():
                target.unlink()
                removed.append(pattern)

    if remove_runtime:
        runtime_patterns = [
            "locality_index.json",
            "topology_compact.json",
        ]
        for pattern in runtime_patterns:
            target = pecs_dir / pattern
            if target.exists():
                target.unlink()
                removed.append(pattern)

        # Runtime subdirectories
        for subdir in ["runtime", "logs", "runtime_topology_snapshots", "continuity"]:
            target = pecs_dir / subdir
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
                removed.append(str(subdir) + "/")

    if removed:
        logger.info(f"Removed {len(removed)} artifact(s):")
        for r in removed:
            logger.info(f"  - {r}")
    else:
        logger.info("No artifacts to remove.")


def _cmd_rebuild(args: argparse.Namespace) -> None:
    """Deterministic clean rebuild of all PECS artifacts."""
    workspace_root = Path(args.workspace_root).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(__file__).resolve().parent
    )

    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    incremental = args.incremental

    logger.info(f"PECS rebuild {'(incremental)' if incremental else '(clean)'}")
    logger.info(f"Workspace: {workspace_root}")
    logger.info(f"PECS repo: {repo_root}")

    # Phase 1: stop daemon
    logger.info("Phase 1/6: Stopping daemon...")
    _stop_workspace_daemon(workspace_root)

    if not incremental:
        # Phase 2: clean artifacts
        logger.info("Phase 2/6: Cleaning artifacts...")
        pecs_dir = workspace_root / ".pecs"
        preserve = [
            "config/", "bridge/", "tools/", "README.md",
            "README_MANUAL_SETUP.md", "README_WORKSPACE_INTEGRATION.md",
            "README_WORKSPACE_PREPARATION.md", "WORKSPACE_BOOTSTRAP.md",
            "PECS_CONSUMER_PROTOCOL.md", "ai_chat_history.json",
            "run_pecs.sh", "run_pecs.cmd", "run_pecs.ps1",
            "run_pecs_daemon.sh", "run_pecs_daemon.cmd", "run_pecs_daemon.ps1",
            "backups/",
        ]
        for item in pecs_dir.iterdir():
            rel = item.name + "/" if item.is_dir() else item.name
            if any(rel.startswith(p) for p in preserve):
                continue
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)

    # Phase 3: install assets
    logger.info("Phase 3/6: Installing assets...")
    try:
        manager = WorkspaceAssetsManager(repo_root, workspace_root)
        manager.install_assets(upgrade=True, verify=False)
        logger.info("Assets installed.")
    except Exception as e:
        logger.warning(f"Asset installation warning: {e}")

    # Phase 4: rebuild runtime data
    logger.info("Phase 4/6: Rebuilding runtime data...")
    _run_workspace_bridge(workspace_root, "refresh")

    # Phase 5: start daemon
    logger.info("Phase 5/6: Starting daemon...")
    _start_workspace_daemon(workspace_root)

    # Phase 6: validate
    logger.info("Phase 6/6: Validating...")
    try:
        from validation.canonical_workspace_validator import (
            run_canonical_workspace_validation,
        )
        result = run_canonical_workspace_validation(workspace_root, repo_root)
        valid = bool(result.get("valid", False))
        logger.info(f"Canonical validation: {'PASS' if valid else 'FAIL'}")
    except Exception as e:
        logger.warning(f"Validation error: {e}")
        valid = False

    logger.info("Rebuild complete.")
    logger.info(f"Next: run 'pecs workspace-ready --workspace {workspace_root}'")
    sys.exit(0 if valid else 1)


def _cmd_validate_artifacts(args: argparse.Namespace) -> None:
    """Validate individual PECS artifacts for consistency."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    pecs_dir = workspace_root / ".pecs"
    report = {
        "schema": "pecs.artifact_validation.v1",
        "workspace_root": str(workspace_root),
        "artifacts": {},
        "valid": True,
        "errors": [],
    }

    # Validate each expected artifact
    checks = [
        ("locality_index.json", "locality", ["PECS_ID:"]),
        ("topology_compact.json", "topology", ["edges", "entrypoints"]),
        ("active_context.json", "context", ["activated_objects"]),
        ("compact_bundle.json", "compact", ["bundle", "active_topology_zone"]),
        ("session_context.json", "session", ["active_objects", "active_paths"]),
        ("daemon_state.json", "daemon_state", ["runtime_reachable_count"]),
        ("daemon_health.json", "daemon_health", ["status"]),
        ("workspace_graph_validation.json", "graph_validation", ["valid", "graph_hash"]),
        ("workspace_registry_validation.json", "registry_validation", ["valid", "registry_hash"]),
        ("daemon_cycle_validation.json", "cycle_validation", ["topology_validation"]),
    ]

    for filename, section, required_keys in checks:
        path = pecs_dir / filename
        artifact_report = {"exists": path.exists(), "valid": False, "errors": []}
        if not path.exists():
            artifact_report["valid"] = False
            artifact_report["errors"].append("file not found")
        else:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if section == "locality":
                    # Flat dict keyed by PECS_ID: entries, not a nested key
                    expected_prefix = required_keys[0] if required_keys else "PECS_ID:"
                    if isinstance(data, dict) and any(
                        k.startswith(expected_prefix) for k in data
                    ):
                        artifact_report["valid"] = True
                    else:
                        artifact_report["errors"].append(
                            f"missing {expected_prefix} prefixed entries"
                        )
                else:
                    for key in required_keys:
                        if key not in data:
                            artifact_report["errors"].append(f"missing key: {key}")
                    artifact_report["valid"] = len(artifact_report["errors"]) == 0
            except Exception as e:
                artifact_report["errors"].append(f"parse error: {e}")
                artifact_report["valid"] = False

        report["artifacts"][filename] = artifact_report
        if not artifact_report["valid"]:
            report["valid"] = False
            report["errors"].extend(
                f"{filename}: {e}" for e in artifact_report["errors"]
            )

    if args.json:
        report["timestamp"] = datetime.datetime.utcnow().isoformat() + "Z"
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        logger.info("=== Artifact Validation ===")
        for name, ar in sorted(report["artifacts"].items()):
            status = "PASS" if ar["valid"] else "FAIL"
            logger.info(f"  {status:4s} {name}")
            for e in ar["errors"]:
                logger.info(f"         {e}")
        logger.info(f"Overall: {'VALID' if report['valid'] else 'INVALID'}")

    sys.exit(0 if report["valid"] else 1)


def _cmd_audit_artifacts(args: argparse.Namespace) -> None:
    """Comprehensive audit of PECS artifacts."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    pecs_dir = workspace_root / ".pecs"
    concepts = args.concepts or [
        "Annotation", "Toolbar", "OCR", "TOC", "Bookmark",
        "Notes", "Workspace", "Selection", "Rendering", "Export", "Import",
    ]

    report = {
        "schema": "pecs.artifact_audit.v1",
        "workspace_root": str(workspace_root),
        "generator_version": "1.0.0a1",
        "creation_timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "artifact_inventory": {},
        "dependency_graph": {},
        "semantic_coverage": {},
        "counts": {},
        "warnings": [],
    }

    # Inventory each artifact
    artifact_files = [
        "locality_index.json", "topology_compact.json", "active_context.json",
        "compact_bundle.json", "session_context.json", "daemon_state.json",
        "daemon_health.json", "daemon_cycle_validation.json",
        "workspace_graph_validation.json", "workspace_registry_validation.json",
        "workspace_graph.json", "workspace_registry.json",
        "runtime_activation.jsonl",
    ]

    for filename in artifact_files:
        path = pecs_dir / filename
        info = {"exists": path.exists(), "size": 0, "stale": False}
        if path.exists():
            info["size"] = path.stat().st_size
        report["artifact_inventory"][filename] = info

    # Load key data
    locality = _load_json(pecs_dir / "locality_index.json", {})
    topology = _load_json(pecs_dir / "topology_compact.json", {})
    graph_val = _load_json(pecs_dir / "workspace_graph_validation.json", {})
    registry_val = _load_json(pecs_dir / "workspace_registry_validation.json", {})

    report["counts"] = {
        "locality_entries": len(locality) if isinstance(locality, dict) else 0,
        "topology_edges": len(topology.get("edges", [])),
        "topology_entrypoints": len(topology.get("entrypoints", [])),
        "graph_validation_mismatches": graph_val.get("mismatch_count", 0),
        "registry_validation_mismatches": registry_val.get("mismatch_count", 0),
        "graph_nodes": graph_val.get("legacy_index_summary", {}).get("graph_index_nodes", 0),
        "ownership_entries": graph_val.get("legacy_index_summary", {}).get("ownership_index_entries", 0),
    }

    daemon_state = _load_json(pecs_dir / "daemon_state.json", {})
    report["counts"]["runtime_reachable"] = daemon_state.get("runtime_reachable_count", 0)
    report["counts"]["topology_edge_count"] = daemon_state.get("topology_edge_count", 0)
    report["counts"]["locality_payload_count"] = daemon_state.get("runtime_locality_payload_count", 0)

    # Semantic coverage for each concept
    for concept in concepts:
        cl = concept.lower()
        coverage = {"concept": concept, "status": "missing", "files": [], "symbols": []}

        if isinstance(locality, dict):
            matches = [k for k in locality if cl in k.lower()]
            if matches:
                coverage["status"] = "present"
                coverage["files"] = sorted(matches)[:10]

        # Also check topology edges
        if isinstance(topology, dict):
            edge_matches = [
                e for e in topology.get("edges", [])
                if cl in str(e.get("from", "")).lower() or cl in str(e.get("to", "")).lower()
            ]
            if edge_matches:
                coverage["status"] = "present" if coverage["status"] == "missing" else "present"
                coverage["symbols"] = sorted(set(
                    list(e.get("from", "") for e in edge_matches[:5])
                    + list(e.get("to", "") for e in edge_matches[:5])
                ))

        report["semantic_coverage"][concept] = coverage

    # Dependency graph (which artifacts reference which)
    report["dependency_graph"] = {
        "locality_index.json": ["topology_compact.json"],
        "workspace_graph.json": ["locality_index.json", "topology_compact.json"],
        "workspace_registry.json": ["workspace_graph.json"],
        "compact_bundle.json": ["locality_index.json", "topology_compact.json", "active_context.json"],
        "daemon_health.json": ["daemon_state.json"],
    }

    # Warnings
    for artifact, deps in report["dependency_graph"].items():
        if report["artifact_inventory"].get(artifact, {}).get("exists"):
            for dep in deps:
                if not report["artifact_inventory"].get(dep, {}).get("exists"):
                    report["warnings"].append(
                        f"{artifact} depends on missing {dep}"
                    )

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("\n=== PECS Artifact Audit ===")
        print(f"Schema: {report['schema']}")
        print(f"Generated: {report['creation_timestamp']}")
        print(f"\nCounts:")
        for k, v in sorted(report["counts"].items()):
            print(f"  {k}: {v}")
        print(f"\nSemantic Coverage:")
        for c, cov in sorted(report["semantic_coverage"].items()):
            print(f"  {cov['status']:8s} {c}")
        if report["warnings"]:
            print(f"\nWarnings:")
            for w in report["warnings"]:
                print(f"  - {w}")


def _cmd_explain_query(args: argparse.Namespace) -> None:
    """Diagnose why PECS returns specific runtime targets."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    from pecs_query.explain import explain_query
    query = args.query
    explanation = explain_query(workspace_root, query)
    query_terms = explanation["parsed_terms"]

    if args.json:
        explanation["timestamp"] = datetime.datetime.utcnow().isoformat() + "Z"
        print(json.dumps(explanation, indent=2, sort_keys=True))
    else:
        print(f"\n=== Query Explanation ===")
        print(f"Query: {query}")
        print(f"Parsed terms: {query_terms}")
        print(f"\nLocality matches ({len(explanation['locality_matches'])}):")
        for m in explanation["locality_matches"][:10]:
            print(f"  {m['id']}")
            print(f"    file: {m['file']}")
            print(f"    matched: {m['matched_terms']}")
        if len(explanation["locality_matches"]) > 10:
            print(f"  ... and {len(explanation['locality_matches']) - 10} more")
        print(f"\nTopology matches ({len(explanation['topology_matches'])}):")
        for m in explanation["topology_matches"][:5]:
            print(f"  {m['from']} --{m['type']}--> {m['to']}")
        print(f"\nConfidence: {explanation['confidence']:.2f}")


def _cmd_compare_query(args: argparse.Namespace) -> None:
    """Compare PECS projection against text search for a query."""
    workspace_root = Path(args.workspace_root).resolve()
    if not workspace_root.exists():
        logger.error(f"Workspace does not exist: {workspace_root}")
        sys.exit(1)

    query = args.query
    from pecs_query.query_parser import QueryParser

    parse_result = QueryParser.parse(query)
    query_terms = parse_result.terms

    pecs_dir = workspace_root / ".pecs"
    locality = _load_json(pecs_dir / "locality_index.json", {})
    topology = _load_json(pecs_dir / "topology_compact.json", {})

    report = {
        "query": query,
        "parsed_terms": query_terms,
        "sections": dict(parse_result.sections),
        "semantic_hints": dict(parse_result.semantic_hints),
        "methods": {},
        "differences": [],
    }

    # Method 1: filesystem grep (text search)
    grep_results = set()
    for term in query_terms:
        try:
            result = subprocess.run(
                ["grep", "-rl", "--include=*.py", term, str(workspace_root)],
                capture_output=True, text=True, timeout=10,
                cwd=str(workspace_root),
            )
            for line in result.stdout.strip().splitlines():
                if line:
                    grep_results.add(line)
        except Exception:
            pass
    report["methods"]["grep"] = {
        "result_count": len(grep_results),
        "results": sorted(grep_results)[:20],
    }

    # Method 2: locality index
    loc_matches = set()
    if isinstance(locality, dict):
        for pecs_id in locality:
            text = pecs_id.lower()
            if any(t in text for t in query_terms):
                loc_matches.add(pecs_id)
    report["methods"]["locality_index"] = {
        "result_count": len(loc_matches),
        "results": sorted(loc_matches)[:20],
    }

    # Method 3: topology edges
    topo_matches = set()
    if isinstance(topology, dict):
        for edge in topology.get("edges", []):
            text = (str(edge.get("from", "")) + " " + str(edge.get("to", ""))).lower()
            if any(t in text for t in query_terms):
                topo_matches.add(edge.get("from", ""))
                topo_matches.add(edge.get("to", ""))
    report["methods"]["topology"] = {
        "result_count": len(topo_matches),
        "results": sorted(topo_matches)[:20],
    }

    # Differences: entities found by grep but not by PECS methods
    grep_only = grep_results - set(
        m.replace("PECS_ID:", "").replace(".", "/") + ".py"
        for m in loc_matches | topo_matches
    )
    report["differences"] = [
        f"grep found but PECS missed: {f}"
        for f in sorted(grep_only)[:20]
    ]

    if args.json:
        report["timestamp"] = datetime.datetime.utcnow().isoformat() + "Z"
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"\n=== Query Comparison ===")
        print(f"Query: {query}")
        print(f"\nGrep search: {report['methods']['grep']['result_count']} results")
        print(f"Locality index: {report['methods']['locality_index']['result_count']} results")
        print(f"Topology: {report['methods']['topology']['result_count']} results")
        if report["differences"]:
            print(f"\nDifferences ({len(report['differences'])}):")
            for d in report["differences"][:10]:
                print(f"  - {d}")


def main() -> None:
    parser = argparse.ArgumentParser(description="PECS workspace management CLI")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # Legacy init command
    init_parser = subparsers.add_parser(
        "init", help="Initialize PECS workspace (legacy)"
    )
    init_parser.add_argument("workspace_root", help="Target workspace root path")
    init_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    init_parser.set_defaults(func=_cmd_init)

    # New commands
    install_parser = subparsers.add_parser(
        "install-workspace-assets", help="Install PECS workspace assets"
    )
    install_parser.add_argument("workspace_root", help="Target workspace root path")
    install_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    install_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    install_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    install_parser.set_defaults(func=_cmd_install_workspace_assets)

    bootstrap_parser = subparsers.add_parser(
        "bootstrap-workspace",
        help="Install, start daemon, refresh continuity, and validate a workspace",
    )
    bootstrap_parser.add_argument("workspace_root", help="Target workspace root path")
    bootstrap_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    bootstrap_parser.add_argument(
        "--mcp-service-root",
        default="",
        help="Workspace root used by the registered MCP service (defaults to target workspace)",
    )
    bootstrap_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    bootstrap_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    bootstrap_parser.set_defaults(func=_cmd_bootstrap_workspace)

    setup_parser = subparsers.add_parser(
        "setup-workspace",
        help="Alias for bootstrap-workspace",
    )
    setup_parser.add_argument("workspace_root", help="Target workspace root path")
    setup_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    setup_parser.add_argument(
        "--mcp-service-root",
        default="",
        help="Workspace root used by the registered MCP service (defaults to target workspace)",
    )
    setup_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    setup_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    setup_parser.set_defaults(func=_cmd_bootstrap_workspace)

    interactive_parser = subparsers.add_parser(
        "interactive-setup",
        help="Interactively configure and bootstrap a workspace",
    )
    interactive_parser.add_argument(
        "workspace_root",
        nargs="?",
        default="",
        help="Target workspace root path",
    )
    interactive_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    interactive_parser.add_argument(
        "--mcp-service-root",
        default="",
        help="Workspace root used by the registered MCP service (defaults to target workspace)",
    )
    interactive_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    interactive_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    interactive_parser.set_defaults(func=_cmd_interactive_setup)

    rebind_parser = subparsers.add_parser(
        "rebind-workspace",
        help="Refresh PECS workspace bindings after install root relocation",
    )
    rebind_parser.add_argument("workspace_root", help="Target workspace root path")
    rebind_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    rebind_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    rebind_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    rebind_parser.add_argument(
        "--safe-migration",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration during migration",
    )
    rebind_parser.set_defaults(func=_cmd_rebind_workspace)

    refresh_bindings_parser = subparsers.add_parser(
        "refresh-workspace-bindings",
        help="Alias for rebind-workspace",
    )
    refresh_bindings_parser.add_argument("workspace_root", help="Target workspace root path")
    refresh_bindings_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    refresh_bindings_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    refresh_bindings_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    refresh_bindings_parser.set_defaults(func=_cmd_rebind_workspace)

    migrate_parser = subparsers.add_parser(
        "migrate-workspace",
        help="Migrate workspace bindings to current PECS install root",
    )
    migrate_parser.add_argument("workspace_root", help="Target workspace root path")
    migrate_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    migrate_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    migrate_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    migrate_parser.set_defaults(func=_cmd_migrate_workspace)

    rebind_all_parser = subparsers.add_parser(
        "rebind-all-workspaces",
        help="Rebind all registered PECS workspaces to current install root",
    )
    rebind_all_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    rebind_all_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    rebind_all_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    rebind_all_parser.set_defaults(func=_cmd_rebind_all_workspaces)

    verify_parser = subparsers.add_parser(
        "verify-workspace", help="Verify workspace installation"
    )
    verify_parser.add_argument("workspace_root", help="Target workspace root path")
    verify_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )
    verify_parser.set_defaults(func=_cmd_verify_workspace)

    repair_parser = subparsers.add_parser(
        "repair-workspace", help="Repair broken workspace installation"
    )
    repair_parser.add_argument("workspace_root", help="Target workspace root path")
    repair_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    repair_parser.set_defaults(func=_cmd_repair_workspace)

    status_parser = subparsers.add_parser(
        "status", help="Show daemon and workspace status"
    )
    status_parser.add_argument(
        "workspace_root",
        nargs="?",
        default="",
        help="Target workspace root path (default: current directory)",
    )
    status_parser.set_defaults(func=_cmd_status)

    health_parser = subparsers.add_parser(
        "health", help="Show authoritative daemon health status"
    )
    health_parser.add_argument(
        "workspace_root",
        nargs="?",
        default="",
        help="Target workspace root path (default: current directory)",
    )
    health_parser.set_defaults(func=_cmd_health)

    doctor_parser = subparsers.add_parser(
        "doctor", help="Diagnose PECS installation and environment"
    )
    doctor_parser.add_argument(
        "workspace_root",
        nargs="?",
        default="",
        help="Target workspace root path (default: current directory)",
    )
    doctor_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    doctor_parser.set_defaults(func=_cmd_doctor)

    # ── daemon subcommand group ──────────────────────────────────────────

    daemon_parser = subparsers.add_parser(
        "daemon",
        help="Manage the PECS daemon (start/stop/restart/status)",
    )
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_command", required=True)

    daemon_start = daemon_sub.add_parser("start", help="Start the PECS daemon")
    daemon_start.add_argument("workspace_root", help="Target workspace root path")
    daemon_start.set_defaults(func=_cmd_daemon_start)

    daemon_stop = daemon_sub.add_parser("stop", help="Stop the PECS daemon")
    daemon_stop.add_argument("workspace_root", help="Target workspace root path")
    daemon_stop.set_defaults(func=_cmd_daemon_stop)

    daemon_restart = daemon_sub.add_parser("restart", help="Restart the PECS daemon")
    daemon_restart.add_argument("workspace_root", help="Target workspace root path")
    daemon_restart.set_defaults(func=_cmd_daemon_restart)

    daemon_status = daemon_sub.add_parser("status", help="Show daemon status")
    daemon_status.add_argument("workspace_root", help="Target workspace root path")
    daemon_status.set_defaults(func=_cmd_daemon_status_sub)

    # ── clean ────────────────────────────────────────────────────────────

    clean_parser = subparsers.add_parser(
        "clean",
        help="Remove generated PECS artifacts",
    )
    clean_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    clean_parser.add_argument(
        "--artifacts", action="store_true", default=False,
        help="Remove generated artifacts (.pecs/*.json) but preserve config and tools",
    )
    clean_parser.add_argument(
        "--runtime", action="store_true", default=False,
        help="Remove runtime data (locality, topology, daemon state)",
    )
    clean_parser.add_argument(
        "--all", action="store_true", default=False,
        help="Remove all generated PECS artifacts (equivalent to --artifacts --runtime)",
    )
    clean_parser.set_defaults(func=_cmd_clean)

    # ── rebuild ──────────────────────────────────────────────────────────

    rebuild_parser = subparsers.add_parser(
        "rebuild",
        help="Deterministic clean rebuild of all PECS artifacts",
    )
    rebuild_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    rebuild_parser.add_argument(
        "--repo-root", default="",
        help="PECS repository root (default: parent of workspace_bridge_cli.py)",
    )
    rebuild_parser.add_argument(
        "--incremental", action="store_true", default=False,
        help="Skip full clean; only rebuild stale artifacts",
    )
    rebuild_parser.set_defaults(func=_cmd_rebuild)

    # ── validate-artifacts ───────────────────────────────────────────────

    validate_artifacts_parser = subparsers.add_parser(
        "validate-artifacts",
        help="Validate individual PECS artifacts for consistency and correctness",
    )
    validate_artifacts_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    validate_artifacts_parser.add_argument("--json", action="store_true", default=False,
        help="Output JSON report")
    validate_artifacts_parser.set_defaults(func=_cmd_validate_artifacts)

    # ── audit-artifacts ──────────────────────────────────────────────────

    audit_artifacts_parser = subparsers.add_parser(
        "audit-artifacts",
        help="Comprehensive audit of PECS artifacts including semantic coverage",
    )
    audit_artifacts_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    audit_artifacts_parser.add_argument("--json", action="store_true", default=False,
        help="Output JSON report")
    audit_artifacts_parser.add_argument(
        "--concepts", nargs="*", default=[],
        help="Specific engineering concepts to check for coverage (default: canonical set)",
    )
    audit_artifacts_parser.set_defaults(func=_cmd_audit_artifacts)

    # ── explain-query ────────────────────────────────────────────────────

    explain_parser = subparsers.add_parser(
        "explain-query",
        help="Diagnose why PECS returns specific runtime targets for a query",
    )
    explain_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    explain_parser.add_argument(
        "--query", required=True,
        help="Free-text query to explain",
    )
    explain_parser.add_argument("--json", action="store_true", default=False,
        help="Output JSON report")
    explain_parser.set_defaults(func=_cmd_explain_query)

    # ── compare-query ────────────────────────────────────────────────────

    compare_parser = subparsers.add_parser(
        "compare-query",
        help="Compare PECS projection against text search for a query",
    )
    compare_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    compare_parser.add_argument(
        "--query", required=True,
        help="Query term to compare across retrieval methods",
    )
    compare_parser.add_argument("--json", action="store_true", default=False,
        help="Output JSON report")
    compare_parser.set_defaults(func=_cmd_compare_query)

    upgrade_parser = subparsers.add_parser(
        "upgrade-workspace",
        help="Run the canonical PECS workspace upgrade pipeline",
    )
    upgrade_parser.add_argument("workspace_root", help="Target workspace root path")
    upgrade_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    upgrade_parser.add_argument(
        "--mcp-service-root",
        default="",
        help="Workspace root used by the registered MCP service (defaults to target workspace)",
    )
    upgrade_parser.set_defaults(func=_cmd_upgrade_workspace)

    refresh_managed_parser = subparsers.add_parser(
        "refresh-managed-assets",
        help="Refresh managed PECS workspace assets without wiping continuity",
    )
    refresh_managed_parser.add_argument("workspace_root", help="Target workspace root path")
    refresh_managed_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    refresh_managed_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    refresh_managed_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    refresh_managed_parser.set_defaults(func=_cmd_install_workspace_assets)

    stop_daemon_parser = subparsers.add_parser(
        "stop-daemon",
        help="Stop the PECS daemon for the workspace",
    )
    stop_daemon_parser.add_argument("workspace_root", help="Target workspace root path")
    stop_daemon_parser.set_defaults(func=lambda args: _stop_workspace_daemon(Path(args.workspace_root).resolve()))

    restart_daemon_parser = subparsers.add_parser(
        "restart-daemon",
        help="Restart the PECS daemon for the workspace",
    )
    restart_daemon_parser.add_argument("workspace_root", help="Target workspace root path")
    restart_daemon_parser.set_defaults(func=_cmd_restart_daemon)

    rebuild_continuity_parser = subparsers.add_parser(
        "rebuild-continuity",
        help="Regenerate derived continuity artifacts without destructive reset",
    )
    rebuild_continuity_parser.add_argument("workspace_root", help="Target workspace root path")
    rebuild_continuity_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    rebuild_continuity_parser.set_defaults(func=_cmd_refresh_workspace)

    rebuild_topology_parser = subparsers.add_parser(
        "rebuild-topology",
        help="Refresh runtime and topology artifacts without destroying continuity",
    )
    rebuild_topology_parser.add_argument("workspace_root", help="Target workspace root path")
    rebuild_topology_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    rebuild_topology_parser.set_defaults(func=_cmd_refresh_topology_workspace)

    safe_migration_parser = subparsers.add_parser(
        "safe-migration",
        help="Alias for rebind-workspace with preserve-first behavior",
    )
    safe_migration_parser.add_argument("workspace_root", help="Target workspace root path")
    safe_migration_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    safe_migration_parser.add_argument(
        "--upgrade",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration",
    )
    safe_migration_parser.add_argument(
        "--preserve",
        dest="preserve",
        action="store_true",
        help="Preserve existing user configuration (alias)",
    )
    safe_migration_parser.set_defaults(func=_cmd_rebind_workspace)

    # Legacy refresh command
    refresh_parser = subparsers.add_parser(
        "refresh",
        help="Refresh continuity state (continuity bootstrap)",
    )
    refresh_parser.add_argument("workspace_root", help="Target workspace root path")
    refresh_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    refresh_parser.set_defaults(func=_cmd_refresh_topology_workspace)

    hydrate_parser = subparsers.add_parser(
        "hydrate-workspace",
        help="Hydrate workspace continuity from chat history and runtime artifacts",
    )
    hydrate_parser.add_argument("workspace_root", help="Target workspace root path")
    hydrate_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    hydrate_parser.set_defaults(func=_cmd_refresh_workspace)

    # Legacy validate command
    workspace_ready_parser = subparsers.add_parser(
        "workspace-ready",
        help="Evaluate workspace readiness using the canonical Workspace Readiness Authority.",
        description="Run the Workspace Readiness Authority and report whether the target workspace is ready.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes:\n"
            "  0 = workspace is ready\n"
            "  1 = workspace is not ready or an evaluation error occurred\n"
            "  2 = invalid usage or missing workspace path\n\n"
            "Usage examples:\n"
            "  pecs workspace-ready /path/to/workspace\n"
            "  pecs workspace-ready --workspace /path/to/workspace --json\n"
        ),
    )
    workspace_ready_parser.add_argument(
        "workspace_root",
        nargs="?",
        metavar="WORKSPACE_ROOT",
        help="Target workspace root path",
    )
    workspace_ready_parser.add_argument(
        "--workspace",
        dest="workspace_root_override",
        metavar="WORKSPACE_ROOT",
        help="Target workspace root path",
    )
    workspace_ready_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    workspace_ready_parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON report.",
    )
    workspace_ready_parser.set_defaults(func=_cmd_workspace_ready)

    validate_parser = subparsers.add_parser(
        "validate", help="Validate continuity state"
    )
    validate_parser.add_argument("workspace_root", help="Target workspace root path")
    validate_parser.add_argument(
        "--repo-root",
        default="",
        help="PECS repository root",
    )
    validate_parser.set_defaults(func=_cmd_validate_workspace)

    history_parser = subparsers.add_parser(
        "history-audit", help="Inspect sourced conversation evidence independently of code validation")
    history_parser.add_argument("workspace_root")
    history_parser.add_argument("--query", default="")
    history_parser.add_argument("--thread-id", action="append", default=[])
    history_parser.add_argument("--limit", type=int, default=25)
    history_parser.add_argument("--offset", type=int, default=0)
    history_parser.add_argument("--full-text", action="store_true")
    history_parser.set_defaults(func=_cmd_history_audit)

    consult_parser = subparsers.add_parser(
        "consult",
        help="Query PECS for engineering context. Canonical consumer-facing command.",
    )
    consult_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    consult_parser.add_argument("--query", default="", help="Free-text query for PECS")
    consult_parser.add_argument(
        "--source", default="consumer",
        help="Consumer identity: continue, copilot, kimi, commandcode (default: consumer)",
    )
    consult_parser.add_argument("--profile", default="medium", choices=["small", "medium", "large"])
    consult_parser.add_argument("--model-name", default="", help="Model identity")
    consult_parser.add_argument("--model-source", default="", help="Model source/provider")
    consult_parser.add_argument("--model-size", default="medium", choices=["small", "medium", "large"])
    consult_parser.add_argument("--provider", default="")
    consult_parser.add_argument("--context-window", type=int, default=32768)
    consult_parser.add_argument("--local-vs-frontier", default="unknown", choices=["local", "frontier", "unknown"])
    consult_parser.add_argument("--reasoning-capability-class", default="unknown", choices=["small", "medium", "frontier", "unknown"])
    consult_parser.add_argument(
        "--output", default="",
        help="Write JSON result to this file instead of stdout",
    )
    response_view_group = consult_parser.add_mutually_exclusive_group()
    response_view_group.add_argument(
        "--full-response", action="store_true",
        help="Return the complete machine-readable projection (explicit opt-in)",
    )
    response_view_group.add_argument(
        "--response-view",
        choices=["locality_card.v3"],
        default="",
        help="Select the compact, user-readable locality_card.v3 projection",
    )
    consult_parser.add_argument(
        "--no-write", action="store_true",
        help=(
            "STRICT_NO_WRITE: run the consultation without persisting a forensic "
            "record, telemetry or temporary files"
        ),
    )
    consult_parser.add_argument(
        "--trace-source-ids",
        action="append",
        default=[],
        help="Opt-in exact source identity stage trace (repeatable)",
    )
    consult_parser.set_defaults(func=_cmd_consult)

    query_pipeline_parser = subparsers.add_parser(
        "query-pipeline",
        help="Run query terms through Evidence Correlation -> Navigation Graph",
    )
    query_pipeline_parser.add_argument(
        "workspace_root",
        nargs="?",
        default=".",
        help="Target workspace root path (default: current directory)",
    )
    query_pipeline_parser.add_argument(
        "--terms",
        dest="terms",
        action="append",
        default=[],
        help="Query term (can be repeated)",
    )
    query_pipeline_parser.add_argument(
        "--max-clusters",
        type=int,
        default=3,
        help="Maximum evidence clusters to select (default: 3)",
    )
    query_pipeline_parser.add_argument(
        "--max-nodes",
        type=int,
        default=40,
        help="Maximum navigation graph nodes (default: 40)",
    )
    query_pipeline_parser.add_argument(
        "--max-depth",
        type=int,
        default=2,
        help="Maximum graph expansion depth (default: 2)",
    )
    query_pipeline_parser.add_argument(
        "--output",
        default="",
        help="Write JSON result to this file instead of stdout",
    )
    query_pipeline_parser.add_argument(
        "--use-dumps",
        action="store_true",
        default=False,
        help="Prefer daemon-written workspace_graph.json / workspace_registry.json dumps when available",
    )
    query_pipeline_parser.set_defaults(func=_cmd_query_pipeline)

    observe_snapshot_parser = subparsers.add_parser(
        "observe-projection-snapshot",
        help="Capture one optional emitted-envelope projection snapshot",
    )
    observe_snapshot_parser.add_argument("workspace_root", help="Target workspace root path")
    observe_snapshot_parser.add_argument("--query", default="runtime locality reconciliation")
    observe_snapshot_parser.add_argument("--query-source", default="copilot")
    observe_snapshot_parser.add_argument("--model-name", required=True)
    observe_snapshot_parser.add_argument("--model-source", default="")
    observe_snapshot_parser.add_argument("--provider", default="")
    observe_snapshot_parser.add_argument("--model-size", default="medium")
    observe_snapshot_parser.add_argument("--profile-class", required=True, choices=["local", "frontier", "unknown"])
    observe_snapshot_parser.add_argument("--local-vs-frontier", required=True, choices=["local", "frontier", "unknown"])
    observe_snapshot_parser.add_argument("--reasoning-capability-class", default="unknown", choices=["small", "medium", "frontier", "unknown"])
    observe_snapshot_parser.add_argument("--context-window", type=int, default=32768)
    observe_snapshot_parser.add_argument("--session-id", default="")
    observe_snapshot_parser.add_argument("--max-records", type=int, default=400)
    observe_snapshot_parser.set_defaults(func=_cmd_observe_projection_snapshot)

    observe_daemon_parser = subparsers.add_parser(
        "observe-projection-daemon",
        help="Capture bounded optional emitted-envelope projection snapshots",
    )
    observe_daemon_parser.add_argument("workspace_root", help="Target workspace root path")
    observe_daemon_parser.add_argument("--query", default="runtime locality reconciliation")
    observe_daemon_parser.add_argument("--query-source", default="copilot")
    observe_daemon_parser.add_argument("--model-name", required=True)
    observe_daemon_parser.add_argument("--model-source", default="")
    observe_daemon_parser.add_argument("--provider", default="")
    observe_daemon_parser.add_argument("--model-size", default="medium")
    observe_daemon_parser.add_argument("--profile-class", required=True, choices=["local", "frontier", "unknown"])
    observe_daemon_parser.add_argument("--local-vs-frontier", required=True, choices=["local", "frontier", "unknown"])
    observe_daemon_parser.add_argument("--reasoning-capability-class", default="unknown", choices=["small", "medium", "frontier", "unknown"])
    observe_daemon_parser.add_argument("--context-window", type=int, default=32768)
    observe_daemon_parser.add_argument("--session-id", default="")
    observe_daemon_parser.add_argument("--max-records", type=int, default=400)
    observe_daemon_parser.add_argument("--iterations", type=int, default=20)
    observe_daemon_parser.add_argument("--interval-seconds", type=float, default=2.0)
    observe_daemon_parser.set_defaults(func=_cmd_observe_projection_daemon)

    args = parser.parse_args()

    _setup_logging(args.verbose)

    if not args.command:
        parser.print_help()
        sys.exit(0)

    args.func(args)


if __name__ == "__main__":
    main()
