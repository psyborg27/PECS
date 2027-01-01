"""Selected-cluster → target evidence handoff repair.

Proves that candidate-bound evidence from the selected correlation clusters
survives the handoff to navigation nodes and adapter projection targets,
that attribution is target-specific, and that P6/P8 behaviour is unchanged.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from evidence_correlation.models import (
    EvidenceBreakdown,
    EvidenceCluster,
    EvidenceContribution,
    EvidenceMatch,
)
from execution_graph.graph.workspace_graph import Edge, EdgeType, Graph, Node, NodeType
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
from integrations.pecs_context_validation import ContextValidityChecker
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


def _match(term: str, value: str, producer: str, file: str,
           cls: str = "", method: str = "") -> EvidenceMatch:
    return EvidenceMatch(
        query_term=term,
        normalized_term=term,
        matched_value=value,
        match_kind="normalized_substring",
        producer_node_id=producer,
        producer_source_file=file,
        producer_class_name=cls,
        producer_method_name=method,
        producer_relation_edges=[],
    )


def _contribution(node_id: str, source: str, file: str, term: str,
                  value: str, score: float,
                  cls: str = "", method: str = "") -> EvidenceContribution:
    return EvidenceContribution(
        node_id=node_id,
        evidence_source=source,
        source_file=file,
        class_name=cls,
        method_name=method,
        correlation_contribution=score,
        matches=[_match(term, value, node_id, file, cls, method)],
    )


class _TwoFileFixture:
    """Two files/classes, two selected clusters with distinct contributions."""

    PANEL_CLASS = "PECS_ID:app.panel.TargetPanel"
    PANEL_METHOD = "PECS_ID:app.panel.TargetPanel.refreshNeedle"
    SETTINGS_CLASS = "PECS_ID:app.settings.SettingsPanel"
    SETTINGS_METHOD = "PECS_ID:app.settings.SettingsPanel.applyTheme"

    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name).resolve()
        panel = self.root / "app" / "panel.py"
        panel.parent.mkdir(parents=True)
        panel.write_text(
            "class TargetPanel:\n"
            "    def refreshNeedle(self):\n"
            "        return 1\n",
            encoding="utf-8",
        )
        settings = self.root / "app" / "settings.py"
        settings.write_text(
            "class SettingsPanel:\n"
            "    def applyTheme(self):\n"
            "        return 2\n",
            encoding="utf-8",
        )
        self.graph = Graph(workspace_root=str(self.root))
        nodes = [
            (self.PANEL_CLASS, NodeType.CLASS, "TargetPanel", "app/panel.py",
             "TargetPanel", ""),
            (self.PANEL_METHOD, NodeType.METHOD, "refreshNeedle", "app/panel.py",
             "TargetPanel", "refreshNeedle"),
            (self.SETTINGS_CLASS, NodeType.CLASS, "SettingsPanel", "app/settings.py",
             "SettingsPanel", ""),
            (self.SETTINGS_METHOD, NodeType.METHOD, "applyTheme", "app/settings.py",
             "SettingsPanel", "applyTheme"),
        ]
        for node_id, node_type, canonical, file, class_name, method_name in nodes:
            self.graph.register_node(Node(
                node_id=node_id, node_type=node_type, canonical_name=canonical,
                source_file=file, class_name=class_name, method_name=method_name,
                module_path=node_id.removeprefix("PECS_ID:").rsplit(".", 1)[0],
            ))
        self.graph.update_graph_hash()

    def cleanup(self) -> None:
        self._temp.cleanup()

    def clusters(self) -> List[EvidenceCluster]:
        return [
            EvidenceCluster(
                cluster_id="panel-cluster",
                primary_namespace="app",
                root_package="app",
                graph_nodes=sorted([self.PANEL_CLASS, self.PANEL_METHOD]),
                evidence_breakdown=EvidenceBreakdown(),
                evidence_contributions=[
                    _contribution(self.PANEL_CLASS, "class_name", "app/panel.py",
                                  "panel", "TargetPanel", 0.4, cls="TargetPanel"),
                    _contribution(self.PANEL_METHOD, "function_method_name",
                                  "app/panel.py", "needle", "refreshNeedle", 0.35,
                                  cls="TargetPanel", method="refreshNeedle"),
                ],
                node_correlation_scores={self.PANEL_CLASS: 0.0, self.PANEL_METHOD: 0.35},
                cumulative_correlation_score=0.75,
            ),
            EvidenceCluster(
                cluster_id="settings-cluster",
                primary_namespace="app",
                root_package="app",
                graph_nodes=sorted([self.SETTINGS_CLASS, self.SETTINGS_METHOD]),
                evidence_breakdown=EvidenceBreakdown(),
                evidence_contributions=[
                    _contribution(self.SETTINGS_METHOD, "function_method_name",
                                  "app/settings.py", "theme", "applyTheme", 0.3,
                                  cls="SettingsPanel", method="applyTheme"),
                ],
                node_correlation_scores={self.SETTINGS_CLASS: 0.1,
                                         self.SETTINGS_METHOD: 0.3},
                cumulative_correlation_score=0.3,
            ),
        ]

    def build(self) -> Any:
        return NavigationGraphBuilder(
            self.root, self.graph, max_nodes=10, max_depth=0,
        ).build(self.clusters(), query_terms=["needle", "theme", "cloud"])


class CandidateEvidenceHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = _TwoFileFixture()
        self.addCleanup(self.fixture.cleanup)
        self.nav = self.fixture.build()

    def _envelope(self, node_id: str) -> Dict[str, Any]:
        node = self.nav.nodes[node_id]
        return node.metadata.get("candidate_bound_evidence")

    def test_candidate_evidence_survives_cluster_to_target_handoff(self) -> None:
        envelope = self._envelope(self.fixture.PANEL_METHOD)
        self.assertIsNotNone(envelope)
        block = envelope["clusters"][0]
        self.assertEqual(block["cluster_id"], "panel-cluster")
        self.assertEqual(block["node_correlation_score"], 0.35)
        self.assertNotIn("cluster_correlation_score", block)
        self.assertNotIn("primary_namespace", block)
        sources = {c["evidence_source"] for c in block["contributions"]}
        self.assertEqual(sources, {"function_method_name"})
        contribution = block["contributions"][0]
        self.assertEqual(envelope["candidate_node_id"], self.fixture.PANEL_METHOD)
        match = contribution["matches"][0]
        self.assertEqual(match["query_term"], "needle")
        self.assertEqual(match["matched_value"], "refreshNeedle")
        self.assertEqual(match["producer_node_id"], self.fixture.PANEL_METHOD)
        self.assertEqual(
            envelope["source_provenance"]["source_objects"][self.fixture.PANEL_METHOD]["source_file"],
            "app/panel.py",
        )

    def test_attribution_is_target_specific(self) -> None:
        envelope = self._envelope(self.fixture.PANEL_METHOD)
        self.assertEqual(envelope["candidate_node_id"], self.fixture.PANEL_METHOD)
        for block in envelope["clusters"]:
            for contribution in block["contributions"]:
                self.assertTrue(contribution["evidence_source"])

    def test_evidence_not_copied_across_unrelated_targets(self) -> None:
        panel_envelope = self._envelope(self.fixture.PANEL_METHOD)
        settings_envelope = self._envelope(self.fixture.SETTINGS_METHOD)
        self.assertIsNotNone(settings_envelope)
        self.assertEqual(settings_envelope["clusters"][0]["cluster_id"],
                         "settings-cluster")
        panel_values = {
            match["matched_value"]
            for block in panel_envelope["clusters"]
            for contribution in block["contributions"]
            for match in contribution["matches"]
        }
        settings_values = {
            match["matched_value"]
            for block in settings_envelope["clusters"]
            for contribution in block["contributions"]
            for match in contribution["matches"]
        }
        self.assertIn("refreshNeedle", panel_values)
        self.assertIn("applyTheme", settings_values)
        self.assertNotIn("refreshNeedle", settings_values)
        self.assertNotIn("applyTheme", panel_values)

    def test_unmatched_parsed_terms_are_diagnostic_only(self) -> None:
        envelope = self._envelope(self.fixture.PANEL_METHOD)
        self.assertEqual(envelope["matched_query_terms"], ["needle"])
        self.assertEqual(sorted(envelope["unmatched_query_terms"]),
                         ["cloud", "theme"])
        # No negative-evidence fields are manufactured.
        self.assertNotIn("negative_terms", envelope)
        self.assertNotIn("penalty", envelope)
        for block in envelope["clusters"]:
            self.assertNotIn("rejected_terms", block)

    def test_missing_path_runtime_episodic_evidence_stays_unknown(self) -> None:
        envelope = self._envelope(self.fixture.PANEL_METHOD)
        self.assertEqual(envelope["candidate_bound_path"], "unavailable")
        self.assertEqual(envelope["optional_evidence"],
                         {"runtime": "unknown", "history": "unknown"})

    def test_candidate_envelope_omits_cluster_and_graph_payloads(self) -> None:
        envelope = self._envelope(self.fixture.PANEL_METHOD)
        block = envelope["clusters"][0]
        self.assertEqual(set(block), {
            "cluster_id", "node_correlation_score", "contributions", "incident_edge_count",
            "incident_edges_truncated", "incident_edges",
        })
        self.assertNotIn("graph_nodes", envelope)
        self.assertNotIn("edges", envelope)

    def test_expansion_node_without_cluster_provenance_gets_none(self) -> None:
        # A node that no selected cluster contains must not fabricate evidence.
        envelope = NavigationGraphBuilder._candidate_bound_evidence(
            "PECS_ID:app.panel.Nothing", [], ["needle"],
        )
        self.assertIsNone(envelope)

    def test_forensic_serialization_is_deterministic(self) -> None:
        first = self.fixture.build().to_dict()
        second = self.fixture.build().to_dict()
        self.assertEqual(first, second)
        self.assertEqual(json.dumps(first, sort_keys=True),
                         json.dumps(second, sort_keys=True))


class AdapterEnvelopePropagationTests(unittest.TestCase):
    def test_runtime_target_carries_candidate_bound_evidence(self) -> None:
        envelope = {
            "clusters": [{"cluster_id": "panel-cluster",
                          "cluster_correlation_score": 0.75,
                          "primary_namespace": "app",
                          "node_correlation_score": 0.35,
                          "contributions": [], "incident_edges": []}],
            "matched_query_terms": ["needle"],
            "unmatched_query_terms": ["cloud"],
            "candidate_bound_path": "unavailable",
            "unavailable_evidence": {"runtime": "unavailable",
                                     "episodic": "unavailable"},
        }
        pipeline_result = {
            "query_terms": ["needle"],
            "correlation_cluster_count": 1,
            "selected_cluster_count": 1,
            "navigation_graph": {
                "nodes": {
                    "PECS_ID:app.panel.TargetPanel.refreshNeedle": {
                        "file_path": "app/panel.py",
                        "node_type": "method",
                        "line_range": {"start": 2, "end": 3},
                        "metadata": {
                            "correlation_score": 0.35,
                            "confidence": 0.9,
                            "class_name": "TargetPanel",
                            "method_name": "refreshNeedle",
                            "candidate_bound_evidence": envelope,
                        },
                    },
                },
                "edges": {},
                "metadata": {},
            },
        }
        identity = {
            "model_name": "", "model_source": "", "provider": "",
            "profile_class": "small", "local_vs_frontier": "local",
            "reasoning_capability_class": "small",
            "unknown_model_identity": True, "missing_fields": [],
        }

        class FakePipeline:
            def __init__(self, workspace_path):
                self.workspace_path = workspace_path

            def query(self, **kwargs):
                return pipeline_result

        from unittest.mock import patch
        with patch("pecs_query.pipeline.PECSQueryPipeline", return_value=FakePipeline(None)):
            projection = PECSLiteRuntimeAdapter._build_projection_from_pipeline(
                workspace_root=".", query="needle",
                identity=identity, query_source="test",
                capability_bundle={"projection_profile": {"profile": "small_local"},
                                   "model_detection": {}},
                include_diagnostics=True,
            )
        target = projection["runtime_targets"][0]
        self.assertEqual(target["candidate_bound_evidence"], envelope)

    def test_distinct_method_localities_in_one_file_reach_separate_targets(self) -> None:
        fixture = _TwoFileFixture()
        self.addCleanup(fixture.cleanup)
        nav = fixture.build().to_dict()
        nodes = {
            node_id: node for node_id, node in nav["nodes"].items()
            if node.get("node_type") == "method"
        }
        for index, node in enumerate(nodes.values(), 1):
            node["metadata"]["correlation_score"] = 0.5 / index
            node["metadata"]["candidate_bound_evidence"] = {
                "clusters": [], "matched_query_terms": [str(index)],
            }

        pipeline_result = {
            "query_terms": ["needle", "theme"],
            "query_requirements": {},
            "navigation_graph": {"nodes": nodes, "edges": {}, "metadata": {}},
        }
        identity = {
            "model_name": "test", "model_source": "test", "provider": "test",
            "profile_class": "medium", "local_vs_frontier": "local",
            "reasoning_capability_class": "medium",
        }

        class FakePipeline:
            def __init__(self, workspace_path):
                self.workspace_path = workspace_path

            def query(self, **kwargs):
                return pipeline_result

        from unittest.mock import patch
        with patch("pecs_query.pipeline.PECSQueryPipeline", return_value=FakePipeline(None)):
            projection = PECSLiteRuntimeAdapter._build_projection_from_pipeline(
                str(fixture.root), "needle theme", identity, "test",
                {"projection_profile": {"profile": "medium_local"}}, True,
            )
        targets = projection["runtime_targets"]
        self.assertEqual(len(targets), 2)
        self.assertEqual({target["node_id"] for target in targets}, set(nodes))
        self.assertEqual({target["file"] for target in targets}, {"app/panel.py", "app/settings.py"})


class P6P8InvarianceTests(unittest.TestCase):
    def test_envelope_does_not_change_p6_selection_or_ordering(self) -> None:
        # Clusters identical except one carries contribution payloads: P6
        # ordering inputs (score, namespace, cluster_id) are unchanged, so
        # selection, node order and scores must be identical.
        fixture = _TwoFileFixture()
        self.addCleanup(fixture.cleanup)
        plain = [
            EvidenceCluster(
                cluster_id=cluster.cluster_id,
                primary_namespace=cluster.primary_namespace,
                root_package=cluster.root_package,
                graph_nodes=list(cluster.graph_nodes),
                evidence_breakdown=EvidenceBreakdown(),
                node_correlation_scores=dict(cluster.node_correlation_scores),
                cumulative_correlation_score=cluster.cumulative_correlation_score,
            )
            for cluster in fixture.clusters()
        ]
        builder = NavigationGraphBuilder(fixture.root, fixture.graph,
                                         max_nodes=10, max_depth=0)
        nav_with = builder.build(fixture.clusters(), query_terms=["needle"]).to_dict()
        nav_without = builder.build(plain, query_terms=["needle"]).to_dict()
        for node_id, node in nav_without["nodes"].items():
            node["metadata"].pop("candidate_bound_evidence", None)
        for node_id, node in nav_with["nodes"].items():
            node["metadata"].pop("candidate_bound_evidence", None)
        self.assertEqual(nav_with, nav_without)

    def test_p8_outcome_ignores_envelope_key(self) -> None:
        locality = {
            "PECS_ID:notes": {"file": "notes.py", "class": "NotesWindow",
                              "method": "",
                              "symbols": [{"name": "NotesWindow", "kind": "class"}]},
            "PECS_ID:old_notes": {"file": "old_notes.py", "class": "NotesWindow",
                                  "method": "",
                                  "symbols": [{"name": "NotesWindow", "kind": "class"}]},
        }
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        pecs = root / ".pecs"
        pecs.mkdir(parents=True)
        (pecs / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(json.dumps({"edges": []}),
                                                    encoding="utf-8")
        checker = ContextValidityChecker(root, query="NotesWindow")
        bare = checker._check_coverage({"runtime_targets": [{"file": "notes.py"}]})
        enriched = checker._check_coverage({"runtime_targets": [{
            "file": "notes.py",
            "candidate_bound_evidence": {"clusters": [], "matched_query_terms": []},
        }]})
        self.assertEqual(bare.outcome, enriched.outcome)
        self.assertEqual(bare.evidence, enriched.evidence)


if __name__ == "__main__":
    unittest.main()
