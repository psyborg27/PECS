"""PECS-LITE Projection Hardener

Implements compact, high-confidence, small-model-friendly locality projection.

This module enforces:
- Hard limits on projection breadth
- Confidence-ordered target selection
- Token budgeting for constrained models
- Locality entropy reduction
- Query flow validation diagnostics
- Small-model safety constraints

PECS-LITE exists ONLY to reduce execution-locality entropy for constrained coding models.
It intentionally sacrifices continuity completeness in favor of small-model execution locality precision.
"""

from __future__ import annotations

import json
import re
import os
from types import MappingProxyType
from dataclasses import dataclass, asdict
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Tuple, TypedDict

from integrations.conversation_history import has_unconflicted_accepted_action_followup


EMPTY_MAPPING: Mapping[str, object] = MappingProxyType({})


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


class ProjectionProfile(Enum):
    """Projection profile for different model contexts."""

    SMALL = "small_local"
    MEDIUM = "medium_local"
    LARGE = "large_local"
    FRONTIER_ONLINE = "frontier_online"
    REASONING_FRONTIER = "reasoning_frontier"
    AGENTIC_FRONTIER = "agentic_frontier"


class CapabilityClassifier:
    """Capability-aware profile classifier (vendor-agnostic)."""

    PROFILE_BUDGETS: Dict[str, Dict[str, Any]] = {
        "small_local": {
            "capability_class": "weak_reasoning_local",
            "reasoning_budget": "low",
            "topology_budget": "minimal",
            "locality_aggression": "high",
            "exploration_constraints": "strict",
            "max_related_files": 3,
            "max_symbol_expansions": 5,
            "max_new_files_before_validation": 2,
        },
        "medium_local": {
            "capability_class": "moderate_reasoning_local",
            "reasoning_budget": "medium",
            "topology_budget": "bounded",
            "locality_aggression": "medium",
            "exploration_constraints": "guarded",
            "max_related_files": 5,
            "max_symbol_expansions": 8,
            "max_new_files_before_validation": 3,
        },
        "large_local": {
            "capability_class": "strong_local",
            "reasoning_budget": "high",
            "topology_budget": "bounded_plus",
            "locality_aggression": "medium",
            "exploration_constraints": "guided",
            "max_related_files": 6,
            "max_symbol_expansions": 12,
            "max_new_files_before_validation": 4,
        },
        "frontier_online": {
            "capability_class": "frontier_general",
            "reasoning_budget": "high",
            "topology_budget": "expanded",
            "locality_aggression": "balanced",
            "exploration_constraints": "adaptive",
            "max_related_files": 8,
            "max_symbol_expansions": 16,
            "max_new_files_before_validation": 5,
        },
        "reasoning_frontier": {
            "capability_class": "frontier_reasoning",
            "reasoning_budget": "very_high",
            "topology_budget": "expanded",
            "locality_aggression": "balanced",
            "exploration_constraints": "adaptive",
            "max_related_files": 10,
            "max_symbol_expansions": 20,
            "max_new_files_before_validation": 6,
        },
        "agentic_frontier": {
            "capability_class": "frontier_agentic",
            "reasoning_budget": "very_high",
            "topology_budget": "expanded_plus",
            "locality_aggression": "balanced",
            "exploration_constraints": "adaptive",
            "max_related_files": 12,
            "max_symbol_expansions": 24,
            "max_new_files_before_validation": 8,
        },
    }

    CANONICAL_MAP: Dict[str, str] = {
        "small": "small_local",
        "medium": "medium_local",
        "large": "large_local",
        "execution": "large_local",
        "small_local": "small_local",
        "medium_local": "medium_local",
        "large_local": "large_local",
        "frontier_online": "frontier_online",
        "reasoning_frontier": "reasoning_frontier",
        "agentic_frontier": "agentic_frontier",
        "frontier": "frontier_online",
        "local": "medium_local",
    }

    @classmethod
    def _normalize_profile_hint(cls, hint: str) -> str:
        normalized = str(hint or "").strip().lower()
        if not normalized:
            return ""
        return cls.CANONICAL_MAP.get(normalized, normalized)

    @classmethod
    def classify(
        cls,
        model_name: str,
        model_source: str,
        context_window: int,
        model_size_hint: str,
        profile_class_hint: str = "",
        local_vs_frontier: str = "",
        reasoning_capability_class: str = "",
    ) -> Dict[str, Any]:
        source = str(model_source or "").lower().strip()
        name = str(model_name or "").lower().strip()
        hint = cls._normalize_profile_hint(model_size_hint or "small")
        profile_class_hint = cls._normalize_profile_hint(profile_class_hint)
        local_hint = cls._normalize_profile_hint(local_vs_frontier)
        reasoning_hint = str(reasoning_capability_class or "").strip().lower()
        window = int(context_window or 0)

        detection_method: List[str] = []
        if name:
            detection_method.append("runtime_provider")
        if source:
            detection_method.append("environment_probe")
        detection_method.append("behavioral_inference")

        profile = "small_local"
        confidence = 0.63

        if profile_class_hint in cls.CANONICAL_MAP:
            profile = cls._normalize_profile_hint(profile_class_hint)
            confidence = 0.79 if profile_class_hint in {"large", "execution"} else 0.71
        elif hint in cls.CANONICAL_MAP:
            profile = hint
            confidence = 0.72 if hint == "large_local" else 0.70 if hint == "medium_local" else 0.63
        elif reasoning_hint.startswith("very_high"):
            profile = "reasoning_frontier"
            confidence = 0.78
        elif window >= 250000 and source in {"ollama", "local"}:
            profile = "small_local"
            confidence = max(confidence, 0.73)
        elif window >= 120000 and source in {"openai", "anthropic", "azure", "cloud"}:
            profile = "reasoning_frontier" if "reason" in name else "frontier_online"
            confidence = max(confidence, 0.76)

        if "agent" in name:
            profile = "agentic_frontier"
            confidence = max(confidence, 0.75)

        return {
            "projection_profile": {
                "profile": profile,
                **cls.PROFILE_BUDGETS[profile],
            },
            "model_detection": {
                "model_name": model_name or "unknown",
                "model_source": model_source or "unknown",
                "context_window": window,
                "detection_confidence": round(confidence, 2),
                "detection_method": detection_method,
                "profile_class_hint": profile_class_hint,
                "local_vs_frontier": local_hint,
                "reasoning_capability_class": reasoning_hint,
            },
        }


@dataclass
class ConfidenceScore:
    """Confidence assessment for a runtime target."""

    file_path: str
    confidence: float  # 0.0-1.0
    evidence_type: str  # "active_object", "touched_file", "bundle_entry", "neighbor"
    evidence_strength: int  # 1-5, higher = stronger
    locality_proximity: int  # 0-3, 0=direct, 3=distant neighbor

    def __post_init__(self):
        self.confidence = max(0.0, min(1.0, self.confidence))


@dataclass
class ProjectionMetrics:
    """Health metrics for a projection."""

    profile: str
    projected_target_count: int
    projected_secondary_count: int
    projected_token_estimate: int
    runtime_zone_count: int
    locality_breadth_score: float  # 0.0-1.0, lower = tighter
    entropy_reduction_score: float  # 0.0-1.0, higher = more reduced
    inactive_locality_suppressed: int  # count of filtered files
    wrapper_expansion_depth: int  # 0-3, how deep wrapper chain
    wrapper_expansion_count: int
    has_confirmed_neighborhoods: bool
    progressive_locality_disclosure_applied: bool
    diagnostic_timestamp: str


@dataclass
class QueryFlowDiagnostics:
    """Diagnostics proving authority separation and query flow integrity."""

    queried_pecs_pro: bool  # True if queried via adapter
    workspace_scan_performed: bool  # MUST be False
    topology_reconstructed: bool  # MUST be False
    continuity_state_owned: bool  # MUST be False
    projection_mode: str  # "query_driven" only
    adapter_methods_called: List[str]  # methods invoked on adapter
    artifacts_accessed: List[str]  # .pecs files read
    artifacts_not_generated: List[str]  # things NOT created
    timestamp: str


class CapabilityBundleEnvelope(TypedDict):
    projection_profile: Dict[str, object]
    model_detection: Dict[str, object]


class GovernanceTransferEnvelope(TypedDict):
    engineering_continuity: Dict[str, object]
    capability_bundle: CapabilityBundleEnvelope
    behavioral_signals: Dict[str, object]
    runtime_context: Dict[str, object]


class ConfidenceScorer:
    """Assigns confidence scores to runtime targets based on evidence."""

    # Scoring weights
    ACTIVE_OBJECT_WEIGHT = 0.95
    TOUCHED_FILE_WEIGHT = 0.85
    BUNDLE_ENTRY_WEIGHT = 0.70
    NEIGHBOR_WEIGHT = 0.50
    ACCEPTED_CONTINUITY_WEIGHT = 0.90
    HISTORICAL_CONTINUITY_WEIGHT = 0.55

    # Proximity penalties (0 = no penalty, 1 = 50% penalty)
    DIRECT_PROXIMITY = 0.0
    NEAR_PROXIMITY = 0.15
    ADJACENT_PROXIMITY = 0.30
    DISTANT_PROXIMITY = 0.50

    @classmethod
    def score_target(
        cls,
        file_path: str,
        evidence_type: str,
        evidence_strength: int = 3,
        locality_proximity: int = 0,
    ) -> ConfidenceScore:
        """Assign confidence score to a target."""

        # Base score from evidence type
        base_scores = {
            "active_object": cls.ACTIVE_OBJECT_WEIGHT,
            "touched_file": cls.TOUCHED_FILE_WEIGHT,
            "bundle_entry": cls.BUNDLE_ENTRY_WEIGHT,
            "neighbor": cls.NEIGHBOR_WEIGHT,
            "accepted_continuity": cls.ACCEPTED_CONTINUITY_WEIGHT,
            "historical_continuity": cls.HISTORICAL_CONTINUITY_WEIGHT,
        }

        base = base_scores.get(evidence_type, 0.5)

        # Adjust for evidence strength (1-5 scale)
        strength_factor = 0.7 + (evidence_strength / 5.0) * 0.3

        # Adjust for locality proximity
        proximity_penalties = [
            cls.DIRECT_PROXIMITY,
            cls.NEAR_PROXIMITY,
            cls.ADJACENT_PROXIMITY,
            cls.DISTANT_PROXIMITY,
        ]
        proximity_penalty = proximity_penalties[min(locality_proximity, 3)]

        # Final confidence
        final_confidence = base * strength_factor * (1.0 - proximity_penalty)

        return ConfidenceScore(
            file_path=file_path,
            confidence=final_confidence,
            evidence_type=evidence_type,
            evidence_strength=min(5, max(1, evidence_strength)),
            locality_proximity=min(3, max(0, locality_proximity)),
        )


