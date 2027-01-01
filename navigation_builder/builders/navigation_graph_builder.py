from __future__ import annotations

import ast
import hashlib
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from execution_graph.graph.workspace_graph import Graph, NodeType
from execution_graph.queries.continuity_path_query import ContinuityPathQuery
from evidence_correlation.models import EvidenceCluster
from navigation_builder.line_range_resolver import LineRangeResolver
from navigation_builder.models import (
    LineRange,
    NavigationEdge,
    NavigationGraph,
    NavigationNode,
)
from workspace_registry.models import WorkspaceRegistry


_PROJECTED_MATCH_LIMIT = 1
_PROJECTED_RELATION_EDGE_LIMIT = 1
_PROJECTED_INCIDENT_EDGE_LIMIT = 2
_MAX_CANDIDATE_PRODUCER_ANCHORS = 3
_MAX_WIRING_INTERMEDIATE_NODES = 6
_MAX_WIRING_EXPLORED_NODES = 128
_MAX_WIRING_EXAMINED_EDGES = 512
_MAX_UPSTREAM_CALLERS_PER_ROUTE = 2
_MAX_UPSTREAM_EXTENSION_DEPTH = 2


def _compact_relation_edge(edge: Dict[str, Any], include_endpoints: bool = True) -> Dict[str, Any]:
    """Keep identity and verification state; omit bulky edge metadata payloads."""
    fields = ["edge_id", "edge_type", "direction", "confidence"]
    if include_endpoints:
        fields.extend(("source_node_id", "target_node_id", "execution_zone",
                       "runtime_verified", "ownership_verified", "dispatch_verified",
                       "propagation_verified"))
    return {key: edge[key] for key in fields if key in edge}


