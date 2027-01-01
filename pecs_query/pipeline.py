from __future__ import annotations

from pecs_pro.secure_fs import (
    ManagedArtifactReadError,
    managed_artifact_max_bytes,
    read_workspace_artifact,
)

import json
import hashlib
import logging
from collections import defaultdict
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Generic, List, Optional, TypeVar

from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from execution_graph.graph.workspace_graph import EdgeType, NodeType
from evidence_correlation.engines.evidence_correlator import EvidenceCorrelator
from evidence_correlation.models import (
    EvidenceBreakdown,
    EvidenceCluster,
    EvidenceContribution,
)
from navigation_builder.builders.navigation_graph_builder import (
    NavigationGraphBuilder,
)
from pecs_query.evidence_contract import contained_relative_path
from workspace_registry.builders.workspace_registry_builder import (
    WorkspaceRegistryBuilder,
)

# Canonical query types used by stage contracts.
# Imported lazily inside stages to avoid circular dependency at module level.

LOG = logging.getLogger(__name__)

_FUNCTIONAL_EDGE_TYPES = frozenset({
    EdgeType.OWNERSHIP,
    EdgeType.METHOD_CALL,
    EdgeType.CALLBACK_EXECUTION,
    EdgeType.SIGNAL_SLOT,
})
_CODE_OBJECT_TYPES = frozenset({NodeType.CLASS, NodeType.METHOD, NodeType.FUNCTION})
_RUNTIME_OBJECT_TYPES = frozenset({
    NodeType.CALLBACK,
    NodeType.DISPATCH,
    NodeType.EXECUTION,
    NodeType.OVERLAY,
    NodeType.SIGNAL,
    NodeType.SLOT,
    NodeType.VIEWER,
})


def _build_functional_clusters(graph, clusters, correlator, query_terms):
    """Narrow lexical clusters to query-supported, source-connected objects."""
    node_scores = {}
    for cluster in clusters:
        node_scores.update(cluster.node_correlation_scores)
    correlated = {
        node_id for node_id, score in node_scores.items()
        if score > 0 and node_id in graph.nodes
        and graph.nodes[node_id].node_type != NodeType.MODULE
    }
    if not correlated:
        return []

    adjacency = defaultdict(set)
    module_owned = set()
    component_edge_types = defaultdict(set)
    module_edge_types = defaultdict(set)
    for edge in graph.edges.values():
        if edge.edge_type not in _FUNCTIONAL_EDGE_TYPES:
            continue
        source = graph.nodes.get(edge.source_node_id)
        target = graph.nodes.get(edge.target_node_id)
        if source is None or target is None:
            continue
        if source.node_type == NodeType.MODULE or target.node_type == NodeType.MODULE:
            code_node = target if source.node_type == NodeType.MODULE else source
            if code_node.node_type in _CODE_OBJECT_TYPES:
                module_owned.add(code_node.node_id)
                module_edge_types[code_node.node_id].add(edge.edge_type.value)
            continue
        adjacency[source.node_id].add(target.node_id)
        adjacency[target.node_id].add(source.node_id)
        component_edge_types[frozenset((source.node_id, target.node_id))].add(
            edge.edge_type.value
        )

    visited = set()
    functional_clusters = []
    evidence = correlator._evidence or {}
    normalized_terms = [correlator._normalize(term) for term in query_terms]
    for seed in sorted(set(adjacency) | module_owned):
        if seed in visited:
            continue
        component = set()
        pending = [seed]
        visited.add(seed)
        while pending:
            node_id = pending.pop()
            component.add(node_id)
            for neighbor in sorted(adjacency.get(node_id, ())):
                if neighbor not in visited:
                    visited.add(neighbor)
                    pending.append(neighbor)

        supported_objects = {
            node_id for node_id in component.intersection(correlated)
            if graph.nodes[node_id].node_type in _CODE_OBJECT_TYPES
        }
        supported_objects.update(
            node_id for node_id in component.intersection(correlated)
            if graph.nodes[node_id].node_type in _RUNTIME_OBJECT_TYPES
            and adjacency.get(node_id)
        )
        code_objects = {
            node_id for node_id in supported_objects
            if graph.nodes[node_id].node_type in _CODE_OBJECT_TYPES
            and (adjacency.get(node_id) or node_id in module_owned)
        }
        if not code_objects:
            continue

        member_ids = sorted(supported_objects)
        if not member_ids:
            continue
        member_set = set(member_ids)
        breakdown = EvidenceBreakdown()
        local_scores = {}
        evidence_contributions: List[EvidenceContribution] = []
        for node_id in member_ids:
            node_evidence = evidence.get(node_id, {})
            node_breakdown, node_contributions = correlator._score_node_with_provenance(
                node_id, node_evidence, normalized_terms
            )
            correlator._aggregate_breakdown(breakdown, node_breakdown)
            local_scores[node_id] = round(correlator._weighted_sum(node_breakdown), 6)
            evidence_contributions.extend(node_contributions)

        files = sorted({
            graph.nodes[node_id].source_file for node_id in member_ids
            if graph.nodes[node_id].source_file
        })
        namespaces = sorted({
            node_id.removeprefix("PECS_ID:").split(".", 1)[0]
            for node_id in code_objects
        })
        namespace = namespaces[0] if namespaces else ""
        classes = sorted({
            graph.nodes[node_id].class_name for node_id in member_ids
            if graph.nodes[node_id].class_name
        })
        methods = sorted({
            graph.nodes[node_id].method_name for node_id in member_ids
            if graph.nodes[node_id].method_name
        })
        incident_edges_by_node = {
            node_id: correlator._incident_edges(node_id)
            for node_id in member_ids
            if correlator._incident_edges(node_id)
        }
        runtime_nodes = sorted({
            node_id for node_id in member_ids
            if graph.nodes[node_id].node_type in _RUNTIME_OBJECT_TYPES
        })
        imports = set()
        exports = set()
        for node_id in member_ids:
            node = graph.nodes[node_id]
            for edge_id in node.outgoing_edges:
                edge = graph.edges.get(edge_id)
                if edge and edge.edge_type == EdgeType.IMPORT and edge.target_node_id not in member_set:
                    imports.add(edge.target_node_id)
            for edge_id in node.incoming_edges:
                edge = graph.edges.get(edge_id)
                if edge and edge.edge_type == EdgeType.IMPORT and edge.source_node_id not in member_set:
                    exports.add(edge.source_node_id)

        edge_types = set()
        for node_id in component:
            for neighbor in adjacency.get(node_id, ()):
                if neighbor in component:
                    edge_types.update(
                        component_edge_types[frozenset((node_id, neighbor))]
                    )
        for node_id in code_objects:
            edge_types.update(module_edge_types.get(node_id, set()))
        payload = "|".join(member_ids)
        cluster_id = "functional-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        functional_clusters.append(EvidenceCluster(
            cluster_id=cluster_id,
            primary_namespace=namespace,
            root_package=namespace,
            participating_files=files,
            imports=sorted(imports),
            exports=sorted(exports),
            classes=classes,
            methods_functions=methods,
            runtime_nodes=runtime_nodes,
            ownership_nodes=runtime_nodes,
            graph_nodes=member_ids,
            evidence_breakdown=breakdown,
            evidence_contributions=sorted(
                evidence_contributions,
                key=lambda item: (item.node_id, item.evidence_source),
            ),
            incident_edges_by_node=incident_edges_by_node,
            node_correlation_scores=local_scores,
            cumulative_correlation_score=correlator._weighted_sum(breakdown),
            metadata={
                "node_count": len(member_ids),
                "structural_edge_types": sorted(edge_types),
                "query_supported_code_objects": sorted(code_objects),
            },
        ))
    return functional_clusters