class EvidenceContradictionResolver:
    """
    Resolves evidence contradictions deterministically.
    """

    @staticmethod
    def resolve_conflicts(evidence_records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Resolve contradictions in evidence records.

        Args:
            evidence_records (List[Dict[str, Any]]): List of evidence records.

        Returns:
            List[Dict[str, Any]]: Updated evidence records with resolved contradictions.
        """
        resolved_records = []

        for record in evidence_records:
            runtime_confirmed = record.get("runtime_confirmed", False)
            user_rejected = record.get("user_rejected", False)
            confidence_score = record.get("confidence_score", 0.0)

            # Downgrade confidence for user-rejected evidence
            if user_rejected:
                record["confidence_score"] *= 0.5

            # Prioritize runtime-confirmed evidence
            if runtime_confirmed:
                record["confidence_score"] = min(record["confidence_score"] + 0.2, 1.0)

            # Mark contradictions as visible
            record["contradiction_visible"] = user_rejected or not runtime_confirmed

            resolved_records.append(record)

        return resolved_records


class ProjectionHardener:
    """Hardens locality projections for small models."""

    # Hard limits by profile
    LIMITS = {
        ProjectionProfile.SMALL: {
            "primary_targets": 3,
            "secondary_neighbors": 2,
            "token_budget": 2000,
            "breadth_limit": 5,
        },
        ProjectionProfile.MEDIUM: {
            "primary_targets": 6,
            "secondary_neighbors": 4,
            "token_budget": 4000,
            "breadth_limit": 10,
        },
        ProjectionProfile.LARGE: {
            "primary_targets": 10,
            "secondary_neighbors": 6,
            "token_budget": 8000,
            "breadth_limit": 16,
        },
        ProjectionProfile.FRONTIER_ONLINE: {
            "primary_targets": 12,
            "secondary_neighbors": 8,
            "token_budget": 10000,
            "breadth_limit": 20,
        },
        ProjectionProfile.REASONING_FRONTIER: {
            "primary_targets": 14,
            "secondary_neighbors": 10,
            "token_budget": 12000,
            "breadth_limit": 24,
        },
        ProjectionProfile.AGENTIC_FRONTIER: {
            "primary_targets": 16,
            "secondary_neighbors": 12,
            "token_budget": 14000,
            "breadth_limit": 28,
        },
    }

    def __init__(self, adapter: Any):
        """Initialize hardener with PECS-PRO query adapter."""
        self.adapter = adapter
        self.diagnostics = QueryFlowDiagnostics(
            queried_pecs_pro=False,
            workspace_scan_performed=False,
            topology_reconstructed=False,
            continuity_state_owned=False,
            projection_mode="query_driven",
            adapter_methods_called=[],
            artifacts_accessed=[],
            artifacts_not_generated=[
                ".pecs/daemon_lite_v2.pid",
                ".pecs/daemon_lite_v2_state.json",
                ".pecs/pecs_lite_runtime_topology.json",
                "workspace runtime topology",
                "workspace scan results",
            ],
            timestamp="",
        )
        self.last_confidence_by_path: Dict[str, Dict[str, Any]] = {}
        self.last_confidence_uncertainty: Dict[str, Any] = {}

    def sanitize_projection(self, projection: Dict[str, Any]) -> Dict[str, Any]:
        """Sanitize projection to remove `.pecs` paths and continuity artifacts."""
        sanitized = {
            "primary_targets": [
                target
                for target in projection.get("primary_targets", [])
                if not target.startswith(".pecs")
            ],
            "secondary_targets": [
                target
                for target in projection.get("secondary_targets", [])
                if not target.startswith(".pecs")
            ],
        }
        return sanitized

    # Compact status vocabulary.  The card must state every evidence source's
    # state without spending budget on the long-form phrases.
    _CARD_STATE = {
        "available": "available",
        "unavailable": "unavailable",
        "none_observed": "none observed",
        "not_reported": "not reported",
        "unknown": "unknown",
        "not_established": "not established",
        "supported": "supported",
    }

    @staticmethod
    def _has_current_source_support(target: Dict[str, Any]) -> bool:
        file_path = str(target.get("file") or target.get("probable_file") or "")
        node_id = str(target.get("node_id") or "")
        line_range = target.get("line_range")
        if (
            target.get("integrity") != "pass"
            or not file_path
            or not node_id
            or not isinstance(line_range, dict)
            or not isinstance(line_range.get("start"), int)
            or isinstance(line_range.get("start"), bool)
            or not isinstance(line_range.get("end"), int)
            or isinstance(line_range.get("end"), bool)
            or line_range["start"] < 1
            or line_range["end"] < line_range["start"]
        ):
            return False

        checks = target.get("validation_checks")
        if not isinstance(checks, dict) or any(
            checks.get(name) != "pass"
            for name in (
                "code_file_correspondence",
                "symbol_correspondence",
                "topology_correspondence",
            )
        ):
            return False

        evidence = target.get("candidate_bound_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        contradictions = evidence.get("contradictions")
        contradictions = contradictions if isinstance(contradictions, dict) else {}
        observed = contradictions.get("observed") or []
        if any(
            isinstance(item, dict)
            and str(item.get("kind") or "").startswith("source_identity")
            for item in observed
        ):
            return False

        provenance = evidence.get("source_provenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        source_objects = provenance.get("source_objects")
        source_objects = source_objects if isinstance(source_objects, dict) else {}
        record = source_objects.get(node_id)
        if not isinstance(record, dict):
            return False

        current_hash = str(record.get("current_source_sha256") or "")
        indexed_hash = str(record.get("indexed_source_sha256") or "")
        target_hashes = {
            str(target.get(key) or "")
            for key in ("source_sha256", "projection_source_sha256")
            if target.get(key)
        }
        valid_hash = (
            len(current_hash) == 64
            and all(character in "0123456789abcdefABCDEF" for character in current_hash)
        )
        if (
            record.get("state") != "available"
            or record.get("node_id") != node_id
            or record.get("source_file") != file_path
            or record.get("source_currentness") != "matches_indexed_source"
            or not valid_hash
            or not current_hash
            or current_hash != indexed_hash
            or not target_hashes
            or any(value != current_hash for value in target_hashes)
        ):
            return False

        source_range = record.get("source_range")
        if source_range is not None and source_range != line_range:
            return False

        pointer = target.get("source_pointer")
        if isinstance(pointer, dict) and (
            pointer.get("file") != file_path
            or pointer.get("line_range") != line_range
            or pointer.get("source_sha256") != current_hash
            or pointer.get("node_id") != node_id
        ):
            return False
        return True

    @staticmethod
    def render_locality_card(projection: Dict[str, Any],
                             max_candidates: Optional[int] = None) -> str:
        """Render a bounded locality card; detailed evidence remains drillable.

        Every projected candidate is rendered by default.  Candidate identity is
        never silently dropped to hit a size target; the explicit
        `max_candidates` override exists only for callers that ask for a head
        slice, and it announces the remainder. Multi-copy source-only cards keep
        physical paths and source IDs distinct while sharing common symbol data.

        The full evidence record stays in the structured projection; the card
        never inlines artifact blobs.
        """

        def state(value: Any) -> str:
            text = str(value or "unknown")
            return ProjectionHardener._CARD_STATE.get(text, text.replace("_", " "))

        def citations() -> str:
            provenance = projection.get("projection_provenance") or {}
            names = [
                str(name).rsplit("/", 1)[-1]
                for name in sorted(provenance)
            ]
            if not names:
                names = [
                str(item).rsplit("/", 1)[-1]
                    for item in (
                        projection.get("continuity_supporting_artifacts") or []
                    )
                ]
            return ", ".join(names) or "n/a"

        def candidate_path_scope(path: str) -> Optional[str]:
            normalized = str(path or "").replace("\\", "/").casefold()
            segments = [segment.strip() for segment in normalized.split("/") if segment.strip()]
            beta_path = any(re.match(r"beta\s*2(?:\b|$)", segment) for segment in segments)
            backup_path = any("backup" in segment for segment in segments)
            if beta_path:
                label = "possible Beta 2 branch/test copy; role/version unverified"
                if backup_path:
                    label += "; backup path"
                return label
            if backup_path:
                return "backup-path copy; role unverified"
            return None

        def history_qualifier(target: Dict[str, Any]) -> Optional[str]:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            history = evidence.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            bits: List[str] = []
            history_citations: List[str] = []

            def citation_label(pointer: Any) -> Optional[str]:
                if not isinstance(pointer, dict):
                    return None
                parts = [
                    f"thread {pointer['thread_id']}" if pointer.get("thread_id") else "",
                    f"turn {pointer['turn_id']}" if pointer.get("turn_id") else "",
                    f"role {pointer['role']}" if pointer.get("role") else "",
                    f"message {pointer['message_id']}" if pointer.get("message_id") else "",
                    f"event {pointer['event_id']}" if pointer.get("event_id") else "",
                ]
                label = ", ".join(part for part in parts if part)
                artifact = str(pointer.get("artifact") or "")
                return label or artifact or None

            def reported_outcome(value: Any) -> str:
                normalized = str(value or "").replace("_", " ").strip()
                for prefix in ("history=", "user reported ", "observed "):
                    if normalized.startswith(prefix):
                        normalized = normalized.removeprefix(prefix).strip()
                if normalized.startswith("observed "):
                    normalized = normalized.removeprefix("observed ").strip()
                if normalized in {"observed", "unknown", "none", "not established"}:
                    return ""
                return f"user reported {normalized}" if normalized else ""

            inferred = history.get("inferred_episode_associations") or []
            if not isinstance(inferred, list):
                inferred = []
            exact_followups = [
                item for item in inferred
                if isinstance(item, dict)
                and item.get("association_type") == "temporal_edit_followup_same_subject"
                and item.get("identity") == "exact_candidate_path_symbol_and_current_source_revision"
            ]
            if exact_followups:
                followup = exact_followups[0]
                outcome = str(followup.get("reported_outcome") or "").replace("_", " ")
                for prefix in ("user reported ", "user stated "):
                    if outcome.startswith(prefix):
                        outcome = outcome.removeprefix(prefix)
                if outcome:
                    bits.append(
                        f"exact candidate edit followed by user-reported {outcome}; "
                        "same-subject temporal association only"
                    )
                edit_id = str(followup.get("edit_event_id") or "")
                episode_id = str(followup.get("episode_id") or "")
                if edit_id:
                    history_citations.append(f"edit {edit_id}")
                if episode_id:
                    history_citations.append(f"episode {episode_id}")
                pointer_label = citation_label(followup.get("edit_source_pointer"))
                if pointer_label:
                    history_citations.append(pointer_label)
                for pointer in (followup.get("source_pointers") or [])[:1]:
                    pointer_label = citation_label(pointer)
                    if pointer_label:
                        history_citations.append(pointer_label)
            elif inferred:
                language_links = [
                    item for item in inferred
                    if isinstance(item, dict)
                    and item.get("association_type") in {
                        "inferred_language_match", "reported_code_reference"
                    }
                ]
                if language_links:
                    bits.append(
                        f"{len(language_links)} related chat episode(s); "
                        "outcome episode-level and unattributed"
                    )
                    episode_id = str(language_links[0].get("episode_id") or "")
                    if episode_id:
                        history_citations.append(f"episode {episode_id}")
                    for pointer in (language_links[0].get("source_pointers") or [])[:1]:
                        pointer_label = citation_label(pointer)
                        if pointer_label:
                            history_citations.append(pointer_label)

            history_records = [
                record for record in (history.get("records") or [])[:2]
                if isinstance(record, dict)
            ]
            unclassified_records = 0
            user_records = 0
            for record in history_records:
                outcome = record.get("source_reported_outcome")
                if outcome:
                    bits.append(reported_outcome(outcome))
                else:
                    unclassified_records += 1
                if str(record.get("role") or "").casefold() == "user":
                    user_records += 1
                pointer_label = citation_label(record.get("source_pointer"))
                if pointer_label:
                    history_citations.append(pointer_label)
            for episode in (history.get("episodes") or [])[:1]:
                if not isinstance(episode, dict):
                    continue
                assessment = episode.get("causality_assessment")
                assessment = assessment if isinstance(assessment, dict) else {}
                attribution = episode.get("reaction_attribution")
                attribution = attribution if isinstance(attribution, dict) else {}
                episode_pointers = episode.get("source_pointers")
                episode_pointers = episode_pointers if isinstance(episode_pointers, list) else []
                pointer_roles = {
                    str(pointer.get("role") or "")
                    for pointer in episode_pointers
                    if isinstance(pointer, dict) and pointer.get("role")
                }
                if pointer_roles:
                    has_user_pointer = "user" in pointer_roles
                else:
                    events = episode.get("events")
                    events = events if isinstance(events, list) else []
                    has_user_pointer = any(
                        isinstance(event, dict) and event.get("role") == "user"
                        for event in events
                    )
                state_value = str(assessment.get("state") or "")
                user_reported_state = state_value.startswith("user_reported_")
                if attribution.get("state") == "embedded_material_unattributed":
                    user_pointer = episode.get("user_source_pointer")
                    user_pointer = user_pointer if isinstance(user_pointer, dict) else {}
                    message_id = user_pointer.get("message_id") or "source message"
                    bits.append(
                        f"embedded report at {message_id} is cited but not classified as user feedback"
                    )
                elif user_reported_state and not has_user_pointer:
                    bits.append("reaction attribution unresolved; no cited user-role source")
                elif state_value.startswith(("history=", "user_reported_", "observed_")):
                    bits.append(reported_outcome(state_value))
                episode_id = str(episode.get("episode_id") or "")
                if episode_id:
                    history_citations.append(f"episode {episode_id}")
                for pointer in episode_pointers[:1]:
                    pointer_label = citation_label(pointer)
                    if pointer_label:
                        history_citations.append(pointer_label)
            if unclassified_records and bits:
                bits.append(f"{unclassified_records} additional unclassified message(s)")
            if not bits and (history_records or history.get("episodes")):
                if user_records:
                    bits.append(
                        f"{user_records} user message(s) explicitly candidate-linked; "
                        "outcome unclassified"
                    )
                else:
                    bits.append("source messages explicitly candidate-linked; outcome unclassified")
            if not bits:
                return None
            unique = ", ".join(dict.fromkeys(bit for bit in bits if bit))
            # These are user/source-reported reactions only.  Independent
            # verification and causality stay explicitly unproven; proximity in a
            # transcript never upgrades them.
            citation_text = "; citation: " + ", ".join(
                dict.fromkeys(history_citations[:2])
            ) if history_citations else ""
            return (
                f"History: {unique}; outcome unverified; causality unproven"
                f"{citation_text}."
            )

        def relevance_reason(target: Dict[str, Any]) -> str:
            """Short, evidence-based reason the candidate matched the query.

            Built only from reported evidence: the matched query terms and the
            evidence sources that contributed.  No topic or semantic guess.
            """
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            terms = [
                str(term) for term in (evidence.get("matched_query_terms") or [])
                if str(term).strip()
            ]
            if terms:
                return "matched " + ", ".join(dict.fromkeys(terms))[:60]
            sources: List[str] = []
            for cluster in evidence.get("clusters") or []:
                if not isinstance(cluster, dict):
                    continue
                for contribution in cluster.get("contributions") or []:
                    source = (
                        contribution.get("evidence_source")
                        if isinstance(contribution, dict) else None
                    )
                    if source:
                        sources.append(str(source))
            unique = list(dict.fromkeys(sources))[:3]
            return ("via " + ", ".join(unique)) if unique else "no query-term match"

        def evidence_inventory(target: Dict[str, Any]) -> str:
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            coverage = evidence.get("evidence_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            history = evidence.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            score = target.get("evidence_score")
            score = score if isinstance(score, dict) else {}
            score_sources = score.get("sources")
            score_sources = score_sources if isinstance(score_sources, dict) else {}

            def source_state(
                name: str, primary: Any = None, fallback: str = "unknown"
            ) -> str:
                primary = primary if isinstance(primary, dict) else {}
                source = score_sources.get(name)
                source = source if isinstance(source, dict) else {}
                return state(primary.get("state") or source.get("state") or fallback)

            physical_fallback = (
                "available"
                if target.get("integrity") == "pass"
                and (target.get("source_pointer") or target.get("file"))
                else "unknown"
            )
            return "; ".join((
                "physical identity: " + source_state(
                    "physical_identity",
                    coverage.get("physical_identity"),
                    physical_fallback,
                ),
                "static topology: " + source_state(
                    "static_topology", coverage.get("static_topology")
                ),
                "runtime observation: " + source_state(
                    "runtime_observation", coverage.get("runtime_observation")
                ),
                "engineering history: " + source_state(
                    "engineering_history", history
                ),
                "independently verified outcome: " + source_state(
                    "independent_outcome"
                ),
            ))

        def compact_candidate_lanes(target: Dict[str, Any]) -> str:
            """Keep each evidence lane visible without repeating long labels."""
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            coverage = evidence.get("evidence_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            history = evidence.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            score = target.get("evidence_score")
            score = score if isinstance(score, dict) else {}
            sources = score.get("sources")
            sources = sources if isinstance(sources, dict) else {}

            def lane_state(name: str, fallback: str = "unknown") -> str:
                lane = sources.get(name)
                lane = lane if isinstance(lane, dict) else {}
                return state(lane.get("state") or fallback)

            physical = coverage.get("physical_identity")
            physical = physical if isinstance(physical, dict) else {}
            topology = sources.get("static_topology")
            topology = topology if isinstance(topology, dict) else {}
            topology_citations = topology.get("citations")
            topology_citations = topology_citations if isinstance(topology_citations, list) else []
            topology_ref = next((
                str(item.get("artifact") or item.get("cluster_id") or "")
                for item in topology_citations
                if isinstance(item, dict)
                and (item.get("artifact") or item.get("cluster_id"))
            ), "")
            topology_label = (
                topology_ref.replace("\\", "/").rsplit("/", 1)[-1] if topology_ref
                else lane_state("static_topology", str(topology.get("state") or "unknown"))
            )

            access_lane = sources.get("recent_locality_access")
            access_lane = access_lane if isinstance(access_lane, dict) else {}
            access_state = state(access_lane.get("state") or "unknown")
            access_citations = access_lane.get("citations")
            access_citations = access_citations if isinstance(access_citations, list) else []
            if (access_state == "supported" and access_citations
                    and isinstance(access_citations[0], dict)):
                access_scope = str(access_citations[0].get("signal") or "range")
                access_label = f"{access_scope} access"
            elif int(access_lane.get("file_level_only_count") or 0) > 0:
                access_label = "file-only access"
            else:
                access_label = access_state

            edit_lane = sources.get("recent_edit")
            edit_lane = edit_lane if isinstance(edit_lane, dict) else {}
            edit_citations = edit_lane.get("citations")
            edit_citations = edit_citations if isinstance(edit_citations, list) else []
            edit_label = state(edit_lane.get("state") or "unknown")
            if edit_label == "supported" and edit_citations:
                citation = edit_citations[0]
                if isinstance(citation, dict):
                    if citation.get("artifact") == "filesystem_mtime":
                        age = citation.get("age_days")
                        age_text = f" {age:g}d" if isinstance(age, (int, float)) else ""
                        edit_label = f"mtime{age_text} file-only"
                    elif citation.get("event_id"):
                        age = citation.get("age_days")
                        age_text = f" {age:g}d" if isinstance(age, (int, float)) else ""
                        baseline_text = (
                            " (baseline unavailable)"
                            if not citation.get("before_sha256") else ""
                        )
                        edit_label = (
                            f"symbol event {str(citation['event_id'])[:8]}"
                            f"{age_text}{baseline_text}"
                        )
                    else:
                        edit_label = str(citation.get("scope") or "recent edit")

            outcome = sources.get("independent_outcome")
            outcome = outcome if isinstance(outcome, dict) else {}
            outcome_label = state(outcome.get("state") or "not_established")
            if outcome_label in {"not established", "not_established"}:
                outcome_label = "unverified"

            pointer = target.get("source_pointer")
            physical_fallback = (
                "supported"
                if target.get("integrity") == "pass"
                and (isinstance(pointer, dict) or target.get("file"))
                else "unknown"
            )
            physical_state = state(
                physical.get("state")
                or lane_state("physical_identity", physical_fallback)
            )
            runtime_state = lane_state("runtime_observation")
            history_state = state(history.get("state") or lane_state("engineering_history"))
            return "; ".join((
                f"physical {physical_state}",
                f"topology {topology_label}",
                f"runtime {runtime_state}",
                f"access {access_label}",
                f"edit {edit_label}",
                f"history {history_state}",
                f"outcome {outcome_label}",
            ))

        def candidate_label(target: Dict[str, Any]) -> str:
            class_name = str(target.get("probable_class") or "")
            method_name = str(
                target.get("probable_method")
                or target.get("resolved_symbol")
                or ""
            )
            if not class_name and target.get("node_type") in {"method", "function"}:
                identity = str(target.get("node_id") or "")
                encoded_identity = identity.partition(":")[2]
                parts = encoded_identity.split(".")
                if (
                    len(parts) >= 2
                    and method_name
                    and parts[-1] == method_name
                ):
                    class_name = parts[-2]
            if class_name and method_name:
                return f"{class_name}.{method_name}"
            return (
                method_name
                or class_name
                or str(target.get("file") or "unresolved")
            )

        assessment = projection.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        insufficient_locality = assessment.get("state") == "insufficient_locality"

        canonical_query = projection.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        query_value = str(
            canonical_query.get("issue") or canonical_query.get("query") or ""
        )
        from pecs_query.query_parser import (
            QueryParser, query_requests_callable_locality, query_term_roles,
        )
        query_roles = query_term_roles(QueryParser.parse(query_value).terms)
        query_concepts = set(query_roles["concepts"])
        query_actions = set(query_roles["actions"])
        from pecs_query.evidence_contract import explicit_symbols
        explicit_query_symbols = {
            str(value).casefold() for value in explicit_symbols(query_value)
        }
        query_requires_callable = query_requests_callable_locality(query_value)

        def has_navigable_symbol(target: Dict[str, Any]) -> bool:
            """Keep file-only and explicitly integrity-failed entries out of cards."""
            pointer = target.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            file_path = str(
                pointer.get("file") or target.get("file")
                or target.get("probable_file") or ""
            )
            line_range = target.get("line_range")
            if not isinstance(line_range, dict):
                line_range = pointer.get("line_range")
            line_range = line_range if isinstance(line_range, dict) else {}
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
            callable_name = str(
                target.get("probable_method") or target.get("method_name") or ""
            )
            if query_requires_callable and not (
                callable_name or node_type in {"method", "function"}
            ):
                return False
            if not (class_name or method_name or symbol_name):
                return False
            if node_type == "file" and not (class_name or method_name):
                return False
            if not (class_name or method_name) and symbol_name:
                if Path(symbol_name).name.casefold() in {
                    Path(file_path).name.casefold(),
                    Path(file_path).stem.casefold(),
                }:
                    return False
            return True

        def is_test_evidence(target: Dict[str, Any]) -> bool:
            path = str(target.get("file") or target.get("probable_file") or "")
            parts = [part.casefold() for part in path.replace("\\", "/").split("/") if part]
            file_name = parts[-1] if parts else ""
            return (
                any(part in {"test", "tests", "testing"} or part.startswith("test_")
                    for part in parts[:-1])
                or file_name.startswith("test_")
                or file_name.endswith(("_test.py", "_tests.py"))
            )

        def score_order(target: Dict[str, Any]) -> tuple:
            # Query fit controls display order; evidence_score stays an
            # independent, source-backed quantity and history never changes it.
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

            # An action match is useful only when the daemon recorded an exact
            # candidate edit and the same-subject user follow-up reported
            # acceptance. A rejection/regression remains visible as history,
            # but cannot make an action recommendation look successful.
            history = evidence.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            associations = history.get("inferred_episode_associations") or []
            associations = associations if isinstance(associations, list) else []
            action_support = int(
                has_unconflicted_accepted_action_followup(associations, query_actions)
            )
            score = target.get("evidence_score")
            score = score if isinstance(score, dict) else {}
            value = score.get("value")
            path = str(target.get("file") or target.get("probable_file") or "")
            is_test = is_test_evidence(target)
            is_backup = any(
                "backup" in segment.casefold()
                for segment in path.replace("\\", "/").split("/")
            )
            tie_break = (int(is_backup), str(target.get("node_id") or target.get("candidate_id") or ""))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return (int(is_test), -int(exact_symbol), -matched_concepts, -action_support, -float(value), *tie_break)
            return (int(is_test), -int(exact_symbol), -matched_concepts, -action_support, float("inf"), *tie_break)

        runtime_targets = [
            item for item in (projection.get("runtime_targets") or [])
            if isinstance(item, dict)
        ]
        visible_runtime_targets = [
            target for target in runtime_targets
            if has_navigable_symbol(target)
            and (
                not insufficient_locality
                or ProjectionHardener._has_current_source_support(target)
            )
        ]
        withheld_runtime_targets = [
            target for target in runtime_targets
            if target not in visible_runtime_targets
        ]
        raw_advisory_localities = [
            item for item in (projection.get("advisory_localities") or [])
            if isinstance(item, dict)
        ]
        visible_advisory_localities = [
            item for item in raw_advisory_localities if has_navigable_symbol(item)
        ]
        withheld_target_count = (
            len(withheld_runtime_targets)
            + len(raw_advisory_localities) - len(visible_advisory_localities)
        )
        targets = [
            {
                **target,
                "_advisory_only": insufficient_locality,
                "_advisory_reason": (
                    "ADVISORY"
                    if insufficient_locality else ""
                ),
            }
            for target in visible_runtime_targets
        ]
        targets.extend(
            {
                **target,
                "_advisory_only": True,
                "_advisory_reason": "ADVISORY; not a certified edit target",
            }
            for target in visible_advisory_localities
        )
        targets.sort(key=score_order)
        behavioral_targets = [target for target in targets if is_test_evidence(target)]
        targets = [target for target in targets if not is_test_evidence(target)]
        limit = min(5, len(targets)) if max_candidates is None else max(0, max_candidates)
        lines: List[str] = []
        def query_label() -> str:
            value = str(
                canonical_query.get("issue") or canonical_query.get("query") or ""
            )
            sections = canonical_query.get("sections")
            sections = sections if isinstance(sections, dict) else {}
            request_items = sections.get("request")
            if isinstance(request_items, list) and request_items:
                value = "\n".join(str(item) for item in request_items)
            elif isinstance(value, str) and value:
                # The ordinary projection keeps the canonical input intact.
                # Render only its explicit user-request section when present,
                # so attachment metadata does not become the human-readable
                # query label.
                from pecs_query.query_parser import QueryParser
                request_items = QueryParser.parse(value).sections.get("request")
                if request_items:
                    value = "\n".join(request_items)
            value = " ".join(value.split())
            if len(value) > 72:
                value = value[:69].rstrip() + "..."
            return value

        query_text = query_label()
        if query_text:
            lines.append(f"Query: {query_text}")
        all_source_candidates = [
            item for item in (projection.get("source_candidates") or [])
            if isinstance(item, dict) and has_navigable_symbol(item)
        ]
        behavioral_source_candidates = [
            item for item in all_source_candidates if is_test_evidence(item)
        ]
        source_candidates = [
            item for item in all_source_candidates if not is_test_evidence(item)
        ]
        withheld_source_candidate_count = len(
            [item for item in (projection.get("source_candidates") or []) if isinstance(item, dict)]
        ) - len(all_source_candidates)

        def physical_key(target: Dict[str, Any]):
            pointer = target.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            provenance = target.get("candidate_bound_evidence")
            provenance = provenance if isinstance(provenance, dict) else {}
            source_objects = (provenance.get("source_provenance") or {}).get("source_objects")
            source_objects = source_objects if isinstance(source_objects, dict) else {}
            node_id = str(target.get("node_id") or target.get("candidate_id") or "")
            source_record = source_objects.get(node_id)
            source_record = source_record if isinstance(source_record, dict) else {}
            file_path = str(pointer.get("file") or target.get("file") or target.get("probable_file") or "")
            line_range = target.get("line_range")
            line_range = line_range if isinstance(line_range, dict) else {}
            source_hash = str(
                pointer.get("source_sha256") or target.get("source_sha256")
                or target.get("projection_source_sha256")
                or source_record.get("current_source_sha256") or ""
            )
            class_name = str(target.get("probable_class") or target.get("class_name") or source_record.get("class_name") or "")
            method_name = str(target.get("probable_method") or target.get("method_name") or target.get("symbol_name") or source_record.get("method_name") or "")
            if not (file_path and source_hash and line_range.get("start") and line_range.get("end") and (class_name or method_name)):
                return None
            return (
                file_path.replace("\\", "/").casefold(),
                class_name.casefold(), method_name.casefold(),
                line_range.get("start"), line_range.get("end"), source_hash,
            )

        runtime_keys = {
            key for target in runtime_targets
            if (key := physical_key(target)) is not None
        }
        source_candidates = [
            candidate for candidate in source_candidates
            if physical_key(candidate) not in runtime_keys
        ]
        source_candidates.sort(key=score_order)
        advisory_localities = [
            item for item in (projection.get("advisory_localities") or [])
            if isinstance(item, dict)
        ]
        if (source_candidates or behavioral_source_candidates or behavioral_targets) and not targets:
            query_text = query_text or "not supplied"
            source_limit = min(
                len(source_candidates),
                5 if max_candidates is None else max(0, max_candidates),
            )
            displayed_sources = source_candidates[:source_limit]
            assessment = projection.get("locality_assessment")
            assessment = assessment if isinstance(assessment, dict) else {}
            acceptance = str(assessment.get("acceptance_state") or "not_established")
            lines = ["PECS LOCALITY PROJECTION", f"Query: {query_text}"]
            if not source_candidates and (behavioral_source_candidates or behavioral_targets):
                lines.append(
                    "No supported implementation candidate identified; test sources are "
                    "retained separately as behavioral evidence."
                )
            scope = projection.get("workspace_evidence_scope")
            scope = scope if isinstance(scope, dict) else {}
            workspace_root = str(
                scope.get("source_workspace") or projection.get("workspace_root") or ""
            )
            if workspace_root:
                scope_name = Path(workspace_root).name
                role = str(scope.get("source_role") or "unspecified")
                lines.append(f"Scope: {scope_name} ({role}).")
            for index, candidate in enumerate(displayed_sources, 1):
                pointer = candidate.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                path = str(pointer.get("file") or candidate.get("file") or "unknown")
                line_range = candidate.get("line_range")
                if not isinstance(line_range, dict):
                    line_range = pointer.get("line_range")
                line_range = line_range if isinstance(line_range, dict) else {}
                start_line = line_range.get("start")
                end_line = line_range.get("end")
                span = (
                    f"lines {start_line}-{end_line}"
                    if start_line is not None and end_line is not None
                    else "line range unavailable"
                )
                symbol = candidate_label(candidate)
                if symbol == path:
                    identity = f"{path} ({span})"
                else:
                    identity = f"{path} -> {symbol} ({span})"
                source_kind = str(candidate.get("candidate_kind") or "candidate")
                source_kind = source_kind.replace("_", " ")
                evidence_score = candidate.get("evidence_score")
                evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
                score_value = evidence_score.get("value")
                terms = candidate.get("matched_query_terms")
                if not isinstance(terms, list):
                    terms = evidence_score.get("matched_terms")
                terms = [str(term) for term in (terms or []) if str(term).strip()]
                match_text = (
                    "; match=" + ",".join(dict.fromkeys(terms[:3]))
                    if terms else "; match unknown"
                )
                path_scope = candidate_path_scope(path)
                if path_scope and path_scope.startswith("possible Beta 2"):
                    backup_copy = "backup path" in path_scope
                    path_scope = "possible Beta 2 branch/test; role unverified"
                    if backup_copy:
                        path_scope += "; backup path"
                elif path_scope == "backup-path copy; role unverified":
                    path_scope = "backup path; role unverified"
                scope_text = f"; {path_scope}" if path_scope else ""
                candidate_line = (
                    f"{index}. advisory {source_kind}: {identity}; "
                    f"score {score_value if isinstance(score_value, int) else 'unavailable'} "
                    f"(comparative){match_text}{scope_text}."
                )
                source_hash = str(
                    pointer.get("source_sha256")
                    or candidate.get("source_sha256")
                    or candidate.get("projection_source_sha256")
                    or ""
                )
                candidate_id = str(candidate.get("node_id") or candidate.get("candidate_id") or "")
                qualifier = history_qualifier(candidate)
                evidence_line = (
                    f"Evidence: {compact_candidate_lanes(candidate)}; "
                    f"SHA {source_hash[:10] if source_hash else 'unknown'}; "
                    f"detail source_candidates/{candidate_id or index}."
                )
                lines.append(" ".join(
                    part for part in (candidate_line, evidence_line, qualifier) if part
                ))
            total_candidates = (
                len(source_candidates)
                + len(runtime_targets)
                + len(raw_advisory_localities)
            )
            eligible_count = len(source_candidates) + len(targets)
            omitted_candidates = max(0, eligible_count - len(displayed_sources))
            if omitted_candidates:
                lines.append(
                    f"{omitted_candidates} additional candidate(s) are available "
                    "through candidate paging."
                )
            episodes_payload = projection.get("conversation_episode_evidence")
            episodes_payload = episodes_payload if isinstance(episodes_payload, dict) else {}
            episodes = [
                episode for episode in (episodes_payload.get("episodes") or [])
                if isinstance(episode, dict)
            ]
            artifact_refs = citations()
            if artifact_refs:
                lines.append(f"Artifacts: {artifact_refs}.")
            if episodes:
                labels = list(dict.fromkeys(
                    str((episode.get("causality_assessment") or {}).get("state") or "")
                    .replace("_", " ")
                    for episode in episodes[:3]
                    if isinstance(episode.get("causality_assessment"), dict)
                    and (episode.get("causality_assessment") or {}).get("state")
                ))
                label_text = ", ".join(labels) if labels else "outcome unclassified"
                lines.append(
                    f"Related conversation evidence: {len(episodes)} episode(s), "
                    f"{label_text}; not candidate-bound; reports unverified and "
                    "causality not established."
                )
            overall_score = assessment.get("best_relevance_score")
            if overall_score is not None:
                lines.append(f"Overall structural relevance diagnostic: {overall_score}.")
            lines.append(
                f"Candidates are advisory; Locality acceptance: {acceptance.replace('_', ' ')}. "
                "Scores are comparative, not probabilities or edit instructions; "
                "unknown is not negative."
            )
            lines.append("Candidate paging and full evidence: projection handle.")
            evidence_items = behavioral_source_candidates + behavioral_targets
            if evidence_items:
                lines.append("Behavioral evidence (not implementation candidates):")
                for evidence_index, item in enumerate(evidence_items[:5], start=1):
                    path = str(item.get("file") or item.get("probable_file") or "unknown")
                    line_range = item.get("line_range")
                    line_range = line_range if isinstance(line_range, dict) else {}
                    lines.append(
                        f"Test evidence {evidence_index}: {path}:{line_range.get('start', '?')}-"
                        f"{line_range.get('end', '?')}; candidate paging and detail remain available."
                    )
            if withheld_target_count or withheld_source_candidate_count:
                withheld_count = withheld_target_count + withheld_source_candidate_count
                lines.append(
                    f"{withheld_count} candidate(s) withheld from the ordinary card; "
                    "details remain in structured evidence."
                )
            return "\n".join(lines)

        source_limit = len(source_candidates)
        ranked_candidate_lines: List[tuple] = []
        if targets:
            lines.insert(0, "PECS LOCALITY PROJECTION")
        for index, candidate in enumerate(source_candidates[:source_limit], 1):
            source_pointer = candidate.get("source_pointer")
            source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
            line_range = candidate.get("line_range")
            line_range = line_range if isinstance(line_range, dict) else {}
            source_file = str(
                source_pointer.get("file") or candidate.get("file") or "unknown"
            )
            line_text = f"{line_range.get('start', '?')}-{line_range.get('end', '?')}"
            symbol = str(candidate.get("symbol_name") or "source symbol")
            object_path = [source_file]
            if candidate.get("probable_class"):
                object_path.append(str(candidate["probable_class"]))
            if candidate.get("probable_method"):
                object_path.append(str(candidate["probable_method"]))
            elif not candidate.get("probable_class"):
                object_path.append(symbol)
            evidence_score = candidate.get("evidence_score")
            evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
            score_value = evidence_score.get("value")
            score_label = (
                f"Evidence score {score_value} (comparative)"
                if isinstance(score_value, int) and not isinstance(score_value, bool)
                else "candidate evidence score unavailable"
            )
            matched_terms = [
                str(term) for term in candidate.get("matched_query_terms", [])
                if isinstance(term, str) and term
            ]
            matched_context = evidence_score.get("matched_context_dimensions")
            matched_context = (
                matched_context if isinstance(matched_context, list)
                else candidate.get("matched_context_dimensions", [])
            )
            context_label = (
                f"; fields={','.join(str(item) for item in matched_context[:3])}"
                if matched_context else ""
            )
            match_label = (
                f"match={','.join(matched_terms[:6])}"
                if matched_terms else "exact identifier match"
            )
            path_scope = candidate_path_scope(source_file)
            if path_scope and path_scope.startswith("possible Beta 2"):
                backup_copy = "backup path" in path_scope
                path_scope = "possible Beta 2 branch/test; role unverified"
                if backup_copy:
                    path_scope += "; backup path"
            elif path_scope == "backup-path copy; role unverified":
                path_scope = "backup path; role unverified"
            path_scope_label = f"; {path_scope}" if path_scope else ""
            candidate_id = candidate.get("candidate_id") or candidate.get("node_id")
            candidate_line = (
                f"{{candidate_rank}}. advisory: {source_file}:{line_text} "
                f"-> {' -> '.join(object_path[1:]) or 'file-level location'}; "
                f"score {score_value if isinstance(score_value, int) else 'unavailable'} (comparative); "
                f"{match_label}{context_label}{path_scope_label}."
            )
            source_hash = str(source_pointer.get("source_sha256") or "")
            evidence_line = (
                f"Evidence: {compact_candidate_lanes(candidate)}; "
                f"SHA {source_hash[:10] if source_hash else 'unknown'}; "
                f"detail source_candidates/{candidate_id or 'candidate'}."
            )
            ranked_candidate_lines.append(
                (score_order(candidate), f"{candidate_line} {evidence_line}")
            )
        for candidate_index, target in enumerate(targets, 1):
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            coverage = evidence.get("evidence_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}

            provenance = evidence.get("source_provenance")
            objects = (
                provenance.get("source_objects")
                if isinstance(provenance, dict) else {}
            )
            objects = objects if isinstance(objects, dict) else {}
            reference = evidence.get("candidate_node_id") or target.get("node_id")
            record = objects.get(reference)
            record = record if isinstance(record, dict) else {}
            # Currentness is only assertable from the candidate's own source
            # record.  With no record the state is unknown; claiming
            # "not-current" from absent provenance would turn missing evidence
            # into a negative claim about the source.
            if not record:
                currentness = "currentness: unknown"
            elif record.get("source_currentness") == "matches_indexed_source":
                currentness = "current"
            else:
                currentness = "not-current"

            label = candidate_label(target)
            path = str(target.get("file") or target.get("probable_file") or "not specified")
            line_range = target.get("line_range")
            line_range = line_range if isinstance(line_range, dict) else {}
            start_line, end_line = line_range.get("start"), line_range.get("end")
            evidence_score = target.get("evidence_score")
            evidence_score = evidence_score if isinstance(evidence_score, dict) else {}
            evidence_value = evidence_score.get("value")
            if isinstance(evidence_value, int) and not isinstance(evidence_value, bool):
                score_text = f"Evidence score {evidence_value} (comparative)"
            else:
                score_text = "candidate evidence score unavailable"
            advisory_only = (
                target.get("_advisory_only")
                or target.get("authority_type") == "advisory"
                or target.get("acceptance_state") == "not_established"
            )
            status_label = "advisory candidate" if advisory_only else "candidate"
            if start_line is not None and end_line is not None:
                range_text = f"{start_line}-{end_line}"
            else:
                range_text = "range unavailable"
            scope_label = candidate_path_scope(path)
            scope_suffix = f"; {scope_label}" if scope_label else ""
            match_terms = evidence_score.get("matched_terms")
            if not isinstance(match_terms, list):
                match_terms = evidence.get("matched_query_terms")
            match_terms = [str(term) for term in (match_terms or []) if str(term).strip()]
            match_suffix = f"; match={','.join(match_terms[:3])}" if match_terms else ""
            candidate_line = (
                f"{{candidate_rank}}. {status_label}: {path}:{range_text} -> {label}; "
                f"score {evidence_value if isinstance(evidence_value, int) else 'unavailable'} "
                f"(comparative){match_suffix}{scope_suffix}."
            )
            candidate_parts = [candidate_line]

            source_pointer = target.get("source_pointer")
            source_pointer = source_pointer if isinstance(source_pointer, dict) else {}
            source_hash = str(
                source_pointer.get("source_sha256")
                or target.get("source_sha256")
                or target.get("projection_source_sha256")
                or ""
            )
            currentness_text = (
                "verified current source"
                if record.get("source_currentness") == "matches_indexed_source"
                else "currentness: unknown"
                if not record
                else "source does not match indexed content"
            )
            candidate_parts.append(
                f"Evidence: {compact_candidate_lanes(target)}; "
                f"{currentness_text}; SHA {source_hash[:10] if source_hash else 'unknown'}; "
                f"detail handle candidate {candidate_index}."
            )
            wiring = evidence.get("candidate_wiring_summary")
            wiring = wiring if isinstance(wiring, dict) else {}
            anchor_count = wiring.get("producer_anchor_count", 0)
            if isinstance(anchor_count, int) and anchor_count > 0:
                wiring_paths = wiring.get("paths")
                wiring_paths = wiring_paths if isinstance(wiring_paths, list) else []
                if wiring_paths and isinstance(wiring_paths[0], dict):
                    route = wiring_paths[0]
                    labels = route.get("node_labels")
                    labels = labels if isinstance(labels, list) else []
                    edge_types = route.get("edge_types")
                    edge_types = edge_types if isinstance(edge_types, list) else []
                    route_parts = []
                    for index, label in enumerate(labels):
                        route_parts.append(str(label))
                        if index < len(edge_types):
                            route_parts.append(f"-[{edge_types[index]}]->")
                    route_text = " ".join(route_parts)
                    if len(route_text) > 140:
                        route_text = route_text[:137].rstrip() + "..."
                    direction_label = {
                        "producer_to_candidate": "producer to candidate",
                        "candidate_to_producer": "candidate to producer",
                    }.get(route.get("route_direction"))
                    direction_suffix = (
                        f"; route direction {direction_label}"
                        if direction_label else ""
                    )
                    candidate_parts.append(
                        "Static possible wiring (not observed): "
                        f"{route_text or str(route.get('edge_count', 0)) + ' edge(s)'}"
                        f"{direction_suffix}; runtime unknown."
                    )
                elif wiring.get("state") == "same_node_only":
                    candidate_parts.append(
                        "Producer anchor is this candidate; no separate edge path; "
                        "runtime unknown."
                    )
                else:
                    candidate_parts.append(
                        "Static wiring path unavailable; runtime unknown."
                    )

            qualifier = history_qualifier(target)
            if qualifier:
                candidate_parts.append(qualifier)

            contradictions = evidence.get("contradictions")
            contradictions = (
                contradictions if isinstance(contradictions, dict) else {}
            )
            observed = contradictions.get("observed") or []
            if observed:
                first = observed[0]
                if not isinstance(first, dict):
                    candidate_parts.append(
                        f"Contradiction: {first}; precedence not established."
                    )
                else:
                    kind = first.get("kind")
                    # Render the source-provided precedence verbatim when the
                    # evidence supplies one.  "none_inferred" already means "no
                    # precedence was inferred", so it keeps the established
                    # wording and ordinary output stays byte-stable.
                    precedence = first.get("precedence")
                    if isinstance(precedence, str) and precedence.strip() and (
                        precedence.strip() != "none_inferred"
                    ):
                        readable_kind = str(kind or "contradiction").replace("_", " ")
                        readable_precedence = precedence.strip().replace("_", " ")
                        candidate_parts.append(
                            f"Contradiction: {readable_kind}; source precedence: "
                            f"{readable_precedence}."
                        )
                    else:
                        readable_kind = str(kind or "unclassified contradiction").replace("_", " ")
                        candidate_parts.append(
                            f"Contradiction: {readable_kind}; no precedence established."
                        )
            ranked_candidate_lines.append((score_order(target), " ".join(candidate_parts)))

        candidate_limit = (
            5 if max_candidates is None else max(0, max_candidates)
        )
        ranked_candidate_lines.sort(key=lambda item: item[0])
        selected_candidate_lines = ranked_candidate_lines[:candidate_limit]
        lines.extend(
            rendered.replace("{candidate_rank}", str(index))
            for index, (_, rendered) in enumerate(selected_candidate_lines, 1)
        )

        evidence_items = behavioral_source_candidates + behavioral_targets
        if evidence_items:
            lines.append("Behavioral evidence (not implementation candidates):")
            for evidence_index, item in enumerate(evidence_items[:5], start=1):
                path = str(item.get("file") or item.get("probable_file") or "unknown")
                line_range = item.get("line_range")
                line_range = line_range if isinstance(line_range, dict) else {}
                lines.append(
                    f"Test evidence {evidence_index}: {path}:{line_range.get('start', '?')}-"
                    f"{line_range.get('end', '?')}; candidate paging and detail remain available."
                )
        if not targets and not source_candidates and evidence_items:
            lines.append("No supported implementation candidate identified; test sources remain behavioral evidence.")

        episode_payload = projection.get("conversation_episode_evidence")
        episode_payload = episode_payload if isinstance(episode_payload, dict) else {}
        episodes = [
            episode for episode in (episode_payload.get("episodes") or [])
            if isinstance(episode, dict)
        ]
        candidate_ids = {
            str(target.get("node_id") or target.get("candidate_id") or "")
            for target in targets
            if target.get("node_id") or target.get("candidate_id")
        }
        unbound_episodes = []
        for episode in episodes:
            binding = episode.get("candidate_binding")
            binding = binding if isinstance(binding, dict) else {}
            object_ids = {
                str(value) for value in (binding.get("object_ids") or [])
                if str(value)
            }
            if not object_ids.intersection(candidate_ids):
                unbound_episodes.append(episode)
        if unbound_episodes:
            episode_ids = [
                str(episode.get("episode_id"))
                for episode in unbound_episodes[:2]
                if episode.get("episode_id")
            ]
            omitted_unbound = len(unbound_episodes) - len(episode_ids)
            pointer_text = ", ".join(episode_ids)
            if omitted_unbound > 0:
                pointer_text += f", +{omitted_unbound} more"
            truncation = (
                "; episode selection is truncated"
                if episode_payload.get("episodes_truncated")
                else ""
            )
            lines.append(
                f"Related history: {len(unbound_episodes)} retrieved episode(s) are "
                f"not linked to these candidates{truncation}; inspect {pointer_text or 'episode details'} "
                "through the projection handle; causality not established."
            )

        for withheld in withheld_runtime_targets[:2]:
            qualifier = history_qualifier(withheld)
            if not qualifier:
                continue
            node_id = str(withheld.get("node_id") or "unresolved")
            lines.append(
                f"history {node_id[-12:]}: {qualifier}; locality withheld"
            )

        if not source_candidates and not ranked_candidate_lines:
            no_candidate = (
                "no candidate locality resolved for this query "
                f"(score basis: {citations()})"
            )
            withheld_count = withheld_target_count + withheld_source_candidate_count
            if withheld_count:
                no_candidate += (
                    f"; {withheld_count} candidate(s) withheld; "
                    "details remain in structured evidence"
                )
            withheld_history = [
                line for line in lines if line.startswith("history ")
            ]
            return "\n".join([no_candidate, *withheld_history])

        artifact_names = citations()
        if artifact_names:
            lines.append(f"Artifacts: {artifact_names}.")

        remaining = len(ranked_candidate_lines) - len(selected_candidate_lines)
        if remaining > 0:
            lines.append(f"{remaining} additional candidate(s) available through paging.")
        if withheld_target_count:
            lines.append(
                f"{withheld_target_count} candidate(s) withheld from the ordinary card; "
                "details remain in structured evidence"
            )
        if withheld_source_candidate_count:
            lines.append(
                f"{withheld_source_candidate_count} source candidate(s) withheld; "
                "details remain in structured evidence"
            )

        if not lines:
            # Zero candidates: state that plainly.  A citation line alone would
            # read as a scored result with no locality, which is worse than
            # saying nothing was resolved.
            return (
                "no candidate locality resolved for this query "
                f"(score basis: {citations()})"
            )

        assessment = projection.get("locality_assessment")
        assessment = assessment if isinstance(assessment, dict) else {}
        acceptance = str(assessment.get("acceptance_state") or "not_established")
        lines.append(
            f"Candidates are advisory. Acceptance: {acceptance.replace('_', ' ')}; "
            "scores are comparative, "
            "not probabilities or edit instructions. Unknown is not negative."
        )
        return "\n".join(lines)

    @staticmethod
    def generate_operational_guidance(projection: Dict[str, Any]) -> str:
        """Render the compact locality card; full details remain in its handles."""
        return ProjectionHardener.render_locality_card(projection)

    @staticmethod
    def render_detailed_projection(projection: Dict[str, Any]) -> str:
        """Render the long-form projection used for drill-down.

        This is the full structural narrative (per-candidate evidence summary,
        relationships, attributed history, provenance digests).  It is not the
        ordinary consumer output; the card links here by name.
        """

        def items(value: Any) -> List[Any]:
            if value is None:
                return []
            return value if isinstance(value, list) else [value]

        def compact(value: Any) -> str:
            if isinstance(value, dict):
                return "; ".join(
                    f"{key}={compact(item)}"
                    for key, item in list(value.items())[:4]
                )
            if isinstance(value, (list, tuple)):
                return ", ".join(compact(item) for item in list(value)[:4])
            return str(value)

        def digest(value: Any) -> str:
            """Abbreviate a long hash in prose; the full value stays structured."""
            text = str(value or "")
            if len(text) >= 32 and all(c in "0123456789abcdefABCDEF" for c in text):
                return text[:10]
            return text

        def short_query() -> str:
            canonical = projection.get("canonical_query")
            if isinstance(canonical, dict):
                issue = canonical.get("issue")
                if isinstance(issue, str) and issue.strip():
                    text = " ".join(issue.split())
                    return text if len(text) <= 90 else text[:87].rstrip() + "…"
            return "not supplied"

        def object_label(target: Dict[str, Any]) -> str:
            cls = str(target.get("probable_class") or "").strip()
            method = str(target.get("probable_method") or "").strip()
            resolved = target.get("resolved_symbol")
            if cls and method:
                return f"{cls}.{method}"
            if method:
                return method
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
            return ("file-level only; method/function is not resolved by this "
                    "projection.")

        def matched_terms(evidence: Dict[str, Any]) -> List[str]:
            coverage = evidence.get("evidence_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            concept = coverage.get("query_concept_coverage")
            direct = items(evidence.get("matched_query_terms"))
            if direct:
                return [str(t) for t in direct if str(t)]
            if isinstance(concept, dict):
                return [str(t) for t in items(concept.get("matched")) if str(t)]
            return []

        def why_relevant(target: Dict[str, Any], evidence: Dict[str, Any],
                         status: Dict[str, Any]) -> Tuple[str, List[str], str]:
            bits: List[str] = []
            terms = matched_terms(evidence)
            if terms:
                bits.append("query terms: " + ", ".join(dict.fromkeys(terms))[:60])
            sources: List[str] = []
            match_rows: List[str] = []
            for cluster in items(evidence.get("clusters"))[:1]:
                if not isinstance(cluster, dict):
                    continue
                for contribution in items(cluster.get("contributions"))[:3]:
                    if not isinstance(contribution, dict):
                        continue
                    src = (contribution.get("evidence_source")
                           or contribution.get("contributing_source")
                           or contribution.get("source")
                           or contribution.get("source_file"))
                    if not src:
                        continue
                    sources.append(f"source={src}")
                    term_bits = []
                    for key in ("matched_query_terms", "matched_values"):
                        if contribution.get(key):
                            term_bits.append(
                                f"{key}={compact(contribution[key])}"
                            )
                    if term_bits:
                        match_rows.append(f"source={src}; " + "; ".join(term_bits))
            if sources:
                bits.append(", ".join(dict.fromkeys(sources)))
            key = next(
                (k for k in ("relevance_score", "confidence", "correlation_score")
                 if isinstance(target.get(k), (int, float))
                 and not isinstance(target.get(k), bool)),
                None,
            )
            if key:
                semantics = (status.get("confidence_semantics")
                             or status.get("relevance_score_semantics"))
                if (semantics == "structural_query_relevance_not_probability"
                        or target.get("evidence_type") == "structural_correlation"):
                    score_text = (
                        f"Structural query relevance (not probability): {target[key]}"
                    )
                else:
                    score_text = f"Reported {key}: {target[key]}"
            else:
                score_text = ""
            return ("; ".join(bits) or "no distinguishing evidence in this projection",
                    match_rows, score_text)

        def candidate_source_line(target: Dict[str, Any],
                                  evidence: Dict[str, Any]) -> Optional[str]:
            prov = evidence.get("source_provenance")
            objects = prov.get("source_objects") if isinstance(prov, dict) else {}
            if not isinstance(objects, dict):
                return None
            ref = evidence.get("candidate_node_id") or target.get("node_id")
            record = objects.get(ref)
            if not isinstance(record, dict):
                return None
            rng = record.get("source_range")
            span = (f"{rng.get('start')}-{rng.get('end')}"
                    if isinstance(rng, dict) else "unavailable")
            identity = ".".join(
                v for v in (record.get("class_name"), record.get("method_name")) if v
            ) or "file-level"
            bits = [f"Candidate source: {record.get('source_file') or 'unavailable'} "
                    f"{identity} lines={span}",
                    f"source-currentness={record.get('source_currentness', 'unknown')}"]
            if record.get("current_source_sha256"):
                bits.append(f"source_sha256={digest(record['current_source_sha256'])}")
            return "; ".join(bits)

        def related_rows(evidence: Dict[str, Any], file_path: str) -> List[str]:
            rows: List[str] = []
            for cluster in items(evidence.get("clusters"))[:1]:
                if not isinstance(cluster, dict):
                    continue
                cluster_id = cluster.get("cluster_id") or "cluster"
                contributions = items(cluster.get("contributions"))
                edges = items(cluster.get("incident_edges"))
                rows.append(
                    f"   - {file_path}: Evidence group: {cluster_id}; "
                    f"{len(contributions)} contributing source(s), "
                    f"{len(edges)} static relationship(s)."
                )
                for edge in edges[:3]:
                    if not isinstance(edge, dict):
                        continue
                    edge_type = (edge.get("edge_type") or edge.get("type")
                                 or "relationship")
                    src = (edge.get("source_node_id") or edge.get("source")
                           or edge.get("from") or edge.get("source_node"))
                    dst = (edge.get("target_node_id") or edge.get("target")
                           or edge.get("to") or edge.get("target_node"))
                    if src or dst:
                        rows.append(
                            f"   - {file_path}: Static relationship ({edge_type}): "
                            f"{src or '?'} -> {dst or '?'}"
                        )
            return rows

        def history_rows(evidence: Dict[str, Any], file_path: str):
            history = evidence.get("historical_evidence")
            history = history if isinstance(history, dict) else {}
            state = str(history.get("state") or "unknown")
            rows: List[str] = []
            index_pointer = None
            if state == "unknown":
                return (["   - " + file_path + ": none bound to this locality "
                         "(absence is not negative evidence)"], None, False)
            if state == "unavailable":
                return (["   - " + file_path + ": unavailable for this locality"],
                        None, False)
            for record in items(history.get("records"))[:3]:
                if not isinstance(record, dict):
                    continue
                pointer = record.get("source_pointer")
                pointer = pointer if isinstance(pointer, dict) else {}
                if pointer.get("artifact") and not index_pointer:
                    index_pointer = str(pointer["artifact"])
                parts = [f"{record.get('role') or 'unknown'}-reported"]
                outcome = record.get("source_reported_outcome")
                if outcome:
                    parts.append(str(outcome))
                revision = record.get("code_revision_state")
                if revision and revision != "unknown":
                    parts.append(f"source {revision}")
                for key in ("source_code_sha256", "current_source_sha256"):
                    value = record.get(key)
                    if value:
                        parts.append(f"{key}={digest(value)}")
                parts.append("independent_verification="
                             + str(record.get("independent_verification")
                                   or "not_established"))
                details = "; ".join(parts)
                artifact = pointer.get("artifact")
                thread, msg = pointer.get("thread_id"), pointer.get("message_id")
                locator = []
                if msg:
                    locator.append(f"message_id={msg}")
                if thread:
                    locator.append(f"thread_id={thread}")
                turn = pointer.get("turn_id") or record.get("turn_id")
                if turn:
                    locator.append(f"turn_id={turn}")
                if locator:
                    details += " " + " ".join(locator)
                if pointer.get("text_sha256"):
                    details += f" text_sha256={digest(pointer['text_sha256'])}"
                if artifact:
                    if not index_pointer:
                        index_pointer = str(artifact)
                rows.append("   - " + file_path + ": "
                            + "Source-reported candidate history (not independent "
                              "validation): " + details)
            for episode in items(history.get("episodes"))[:1]:
                if not isinstance(episode, dict):
                    continue
                assessment = episode.get("causality_assessment")
                assessment = assessment if isinstance(assessment, dict) else {}
                dims = [
                    f"{d.get('quality')}({d.get('polarity')})"
                    for d in items(episode.get("reaction_dimensions"))[:3]
                    if isinstance(d, dict)
                ]
                bits = [f"episode {episode.get('episode_id', 'unavailable')}"]
                if assessment.get("state"):
                    bits.append(str(assessment["state"]))
                attribution = episode.get("reaction_attribution")
                attribution = attribution if isinstance(attribution, dict) else {}
                if attribution.get("state") == "embedded_material_unattributed":
                    user_pointer = next((
                        pointer for pointer in items(episode.get("source_pointers"))
                        if isinstance(pointer, dict) and pointer.get("role") == "user"
                    ), {})
                    message_id = user_pointer.get("message_id") or "source message"
                    bits.append(
                        f"embedded report at {message_id} is cited but not classified as user feedback"
                    )
                if dims:
                    bits.append("wording: " + ", ".join(dims))
                bits.append("attempt→reaction link not established; implementation "
                            "causality not independently established")
                rows.append("   - " + file_path + ": " + "; ".join(bits))
                transition = episode.get("subject_transition")
                if transition:
                    rows.append(
                        f"     Episode subject continuity: {transition} "
                        "(retrieval signal only; not candidate attribution)."
                    )
                progress_types = [
                    str(item.get("type")) for item in
                    items(episode.get("progress_cues"))
                    if isinstance(item, dict) and item.get("type")
                ]
                if progress_types:
                    rows.append(
                        "     User-reported progress cue: "
                        + ",".join(progress_types)
                        + " (partial progress; not a verified fix or acceptance)."
                    )
            total = int(history.get("total_record_count") or 0)
            if total > 3:
                rows.append(
                    f"   - {file_path}: {total} records total; additional records "
                    "reachable via the conversation history index"
                )
            reported = sorted({
                str(r.get("source_reported_outcome"))
                for r in items(history.get("records"))
                if isinstance(r, dict) and r.get("source_reported_outcome")
            })
            if len(reported) > 1:
                rows.append(
                    f"   - {file_path}: Contradictory source-reported outcomes: "
                    f"{', '.join(reported)}; no precedence is inferred."
                )
            return rows, index_pointer, True

        def runtime_rows(evidence: Dict[str, Any], file_path: str) -> List[str]:
            runtime = evidence.get("runtime_evidence")
            runtime = runtime if isinstance(runtime, dict) else {}
            state = str(runtime.get("state") or "unknown")
            if state in ("unknown", "unavailable", "unattributed", "other_candidate"):
                return [f"   - {file_path}: {state} (not observed; absence is not "
                        "negative evidence)"]
            rows: List[str] = []
            for record in items(runtime.get("records"))[:2]:
                if not isinstance(record, dict):
                    continue
                bits = [f"state={record.get('state') or state}"]
                if record.get("observation_id"):
                    bits.append(f"observation={record['observation_id']}")
                if record.get("workspace_root"):
                    bits.append(f"workspace_root={record['workspace_root']}")
                if record.get("observed_at"):
                    bits.append(f"observed_at={record['observed_at']}")
                if record.get("valid_until"):
                    bits.append(f"valid_until={record['valid_until']}")
                if record.get("source_pointer"):
                    ptr = record["source_pointer"]
                    if isinstance(ptr, dict) and ptr.get("artifact"):
                        pointer_bits = [f"artifact={ptr['artifact']}"]
                        if ptr.get("artifact_sha256"):
                            pointer_bits.append(
                                f"artifact_sha256={ptr['artifact_sha256']}"
                            )
                        if ptr.get("observation_id"):
                            pointer_bits.append(f"observation_id={ptr['observation_id']}")
                        bits.append("; ".join(pointer_bits))
                rows.append(f"   - {file_path}: Candidate-bound runtime observation: "
                            + "; ".join(bits))
            return rows or [f"   - {file_path}: {state}"]

        def uncertainty_rows(target: Dict[str, Any], evidence: Dict[str, Any],
                             history_state: Optional[str]) -> List[str]:
            file_path = target.get("file") or target.get("probable_file") or "?"
            out: List[str] = []
            contradictions = evidence.get("contradictions")
            contradictions = (contradictions
                              if isinstance(contradictions, dict) else {})
            observed = items(contradictions.get("observed"))
            if observed:
                out.append("   - " + file_path
                           + ": Contradictory evidence (kept visible; no precedence "
                           "inferred unless stated):")
                for item in observed[:2]:
                    if not isinstance(item, dict):
                        continue
                    out.append(
                        f"     {item.get('kind', 'contradiction')}: "
                        f"{compact(item.get('values'))}; precedence="
                        f"{item.get('precedence', 'none_inferred')}; "
                        f"class={item.get('source_class', 'unknown')}"
                    )
                out.append(
                    "     Conflicting source-reported evidence; no precedence is "
                    "inferred and neither side is treated as verified."
                )
            else:
                out.append("   - " + file_path
                           + ": Contradictory evidence: none observed in bound "
                           "evidence (absence is not confirmation).")
            return out

        def coverage_row(file_path: str, evidence: Dict[str, Any]) -> Optional[str]:
            coverage = evidence.get("evidence_coverage")
            if not isinstance(coverage, dict):
                return None
            labels = (
                ("physical_identity", "physical_identity"),
                ("static_topology", "static_topology"),
                ("runtime_observation", "runtime_observation"),
                ("runtime_activation", "runtime_activation"),
                ("chat_history", "chat_history"),
                ("conversation_episodes", "conversation_episodes"),
            )
            states = []
            for key, label in labels:
                block = coverage.get(key)
                if isinstance(block, dict):
                    states.append(f"{label}={block.get('state', 'unknown')}")
            if not states:
                return None
            return ", ".join(states)

        targets = projection.get("runtime_targets")
        targets = targets if isinstance(targets, list) else []
        status = projection.get("pecs_lite_status")
        status = status if isinstance(status, dict) else {}
        validation = projection.get("pecs_context_validation")
        validation = validation if isinstance(validation, dict) else {}

        lines: List[str] = ["PECS LOCALITY PROJECTION", ""]
        lines.append(f"Query: {short_query()}")
        lines.append(
            "Scores are shown as reported, with no cutoff: lower support calls for "
            "corroboration, not automatic rejection; higher support still requires "
            "source verification."
        )

        concepts: List[str] = []
        for target in targets:
            if not isinstance(target, dict):
                continue
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            concepts.extend(matched_terms(evidence))
        lines.append(
            "Relevant functionality: "
            + (", ".join(list(dict.fromkeys(concepts))[:8]) if concepts else "not resolved")
        )
        lines.append("")

        if not targets:
            error = projection.get("error")
            lines.append(
                "No candidate locality was supplied in this projection"
                + (f": {error}" if error else ".")
            )
            lines.append("")
            lines.append(
                "PECS does not decide which locality is correct; independently "
                "inspect current source before editing."
            )
            return "\n".join(lines)

        lines.append("PRIMARY CANDIDATES")
        inspection: List[str] = []
        related: List[str] = []
        history: List[str] = []
        runtime: List[str] = []
        uncertainty: List[str] = []
        coverage_seen: List[str] = []
        provenance_seen: List[str] = []
        registry_seen: List[str] = []

        for index, target in enumerate(targets, 1):
            if not isinstance(target, dict):
                continue
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            file_path = (target.get("file") or target.get("probable_file")
                         or "not specified")
            role = target.get("authority_type") or "not specified"
            rng = target.get("line_range")
            rng = rng if isinstance(rng, dict) else {}
            start, end = rng.get("start"), rng.get("end")
            span = (f"{start}-{end}" if start is not None or end is not None
                    else "range unavailable")
            identity = target.get("node_id")
            runtime_block = evidence.get("runtime_evidence")
            runtime_state = (runtime_block.get("state")
                             if isinstance(runtime_block, dict) else None)
            history_block = evidence.get("historical_evidence")
            history_block = history_block if isinstance(history_block, dict) else {}
            history_state = history_block.get("state")

            lines.append("")
            lines.append(f"{index}. {file_path} → {object_label(target)}  ({role})")
            lines.append(f"   File: {file_path}")
            cls_name = str(target.get("probable_class") or "").strip()
            mth_name = str(target.get("probable_method") or "").strip()
            resolved_symbol = target.get("resolved_symbol")
            head_bits = []
            if cls_name or mth_name:
                head_bits.append("Code object: "
                                 + ".".join(p for p in (cls_name, mth_name) if p))
            if resolved_symbol:
                head_bits.append(
                    f"Resolved symbol reported: {compact(resolved_symbol)}"
                )
            if head_bits:
                lines.append("   " + "; ".join(head_bits))
            if start is not None or end is not None:
                head_bits = [f"Projected source range: {start}-{end} {file_path}"]
            else:
                head_bits = [f"Projected source range: unavailable in {file_path}"]
            if identity:
                head_bits.append(f"PECS identity: {identity}")
            lines.append("   " + "; ".join(head_bits))
            why_text, why_matches, score_text = why_relevant(target, evidence, status)
            lines.append(f"   why: {why_text}")
            for match_row in why_matches[:2]:
                related.append(f"   - {file_path}: matched {match_row}")
            contradictions_block = evidence.get("contradictions")
            contradictions_block = (contradictions_block
                                    if isinstance(contradictions_block, dict) else {})
            contradiction_count = len(items(contradictions_block.get("observed")))
            episode_count = len(items(history_block.get("episodes")))
            record_count = int(history_block.get("total_record_count") or 0)
            coverage = coverage_row(file_path, evidence)
            integrity_text = str(target.get("integrity") or "not reported")
            lines.append(
                f"   Evidence summary: integrity={integrity_text}"
                f"; runtime={runtime_state if runtime_state is not None else 'unknown'}"
                f"; history={history_state if history_state is not None else 'unknown'}"
                f" ({record_count} record(s)); episodes={episode_count}"
                f"; contradictions="
                + ("available" if contradiction_count else "none_observed")
            )
            # The summary already carries the runtime/history states; repeat the
            # explicit status sentence only when it adds information (an absent
            # state, or a state other than "unknown").
            needs_status = (
                runtime_state is None or history_state is None
                or runtime_state != "unknown" or history_state != "unknown"
            )
            if needs_status:
                lines.append(
                    f"   Source correspondence integrity: {integrity_text}"
                    " (integrity result, not an engineering decision)"
                    + (f"; {score_text}" if score_text else "")
                    + "; Runtime evidence status: "
                    + str(runtime_state if runtime_state is not None
                          else "not supplied")
                    + " (not application-runtime confirmation). Candidate-bound "
                    "historical evidence status: "
                    + str(history_state if history_state is not None
                          else "not supplied")
                    + "."
                )
            elif score_text:
                lines.append(
                    f"   Source correspondence integrity: {integrity_text}"
                    " (integrity result, not an engineering decision)"
                    f"; {score_text}"
                )
            provenance = evidence.get("source_provenance")
            if isinstance(provenance, dict):
                bits = []
                artifacts = [
                    a for a in items(provenance.get("artifacts"))
                    if isinstance(a, dict) and a.get("state") == "available"
                ]
                if artifacts:
                    bits.append("; ".join(
                        f"{a.get('artifact')} sha256={digest(a.get('artifact_sha256'))}"
                        for a in artifacts[:2]
                    ))
                if provenance.get("graph_hash"):
                    bits.append(f"graph={digest(provenance['graph_hash'])}")
                if bits:
                    provenance_seen.append("; ".join(bits))
            registry = evidence.get("registry_context")
            if isinstance(registry, dict):
                registry_seen.append(
                    "Registry context (non-ranking, exact-node membership): "
                    f"{registry.get('membership_state', 'unknown')}."
                )

            inspection.append(
                f"   - inspect {file_path} lines {span}"
                + (f" [{identity}]" if identity else "")
            )
            source_line = candidate_source_line(target, evidence)
            if source_line:
                inspection.append("   - " + source_line)
            related.extend(related_rows(evidence, file_path))
            hrows, index_pointer, bound = history_rows(evidence, file_path)
            history.extend(hrows)
            if index_pointer:
                inspection.append(f"   - history index: {index_pointer}")
            runtime.extend(runtime_rows(evidence, file_path))
            activation = evidence.get("runtime_activation_context")
            if isinstance(activation, dict):
                for record in items(activation.get("records"))[:1]:
                    if not isinstance(record, dict):
                        continue
                    details = [
                        f"{key}={record[key]}"
                        for key in ("event", "source", "target", "runtime_zone",
                                    "timestamp", "application_runtime_confirmation")
                        if record.get(key) is not None
                    ]
                    runtime.append("   - " + file_path + ": PECS activation record: "
                                   + "; ".join(details))
                    pointer = record.get("source_pointer")
                    if isinstance(pointer, dict):
                        pointer_details = [
                            f"{key}={pointer[key]}"
                            for key in ("artifact", "artifact_sha256", "line")
                            if pointer.get(key) is not None
                        ]
                        if pointer_details:
                            inspection.append("   - activation source pointer: "
                                              + "; ".join(pointer_details))
            uncertainty.extend(uncertainty_rows(target, evidence, history_state))
            row = coverage_row(file_path, evidence)
            if row:
                uncertainty.insert(
                    0,
                    "   - " + file_path + ": Evidence coverage by source (unknown "
                    "means no qualifying evidence, not negative evidence): " + row,
                )
                coverage_seen.append(row)

        lines.append("")
        lines.append("UNCERTAINTY")
        lines.extend(dict.fromkeys(uncertainty))
        if not uncertainty:
            lines.append("   - none reported")
        lines.append(
            "   - relevance is traversal priority, not correctness or mutation "
            "ownership"
        )

        lines.append("")
        lines.append("RELATED IMPLEMENTATION")
        lines.extend(dict.fromkeys(related)
                     or ["   - no material cross-object relationship reported"])

        lines.append("")
        lines.append("HISTORICAL EVIDENCE")
        unique_history = list(dict.fromkeys(history))
        if (len(targets) > 1 and len(unique_history) == len(targets)
                and len({h.split(": ", 1)[-1] for h in unique_history}) == 1):
            lines.append("   - none bound to any candidate above (absence is not "
                         "negative evidence)")
        else:
            lines.extend(unique_history
                         or ["   - no attributed history for these candidates"])
        if not any(h.split(": ", 1)[-1].startswith(("Source-reported", "episode"))
                   for h in unique_history):
            lines.append(
                "   - If this workspace has conversation history, it is not bound to "
                "these localities; inspect the cited history index."
            )

        lines.append("")
        lines.append("RUNTIME EVIDENCE")
        unique_runtime = list(dict.fromkeys(runtime))
        if (len(targets) > 1 and len(unique_runtime) == len(targets)
                and len({r.split(": ", 1)[-1] for r in unique_runtime}) == 1):
            lines.append("   - Runtime evidence status: unknown for every candidate "
                         "(not observed; absence is not negative evidence)")
        else:
            lines.extend(unique_runtime
                         or ["   - Runtime evidence status: unknown (not observed)"])

        lines.append("")
        lines.append("INSPECTION POINTERS")
        lines.extend(dict.fromkeys(inspection) or ["   - unavailable"])

        shared_registry = list(dict.fromkeys(registry_seen))
        if len(shared_registry) == 1 and len(targets) > 1:
            lines.append("   - " + shared_registry[0] + " (applies to all candidates)")
        elif shared_registry:
            lines.extend("   - " + entry for entry in shared_registry)

        shared_provenance = list(dict.fromkeys(provenance_seen))
        if shared_provenance:
            if len(shared_provenance) == 1 and len(targets) > 1:
                lines.append(
                    "   - Structural provenance (artifact hashes, not source hashes; "
                    "identical for all candidates above): " + shared_provenance[0]
                )
            else:
                for entry in shared_provenance:
                    lines.append(
                        "   - Structural provenance (artifact hashes, not source "
                        "hashes): " + entry
                    )

        # Workspace conversation-history coverage is separate from candidate-bound
        # evidence; report its source state so a consumer can tell "no history
        # ingested" from "history exists but is unbound to this locality".
        history_coverage = projection.get("conversation_history_evidence")
        if not isinstance(history_coverage, dict):
            history_coverage = projection.get("conversation_history_coverage")
        if isinstance(history_coverage, dict):
            counts = []
            if history_coverage.get("indexed_thread_count") is not None:
                counts.append(f"{history_coverage['indexed_thread_count']} indexed threads")
            if history_coverage.get("indexed_message_count") is not None:
                counts.append(f"{history_coverage['indexed_message_count']} indexed messages")
            suffix = f" ({', '.join(counts)})" if counts else ""
            lines.append(
                "   - Workspace conversation history is separate from candidate-bound "
                f"evidence; source state: "
                f"{history_coverage.get('source_state', 'not reported')}{suffix}. It "
                "does not confirm a current code location."
            )
        elif ("conversation_history_evidence" in projection
              or "conversation_history_coverage" in projection):
            lines.append(
                "   - Workspace conversation history was present but did not include "
                "readable coverage details; it is not candidate-bound confirmation."
            )
        else:
            lines.append(
                "   - No workspace conversation-history evidence was supplied."
            )

        validation_status = validation.get("status")
        if validation_status:
            lines.append("")
            lines.append(
                f"Projection integrity status: {validation_status} "
                "(does not accept or reject an engineering change)."
            )
        lines.append("")
        lines.append(
            "PECS does not decide which locality is correct; independently inspect "
            "current source before editing."
        )
        return "\n".join(lines)


    def harden_projection(
        self,
        raw_targets: List[Any],
        profile: ProjectionProfile = ProjectionProfile.SMALL,
        active_zone: str = "general_runtime",
        mutation_owner: str = "",
        wrapper_warning: bool = False,
        issue_query: str = "",
        runtime_zone_count: int = 1,
        engineering_continuity: Mapping[str, object] = EMPTY_MAPPING,
        authority_contract: Mapping[str, object] = EMPTY_MAPPING,
    ) -> Tuple[List[str], List[str], ProjectionMetrics]:
        """
        Harden a projection for small models.

        Returns:
            (primary_targets, secondary_neighbors, metrics)
        """

        limits = self.LIMITS[profile]

        scored_targets: List[ConfidenceScore] = []
        authority_contract_dict = authority_contract if isinstance(authority_contract, dict) else {}
        authority_targets = authority_contract_dict.get("authority_targets", [])
        continuity_signals = dict(engineering_continuity)
        if isinstance(authority_targets, list) and authority_targets:
            raw_target_order = self._build_raw_target_order(raw_targets)
            scored_targets = self._score_from_authority_contract(
                authority_targets=authority_targets,
                raw_target_order=raw_target_order,
            )
            scoring_input = raw_targets
        else:
            continuity_anchor_candidates = self._continuity_anchor_candidates(
                continuity_signals
            )
            scoring_input = list(raw_targets) + continuity_anchor_candidates
            scored_targets = self._score_candidates(
                scoring_input,
                issue_query=issue_query,
                continuity_signals=continuity_signals,
            )

        # Sort by confidence (descending)
        sorted_targets = sorted(
            scored_targets,
            key=lambda x: (-x.confidence, -x.evidence_strength, x.locality_proximity),
        )

        # Select primary targets (highest confidence, direct locality)
        primary = self._select_primary_targets(
            sorted_targets,
            limit=limits["primary_targets"],
        )

        accepted_scores_raw = continuity_signals.get("accepted_locality_scores", {})
        accepted_scores = accepted_scores_raw if isinstance(accepted_scores_raw, dict) else {}
        if accepted_scores:
            best_accepted_path, best_accepted_score = max(
                accepted_scores.items(), key=lambda item: float(item[1])
            )
            if float(best_accepted_score) >= 0.80:
                existing_primary_paths = {item.file_path for item in primary}
                if best_accepted_path not in existing_primary_paths:
                    accepted_candidate = next(
                        (
                            item
                            for item in sorted_targets
                            if item.file_path == best_accepted_path
                        ),
                        None,
                    )
                    # A continuity-accepted file is only promoted to a PRIMARY
                    # mutation target when it also carries CURRENT evidence
                    # (active object / touched file / runtime interaction /
                    # accepted continuity). Purely historical continuity must
                    # not be force-promoted as the current owner.
                    candidate_is_current = (
                        accepted_candidate is not None
                        and getattr(accepted_candidate, "evidence_type", "")
                        not in {"historical_continuity"}
                    )
                    if accepted_candidate is not None and candidate_is_current:
                        if len(primary) < limits["primary_targets"]:
                            primary.append(accepted_candidate)
                        elif primary:
                            primary[-1] = accepted_candidate
                        primary.sort(
                            key=lambda x: (-x.confidence, x.locality_proximity)
                        )

        progressive_disclosure_applied = False
        highest_confidence = primary[0].confidence if primary else 0.0
        runtime_interaction_present = any(
            getattr(item, "evidence_type", "") == "runtime_interaction"
            for item in scored_targets
        )

        # Progressive locality disclosure for weak-confidence small profile projections.
        # Only widen when runtime interaction evidence is not already available.
        if (
            profile == ProjectionProfile.SMALL
            and (len(primary) < 2 or highest_confidence < 0.78)
            and not runtime_interaction_present
        ):
            widened: List[ConfidenceScore] = []
            existing = {item.file_path for item in primary}
            for candidate in sorted_targets:
                if candidate.file_path in existing:
                    continue
                if candidate.confidence < 0.55:
                    continue
                if candidate.locality_proximity > 2:
                    continue
                widened.append(candidate)
                existing.add(candidate.file_path)
                if len(primary) + len(widened) >= limits["primary_targets"]:
                    break
            if widened:
                primary = primary + widened
                progressive_disclosure_applied = True

        # Select secondary neighbors (lower confidence, near locality)
        secondary = self._select_secondary_neighbors(
            sorted_targets,
            primary_paths=[t.file_path for t in primary],
            limit=limits["secondary_neighbors"],
        )

        # Estimate tokens
        token_estimate = self._estimate_tokens(primary, secondary)

        # Enforce hard token budget by trimming lowest-priority neighbors first.
        token_budget = int(limits["token_budget"])
        while token_estimate > token_budget and secondary:
            secondary = secondary[:-1]
            token_estimate = self._estimate_tokens(primary, secondary)

        # If still over budget, trim primary from tail but keep at least one.
        while token_estimate > token_budget and len(primary) > 1:
            primary = primary[:-1]
            token_estimate = self._estimate_tokens(primary, secondary)

        # Calculate metrics
        metrics = self._calculate_metrics(
            profile=profile.value,
            primary_targets=primary,
            secondary_neighbors=secondary,
            token_estimate=token_estimate,
            active_zone=active_zone,
            wrapper_warning=wrapper_warning,
            suppressed_count=max(0, len(scoring_input) - len(primary) - len(secondary)),
            runtime_zone_count=max(1, runtime_zone_count),
            progressive_disclosure_applied=progressive_disclosure_applied,
        )

        self._capture_confidence_summary(
            scored=sorted_targets,
            primary=primary,
            secondary=secondary,
        )

        primary_paths = [t.file_path for t in primary]
        secondary_paths = [t.file_path for t in secondary]

        return primary_paths, secondary_paths, metrics

    def normalize_issue_query(self, issue_query: str) -> List[str]:
        """Normalize issue text into correlation tokens."""
        normalized = str(issue_query or "").lower().strip()
        if not normalized:
            return []
        tokens = [t for t in re.split(r"[^a-z0-9_]+", normalized) if len(t) > 2]
        # Preserve order while removing duplicates.
        seen = set()
        result: List[str] = []
        for token in tokens:
            if token not in seen:
                seen.add(token)
                result.append(token)
        return result

    def _score_candidates(
        self,
        targets: List[Any],
        issue_query: str = "",
        continuity_signals: Mapping[str, object] = EMPTY_MAPPING,
    ) -> List[ConfidenceScore]:
        """Score all target candidates."""
        scored: List[ConfidenceScore] = []
        query_tokens = self.normalize_issue_query(issue_query)
        accepted_scores_raw = continuity_signals.get("accepted_locality_scores", {})
        rejected_scores_raw = continuity_signals.get("rejected_locality_scores", {})
        accepted_scores = accepted_scores_raw if isinstance(accepted_scores_raw, dict) else {}
        rejected_scores = rejected_scores_raw if isinstance(rejected_scores_raw, dict) else {}

        # Try to get scoring context from adapter if available
        # For now, assign default scores based on order (first = highest confidence)
        for i, target in enumerate(targets):
            if isinstance(target, dict):
                file_path = str(target.get("file", "") or "")
                evidence_type = str(
                    target.get("evidence", "bundle_entry") or "bundle_entry"
                )
                base_confidence = float(target.get("base_confidence", 0.55) or 0.55)
                is_active = bool(target.get("is_active", False))
            else:
                file_path = str(target)
                evidence_type = "bundle_entry" if i > 5 else "touched_file"
                base_confidence = 0.55 if evidence_type == "bundle_entry" else 0.85
                is_active = i < 8

            if not file_path:
                continue

            if evidence_type == "accepted_continuity":
                # Runtime-confirmed accepted continuity is direct evidence.
                proximity = 0
                evidence_strength = 5
            elif evidence_type == "historical_continuity":
                # Historical continuity is NOT direct current evidence: it is a
                # rankable historical signal only. It must not receive direct
                # proximity or maximum strength, so current implementation
                # evidence outranks it for mutation ownership.
                proximity = 1
                evidence_strength = 2
            else:
                proximity = min(i // 4, 3)  # Rough proximity estimate
                evidence_strength = 5 - (i // 3)  # Decay strength with distance

            score = ConfidenceScorer.score_target(
                file_path=file_path,
                evidence_type=evidence_type,
                evidence_strength=max(1, evidence_strength),
                locality_proximity=proximity,
            )

            # Blend with adapter-provided base confidence when available.
            score.confidence = (score.confidence * 0.6) + (base_confidence * 0.4)

            accepted_boost = float(accepted_scores.get(file_path, 0.0) or 0.0)
            if accepted_boost > 0.0:
                score.confidence = min(
                    1.0,
                    score.confidence + (accepted_boost * 0.35),
                )
                score.evidence_strength = min(5, score.evidence_strength + 1)

            rejected_penalty = float(rejected_scores.get(file_path, 0.0) or 0.0)
            if rejected_penalty > 0.0:
                score.confidence = max(0.0, score.confidence * (1.0 - rejected_penalty))

            # Downrank inactive locality.
            if not is_active:
                score.confidence *= 0.85

            # Up-rank issue-correlated paths.
            lowered_path = file_path.lower()
            token_hits = sum(1 for token in query_tokens if token in lowered_path)
            if token_hits:
                score.confidence = min(1.0, score.confidence + (0.05 * token_hits))

            scored.append(score)

        return scored

    def _continuity_anchor_candidates(
        self,
        continuity_signals: Mapping[str, object],
    ) -> List[Dict[str, Any]]:
        """Inject accepted engineering locality anchors as HISTORICAL evidence.

        Continuity chains describe what was historically relevant/accepted.
        They must not, by themselves, make a file a current mutation target:
        a historical file only becomes a current candidate when current
        topology/symbol/runtime evidence also supports it. Anchors are emitted
        with ``evidence_type="historical_continuity"`` and ``is_active=False``
        so they remain retrievable historical evidence while scoring below
        current implementation evidence.
        """
        candidates: List[Dict[str, Any]] = []
        accepted_scores_raw = continuity_signals.get("accepted_locality_scores", {})
        accepted_scores = accepted_scores_raw if isinstance(accepted_scores_raw, dict) else {}
        for file_path, confidence in accepted_scores.items():
            normalized = str(file_path or "").strip()
            if not normalized or normalized.startswith(".pecs/"):
                continue
            if float(confidence or 0.0) < 0.60:
                continue
            # Historical continuity score is capped so it can inform ranking
            # without dominating current implementation evidence.
            historical_confidence = max(0.40, min(0.60, float(confidence or 0.0)))
            candidates.append(
                {
                    "file": normalized,
                    "evidence": "historical_continuity",
                    "base_confidence": historical_confidence,
                    "is_active": False,
                }
            )
        return candidates[:8]

    def _build_raw_target_order(self, raw_targets: List[Any]) -> Dict[str, int]:
        """Preserve original raw target order for tie-breaking."""
        order: Dict[str, int] = {}
        for index, target in enumerate(raw_targets):
            if isinstance(target, dict):
                file_path = str(target.get("file", "") or "")
            else:
                file_path = str(target or "")
            normalized = file_path.strip()
            if normalized and normalized not in order:
                order[normalized] = index
        return order

    def _score_from_authority_contract(
        self,
        authority_targets: List[Any],
        raw_target_order: Dict[str, int],
    ) -> List[ConfidenceScore]:
        """Score candidates using the Authority Engine contract."""
        scored: List[ConfidenceScore] = []
        for index, item in enumerate(authority_targets):
            if not isinstance(item, dict):
                continue
            file_path = str(item.get("file", "") or "").strip()
            if not file_path:
                continue

            authority_score = float(item.get("authority_score", 0.0) or 0.0)
            breakdown = item.get("authority_breakdown", {}) if isinstance(item.get("authority_breakdown", {}), dict) else {}
            evidence_breakdown = item.get("evidence_breakdown", {}) if isinstance(item.get("evidence_breakdown", {}), dict) else {}
            provenance = evidence_breakdown.get("provenance", []) if isinstance(evidence_breakdown.get("provenance", []), list) else []

            evidence_strength = int(min(5, max(1, round(authority_score * 5))))
            locality_proximity = min(3, raw_target_order.get(file_path, index) // 4)
            confidence = max(0.0, min(1.0, authority_score))

            scored.append(
                ConfidenceScore(
                    file_path=file_path,
                    confidence=confidence,
                    evidence_type="authority_contract",
                    evidence_strength=evidence_strength,
                    locality_proximity=locality_proximity,
                )
            )
        return scored

    def _capture_confidence_summary(
        self,
        scored: List[ConfidenceScore],
        primary: List[ConfidenceScore],
        secondary: List[ConfidenceScore],
    ) -> None:
        """Capture probabilistic confidence summary for projection export."""
        self.last_confidence_by_path = {
            item.file_path: {
                "confidence": round(item.confidence, 3),
                "evidence_type": item.evidence_type,
                "evidence_strength": item.evidence_strength,
                "locality_proximity": item.locality_proximity,
            }
            for item in scored
        }

        primary_conf = [item.confidence for item in primary]
        secondary_conf = [item.confidence for item in secondary]
        all_conf = primary_conf + secondary_conf
        confidence_mean = (sum(all_conf) / len(all_conf)) if all_conf else 0.0

        self.last_confidence_uncertainty = {
            "projection_confidence_mean": round(confidence_mean, 3),
            "projection_uncertainty": round(max(0.0, 1.0 - confidence_mean), 3),
            "ambiguity_hint": (
                "locality_confidence_mixed"
                if 0.45 <= confidence_mean <= 0.75
                else (
                    "locality_confidence_high"
                    if confidence_mean > 0.75
                    else "locality_confidence_weak"
                )
            ),
            "runtime_confirmation_hint": "confirm active runtime ownership before wide mutation",
        }

    def _select_primary_targets(
        self,
        scored: List[ConfidenceScore],
        limit: int = 3,
    ) -> List[ConfidenceScore]:
        """Select primary targets (highest confidence, proximity 0-1)."""
        direct_locality = [
            s for s in scored if s.confidence >= 0.70 and s.locality_proximity <= 1
        ]

        # Sort by confidence
        direct_locality.sort(key=lambda x: (-x.confidence, x.locality_proximity))

        return direct_locality[:limit]

    def _select_secondary_neighbors(
        self,
        scored: List[ConfidenceScore],
        primary_paths: List[str],
        limit: int = 2,
    ) -> List[ConfidenceScore]:
        """Select secondary neighbors (nearby, not in primary)."""
        neighbors = [
            s
            for s in scored
            if s.file_path not in primary_paths
            and s.confidence >= 0.50
            and s.locality_proximity <= 2
        ]

        # Sort by proximity first, then confidence
        neighbors.sort(key=lambda x: (x.locality_proximity, -x.confidence))

        return neighbors[:limit]

    def _estimate_tokens(
        self,
        primary: List[ConfidenceScore],
        secondary: List[ConfidenceScore],
    ) -> int:
        """Estimate tokens needed for targets."""
        # Rough estimate: 100-200 tokens per target
        primary_tokens = len(primary) * 150
        secondary_tokens = len(secondary) * 100
        overhead = 200  # Schema, metadata

        return primary_tokens + secondary_tokens + overhead

    def _calculate_metrics(
        self,
        profile: str,
        primary_targets: List[ConfidenceScore],
        secondary_neighbors: List[ConfidenceScore],
        token_estimate: int,
        active_zone: str,
        wrapper_warning: bool,
        suppressed_count: int,
        runtime_zone_count: int,
        progressive_disclosure_applied: bool,
    ) -> ProjectionMetrics:
        """Calculate projection health metrics."""
        import datetime

        # Breadth score: 0.0 = very tight, 1.0 = very broad
        total_projected = len(primary_targets) + len(secondary_neighbors)
        breadth_score = min(1.0, total_projected / 10.0)

        # Entropy reduction: how much did we suppress?
        # Higher score = more entropy reduction
        total_candidates = total_projected + suppressed_count
        entropy_reduction = (
            suppressed_count / total_candidates if total_candidates > 0 else 0.0
        )

        # Wrapper expansion depth
        wrapper_depth = 1 if wrapper_warning else 0

        return ProjectionMetrics(
            profile=profile,
            projected_target_count=len(primary_targets),
            projected_secondary_count=len(secondary_neighbors),
            projected_token_estimate=token_estimate,
            runtime_zone_count=runtime_zone_count,
            locality_breadth_score=breadth_score,
            entropy_reduction_score=entropy_reduction,
            inactive_locality_suppressed=suppressed_count,
            wrapper_expansion_depth=wrapper_depth,
            wrapper_expansion_count=len(secondary_neighbors) if wrapper_warning else 0,
            has_confirmed_neighborhoods=len(primary_targets) > 0,
            progressive_locality_disclosure_applied=progressive_disclosure_applied,
            diagnostic_timestamp=datetime.datetime.utcnow().isoformat() + "Z",
        )

    def validate_small_model_safety(
        self,
        projection: Dict[str, Any],
    ) -> Tuple[bool, List[str]]:
        """Validate projection is safe for small models."""
        issues: List[str] = []

        # Check: runtime targets not too many
        targets = projection.get("runtime_targets", [])
        if len(targets) > 10:
            issues.append(f"Too many runtime targets: {len(targets)} (max 10)")

        # Check: no .pecs paths exposed
        for target in targets:
            if isinstance(target, dict):
                probable_file = str(target.get("probable_file", "") or "")
                if probable_file.startswith(".pecs/"):
                    issues.append(f"Exposed .pecs artifact: {probable_file}")
            elif isinstance(target, str) and ".pecs/" in target:
                issues.append(f"Exposed .pecs artifact: {target}")

        # Check: no raw topology
        if projection.get("raw_topology"):
            issues.append("Projection contains raw topology graph")

        # Check: no continuity dumps
        if projection.get("continuity_dump"):
            issues.append("Projection contains continuity dump")

        # Check: no .pecs mutation owner guidance
        mutation_owner = str(projection.get("possible_mutation_owner", "") or "")
        if mutation_owner.startswith(".pecs/"):
            issues.append("Mutation owner points to .pecs artifact")

        # Check: continuity anchors must never point to .pecs paths
        engineering_continuity = projection.get("active_engineering_continuity", {})
        for chain in engineering_continuity.get("chains", []) or []:
            accepted = str(chain.get("accepted_locality", "") or "")
            if accepted.startswith(".pecs/"):
                issues.append(
                    f"Accepted continuity points to .pecs artifact: {accepted}"
                )
            for rejected in chain.get("rejected_locality", []) or []:
                if str(rejected).startswith(".pecs/"):
                    issues.append(
                        f"Rejected continuity points to .pecs artifact: {rejected}"
                    )

        # Check: has disclaimer
        if not projection.get("disclaimer"):
            issues.append("Missing projection disclaimer")

        return len(issues) == 0, issues

    def record_query_diagnostics(
        self,
        methods_called: List[str],
        artifacts_read: List[str],
    ) -> None:
        """Record query flow diagnostics."""
        import datetime

        self.diagnostics.queried_pecs_pro = True
        self.diagnostics.adapter_methods_called = methods_called
        self.diagnostics.artifacts_accessed = artifacts_read
        self.diagnostics.timestamp = datetime.datetime.utcnow().isoformat() + "Z"

        # Verify authority separation
        assert (
            not self.diagnostics.workspace_scan_performed
        ), "PECS-LITE must NOT scan workspace"
        assert (
            not self.diagnostics.topology_reconstructed
        ), "PECS-LITE must NOT reconstruct topology"
        assert (
            not self.diagnostics.continuity_state_owned
        ), "PECS-LITE must NOT own continuity state"


class ProjectionExporter:
    """Exports hardened projections with diagnostics and metrics."""

    DISCLAIMER = (
        "PECS-LITE PROJECTION DISCLAIMER:\n"
        "This is a STATELESS LOCALITY PROJECTION generated by querying PECS-PRO.\n"
        "It contains ephemeral guidance optimized for constrained coding models.\n"
        "It does NOT represent complete continuity, comprehensive topology, or authoritative runtime state.\n"
        "PECS-PRO maintains the sole continuity authority.\n"
        "Do NOT edit this projection or use it as infrastructure sourcecode.\n"
        "Use projected runtime targets to locate editable workspace files only."
    )

    @staticmethod
    def _require_dict(label: str, value: object) -> Dict[str, object]:
        if not isinstance(value, dict):
            raise ValueError(f"{label} must be an object")
        normalized: Dict[str, object] = {}
        for key, raw in value.items():
            normalized[str(key)] = raw
        return normalized

    @classmethod
    def _parse_governance_transfer_envelope(
        cls,
        engineering_continuity: Mapping[str, object],
        capability_bundle: Mapping[str, object],
        behavioral_signals: Mapping[str, object],
        runtime_context: Mapping[str, object],
    ) -> GovernanceTransferEnvelope:
        # Type-check capability_bundle before unpacking
        if not isinstance(capability_bundle, dict):
            raise ValueError("capability_bundle must be an object")
        
        capability_bundle_dict = cls._require_dict("capability_bundle", capability_bundle)
        profile_raw = capability_bundle_dict.get("projection_profile")
        detection_raw = capability_bundle_dict.get("model_detection")
        if profile_raw is None or detection_raw is None:
            raise ValueError(
                "capability_bundle requires projection_profile and model_detection"
            )

        projection_profile = cls._require_dict("capability_bundle.projection_profile", profile_raw)
        model_detection = cls._require_dict("capability_bundle.model_detection", detection_raw)

        return {
            "engineering_continuity": cls._require_dict(
                "engineering_continuity", dict(engineering_continuity)
            ),
            "capability_bundle": {
                "projection_profile": projection_profile,
                "model_detection": model_detection,
            },
            "behavioral_signals": cls._require_dict(
                "behavioral_signals", dict(behavioral_signals)
            ),
            "runtime_context": cls._require_dict("runtime_context", dict(runtime_context)),
        }

    @classmethod
    def export_projection(
        cls,
        hardener: ProjectionHardener,
        primary_targets: List[str],
        secondary_neighbors: List[str],
        metrics: ProjectionMetrics,
        active_zone: str,
        mutation_owner: str,
        wrapper_warning: bool,
        profile: str = "small",
        adapter: Any = None,
        engineering_continuity: Mapping[str, object] = EMPTY_MAPPING,
        issue_query: str = "",
        capability_bundle: Mapping[str, object] = EMPTY_MAPPING,
        behavioral_signals: Mapping[str, object] = EMPTY_MAPPING,
        runtime_context: Mapping[str, object] = EMPTY_MAPPING,
        authority_contract: Mapping[str, object] = EMPTY_MAPPING,
        consumer_decision: Mapping[str, object] = EMPTY_MAPPING,
        query_source: str = "unknown",
        model_name: str = "",
        model_source: str = "",
    ) -> Dict[str, Any]:
        """Export projection with profile-specific enrichment."""

        envelope = cls._parse_governance_transfer_envelope(
            engineering_continuity=engineering_continuity,
            capability_bundle=capability_bundle,
            behavioral_signals=behavioral_signals,
            runtime_context=runtime_context,
        )
        engineering_continuity_dict = envelope["engineering_continuity"]
        capability_bundle_dict = envelope["capability_bundle"]
        behavioral_signals_dict = envelope["behavioral_signals"]
        runtime_context_dict = envelope["runtime_context"]
        profile_view = capability_bundle_dict["projection_profile"]
        model_detection = capability_bundle_dict["model_detection"]
        evidence_fusion = (
            adapter.evidence_fusion_lookup(max_files=128)
            if adapter is not None and hasattr(adapter, "evidence_fusion_lookup")
            else {"schema": "pecs.evidence_fusion.v1", "deterministic": True, "weights": {}, "ranked_files": []}
        )

        runtime_targets = cls._build_structured_runtime_targets(
            adapter=adapter,
            hardener=hardener,
            primary_targets=primary_targets,
            secondary_neighbors=secondary_neighbors,
            issue_query=issue_query,
            profile_view=profile_view,
            engineering_continuity=engineering_continuity_dict,
            behavioral_signals=behavioral_signals_dict,
            evidence_fusion=evidence_fusion,
        )

        authority_confidence = 0.0
        if runtime_targets:
            authority_confidence = sum(
                float(target.get("confidence", 0.0) or 0.0) for target in runtime_targets
            ) / len(runtime_targets)

        pecs_lite_status = {
            "runtime_observability_used": False,
            "engineering_continuity_used": False,
            "workspace_scan_performed": False,
            "symbol_resolution_used": False,
            "behavioral_analysis_used": bool(behavioral_signals_dict),
            "capability_detection_used": bool(model_detection),
            "authority_confidence": round(max(0.0, min(1.0, authority_confidence)), 3),
        }
        if adapter is not None and hasattr(adapter, "projection_status"):
            any_symbol = any(bool(t.get("probable_method") or t.get("probable_class")) for t in runtime_targets)
            pecs_lite_status = adapter.projection_status(
                symbol_resolution_used=any_symbol,
                behavioral_analysis_used=bool(behavioral_signals_dict),
                capability_detection_used=bool(model_detection),
                authority_confidence=authority_confidence,
            )

        authority_contract_dict = authority_contract if isinstance(authority_contract, dict) else {}
        projection = {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "disclaimer": cls.DISCLAIMER,
            "profile": metrics.profile,
            "projection_profile": profile_view,
            "model_detection": model_detection,
            "runtime_targets": runtime_targets,
            "secondary_neighbors": secondary_neighbors,
            "likely_execution_cluster": active_zone,
            "possible_mutation_owner": mutation_owner,
            "wrapper_warning": wrapper_warning,
            "deterministic": True,
            "runtime_mode": "read_only",
            "artifact_writes": 0,
            "metrics": asdict(metrics),
            "diagnostics": asdict(hardener.diagnostics),
            "continuity_supporting_artifacts": [
                ".pecs/active_context.json",
                ".pecs/locality_index.json",
                ".pecs/compact_bundle.json",
                ".pecs/continuity/engineering_continuity_state.json",
            ],
            "forbidden_mutation_prefixes": [".pecs/"],
            "confidence_projection": cls._build_confidence_projection(
                hardener, primary_targets, secondary_neighbors
            ),
            "pecs_lite_status": pecs_lite_status,
            "runtime_context": runtime_context_dict,
            "evidence_fusion": evidence_fusion,
            "authority_breakdown": authority_contract_dict.get("authority_targets", []),
            "authority_inputs": authority_contract_dict.get("authority_inputs", {}),
            "consulted_artifacts": authority_contract_dict.get("consulted_artifacts", []),
            "influential_artifacts": authority_contract_dict.get("influential_artifacts", []),
        }

        continuity_summary = {
            "reconstructed_lineage_density": _safe_float(
                engineering_continuity_dict.get("reconstructed_lineage_density", 0.0)
            ),
            "continuity_reconstruction_confidence": _safe_float(
                engineering_continuity_dict.get("continuity_reconstruction_confidence", 0.0)
            ),
            "historical_engineering_gravity": _safe_float(
                engineering_continuity_dict.get("historical_engineering_gravity", 0.0)
            ),
            "continuity_condensation_score": _safe_float(
                engineering_continuity_dict.get("continuity_condensation_score", 0.0)
            ),
            "lineage_fragmentation_score": _safe_float(
                engineering_continuity_dict.get("lineage_fragmentation_score", 0.0)
            ),
            "protected_authority_reinforcement": engineering_continuity_dict.get(
                "protected_authority_reinforcement", {}
            ),
            "canonical_authority_clusters": engineering_continuity_dict.get(
                "canonical_authority_clusters", []
            ) or [],
        }
        projection["engineering_continuity_summary"] = continuity_summary

        if behavioral_signals_dict:
            projection["behavioral_signals"] = behavioral_signals_dict

        continuity_view = cls._build_active_engineering_continuity(
            profile=profile,
            continuity_signals=engineering_continuity_dict,
        )
        if continuity_view:
            projection["active_engineering_continuity"] = continuity_view

        # Add profile-specific enrichment
        if profile in ["medium", "large", "medium_local", "large_local", "frontier_online", "reasoning_frontier", "agentic_frontier"] and adapter:
            projection["execution_enrichment"] = cls._build_execution_enrichment(
                adapter,
                primary_targets,
                secondary_neighbors,
                profile,
            )

        projection["pecs_runtime_report"] = cls._build_pecs_runtime_report(
            adapter=adapter,
            projection=projection,
            metrics=metrics,
            active_zone=active_zone,
            issue_query=issue_query,
            profile_view=profile_view,
            behavioral_signals=behavioral_signals_dict,
            evidence_fusion=evidence_fusion,
        )

        (
            projection["emitted_advisory_cognition"],
            projection["discarded_cognition_summary"],
            projection["shaping_losses"],
            projection["final_emission_observability"],
        ) = cls._build_final_cognition_envelope(
            projection=projection,
            metrics=metrics,
            active_zone=active_zone,
            query_source=query_source,
            model_name=model_name,
            model_source=model_source,
            issue_query=issue_query,
            runtime_context=runtime_context_dict,
            adapter=adapter,
        )

        return projection

    @classmethod
    def _build_structured_runtime_targets(
        cls,
        adapter: Any,
        hardener: ProjectionHardener,
        primary_targets: List[str],
        secondary_neighbors: List[str],
        issue_query: str,
        profile_view: Dict[str, Any],
        engineering_continuity: Dict[str, Any],
        behavioral_signals: Dict[str, Any],
        evidence_fusion: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        if adapter is None:
            return []

        related_cap = int(profile_view.get("max_related_files", 3) or 3)
        max_symbol_expansions = int(profile_view.get("max_symbol_expansions", 5) or 5)
        max_new_files = int(profile_view.get("max_new_files_before_validation", 2) or 2)
        evidence_by_file = {
            str(item.get("file", "") or ""): item
            for item in (evidence_fusion.get("ranked_files", []) or [])
            if isinstance(item, dict)
        }

        canonical_cluster_map = {
            str(item.get("cluster", "") or ""): min(
                1.0,
                float(item.get("share", 0.0) or 0.0),
            )
            for item in (engineering_continuity.get("canonical_authority_clusters", []) or [])
            if isinstance(item, dict) and str(item.get("cluster", "") or "").strip()
        }
        historical_gravity = min(
            1.0,
            float(engineering_continuity.get("historical_engineering_gravity", 0.0) or 0.0),
        )
        reconstructed_density = min(
            1.0,
            float(engineering_continuity.get("reconstructed_lineage_density", 0.0) or 0.0),
        )
        continuity_condensation_score = min(
            1.0,
            float(engineering_continuity.get("continuity_condensation_score", 0.0) or 0.0),
        )

        chains = engineering_continuity.get("active_engineering_chains", []) or []
        expected_outcome = (
            str(chains[0].get("issue", "")) if chains else str(issue_query or "")
        )

        targets: List[Dict[str, Any]] = []
        for idx, file_path in enumerate(primary_targets):
            confidence_entry = hardener.last_confidence_by_path.get(file_path, {})
            confidence = float(confidence_entry.get("confidence", 0.0) or 0.0)
            evidence_type = str(confidence_entry.get("evidence_type", "") or "")
            # Evidence class: distinguish historical continuity from current
            # implementation evidence. Historical files remain retrievable but
            # are never presented as current implementation / mutation owners.
            evidence_class = (
                "historical"
                if evidence_type == "historical_continuity"
                else "current"
            )
            symbol_info = adapter.resolve_symbol_authority(file_path=file_path, issue_query=issue_query)
            related = adapter.related_files_for(file_path=file_path, max_related=related_cap)
            chain = adapter.entrypoint_chain_for(file_path=file_path, max_depth=5)
            authority_type = adapter.classify_authority_type(file_path)
            if idx > 0 and authority_type == "primary":
                authority_type = "secondary"

            likely_failure_mode = "wrapper_indirection" if authority_type == "wrapper" else "mutation_misdirection"
            if authority_type in {"legacy", "deprecated"}:
                likely_failure_mode = "stale_adapter"

            evidence_entry = evidence_by_file.get(file_path, {})
            fused_score = float(evidence_entry.get("fused_score", confidence) or confidence)
            tier_scores = evidence_entry.get("tier_scores", {}) if isinstance(evidence_entry.get("tier_scores", {}), dict) else {}
            fusion_sources = evidence_entry.get("provenance", []) if isinstance(evidence_entry.get("provenance", []), list) else []

            cluster_share = canonical_cluster_map.get(file_path, 0.0)
            continuity_emergence_bonus = 0.0
            if cluster_share > 0.0:
                continuity_emergence_bonus = round(
                    min(
                        0.08,
                        cluster_share * (0.06 + 0.50 * historical_gravity)
                        + 0.04 * reconstructed_density,
                    ),
                    3,
                )
                if continuity_emergence_bonus > 0.0:
                    fusion_sources = sorted(set(fusion_sources + ["canonical_authority_cluster"]))

            adjusted_confidence = min(1.0, fused_score + continuity_emergence_bonus)
            continuity_emergence_contribution = round(
                min(1.0, continuity_emergence_bonus + 0.15 * historical_gravity),
                3,
            )

            search_expansion_allowed = bool(
                adjusted_confidence >= 0.45
                and float(tier_scores.get("tier_1_runtime", 0.0) or 0.0) >= 0.25
                and float(tier_scores.get("tier_2_continuity", 0.0) or 0.0) >= 0.20
            )
            expansion_level = "restricted"
            if search_expansion_allowed and fused_score >= 0.70:
                expansion_level = "bounded"

            supporting_symbols = list(symbol_info.get("supporting_symbols", []))[:max_symbol_expansions]
            target = {
                "task_hint": str(issue_query or "inferred_issue").strip() or "inferred_issue",
                "expected_outcome": expected_outcome or "runtime ownership confirmation",
                "probable_file": file_path,
                "probable_class": symbol_info.get("probable_class", ""),
                "probable_method": symbol_info.get("probable_method", ""),
                "confidence": round(max(0.0, min(1.0, adjusted_confidence)), 3),
                "authority_type": authority_type,
                "evidence_class": evidence_class,
                "evidence_tiers": {
                    "tier_0_static": round(float(tier_scores.get("tier_0_static", 0.0) or 0.0), 3),
                    "tier_1_runtime": round(float(tier_scores.get("tier_1_runtime", 0.0) or 0.0), 3),
                    "tier_2_continuity": round(float(tier_scores.get("tier_2_continuity", 0.0) or 0.0), 3),
                    "tier_3_validation": round(float(tier_scores.get("tier_3_validation", 0.0) or 0.0), 3),
                },
                "evidence_sources": sorted(fusion_sources),
                "continuity_authority_share": round(cluster_share, 3),
                "historical_authority_emergence_weight": round(
                    min(1.0, historical_gravity * 0.3 + continuity_emergence_contribution * 0.4),
                    3,
                ),
                "continuity_emergence_contribution": continuity_emergence_contribution,
                "continuity_condensation_score": continuity_condensation_score,
                "supporting_symbols": supporting_symbols,
                "related_files": related,
                "entrypoint_chain": chain,
                "expected_edit_scope": "method",
                "safe_to_edit": (
                    authority_type in {"primary", "secondary"}
                    and evidence_class == "current"
                ),
                "do_not_edit": [".pecs/", "generated/", "legacy_runtime_adapter.py"],
                "predicted_failure_mode": likely_failure_mode,
                "search_expansion_allowed": search_expansion_allowed,
                "search_budget": {
                    "max_new_files_before_validation": max_new_files,
                    "max_symbol_expansions": max_symbol_expansions,
                    "require_runtime_confirmation_before_breadth_expansion": True,
                    "expansion_level": expansion_level,
                },
                "last_verified": "unverified",
            }
            targets.append(target)

        for file_path in secondary_neighbors[: max(0, max_new_files - 1)]:
            if any(item.get("probable_file") == file_path for item in targets):
                continue
            symbol_info = adapter.resolve_symbol_authority(file_path=file_path, issue_query=issue_query)
            secondary_entry = hardener.last_confidence_by_path.get(file_path, {})
            secondary_confidence = round(float(secondary_entry.get("confidence", 0.45) or 0.45), 3)
            secondary_evidence_type = str(secondary_entry.get("evidence_type", "") or "")
            secondary_evidence_class = (
                "historical"
                if secondary_evidence_type == "historical_continuity"
                else "current"
            )
            cluster_share = canonical_cluster_map.get(file_path, 0.0)
            continuity_emergence_bonus = 0.0
            if cluster_share > 0.0:
                continuity_emergence_bonus = round(
                    min(
                        0.06,
                        cluster_share * (0.05 + 0.45 * historical_gravity)
                        + 0.03 * reconstructed_density,
                    ),
                    3,
                )
            adjusted_secondary_confidence = round(
                min(1.0, secondary_confidence + continuity_emergence_bonus),
                3,
            )
            target_confidence = adjusted_secondary_confidence
            sources = sorted((evidence_by_file.get(file_path, {}).get("provenance", []) or []))
            if cluster_share > 0.0:
                sources = sorted(set(sources + ["canonical_authority_cluster"]))
            targets.append(
                {
                    "task_hint": str(issue_query or "inferred_issue").strip() or "inferred_issue",
                    "expected_outcome": expected_outcome or "runtime ownership confirmation",
                    "probable_file": file_path,
                    "probable_class": symbol_info.get("probable_class", ""),
                    "probable_method": symbol_info.get("probable_method", ""),
                    "confidence": target_confidence,
                    "authority_type": "secondary",
                    "evidence_class": secondary_evidence_class,
                    "evidence_tiers": {
                        "tier_0_static": round(float((evidence_by_file.get(file_path, {}).get("tier_scores", {}) or {}).get("tier_0_static", 0.0) or 0.0), 3),
                        "tier_1_runtime": round(float((evidence_by_file.get(file_path, {}).get("tier_scores", {}) or {}).get("tier_1_runtime", 0.0) or 0.0), 3),
                        "tier_2_continuity": round(float((evidence_by_file.get(file_path, {}).get("tier_scores", {}) or {}).get("tier_2_continuity", 0.0) or 0.0), 3),
                        "tier_3_validation": round(float((evidence_by_file.get(file_path, {}).get("tier_scores", {}) or {}).get("tier_3_validation", 0.0) or 0.0), 3),
                    },
                    "evidence_sources": sources,
                    "supporting_symbols": list(symbol_info.get("supporting_symbols", []))[: max_symbol_expansions],
                    "related_files": adapter.related_files_for(file_path=file_path, max_related=max(1, related_cap - 1)),
                    "entrypoint_chain": adapter.entrypoint_chain_for(file_path=file_path, max_depth=4),
                    "expected_edit_scope": "method",
                    "safe_to_edit": secondary_evidence_class == "current",
                    "do_not_edit": [".pecs/", "generated/", "legacy_runtime_adapter.py"],
                    "predicted_failure_mode": "topology_drift",
                    "search_expansion_allowed": False,
                    "search_budget": {
                        "max_new_files_before_validation": max_new_files,
                        "max_symbol_expansions": max_symbol_expansions,
                        "require_runtime_confirmation_before_breadth_expansion": True,
                        "expansion_level": "restricted",
                    },
                    "last_verified": "unverified",
                }
            )

        return targets

    @classmethod
    def _build_execution_enrichment(
        cls,
        adapter: Any,
        primary_targets: List[str],
        secondary_neighbors: List[str],
        profile: str,
    ) -> Dict[str, Any]:
        """Build execution-locality enrichment for medium/large profiles."""

        enrichment = {}

        if profile in {"medium", "medium_local", "frontier_online"}:
            enrichment["execution_neighborhood"] = {
                "primary_execution_focus": primary_targets[:3],
                "nearby_execution_adjacency": secondary_neighbors[:2],
                "mutation_locality_hint": adapter.ownership_locality_lookup(),
                "wrapper_expansion_indicated": adapter.wrapper_warning_lookup(),
            }

        elif profile in {"large", "large_local", "reasoning_frontier", "agentic_frontier"}:
            enrichment["execution_continuity"] = {
                "primary_execution_targets": primary_targets,
                "secondary_execution_adjacency": secondary_neighbors,
                "execution_neighborhood_metadata": {
                    "mutation_locality": adapter.ownership_locality_lookup(),
                    "wrapper_expansion": adapter.wrapper_warning_lookup(),
                    "execution_depth": adapter.execution_depth_lookup(),
                },
                "runtime_zone_context": adapter.runtime_zone_lookup(),
                "locality_confidence_hint": "execution_locality_focused, NOT raw_continuity",
            }

            # Include bounded continuity relationships for large models
            active_continuity = adapter.active_continuity_lookup()
            enrichment["continuity_context"] = {
                "active_runtime_zones": active_continuity.get(
                    "active_runtime_zones", []
                ),
                "locality_cluster_count": active_continuity.get(
                    "locality_cluster_count", 0
                ),
                "runtime_confirmation_density": active_continuity.get(
                    "runtime_confirmation_density", 0.0
                ),
                "note": "relationships are execution_locality_focused, not exhaustive",
            }

        return enrichment

    @classmethod
    def _build_confidence_projection(
        cls,
        hardener: ProjectionHardener,
        primary_targets: List[str],
        secondary_neighbors: List[str],
    ) -> Dict[str, Any]:
        """Build confidence/uncertainty summary to avoid false certainty."""
        confidence = hardener.last_confidence_by_path
        return {
            "primary": [
                {
                    "file": path,
                    **confidence.get(
                        path, {"confidence": 0.0, "evidence_type": "unknown"}
                    ),
                }
                for path in primary_targets
            ],
            "secondary": [
                {
                    "file": path,
                    **confidence.get(
                        path, {"confidence": 0.0, "evidence_type": "unknown"}
                    ),
                }
                for path in secondary_neighbors
            ],
            "uncertainty": hardener.last_confidence_uncertainty,
        }

    @classmethod
    def _build_pecs_runtime_report(
        cls,
        adapter: Any,
        projection: Dict[str, Any],
        metrics: ProjectionMetrics,
        active_zone: str,
        issue_query: str,
        profile_view: Dict[str, Any],
        behavioral_signals: Dict[str, Any],
        evidence_fusion: Dict[str, Any],
    ) -> Dict[str, Any]:
        # Return minimal report if adapter is None
        if adapter is None:
            default_artifacts = [
                ".pecs/active_context.json",
                ".pecs/compact_bundle.json",
                ".pecs/locality_index.json",
                ".pecs/topology_compact.json",
                ".pecs/continuity/locality_state.json",
                ".pecs/continuity/active_topology.json",
                ".pecs/continuity/engineering_continuity_state.json",
            ]
            return {
                "PECS STATUS": {
                    "workspace": "unknown",
                    "runtime_zones": [],
                    "missing_manifests": default_artifacts,
                }
            }
        
        artifact_candidates = [
            ".pecs/active_context.json",
            ".pecs/compact_bundle.json",
            ".pecs/locality_index.json",
            ".pecs/topology_compact.json",
            ".pecs/continuity/locality_state.json",
            ".pecs/continuity/active_topology.json",
            ".pecs/continuity/engineering_continuity_state.json",
        ]
        missing_manifests = [
            path for path in artifact_candidates
            if not os.path.exists(os.path.join(str(adapter.workspace_root), path))
        ]

        active_runtime_zones = adapter.runtime_zone_lookup()
        selected_files = [
            item.get("probable_file") for item in projection.get("runtime_targets", [])
        ]
        search_expansion_level = profile_view.get("exploration_constraints", "strict")
        context_budget = profile_view.get("reasoning_budget", "low")
        context_expansion_level = "minimal"
        if context_budget in {"medium", "high", "very_high"}:
            context_expansion_level = "bounded"
        if context_budget in {"very_high"}:
            context_expansion_level = "expanded"

        unresolved_localities = []
        for chain in (projection.get("active_engineering_continuity", {}).get("chains", []) or []):
            if chain.get("unresolved_locality"):
                unresolved_localities.extend(chain.get("unresolved_locality", []))

        fusion_ranked = evidence_fusion.get("ranked_files", []) if isinstance(evidence_fusion, dict) else []
        fusion_weights = evidence_fusion.get("weights", {}) if isinstance(evidence_fusion, dict) else {}
        fusion_preview = [
            {
                "file": str(item.get("file", "") or ""),
                "fused_score": float(item.get("fused_score", 0.0) or 0.0),
                "tier_scores": item.get("tier_scores", {}),
            }
            for item in fusion_ranked[:8]
            if isinstance(item, dict)
        ]

        return {
            "PECS STATUS": {
                "workspace": str(adapter.workspace_root),
                "mode": "PECS-LITE",
                "runtime_interface": "stateless_query",
                "deterministic": True,
                "validation_state": "read_only",
                "runtime_mode": "read_only",
                "artifact_writes": 0,
            },
            "PECS ARTIFACTS": {
                "continuity_artifacts_used": [
                    ".pecs/continuity/active_topology.json",
                    ".pecs/continuity/engineering_continuity_state.json",
                    ".pecs/continuity/locality_state.json",
                ],
                "locality_artifacts_used": [
                    ".pecs/locality_index.json",
                    ".pecs/compact_bundle.json",
                    ".pecs/active_context.json",
                    ".pecs/topology_compact.json",
                ],
                "runtime_modules_consulted": [
                    "integrations.pecs_pro_query_adapter.PECSProQueryAdapter",
                    "integrations.pecs_lite_projection_hardener.ProjectionHardener",
                    "integrations.pecs_lite_projection_hardener.ProjectionExporter",
                ],
            },
            "EVIDENCE FUSION": {
                "schema": str(evidence_fusion.get("schema", "pecs.evidence_fusion.v1")),
                "deterministic": bool(evidence_fusion.get("deterministic", True)),
                "weights": fusion_weights,
                "scoring_formula": "fused_score = sum(weight[tier] * tier_score[tier])",
                "top_ranked_files": fusion_preview,
            },
            "LOCALITY RESOLUTION": {
                "authoritative_ownership_files": [
                    ".pecs/locality_index.json",
                    ".pecs/continuity/engineering_continuity_state.json",
                ],
                "subsystem_roots": active_runtime_zones,
                "authority_source": "PECS-PRO artifacts",
                "inferred": False,
            },
            "SEARCH PLAN": {
                "search_expansion_level": search_expansion_level,
                "recursive_scan": False,
                "escalation_state": "none",
                "selected traversal roots": adapter.runtime_confirmed_neighborhood_lookup(max_neighbors=4),
            },
            "EXECUTION SCOPE": {
                "selected_files": selected_files,
                "estimated_token_usage": metrics.projected_token_estimate,
                "subsystem_target": active_zone,
                "context_expansion_level": context_expansion_level,
            },
            "UNRESOLVED": {
                "unresolved_ownership": sorted(set(unresolved_localities)),
                "fallback_manual_search_usage": False,
                "missing_manifests": sorted(missing_manifests),
                "unresolved_runtime_authority": bool(projection.get("active_engineering_continuity", {}).get("chains", [])) and not projection.get("continuity_supporting_artifacts"),
            },
        }

    @classmethod
    def _build_final_cognition_envelope(
        cls,
        projection: Dict[str, Any],
        metrics: ProjectionMetrics,
        active_zone: str,
        query_source: str,
        model_name: str,
        model_source: str,
        issue_query: str,
        runtime_context: Dict[str, Any],
        adapter: Any,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        profile_name = str(
            projection.get("profile")
            or projection.get("projection_profile", {}).get("profile")
            or metrics.profile
            or "small_local"
        )
        profile_view = projection.get("projection_profile", {}) if isinstance(projection.get("projection_profile", {}), dict) else {}
        model_detection = projection.get("model_detection", {}) if isinstance(projection.get("model_detection", {}), dict) else {}
        is_small = profile_name == "small_local"
        is_medium = profile_name == "medium_local"
        is_frontier = profile_name in {
            "frontier_online",
            "reasoning_frontier",
            "agentic_frontier",
            "large_local",
        }
        derived_profile_class = "frontier" if is_frontier else "local"
        derived_reasoning_capability_class = (
            "small" if is_small else "medium" if is_medium else "frontier" if is_frontier else "medium"
        )

        runtime_targets = projection.get("runtime_targets", []) if isinstance(projection.get("runtime_targets", []), list) else []
        secondary_neighbors = projection.get("secondary_neighbors", []) if isinstance(projection.get("secondary_neighbors", []), list) else []
        continuity = projection.get("active_engineering_continuity", {}) if isinstance(projection.get("active_engineering_continuity", {}), dict) else {}
        continuity_summary = projection.get("engineering_continuity_summary", {}) if isinstance(projection.get("engineering_continuity_summary", {}), dict) else {}
        confidence_projection = projection.get("confidence_projection", {}) if isinstance(projection.get("confidence_projection", {}), dict) else {}
        pecs_telemetry = projection.get("pecs_lite_telemetry", {}) if isinstance(projection.get("pecs_lite_telemetry", {}), dict) else {}

        chains = continuity.get("chains", []) if isinstance(continuity.get("chains", []), list) else []
        identity_from_runtime = runtime_context.get("model_identity_input", {}) if isinstance(runtime_context.get("model_identity_input", {}), dict) else {}
        unknown_model_identity = bool(runtime_context.get("unknown_model_identity", False))
        identity_missing_fields = runtime_context.get("identity_missing_fields", []) if isinstance(runtime_context.get("identity_missing_fields", []), list) else []
        profile_class = str(identity_from_runtime.get("profile_class", "") or "").strip().lower() or derived_profile_class
        local_vs_frontier = str(identity_from_runtime.get("local_vs_frontier", "") or "").strip().lower() or profile_class
        reasoning_capability_class = str(identity_from_runtime.get("reasoning_capability_class", "") or "").strip().lower() or derived_reasoning_capability_class
        strongest_chain = chains[0] if chains else {}

        continuity_survivability = float(continuity.get("continuity_survivability_confidence", 0.0) or 0.0)
        locality_authority = float(continuity.get("locality_authority_confidence", 0.0) or 0.0)
        topology_mismatch = float(continuity.get("topology_mismatch_suspicion", 0.0) or 0.0)
        duplicate_shadow = float(continuity.get("duplicate_shadow_suspicion", 0.0) or 0.0)
        dead_execution = float(continuity.get("dead_execution_path_suspicion", 0.0) or 0.0)
        runtime_confirmed_locality = bool(continuity.get("runtime_confirmed_locality", False))

        wrapper_score = max(
            1.0 if bool(projection.get("wrapper_warning")) else 0.0,
            duplicate_shadow,
            topology_mismatch,
            dead_execution,
            max(
                [
                    1.0 if isinstance(target, dict) and str(target.get("predicted_failure_mode", "")) == "wrapper_indirection" else 0.0
                    for target in runtime_targets
                ]
                or [0.0]
            ),
        )
        divergence_floor = max(0.0, 1.0 - continuity_survivability)
        if not runtime_targets and chains:
            divergence_floor = max(0.0, divergence_floor * 0.65)
        divergence_score = max(topology_mismatch, duplicate_shadow, dead_execution, divergence_floor)
        gravity_score = max(locality_authority, continuity_survivability)
        continuity_cluster_strength = max(
            (
                float(item.get("share", 0.0) or 0.0)
                for item in (continuity.get("canonical_authority_clusters", []) or [])
                if isinstance(item, dict)
            ),
            default=0.0,
        )
        historical_gravity = min(1.0, float(continuity.get("historical_engineering_gravity", 0.0) or 0.0))
        continuity_condensation = min(1.0, float(continuity.get("continuity_condensation_score", 0.0) or 0.0))
        continuity_emergence_contribution = round(
            min(
                1.0,
                continuity_cluster_strength * 0.30
                + continuity_survivability * 0.30
                + historical_gravity * 0.20,
            ),
            3,
        )
        historical_authority_emergence_weight = round(
            min(
                1.0,
                historical_gravity * 0.38
                + continuity_cluster_strength * 0.28
                + continuity_condensation * 0.20,
            ),
            3,
        )
        sparse_emergence_assistance = bool(
            not runtime_targets
            and continuity_cluster_strength >= 0.15
            and historical_gravity >= 0.4
        )
        continuity_vs_runtime_balance = round(
            min(
                1.0,
                0.35 * historical_gravity
                + 0.35 * continuity_cluster_strength
                + 0.30 * (0.0 if runtime_targets else 1.0),
            ),
            3,
        )
        runtime_historical_reconciliation_weight = round(
            min(
                1.0,
                0.30 * historical_gravity
                + 0.30 * continuity_emergence_contribution
                + 0.25 * continuity_cluster_strength,
            ),
            3,
        )
        convergence_score = min(1.0, 0.35 + (0.18 * max(0, len(chains) - 1)) + (0.15 if runtime_confirmed_locality else 0.0)) if chains else 0.0
        target_confidences = [
            float(target.get("confidence", 0.0) or 0.0)
            for target in runtime_targets
            if isinstance(target, dict)
        ]
        confidence_total = sum(target_confidences)
        runtime_concentration_score = (
            (max(target_confidences) / confidence_total)
            if confidence_total > 0.0 and target_confidences
            else 0.0
        )
        chain_confidences = [
            float(chain.get("continuity_confidence", 0.0) or 0.0)
            for chain in chains
            if isinstance(chain, dict)
        ]
        chain_confidence_total = sum(chain_confidences)
        chain_concentration_score = (
            (max(chain_confidences) / chain_confidence_total)
            if chain_confidence_total > 0.0 and chain_confidences
            else 0.0
        )
        max_chain_confidence = max(chain_confidences) if chain_confidences else 0.0
        authority_concentration_score = 0.0
        if runtime_targets and chains:
            authority_concentration_score = (0.67 * runtime_concentration_score) + (0.33 * chain_concentration_score)
        elif runtime_targets:
            authority_concentration_score = runtime_concentration_score
        elif chains:
            authority_concentration_score = min(0.93, 0.30 + (0.45 * chain_concentration_score) + (0.25 * max_chain_confidence))

        topology_noise_ratio = round(
            min(
                1.0,
                float(metrics.inactive_locality_suppressed or 0)
                / float((metrics.inactive_locality_suppressed or 0) + len(runtime_targets) + len(secondary_neighbors) + 1),
            ),
            3,
        )
        locality_entropy_after = round(max(0.0, min(1.0, 1.0 - float(metrics.entropy_reduction_score or 0.0))), 3)
        locality_entropy_before = round(min(1.0, locality_entropy_after + float(metrics.entropy_reduction_score or 0.0)), 3)
        authority_confidence_band = (
            "high"
            if authority_concentration_score >= 0.75
            else "medium"
            if authority_concentration_score >= 0.45
            else "low"
        )

        model_identity_input = {
            "model_name": str(identity_from_runtime.get("model_name", "") or model_name or ("unknown" if unknown_model_identity else model_detection.get("model_name", "")) or ""),
            "model_source": str(identity_from_runtime.get("model_source", "") or model_source or ("unknown" if unknown_model_identity else model_detection.get("model_source", "")) or ""),
            "provider": str(identity_from_runtime.get("provider", "") or model_source or ("unknown" if unknown_model_identity else model_detection.get("model_source", "")) or ""),
            "context_window": int(identity_from_runtime.get("context_window", 0) or model_detection.get("context_window", 0) or 0),
            "profile_class": profile_class,
            "local_vs_frontier": local_vs_frontier,
            "reasoning_capability_class": reasoning_capability_class,
            "projection_profile": profile_name,
            "capability_class": str(profile_view.get("capability_class", "") or ""),
            "unknown_model_identity": unknown_model_identity,
            "identity_missing_fields": identity_missing_fields,
        }

        advisories: List[Dict[str, Any]] = []

        def add(verb: str, score: float, reason: str, evidence: Dict[str, Any]) -> None:
            advisories.append(
                {
                    "verb": verb,
                    "confidence": round(max(0.0, min(1.0, score)), 3),
                    "reason": reason,
                    "evidence": evidence,
                    "advisory_only": True,
                }
            )

        wrapper_threshold = 0.25 if is_small else 0.32 if is_medium else 0.35
        if wrapper_score >= wrapper_threshold:
            add(
                "rewire",
                max(wrapper_score, 0.74 if is_small else 0.67 if is_medium else 0.56),
                "Runtime wrapper currently routes execution; wrapper inflation risk is elevated and may hide the mature implementation surface.",
                {"signal": "wrapper_inflation", "score": round(wrapper_score, 3)},
            )

        divergence_threshold = 0.22 if is_small else 0.26 if is_medium else 0.30
        if divergence_score >= divergence_threshold:
            add(
                "reconcile",
                max(divergence_score, 0.72 if is_small else 0.69 if is_medium else 0.64),
                "Runtime-vs-historical locality divergence is visible; reconciliation may be preferable to isolated local patching.",
                {
                    "signal": "runtime_historical_divergence",
                    "topology_mismatch_suspicion": round(topology_mismatch, 3),
                    "duplicate_shadow_suspicion": round(duplicate_shadow, 3),
                    "dead_execution_path_suspicion": round(dead_execution, 3),
                },
            )

        if gravity_score >= 0.70:
            add(
                "preserve",
                max(gravity_score, 0.68 if is_small else 0.74),
                "Historically mature implementation appears concentrated here; preserving the accepted anchor keeps continuity stable while evidence is reconciled.",
                {
                    "signal": "continuity_survivability",
                    "locality_authority_confidence": round(locality_authority, 3),
                    "continuity_survivability_confidence": round(continuity_survivability, 3),
                },
            )

        if convergence_score >= 0.45:
            add(
                "consolidate",
                convergence_score,
                "Convergent locality evidence is present; concentration around the highest-survivability anchor may reduce fragmentation risk.",
                {"signal": "convergence_opportunity", "chain_count": len(chains)},
            )

        if (duplicate_shadow >= 0.22 or dead_execution >= 0.30) and (not is_small or max(duplicate_shadow, dead_execution) >= 0.80):
            add(
                "split",
                max(duplicate_shadow, dead_execution, 0.55 if is_frontier else 0.60 if is_medium else 0.48),
                "Fragmentation risk detected across competing shadows or dead paths; separating these pressures can keep advisory reasoning clearer.",
                {
                    "signal": "scattering_suspicion",
                    "duplicate_shadow_suspicion": round(duplicate_shadow, 3),
                    "dead_execution_path_suspicion": round(dead_execution, 3),
                },
            )

        if topology_mismatch >= 0.35 and (not is_small or topology_mismatch >= 0.82):
            add(
                "refactor",
                max(topology_mismatch, 0.57 if is_medium else 0.61),
                "Topology mismatch pressure is visible; reshaping the reasoning surface may reduce repeated locality drift.",
                {"signal": "topology_mismatch", "score": round(topology_mismatch, 3)},
            )

        if wrapper_score >= 0.45 and gravity_score > 0.60:
            add(
                "migrate",
                min(0.9, max(wrapper_score, gravity_score) - 0.02),
                "A stronger gravity surface is visible away from wrapper-adjacent paths; migration attention may improve continuity survivability.",
                {"signal": "preferred_engineering_gravity", "wrapper_score": round(wrapper_score, 3), "gravity_score": round(gravity_score, 3)},
            )

        if is_small and (runtime_targets or chains) and authority_concentration_score >= 0.78:
            add(
                "preserve",
                min(0.87, 0.62 + authority_concentration_score * 0.25),
                "Small-profile reasoning benefits from mature-authority concentration; keeping the strongest anchor helps avoid noisy dispersion.",
                {
                    "signal": "mature_authority_concentration",
                    "authority_concentration_score": round(authority_concentration_score, 3),
                    "runtime_target_count": len(runtime_targets),
                    "continuity_chain_count": len(chains),
                },
            )

        if is_medium and (runtime_targets or chains) and authority_concentration_score >= 0.72:
            add(
                "consolidate",
                min(0.86, 0.58 + authority_concentration_score * 0.22),
                "Medium-profile reasoning can weight the mature authority surface earlier while preserving advisory plurality.",
                {
                    "signal": "authority_concentration",
                    "authority_concentration_score": round(authority_concentration_score, 3),
                    "runtime_target_count": len(runtime_targets),
                    "secondary_neighbor_count": len(secondary_neighbors),
                    "continuity_chain_count": len(chains),
                },
            )

        if not runtime_targets and chains and max_chain_confidence >= (0.62 if is_small else 0.56 if is_medium else 0.50):
            add(
                "preserve",
                min(0.89, 0.50 + (0.30 * max_chain_confidence) + (0.10 * chain_concentration_score)),
                "Sparse runtime locality is currently observed; historically mature continuity still appears concentrated and may warrant preservation.",
                {
                    "signal": "sparse_runtime_mature_continuity",
                    "max_chain_confidence": round(max_chain_confidence, 3),
                    "chain_concentration_score": round(chain_concentration_score, 3),
                    "runtime_target_count": len(runtime_targets),
                },
            )

        if is_frontier and len(runtime_targets) >= 1:
            add(
                "preserve",
                min(0.93, gravity_score + 0.06),
                "Frontier models can retain richer continuity context; preserve the high-confidence anchor set while comparing tensions.",
                {"signal": "frontier_continuity_depth", "primary_anchor_count": len(runtime_targets)},
            )
            if len(secondary_neighbors) >= 1:
                add(
                    "split",
                    min(0.82, 0.52 + len(secondary_neighbors) * 0.04),
                    "Frontier profile can hold competing advisory surfaces simultaneously; keep ambiguity visible while comparing anchors.",
                    {
                        "signal": "frontier_advisory_plurality",
                        "secondary_neighbor_count": len(secondary_neighbors),
                    },
                )
        elif is_medium and len(confidence_projection.get("primary", [])) >= 1 and gravity_score >= 0.6:
            add(
                "preserve",
                min(0.88, gravity_score + 0.04),
                "Medium models should keep the anchor but stay compact; preserve the strongest gravity signal and avoid over-expansion.",
                {"signal": "compressed_continuity_preservation", "primary_anchor_count": len(confidence_projection.get("primary", []))},
            )
        elif is_small and gravity_score >= 0.60:
            add(
                "preserve",
                min(0.84, gravity_score + 0.03),
                "Small models need a compact anchor; preserve the strongest continuity gravity and ignore verbose provenance.",
                {"signal": "compact_anchor", "primary_anchor_count": len(confidence_projection.get("primary", []))},
            )

        signal_priority_map = {
            "reconcile": 0,
            "preserve": 1,
            "rewire": 2,
            "split": 3,
            "consolidate": 4,
            "refactor": 5,
            "migrate": 6,
        }
        suppression_reason_breakdown = {
            "weak_topology_neighbors": int(len(secondary_neighbors) > len(runtime_targets) and len(secondary_neighbors) > 0),
            "broad_runtime_spread": int(metrics.locality_breadth_score >= 0.55),
            "low_confidence_locality_noise": int(sum(1 for score in target_confidences if score < 0.45) > 0),
            "redundant_structural_metadata": int(metrics.inactive_locality_suppressed > (len(runtime_targets) + len(secondary_neighbors))),
        }

        advisory_by_verb: Dict[str, Dict[str, Any]] = {}
        for advisory in advisories:
            verb = str(advisory.get("verb", "") or "")
            existing = advisory_by_verb.get(verb)
            if existing is None or float(advisory.get("confidence", 0.0) or 0.0) > float(existing.get("confidence", 0.0) or 0.0):
                advisory_by_verb[verb] = advisory
        advisories = list(advisory_by_verb.values())

        advisories.sort(
            key=lambda item: (
                signal_priority_map.get(str(item.get("verb", "")), 99),
                -float(item.get("confidence", 0.0) or 0.0),
            )
        )
        max_advisories = 2 if is_small else 4 if is_medium else 6
        advisories = advisories[:max_advisories]
        advisory_signal_priority = [str(item.get("verb", "")) for item in advisories if str(item.get("verb", ""))]
        cognition_density_score = round(
            min(
                1.0,
                float(len(advisories))
                / float(max(1, len(runtime_targets) + len(secondary_neighbors) + len(chains))),
            ),
            3,
        )

        all_modes = ["reconcile", "consolidate", "migrate", "preserve", "split", "refactor", "rewire"]
        emitted_modes = list(dict.fromkeys([str(item.get("verb", "")) for item in advisories if str(item.get("verb", ""))]))
        discarded_modes = [mode for mode in all_modes if mode not in emitted_modes]

        omitted_sections: List[str] = []
        if "execution_enrichment" not in projection:
            omitted_sections.append("execution_enrichment")
        if not projection.get("active_engineering_continuity"):
            omitted_sections.append("active_engineering_continuity")
        enrichment = projection.get("execution_enrichment", {}) if isinstance(projection.get("execution_enrichment", {}), dict) else {}
        for section in ("execution_neighborhood", "execution_continuity", "continuity_context"):
            if section not in enrichment:
                omitted_sections.append(section)

        emitted_advisory_cognition = {
            "profile": profile_name,
            "mode": "compact_advisory" if is_small else "bounded_advisory" if is_medium else "rich_advisory",
            "summary": "; ".join(f"{item['verb']}: {item['reason']}" for item in advisories),
            "model_identity_input": model_identity_input,
            "authority_concentration_score": round(authority_concentration_score, 3),
            "strongest_tension": {
                "kind": "wrapper_inflation" if wrapper_score >= divergence_score else "continuity_divergence",
                "score": round(max(wrapper_score, divergence_score), 3),
                "advisory": "rewire" if wrapper_score >= divergence_score else "reconcile",
            },
            "strongest_gravity_indicator": {
                "kind": "continuity_survivability",
                "score": round(gravity_score, 3),
                "advisory": "preserve" if gravity_score >= 0.6 else "consolidate",
            },
            "strongest_divergence_indicator": {
                "kind": "runtime_historical_divergence",
                "score": round(divergence_score, 3),
                "advisory": "reconcile" if divergence_score >= 0.35 else "refactor",
            },
            "preferred_engineering_gravity": {
                "signal": "accepted continuity anchor" if gravity_score >= 0.6 else "counter-pressure surface",
                "score": round(gravity_score, 3),
            },
            "advisories": advisories,
            "advisory_signal_priority": advisory_signal_priority,
            "continuity_emergence_contribution": continuity_emergence_contribution,
            "historical_authority_emergence_weight": historical_authority_emergence_weight,
            "sparse_emergence_assistance": sparse_emergence_assistance,
            "runtime_historical_reconciliation_weight": runtime_historical_reconciliation_weight,
            "continuity_vs_runtime_balance": continuity_vs_runtime_balance,
            "emergence_source_breakdown": {
                "runtime_signal": round(min(1.0, len(runtime_targets) / max(1, len(runtime_targets) + len(secondary_neighbors))), 3),
                "continuity_signal": continuity_emergence_contribution,
                "cluster_signal": continuity_cluster_strength,
            },
            "suppression_reason_breakdown": suppression_reason_breakdown,
            "authority_confidence_band": authority_confidence_band,
            "cognition_density_score": cognition_density_score,
            "topology_noise_ratio": topology_noise_ratio,
        }

        if is_frontier:
            emitted_advisory_cognition["convergence_opportunities"] = [
                {
                    "kind": "accepted_locality",
                    "score": round(float(chain.get("continuity_confidence", 0.0) or 0.0), 3),
                    "signal": str(chain.get("accepted_locality", "")),
                }
                for chain in chains[:4]
                if isinstance(chain, dict)
            ]
            emitted_advisory_cognition["continuity_context"] = {
                "runtime_confirmation_density": float(continuity.get("runtime_confirmation_density", 0.0) or 0.0),
                "accepted_anchor_count": len(chains),
                "note": "frontier retains richer continuity reasoning while staying advisory only",
            }

        discarded_cognition_summary = {
            "profile": profile_name,
            "preserved_advisory_modes": emitted_modes,
            "removed_advisory_modes": discarded_modes,
            "omitted_enrichment_sections": sorted(set(omitted_sections)),
            "trimmed_target_sets": {
                "raw_candidates_suppressed": metrics.inactive_locality_suppressed,
                "primary_targets_emitted": len(runtime_targets),
                "secondary_neighbors_emitted": len(secondary_neighbors),
                "continuity_chains_emitted": len(chains),
            },
            "compressed_away": [
                "verbose provenance chains",
                "raw topology dumps",
                "workspace scan narratives",
            ],
            "cognition_survivability_summary": {
                "continuity_survivability_confidence": round(continuity_survivability, 3),
                "runtime_confirmed_locality": runtime_confirmed_locality,
                "authority_concentration_score": round(authority_concentration_score, 3),
                "locality_entropy_before": locality_entropy_before,
                "locality_entropy_after": locality_entropy_after,
            },
            "suppression_reason_breakdown": suppression_reason_breakdown,
            "advisory_signal_priority": advisory_signal_priority,
            "authority_confidence_band": authority_confidence_band,
            "cognition_density_score": cognition_density_score,
            "topology_noise_ratio": topology_noise_ratio,
            "continuity_reasoning_compressed": not is_frontier,
            "topology_reasoning_compressed": is_small or is_medium,
        }

        shaping_losses = {
            "model_identity_input": model_identity_input,
            "profile_class": profile_class,
            "preserved_advisory_modes": emitted_modes,
            "advisory_modes_removed": discarded_modes,
            "target_pruning_count": metrics.inactive_locality_suppressed,
            "continuity_compression": "high" if is_small else "moderate" if is_medium else "bounded",
            "omitted_enrichment_sections": sorted(set(omitted_sections)),
            "authority_concentration_score": round(authority_concentration_score, 3),
            "locality_entropy_before": locality_entropy_before,
            "locality_entropy_after": locality_entropy_after,
            "suppression_reason_breakdown": suppression_reason_breakdown,
            "advisory_signal_priority": advisory_signal_priority,
            "authority_confidence_band": authority_confidence_band,
            "cognition_density_score": cognition_density_score,
            "topology_noise_ratio": topology_noise_ratio,
        }

        continuity_cluster_strength = max(
            (
                float(item.get("share", 0.0) or 0.0)
                for item in (continuity_summary.get("canonical_authority_clusters", []) or [])
                if isinstance(item, dict)
            ),
            default=0.0,
        )
        continuity_emergence_contribution = round(
            min(
                1.0,
                continuity_cluster_strength * 0.30
                + continuity_summary.get("historical_engineering_gravity", 0.0) * 0.40
                + continuity_summary.get("reconstructed_lineage_density", 0.0) * 0.25,
            ),
            3,
        )
        historical_authority_emergence_weight = round(
            min(
                1.0,
                continuity_summary.get("historical_engineering_gravity", 0.0) * 0.38
                + continuity_cluster_strength * 0.28
                + continuity_summary.get("continuity_condensation_score", 0.0) * 0.20,
            ),
            3,
        )
        sparse_emergence_assistance = bool(
            not runtime_targets
            and continuity_cluster_strength >= 0.15
            and continuity_summary.get("historical_engineering_gravity", 0.0) >= 0.4
        )
        continuity_vs_runtime_balance = round(
            min(
                1.0,
                0.35 * continuity_summary.get("historical_engineering_gravity", 0.0)
                + 0.35 * continuity_cluster_strength
                + 0.30 * (0.0 if runtime_targets else 1.0),
            ),
            3,
        )
        runtime_historical_reconciliation_weight = round(
            min(
                1.0,
                0.30 * continuity_summary.get("historical_engineering_gravity", 0.0)
                + 0.30 * continuity_summary.get("reconstructed_lineage_density", 0.0)
                + 0.25 * continuity_cluster_strength
                + 0.10 * continuity_summary.get("continuity_condensation_score", 0.0),
            ),
            3,
        )

        final_emission_observability = {
            "timestamp": metrics.diagnostic_timestamp,
            "session_id": str(runtime_context.get("session_id", "") or runtime_context.get("session", "") or ""),
            "query": str(issue_query or ""),
            "query_source": str(query_source or "unknown"),
            "model_name": str(model_name or ""),
            "model_source": str(model_source or ""),
            "model_identity_input": model_identity_input,
            "profile_class": profile_class,
            "adapter": str(type(adapter).__name__ if adapter is not None else "unknown"),
            "selected_projection_profile": profile_name,
            "unknown_model_identity": unknown_model_identity,
            "identity_missing_fields": identity_missing_fields,
            "preserved_advisory_modes": emitted_modes,
            "removed_advisory_modes": discarded_modes,
            "cognition_survivability_summary": discarded_cognition_summary.get("cognition_survivability_summary", {}),
            "authority_concentration_score": round(authority_concentration_score, 3),
            "locality_entropy_before": locality_entropy_before,
            "locality_entropy_after": locality_entropy_after,
            "suppression_reason_breakdown": suppression_reason_breakdown,
            "advisory_signal_priority": advisory_signal_priority,
            "authority_confidence_band": authority_confidence_band,
            "cognition_density_score": cognition_density_score,
            "topology_noise_ratio": topology_noise_ratio,
            "reconstructed_lineage_density": continuity_summary.get("reconstructed_lineage_density", 0.0),
            "continuity_reconstruction_confidence": continuity_summary.get("continuity_reconstruction_confidence", 0.0),
            "historical_engineering_gravity": continuity_summary.get("historical_engineering_gravity", 0.0),
            "continuity_condensation_score": continuity_summary.get("continuity_condensation_score", 0.0),
            "protected_authority_reinforcement": continuity_summary.get("protected_authority_reinforcement", {}),
            "lineage_fragmentation_score": continuity_summary.get("lineage_fragmentation_score", 0.0),
            "canonical_authority_clusters": continuity_summary.get("canonical_authority_clusters", []),
            "continuity_emergence_contribution": continuity_emergence_contribution,
            "historical_authority_emergence_weight": historical_authority_emergence_weight,
            "sparse_emergence_assistance": sparse_emergence_assistance,
            "runtime_historical_reconciliation_weight": runtime_historical_reconciliation_weight,
            "continuity_vs_runtime_balance": continuity_vs_runtime_balance,
            "emergence_source_breakdown": {
                "runtime_signal": round(min(1.0, len(runtime_targets) / max(1, len(runtime_targets) + len(secondary_neighbors))), 3),
                "continuity_signal": continuity_emergence_contribution,
                "cluster_signal": continuity_cluster_strength,
            },
            "token_budget_selected": int(pecs_telemetry.get("token_budget_selected", 0) or 0),
            "runtime_targets_count": len(runtime_targets),
            "secondary_neighbors_count": len(secondary_neighbors),
            "active_zone": str(active_zone),
        }

        return emitted_advisory_cognition, discarded_cognition_summary, shaping_losses, final_emission_observability

    @classmethod
    def _build_active_engineering_continuity(
        cls,
        profile: str,
        continuity_signals: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build bounded accepted engineering continuity payload by profile."""
        chains = continuity_signals.get("active_engineering_chains", []) or []
        if not chains:
            return {}

        high_confidence = [
            chain
            for chain in chains
            if float(chain.get("continuity_confidence", 0.0) or 0.0) >= 0.75
        ]
        if not high_confidence:
            return {}

        if profile == "small":
            chain = high_confidence[0]
            return {
                "mode": "small_anchor",
                "chains": [
                    {
                        "issue": chain.get("issue", ""),
                        "accepted_locality": chain.get("accepted_locality", ""),
                        "continuity_confidence": chain.get(
                            "continuity_confidence", 0.0
                        ),
                        "accepted_followup": bool(
                            chain.get("accepted_followup", False)
                        ),
                        "rejected_locality": (chain.get("rejected_locality", []) or [])[
                            :1
                        ],
                    }
                ],
                "canonical_authority_clusters": (
                    continuity_signals.get("canonical_authority_clusters", []) or []
                )[:1],
                "note": "tiny accepted continuity anchor only",
            }

        if profile == "medium":
            return {
                "mode": "bounded_chain",
                "chains": [
                    {
                        "issue": chain.get("issue", ""),
                        "accepted_locality": chain.get("accepted_locality", ""),
                        "continuity_confidence": chain.get(
                            "continuity_confidence", 0.0
                        ),
                        "accepted_followup": bool(
                            chain.get("accepted_followup", False)
                        ),
                        "rejected_locality": (chain.get("rejected_locality", []) or [])[
                            :2
                        ],
                        "locality_stability": chain.get("locality_stability", 0.0),
                    }
                    for chain in high_confidence[:2]
                ],
                "canonical_authority_clusters": (
                    continuity_signals.get("canonical_authority_clusters", []) or []
                )[:2],
                "note": "bounded accepted continuity chains for medium profile",
            }

        return {
            "mode": "rich_bounded_chain",
            "chains": [
                {
                    "issue": chain.get("issue", ""),
                    "accepted_locality": chain.get("accepted_locality", ""),
                    "continuity_confidence": chain.get("continuity_confidence", 0.0),
                    "accepted_followup": bool(chain.get("accepted_followup", False)),
                    "rejected_locality": (chain.get("rejected_locality", []) or [])[:3],
                    "locality_stability": chain.get("locality_stability", 0.0),
                    "unresolved_locality": (chain.get("unresolved_locality", []) or [])[
                        :3
                    ],
                    "runtime_ambiguity": bool(chain.get("runtime_ambiguity", False)),
                    "stable_engineering_owner": chain.get(
                        "stable_engineering_owner", ""
                    ),
                }
                for chain in high_confidence[:4]
            ],
            "canonical_authority_clusters": (
                continuity_signals.get("canonical_authority_clusters", []) or []
            )[:4],
            "note": "structured engineering continuity only; no raw chat history",
        }
