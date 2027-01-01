from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from integrations.pecs_pro_query_adapter import PECSProQueryAdapter


class RuntimeContextResolver:
    """Read-only runtime context resolver for PECS-LITE."""

    REQUIRED_ARTIFACTS = [
        ".pecs/active_context.json",
        ".pecs/compact_bundle.json",
        ".pecs/locality_index.json",
        ".pecs/topology_compact.json",
        ".pecs/continuity/locality_state.json",
        ".pecs/continuity/active_topology.json",
        ".pecs/continuity/engineering_continuity_state.json",
    ]

    def __init__(self, workspace_root: str):
        self.workspace_root = Path(workspace_root).resolve()
        self.adapter = PECSProQueryAdapter(self.workspace_root)

    def resolve(self) -> Dict[str, Any]:
        """Resolve runtime context without mutating workspace artifacts."""
        self.adapter.refresh()

        artifact_states = self._resolve_artifact_states()
        runtime_zones = self.adapter.runtime_zone_lookup()
        activated_objects = self.adapter.active_context.get("activated_objects", []) if isinstance(self.adapter.active_context, dict) else []
        runtime_targets = [str(item.get("file")) for item in self.adapter.runtime_target_candidates(max_targets=24) if item.get("file")]
        evidence_fusion = self.adapter.evidence_fusion_lookup(max_files=24)

        return {
            "workspace_root": str(self.workspace_root),
            "authority_source": "PECS-PRO artifacts",
            "validation_mode": "read_only",
            "artifact_writes": 0,
            "artifact_states": artifact_states,
            "runtime_zones": sorted(runtime_zones),
            "activated_objects": sorted(set(str(x) for x in activated_objects)),
            "runtime_targets": sorted(set(runtime_targets)),
            "evidence_fusion": {
                "schema": evidence_fusion.get("schema", "pecs.evidence_fusion.v1"),
                "weights": evidence_fusion.get("weights", {}),
                "top_ranked_files": [
                    {
                        "file": item.get("file", ""),
                        "fused_score": item.get("fused_score", 0.0),
                    }
                    for item in (evidence_fusion.get("ranked_files", []) or [])[:8]
                    if isinstance(item, dict)
                ],
            },
            "deterministic": True,
        }

    def _resolve_artifact_states(self) -> Dict[str, Any]:
        artifact_states: Dict[str, Any] = {}
        for artifact in self.REQUIRED_ARTIFACTS:
            full_path = self.workspace_root / artifact
            artifact_states[artifact] = {
                "exists": full_path.exists(),
                "type": "file" if full_path.is_file() else "missing",
            }
        return artifact_states

    def trace_provenance(self) -> Dict[str, Any]:
        """
        Trace provenance for runtime locality authority decisions.

        Returns:
            Dict[str, Any]: Provenance details including evidence sources and derivation chains.
        """
        provenance = {
            "evidence_sources": self.adapter.active_context.get("evidence_sources", []),
            "authority_derivation_chain": self.adapter.active_context.get("authority_chain", []),
            "runtime_confirmation_chain": self.adapter.active_context.get("runtime_confirmations", []),
        }

        # Ensure deterministic output
        for key in provenance:
            if isinstance(provenance[key], list):
                provenance[key] = sorted(set(provenance[key]))

        return provenance