class NavigationGraphBuilder:
    """
    Build a deterministic, bounded Navigation Graph from ranked Evidence
    Clusters.

    Current line ranges are resolved immediately before projection and are
    never persisted.
    """

    def __init__(
        self,
        workspace_root: Path,
        graph: Graph,
        max_nodes: int = 40,
        max_depth: int = 2,
        registry: Optional[WorkspaceRegistry] = None,
        artifact_provenance: Optional[Dict[str, Dict[str, Any]]] = None,
        source_symbol_index: Optional[Any] = None,
        *,
        cache_path_provenance: bool = False,
        preferred_route_callers: Optional[set[str]] = None,
    ) -> None:
        self.workspace_root = workspace_root
        self.graph = graph
        self.max_nodes = max_nodes
        self.max_depth = max_depth
        self.registry = registry
        self.artifact_provenance = artifact_provenance or {}
        self.source_symbol_index = source_symbol_index
        self.line_resolver = LineRangeResolver(workspace_root)
        self._source_snapshots = {}
        self._preferred_route_callers = preferred_route_callers or set()
        # Only builders scoped to one immutable graph and consultation use this.
        self._path_provenance_cache: Optional[Dict[str, Dict[str, Any]]] = (
            {} if cache_path_provenance else None
        )
        # Sparse AST edges can be checked many times while candidate wiring is
        # materialized. Keep parsed, hash-bound verifier contexts for this
        # builder only so the same large source file is parsed once per query.
        self._local_call_source_cache: "OrderedDict[tuple[str, str], Dict[str, Any]]" = OrderedDict()
        self._object_index: Optional[Dict[str, List[str]]] = None
        self._classes_by_file: Dict[str, List[str]] = {}

    def _own_object(self, node: Any) -> tuple:
        """Return this graph node's declared physical code-object locality."""
        if node.node_type == NodeType.CLASS:
            return node.canonical_name or "", ""
        if node.node_type == NodeType.METHOD:
            parent_id = node.node_id.rpartition(".")[0]
            parent = self.graph.nodes.get(parent_id)
            class_name = (
                parent.canonical_name or ""
                if parent is not None and parent.node_type == NodeType.CLASS
                else ""
            )
            return class_name, node.canonical_name or ""
        if node.node_type == NodeType.FUNCTION:
            return "", node.canonical_name or ""
        return "", ""

    @staticmethod
    def _object_name(class_name: str, method_name: str) -> str:
        if class_name and method_name:
            return f"{class_name}.{method_name}"
        return class_name or method_name or ""

    def build(
        self,
        clusters: List[EvidenceCluster],
        query_terms: Optional[List[str]] = None,
        identity_anchors: Optional[Set[str]] = None,
    ) -> NavigationGraph:
        """
        Build a Navigation Graph from the provided Evidence Clusters.

        Projection boundary is determined by the cluster nodes plus graph
        locality expansion up to max_nodes/max_depth.

        ``identity_anchors`` are normalized identities that the query resolved
        authoritatively.  They only order nodes within an already-selected
        file, so a known class/method locality is not displaced by a broader
        module representative of the same file.
        """
        nav_graph = NavigationGraph(
            query_terms=query_terms or [],
            metadata={
                "workspace_root": str(self.workspace_root),
                "max_nodes": self.max_nodes,
                "max_depth": self.max_depth,
            },
        )

        from pecs_query.evidence_contract import (
            identity as token_identity,
            locality_identity,
        )
        scores = {node_id: score for cluster in clusters
                  for node_id, score in cluster.node_correlation_scores.items()}
        candidates = {node_id for cluster in clusters for node_id in cluster.graph_nodes
                      if node_id in self.graph.nodes}
        exact = {locality_identity(t) for t in (query_terms or [])}
        anchors = {token_identity(a) for a in (identity_anchors or set()) if token_identity(a)}

        def is_anchor(node_id):
            """True when this node *is* an authoritatively resolved identity.

            Only the node's own object name counts, plus the module name for a
            module node — a method must not become an anchor merely because it
            lives inside a class the query named.
            """
            node = self.graph.nodes[node_id]
            names = [node.node_id.rsplit('.', 1)[-1]]
            if node.node_type == NodeType.MODULE:
                names.append(Path(node.source_file).stem if node.source_file else "")
            return any(token_identity(name) in anchors for name in names if name)

        def specificity(node):
            """Lower is more specific, using only the node's own declared object."""
            own_class, own_method = self._own_object(node)
            if own_method:
                return 0
            if own_class:
                return 1
            return 2

        def priority(node_id):
            node = self.graph.nodes[node_id]
            anchor = is_anchor(node_id)
            exact_hit = (locality_identity(node.source_file or '') in exact
                         or locality_identity(node_id) in exact)
            return (0 if anchor else 1, specificity(node) if anchor else 0,
                    -int(exact_hit), -scores.get(node_id, 0.0), node_id)

        # Keep each supported declared locality. A file/container stands in only
        # when no supported class, function, or method represents that file.
        by_file: Dict[str, List[str]] = {}
        for node_id in sorted(candidates):
            by_file.setdefault(self.graph.nodes[node_id].source_file or node_id, []).append(node_id)

        def locality_key(node_id: str) -> tuple:
            node = self.graph.nodes[node_id]
            own_class, own_method = self._own_object(node)
            return (node.source_file or node_id, own_class, own_method)

        representatives: Set[str] = set()
        for node_ids in by_file.values():
            supported_objects: Dict[tuple, List[str]] = {}
            containers: List[str] = []
            for node_id in node_ids:
                node = self.graph.nodes[node_id]
                object_key = locality_key(node_id)
                if object_key[1] or object_key[2]:
                    if scores.get(node_id, 0.0) > 0.0:
                        supported_objects.setdefault(object_key, []).append(node_id)
                else:
                    containers.append(node_id)

            if supported_objects:
                for duplicates in supported_objects.values():
                    representatives.add(min(
                        duplicates,
                        key=lambda node_id: (-int(is_anchor(node_id)),
                                             -scores.get(node_id, 0.0), node_id),
                    ))
            elif containers:
                representatives.add(min(
                    containers,
                    key=lambda node_id: (-int(is_anchor(node_id)),
                                         -scores.get(node_id, 0.0), node_id),
                ))

        unique = sorted(representatives, key=priority)
        seed_ids = set(unique[:self.max_nodes])
        selected_ids = self._expand_boundary(seed_ids)
        represented_files = {
            self.graph.nodes[node_id].source_file
            for node_id in selected_ids
            if node_id in self.graph.nodes
            and scores.get(node_id, 0.0) > 0.0
            and any(self._own_object(self.graph.nodes[node_id]))
        }
        selected_ids = {
            node_id for node_id in selected_ids
            if node_id not in self.graph.nodes
            or any(self._own_object(self.graph.nodes[node_id]))
            or self.graph.nodes[node_id].source_file not in represented_files
        }
        nav_graph.metadata['seed_ids'] = sorted(seed_ids, key=priority)
        nav_graph.metadata['omitted_seed_ids'] = unique[self.max_nodes:]
        node_correlation_scores = scores
        clusters_by_node: Dict[str, List[EvidenceCluster]] = {}
        for cluster in clusters:
            for member_id in cluster.graph_nodes:
                if member_id in self.graph.nodes:
                    clusters_by_node.setdefault(member_id, []).append(cluster)
        for node_id in sorted(selected_ids):
            graph_node = self.graph.nodes.get(node_id)
            if graph_node is None:
                continue
            nav_node = self._build_navigation_node(
                graph_node,
                correlation_score=node_correlation_scores.get(node_id),
                query_terms=query_terms,
            )
            envelope = self._candidate_bound_evidence(
                node_id,
                clusters_by_node.get(node_id, []),
                query_terms or [],
            )
            if envelope is not None:
                envelope["registry_context"] = self._registry_context(node_id)
                self._enrich_contribution_provenance(envelope, node_id)
                wiring, wiring_summary = self._candidate_wiring(
                    node_id, clusters_by_node.get(node_id, [])
                )
                envelope["candidate_wiring"] = wiring
                envelope["candidate_wiring_summary"] = wiring_summary
                routed_edge_ids = {
                    edge.get("edge_id")
                    for route in wiring.get("paths", [])
                    if route.get("state") == "available_static_possible_wiring"
                    for edge in route.get("edges", [])
                    if isinstance(edge, dict) and edge.get("edge_id")
                }
                if routed_edge_ids:
                    existing_path = envelope.get("candidate_bound_path")
                    existing_ids = (
                        existing_path if isinstance(existing_path, list) else []
                    )
                    envelope["candidate_bound_path"] = sorted(
                        {str(edge_id) for edge_id in existing_ids if edge_id}
                        | {str(edge_id) for edge_id in routed_edge_ids}
                    )
                nav_node.metadata["candidate_bound_evidence"] = envelope
            nav_graph.register_node(nav_node)

        # Create navigation edges for relationships between selected nodes.
        for edge in self.graph.edges.values():
            if (
                edge.source_node_id in selected_ids
                and edge.target_node_id in selected_ids
                and edge.source_node_id in self.graph.nodes
                and edge.target_node_id in self.graph.nodes
            ):
                nav_edge = NavigationEdge(
                    edge_id=edge.edge_id,
                    source_id=edge.source_node_id,
                    target_id=edge.target_node_id,
                    edge_type=edge.edge_type.value,
                    metadata={"execution_zone": edge.execution_zone},
                )
                nav_graph.register_edge(nav_edge)

        # Wire parent/child relationships.
        self._wire_parent_child(nav_graph)

        return nav_graph

    @staticmethod
    def _candidate_bound_evidence(
        node_id: str,
        clusters: List[EvidenceCluster],
        query_terms: List[str],
    ) -> Optional[Dict[str, Any]]:
        """Candidate-bound evidence inherited from the clusters that selected this node.

        This is propagation only: every field is copied from cluster evidence
        that already exists upstream.  Contributions are attributed strictly to
        the node that produced them — a node never inherits evidence from
        another node merely because they share a cluster, file, or namespace.
        Nodes with no selected-cluster provenance (locality expansion) get
        ``None`` rather than fabricated evidence.  Unmatched parsed terms and
        unavailable evidence categories are diagnostic only; they are never
        negative evidence.
        """
        if not clusters:
            return None
        matched_terms: Set[str] = set()
        path_edge_ids: Set[str] = set()
        cluster_blocks: List[Dict[str, Any]] = []
        for cluster in clusters:
            # Duck-typed clusters (e.g. test stubs) may lack provenance fields;
            # missing evidence is propagated as absent, never fabricated.  A
            # cluster without an identity cannot be attributed at all.
            cluster_id = getattr(cluster, "cluster_id", None)
            if cluster_id is None:
                continue
            cluster_contributions = getattr(cluster, "evidence_contributions", ()) or ()
            incident_edges_by_node = getattr(cluster, "incident_edges_by_node", {}) or {}
            node_scores = getattr(cluster, "node_correlation_scores", {}) or {}
            contributions = []
            for contribution in cluster_contributions:
                if contribution.node_id != node_id:
                    continue
                all_matches = [match.to_dict() for match in contribution.matches]
                compact_matches = []
                for match in all_matches:
                    relation_edges = match.get("producer_relation_edges", [])
                    entry = {
                        "query_term": match.get("query_term", ""),
                        "matched_value": match.get("matched_value", ""),
                    }
                    # Empty/zero relation facts carry no evidence.  Omit them
                    # rather than serializing "no edges" four different ways;
                    # a non-empty population still reports count/truncation.
                    if match.get("producer_node_id"):
                        entry["producer_node_id"] = match["producer_node_id"]
                    if relation_edges:
                        entry["producer_relation_edge_count"] = len(relation_edges)
                        entry["producer_relation_edges_truncated"] = (
                            len(relation_edges) > _PROJECTED_RELATION_EDGE_LIMIT
                        )
                        entry["producer_relation_edges"] = [
                            {
                                key: edge[key] for key in ("edge_id", "edge_type")
                                if key in edge
                            }
                            for edge in relation_edges[:_PROJECTED_RELATION_EDGE_LIMIT]
                            if isinstance(edge, dict)
                        ]
                    compact_matches.append(entry)
                # Match evidence is already deterministically ordered upstream.
                # Keep a small auditable sample per source; counts and the
                # candidate-local query terms below make omissions explicit.
                projected_matches = compact_matches[:_PROJECTED_MATCH_LIMIT]
                contributions.append({
                    "evidence_source": contribution.evidence_source,
                    "correlation_contribution": contribution.correlation_contribution,
                    "match_count": len(all_matches),
                    "matches_truncated": len(all_matches) > len(projected_matches),
                    "matches": projected_matches,
                    "selected_path_edge_ids": (
                        sorted(contribution.selected_path_edge_ids)
                        if contribution.selected_path_edge_ids is not None else None
                    ),
                })
                matched_terms.update(
                    match.query_term for match in contribution.matches
                )
                if contribution.selected_path_edge_ids:
                    path_edge_ids.update(contribution.selected_path_edge_ids)
            contributions.sort(key=lambda item: item["evidence_source"])
            incident_edges = [
                dict(edge)
                for edge in incident_edges_by_node.get(node_id, [])
                if isinstance(edge, dict)
            ]
            cluster_blocks.append({
                "cluster_id": cluster_id,
                "node_correlation_score": node_scores.get(node_id),
                "contributions": contributions,
                "incident_edge_count": len(incident_edges),
                "incident_edges_truncated": len(incident_edges) > _PROJECTED_INCIDENT_EDGE_LIMIT,
                "incident_edges": [
                    _compact_relation_edge(edge)
                    for edge in incident_edges[:_PROJECTED_INCIDENT_EDGE_LIMIT]
                ],
            })
        if not cluster_blocks:
            return None
        parsed_terms = set(query_terms or [])
        return {
            "candidate_node_id": node_id,
            "clusters": cluster_blocks,
            "matched_query_terms": sorted(parsed_terms & matched_terms),
            "unmatched_query_terms": sorted(parsed_terms - matched_terms)[:16],
            "unmatched_query_term_count": len(parsed_terms - matched_terms),
            "unmatched_query_terms_truncated": len(parsed_terms - matched_terms) > 16,
            "candidate_bound_path": (
                sorted(path_edge_ids) if path_edge_ids else "unavailable"
            ),
            "optional_evidence": {
                "runtime": "unknown",
                "history": "unknown",
            },
        }

    @staticmethod
    def _compact_path_edge(edge: Dict[str, Any]) -> Dict[str, Any]:
        """Keep the graph citation and a bounded provenance sample per edge."""
        fields = (
            "edge_id", "source_node_id", "target_node_id", "edge_type",
            "direction", "confidence", "runtime_verified", "dispatch_verified",
            "propagation_verified", "ownership_verified", "execution_zone",
        )
        compact = {key: edge[key] for key in fields if key in edge}
        metadata = edge.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("line"), int):
            compact["callsite_line"] = metadata["line"]
        if isinstance(metadata, dict):
            compact_metadata: Dict[str, Any] = {}
            for key in sorted(metadata)[:8]:
                value = metadata[key]
                if isinstance(value, str):
                    compact_metadata[str(key)] = value[:160]
                elif value is None or isinstance(value, (bool, int, float)):
                    compact_metadata[str(key)] = value
                elif isinstance(value, (list, tuple)):
                    compact_metadata[str(key)] = [
                        item[:160] if isinstance(item, str) else item
                        for item in value[:4]
                        if item is None or isinstance(item, (str, bool, int, float))
                    ]
            supporting_import_line = metadata.get("supporting_import_line")
            if isinstance(supporting_import_line, int) and supporting_import_line > 0:
                compact_metadata["supporting_import_line"] = supporting_import_line
            compact["metadata"] = compact_metadata
            compact["metadata_field_count"] = len(metadata)
            compact["metadata_truncated"] = len(metadata) > len(compact_metadata)
        return compact

    @staticmethod
    def _producer_anchors(node_id: str, clusters: List[EvidenceCluster]) -> List[str]:
        anchors: Set[str] = set()
        for cluster in clusters:
            for contribution in getattr(cluster, "evidence_contributions", ()) or ():
                if getattr(contribution, "node_id", None) != node_id:
                    continue
                for match in getattr(contribution, "matches", ()) or ():
                    producer_id = str(getattr(match, "producer_node_id", "") or "")
                    if producer_id:
                        anchors.add(producer_id)
        return sorted(anchors)

    def _path_source_provenance(self, node_id: str) -> Dict[str, Any]:
        cache = self._path_provenance_cache
        if cache is None:
            return self._build_path_source_provenance(node_id)
        if node_id not in cache:
            cache[node_id] = self._build_path_source_provenance(node_id)
        return dict(cache[node_id])

    def _build_path_source_provenance(self, node_id: str) -> Dict[str, Any]:
        provenance = self._source_object_provenance(node_id)
        node = self.graph.nodes.get(node_id)
        graph_hash = (
            node.metadata.get("graph_source_sha256")
            if node is not None and isinstance(node.metadata, dict)
            else None
        )
        current_hash = provenance.get("current_source_sha256")
        source_range = provenance.get("source_range")
        if not provenance.get("source_file") or not current_hash:
            state = "unavailable_source_hash"
        elif not graph_hash:
            state = "unavailable_graph_source_hash"
        elif current_hash != graph_hash:
            state = "stale_source_differs_from_graph"
        elif not isinstance(source_range, dict):
            state = "unavailable_current_symbol_range"
        else:
            state = "verified_current_graph_source"
        from pecs_query.evidence_contract import contained_relative_path

        relative = contained_relative_path(self.workspace_root, provenance.get("source_file"))
        return {
            "node_id": node_id,
            "workspace_root": str(self.workspace_root.resolve()),
            "source_relative_path": relative or None,
            "source_file": provenance.get("source_file"),
            "class_name": provenance.get("class_name"),
            "method_name": provenance.get("method_name"),
            "source_range": source_range,
            "source_binding": self._source_binding_for_node(node_id),
            "current_source_sha256": current_hash,
            "graph_source_sha256": graph_hash,
            "source_currentness": state,
            "source_pointer": (
                {
                    "node_id": node_id,
                    "workspace_root": str(self.workspace_root.resolve()),
                    "source_relative_path": relative or None,
                    "file": provenance.get("source_file"),
                    "line_range": source_range,
                    "source_sha256": current_hash,
                    "graph_source_sha256": graph_hash,
                }
                if provenance.get("source_file") and source_range and current_hash
                else None
            ),
        }

    def _verified_upstream_extensions(self, path_record: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Extend a current candidate-bound route through bounded exact callers.

        Each extension starts at the existing route source's actual incoming
        callable edge. The existing producer anchor remains inside the path;
        no unrelated graph node is used as a new seed.
        """
        if path_record.get("state") != "available_static_possible_wiring":
            return []
        node_ids = list(path_record.get("node_ids") or [])
        edge_records = list(path_record.get("edges") or [])
        if not node_ids or not edge_records:
            return []
        base_provenance = list(path_record.get("nodes") or [])
        if len(base_provenance) != len(node_ids):
            return []

        def raw_edge_is_current(edge: Any, source_id: str, target_id: str) -> bool:
            if (edge is None or edge.source_node_id != source_id
                    or edge.target_node_id != target_id
                    or edge.direction.value != "directed"
                    or edge.edge_type.value not in {
                        "method_call", "signal_slot", "callback_execution",
                        "signal_dispatch", "callback_dispatch", "dialog_launch",
                        "subprocess_launch", "execution_chain", "dispatch_chain",
                        "viewer_propagation", "overlay_propagation",
                    }):
                return False
            metadata = edge.metadata if isinstance(edge.metadata, dict) else {}
            source = self._path_source_provenance(source_id)
            target = self._path_source_provenance(target_id)
            source_file = str(source.get("source_relative_path") or "")
            target_file = str(target.get("source_relative_path") or "")
            local_ast_edge = (
                metadata.get("derivation") == "ast_local_function_call"
                and bool(source_file)
                and source_file == target_file
            )
            callsite_file = str(
                metadata.get("callsite_file") or metadata.get("source_file")
                or (source_file if local_ast_edge else "")
            )
            line = metadata.get("callsite_line", metadata.get("line"))
            source_hash = (
                metadata.get("callsite_source_sha256") or metadata.get("source_sha256")
                or (source.get("current_source_sha256") if local_ast_edge else None)
            )
            target_hash = metadata.get("target_sha256") or (
                target.get("current_source_sha256") if local_ast_edge else None
            )
            if local_ast_edge and not self._current_source_contains_local_call(
                source_id, target_id, line,
                source.get("current_source_sha256"),
                target.get("current_source_sha256"),
            ):
                return False
            return bool(
                source.get("source_currentness") == "verified_current_graph_source"
                and target.get("source_currentness") == "verified_current_graph_source"
                and source_file and callsite_file.replace("\\", "/") == source_file
                and isinstance(line, int) and line > 0
                and int((source.get("source_range") or {}).get("start") or 0) <= line
                <= int((source.get("source_range") or {}).get("end") or 0)
                and source_hash == source.get("current_source_sha256")
                and target_hash == target.get("current_source_sha256")
                and str(metadata.get("callsite_workspace_root") or self.workspace_root.resolve())
                == str(self.workspace_root.resolve())
                and str(metadata.get("source_workspace_root") or self.workspace_root.resolve())
                == str(self.workspace_root.resolve())
                and str(metadata.get("target_workspace_root") or self.workspace_root.resolve())
                == str(self.workspace_root.resolve())
            )

        for index, edge_record in enumerate(edge_records):
            source_id = node_ids[index]
            target_id = node_ids[index + 1]
            edge_id = str(edge_record.get("edge_id") or "")
            if not raw_edge_is_current(self.graph.edges.get(edge_id), source_id, target_id):
                return []

        route_source = node_ids[0]
        node = self.graph.nodes.get(route_source)
        if node is None:
            return []
        extensions: List[Dict[str, Any]] = []
        frontier: List[Dict[str, Any]] = [dict(path_record)]
        for depth in range(1, _MAX_UPSTREAM_EXTENSION_DEPTH + 1):
            next_frontier: List[Dict[str, Any]] = []
            for current in frontier:
                current_ids = list(current.get("node_ids") or [])
                current_nodes = list(current.get("nodes") or [])
                current_edges = list(current.get("edges") or [])
                if not current_ids or len(current_nodes) != len(current_ids):
                    continue
                current_source = current_ids[0]
                current_node = self.graph.nodes.get(current_source)
                if current_node is None:
                    continue
                eligible_incoming_count = 0
                eligible_edges = []
                for edge_id in sorted(current_node.incoming_edges):
                    edge = self.graph.edges.get(edge_id)
                    caller = self.graph.nodes.get(edge.source_node_id) if edge else None
                    if (edge is None or edge.source_node_id in current_ids
                            or caller is None
                            or caller.node_type not in {NodeType.FUNCTION, NodeType.METHOD}
                            or not raw_edge_is_current(edge, edge.source_node_id, current_source)):
                        continue
                    eligible_incoming_count += 1
                    eligible_edges.append(edge)
                for edge in eligible_edges[:_MAX_UPSTREAM_CALLERS_PER_ROUTE]:
                    caller_provenance = self._path_source_provenance(edge.source_node_id)
                    extended_nodes = [caller_provenance, *current_nodes]
                    if (len(extended_nodes) - 2 > _MAX_WIRING_INTERMEDIATE_NODES
                            or any(item.get("source_currentness") != "verified_current_graph_source"
                                   for item in extended_nodes)):
                        continue
                    extension_ids = list(current.get("upstream_extension", {}).get("extension_edge_ids", []))
                    extension_ids.insert(0, edge.edge_id)
                    extended = dict(current)
                    extended.update({
                        "path_source_node_id": edge.source_node_id,
                        "node_ids": [edge.source_node_id, *current_ids],
                        "nodes": extended_nodes,
                        "edges": [self._compact_path_edge(edge.to_dict()), *current_edges],
                        "edge_count": len(current_edges) + 1,
                        "edge_types": [
                            str(item.get("edge_type") or "")
                            for item in [self._compact_path_edge(edge.to_dict()), *current_edges]
                        ],
                        "upstream_extension": {
                            "state": "verified_current_directed_caller",
                            "extension_edge_id": extension_ids[0],
                            "extension_edge_ids": extension_ids,
                            "extension_depth": depth,
                            "preserved_producer_anchor": path_record.get("producer_node_id"),
                            "additional_callers_omitted": max(
                                0, eligible_incoming_count - _MAX_UPSTREAM_CALLERS_PER_ROUTE
                            ),
                        },
                        "runtime_observation": "unknown",
                    })
                    next_frontier.append(extended)
            if not next_frontier:
                break
            extensions = next_frontier[:_MAX_UPSTREAM_CALLERS_PER_ROUTE]
            frontier = extensions
        return extensions

    def _current_source_contains_local_call(
        self,
        source_id: str,
        target_id: str,
        line: Any,
        source_hash: Any,
        target_hash: Any,
    ) -> bool:
        """Verify a sparse same-file AST edge against the exact current source."""
        from pecs_query.evidence_contract import contained_relative_path

        source = self.graph.nodes.get(source_id)
        target = self.graph.nodes.get(target_id)
        if (source is None or target is None or target.node_type != NodeType.FUNCTION
                or not isinstance(line, int) or line < 1):
            return False
        source_relative = str(source.source_file or source.metadata.get("file") or "").replace("\\", "/")
        target_relative = str(target.source_file or target.metadata.get("file") or "").replace("\\", "/")
        if not source_relative or source_relative != target_relative:
            return False
        contained = contained_relative_path(self.workspace_root, source_relative)
        if not contained:
            return False
        path = (self.workspace_root / contained).resolve()
        try:
            path.relative_to(self.workspace_root.resolve())
            source_bytes = path.read_bytes()
            digest = hashlib.sha256(source_bytes).hexdigest()
            if digest != source_hash or digest != target_hash:
                return False
            context = self._local_call_source_context(
                contained, digest,
                source_bytes.decode("utf-8-sig"),
            )
        except (OSError, RuntimeError, ValueError, SyntaxError, UnicodeError):
            return False

        tree = context["tree"]

        def functions_named(name: str) -> List[Any]:
            return context["functions_by_name"].get(name, [])

        source_range = self._path_source_provenance(source_id).get("source_range", {})
        target_range = self._path_source_provenance(target_id).get("source_range", {})
        source_matches = [item for item in functions_named(source.canonical_name)
                          if item.lineno == source_range.get("start")
                          and item.end_lineno == source_range.get("end")]
        target_matches = [item for item in functions_named(target.canonical_name)
                          if item.lineno == target_range.get("start")
                          and item.end_lineno == target_range.get("end")]
        if len(source_matches) != 1 or len(target_matches) != 1:
            return False
        # Fail closed if a duplicate same-name definition could change lexical
        # resolution; the exact graph target must be the unique current symbol.
        if (len(functions_named(target.canonical_name)) != 1
                or target_matches[0] not in tree.body
                or bool(target_matches[0].decorator_list)):
            return False
        source_function = source_matches[0]
        if len(functions_named(source.canonical_name)) != 1:
            return False
        target_name = target.canonical_name
        match_as_type = getattr(ast, "MatchAs", ())
        match_star_type = getattr(ast, "MatchStar", ())
        match_mapping_type = getattr(ast, "MatchMapping", ())

        def scope_binds_target(scope_node: Any, *, module_scope: bool = False) -> bool:
            cache_key = (id(scope_node), target_name)
            cached = context["scope_binding_cache"].get(cache_key)
            if cached is not None:
                return cached
            if isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = scope_node.args
                parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs]
                parameters.extend(item for item in (args.vararg, args.kwarg) if item)
                if any(item.arg == target_name for item in parameters):
                    context["scope_binding_cache"][cache_key] = True
                    return True
                statements = scope_node.body
            elif isinstance(scope_node, ast.Module):
                statements = scope_node.body
            else:
                context["scope_binding_cache"][cache_key] = False
                return False

            stack = list(reversed(statements))
            while stack:
                current = stack.pop()
                if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    if getattr(current, "name", None) == target_name:
                        if not (module_scope and current is target_matches[0]):
                            context["scope_binding_cache"][cache_key] = True
                            return True
                    continue
                if isinstance(current, ast.Name) and isinstance(current.ctx, (ast.Store, ast.Del)):
                    if current.id == target_name:
                        return True
                elif isinstance(current, ast.Import):
                    if any((item.asname or item.name.split(".")[0]) == target_name
                           for item in current.names):
                        return True
                elif isinstance(current, ast.ImportFrom):
                    if any((item.asname or item.name) == target_name for item in current.names):
                        return True
                elif isinstance(current, (ast.Global, ast.Nonlocal)) and target_name in current.names:
                    return True
                elif isinstance(current, ast.ExceptHandler) and current.name == target_name:
                    return True
                elif isinstance(current, match_as_type) and current.name == target_name:
                    return True
                elif isinstance(current, match_star_type) and current.name == target_name:
                    return True
                elif isinstance(current, match_mapping_type) and current.rest == target_name:
                    return True
                stack.extend(reversed(list(ast.iter_child_nodes(current))))
            context["scope_binding_cache"][cache_key] = False
            return False

        if scope_binds_target(source_function) or scope_binds_target(tree, module_scope=True):
            return False
        # A nested caller can capture a same-named value from an enclosing
        # function. Reject that route when an outer function binds the target.
        parents = context["parents"]
        ancestor = parents.get(source_function)
        while ancestor is not None:
            if isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if scope_binds_target(ancestor):
                    return False
            ancestor = parents.get(ancestor)

        return (line, target.canonical_name) in context["direct_calls_by_scope"].get(
            id(source_function), set()
        )

    def _local_call_source_context(
        self, relative_path: str, digest: str, source_text: str,
    ) -> Dict[str, Any]:
        """Return cached AST indexes for one hash-bound source snapshot.

        The source bytes are still read and hashed at each verification call;
        only AST-derived indexes are reused. The bounded cache dies with the
        navigation builder, so it cannot make a later consultation stale.
        """
        key = (relative_path, digest)
        cached = self._local_call_source_cache.get(key)
        if cached is not None:
            self._local_call_source_cache.move_to_end(key)
            return cached

        tree = ast.parse(source_text, filename=relative_path)
        functions_by_name: Dict[str, List[Any]] = {}
        direct_calls_by_scope: Dict[int, Set[tuple[int, str]]] = {}
        parents: Dict[Any, Any] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions_by_name.setdefault(parent.name, []).append(parent)
                calls: Set[tuple[int, str]] = set()
                stack = list(reversed(parent.body))
                while stack:
                    current = stack.pop()
                    if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef,
                                             ast.ClassDef, ast.Lambda)):
                        continue
                    if (isinstance(current, ast.Call)
                            and isinstance(current.func, ast.Name)):
                        calls.add((current.lineno, current.func.id))
                    stack.extend(reversed(list(ast.iter_child_nodes(current))))
                direct_calls_by_scope[id(parent)] = calls

        context: Dict[str, Any] = {
            "tree": tree,
            "functions_by_name": functions_by_name,
            "parents": parents,
            "direct_calls_by_scope": direct_calls_by_scope,
            "scope_binding_cache": {},
        }
        self._local_call_source_cache[key] = context
        self._local_call_source_cache.move_to_end(key)
        while len(self._local_call_source_cache) > 32:
            self._local_call_source_cache.popitem(last=False)
        return context

    @staticmethod
    def _path_display_label(node: Any, node_id: str) -> str:
        return str(getattr(node, "canonical_name", "") or node_id.rsplit(".", 1)[-1])

    def _incoming_edge_fallback(self, candidate_node_id: str) -> Dict[str, Any]:
        """Expose a bounded set of actual same-graph incoming edges for this candidate."""
        node = self.graph.nodes.get(candidate_node_id)
        if node is None:
            return {"state": "unavailable_candidate_node", "candidate_node_id": candidate_node_id, "paths": []}
        incoming = sorted(node.incoming_edges)
        if self._preferred_route_callers:
            def route_priority(edge_id: str) -> tuple:
                edge = self.graph.edges.get(edge_id)
                if edge is None or edge.source_node_id not in self._preferred_route_callers:
                    return (True, 0, "", edge_id)
                caller = self.graph.nodes.get(edge.source_node_id)
                path = str(caller.source_file or "") if caller is not None else ""
                return (False, len(Path(path).parts), path, edge_id)

            incoming.sort(key=route_priority)
        paths = []
        for edge_id in incoming[:3]:
            edge = self.graph.edges.get(edge_id)
            if edge is None or edge.target_node_id != candidate_node_id:
                continue
            source = self.graph.nodes.get(edge.source_node_id)
            if source is None:
                continue
            edge_record = self._compact_path_edge(edge.to_dict())
            source_provenance = self._path_source_provenance(edge.source_node_id)
            candidate_provenance = self._path_source_provenance(candidate_node_id)
            source_verified = all(
                item.get("source_currentness") == "verified_current_graph_source"
                and isinstance(item.get("source_range"), dict)
                for item in (source_provenance, candidate_provenance)
            )
            if (isinstance(edge.metadata, dict)
                    and edge.metadata.get("derivation") == "ast_local_function_call"):
                source_verified = source_verified and self._current_source_contains_local_call(
                    edge.source_node_id,
                    candidate_node_id,
                    edge.metadata.get("callsite_line", edge.metadata.get("line")),
                    source_provenance.get("current_source_sha256"),
                    candidate_provenance.get("current_source_sha256"),
                )
            path_record = {
                "candidate_node_id": candidate_node_id,
                "producer_node_id": edge.source_node_id,
                "path_source_node_id": edge.source_node_id,
                "path_target_node_id": candidate_node_id,
                "route_direction": "source_to_candidate",
                "state": "available_static_possible_wiring" if source_verified else "unavailable_stale_or_unverified_source",
                "unavailable_reason": None if source_verified else "stale_or_unverified_path_source",
                "node_ids": [edge.source_node_id, candidate_node_id],
                "nodes": [source_provenance, candidate_provenance],
                "edges": [edge_record], "edge_count": 1,
                "edge_types": [edge.edge_type.value],
                "runtime_observation": "unknown",
            }
            # Keep the exact verified incoming edge as an independently usable
            # route. Upstream expansion adds context, but it must not replace
            # the direct caller: compact consumers may correctly filter an
            # extended path (for example a shadow/next variant) while the
            # direct caller-to-candidate edge remains valid evidence.
            paths.extend(self._verified_upstream_extensions(path_record))
            paths.append(path_record)
        return {"state": "available" if paths else "unavailable_no_incoming_edges",
                "candidate_node_id": candidate_node_id, "paths": paths,
                "path_count": len(paths), "paths_truncated": len(node.incoming_edges) > 3}

    def _candidate_wiring(
        self,
        candidate_node_id: str,
        clusters: List[EvidenceCluster],
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """Project bounded static paths only to candidate-attributed producers."""
        all_anchors = self._producer_anchors(candidate_node_id, clusters)
        anchors = all_anchors[:_MAX_CANDIDATE_PRODUCER_ANCHORS]
        omitted_anchor_count = max(0, len(all_anchors) - len(anchors))
        path_records: List[Dict[str, Any]] = []
        summary_records: List[Dict[str, Any]] = []

        for producer_node_id in anchors:
            route = ContinuityPathQuery.resolve_candidate_path(
                self.graph,
                candidate_node_id,
                producer_node_id,
                workspace_root=self.workspace_root,
                max_intermediate_nodes=_MAX_WIRING_INTERMEDIATE_NODES,
                max_explored_nodes=_MAX_WIRING_EXPLORED_NODES,
                max_examined_edges=_MAX_WIRING_EXAMINED_EDGES,
            )
            route_state = route.get("state")
            node_ids = list(route.get("node_ids") or [])
            node_sources = [
                self._path_source_provenance(path_node_id)
                for path_node_id in node_ids
            ]
            source_states = {
                item.get("source_currentness") for item in node_sources
            }
            if route_state == "same_node":
                path_state = "unavailable_same_node_no_edge"
            elif route_state == "available":
                path_state = (
                    "available_static_possible_wiring"
                    if source_states == {"verified_current_graph_source"}
                    else "unavailable_stale_or_unverified_source"
                )
            else:
                path_state = "unavailable"
            edge_records = [
                self._compact_path_edge(edge)
                for edge in (route.get("edges") or [])
                if isinstance(edge, dict)
            ]
            edge_types = [str(edge.get("edge_type") or "") for edge in edge_records]
            labels = [
                self._path_display_label(self.graph.nodes[path_node_id], path_node_id)
                for path_node_id in node_ids
                if path_node_id in self.graph.nodes
            ]
            route_search = route.get("search", {})
            route_search = route_search if isinstance(route_search, dict) else {}
            search_summary = {
                key: route_search.get(key)
                for key in ("explored_node_count", "examined_edge_count", "truncated")
                if key in route_search
            }
            path_source_states = sorted(
                value for value in source_states
                if value and value != "verified_current_graph_source"
            )
            if "stale_source_differs_from_graph" in path_source_states:
                path_source_unavailable_reason = "stale_source_differs_from_graph"
            elif path_source_states:
                path_source_unavailable_reason = path_source_states[0]
            else:
                path_source_unavailable_reason = "stale_or_unverified_path_source"

            if route_state == "same_node":
                path_record: Dict[str, Any] = {
                    "state": path_state,
                    "unavailable_reason": "producer_anchor_is_candidate_no_edge_route",
                    "node_source_detail_ref": {
                        "collection": "candidate_bound_evidence",
                        "field": "source_provenance.source_objects",
                        "node_id": candidate_node_id,
                    },
                    "edge_count": 0,
                }
            else:
                path_record = {
                    "candidate_node_id": candidate_node_id,
                    "producer_node_id": producer_node_id,
                    "route_direction": route.get("route_direction"),
                    "path_source_node_id": route.get("path_source_node_id"),
                    "path_target_node_id": route.get("path_target_node_id"),
                    "state": path_state,
                    "unavailable_reason": (
                        route.get("unavailable_reason")
                        if path_state == "unavailable"
                        else (
                            path_source_unavailable_reason
                            if path_state == "unavailable_stale_or_unverified_source"
                            else None
                        )
                    ),
                    "node_ids": node_ids,
                    "nodes": node_sources,
                    "edges": edge_records,
                    "edge_count": len(edge_records),
                    "edge_types": edge_types,
                    "search": search_summary,
                    "runtime_observation": "unknown",
                }
                # A registered entrypoint in this exact current graph is a
                # source-level activation anchor, not evidence of execution.
                if path_state == "available_static_possible_wiring":
                    entrypoint_nodes = [
                        item for item in node_sources
                        if item.get("node_id") in self.graph.entrypoints
                        and item.get("source_currentness") == "verified_current_graph_source"
                    ]
                    if entrypoint_nodes:
                        path_record["registered_entrypoint_anchors"] = [
                            {
                                "state": "verified_current_graph_entrypoint",
                                "node_id": item.get("node_id"),
                                "source_relative_path": item.get("source_relative_path"),
                                "source_range": item.get("source_range"),
                                "source_sha256": item.get("current_source_sha256"),
                            }
                            for item in entrypoint_nodes
                        ]
            expanded_paths = self._verified_upstream_extensions(path_record)
            output_paths = expanded_paths or [path_record]
            for output_path in output_paths:
                path_records.append(output_path)
                output_ids = list(output_path.get("node_ids") or [])
                output_labels = [
                    self._path_display_label(self.graph.nodes[node_id], node_id)
                    for node_id in output_ids if node_id in self.graph.nodes
                ]
                summary_records.append({
                    "producer_node_id": producer_node_id,
                    "candidate_node_id": candidate_node_id,
                    "route_direction": output_path.get("route_direction"),
                    "path_source_node_id": output_path.get("path_source_node_id"),
                    "path_target_node_id": output_path.get("path_target_node_id"),
                    "state": output_path.get("state"),
                    "edge_count": output_path.get("edge_count", 0),
                    "edge_types": list(output_path.get("edge_types") or [])[
                        :_MAX_WIRING_INTERMEDIATE_NODES + 1
                    ],
                    "node_labels": output_labels[:_MAX_WIRING_INTERMEDIATE_NODES + 2],
                })

        available_count = sum(
            item["state"] == "available_static_possible_wiring"
            for item in path_records
        )
        if not all_anchors:
            state = "unavailable_no_candidate_bound_producer"
        elif available_count == len(path_records) and not omitted_anchor_count:
            state = "available"
        elif available_count:
            state = "partial"
        elif all(item["state"] == "unavailable_same_node_no_edge" for item in path_records):
            state = "same_node_only"
        else:
            state = "unavailable"

        callable_edge_types = {
            "method_call", "callback_execution", "signal_slot", "signal_dispatch",
            "callback_dispatch", "dialog_launch", "subprocess_launch",
            "execution_chain", "dispatch_chain", "viewer_propagation",
            "overlay_propagation",
        }
        has_callable_path = any(
            item.get("state") == "available_static_possible_wiring"
            and any(
                str(edge.get("edge_type") or edge.get("type") or "").casefold()
                in callable_edge_types
                and (
                    edge.get("callsite_line")
                    or (edge.get("metadata") or {}).get("callsite_line")
                    or (edge.get("metadata") or {}).get("line")
                )
                for edge in item.get("edges", [])
                if isinstance(edge, dict)
            )
            for item in path_records
        )
        detail = {
            "schema": "pecs.candidate_wiring.v1",
            "candidate_node_id": candidate_node_id,
            "state": state,
            "interpretation": (
                "Paths are bounded routes over existing directed workspace-graph "
                "edges. They show static possible wiring, not observed execution."
            ),
            "runtime_observation": "unknown",
            "producer_anchor_count": len(all_anchors),
            "producer_anchors_truncated": bool(omitted_anchor_count),
            "omitted_producer_anchor_count": omitted_anchor_count,
            "limits": {
                "producer_anchors": _MAX_CANDIDATE_PRODUCER_ANCHORS,
                "intermediate_nodes_per_path": _MAX_WIRING_INTERMEDIATE_NODES,
                "explored_nodes_per_path": _MAX_WIRING_EXPLORED_NODES,
                "examined_edges_per_path": _MAX_WIRING_EXAMINED_EDGES,
                "upstream_callers_per_route": _MAX_UPSTREAM_CALLERS_PER_ROUTE,
            },
            "paths": path_records,
            "incoming_edge_fallback": (
                self._incoming_edge_fallback(candidate_node_id)
                if not has_callable_path else {"state": "not_needed", "candidate_node_id": candidate_node_id, "paths": []}
            ),
        }
        summary = {
            "state": state,
            "producer_anchor_count": len(all_anchors),
            "producer_anchors_truncated": bool(omitted_anchor_count),
            "same_node_count": sum(item["state"] == "unavailable_same_node_no_edge" for item in path_records),
            "path_count": available_count,
            "unavailable_path_count": len(path_records) - available_count,
            "paths": [
                item for item in summary_records
                if item["state"] == "available_static_possible_wiring"
            ][:1],
            "paths_truncated": available_count > 1 or bool(omitted_anchor_count),
            "runtime_observation": "unknown",
        }
        return detail, summary

    def _registry_context(self, node_id: str) -> Dict[str, Any]:
        """Project registry membership for this exact graph identity only."""
        registry = self.registry
        if registry is None:
            return {
                "state": "unavailable",
                "membership_state": "unavailable",
                "candidate_node_id": node_id,
                "reason": "workspace registry was not supplied to the projection",
                "entries": [],
            }

        entry_ids = sorted(registry.node_index.get(node_id, set()))
        entries = []
        for entry_id in entry_ids:
            feature = registry.features.get(entry_id)
            unit = registry.infrastructure_units.get(entry_id)
            entry = feature or unit
            if entry is None or node_id not in entry.node_ids:
                continue

            entry_type = "feature" if feature is not None else "infrastructure_unit"
            item = {
                "entry_id": entry_id,
                "entry_type": entry_type,
                "classification": entry.classification if feature is not None else "infrastructure",
                "root_node_id": entry.root_node_id or None,
                "candidate_membership": "exact_node_id",
                "entry_summary": entry.evidence.to_dict(),
            }
            if unit is not None:
                item["supported_feature_ids"] = sorted(unit.supported_features)[:8]
                item["supported_feature_ids_truncated"] = len(unit.supported_features) > 8
            entries.append(item)

        metadata = registry.metadata
        return {
            "state": "available",
            "membership_state": "matched" if entries else "no_matching_membership",
            "candidate_node_id": node_id,
            "attribution": "exact_node_id",
            "semantics": (
                "Registry-derived entry context only; entry summaries are not "
                "candidate-level evidence or independent runtime confirmation."
            ),
            "registry_provenance": {
                "workspace_root": registry.workspace_root,
                "registry_version": metadata.registry_version,
                "workspace_hash": metadata.workspace_hash or None,
                "build_id": metadata.build_id or None,
                "registry_hash": metadata.registry_hash or None,
                "artifact": None,
                "artifact_reason": "registry is built in memory by the shared query path",
            },
            "entries": entries[:8],
            "entries_truncated": len(entries) > 8,
        }

    def _source_provenance(self) -> Dict[str, Any]:
        metadata = self.graph.metadata
        artifact_names = ("locality_index.json", "topology_compact.json")
        artifacts = []
        for name in artifact_names:
            provenance = self.artifact_provenance.get(name, {})
            artifacts.append({
                "artifact": f".pecs/{name}",
                "state": "available" if provenance.get("sha256") else "unavailable",
                "artifact_sha256": provenance.get("sha256"),
                "hash_semantics": "SHA-256 of the PECS input artifact, not source code",
            })
        return {
            "graph_producer": (
                "execution_graph.builders.workspace_graph_builder.WorkspaceGraphBuilder.build"
                if metadata.build_id else None
            ),
            "graph_build_id": metadata.build_id or None,
            "graph_hash": metadata.graph_hash or None,
            "workspace_hash": metadata.workspace_hash or None,
            "artifacts": artifacts,
        }

    def _source_object_provenance(self, node_id: str) -> Dict[str, Any]:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return {"state": "unavailable", "node_id": node_id}

        file_path = str(
            node.source_file or node.metadata.get("file") or ""
        ).replace("\\", "/")
        own_class, own_method = self._own_object(node)
        snapshot: Dict[str, Any] = {}
        if file_path not in self._source_snapshots:
            self._source_snapshots[file_path] = self._current_source_snapshot(file_path)
        snapshot = self._source_snapshots[file_path]

        source_range = self._source_symbol_range(
            snapshot.get("symbols", []),
            node.node_type,
            node.canonical_name,
            own_class,
            own_method,
            indexed_line_range=(node.metadata.get("line_range") if isinstance(node.metadata, dict) else None),
        )
        if source_range is None and node.node_type == NodeType.MODULE and file_path:
            try:
                absolute_path = (self.workspace_root / file_path).resolve()
                absolute_path.relative_to(self.workspace_root.resolve())
                if absolute_path.is_file():
                    start, end = self.line_resolver.resolve(file_path)
                    source_range = {"start": start, "end": end}
            except (OSError, ValueError):
                source_range = None
        current_hash = snapshot.get("source_sha256")
        indexed_hash = node.metadata.get("source_sha256")
        if current_hash and indexed_hash:
            currentness = (
                "matches_indexed_source"
                if current_hash == indexed_hash
                else "differs_from_indexed_source"
            )
        elif current_hash:
            currentness = "indexed_source_hash_unavailable"
        else:
            currentness = "source_snapshot_unavailable"

        from pecs_query.evidence_contract import contained_relative_path
        relative = contained_relative_path(self.workspace_root, file_path)
        return {
            "state": (
                "available"
                if file_path and (current_hash or source_range)
                else "unavailable"
            ),
            "node_id": node.node_id,
            "workspace_root": str(self.workspace_root.resolve()),
            "source_relative_path": relative or None,
            "node_type": node.node_type.value,
            "source_file": file_path or None,
            "class_name": own_class or None,
            "method_name": own_method or None,
            "source_range": source_range,
            "source_binding": self._source_binding_for_node(node_id, snapshot.get("symbols", [])),
            "current_source_sha256": current_hash,
            "indexed_source_sha256": indexed_hash,
            "source_currentness": currentness,
        }

    def _current_source_snapshot(self, file_path: str) -> Dict[str, Any]:
        """Freshly hash a graph source, reusing only hash-bound indexed symbols.

        Navigation evidence still reads and hashes every physical file used by a
        graph path. When the digest matches the source-symbol index, its AST
        records are content-bound and avoid reparsing large files. Changed bytes
        are parsed from that exact fresh read; index symbols are never used for a
        mismatching digest.
        """
        from pecs_query.evidence_contract import contained_relative_path, source_symbols

        relative = contained_relative_path(self.workspace_root, file_path)
        if not relative:
            return {"file": file_path, "error": "ValueError"}
        path = (self.workspace_root / relative).resolve()
        try:
            path.relative_to(self.workspace_root.resolve())
            source_bytes = path.read_bytes()
            current_hash = hashlib.sha256(source_bytes).hexdigest()
        except (OSError, RuntimeError, ValueError) as exc:
            return {"file": relative, "error": type(exc).__name__}

        indexed_file = (
            self.source_symbol_index.files.get(relative, {})
            if self.source_symbol_index is not None else {}
        )
        indexed_hash = str(indexed_file.get("source_sha256") or "")
        indexed_symbols = indexed_file.get("symbols")
        if current_hash == indexed_hash and isinstance(indexed_symbols, list):
            symbols = indexed_symbols
        else:
            try:
                symbols = source_symbols(source_bytes.decode("utf-8-sig"))
            except (SyntaxError, UnicodeError, ValueError) as exc:
                return {"file": relative, "source_sha256": current_hash, "error": type(exc).__name__}
        return {
            "file": relative,
            "source_sha256": current_hash,
            "symbols": symbols,
        }

    def _source_binding_for_node(self, node_id: str, symbols: Any = None) -> Dict[str, Any]:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return {"state": "unavailable"}
        if (node.language or "").lower() not in {"python", "py"}:
            return {"state": "not_applicable", "language": node.language}
        if symbols is None:
            file_path = str(node.source_file or node.metadata.get("file") or "").replace("\\", "/")
            if file_path not in self._source_snapshots:
                self._source_snapshots[file_path] = self._current_source_snapshot(file_path)
            symbols = self._source_snapshots[file_path].get("symbols", [])
        own_class, own_method = self._own_object(node)
        expected = own_class if node.node_type == NodeType.CLASS else (own_method or node.canonical_name)
        kind = "class" if node.node_type == NodeType.CLASS else ("method" if node.node_type == NodeType.METHOD else "function")
        matches = [item for item in symbols or [] if isinstance(item, dict)
                   and item.get("kind") == kind
                   and (item.get("name") == expected or str(item.get("name", "")).endswith("." + str(expected)))
                   and (node.node_type != NodeType.METHOD or item.get("class") == own_class)]
        line_range = node.metadata.get("line_range") if isinstance(node.metadata, dict) else None
        if isinstance(line_range, dict):
            exact = [item for item in matches if item.get("line") == line_range.get("start")]
            if exact:
                matches = exact
        if len(matches) == 1 and isinstance(matches[0].get("source_binding"), dict):
            return dict(matches[0]["source_binding"], language="python")
        if len(matches) > 1:
            return {"state": "uncertain", "language": "python", "reason": "duplicate_physical_definitions_not_disambiguated_by_graph_identity"}
        return {"state": "unavailable", "language": "python"}

    @staticmethod
    def _source_symbol_range(
        symbols: Any,
        node_type: NodeType,
        canonical_name: str,
        class_name: str,
        method_name: str,
        indexed_line_range: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, int]]:
        if not isinstance(symbols, list):
            return None
        if node_type == NodeType.CLASS:
            matches = [
                item for item in symbols
                if isinstance(item, dict)
                and item.get("kind") == "class"
                and item.get("name") == (canonical_name or class_name)
            ]
        elif node_type == NodeType.METHOD:
            matches = [
                item for item in symbols
                if isinstance(item, dict)
                and item.get("kind") == "method"
                and item.get("class") == class_name
                and item.get("method") == (method_name or canonical_name)
            ]
        elif node_type == NodeType.FUNCTION:
            expected = method_name or canonical_name
            matches = [
                item for item in symbols
                if isinstance(item, dict)
                and item.get("kind") == "function"
                and (
                    item.get("name") == expected
                    or str(item.get("name", "")).endswith("." + expected)
                )
            ]
        else:
            return None

        if len(matches) > 1 and isinstance(indexed_line_range, dict):
            start_line = indexed_line_range.get("start")
            matches = [item for item in matches if item.get("line") == start_line]
        if len(matches) != 1:
            return None
        item = matches[0]
        start, end = item.get("line"), item.get("end_line")
        if not isinstance(start, int) or not isinstance(end, int):
            return None
        return {"start": start, "end": end}

    def _enrich_contribution_provenance(
        self,
        envelope: Dict[str, Any],
        candidate_node_id: str,
    ) -> None:
        producer_ids = set()
        candidate_node_id = str(envelope.get("candidate_node_id") or candidate_node_id)
        for cluster in envelope.get("clusters", []):
            if not isinstance(cluster, dict):
                continue
            for contribution in cluster.get("contributions", []):
                if not isinstance(contribution, dict):
                    continue
                contribution["evidence_artifact_refs"] = [
                    item["artifact"]
                    for item in self._evidence_artifacts(
                        str(contribution.get("evidence_source") or "")
                    )
                ]
                for match in contribution.get("matches", []):
                    if not isinstance(match, dict):
                        continue
                    producer_id = match.get("producer_node_id")
                    if producer_id:
                        producer_ids.add(str(producer_id))

        source_ids = sorted(producer_ids - {candidate_node_id})
        source_object_limit = 4
        included_ids = [candidate_node_id] + source_ids[:source_object_limit - 1]
        source_provenance = self._source_provenance()
        source_provenance["source_objects"] = {
            source_id: self._source_object_provenance(source_id)
            for source_id in included_ids
        }
        source_provenance["source_object_count"] = len(producer_ids | {candidate_node_id})
        source_provenance["source_objects_truncated"] = (
            len(producer_ids | {candidate_node_id}) > len(included_ids)
        )
        envelope["source_provenance"] = source_provenance

        included = set(included_ids)
        for cluster in envelope.get("clusters", []):
            if not isinstance(cluster, dict):
                continue
            for contribution in cluster.get("contributions", []):
                if not isinstance(contribution, dict):
                    continue
                for match in contribution.get("matches", []):
                    if not isinstance(match, dict):
                        continue
                    producer_id = match.get("producer_node_id")
                    match["producer_source_state"] = (
                        "included" if producer_id and producer_id in included
                        else "truncated" if producer_id
                        else "unresolved"
                    )

    def _evidence_artifacts(self, evidence_source: str) -> List[Dict[str, Any]]:
        locality_sources = {
            "package_name",
            "folder_hierarchy",
            "module_file_name",
            "class_name",
            "function_method_name",
            "execution_graph_locality",
            "graph_topology",
            "continuity_artifact",
        }
        topology_sources = {
            "import_locality",
            "export_locality",
            "controller_ownership",
            "runtime_ownership",
            "ui_registration",
        }
        if evidence_source in locality_sources:
            names = ("locality_index.json",)
        elif evidence_source in topology_sources:
            names = ("topology_compact.json",)
        else:
            names = ("locality_index.json", "topology_compact.json")

        provenance = self._source_provenance()["artifacts"]
        by_path = {item["artifact"]: item for item in provenance}
        return [
            dict(by_path[f".pecs/{name}"])
            for name in names
            if f".pecs/{name}" in by_path
        ]

    def _expand_boundary(self, seed_ids: Set[str]) -> Set[str]:
        """Expand seed nodes via graph locality up to budget limits."""
        selected: Set[str] = set(seed_ids)
        frontier: Set[str] = set(seed_ids)
        depth = 0

        while frontier and depth < self.max_depth and len(selected) < self.max_nodes:
            next_frontier: Set[str] = set()
            for node_id in frontier:
                node = self.graph.nodes.get(node_id)
                if node is None:
                    continue
                for edge_id in node.outgoing_edges:
                    edge = self.graph.edges.get(edge_id)
                    if edge and edge.target_node_id not in selected:
                        next_frontier.add(edge.target_node_id)
                for edge_id in node.incoming_edges:
                    edge = self.graph.edges.get(edge_id)
                    if edge and edge.source_node_id not in selected:
                        next_frontier.add(edge.source_node_id)

            # Respect node budget.
            remaining = self.max_nodes - len(selected)
            added = sorted(next_frontier)[:remaining]
            selected.update(added)
            frontier = set(added)
            depth += 1

        return selected

    def _build_navigation_node(
        self,
        graph_node: Any,
        correlation_score: Optional[float] = None,
        query_terms: Optional[List[str]] = None,
    ) -> NavigationNode:
        file_path = graph_node.source_file
        own_class, own_method = self._own_object(graph_node)
        start, end = self.line_resolver.resolve(
            file_path or "",
            class_name=own_class or None,
            method_name=own_method or None,
        )

        if file_path not in self._source_snapshots:
            self._source_snapshots[file_path] = self._current_source_snapshot(file_path or "")
        snapshot = self._source_snapshots[file_path]
        resolved_symbol = self._object_name(own_class, own_method) or None

        metadata = {
            "resolved_symbol": resolved_symbol,
            "source_sha256": snapshot.get("source_sha256"),
            "canonical_name": graph_node.canonical_name,
            "module_path": graph_node.module_path,
            "class_name": own_class,
            "method_name": own_method,
            "related_objects": self._related_objects(graph_node, own_class, own_method),
            "execution_zone": graph_node.execution_zone,
            "authority_level": graph_node.authority_level.value,
            "confidence": graph_node.confidence,
        }
        if correlation_score is not None:
            metadata["correlation_score"] = correlation_score

        return NavigationNode(
            node_id=graph_node.node_id,
            node_type=graph_node.node_type.value,
            file_path=file_path,
            line_range=LineRange(start=start, end=end),
            metadata=metadata,
        )

    def _scope_index(self) -> Dict[str, List[str]]:
        """Declared objects grouped by owning scope, indexed once.

        Scope key is ``(file, owning class)``; an empty class is the module
        scope.  Only a node's *own* declared object is indexed, so a container's
        child-metadata never appears as the container's own locality.
        """
        if self._object_index is None:
            scopes: Dict[Any, List[str]] = {}
            classes_by_file: Dict[str, List[str]] = {}
            for node_id in sorted(self.graph.nodes):
                node = self.graph.nodes[node_id]
                if not node.source_file:
                    continue
                own_class, own_method = self._own_object(node)
                if not (own_class or own_method):
                    continue
                name = self._object_name(own_class, own_method)
                bucket = scopes.setdefault((node.source_file, own_class), [])
                if name not in bucket:
                    bucket.append(name)
                if own_class and not own_method:
                    declared = classes_by_file.setdefault(node.source_file, [])
                    if own_class not in declared:
                        declared.append(own_class)
            self._object_index = {key: sorted(names) for key, names in scopes.items()}
            self._classes_by_file = {
                file: sorted(names) for file, names in classes_by_file.items()
            }
        return self._object_index

    def _structural_neighbours(self, graph_node: Any, limit: int = 12) -> List[str]:
        """Depth-1 objects joined to this node by a source-proven structural edge."""
        from pecs_query.evidence_contract import STRUCTURAL_RELATION_TYPES
        found: List[str] = []
        for edge_id in list(graph_node.outgoing_edges) + list(graph_node.incoming_edges):
            edge = self.graph.edges.get(edge_id)
            if edge is None or edge.edge_type.value not in STRUCTURAL_RELATION_TYPES:
                continue
            other_id = (edge.target_node_id if edge.source_node_id == graph_node.node_id
                        else edge.source_node_id)
            other = self.graph.nodes.get(other_id)
            if other is None:
                continue
            name = self._object_name(*self._own_object(other))
            if name and name not in found:
                found.append(name)
            if len(found) >= limit:
                break
        return found

    def _related_objects(
        self,
        graph_node: Any,
        own_class: str,
        own_method: str,
        limit: int = 24,
    ) -> List[str]:
        """Existing implementations a coding consumer should read first.

        Same responsibility scope (the owning class, or module scope for a
        container) followed by objects joined to this one by source-proven
        structural edges — never an arbitrary slice of every object in a file.
        """
        own_name = self._object_name(own_class, own_method)
        related: List[str] = []
        for name in self._scope_index().get((graph_node.source_file, own_class), []):
            if name != own_name:
                related.append(name)
        for name in self._structural_neighbours(graph_node):
            if name != own_name and name not in related:
                related.append(name)
        if not (own_class or own_method):
            # A container locality: also name the classes it declares.
            self._scope_index()
            for class_name in self._classes_by_file.get(graph_node.source_file, []):
                if class_name not in related:
                    related.append(class_name)
        return related[:limit]

    def _wire_parent_child(self, nav_graph: NavigationGraph) -> None:
        """
        Establish parent/child relationships based on module path nesting.

        A node is a parent of another if its module path is a prefix and it
        represents a broader scope (e.g., module vs class vs method).
        """
        node_ids = sorted(nav_graph.nodes.keys())
        for node_id in node_ids:
            node = nav_graph.nodes[node_id]
            node_module = node.metadata.get("module_path", "")
            if not node_module:
                continue

            for other_id in node_ids:
                if other_id == node_id:
                    continue
                other = nav_graph.nodes[other_id]
                other_module = other.metadata.get("module_path", "")
                if not other_module:
                    continue

                # Parent module path must be a proper prefix.
                if other_module.startswith(node_module + "."):
                    if other.parent_node_id == node_id:
                        continue
                    # Prefer the longest prefix parent already set.
                    current_parent = other.parent_node_id
                    if current_parent is None:
                        other.parent_node_id = node_id
                        node.child_node_ids.append(other_id)
                    else:
                        current = nav_graph.nodes[current_parent]
                        current_module = current.metadata.get(
                            "module_path", ""
                        )
                        if len(node_module) > len(current_module):
                            other.parent_node_id = node_id
                            node.child_node_ids.append(other_id)

        # Deduplicate child lists.
        for node in nav_graph.nodes.values():
            node.child_node_ids = sorted(set(node.child_node_ids))
