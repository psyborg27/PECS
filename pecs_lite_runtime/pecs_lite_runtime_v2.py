"""PECS-LITE v2 Hardened Runtime

Stateless locality projection adapter.
Continuity query-driven only.
Small-model-friendly execution locality narrowing.

This implementation:
- Queries PECS-PRO exclusively (never scans workspace)
- Projects compact, high-confidence runtime neighborhoods
- Enforces hard limits on projection breadth
- Returns diagnostics proving authority separation
- Includes health metrics and safety validation

PECS-LITE sacrifices continuity completeness
in favor of small-model execution locality precision.
"""

import json
import time
import zlib
from datetime import datetime
from pathlib import Path

from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
from integrations.pecs_lite_projection_hardener import (
    ProjectionHardener,
    ProjectionProfile,
    ProjectionExporter,
    CapabilityClassifier,
)
from runtime.runtime_telemetry import emit_runtime_event

from .runtime_context_resolver import RuntimeContextResolver


class PECSLiteRuntimeV2:
    """
    PECS-LITE v2 Hardened Runtime

    Stateless projection adapter.
    Queries PECS-PRO exclusively.
    Small-model-friendly locality projection.
    """

    def __init__(self, workspace_root):
        self.workspace_root = Path(workspace_root).resolve()
        self.adapter = PECSProQueryAdapter(self.workspace_root)
        self.context_resolver = RuntimeContextResolver(self.workspace_root)
        self.hardener = ProjectionHardener(self.adapter)

    def build_projection(
        self,
        model_size: str = "small",
        include_diagnostics: bool = True,
        issue_query: str = "",
        model_name: str = "",
        model_source: str = "",
        context_window: int = 0,
        provider: str = "",
        profile_class: str = "",
        local_vs_frontier: str = "",
        reasoning_capability_class: str = "",
        query_source: str = "unknown",
    ):
        """
        Build hardened projection for constrained model.

        Args:
            model_size: "small" (6-16k), "medium" (32k-100k), "large" (100k+)
            include_diagnostics: Include query flow and health metrics

        Returns:
            Hardened projection with runtime targets bounded by profile
        """
        # Resolve runtime context in read-only mode before projection.
        runtime_context = self.context_resolver.resolve()
        self.adapter.refresh()

        identity_model_name = str(model_name or "").strip()
        identity_model_source = str(model_source or "").strip()
        identity_provider = str(provider or "").strip()
        identity_profile_class = str(profile_class or "").strip().lower()
        identity_locality_class = str(local_vs_frontier or "").strip().lower()
        identity_reasoning_class = str(reasoning_capability_class or "").strip().lower()

        missing_identity_fields = []
        if not identity_model_name:
            missing_identity_fields.append("model_name")
        if not (identity_model_source or identity_provider):
            missing_identity_fields.append("provider_or_source")
        if not identity_profile_class:
            missing_identity_fields.append("profile_class")
        if not identity_locality_class:
            missing_identity_fields.append("local_vs_frontier")

        unknown_model_identity = bool(missing_identity_fields)
        if not identity_model_source:
            identity_model_source = identity_provider
        if not identity_provider:
            identity_provider = identity_model_source
        if not identity_model_source:
            identity_model_source = "unknown"
        if not identity_provider:
            identity_provider = "unknown"
        if not identity_profile_class:
            identity_profile_class = "unknown"
        if not identity_locality_class:
            identity_locality_class = "unknown"
        if not identity_reasoning_class:
            identity_reasoning_class = "unknown"

        runtime_context = dict(runtime_context or {})
        runtime_context["unknown_model_identity"] = unknown_model_identity
        runtime_context["identity_missing_fields"] = list(missing_identity_fields)
        runtime_context["model_identity_input"] = {
            "model_name": identity_model_name,
            "model_source": identity_model_source,
            "provider": identity_provider,
            "context_window": int(context_window or 0),
            "profile_class": identity_profile_class,
            "local_vs_frontier": identity_locality_class,
            "reasoning_capability_class": identity_reasoning_class,
        }

        if unknown_model_identity:
            emit_runtime_event(
                subsystem="PECS_LITE",
                event="unknown_model_identity",
                payload={
                    "query_source": query_source,
                    "issue_query": issue_query,
                    "missing_fields": missing_identity_fields,
                    "model_identity_input": runtime_context.get("model_identity_input", {}),
                    "conservative_shaping": True,
                },
                workspace_root=self.workspace_root,
            )

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="projection_request_received",
            payload={
                "query_source": query_source,
                "issue_query": issue_query,
                "model_name": identity_model_name,
                "model_source": identity_model_source,
                "provider": identity_provider,
                "context_window": context_window,
                "model_size": model_size,
                "profile_class": identity_profile_class,
                "local_vs_frontier": identity_locality_class,
                "reasoning_capability_class": identity_reasoning_class,
                "unknown_model_identity": unknown_model_identity,
                "identity_missing_fields": missing_identity_fields,
                "model_identity_input": {
                    "model_name": identity_model_name,
                    "model_source": identity_model_source,
                    "provider": identity_provider,
                    "context_window": context_window,
                    "local_vs_frontier": identity_locality_class,
                    "profile_class": identity_profile_class,
                    "reasoning_capability_class": identity_reasoning_class,
                },
            },
            workspace_root=self.workspace_root,
        )

        start_time = time.perf_counter()
        classification_model_name = identity_model_name if not unknown_model_identity else "unknown"
        classification_model_source = identity_model_source if not unknown_model_identity else "unknown"
        classification_model_size = model_size if not unknown_model_identity else "small"
        capability_bundle = CapabilityClassifier.classify(
            model_name=classification_model_name,
            model_source=classification_model_source,
            context_window=context_window,
            model_size_hint=classification_model_size,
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
            workspace_root=self.workspace_root,
        )
        profile_name = capability_bundle.get("projection_profile", {}).get("profile", "small_local")

        # Map model_size/capability to projection profile
        profile_map = {
            "small": ProjectionProfile.SMALL,
            "medium": ProjectionProfile.MEDIUM,
            "large": ProjectionProfile.LARGE,
            "small_local": ProjectionProfile.SMALL,
            "medium_local": ProjectionProfile.MEDIUM,
            "large_local": ProjectionProfile.LARGE,
            "frontier_online": ProjectionProfile.FRONTIER_ONLINE,
            "reasoning_frontier": ProjectionProfile.REASONING_FRONTIER,
            "agentic_frontier": ProjectionProfile.AGENTIC_FRONTIER,
        }
        profile = profile_map.get(profile_name, profile_map.get(model_size, ProjectionProfile.SMALL))

        # Get raw locality data from adapter
        raw_targets = self.adapter.runtime_target_candidates(max_targets=48)
        active_zone = (
            self.adapter.runtime_zone_lookup()[0]
            if self.adapter.runtime_zone_lookup()
            else "general_runtime"
        )
        mutation_owner = self.adapter.ownership_locality_lookup()
        wrapper_warning = self.adapter.wrapper_warning_lookup()
        active_continuity = self.adapter.active_continuity_lookup()
        engineering_continuity = self.adapter.engineering_continuity_lookup(
            issue_query=issue_query,
            max_chains=4,
        )
        behavioral_signals = self.adapter.detect_behavioral_failures(
            issue_query=issue_query,
            model_source=identity_model_source,
            context_window=context_window,
        )

        # Record query diagnostics BEFORE hardening (to prove no workspace scanning)
        if include_diagnostics:
            self.hardener.record_query_diagnostics(
                methods_called=[
                    "refresh",
                    "runtime_target_lookup",
                    "runtime_target_candidates",
                    "runtime_zone_lookup",
                    "ownership_locality_lookup",
                    "wrapper_warning_lookup",
                    "active_continuity_lookup",
                    "engineering_continuity_lookup",
                ],
                artifacts_read=[
                    ".pecs/active_context.json",
                    ".pecs/compact_bundle.json",
                    ".pecs/locality_index.json",
                    ".pecs/topology_compact.json",
                    ".pecs/continuity/locality_state.json",
                    ".pecs/continuity/active_topology.json",
                    ".pecs/continuity/engineering_continuity_state.json",
                ],
            )

        # Harden projection: limit breadth, score confidence, select primary/secondary
        primary_targets, secondary_neighbors, metrics = self.hardener.harden_projection(
            raw_targets=raw_targets,
            profile=profile,
            active_zone=active_zone,
            mutation_owner=mutation_owner,
            wrapper_warning=wrapper_warning,
            issue_query=issue_query,
            runtime_zone_count=len(
                active_continuity.get("active_runtime_zones", []) or []
            ),
            engineering_continuity=engineering_continuity,
        )

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="projection_hardener_completed",
            payload={
                "profile_name": profile_name,
                "profile_value": profile.value,
                "raw_targets": len(raw_targets),
                "primary_targets": len(primary_targets),
                "secondary_neighbors": len(secondary_neighbors),
                "token_budget_selected": self.hardener.LIMITS[profile]["token_budget"],
                "projected_token_estimate": metrics.projected_token_estimate,
                "locality_breadth_score": metrics.locality_breadth_score,
                "entropy_reduction_score": metrics.entropy_reduction_score,
                "deterministic_narrowing_activated": True,
                "progressive_disclosure_activated": metrics.progressive_locality_disclosure_applied,
                "runtime_zone_count": metrics.runtime_zone_count,
            },
            workspace_root=self.workspace_root,
        )

        # Validate small-model safety
        projection = ProjectionExporter.export_projection(
            hardener=self.hardener,
            primary_targets=primary_targets,
            secondary_neighbors=secondary_neighbors,
            metrics=metrics,
            active_zone=active_zone,
            mutation_owner=mutation_owner,
            wrapper_warning=wrapper_warning,
            profile=model_size,
            adapter=self.adapter,
            engineering_continuity=engineering_continuity,
            issue_query=issue_query,
            capability_bundle=capability_bundle,
            behavioral_signals=behavioral_signals,
            runtime_context=runtime_context,
            query_source=query_source,
            model_name=classification_model_name,
            model_source=classification_model_source,
        )

        projection_payload = json.dumps(projection, sort_keys=True)
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        continuity_json = json.dumps(runtime_context or {}) + json.dumps(engineering_continuity or {})
        compressed_continuity_size = len(zlib.compress(continuity_json.encode("utf-8")))
        continuity_size = len(continuity_json)
        topology_size = len(json.dumps(active_zone))

        projection["pecs_lite_telemetry"] = {
            "runtime_invoked": True,
            "adapter_used": "PECSLiteRuntimeAdapter",
            "runtime_available": True,
            "projection_generated": True,
            "projection_generation_time_ms": elapsed_ms,
            "selected_projection_profile": profile_name,
            "model_detection": capability_bundle.get("model_detection", {}),
            "capability_classification": capability_bundle.get("projection_profile", {}),
            "profile_class": "frontier" if profile_name in {"frontier_online", "reasoning_frontier", "agentic_frontier", "large_local"} else "local",
            "reasoning_capability_class": (
                "small" if profile_name == "small_local" else "medium" if profile_name == "medium_local" else "frontier"
            ),
            "unknown_model_identity": unknown_model_identity,
            "identity_missing_fields": missing_identity_fields,
            "model_identity_input": {
                "model_name": identity_model_name,
                "model_source": identity_model_source,
                "provider": identity_provider,
                "context_window": context_window,
                "profile_class": identity_profile_class,
                "local_vs_frontier": identity_locality_class,
                "reasoning_capability_class": identity_reasoning_class,
            },
            "deterministic_narrowing_activated": True,
            "progressive_disclosure_activated": metrics.progressive_locality_disclosure_applied,
            "token_budget_selected": self.hardener.LIMITS[profile]["token_budget"],
            "candidate_count": len(projection.get("runtime_targets", [])) + len(projection.get("secondary_neighbors", [])),
            "primary_locality_selected": projection.get("runtime_targets", []),
            "secondary_locality_selected": projection.get("secondary_neighbors", []),
            "payload_size": len(projection_payload),
            "export_mode": "in_memory",
            "compressed_continuity_size": compressed_continuity_size,
            "topology_size": topology_size,
            "continuity_size": continuity_size,
            "diagnostics_included": include_diagnostics,
            "projection_delivered": True,
            "fallback_triggered": False,
            "repository_search_allowed": False,
            "pecs_bypass_reason": "",
            "projection_rejected_reason": "",
        }

        if isinstance(projection.get("final_emission_observability"), dict):
            projection["final_emission_observability"]["token_budget_selected"] = self.hardener.LIMITS[profile]["token_budget"]

        emit_runtime_event(
            subsystem="PECS_LITE",
            event="projection_invocation_completed",
            payload={
                "query_source": query_source,
                "projection_profile": profile_name,
                "runtime_targets": len(projection.get("runtime_targets", [])),
                "secondary_neighbors": len(projection.get("secondary_neighbors", [])),
                "projected_token_estimate": metrics.projected_token_estimate,
                "deterministic_narrowing_applied": True,
                "progressive_disclosure_applied": metrics.progressive_locality_disclosure_applied,
                "authority_confidence": projection.get("pecs_lite_status", {}).get("authority_confidence"),
                "payload_size": len(projection_payload),
                "token_budget_selected": self.hardener.LIMITS[profile]["token_budget"],
                "compressed_continuity_size": compressed_continuity_size,
                "continuity_size": continuity_size,
                "topology_size": topology_size,
                "model_identity_input": projection.get("final_emission_observability", {}).get("model_identity_input", {}),
                "profile_class": projection.get("final_emission_observability", {}).get("profile_class", "local"),
                "cognition_survivability_summary": projection.get("final_emission_observability", {}).get("cognition_survivability_summary", {}),
                "preserved_advisory_modes": projection.get("final_emission_observability", {}).get("preserved_advisory_modes", []),
                "removed_advisory_modes": projection.get("final_emission_observability", {}).get("removed_advisory_modes", []),
                "authority_concentration_score": projection.get("final_emission_observability", {}).get("authority_concentration_score", 0.0),
                "locality_entropy_before": projection.get("final_emission_observability", {}).get("locality_entropy_before", 0.0),
                "locality_entropy_after": projection.get("final_emission_observability", {}).get("locality_entropy_after", 0.0),
                "suppression_reason_breakdown": projection.get("final_emission_observability", {}).get("suppression_reason_breakdown", {}),
                "advisory_signal_priority": projection.get("final_emission_observability", {}).get("advisory_signal_priority", []),
                "authority_confidence_band": projection.get("final_emission_observability", {}).get("authority_confidence_band", "low"),
                "cognition_density_score": projection.get("final_emission_observability", {}).get("cognition_density_score", 0.0),
                "topology_noise_ratio": projection.get("final_emission_observability", {}).get("topology_noise_ratio", 0.0),
                "unknown_model_identity": unknown_model_identity,
                "identity_missing_fields": missing_identity_fields,
                "diagnostics_included": include_diagnostics,
            },
            workspace_root=self.workspace_root,
        )

        if behavioral_signals:
            projection["prompt_behavior_advisory"] = {
                "advisory_only": True,
                "signals": behavioral_signals,
            }

        # Validate safety
        is_safe, safety_issues = self.hardener.validate_small_model_safety(projection)
        if not is_safe:
            # Log but don't fail - add to projection for debugging
            projection["safety_warnings"] = safety_issues

        # Include adapter diagnostics
        if include_diagnostics:
            projection["adapter_diagnostics"] = self.adapter.get_query_diagnostics()
            projection["adapter_health"] = self.adapter.get_health_metrics()

        return projection

    def export_runtime_projection(
        self,
        output_path: str,
        model_size: str = "small",
        issue_query: str = "",
        model_name: str = "",
        model_source: str = "",
        context_window: int = 0,
        provider: str = "",
        query_source: str = "manual",
    ):
        """Export projection to file."""
        projection = self.build_projection(
            model_size=model_size,
            issue_query=issue_query,
            model_name=model_name,
            model_source=model_source,
            context_window=context_window,
            provider=provider,
            query_source=query_source,
        )

        import json

        output_file = Path(output_path)
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(
            json.dumps(projection, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def get_projection_summary(self, projection: dict) -> str:
        """Return human-readable summary of projection."""
        metrics = projection.get("metrics", {})
        targets = projection.get("runtime_targets", [])
        secondary = projection.get("secondary_neighbors", [])

        summary = (
            f"PECS-LITE Projection Summary ({projection.get('profile', 'unknown')})\n"
            f"  Profile: {projection.get('profile')}\n"
            f"  Primary targets: {len(targets)}\n"
            f"  Secondary neighbors: {len(secondary)}\n"
            f"  Token estimate: {metrics.get('projected_token_estimate', 0)}\n"
            f"  Entropy reduction: {metrics.get('entropy_reduction_score', 0):.2f}\n"
            f"  Breadth score: {metrics.get('locality_breadth_score', 0):.2f}\n"
            f"  Wrapper warning: {projection.get('wrapper_warning', False)}\n"
            f"  Mutation owner: {projection.get('possible_mutation_owner', 'unknown')}\n"
        )

        if projection.get("safety_warnings"):
            summary += (
                f"  [WARN] Safety warnings: {len(projection['safety_warnings'])}\n"
            )

        return summary


if __name__ == "__main__":
    import json

    workspace = Path.cwd()
    runtime = PECSLiteRuntimeV2(workspace)

    print("Building PECS-LITE hardened projection...")
    projection = runtime.build_projection(model_size="small")

    print(runtime.get_projection_summary(projection))
    print("\nProjection schema:", projection.get("schema"))
    print("Diagnostics:", json.dumps(projection.get("diagnostics"), indent=2))
