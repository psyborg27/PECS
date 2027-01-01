from __future__ import annotations

import unittest
from pathlib import Path

from evidence_correlation.engines.evidence_correlator import EvidenceCorrelator
from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from execution_graph.graph.workspace_graph import Edge, EdgeType, Graph, Node, NodeType
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
from validation.evidence_correlation_validator import EvidenceCorrelationValidator


class TestEvidenceCorrelation(unittest.TestCase):
    """Smoke tests for the deterministic Evidence Correlation Engine."""

    def _build_graph(self) -> Graph:
        graph = Graph(workspace_root="/tmp/ws")

        nodes = [
            ("PECS_ID:app.main", NodeType.MODULE, "main", "app/main.py"),
            ("PECS_ID:app.daemon.worker", NodeType.MODULE, "worker", "app/daemon/worker.py"),
            ("PECS_ID:app.daemon.scheduler", NodeType.MODULE, "scheduler", "app/daemon/scheduler.py"),
            ("PECS_ID:lib.utils", NodeType.MODULE, "utils", "lib/utils.py"),
        ]
        for node_id, node_type, canonical_name, source_file in nodes:
            graph.register_node(
                Node(
                    node_id=node_id,
                    node_type=node_type,
                    canonical_name=canonical_name,
                    source_file=source_file,
                    module_path=node_id.replace("PECS_ID:", "").replace(".", "/"),
                )
            )

        graph.register_entrypoint("PECS_ID:app.main")

        edges = [
            ("PECS_ID:app.main", "PECS_ID:app.daemon.worker", EdgeType.IMPORT),
            ("PECS_ID:app.main", "PECS_ID:app.daemon.scheduler", EdgeType.IMPORT),
            ("PECS_ID:app.daemon.worker", "PECS_ID:lib.utils", EdgeType.IMPORT),
        ]
        for source, target, edge_type in edges:
            edge_id = f"{source}--{edge_type.value}--{target}"
            graph.register_edge(
                Edge(
                    edge_id=edge_id,
                    source_node_id=source,
                    target_node_id=target,
                    edge_type=edge_type,
                )
            )

        graph.update_graph_hash()
        return graph

    def test_correlator_returns_ranked_clusters(self) -> None:
        graph = self._build_graph()
        correlator = EvidenceCorrelator(
            Path("/tmp/ws"),
            graph,
            None,
            {},
        )
        correlator.build_index()
        result = correlator.correlate(["daemon", "worker"], max_clusters=5)

        self.assertTrue(result.clusters)
        self.assertLessEqual(len(result.clusters), 5)
        # Top cluster should be app package because it contains daemon/worker.
        self.assertEqual(result.clusters[0].root_package, "app")

    def test_validation_passes(self) -> None:
        graph = self._build_graph()
        correlator = EvidenceCorrelator(
            Path("/tmp/ws"),
            graph,
            None,
            {},
        )
        correlator.build_index()
        result = correlator.correlate(["daemon"], max_clusters=5)

        validator = EvidenceCorrelationValidator()
        report = validator.validate(result, max_clusters=5)
        self.assertTrue(report.valid)

    def test_clusters_sorted_by_score(self) -> None:
        graph = self._build_graph()
        correlator = EvidenceCorrelator(
            Path("/tmp/ws"),
            graph,
            None,
            {},
        )
        correlator.build_index()
        result = correlator.correlate(["worker"], max_clusters=5)

        scores = [cluster.cumulative_correlation_score for cluster in result.clusters]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_node_correlation_scores_survive_navigation_projection(self) -> None:
        graph = self._build_graph()
        correlator = EvidenceCorrelator(Path("/tmp/ws"), graph, None, {})
        correlator.build_index()
        result = correlator.correlate(["daemon", "worker"], max_clusters=5)

        cluster = result.clusters[0]
        self.assertTrue(cluster.node_correlation_scores)

        nav_graph = NavigationGraphBuilder(
            Path("/tmp/ws"), graph, max_nodes=10, max_depth=0
        ).build([cluster], query_terms=["daemon", "worker"])
        worker_id = "PECS_ID:app.daemon.worker"
        self.assertEqual(
            nav_graph.nodes[worker_id].metadata["correlation_score"],
            cluster.node_correlation_scores[worker_id],
        )

    def test_correlator_preserves_match_provenance_without_changing_scores(self) -> None:
        graph = self._build_graph()
        correlator = EvidenceCorrelator(Path("/tmp/ws"), graph, None, {})
        correlator.build_index()
        result = correlator.correlate(["worker"], max_clusters=5)

        worker_id = "PECS_ID:app.daemon.worker"
        cluster = next(item for item in result.clusters if worker_id in item.graph_nodes)
        contributions = [
            item for item in cluster.evidence_contributions
            if item.node_id == worker_id
        ]
        self.assertTrue(contributions)
        self.assertEqual(
            cluster.node_correlation_scores[worker_id],
            round(correlator._weighted_sum(
                correlator._score_node(correlator._evidence[worker_id], ["worker"])
            ), 6),
        )
        self.assertTrue(any(
            match.query_term == "worker"
            and match.normalized_term == "worker"
            and match.matched_value == "worker"
            and match.match_kind == "normalized_substring"
            for contribution in contributions
            for match in contribution.matches
        ))
        self.assertTrue(all(
            contribution.source_file == "app/daemon/worker.py"
            for contribution in contributions
        ))
        self.assertIn(
            "PECS_ID:app.main--import--PECS_ID:app.daemon.worker",
            [edge["edge_id"] for edge in contributions[0].incident_edges],
        )
        self.assertTrue(cluster.incident_edges_by_node[worker_id])

    def test_provenance_uses_scored_object_locality_and_exact_producer(self) -> None:
        graph = Graph(workspace_root="/tmp/ws")
        module_id = "PECS_ID:app.panel"
        class_id = "PECS_ID:app.panel.Panel"
        method_id = "PECS_ID:app.panel.Panel.refresh"
        function_id = "PECS_ID:app.functions.convert"
        external_id = "PECS_ID:app.external"
        graph.register_node(Node(
            module_id, NodeType.MODULE, "panel", source_file="app/panel.py",
            class_name="RepresentativeChild", method_name="mousePressEvent",
            metadata={"class": "NavigationRepresentative", "method": "other"},
        ))
        graph.register_node(Node(
            class_id, NodeType.CLASS, "Panel", class_name="Panel",
            method_name="representativeMethod", source_file="app/panel.py",
            metadata={"method": "navigationChild"},
        ))
        graph.register_node(Node(
            method_id, NodeType.METHOD, "refresh", class_name="Panel",
            method_name="refresh", source_file="app/panel.py",
        ))
        graph.register_node(Node(
            function_id, NodeType.FUNCTION, "convert", method_name="convert",
            source_file="app/functions.py",
        ))
        graph.register_node(Node(
            external_id, NodeType.MODULE, "external", source_file="app/external.py"
        ))
        for source, target, edge_type, confidence in (
            (module_id, method_id, EdgeType.OWNERSHIP, 0.37),
            (module_id, external_id, EdgeType.IMPORT, 0.61),
        ):
            graph.register_edge(Edge(
                edge_id=f"{source}--{edge_type.value}--{target}",
                source_node_id=source,
                target_node_id=target,
                edge_type=edge_type,
                confidence=confidence,
            ))

        locality = {
            module_id: {
                "file": "app/panel.py",
                "class": "RepresentativeChild",
                "method": "mousePressEvent",
                "symbols": [
                    {"name": "Panel.refresh", "kind": "function"},
                    {"name": "unresolvedChildName", "kind": "function"},
                ],
            },
            class_id: {
                "file": "app/panel.py",
                "class": "Panel",
                "method": "representativeMethod",
            },
        }
        correlator = EvidenceCorrelator(
            Path("/tmp/ws"), graph, locality_payload=locality
        )
        correlator.build_index()
        result = correlator.correlate(
            ["refresh", "unresolved", "Panel", "convert"], max_clusters=5
        )

        cluster = next(item for item in result.clusters if module_id in item.graph_nodes)
        module_contribution = next(
            item for item in cluster.evidence_contributions
            if item.node_id == module_id and item.evidence_source == "function_method_name"
        )
        self.assertEqual(module_contribution.source_file, "app/panel.py")
        self.assertEqual(module_contribution.class_name, "")
        self.assertEqual(module_contribution.method_name, "")
        exact_match = next(
            match for match in module_contribution.matches
            if match.matched_value == "Panel.refresh"
        )
        self.assertEqual(exact_match.producer_node_id, method_id)
        self.assertEqual(exact_match.producer_source_file, "app/panel.py")
        self.assertEqual(exact_match.producer_class_name, "Panel")
        self.assertEqual(exact_match.producer_method_name, "refresh")
        self.assertEqual(
            [edge["edge_id"] for edge in exact_match.producer_relation_edges],
            [f"{module_id}--ownership--{method_id}"],
        )

        unresolved_match = next(
            match for match in module_contribution.matches
            if match.matched_value == "unresolvedChildName"
        )
        self.assertIsNone(unresolved_match.to_dict()["producer_node_id"])
        self.assertEqual(unresolved_match.producer_relation_edges, [])

        class_contribution = next(
            item for item in cluster.evidence_contributions
            if item.node_id == class_id and item.evidence_source == "class_name"
        )
        self.assertEqual(class_contribution.class_name, "Panel")
        self.assertEqual(class_contribution.method_name, "")
        method_contribution = next(
            item for item in cluster.evidence_contributions
            if item.node_id == method_id and item.evidence_source == "function_method_name"
        )
        self.assertEqual(method_contribution.class_name, "Panel")
        self.assertEqual(method_contribution.method_name, "refresh")
        function_contribution = next(
            item for item in cluster.evidence_contributions
            if item.node_id == function_id
            and item.evidence_source == "function_method_name"
        )
        self.assertEqual(function_contribution.class_name, "")
        self.assertEqual(function_contribution.method_name, "convert")

        incident_ids = {edge["edge_id"] for edge in module_contribution.incident_edges}
        self.assertEqual(incident_ids, {
            f"{module_id}--ownership--{method_id}",
            f"{module_id}--import--{external_id}",
        })
        self.assertIsNone(module_contribution.selected_path_edge_ids)
        ownership_edge = next(
            edge for edge in module_contribution.incident_edges
            if edge["edge_id"] == f"{module_id}--ownership--{method_id}"
        )
        self.assertEqual(ownership_edge["confidence"], 0.37)
        self.assertFalse(ownership_edge["runtime_verified"])
        self.assertNotIn("history_evidence", ownership_edge)
        serialized = cluster.to_dict()
        self.assertIn("incident_edges_by_node", serialized)
        self.assertNotIn("supporting_edges_by_node", serialized)


if __name__ == "__main__":
    unittest.main()
