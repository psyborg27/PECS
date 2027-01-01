"""Shared diagnostic explanation, distinct from projection acceptance."""
from __future__ import annotations
import json
from pathlib import Path

from pecs_pro.secure_fs import (
    ManagedArtifactReadError,
    managed_artifact_max_bytes,
    read_workspace_artifact,
)


def _load_json(workspace_root: Path, relative: str, default):
    artifact = f".pecs/{relative.replace(chr(92), '/') }"
    try:
        raw, metadata = read_workspace_artifact(
            workspace_root, artifact,
            max_bytes=managed_artifact_max_bytes(artifact),
        )
    except ManagedArtifactReadError as exc:
        state = "missing" if exc.reason == "artifact_missing" else "unavailable"
        return default, {"state": state, "reason": exc.reason}
    try:
        return json.loads(raw), {"state": "loaded", "mtime_ns": metadata.st_mtime_ns}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return default, {"state": "invalid", "reason": "malformed_json"}


def explain_query(workspace_root: Path, query: str) -> dict:
    from pecs_query.query_parser import QueryParser

    parse_result = QueryParser.parse(query)
    query_terms = parse_result.terms

    locality, locality_status = _load_json(workspace_root, "locality_index.json", {})
    topology, topology_status = _load_json(workspace_root, "topology_compact.json", {})

    explanation = {
        "query": query,
        "parsed_terms": query_terms,
        "sections": dict(parse_result.sections),
        "semantic_hints": dict(parse_result.semantic_hints),
        "semantic_matches": {},
        "locality_matches": [],
        "locality_match_count": 0,
        "topology_matches": [],
        "topology_match_count": 0,
        "graph_seed_nodes": [],
        "excluded_targets": [],
        "confidence": 0.0,
        "artifact_states": {
            "locality_index": locality_status,
            "topology": topology_status,
        },
    }

    # Find matches in locality payload
    if isinstance(locality, dict):
        for pecs_id, meta in sorted(locality.items()):
            if not isinstance(meta, dict):
                continue
            text = (pecs_id + " " + str(meta)).lower()
            matching = [t for t in query_terms if t in text]
            if matching:
                explanation["locality_matches"].append({
                    "id": pecs_id,
                    "matched_terms": matching,
                    "file": meta.get("file", ""),
                    "zone": meta.get("runtime_zone", ""),
                })

    # Find matches in topology edges
    if isinstance(topology, dict):
        for edge in topology.get("edges", []):
            if not isinstance(edge, dict):
                continue
            text = (str(edge.get("from", "")) + " " + str(edge.get("to", ""))).lower()
            matching = [t for t in query_terms if t in text]
            if matching:
                explanation["topology_matches"].append({
                    "from": edge.get("from", ""),
                    "to": edge.get("to", ""),
                    "type": edge.get("type", ""),
                    "matched_terms": matching,
                })

    # Excluded analysis
    explanation["locality_match_count"] = len(explanation["locality_matches"])
    explanation["topology_match_count"] = len(explanation["topology_matches"])
    visited_ids = set(m["id"] for m in explanation["locality_matches"])
    if isinstance(locality, dict):
        for pecs_id, meta in locality.items():
            if not isinstance(meta, dict):
                continue
            if pecs_id not in visited_ids:
                text = pecs_id.lower()
                partial = [t for t in query_terms if any(
                    c in text for c in t[:3]
                )]
                if partial:
                    explanation["excluded_targets"].append({
                        "id": pecs_id,
                        "reason": "term match too weak",
                        "partial_terms": partial,
                    })

    matches = explanation["locality_match_count"]
    topo = explanation["topology_match_count"]
    explanation["confidence"] = min(
        1.0,
        matches / max(1, len(query_terms)) * 0.5
        + topo / max(1, len(query_terms)) * 0.3
    )

    return explanation