# ====================================================================
# Pipeline Stage Contracts (additive — do not affect existing class)
# ====================================================================

I = TypeVar("I")  # Stage input type
O = TypeVar("O")  # Stage output type


class PipelineStage(ABC, Generic[I, O]):
    """Abstract base for every stage in the PECS query pipeline.

    Each stage accepts a single input and produces a single output.
    Stages are composable: ``stage_n(stage_n_1(...stage_0(input)))``.
    """

    @abstractmethod
    def execute(self, input_data: I) -> O:
        """Execute this stage and return its output."""
        ...

    @property
    @abstractmethod
    def stage_name(self) -> str:
        """Human-readable stage name for observability."""
        ...


# ── Stage 1: Lexical Analysis ─────────────────────────────────────────────


class LexicalAnalysisInput:
    """Input to the lexical analysis stage: raw query text + consumer metadata."""

    def __init__(self, raw_query: str, consumer: str = "other",
                 profile: str = "medium") -> None:
        self.raw_query = raw_query
        self.consumer = consumer
        self.profile = profile


class LexicalAnalysisOutput:
    """Output of the lexical analysis stage: a QueryParseResult.

    The actual type is ``QueryParseResult`` from ``pecs_query.query_parser``.
    This type alias exists so the contract is explicit without forcing a direct
    import of the parser module at definition time.
    """

    def __init__(self, parse_result) -> None:
        self.parse_result = parse_result


class LexicalAnalysisStage(PipelineStage[LexicalAnalysisInput, LexicalAnalysisOutput]):
    """Tokenize, filter stop words, detect sections, extract preserved patterns."""

    @property
    def stage_name(self) -> str:
        return "lexical_analysis"

    def execute(self, input_data: LexicalAnalysisInput) -> LexicalAnalysisOutput:
        from pecs_query.query_parser import QueryParser
        result = QueryParser.parse(input_data.raw_query)
        return LexicalAnalysisOutput(result)


