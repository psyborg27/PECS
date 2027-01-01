from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evidence_correlation.engines.evidence_correlator import EvidenceCorrelator
from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from pecs_query.evidence_contract import source_snapshot
from pecs_query.pipeline import PECSQueryPipeline
from workspace_registry.builders.workspace_registry_builder import (
    WorkspaceRegistryBuilder,
)


class TestRegistryProvenanceProjection(unittest.TestCase):
    def _create_workspace(self, root: Path) -> tuple:
        source = root / "src" / "workflow.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            "class Workflow:\n"
            "    def refresh(self):\n"
            "        return 'refreshed'\n"
            "\n"
            "    def reset(self):\n"
            "        return None\n",
            encoding="utf-8",
        )
        snapshot = source_snapshot(root, "src/workflow.py")
        source_hash = snapshot["source_sha256"]
        symbols = snapshot["symbols"]
        locality = {
            "PECS_ID:src.workflow": {
                "file": "src/workflow.py",
                "class": "",
                "method": "",
                "source_sha256": source_hash,
                "symbols": symbols,
            },
            "PECS_ID:src.workflow.Workflow": {
                "file": "src/workflow.py",
                "class": "Workflow",
                "method": "",
                "source_sha256": source_hash,
                "symbols": symbols,
            },
            "PECS_ID:src.workflow.Workflow.refresh": {
                "file": "src/workflow.py",
                "class": "Workflow",
                "method": "refresh",
                "source_sha256": source_hash,
                "symbols": symbols,
            },
            "PECS_ID:src.workflow.Workflow.reset": {
                "file": "src/workflow.py",
                "class": "Workflow",
                "method": "reset",
                "source_sha256": source_hash,
                "symbols": symbols,
            },
        }
        topology = {
            "entrypoints": [],
            "edges": [
                {
                    "from": "PECS_ID:src.workflow",
                    "to": "PECS_ID:src.workflow.Workflow",
                    "type": "ownership",
                },
                {
                    "from": "PECS_ID:src.workflow.Workflow",
                    "to": "PECS_ID:src.workflow.Workflow.refresh",
                    "type": "ownership",
                },
                {
                    "from": "PECS_ID:src.workflow.Workflow",
                    "to": "PECS_ID:src.workflow.Workflow.reset",
                    "type": "ownership",
                },
            ],
        }
        pecs = root / ".pecs"
        pecs.mkdir()
        (pecs / "locality_index.json").write_text(
            json.dumps(locality, sort_keys=True), encoding="utf-8"
        )
        (pecs / "topology_compact.json").write_text(
            json.dumps(topology, sort_keys=True), encoding="utf-8"
        )
        return source, locality, topology

    def test_shared_query_projects_registry_and_structural_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source, locality, topology = self._create_workspace(root)
            source.write_text("\n" + source.read_text(encoding="utf-8"), encoding="utf-8")

            result = PECSQueryPipeline(root).query(
                ["refresh"],
                max_clusters=4,
                max_nodes=20,
                max_depth=1,
                query_text="refresh",
            )
            self.assertNotIn("error", result)
            nodes = result["navigation_graph"]["nodes"]
            method_id = "PECS_ID:src.workflow.Workflow.refresh"
            module_id = "PECS_ID:src.workflow"
            self.assertIn(method_id, nodes)

            method_evidence = nodes[method_id]["metadata"]["candidate_bound_evidence"]
            registry = method_evidence["registry_context"]
            self.assertEqual(registry["state"], "available")
            self.assertEqual(registry["membership_state"], "no_matching_membership")
            self.assertEqual(registry["candidate_node_id"], method_id)
            self.assertEqual(registry["entries"], [])
            self.assertIn("registry_hash", registry["registry_provenance"])

            if module_id in nodes:
                module_registry = nodes[module_id]["metadata"][
                    "candidate_bound_evidence"
                ]["registry_context"]
                self.assertEqual(module_registry["membership_state"], "matched")
                self.assertTrue(all(
                    entry["candidate_membership"] == "exact_node_id"
                    and entry["root_node_id"] == module_id
                    for entry in module_registry["entries"]
                ))

            provenance = method_evidence["source_provenance"]
            candidate_source = provenance["source_objects"][method_id]
            self.assertEqual(candidate_source["source_file"], "src/workflow.py")
            self.assertEqual(candidate_source["class_name"], "Workflow")
            self.assertEqual(candidate_source["method_name"], "refresh")
            self.assertEqual(candidate_source["source_range"], {"start": 3, "end": 4})
            current_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            self.assertEqual(candidate_source["current_source_sha256"], current_hash)
            self.assertNotEqual(
                candidate_source["current_source_sha256"],
                candidate_source["indexed_source_sha256"],
            )
            self.assertEqual(
                candidate_source["source_currentness"],
                "differs_from_indexed_source",
            )

            self.assertTrue(provenance["graph_hash"])
            self.assertIn("WorkspaceGraphBuilder.build", provenance["graph_producer"])
            artifact_hashes = {
                item["artifact"]: item["artifact_sha256"]
                for item in provenance["artifacts"]
            }
            self.assertEqual(
                artifact_hashes[".pecs/locality_index.json"],
                hashlib.sha256(
                    (root / ".pecs" / "locality_index.json").read_bytes()
                ).hexdigest(),
            )
            self.assertNotEqual(
                artifact_hashes[".pecs/locality_index.json"],
                candidate_source["current_source_sha256"],
            )

            contributions = [
                contribution
                for cluster in method_evidence["clusters"]
                for contribution in cluster["contributions"]
            ]
            self.assertEqual(method_evidence["candidate_node_id"], method_id)
            self.assertTrue(contributions)
            contribution = next(
                item for item in contributions
                if item["evidence_source"] == "function_method_name"
            )
            self.assertEqual(
                provenance["source_objects"][method_id][
                    "source_range"
                ],
                {"start": 3, "end": 4},
            )
            exact_producer_matches = [
                match for match in contribution["matches"]
                if match.get("producer_node_id") == method_id
            ]
            self.assertTrue(exact_producer_matches)
            self.assertTrue(all(
                match["producer_source_state"] == "included"
                and match["producer_node_id"] == method_id
                for match in exact_producer_matches
            ))
            self.assertTrue(contribution["evidence_artifact_refs"])
            self.assertEqual(
                contribution["evidence_artifact_refs"][0],
                ".pecs/locality_index.json",
            )
            self.assertTrue(any(
                edge["edge_type"] == "ownership"
                and edge["source_node_id"] == "PECS_ID:src.workflow.Workflow"
                and edge["target_node_id"] == method_id
                for cluster in method_evidence["clusters"]
                for edge in cluster["incident_edges"]
            ))

            target = {
                "file": nodes[method_id]["file_path"],
                "node_id": method_id,
                "line_range": nodes[method_id]["line_range"],
                "candidate_bound_evidence": method_evidence,
            }
            guidance = ProjectionHardener.render_detailed_projection({
                "query": "refresh",
                "runtime_targets": [target],
            })
            self.assertIn("Registry context (non-ranking", guidance)
            self.assertIn("Candidate source: src/workflow.py", guidance)
            self.assertIn("artifact hashes, not source hashes", guidance)

            identity = {
                "model_name": "",
                "model_source": "",
                "provider": "",
                "profile_class": "medium",
                "local_vs_frontier": "local",
                "reasoning_capability_class": "medium",
                "unknown_model_identity": True,
                "missing_fields": [],
            }
            capability_bundle = {
                "projection_profile": {"profile": "medium_local"},
                "model_detection": {},
            }
            projection = PECSLiteRuntimeAdapter._build_projection_from_pipeline(
                workspace_root=str(root),
                query="refresh",
                identity=identity,
                query_source="test",
                capability_bundle=capability_bundle,
                include_diagnostics=True,
            )
            self.assertIsNotNone(projection)
            projected_method = next(
                target for target in projection["runtime_targets"]
                if target["node_id"] == method_id
            )
            self.assertEqual(
                projected_method["candidate_bound_evidence"]["registry_context"],
                registry,
            )
            self.assertEqual(
                projected_method["candidate_bound_evidence"]["source_provenance"][
                    "source_objects"
                ][method_id]["current_source_sha256"],
                current_hash,
            )

    def test_registry_context_is_unavailable_without_a_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._create_workspace(root)
            pipeline = PECSQueryPipeline(root)
            with patch.object(pipeline, "_build_registry", return_value=None):
                result = pipeline.query(
                    ["refresh"],
                    max_clusters=4,
                    max_nodes=20,
                    max_depth=1,
                    query_text="refresh",
                )

            method_id = "PECS_ID:src.workflow.Workflow.refresh"
            evidence = result["navigation_graph"]["nodes"][method_id]["metadata"][
                "candidate_bound_evidence"
            ]
            self.assertEqual(evidence["registry_context"]["state"], "unavailable")
            self.assertEqual(
                evidence["registry_context"]["membership_state"], "unavailable"
            )
            self.assertEqual(evidence["optional_evidence"]["runtime"], "unknown")

    def test_registered_module_membership_reaches_shared_projection(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "src" / "workflow.py"
            source.parent.mkdir(parents=True)
            source.write_text("def run_workflow():\n    return None\n", encoding="utf-8")
            snapshot = source_snapshot(root, "src/workflow.py")
            pecs = root / ".pecs"
            pecs.mkdir()
            (pecs / "locality_index.json").write_text(
                json.dumps({
                    "PECS_ID:src.workflow": {
                        "file": "src/workflow.py",
                        "class": "",
                        "method": "",
                        "source_sha256": snapshot["source_sha256"],
                        "symbols": snapshot["symbols"],
                    },
                }, sort_keys=True),
                encoding="utf-8",
            )
            (pecs / "topology_compact.json").write_text(
                json.dumps({"entrypoints": [], "edges": []}, sort_keys=True),
                encoding="utf-8",
            )

            result = PECSQueryPipeline(root).query(
                ["workflow"],
                max_clusters=2,
                max_nodes=10,
                max_depth=1,
                query_text="workflow",
            )
            node_id = "PECS_ID:src.workflow"
            self.assertIn(node_id, result["navigation_graph"]["nodes"])
            evidence = result["navigation_graph"]["nodes"][node_id]["metadata"][
                "candidate_bound_evidence"
            ]
            context = evidence["registry_context"]
            self.assertEqual(context["membership_state"], "matched")
            self.assertEqual(context["entries"][0]["candidate_membership"], "exact_node_id")
            self.assertEqual(context["entries"][0]["root_node_id"], node_id)
            self.assertEqual(
                evidence["source_provenance"]["source_objects"][node_id][
                    "source_range"
                ],
                {"start": 1, "end": 2},
            )

    def test_registry_context_does_not_change_correlation_scores(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            _source, locality, topology = self._create_workspace(root)
            graph = WorkspaceGraphBuilder(root).build(
                reachable_files=set(),
                runtime_locality_payload=locality,
                runtime_topology_edges=topology["edges"],
            )
            registry = WorkspaceRegistryBuilder(root).build(graph)

            with_registry = EvidenceCorrelator(
                root, graph, registry=registry, locality_payload=locality
            )
            without_registry = EvidenceCorrelator(
                root, graph, registry=None, locality_payload=locality
            )
            with_registry.build_index()
            without_registry.build_index()
            with_result = with_registry.correlate(["refresh"], max_clusters=4)
            without_result = without_registry.correlate(["refresh"], max_clusters=4)

            self.assertEqual(
                [
                    (cluster.cluster_id, cluster.cumulative_correlation_score,
                     cluster.node_correlation_scores)
                    for cluster in with_result.clusters
                ],
                [
                    (cluster.cluster_id, cluster.cumulative_correlation_score,
                     cluster.node_correlation_scores)
                    for cluster in without_result.clusters
                ],
            )


if __name__ == "__main__":
    unittest.main()
