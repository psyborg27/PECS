from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from execution_graph.graph.workspace_graph import Graph, Node, NodeType
from evidence_correlation.engines.evidence_extractor import EvidenceExtractor
from evidence_correlation.models import (
    CorrelationResult,
    EvidenceBreakdown,
    EvidenceCluster,
    EvidenceContribution,
    EvidenceMatch,
)
from workspace_registry.models import WorkspaceRegistry


# Weights for each evidence source. All weights are positive and fixed.
# No single source dominates because every source is normalized separately.
_EVIDENCE_WEIGHTS: Dict[str, float] = {
    "package_name": 1.0,
    "folder_hierarchy": 0.9,
    "module_file_name": 0.9,
    "import_locality": 0.7,
    "export_locality": 0.6,
    "class_name": 0.8,
    "function_method_name": 0.7,
    "decorator": 0.5,
    "controller_ownership": 0.6,
    "runtime_ownership": 0.6,
    "ui_registration": 0.8,
    "execution_graph_locality": 0.5,
    "graph_topology": 0.4,
    "continuity_artifact": 0.5,
}

_IDENTITY_EVIDENCE_SOURCES = (
    "package_name",
    "folder_hierarchy",
    "module_file_name",
    "class_name",
    "function_method_name",
)

# Minimum cumulative score for a cluster to be returned.
_MIN_CLUSTER_SCORE = 0.01