# ── Stage 2: Engineering Object Resolution (contract only) ────────────────


class EngineeringObjectResolutionInput:
    """Input: a fully constructed CanonicalQueryObject with parsed_terms populated."""

    def __init__(self, cqo) -> None:
        self.cqo = cqo


class EngineeringObjectResolutionOutput:
    """Output: the same CQO with candidate_objects populated."""

    def __init__(self, cqo) -> None:
        self.cqo = cqo


class EngineeringObjectResolutionStage(
    PipelineStage[EngineeringObjectResolutionInput, EngineeringObjectResolutionOutput]
):
    """Resolve lexical terms to candidate engineering objects.

    **Not yet implemented.**  This is an architectural placeholder.
    """

    @property
    def stage_name(self) -> str:
        return "engineering_object_resolution"

    def execute(
        self, input_data: EngineeringObjectResolutionInput
    ) -> EngineeringObjectResolutionOutput:
        # Pass-through: returns the CQO with empty candidate_objects.
        return EngineeringObjectResolutionOutput(input_data.cqo)


# ── Stage 3: Ontology Resolution (contract only) ──────────────────────────


class OntologyResolutionInput:
    def __init__(self, cqo) -> None:
        self.cqo = cqo


class OntologyResolutionOutput:
    def __init__(self, cqo) -> None:
        self.cqo = cqo


class OntologyResolutionStage(
    PipelineStage[OntologyResolutionInput, OntologyResolutionOutput]
):
    """Resolve repository vocabulary phrases to ontology-backed objects.

    **Not yet implemented.**  This is an architectural placeholder.
    """

    @property
    def stage_name(self) -> str:
        return "ontology_resolution"

    def execute(self, input_data: OntologyResolutionInput) -> OntologyResolutionOutput:
        return OntologyResolutionOutput(input_data.cqo)


# ── Stage 4: Object Expansion (contract only) ─────────────────────────────


class ObjectExpansionInput:
    def __init__(self, cqo) -> None:
        self.cqo = cqo


class ObjectExpansionOutput:
    def __init__(self, cqo) -> None:
        self.cqo = cqo


class ObjectExpansionStage(PipelineStage[ObjectExpansionInput, ObjectExpansionOutput]):
    """Expand seed objects through graph topology to find related objects.

    **Not yet implemented.**  This is an architectural placeholder.
    """

    @property
    def stage_name(self) -> str:
        return "object_expansion"

    def execute(self, input_data: ObjectExpansionInput) -> ObjectExpansionOutput:
        return ObjectExpansionOutput(input_data.cqo)


# ── Stage 5: Canonical Query Construction (contract only) ─────────────────


class CanonicalQueryConstructionInput:
    def __init__(self, cqo) -> None:
        self.cqo = cqo


class CanonicalQueryConstructionOutput:
    def __init__(self, cqo) -> None:
        self.cqo = cqo


class CanonicalQueryConstructionStage(
    PipelineStage[CanonicalQueryConstructionInput, CanonicalQueryConstructionOutput]
):
    """Finalise the CQO with defaulted fields, validated constraints, metadata.

    **Not yet implemented.**  This is an architectural placeholder.
    """

    @property
    def stage_name(self) -> str:
        return "canonical_query_construction"

    def execute(
        self, input_data: CanonicalQueryConstructionInput
    ) -> CanonicalQueryConstructionOutput:
        return CanonicalQueryConstructionOutput(input_data.cqo)


# ── Stage 6: Evidence Correlation (contract only) ─────────────────────────


class EvidenceCorrelationInput:
    def __init__(self, cqo, graph=None, registry=None,
                 locality_payload=None) -> None:
        self.cqo = cqo
        self.graph = graph
        self.registry = registry
        self.locality_payload = locality_payload


class EvidenceCorrelationOutput:
    def __init__(self, cqo, clusters=None) -> None:
        self.cqo = cqo
        self.clusters = clusters or []


class EvidenceCorrelationStage(
    PipelineStage[EvidenceCorrelationInput, EvidenceCorrelationOutput]
):
    """Correlate query terms against deterministic workspace evidence.

    **Not yet implemented as a stage.**  The existing ``EvidenceCorrelator``
    is called directly by ``PECSQueryPipeline`` and continues to work unchanged.
    """

    @property
    def stage_name(self) -> str:
        return "evidence_correlation"

    def execute(
        self, input_data: EvidenceCorrelationInput
    ) -> EvidenceCorrelationOutput:
        return EvidenceCorrelationOutput(input_data.cqo)


# ── Stage 7: Authority (contract only) ────────────────────────────────────


