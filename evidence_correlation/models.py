from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set


@dataclass
class EvidenceMatch:
    """One query-term match against a value in an evidence source."""

    query_term: str
    normalized_term: str
    matched_value: str
    match_kind: str = "normalized_substring"
    producer_node_id: str = ""
    producer_source_file: str = ""
    producer_class_name: str = ""
    producer_method_name: str = ""
    producer_relation_edges: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_term": self.query_term,
            "normalized_term": self.normalized_term,
            "matched_value": self.matched_value,
            "match_kind": self.match_kind,
            "producer_node_id": self.producer_node_id or None,
            "producer_source_file": self.producer_source_file or None,
            "producer_class_name": self.producer_class_name or None,
            "producer_method_name": self.producer_method_name or None,
            "producer_relation_edges": [
                dict(edge) for edge in self.producer_relation_edges
            ],
        }


@dataclass
class EvidenceContribution:
    """Correlation evidence attributed to one concrete graph object."""

    node_id: str
    evidence_source: str
    source_file: str = ""
    class_name: str = ""
    method_name: str = ""
    correlation_contribution: float = 0.0
    matches: List[EvidenceMatch] = field(default_factory=list)
    incident_edges: List[Dict[str, Any]] = field(default_factory=list)
    selected_path_edge_ids: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "evidence_source": self.evidence_source,
            "source_file": self.source_file,
            "class_name": self.class_name,
            "method_name": self.method_name,
            "correlation_contribution": self.correlation_contribution,
            "matches": [match.to_dict() for match in self.matches],
            "incident_edges": [dict(edge) for edge in self.incident_edges],
            "selected_path_edge_ids": (
                sorted(self.selected_path_edge_ids)
                if self.selected_path_edge_ids is not None else None
            ),
        }


@dataclass
class EvidenceBreakdown:
    """
    Correlation contribution from each deterministic evidence source.

    Scores are normalized per source before the weighted combination.
    """

    package_name: float = 0.0
    folder_hierarchy: float = 0.0
    module_file_name: float = 0.0
    import_locality: float = 0.0
    export_locality: float = 0.0
    class_name: float = 0.0
    function_method_name: float = 0.0
    decorator: float = 0.0
    controller_ownership: float = 0.0
    runtime_ownership: float = 0.0
    ui_registration: float = 0.0
    execution_graph_locality: float = 0.0
    graph_topology: float = 0.0
    continuity_artifact: float = 0.0

    def to_dict(self) -> Dict[str, float]:
        return {
            "package_name": self.package_name,
            "folder_hierarchy": self.folder_hierarchy,
            "module_file_name": self.module_file_name,
            "import_locality": self.import_locality,
            "export_locality": self.export_locality,
            "class_name": self.class_name,
            "function_method_name": self.function_method_name,
            "decorator": self.decorator,
            "controller_ownership": self.controller_ownership,
            "runtime_ownership": self.runtime_ownership,
            "ui_registration": self.ui_registration,
            "execution_graph_locality": self.execution_graph_locality,
            "graph_topology": self.graph_topology,
            "continuity_artifact": self.continuity_artifact,
        }


@dataclass
class EvidenceCluster:
    """
    A ranked cluster of deterministic architectural evidence correlated
    against a set of query terms.
    """

    cluster_id: str
    primary_namespace: str
    root_package: str
    participating_files: List[str] = field(default_factory=list)
    imports: List[str] = field(default_factory=list)
    exports: List[str] = field(default_factory=list)
    classes: List[str] = field(default_factory=list)
    methods_functions: List[str] = field(default_factory=list)
    runtime_nodes: List[str] = field(default_factory=list)
    ownership_nodes: List[str] = field(default_factory=list)
    graph_nodes: List[str] = field(default_factory=list)
    evidence_breakdown: EvidenceBreakdown = field(
        default_factory=EvidenceBreakdown
    )
    evidence_contributions: List[EvidenceContribution] = field(default_factory=list)
    incident_edges_by_node: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    node_correlation_scores: Dict[str, float] = field(default_factory=dict)
    cumulative_correlation_score: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "primary_namespace": self.primary_namespace,
            "root_package": self.root_package,
            "participating_files": sorted(self.participating_files),
            "imports": sorted(self.imports),
            "exports": sorted(self.exports),
            "classes": sorted(self.classes),
            "methods_functions": sorted(self.methods_functions),
            "runtime_nodes": sorted(self.runtime_nodes),
            "ownership_nodes": sorted(self.ownership_nodes),
            "graph_nodes": sorted(self.graph_nodes),
            "evidence_breakdown": self.evidence_breakdown.to_dict(),
            "evidence_contributions": [
                contribution.to_dict() for contribution in self.evidence_contributions
            ],
            "incident_edges_by_node": {
                node_id: [dict(edge) for edge in edges]
                for node_id, edges in sorted(self.incident_edges_by_node.items())
            },
            "node_correlation_scores": dict(sorted(self.node_correlation_scores.items())),
            "cumulative_correlation_score": self.cumulative_correlation_score,
            "metadata": self.metadata,
        }


@dataclass
class CorrelationResult:
    """Top-level result returned by the Evidence Correlation Engine."""

    query_terms: List[str]
    clusters: List[EvidenceCluster]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_terms": sorted(self.query_terms),
            "cluster_count": len(self.clusters),
            "clusters": [cluster.to_dict() for cluster in self.clusters],
            "metadata": self.metadata,
        }
