from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from evidence_correlation.engines.evidence_correlator import (
    EvidenceCorrelator,
    _EVIDENCE_WEIGHTS,
    _IDENTITY_EVIDENCE_SOURCES,
)
from evidence_correlation.models import EvidenceBreakdown, EvidenceCluster
from execution_graph.graph.workspace_graph import Graph, Node, NodeType
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder


class StageOneScoringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.graph = Graph(workspace_root="/tmp/stage-one")
        self.module_id = "PECS_ID:app.panel"
        self.graph.register_node(Node(
            node_id=self.module_id,
            node_type=NodeType.MODULE,
            canonical_name="panel",
            source_file="app/panel.py",
        ))
        self.correlator = EvidenceCorrelator(Path("/tmp/stage-one"), self.graph)

    def test_each_source_weight_is_applied_once(self) -> None:
        breakdown = EvidenceBreakdown(package_name=0.5)
        effective_denominator = max(
            _EVIDENCE_WEIGHTS[source] for source in _IDENTITY_EVIDENCE_SOURCES
        ) + sum(
            weight for source, weight in _EVIDENCE_WEIGHTS.items()
            if source not in _IDENTITY_EVIDENCE_SOURCES
        )
        self.assertAlmostEqual(
            self.correlator._weighted_sum(breakdown),
            0.5 * _EVIDENCE_WEIGHTS["package_name"] / effective_denominator,
        )

    def test_identity_manifestations_are_one_dimension(self) -> None:
        one_identity_match = EvidenceBreakdown(package_name=1.0)
        all_identity_matches = EvidenceBreakdown(**{
            source: 1.0 for source in _IDENTITY_EVIDENCE_SOURCES
        })
        self.assertEqual(
            self.correlator._weighted_sum(one_identity_match),
            self.correlator._weighted_sum(all_identity_matches),
        )

    def test_distinct_relationship_evidence_remains_additive(self) -> None:
        identity_only = EvidenceBreakdown(package_name=1.0)
        with_relationship = EvidenceBreakdown(
            package_name=1.0, import_locality=1.0,
        )
        self.assertGreater(
            self.correlator._weighted_sum(with_relationship),
            self.correlator._weighted_sum(identity_only),
        )

    def test_relationships_can_outweigh_repeated_identity_manifestations(self) -> None:
        repeated_identity = EvidenceBreakdown(**{
            source: 1.0 for source in _IDENTITY_EVIDENCE_SOURCES
        })
        distinct_relationships = EvidenceBreakdown(
            import_locality=1.0,
            export_locality=1.0,
        )
        self.assertGreater(
            self.correlator._weighted_sum(distinct_relationships),
            self.correlator._weighted_sum(repeated_identity),
        )


class StageOnePhysicalLocalityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source_file = self.root / "app" / "panel.py"
        self.source_file.parent.mkdir(parents=True)
        self.source_file.write_text(
            "class Panel:\n"
            "    def refresh(self):\n"
            "        return 1\n"
            "\n"
            "    def reset(self):\n"
            "        return 2\n"
            "\n"
            "def convert():\n"
            "    return 3\n",
            encoding="utf-8",
        )
        self.graph = Graph(workspace_root=str(self.root))
        self.module_id = "PECS_ID:app.panel"
        self.class_id = "PECS_ID:app.panel.Panel"
        self.refresh_id = "PECS_ID:app.panel.Panel.refresh"
        self.reset_id = "PECS_ID:app.panel.Panel.reset"
        self.function_id = "PECS_ID:app.panel.convert"
        nodes = (
            Node(self.module_id, NodeType.MODULE, "panel", source_file="app/panel.py",
                 class_name="Panel", method_name="refresh"),
            Node(self.class_id, NodeType.CLASS, "Panel", source_file="app/panel.py",
                 class_name="Panel", method_name="refresh"),
            Node(self.refresh_id, NodeType.METHOD, "refresh", source_file="app/panel.py",
                 class_name="Panel", method_name="refresh"),
            Node(self.reset_id, NodeType.METHOD, "reset", source_file="app/panel.py",
                 class_name="Panel", method_name="reset"),
            Node(self.function_id, NodeType.FUNCTION, "convert", source_file="app/panel.py",
                 class_name="Panel", method_name="refresh"),
        )
        for node in nodes:
            self.graph.register_node(node)

    def _builder(self, scores: dict[str, float]) -> NavigationGraphBuilder:
        cluster = EvidenceCluster(
            cluster_id="stage-one",
            primary_namespace="app",
            root_package="app",
            graph_nodes=sorted(scores),
            node_correlation_scores=dict(scores),
            evidence_breakdown=EvidenceBreakdown(),
            cumulative_correlation_score=1.0,
        )
        return NavigationGraphBuilder(self.root, self.graph, max_nodes=20, max_depth=0), cluster

    def test_method_function_and_class_keep_authoritative_identity(self) -> None:
        correlator = EvidenceCorrelator(self.root, self.graph)
        self.assertEqual(correlator._node_locality(self.refresh_id),
                         ("app/panel.py", "Panel", "refresh"))
        self.assertEqual(correlator._node_locality(self.function_id),
                         ("app/panel.py", "", "convert"))
        builder = NavigationGraphBuilder(self.root, self.graph, max_nodes=20, max_depth=0)
        self.assertEqual(builder._own_object(self.graph.nodes[self.class_id]), ("Panel", ""))
        self.assertEqual(builder._own_object(self.graph.nodes[self.refresh_id]),
                         ("Panel", "refresh"))
        self.assertEqual(builder._own_object(self.graph.nodes[self.function_id]),
                         ("", "convert"))

    def test_module_child_metadata_does_not_invent_specificity(self) -> None:
        builder = NavigationGraphBuilder(self.root, self.graph, max_nodes=20, max_depth=0)
        self.assertEqual(builder._own_object(self.graph.nodes[self.module_id]), ("", ""))
        nav, cluster = self._builder({self.module_id: 0.7})
        projected = nav.build([cluster], query_terms=["panel"])
        node = projected.nodes[self.module_id]
        self.assertEqual(node.metadata["class_name"], "")
        self.assertEqual(node.metadata["method_name"], "")
        self.assertIsNone(node.metadata["resolved_symbol"])
        self.assertEqual(node.line_range.to_dict(), {"start": 1, "end": 9})

    def test_file_only_candidate_stays_file_level(self) -> None:
        nav, cluster = self._builder({self.module_id: 0.7})
        projected = nav.build([cluster], query_terms=["refresh"])
        node = projected.nodes[self.module_id]
        self.assertEqual((node.metadata["class_name"], node.metadata["method_name"]),
                         ("", ""))
        self.assertEqual(node.line_range.to_dict(), {"start": 1, "end": 9})

    def test_distinct_supported_methods_survive_in_one_file(self) -> None:
        nav, cluster = self._builder({
            self.module_id: 0.9,
            self.class_id: 0.5,
            self.refresh_id: 0.7,
            self.reset_id: 0.6,
        })
        projected = nav.build([cluster], query_terms=["refresh", "reset"])
        self.assertNotIn(self.module_id, projected.nodes)
        self.assertIn(self.class_id, projected.nodes)
        self.assertIn(self.refresh_id, projected.nodes)
        self.assertIn(self.reset_id, projected.nodes)
        self.assertEqual(projected.nodes[self.refresh_id].line_range.to_dict(),
                         {"start": 2, "end": 3})
        self.assertEqual(projected.nodes[self.reset_id].line_range.to_dict(),
                         {"start": 5, "end": 6})

    def test_duplicate_physical_locality_is_deterministic(self) -> None:
        scores = {self.module_id: 0.9, self.class_id: 0.5,
                  self.refresh_id: 0.7, self.reset_id: 0.6}
        first_builder, cluster = self._builder(scores)
        second_builder, _ = self._builder(scores)
        first = first_builder.build([cluster], query_terms=["refresh", "reset"]).to_dict()
        second = second_builder.build([cluster], query_terms=["refresh", "reset"]).to_dict()
        self.assertEqual(first, second)

    def test_cold_start_correlation_needs_no_runtime_or_history(self) -> None:
        correlator = EvidenceCorrelator(self.root, self.graph)
        result = correlator.correlate(["panel"], max_clusters=3)
        self.assertTrue(result.clusters)
        self.assertTrue(any(self.module_id in cluster.graph_nodes
                            for cluster in result.clusters))


if __name__ == "__main__":
    unittest.main()