class AuthorityInput:
    def __init__(self, cqo, clusters=None, graph=None, registry=None) -> None:
        self.cqo = cqo
        self.clusters = clusters or []
        self.graph = graph
        self.registry = registry


class AuthorityOutput:
    def __init__(self, cqo, authority_report=None) -> None:
        self.cqo = cqo
        self.authority_report = authority_report


class AuthorityStage(PipelineStage[AuthorityInput, AuthorityOutput]):
    """Produce per-target authority scores with evidence breakdown.

    **Not yet implemented.**  This is an architectural placeholder.
    """

    @property
    def stage_name(self) -> str:
        return "authority"

    def execute(self, input_data: AuthorityInput) -> AuthorityOutput:
        return AuthorityOutput(input_data.cqo)


# ── Stage 8: Projection (contract only) ───────────────────────────────────


class ProjectionInput:
    def __init__(self, cqo, authority_report=None, graph=None) -> None:
        self.cqo = cqo
        self.authority_report = authority_report
        self.graph = graph


class ProjectionOutput:
    def __init__(self, cqo, projection=None) -> None:
        self.cqo = cqo
        self.projection = projection


class ProjectionStage(PipelineStage[ProjectionInput, ProjectionOutput]):
    """Shape the final projection response from authority and profile selection.

    **Not yet implemented.**  This is an architectural placeholder.
    """

    @property
    def stage_name(self) -> str:
        return "projection"

    def execute(self, input_data: ProjectionInput) -> ProjectionOutput:
        return ProjectionOutput(input_data.cqo)


