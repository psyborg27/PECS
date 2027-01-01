from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from evidence_correlation.models import (
    EvidenceBreakdown,
    EvidenceCluster,
    EvidenceContribution,
    EvidenceMatch,
)
from execution_graph.graph.workspace_graph import Edge, EdgeType, Graph, Node, NodeType
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder


class CandidateBoundEvidenceStageTwoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        source = self.root / "app" / "panel.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            "class Panel:\n"
            "    def refresh(self):\n"
            "        return 1\n"
            "\n"
            "    def reset(self):\n"
            "        return 2\n",
            encoding="utf-8",
        )
        self.graph = Graph(workspace_root=str(self.root))
        self.class_id = "PECS_ID:app.panel.Panel"
        self.candidate_a = "PECS_ID:app.panel.Panel.refresh"
        self.candidate_b = "PECS_ID:app.panel.Panel.reset"
        self.graph.register_node(Node(
            self.class_id, NodeType.CLASS, "Panel", source_file="app/panel.py",
            class_name="Panel",
        ))
        for node_id, name in ((self.candidate_a, "refresh"),
                              (self.candidate_b, "reset")):
            self.graph.register_node(Node(
                node_id, NodeType.METHOD, name, source_file="app/panel.py",
                class_name="Panel", method_name=name,
            ))
        self.edge = Edge(
            edge_id=f"{self.candidate_a}--method_call--{self.candidate_b}",
            source_node_id=self.candidate_a,
            target_node_id=self.candidate_b,
            edge_type=EdgeType.METHOD_CALL,
        )
        self.graph.register_edge(self.edge)
        self.contribution_a = self._contribution(
            self.candidate_a, "function_method_name", "refresh", "refresh",
        )
        self.contribution_b = self._contribution(
            self.candidate_b, "function_method_name", "reset", "reset",
        )
        self.cluster = EvidenceCluster(
            cluster_id="one-shared-cluster",
            primary_namespace="app",
            root_package="app",
            graph_nodes=[self.candidate_a, self.candidate_b],
            evidence_breakdown=EvidenceBreakdown(function_method_name=1.0),
            evidence_contributions=[self.contribution_a, self.contribution_b],
            incident_edges_by_node={
                self.candidate_a: [self.edge.to_dict()],
                self.candidate_b: [self.edge.to_dict()],
            },
            node_correlation_scores={self.candidate_a: 0.6, self.candidate_b: 0.4},
            cumulative_correlation_score=1.0,
        )

    @staticmethod
    def _contribution(node_id: str, source: str, term: str, value: str) -> EvidenceContribution:
        return EvidenceContribution(
            node_id=node_id,
            evidence_source=source,
            source_file="app/panel.py",
            class_name="Panel",
            method_name=value,
            correlation_contribution=0.5,
            matches=[EvidenceMatch(
                query_term=term,
                normalized_term=term,
                matched_value=value,
                producer_node_id=node_id,
                producer_source_file="app/panel.py",
                producer_class_name="Panel",
                producer_method_name=value,
            )],
            incident_edges=[],
        )

    def _build(self):
        return NavigationGraphBuilder(
            self.root, self.graph, max_nodes=10, max_depth=0,
        ).build([self.cluster], query_terms=["refresh", "reset"])

    def test_two_candidates_in_one_cluster_keep_only_their_own_discovery(self) -> None:
        nav = self._build()
        evidence_a = nav.nodes[self.candidate_a].metadata["candidate_bound_evidence"]
        evidence_b = nav.nodes[self.candidate_b].metadata["candidate_bound_evidence"]
        self.assertEqual(
            {m["matched_value"] for c in evidence_a["clusters"]
             for item in c["contributions"] for m in item["matches"]},
            {"refresh"},
        )
        self.assertEqual(
            {m["matched_value"] for c in evidence_b["clusters"]
             for item in c["contributions"] for m in item["matches"]},
            {"reset"},
        )
        self.assertNotIn("reset", {
            m["matched_value"] for c in evidence_a["clusters"]
            for item in c["contributions"] for m in item["matches"]
        })
        self.assertNotIn("refresh", {
            m["matched_value"] for c in evidence_b["clusters"]
            for item in c["contributions"] for m in item["matches"]
        })

    def test_relationship_preserves_type_and_both_physical_objects(self) -> None:
        nav = self._build()
        for candidate in (self.candidate_a, self.candidate_b):
            edges = nav.nodes[candidate].metadata["candidate_bound_evidence"]["clusters"][0]["incident_edges"]
            relation = next(edge for edge in edges if edge["edge_id"] == self.edge.edge_id)
            self.assertEqual(relation["edge_type"], "method_call")
            self.assertEqual(relation["source_node_id"], self.candidate_a)
            self.assertEqual(relation["target_node_id"], self.candidate_b)

    def test_topology_is_separate_from_discovery_and_never_fills_neighbor_evidence(self) -> None:
        nav = self._build()
        envelope = nav.nodes[self.candidate_a].metadata["candidate_bound_evidence"]
        block = envelope["clusters"][0]
        sources = {item["evidence_source"] for item in block["contributions"]}
        self.assertEqual(sources, {"function_method_name"})
        self.assertTrue(block["incident_edges"])
        self.assertEqual(envelope["candidate_node_id"], self.candidate_a)

    def test_connected_neighbor_is_not_promoted_to_query_candidate(self) -> None:
        selected_only = EvidenceCluster(
            cluster_id="candidate-a-only",
            primary_namespace="app",
            root_package="app",
            graph_nodes=[self.candidate_a],
            evidence_contributions=[self.contribution_a],
            incident_edges_by_node={self.candidate_a: [self.edge.to_dict()]},
            node_correlation_scores={self.candidate_a: 0.6},
            evidence_breakdown=EvidenceBreakdown(function_method_name=1.0),
            cumulative_correlation_score=0.6,
        )
        nav = NavigationGraphBuilder(
            self.root, self.graph, max_nodes=10, max_depth=1,
        ).build([selected_only], query_terms=["refresh"])
        neighbor = nav.nodes[self.candidate_b]
        self.assertNotIn("correlation_score", neighbor.metadata)
        self.assertIsNone(neighbor.metadata.get("candidate_bound_evidence"))

    def test_same_file_methods_remain_distinct_and_keep_current_ranges(self) -> None:
        nav = self._build()
        self.assertEqual(nav.nodes[self.candidate_a].file_path, "app/panel.py")
        self.assertEqual(nav.nodes[self.candidate_a].line_range.to_dict(), {"start": 2, "end": 3})
        self.assertEqual(nav.nodes[self.candidate_b].file_path, "app/panel.py")
        self.assertEqual(nav.nodes[self.candidate_b].line_range.to_dict(), {"start": 5, "end": 6})

    def test_candidate_evidence_is_bounded_to_candidate_not_cluster_or_graph(self) -> None:
        nav = self._build()
        envelope = nav.nodes[self.candidate_a].metadata["candidate_bound_evidence"]
        block = envelope["clusters"][0]
        self.assertEqual(set(block), {
            "cluster_id", "node_correlation_score", "contributions", "incident_edge_count",
            "incident_edges_truncated", "incident_edges",
        })
        self.assertNotIn("graph_nodes", envelope)
        self.assertNotIn("edges", envelope)
        self.assertLess(len(json.dumps(envelope, sort_keys=True)), 4_000)
        self.assertEqual(envelope["optional_evidence"],
                         {"runtime": "unknown", "history": "unknown"})

    def test_large_evidence_detail_is_compact_and_reports_omissions(self) -> None:
        matches = [EvidenceMatch(
            query_term=f"term-{index}", normalized_term=f"term-{index}",
            matched_value=f"matched-value-{index}", producer_node_id=self.candidate_a,
            producer_relation_edges=[{
                **self.edge.to_dict(), "metadata": {"large_detail": "x" * 1000},
            } for _ in range(10)],
        ) for index in range(40)]
        contribution = EvidenceContribution(
            node_id=self.candidate_a, evidence_source="function_method_name",
            source_file="app/panel.py", class_name="Panel", method_name="refresh",
            correlation_contribution=0.8, matches=matches,
        )
        cluster = EvidenceCluster(
            cluster_id="large", primary_namespace="app", root_package="app",
            graph_nodes=[self.candidate_a], evidence_contributions=[contribution],
            incident_edges_by_node={self.candidate_a: [
                {**self.edge.to_dict(), "metadata": {"large_detail": "y" * 1000}}
                for _ in range(20)
            ]},
            node_correlation_scores={self.candidate_a: 0.8},
        )
        envelope = NavigationGraphBuilder._candidate_bound_evidence(
            self.candidate_a, [cluster], [
                *(f"term-{index}" for index in range(40)),
                *(f"missing-{index}" for index in range(20)),
            ],
        )
        projected = envelope["clusters"][0]
        detail = projected["contributions"][0]
        self.assertEqual(detail["match_count"], 40)
        self.assertTrue(detail["matches_truncated"])
        self.assertEqual(len(detail["matches"]), 1)
        match = detail["matches"][0]
        self.assertEqual(match["producer_relation_edge_count"], 10)
        self.assertTrue(match["producer_relation_edges_truncated"])
        self.assertNotIn("metadata", match["producer_relation_edges"][0])
        self.assertEqual(projected["incident_edge_count"], 20)
        self.assertTrue(projected["incident_edges_truncated"])
        self.assertEqual(envelope["unmatched_query_term_count"], 20)
        self.assertTrue(envelope["unmatched_query_terms_truncated"])
        self.assertEqual(len(envelope["unmatched_query_terms"]), 16)
        self.assertLess(len(json.dumps(envelope)), 20_000)

    def test_static_only_candidate_remains_present_without_penalty(self) -> None:
        nav = self._build()
        for candidate in (self.candidate_a, self.candidate_b):
            envelope = nav.nodes[candidate].metadata["candidate_bound_evidence"]
            self.assertIn(candidate, nav.nodes)
            self.assertEqual(envelope["optional_evidence"]["runtime"], "unknown")
            self.assertEqual(envelope["optional_evidence"]["history"], "unknown")


if __name__ == "__main__":
    unittest.main()
