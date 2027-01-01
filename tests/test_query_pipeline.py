from __future__ import annotations

import json
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_graph.graph.workspace_graph import Edge, EdgeType, Graph, Node, NodeType
from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from evidence_correlation.engines.evidence_correlator import EvidenceCorrelator
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
from pecs_query.pipeline import PECSQueryPipeline, _build_functional_clusters
from workspace_registry.builders.workspace_registry_builder import WorkspaceRegistryBuilder


class TestQueryPipeline(unittest.TestCase):
    """End-to-end smoke tests for the CLI query pipeline flow."""

    def test_p6_orders_score_then_namespace_then_cluster_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._create_minimal_workspace(root)
            pipeline = PECSQueryPipeline(root)
            baseline = pipeline.query(["graph", "correlator"])
            self.assertIn("navigation_graph", baseline)
            from evidence_correlation.models import CorrelationResult, EvidenceCluster
            data = baseline["forensic_trace"]["initial_ranking"][0]
            original = EvidenceCluster(
                cluster_id=data["cluster_id"], primary_namespace=data["primary_namespace"],
                root_package=data["root_package"], graph_nodes=data["graph_nodes"],
                node_correlation_scores=data["node_correlation_scores"],
            )
            clusters = []
            for score, namespace, cluster_id in (
                (0.2, "a", "a"), (0.9, "z", "z"),
                (0.2, "a", "z"), (0.2, "b", "0"),
            ):
                cluster = copy.deepcopy(original)
                cluster.cumulative_correlation_score = score
                cluster.primary_namespace = namespace
                cluster.cluster_id = cluster_id
                cluster.graph_nodes = (["PECS_ID:app.graph.builder"] if score == 0.9
                                       else ["PECS_ID:app.main"])
                clusters.append(cluster)
            with patch.object(EvidenceCorrelator, "correlate", return_value=CorrelationResult(
                query_terms=["graph"], clusters=list(reversed(clusters)),
            )), patch("pecs_query.evidence_contract.query_requirements", return_value={
                "unique": ["app/main.py"],
            }):
                result = pipeline.query(["graph"], max_clusters=4)
            ranking = result["forensic_trace"]["selected_initial_ranking"]
            self.assertEqual([(c["cumulative_correlation_score"], c["primary_namespace"], c["cluster_id"])
                              for c in ranking],
                             [(0.9, "z", "z"), (0.2, "a", "a"),
                              (0.2, "a", "z"), (0.2, "b", "0")])

    def _create_minimal_workspace(self, root: Path) -> None:
        pecs_dir = root / ".pecs"
        pecs_dir.mkdir(parents=True, exist_ok=True)

        locality = {
            "PECS_ID:app.main": {
                "file": "app/main.py",
                "class": "",
                "method": "main",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:app.graph.builder": {
                "file": "app/graph/builder.py",
                "class": "GraphBuilder",
                "method": "build",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:app.correlator": {
                "file": "app/correlator.py",
                "class": "Correlator",
                "method": "correlate",
                "runtime_zone": "general_runtime",
            },
        }
        topology = {
            "entrypoints": ["PECS_ID:app.main"],
            "edges": [
                {"from": "PECS_ID:app.main", "to": "PECS_ID:app.graph.builder", "type": "import"},
                {"from": "PECS_ID:app.main", "to": "PECS_ID:app.correlator", "type": "import"},
            ],
        }

        (pecs_dir / "locality_index.json").write_text(
            json.dumps(locality, sort_keys=True), encoding="utf-8"
        )
        (pecs_dir / "topology_compact.json").write_text(
            json.dumps(topology, sort_keys=True), encoding="utf-8"
        )

    def test_pipeline_produces_navigation_graph(self) -> None:
        workspace_root = Path("/tmp/pecs-query-pipeline-test")
        workspace_root.mkdir(parents=True, exist_ok=True)
        self._create_minimal_workspace(workspace_root)

        locality = json.loads(
            (workspace_root / ".pecs" / "locality_index.json").read_text(encoding="utf-8")
        )
        topology = json.loads(
            (workspace_root / ".pecs" / "topology_compact.json").read_text(encoding="utf-8")
        )

        entrypoint_paths = []
        for ep in topology.get("entrypoints", []):
            body = ep[len("PECS_ID:") :] if ep.startswith("PECS_ID:") else ep
            candidate = workspace_root / (body.replace(".", "/") + ".py")
            if candidate.exists():
                entrypoint_paths.append(candidate)

        graph_builder = WorkspaceGraphBuilder(workspace_root)
        graph = graph_builder.build(
            reachable_files=set(),
            runtime_locality_payload=locality,
            runtime_topology_edges=topology.get("edges", []),
            entrypoints=entrypoint_paths,
        )

        registry_builder = WorkspaceRegistryBuilder(workspace_root)
        registry = registry_builder.build(graph)

        correlator = EvidenceCorrelator(
            workspace_root=workspace_root,
            graph=graph,
            registry=registry,
        )
        correlator.build_index()
        correlation_result = correlator.correlate(["graph", "correlator"], max_clusters=2)

        self.assertGreaterEqual(len(correlation_result.clusters), 1)

        nav_builder = NavigationGraphBuilder(
            workspace_root=workspace_root,
            graph=graph,
            max_nodes=20,
            max_depth=1,
        )
        nav_graph = nav_builder.build(
            clusters=correlation_result.clusters,
            query_terms=["graph", "correlator"],
        )

        self.assertGreaterEqual(len(nav_graph.nodes), 1)
        self.assertIn("query_terms", nav_graph.to_dict())

        # Navigation graph should be deterministic for unchanged inputs.
        nav_graph_2 = nav_builder.build(
            clusters=correlation_result.clusters,
            query_terms=["graph", "correlator"],
        )
        self.assertEqual(
            nav_graph.to_dict(),
            nav_graph_2.to_dict(),
        )

    def test_functional_locality_outranks_import_hub_and_keeps_method(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "app" / "panel.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                "class TargetPanel:\n"
                "    def refreshNeedle(self):\n"
                "        return None\n",
                encoding="utf-8",
            )

            hub_id = "PECS_ID:hub.index"
            class_id = "PECS_ID:app.panel.TargetPanel"
            method_id = "PECS_ID:app.panel.TargetPanel.refreshNeedle"
            unrelated_id = "PECS_ID:app.panel.TargetPanel.unrelated"
            graph = Graph(workspace_root=str(root))
            graph.register_node(Node(
                hub_id, NodeType.MODULE, "index", source_file="hub.py"
            ))
            graph.register_node(Node(
                class_id, NodeType.CLASS, "TargetPanel", class_name="TargetPanel",
                source_file="app/panel.py",
            ))
            graph.register_node(Node(
                method_id, NodeType.METHOD, "refreshNeedle", class_name="TargetPanel",
                method_name="refreshNeedle", source_file="app/panel.py",
            ))
            graph.register_node(Node(
                unrelated_id, NodeType.METHOD, "unrelated", class_name="TargetPanel",
                method_name="unrelated", source_file="app/panel.py",
            ))
            for source_id, target_id, edge_type in (
                (hub_id, method_id, EdgeType.IMPORT),
                (class_id, method_id, EdgeType.OWNERSHIP),
                (class_id, unrelated_id, EdgeType.OWNERSHIP),
            ):
                graph.register_edge(Edge(
                    edge_id=f"{source_id}--{edge_type.value}--{target_id}",
                    source_node_id=source_id,
                    target_node_id=target_id,
                    edge_type=edge_type,
                ))

            locality = {
                hub_id: {
                    "file": "hub.py",
                    "symbols": [{"name": "needleHubToken", "kind": "class"}],
                },
                method_id: {
                    "file": "app/panel.py",
                    "class": "TargetPanel",
                    "method": "refreshNeedle",
                },
            }
            correlator = EvidenceCorrelator(root, graph, locality_payload=locality)
            correlator.build_index()
            terms = ["needle", "hubtoken"]
            correlation = correlator.correlate(terms, max_clusters=10)
            hub_cluster = next(c for c in correlation.clusters if c.primary_namespace == "hub")
            app_cluster = next(c for c in correlation.clusters if c.primary_namespace == "app")
            self.assertGreater(
                hub_cluster.cumulative_correlation_score,
                app_cluster.cumulative_correlation_score,
            )

            functional = _build_functional_clusters(
                graph, correlation.clusters, correlator, terms
            )
            self.assertEqual(len(functional), 1)
            selected = functional[0]
            self.assertEqual(selected.graph_nodes, [method_id])
            self.assertIn("ownership", selected.metadata["structural_edge_types"])
            self.assertNotIn(hub_id, selected.graph_nodes)
            self.assertNotIn(unrelated_id, selected.graph_nodes)

            projected = NavigationGraphBuilder(root, graph, max_nodes=10, max_depth=0).build(
                [selected], query_terms=terms
            )
            self.assertIn(method_id, projected.nodes)
            locality_node = projected.nodes[method_id]
            self.assertEqual(locality_node.file_path, "app/panel.py")
            self.assertEqual(locality_node.metadata["class_name"], "TargetPanel")
            self.assertEqual(locality_node.metadata["method_name"], "refreshNeedle")

    def test_pipeline_selects_score_first_and_retains_functional_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pecs_dir = root / ".pecs"
            pecs_dir.mkdir()
            (root / "hub.py").write_text("needleHubToken = None\n", encoding="utf-8")
            source = root / "app" / "panel.py"
            source.parent.mkdir()
            source.write_text(
                "class TargetPanel:\n"
                "    def refreshNeedle(self):\n"
                "        return None\n",
                encoding="utf-8",
            )
            hub_id = "PECS_ID:hub.index"
            class_id = "PECS_ID:app.panel.TargetPanel"
            method_id = "PECS_ID:app.panel.TargetPanel.refreshNeedle"
            locality = {
                hub_id: {"file": "hub.py", "symbols": [{"name": "needleHubToken", "kind": "class"}]},
                method_id: {"file": "app/panel.py", "class": "TargetPanel", "method": "refreshNeedle"},
            }
            (pecs_dir / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
            (pecs_dir / "topology_compact.json").write_text(json.dumps({"edges": []}), encoding="utf-8")

            graph = Graph(workspace_root=str(root))
            graph.register_node(Node(hub_id, NodeType.MODULE, "index", source_file="hub.py"))
            graph.register_node(Node(
                class_id, NodeType.CLASS, "TargetPanel", class_name="TargetPanel",
                source_file="app/panel.py",
            ))
            graph.register_node(Node(
                method_id, NodeType.METHOD, "refreshNeedle", class_name="TargetPanel",
                method_name="refreshNeedle", source_file="app/panel.py",
            ))
            for source_id, target_id, edge_type in (
                (hub_id, method_id, EdgeType.IMPORT),
                (class_id, method_id, EdgeType.OWNERSHIP),
            ):
                graph.register_edge(Edge(
                    edge_id=f"{source_id}--{edge_type.value}--{target_id}",
                    source_node_id=source_id,
                    target_node_id=target_id,
                    edge_type=edge_type,
                ))
            correlator = EvidenceCorrelator(root, graph, locality_payload=locality)
            correlator.build_index()
            pipeline = PECSQueryPipeline(root)

            with patch.object(pipeline, "_build_graph", return_value=graph), \
                    patch.object(pipeline, "_build_registry", return_value=None), \
                    patch.object(pipeline, "_build_correlator", return_value=correlator), \
                    patch.object(correlator, "correlate", wraps=correlator.correlate) as correlate:
                result = pipeline.query(
                    ["needle", "hubtoken"], max_clusters=2, max_nodes=10,
                    max_depth=0, query_text="needle hubtoken",
                )
                correlate.assert_called_once_with(["needle", "hubtoken"], max_clusters=2)

                bounded = pipeline.query(
                    ["needle", "hubtoken"], max_clusters=1, max_nodes=10,
                    max_depth=0, query_text="needle hubtoken",
                )
                self.assertEqual(correlate.call_args.kwargs["max_clusters"], 1)
                self.assertEqual(bounded["correlation_cluster_count"], 1)
                self.assertEqual(bounded["selected_cluster_count"], 1)
                self.assertIn(hub_id, bounded["forensic_trace"]["selected_initial_ranking"][0]["graph_nodes"])

            trace = result["forensic_trace"]
            self.assertEqual(trace["selection_mode"], "correlation_result_clusters")
            self.assertFalse(trace["query_task_reranking"]["performed"])
            self.assertTrue(trace["functional_candidate_ranking"])
            self.assertEqual(trace["query_text"], "needle hubtoken")
            provenance = trace["requirement_provenance"]
            self.assertEqual([item["requirement"] for item in provenance],
                             sorted(result["query_requirements"]))
            for item in provenance:
                info = result["query_requirement_authority"][item["requirement"]]
                self.assertEqual(item["alternatives"], info["alternatives"])
                self.assertEqual(item["kind"], info["kind"])
                self.assertEqual(item["reason"], info["reason"])
                self.assertEqual(item["resolution_mechanism"], info["resolution_mechanism"])
                self.assertEqual(item["explicit_identity"], info["explicit_identity"])
                self.assertEqual(item["coverage_type"], info["coverage_type"])
                self.assertIsInstance(item["contribution_references"], list)
                self.assertIsInstance(item["structural_support"], list)
                candidate_ids = set(trace["candidate_universe"]["items"])
                self.assertTrue(all(
                    reference["node_id"] in candidate_ids
                    for reference in item["contribution_references"]
                ))
            selected = trace["selected_initial_ranking"][0]
            self.assertIn(hub_id, selected["graph_nodes"])
            self.assertFalse(selected["cluster_id"].startswith("functional-"))
            selected = trace["selected_initial_ranking"][1]
            self.assertIn(method_id, selected["graph_nodes"])
            contribution = next(
                item for item in selected["evidence_contributions"]
                if item["node_id"] == method_id
                and item["evidence_source"] == "function_method_name"
            )
            self.assertEqual(contribution["source_file"], "app/panel.py")
            self.assertEqual(contribution["class_name"], "TargetPanel")
            self.assertEqual(contribution["method_name"], "refreshNeedle")
            self.assertIsNone(contribution["selected_path_edge_ids"])
            self.assertTrue(any(
                match["matched_value"] == "refreshNeedle"
                and match["match_kind"] == "normalized_substring"
                and match["producer_node_id"] == method_id
                for match in contribution["matches"]
            ))
            self.assertIn(
                method_id,
                trace["evidence_contributions_by_candidate"],
            )
            self.assertIn(
                method_id,
                trace["incident_edges_by_candidate"],
            )
            self.assertIn("incident_edges_by_node", selected)
            self.assertNotIn("supporting_edges_by_node", selected)
            self.assertIn(method_id, result["navigation_graph"]["nodes"])


if __name__ == "__main__":
    unittest.main()