class PECSQueryPipeline:
    """
    End-to-end deterministic PECS query pipeline.

    Transforms a list of architectural query terms into a Navigation Graph
    without prose, summarization, compression, or semantic search.
    """

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root.resolve()
        self.pecs_dir = self.workspace_root / ".pecs"
        self.artifact_provenance = {}
        self.artifact_read_status = {}

    def query(
        self,
        terms: List[str],
        max_clusters: int = 1,
        max_nodes: int = 40,
        max_depth: int = 2,
        quarantine: Optional[List[str]] = None,
        query_text: str = "",
    ) -> Dict[str, Any]:
        """
        Execute the query pipeline and return a Navigation Graph response.
        """
        if not terms:
            return {
                "query_terms": [],
                "error": "no query terms provided",
                "navigation_graph": None,
            }

        self.artifact_provenance = {}
        locality_payload = self._load_json("locality_index.json")
        topology_compact = self._load_json("topology_compact.json")
        source_index_payload = self._load_json("source_symbol_index.json")
        source_index = None
        source_candidates = []
        candidate_wiring_builder: Optional[NavigationGraphBuilder] = None
        if source_index_payload is None:
            source_index_path = self.pecs_dir / "source_symbol_index.json"
            source_index_status = {
                "state": "invalid" if source_index_path.exists() else "missing",
                "matched_symbol_count": 0,
            }
        else:
            try:
                from runtime.workspace.source_symbol_index import SourceSymbolIndex

                source_index = SourceSymbolIndex.from_payload(
                    self.workspace_root, source_index_payload
                )
                exact_candidates, exact_status = source_index.resolve_explicit_symbols(
                    query_text or " ".join(terms),
                    # Keep exact copies eligible for downstream evidence ranking.
                    max_candidates=None,
                )
                source_candidates = list(exact_candidates)
                source_index_status = dict(exact_status)
                # A code-shaped term is not necessarily a hard identity
                # request: technology names such as OpenCV and unresolved
                # CamelCase references remain useful discovery concepts.
                # If no exact current symbol resolves, continue through normal
                # term discovery. Those results remain advisory; validation
                # does not treat an unresolved name as a matched identity.
                if not exact_candidates:
                    from pecs_query.query_parser import QueryParser
                    from pecs_query.evidence_contract import (
                        explicit_class_symbols, explicit_symbols,
                    )

                    natural_terms = QueryParser.parse(
                        query_text or " ".join(terms)
                    ).terms
                    term_candidates, term_status = source_index.discover_query_terms(
                        natural_terms,
                        # Preserve every match from the already-bounded current
                        # source index until candidate-bound evidence scoring and
                        # the consumer response page have run. A lexical prefix
                        # must not discard a later, better-supported locality.
                        max_candidates=None,
                        explicit_class_names=explicit_class_symbols(
                            query_text or " ".join(terms)
                        ),
                        explicit_symbol_names=explicit_symbols(
                            query_text or " ".join(terms)
                        ),
                    )
                    source_candidates = []
                    for candidate in term_candidates:
                        candidate = dict(candidate)
                        candidate["candidate_kind"] = "current_source"
                        candidate["authority_type"] = "advisory"
                        candidate["advisory"] = True
                        candidate["recommendation"] = False
                        candidate["source_match_type"] = "query_term_overlap"
                        candidate["topology_state"] = "not_correlated"
                        candidate["history_state"] = "unknown"
                        candidate["runtime_status"] = "not_established"
                        candidate["evidence_state"] = {
                            "code": "current_source_verified",
                            "physical_identity": "current_ast_identifier",
                            "static_topology": "not_correlated",
                            "runtime": "not_established",
                            "history": "unknown",
                        }
                        candidate["evidence_summary"] = (
                            "Current AST symbol matched query terms "
                            + ", ".join(candidate.get("matched_query_terms", []))
                            + "; topology, runtime participation, and history "
                            "remain unestablished until exact evidence is correlated."
                        )
                        source_candidates.append(candidate)
                    source_index_status = {
                        "state": term_status.get("state", "unknown"),
                        "requested_symbol_count": exact_status.get(
                            "requested_symbol_count", 0
                        ),
                        "exact_symbol_match_count": 0,
                        "unresolved_explicit_symbol_state": exact_status.get("state"),
                        "matched_symbol_count": len(source_candidates),
                        "query_term_match_count": term_status.get(
                            "matched_candidate_count", len(source_candidates)
                        ),
                        "query_term_omitted_candidate_count": term_status.get(
                            "omitted_candidate_count", 0
                        ),
                        "stale_file_count": term_status.get("stale_file_count", 0),
                        "omitted_candidate_count": term_status.get(
                            "omitted_candidate_count", 0
                        ),
                        "order_basis": term_status.get("order_basis"),
                    }
                else:
                    source_index_status["exact_symbol_match_count"] = len(
                        exact_candidates
                    )
            except ValueError as exc:
                source_index_status = {
                    "state": "invalid",
                    "matched_symbol_count": 0,
                    "reason": str(exc),
                }

        def with_source_candidates(result: Dict[str, Any]) -> Dict[str, Any]:
            if candidate_wiring_builder is not None and source_candidates:
                self._attach_source_candidate_graph_wiring(
                    candidate_wiring_builder, source_candidates,
                )
            result["source_candidates"] = source_candidates
            result["source_index"] = source_index_status
            if source_index is not None:
                result["_source_symbol_index_manifest"] = {
                    "root": str(source_index.workspace_root),
                    "files": source_index.files,
                }
            return result

        # Artifact paths are untrusted: a poisoned locality index must never
        # surface another workspace's files (absolute, `..`, or symlink escape).
        if isinstance(locality_payload, dict):
            contained_payload = {}
            for key, value in locality_payload.items():
                if not isinstance(value, dict):
                    continue
                relative = contained_relative_path(
                    self.workspace_root, value.get("file", "")
                )
                if not relative:
                    continue
                entry = dict(value)
                entry["file"] = relative
                contained_payload[key] = entry
            locality_payload = contained_payload

        if not locality_payload or not topology_compact:
            return with_source_candidates({
                "query_terms": terms,
                "error": "missing required .pecs artifacts",
                "navigation_graph": None,
            })

        try:
            from pecs_query.evidence_contract import locality_identity as identity
            excluded = {identity(x) for x in (quarantine or [])}
            # Exclusions apply before correlation, seed selection and graph budgets.
            locality_payload = {k: v for k, v in locality_payload.items()
                                if isinstance(v, dict) and v.get("file")
                                and identity(k) not in excluded
                                and identity(v.get("file")) not in excluded}
            allowed = set(locality_payload)
            topology_compact = dict(topology_compact)
            topology_compact["edges"] = [e for e in topology_compact.get("edges", [])
                                         if e.get("from") in allowed and e.get("to") in allowed]
            topology_compact["entrypoints"] = [e for e in topology_compact.get("entrypoints", []) if e in allowed]
            graph = self._build_graph(locality_payload, topology_compact)
            registry = self._build_registry(graph)
            correlator = self._build_correlator(graph, registry, locality_payload)
            correlation_result = correlator.correlate(
                terms,
                max_clusters=max_clusters,
            )
            from pecs_query.evidence_contract import (
                STRUCTURAL_RELATION_TYPES,
                identity as token_identity,
                query_requirement_authority,
                query_requirements,
            )
            from pecs_query.query_parser import QueryParser
            requirements = query_requirements(query_text or " ".join(terms), locality_payload)
            # Keep direct structural edges as evidence; they do not confer identity.
            node_files = {node_id: node.source_file for node_id, node in graph.nodes.items()
                          if node.source_file}
            structural_adjacency = set()
            structural_evidence = []
            for edge in graph.edges.values():
                if edge.edge_type.value not in STRUCTURAL_RELATION_TYPES:
                    continue
                left = node_files.get(edge.source_node_id)
                right = node_files.get(edge.target_node_id)
                if left and right and left != right:
                    structural_adjacency.add(frozenset((left, right)))
                    structural_evidence.append({
                        **edge.to_dict(),
                        "source_file": left,
                        "target_file": right,
                    })
            authority = query_requirement_authority(
                query_text or " ".join(terms),
                locality_payload,
                structural_adjacency=structural_adjacency,
                structural_evidence=structural_evidence,
            )
            # Authoritative identities select the concrete class/method locality
            # inside an already-ranked file; they never widen the candidate set.
            identity_anchors = set()
            for name, info in authority.items():
                if info.get("kind") != "identity":
                    continue
                identity_anchors.add(token_identity(name))
                identity_anchors.update(token_identity(word) for word in name.split())
            identity_anchors.discard("")
            evidence = getattr(correlator, "_evidence", {}) or {}
            candidate_ids = sorted(graph.nodes)
            bounded_candidate_ids = candidate_ids[:500]
            candidate_evidence = {
                node_id: {
                    source: sorted(values)
                    for source, values in (evidence.get(node_id, {}) or {}).items()
                }
                for node_id in bounded_candidate_ids
                if node_id in evidence
            }
            bounded_candidates = set(bounded_candidate_ids)
            evidence_contributions_by_candidate = {}
            for cluster in correlation_result.clusters:
                for contribution in cluster.evidence_contributions:
                    if contribution.node_id in bounded_candidates:
                        evidence_contributions_by_candidate.setdefault(
                            contribution.node_id, []
                        ).append(contribution.to_dict())
            requirement_provenance = []
            for name in sorted(requirements):
                info = authority.get(name, {})
                requirement_terms = set(QueryParser.parse(name).terms)
                references = []
                for cluster in correlation_result.clusters:
                    for contribution in cluster.evidence_contributions:
                        if contribution.source_file not in requirements.get(name, []):
                            continue
                        matches = [
                            match for match in contribution.matches
                            if match.query_term in requirement_terms
                        ]
                        if not matches:
                            continue
                        references.append({
                            "node_id": contribution.node_id,
                            "evidence_source": contribution.evidence_source,
                            "query_terms": sorted({match.query_term for match in matches}),
                            "matched_values": sorted({match.matched_value for match in matches}),
                            "producer_node_ids": sorted({
                                match.producer_node_id for match in matches
                                if match.producer_node_id
                            }),
                        })
                requirement_provenance.append({
                    "requirement": name,
                    "alternatives": list(requirements.get(name, [])),
                    "kind": info.get("kind", ""),
                    "reason": info.get("reason", ""),
                    "resolution_mechanism": info.get("resolution_mechanism", ""),
                    "explicit_identity": bool(info.get("explicit_identity", False)),
                    "coverage_type": info.get("coverage_type", "discovery"),
                    "contribution_references": references,
                    "structural_support": info.get("structural_support", []),
                })

            functional_clusters = _build_functional_clusters(
                graph,
                correlation_result.clusters,
                correlator,
                terms,
            )

            # P6 selects from the caller-bounded correlation population. Structural
            # neighborhoods remain forensic evidence, without ranking precedence.
            def cluster_priority(cluster):
                return (
                    -cluster.cumulative_correlation_score,
                    cluster.primary_namespace,
                    cluster.cluster_id,
                )

            selection_mode = "correlation_result_clusters"
            ranked_clusters = sorted(correlation_result.clusters, key=cluster_priority)
            selected_clusters = ranked_clusters[:max_clusters]
            if not selected_clusters:
                return with_source_candidates({
                    "query_terms": terms,
                    "error": "no evidence clusters correlated",
                    "navigation_graph": None,
                    "query_requirements": requirements,
                    "query_requirement_authority": authority,
                "artifact_provenance": dict(self.artifact_provenance),
                    "forensic_trace": {
                        "query_text": query_text,
                        "candidate_universe": {"count": len(candidate_ids), "items": bounded_candidate_ids,
                                               "truncated": len(candidate_ids) > len(bounded_candidate_ids),
                                               "exclusions": sorted(excluded)},
                        "evidence_by_candidate": candidate_evidence,
                        "evidence_contributions_by_candidate": evidence_contributions_by_candidate,
                        "requirement_provenance": requirement_provenance,
                        "evidence_items_truncated": len(candidate_ids) > len(bounded_candidate_ids),
                        "initial_ranking": [], "selected_initial_ranking": [],
                        "functional_candidate_ranking": [],
                        "discarded_initial_ranking": [],
                        "selection_mode": selection_mode,
                    },
                })

            nav_builder = NavigationGraphBuilder(
                workspace_root=self.workspace_root,
                graph=graph,
                max_nodes=max_nodes,
                max_depth=max_depth,
                registry=registry,
                artifact_provenance=self.artifact_provenance,
                source_symbol_index=source_index,
            )
            nav_graph = nav_builder.build(
                selected_clusters,
                query_terms=terms,
                identity_anchors=identity_anchors,
            )
            candidate_wiring_builder = nav_builder

            return with_source_candidates({
                "query_terms": terms,
                "max_clusters": max_clusters,
                "max_nodes": max_nodes,
                "max_depth": max_depth,
                "correlation_cluster_count": len(correlation_result.clusters),
                "selected_cluster_count": len(selected_clusters),
                "navigation_graph": nav_graph.to_dict(),
                "query_requirements": requirements,
                "query_requirement_authority": authority,
                "artifact_provenance": dict(self.artifact_provenance),
                "forensic_trace": {
                    "query_text": query_text,
                    "candidate_universe": {
                        "count": len(candidate_ids),
                        "items": bounded_candidate_ids,
                        "truncated": len(candidate_ids) > len(bounded_candidate_ids),
                        "evidence_items_truncated": len(candidate_ids) > len(bounded_candidate_ids),
                        "exclusions": sorted(excluded),
                    },
                    "evidence_by_candidate": {**candidate_evidence, **{
                        node_id: {source: sorted(values) for source, values in evidence.get(node_id, {}).items()}
                        for node_id in nav_graph.nodes
                    }},
                    "evidence_contributions_by_candidate": evidence_contributions_by_candidate,
                    "incident_edges_by_candidate": {
                        node_id: edges
                        for cluster in correlation_result.clusters
                        for node_id, edges in cluster.incident_edges_by_node.items()
                        if node_id in bounded_candidates
                    },
                    "requirement_provenance": requirement_provenance,
                    "initial_ranking": [cluster.to_dict() for cluster in correlation_result.clusters],
                    "selected_initial_ranking": [cluster.to_dict() for cluster in selected_clusters],
                    "functional_candidate_ranking": [
                        cluster.to_dict() for cluster in sorted(functional_clusters, key=cluster_priority)
                    ],
                    "discarded_initial_ranking": [
                        cluster.to_dict() for cluster in ranked_clusters[max_clusters:]
                    ],
                    "selection_mode": selection_mode,
                    "query_task_reranking": {
                        "performed": False,
                        "signals": [],
                        "reason": (
                            "P6 orders caller-bounded correlation clusters by score, namespace, "
                            "and cluster_id; structural and requirement evidence remain provenance"
                        ),
                    },
                },
            })
        except Exception as exc:
            LOG.warning("PECS query pipeline failed: %s", exc)
            return with_source_candidates({
                "query_terms": terms,
                "error": str(exc),
                "navigation_graph": None,
            })

    def _attach_source_candidate_graph_wiring(
        self,
        nav_builder: NavigationGraphBuilder,
        candidates: List[Dict[str, Any]],
    ) -> int:
        """Attach existing full-graph paths to exact source-index candidates."""
        from runtime.workspace.source_symbol_index import _candidate_id
        from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

        root = self.workspace_root.resolve()
        graph = nav_builder.graph
        callable_edge_types = {
            "method_call", "callback_execution", "signal_slot",
            "signal_dispatch", "callback_dispatch", "dialog_launch",
            "subprocess_launch", "execution_chain", "dispatch_chain",
            "viewer_propagation", "overlay_propagation",
        }
        graph_nodes_by_qualified_name: Dict[str, List[Any]] = {}
        for graph_id, node in graph.nodes.items():
            if str(graph_id).startswith("PECS_ID:"):
                qualified_name = str(graph_id)[len("PECS_ID:"):]
                graph_nodes_by_qualified_name.setdefault(qualified_name, []).append(node)

        attached = 0
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            pointer = candidate.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            declared_root = pointer.get("workspace_root") or candidate.get("workspace_root")
            try:
                if not declared_root or Path(str(declared_root)).expanduser().resolve() != root:
                    continue
            except (OSError, RuntimeError, ValueError, TypeError):
                continue

            relative = contained_relative_path(
                root, pointer.get("file") or candidate.get("file") or candidate.get("probable_file")
            )
            span = candidate.get("line_range")
            span = span if isinstance(span, dict) else {}
            pointer_span = pointer.get("line_range")
            pointer_span = pointer_span if isinstance(pointer_span, dict) else {}
            if not relative or relative != str(candidate.get("file") or "") or span != pointer_span:
                continue
            start, end = span.get("start"), span.get("end")
            if (not isinstance(start, int) or isinstance(start, bool)
                    or not isinstance(end, int) or isinstance(end, bool)
                    or start < 1 or end < start):
                continue

            kind = str(candidate.get("node_type") or "")
            symbol_name = str(candidate.get("symbol_name") or "")
            source_hash = str(candidate.get("source_sha256") or "")
            if (kind not in {"class", "method", "function"} or not symbol_name
                    or len(source_hash) != 64 or not candidate_id):
                continue
            if _candidate_id(relative, {
                "kind": kind, "name": symbol_name, "line": start,
            }) != candidate_id:
                continue

            module_name = Path(relative).with_suffix("").as_posix().replace("/", ".")
            if module_name.endswith(".__init__"):
                module_name = module_name[:-len(".__init__")]
            qualified_name = f"{module_name}.{symbol_name}" if module_name else symbol_name
            graph_id = f"PECS_ID:{qualified_name}"
            graph_matches = [
                node for node in graph_nodes_by_qualified_name.get(qualified_name, [])
                if str(node.node_id) == graph_id
                and str(node.source_file or "").replace("\\", "/") == relative
                and node.node_type.value == kind
                and dict((node.metadata or {}).get("line_range") or {}) == span
                and str((node.metadata or {}).get("graph_source_sha256") or "") == source_hash
                and str((node.metadata or {}).get("source_sha256") or source_hash) == source_hash
                and str((node.metadata or {}).get("class") or "")
                    == str(candidate.get("probable_class") or "")
                and str((node.metadata or {}).get("method") or "")
                    == str(candidate.get("probable_method") or "")
            ]
            if len(graph_matches) != 1:
                continue
            graph_node = graph_matches[0]
            has_callable_incoming_edge = any(
                (edge := graph.edges.get(edge_id)) is not None
                and edge.target_node_id == graph_id
                and edge.edge_type.value in callable_edge_types
                for edge_id in graph_node.incoming_edges
            )
            if not has_callable_incoming_edge:
                continue

            wiring, wiring_summary = nav_builder._candidate_wiring(graph_id, [])
            evidence = candidate.get("candidate_bound_evidence")
            evidence = dict(evidence) if isinstance(evidence, dict) else {}
            evidence["candidate_wiring"] = wiring
            evidence["candidate_wiring_summary"] = wiring_summary
            verification_target = dict(candidate)
            verification_target["node_id"] = graph_id
            verification_target["same_scope_graph_node_id"] = graph_id
            if kind == "function":
                # Graph provenance stores free functions by their canonical
                # name/FQN; ``method_name`` is reserved for class methods.
                verification_target["probable_method"] = ""
            verification_target["candidate_bound_evidence"] = evidence
            if not PECSLiteRuntimeAdapter._verified_callable_graph_paths(
                verification_target, str(root),
                candidate_node_type_from_exact_join=kind,
            ):
                continue

            candidate["same_scope_graph_node_id"] = graph_id
            candidate["candidate_bound_evidence"] = evidence
            attached += 1
        return attached

    def _build_graph(
        self,
        locality_payload: Dict[str, Any],
        topology_compact: Dict[str, Any],
    ) -> Any:
        builder = WorkspaceGraphBuilder(self.workspace_root)
        entrypoints = []
        for entry_id in topology_compact.get("entrypoints", []):
            rel = (
                entry_id.replace("PECS_ID:", "")
                .replace(".", "/")
                + ".py"
            )
            relative = contained_relative_path(self.workspace_root, rel)
            if not relative:
                continue
            entrypoints.append(self.workspace_root / relative)

        return builder.build(
            reachable_files=set(),
            runtime_locality_payload=locality_payload,
            runtime_topology_edges=topology_compact.get("edges", []),
            entrypoints=entrypoints,
        )

    def _build_registry(self, graph: Any) -> Any:
        builder = WorkspaceRegistryBuilder(self.workspace_root)
        return builder.build(graph)

    def _build_correlator(
        self,
        graph: Any,
        registry: Any,
        locality_payload: Dict[str, Any],
    ) -> EvidenceCorrelator:
        correlator = EvidenceCorrelator(
            workspace_root=self.workspace_root,
            graph=graph,
            registry=registry,
            locality_payload=locality_payload,
        )
        correlator.build_index()
        return correlator

    def _load_json(self, filename: str) -> Optional[Dict[str, Any]]:
        relative = f".pecs/{filename.replace(chr(92), '/') }"
        try:
            raw, metadata = read_workspace_artifact(
                self.workspace_root, relative,
                max_bytes=managed_artifact_max_bytes(relative),
            )
        except ManagedArtifactReadError as exc:
            self.artifact_read_status[filename] = {
                "state": "missing" if exc.reason == "artifact_missing" else "unavailable",
                "reason": exc.reason,
            }
            return None
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.artifact_read_status[filename] = {"state": "invalid", "reason": "malformed_json"}
            return None
        self.artifact_provenance[filename] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mtime_ns": metadata.st_mtime_ns,
        }
        self.artifact_read_status[filename] = {"state": "loaded"}
        return payload