class EvidenceCorrelator:
    """
    Deterministic architectural evidence correlation engine.

    Given a list of query terms, correlates them against deterministic
    workspace evidence and returns ranked Evidence Clusters.

    Not semantic search. Not feature discovery. Not projection generation.
    """

    def __init__(
        self,
        workspace_root: Path,
        graph: Graph,
        registry: Optional[WorkspaceRegistry] = None,
        locality_payload: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self.workspace_root = workspace_root
        self.graph = graph
        self.registry = registry
        self.locality_payload = locality_payload or {}
        self.extractor = EvidenceExtractor(
            workspace_root=workspace_root,
            graph=graph,
            registry=registry,
            locality_payload=locality_payload,
        )
        self._evidence: Optional[Dict[str, Dict[str, Set[str]]]] = None
        self._producer_index: Optional[
            Dict[Tuple[str, str, str], List[Node]]
        ] = None

    def build_index(self) -> None:
        """Build or rebuild the deterministic evidence index."""
        self._evidence = self.extractor.extract()
        self._producer_index = self._build_producer_index()

    def correlate(
        self,
        query_terms: List[str],
        max_clusters: int = 12,
    ) -> CorrelationResult:
        """
        Correlate query terms against evidence and return ranked clusters.
        """
        if self._evidence is None:
            self.build_index()

        normalized_terms = [self._normalize(term) for term in query_terms]

        node_scores: Dict[str, EvidenceBreakdown] = {}
        node_contributions: Dict[str, List[EvidenceContribution]] = {}
        for node_id, node_evidence in self._evidence.items():
            breakdown, contributions = self._score_node_with_provenance(
                node_id, node_evidence, normalized_terms
            )
            cumulative = self._weighted_sum(breakdown)
            if cumulative >= _MIN_CLUSTER_SCORE:
                node_scores[node_id] = breakdown
                node_contributions[node_id] = contributions

        # Group nodes into clusters by primary namespace/root package.
        clusters = self._build_clusters(node_scores, node_contributions)
        clusters.sort(
            key=lambda cluster: (
                -cluster.cumulative_correlation_score,
                cluster.primary_namespace,
            )
        )

        return CorrelationResult(
            query_terms=query_terms,
            clusters=clusters[:max_clusters],
            metadata={
                "workspace_root": str(self.workspace_root),
                "indexed_nodes": len(self._evidence),
                "matched_nodes": len(node_scores),
                "evidence_source_count": len(_EVIDENCE_WEIGHTS),
            },
        )

    def _score_node(
        self,
        node_evidence: Dict[str, Set[str]],
        query_terms: List[str],
    ) -> EvidenceBreakdown:
        breakdown, _ = self._score_node_with_provenance(
            "", node_evidence, query_terms
        )
        return breakdown

    def _score_node_with_provenance(
        self,
        node_id: str,
        node_evidence: Dict[str, Set[str]],
        query_terms: List[str],
    ) -> tuple:
        breakdown = EvidenceBreakdown()
        contributions: List[EvidenceContribution] = []
        node = self.graph.nodes.get(node_id)
        locality = self.locality_payload.get(node_id, {})
        incident_edges = self._incident_edges(node_id)
        source_file, class_name, method_name = self._node_locality(node_id)

        for source, weight in _EVIDENCE_WEIGHTS.items():
            terms = node_evidence.get(source, set())
            if not terms:
                continue

            normalized_values = sorted(
                (self._normalize(value), value) for value in terms
            )
            matched_terms = []
            evidence_matches: List[EvidenceMatch] = []
            for query_term in query_terms:
                matching_values = [
                    value
                    for normalized_value, value in normalized_values
                    if query_term in normalized_value
                ]
                if matching_values:
                    matched_terms.append(query_term)
                    for value in matching_values:
                        producer = self._producer_for_match(
                            node_id, source, value
                        )
                        producer_file, producer_class, producer_method = (
                            self._node_locality(producer.node_id)
                            if producer else ("", "", "")
                        )
                        evidence_matches.append(EvidenceMatch(
                            query_term=query_term,
                            normalized_term=query_term,
                            matched_value=value,
                            producer_node_id=(producer.node_id if producer else ""),
                            producer_source_file=producer_file,
                            producer_class_name=producer_class,
                            producer_method_name=producer_method,
                            producer_relation_edges=(
                                self._producer_relation_edges(
                                    node_id, producer.node_id
                                )
                                if producer else []
                            ),
                        ))

            matches = len(matched_terms)
            if matches:
                # Keep the source-local match fraction; weighting happens once
                # when the candidate relevance score is assembled.
                source_score = min(1.0, matches / len(query_terms))
                setattr(
                    breakdown,
                    source,
                    source_score,
                )
                if node_id:
                    contributions.append(
                        EvidenceContribution(
                            node_id=node_id,
                            evidence_source=source,
                            source_file=source_file,
                            class_name=class_name,
                            method_name=method_name,
                            correlation_contribution=source_score * weight,
                            matches=evidence_matches,
                            incident_edges=[dict(edge) for edge in incident_edges],
                        )
                    )

        return breakdown, contributions

    def _incident_edges(self, node_id: str) -> List[Dict[str, Any]]:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return []
        edge_ids = sorted(node.incoming_edges | node.outgoing_edges)
        return [
            self.graph.edges[edge_id].to_dict()
            for edge_id in edge_ids
            if edge_id in self.graph.edges
        ]

    def _node_locality(self, node_id: str) -> tuple:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return "", "", ""

        locality = self.locality_payload.get(node_id, {})
        source_file = node.source_file or str(locality.get("file", "") or "")
        class_name = ""
        method_name = ""
        if node.node_type == NodeType.CLASS:
            class_name = node.canonical_name or ""
        elif node.node_type == NodeType.METHOD:
            method_name = node.canonical_name or ""
            parent_id = node_id.rpartition(".")[0]
            parent = self.graph.nodes.get(parent_id)
            if parent is not None and parent.node_type == NodeType.CLASS:
                class_name = parent.canonical_name or ""
        elif node.node_type == NodeType.FUNCTION:
            method_name = node.canonical_name or ""

        return source_file, class_name, method_name

    def _producer_for_match(
        self,
        scored_node_id: str,
        evidence_source: str,
        matched_value: str,
    ) -> Optional[Node]:
        scored_file, _, _ = self._node_locality(scored_node_id)
        if not scored_file:
            return None

        if self._producer_index is None:
            self._producer_index = self._build_producer_index()
        candidates = self._producer_index.get((
            evidence_source,
            scored_file,
            self._normalize(matched_value),
        ), [])
        return candidates[0] if len(candidates) == 1 else None

    def _build_producer_index(self) -> Dict[Tuple[str, str, str], List[Node]]:
        index: Dict[Tuple[str, str, str], List[Node]] = {}
        general_sources = {
            source for source in _EVIDENCE_WEIGHTS
            if source not in {"class_name", "function_method_name"}
        }
        runtime_types = {
            NodeType.SIGNAL,
            NodeType.SLOT,
            NodeType.CALLBACK,
            NodeType.QACTION,
            NodeType.MENU,
            NodeType.TOOLBAR,
            NodeType.DIALOG,
            NodeType.VIEWER,
            NodeType.OVERLAY,
        }
        for candidate in self.graph.nodes.values():
            candidate_file, candidate_class, candidate_method = (
                self._node_locality(candidate.node_id)
            )
            if not candidate_file:
                continue
            body = candidate.node_id.removeprefix("PECS_ID:")
            aliases = {body, candidate.canonical_name}
            sources = set(general_sources)
            if candidate.node_type == NodeType.CLASS:
                aliases.add(candidate_class)
                sources.add("class_name")
            elif candidate.node_type in {NodeType.METHOD, NodeType.FUNCTION}:
                sources.add("function_method_name")
                if candidate_method:
                    aliases.add(candidate_method)
                    if candidate_class:
                        aliases.add(candidate_class + "." + candidate_method)
            elif candidate.node_type not in runtime_types:
                continue

            for source in sources:
                for alias in aliases:
                    if not alias:
                        continue
                    key = (source, candidate_file, self._normalize(alias))
                    index.setdefault(key, []).append(candidate)

        return index

    def _producer_relation_edges(
        self,
        scored_node_id: str,
        producer_node_id: str,
    ) -> List[Dict[str, Any]]:
        producer = self.graph.nodes.get(producer_node_id)
        if producer is None or producer_node_id == scored_node_id:
            return []
        edge_ids = sorted(producer.incoming_edges | producer.outgoing_edges)
        return [
            self.graph.edges[edge_id].to_dict()
            for edge_id in edge_ids
            if edge_id in self.graph.edges
            and {
                self.graph.edges[edge_id].source_node_id,
                self.graph.edges[edge_id].target_node_id,
            } == {scored_node_id, producer_node_id}
        ]

    def _weighted_sum(self, breakdown: EvidenceBreakdown) -> float:
        identity_score = max(
            (
                getattr(breakdown, source, 0.0) * _EVIDENCE_WEIGHTS[source]
                for source in _IDENTITY_EVIDENCE_SOURCES
            ),
            default=0.0,
        )
        distinct_sources = set(_EVIDENCE_WEIGHTS) - set(_IDENTITY_EVIDENCE_SOURCES)
        total = identity_score + sum(
            getattr(breakdown, source, 0.0) * _EVIDENCE_WEIGHTS[source]
            for source in distinct_sources
        )
        effective_weights = max(_EVIDENCE_WEIGHTS[s] for s in _IDENTITY_EVIDENCE_SOURCES)
        effective_weights += sum(_EVIDENCE_WEIGHTS[s] for s in distinct_sources)
        return total / effective_weights

    def _build_clusters(
        self,
        node_scores: Dict[str, EvidenceBreakdown],
        node_contributions: Optional[Dict[str, List[EvidenceContribution]]] = None,
    ) -> List[EvidenceCluster]:
        # Group by root package (first segment of PECS id).
        groups: Dict[str, List[str]] = {}
        for node_id in node_scores:
            root = self._root_package(node_id)
            groups.setdefault(root, []).append(node_id)

        clusters: List[EvidenceCluster] = []
        for root_package, node_ids in sorted(groups.items()):
            cluster = self._cluster_from_nodes(
                root_package, node_ids, node_scores, node_contributions or {}
            )
            clusters.append(cluster)

        return clusters

    def _cluster_from_nodes(
        self,
        root_package: str,
        node_ids: List[str],
        node_scores: Dict[str, EvidenceBreakdown],
        node_contributions: Optional[Dict[str, List[EvidenceContribution]]] = None,
    ) -> EvidenceCluster:
        primary_namespace = root_package
        participating_files: Set[str] = set()
        imports: Set[str] = set()
        exports: Set[str] = set()
        classes: Set[str] = set()
        methods_functions: Set[str] = set()
        runtime_nodes: Set[str] = set()
        ownership_nodes: Set[str] = set()
        graph_nodes: Set[str] = set()
        aggregated = EvidenceBreakdown()
        evidence_contributions: List[EvidenceContribution] = []
        incident_edges_by_node: Dict[str, List[Dict[str, Any]]] = {}
        node_contributions = node_contributions or {}

        for node_id in node_ids:
            node = self.graph.nodes.get(node_id)
            if node is None:
                continue

            graph_nodes.add(node_id)
            breakdown = node_scores[node_id]
            self._aggregate_breakdown(aggregated, breakdown)
            evidence_contributions.extend(node_contributions.get(node_id, []))
            node_edges = self._incident_edges(node_id)
            if node_edges:
                incident_edges_by_node[node_id] = node_edges

            if node.source_file:
                participating_files.add(node.source_file)
            if node.class_name:
                classes.add(node.class_name)
            if node.method_name:
                methods_functions.add(node.method_name)

            if node.node_type in {
                NodeType.QACTION,
                NodeType.MENU,
                NodeType.TOOLBAR,
                NodeType.DIALOG,
                NodeType.VIEWER,
                NodeType.OVERLAY,
                NodeType.SIGNAL,
                NodeType.SLOT,
                NodeType.CALLBACK,
            }:
                runtime_nodes.add(node_id)
                ownership_nodes.add(node_id)

        # Aggregate imports/exports from cluster member outgoing/incoming edges.
        for node_id in node_ids:
            node = self.graph.nodes.get(node_id)
            if node is None:
                continue
            for edge_id in node.outgoing_edges:
                edge = self.graph.edges.get(edge_id)
                if edge and edge.target_node_id not in graph_nodes:
                    imports.add(edge.target_node_id)
            for edge_id in node.incoming_edges:
                edge = self.graph.edges.get(edge_id)
                if edge and edge.source_node_id not in graph_nodes:
                    exports.add(edge.source_node_id)

        cumulative = self._weighted_sum(aggregated)
        cluster_id = self._cluster_id(root_package, sorted(graph_nodes))

        return EvidenceCluster(
            cluster_id=cluster_id,
            primary_namespace=primary_namespace,
            root_package=root_package,
            participating_files=sorted(participating_files),
            imports=sorted(imports),
            exports=sorted(exports),
            classes=sorted(classes),
            methods_functions=sorted(methods_functions),
            runtime_nodes=sorted(runtime_nodes),
            ownership_nodes=sorted(ownership_nodes),
            graph_nodes=sorted(graph_nodes),
            evidence_breakdown=aggregated,
            evidence_contributions=sorted(
                evidence_contributions,
                key=lambda item: (item.node_id, item.evidence_source),
            ),
            incident_edges_by_node=incident_edges_by_node,
            node_correlation_scores={
                node_id: round(self._weighted_sum(node_scores[node_id]), 6)
                for node_id in sorted(graph_nodes)
                if node_id in node_scores
            },
            cumulative_correlation_score=cumulative,
            metadata={"node_count": len(graph_nodes)},
        )

    def _aggregate_breakdown(
        self,
        target: EvidenceBreakdown,
        source: EvidenceBreakdown,
    ) -> None:
        for field_name in _EVIDENCE_WEIGHTS.keys():
            current = getattr(target, field_name, 0.0)
            addition = getattr(source, field_name, 0.0)
            setattr(target, field_name, max(current, addition))

    def _root_package(self, node_id: str) -> str:
        body = node_id[len("PECS_ID:") :] if node_id.startswith("PECS_ID:") else node_id
        parts = body.split(".")
        return parts[0] if parts else node_id

    def _normalize(self, term: str) -> str:
        return term.lower().strip().replace("_", "").replace("-", "")

    def _cluster_id(
        self,
        root_package: str,
        node_ids: List[str],
    ) -> str:
        payload = root_package + "|" + "|".join(node_ids)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        return f"ec-{root_package}-{digest}"


def _tanh_scale(value: float, scale: float = 1.0) -> float:
    """Optional deterministic non-linearity."""
    return math.tanh(value / scale)
