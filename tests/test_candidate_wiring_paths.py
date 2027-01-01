"""Candidate-specific paths over the existing directed workspace graph."""

from __future__ import annotations

import hashlib
import ast
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evidence_correlation.models import (
    EvidenceBreakdown,
    EvidenceCluster,
    EvidenceContribution,
    EvidenceMatch,
)
from execution_graph.graph.workspace_graph import Edge, EdgeDirection, EdgeType, Graph, Node, NodeType
from execution_graph.queries.continuity_path_query import ContinuityPathQuery
from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder


class CandidateWiringPathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "module.py"
        self.source.write_text(
            "def candidate_a():\n    return 1\n\n"
            "def candidate_b():\n    return 2\n\n"
            "def helper():\n    return 3\n\n"
            "def producer_a():\n    return 4\n\n"
            "def producer_b():\n    return 5\n",
            encoding="utf-8",
        )
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.graph = Graph(workspace_root=str(self.root))
        self.ids = {
            name: f"PECS_ID:pkg.module.{name}"
            for name in ("candidate_a", "candidate_b", "helper", "producer_a", "producer_b")
        }
        for name, node_id in self.ids.items():
            self.graph.register_node(Node(
                node_id=node_id,
                node_type=NodeType.FUNCTION,
                canonical_name=name,
                source_file="module.py",
                metadata={
                    "graph_source_sha256": self.source_hash,
                    "source_sha256": self.source_hash,
                },
            ))

    def _edge(self, source, target, edge_type=EdgeType.METHOD_CALL, **kwargs):
        edge = Edge(
            edge_id=f"{source}--{edge_type.value}--{target}",
            source_node_id=source,
            target_node_id=target,
            edge_type=edge_type,
            direction=kwargs.get("direction", EdgeDirection.DIRECTED),
            confidence=0.75,
            runtime_verified=kwargs.get("runtime_verified", False),
            metadata=kwargs.get("metadata", {"callsite_line": 10}),
        )
        self.graph.register_edge(edge)
        return edge

    def _cluster(self, candidate_names, producer_by_candidate):
        candidates = [self.ids[name] for name in candidate_names]
        contributions = []
        for candidate_name, producer_name in producer_by_candidate.items():
            candidate_id = self.ids[candidate_name]
            producer_id = self.ids[producer_name]
            contributions.append(EvidenceContribution(
                node_id=candidate_id,
                evidence_source="function_method_name",
                source_file="module.py",
                method_name=candidate_name,
                matches=[EvidenceMatch(
                    query_term=candidate_name,
                    normalized_term=candidate_name,
                    matched_value=candidate_name,
                    producer_node_id=producer_id,
                )],
            ))
        return EvidenceCluster(
            cluster_id="candidate-wiring-fixture",
            primary_namespace="pkg",
            root_package="pkg",
            graph_nodes=candidates,
            evidence_breakdown=EvidenceBreakdown(function_method_name=1.0),
            evidence_contributions=contributions,
            node_correlation_scores={candidate_id: 0.8 for candidate_id in candidates},
            cumulative_correlation_score=1.0,
        )

    def _build(self, candidate_names, producer_by_candidate):
        return NavigationGraphBuilder(
            self.root, self.graph, max_nodes=10, max_depth=0,
        ).build(
            [self._cluster(candidate_names, producer_by_candidate)],
            query_terms=candidate_names,
        )

    def test_direct_edge_returns_exact_ordered_edge_and_current_endpoints(self):
        candidate = self.ids["candidate_b"]
        producer = self.ids["producer_b"]
        edge = self._edge(
            candidate,
            producer,
            metadata={
                "callsite_line": 8,
                "source_sha256": self.source_hash,
                **{f"extra_{index}": index for index in range(10)},
            },
        )
        nav = self._build(["candidate_b"], {"candidate_b": "producer_b"})
        evidence = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        path = evidence["candidate_wiring"]["paths"][0]

        self.assertEqual(path["state"], "available_static_possible_wiring")
        self.assertEqual(path["route_direction"], "candidate_to_producer")
        self.assertEqual(path["path_source_node_id"], candidate)
        self.assertEqual(path["path_target_node_id"], producer)
        self.assertEqual(path["node_ids"], [candidate, producer])
        self.assertEqual([item["edge_id"] for item in path["edges"]], [edge.edge_id])
        self.assertEqual(path["edges"][0]["edge_type"], "method_call")
        self.assertEqual(path["edges"][0]["metadata"]["callsite_line"], 8)
        self.assertTrue(path["edges"][0]["metadata_truncated"])
        self.assertEqual(path["edges"][0]["metadata_field_count"], 12)
        self.assertEqual(
            [node["source_currentness"] for node in path["nodes"]],
            ["verified_current_graph_source", "verified_current_graph_source"],
        )
        self.assertTrue(all(node["source_range"] for node in path["nodes"]))
        self.assertTrue(all(node["current_source_sha256"] == self.source_hash for node in path["nodes"]))
        self.assertEqual(path["runtime_observation"], "unknown")
        self.assertFalse(path["edges"][0]["runtime_verified"])
        self.assertIn("not observed execution", evidence["candidate_wiring"]["interpretation"])

    def test_same_node_anchor_gets_bounded_actual_incoming_fallback(self):
        candidate = self.ids["candidate_a"]
        caller = self.ids["helper"]
        edge = self._edge(caller, candidate, metadata={"line": 17, "callsite_line": 17})
        cluster = self._cluster(["candidate_a"], {"candidate_a": "candidate_a"})
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [cluster], query_terms=["candidate_a"]
        )
        evidence = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        fallback = evidence["candidate_wiring"]["incoming_edge_fallback"]
        self.assertEqual(fallback["state"], "available")
        path = fallback["paths"][0]
        self.assertEqual(path["route_direction"], "source_to_candidate")
        self.assertEqual(path["node_ids"], [caller, candidate])
        self.assertEqual(path["edges"][0]["edge_id"], edge.edge_id)
        self.assertEqual(path["edges"][0]["callsite_line"], 17)
        self.assertTrue(all(node["workspace_root"] == str(self.root) for node in path["nodes"]))
        self.assertEqual([node["source_relative_path"] for node in path["nodes"]], ["module.py", "module.py"])
        self.assertTrue(all(node["source_currentness"] == "verified_current_graph_source" for node in path["nodes"]))
        self.assertEqual(path["runtime_observation"], "unknown")

    def test_incoming_fallback_extends_two_current_caller_edges(self):
        candidate = self.ids["candidate_a"]
        middle = self.ids["helper"]
        outer = self.ids["producer_a"]
        self.source.write_text(
            "def candidate_a():\n    return 1\n\n"
            "def candidate_b():\n    return 2\n\n"
            "def helper():\n    return candidate_a()\n\n"
            "def producer_a():\n    return helper()\n\n"
            "def producer_b():\n    return 5\n",
            encoding="utf-8",
        )
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        for graph_node in self.graph.nodes.values():
            graph_node.metadata["graph_source_sha256"] = self.source_hash
            graph_node.metadata["source_sha256"] = self.source_hash

        def current_edge(source, target, line):
            return self._edge(source, target, metadata={
                "derivation": "ast_local_function_call",
                "line": line,
            })

        outer_edge = current_edge(outer, middle, 11)
        inner_edge = current_edge(middle, candidate, 8)
        cluster = self._cluster(["candidate_a"], {"candidate_a": "candidate_a"})
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [cluster], query_terms=["candidate_a"]
        )
        fallback = nav.nodes[candidate].metadata["candidate_bound_evidence"][
            "candidate_wiring"
        ]["incoming_edge_fallback"]
        path = next(row for row in fallback["paths"] if len(row["edges"]) == 2)
        self.assertEqual(path["node_ids"], [outer, middle, candidate])
        self.assertEqual([row["edge_id"] for row in path["edges"]], [
            outer_edge.edge_id, inner_edge.edge_id,
        ])
        self.assertEqual(path["upstream_extension"]["extension_depth"], 1)
        self.assertEqual(path["edge_count"], 2)
        self.assertTrue(all(
            row["source_currentness"] == "verified_current_graph_source"
            for row in path["nodes"]
        ))
        self.assertEqual(path["runtime_observation"], "unknown")

    def test_same_file_call_ast_is_parsed_and_walked_once_per_hash_bound_builder_snapshot(self):
        self.source.write_text(
            "def candidate_a():\n    return 1\n\n"
            "def helper():\n    return candidate_a()\n",
            encoding="utf-8",
        )
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        for graph_node in self.graph.nodes.values():
            graph_node.metadata["graph_source_sha256"] = self.source_hash
            graph_node.metadata["source_sha256"] = self.source_hash

        builder = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0)
        # Prime the builder's current-source snapshots before counting only the
        # additional AST parse used by the exact sparse-call verifier.
        builder._path_source_provenance(self.ids["helper"])
        builder._path_source_provenance(self.ids["candidate_a"])
        with patch(
            "navigation_builder.builders.navigation_graph_builder.ast.parse",
            wraps=ast.parse,
        ) as parse_source, patch(
            "navigation_builder.builders.navigation_graph_builder.ast.walk",
            wraps=ast.walk,
        ) as walk_source:
            for _ in range(3):
                self.assertTrue(builder._current_source_contains_local_call(
                    self.ids["helper"], self.ids["candidate_a"], 5,
                    self.source_hash, self.source_hash,
                ))
            self.source.write_text(
                self.source.read_text(encoding="utf-8").replace("return candidate_a()", "return 0"),
                encoding="utf-8",
            )
            self.assertFalse(builder._current_source_contains_local_call(
                self.ids["helper"], self.ids["candidate_a"], 5,
                self.source_hash, self.source_hash,
            ))
        self.assertEqual(parse_source.call_count, 1)
        self.assertEqual(walk_source.call_count, 1)

    def test_forged_same_file_ast_edge_without_source_call_is_unavailable(self):
        candidate = self.ids["candidate_a"]
        caller = self.ids["helper"]
        edge = self._edge(caller, candidate, metadata={
            "derivation": "ast_local_function_call",
            "line": 7,
        })
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [self._cluster(["candidate_a"], {"candidate_a": "candidate_a"})],
            query_terms=["candidate_a"],
        )
        fallback = nav.nodes[candidate].metadata["candidate_bound_evidence"][
            "candidate_wiring"
        ]["incoming_edge_fallback"]
        forged = next(row for row in fallback["paths"] if row["edges"][0]["edge_id"] == edge.edge_id)
        self.assertEqual(forged["state"], "unavailable_stale_or_unverified_source")

    def _assert_shadowed_local_call_is_unavailable(self, source_text, call_line):
        self.source.write_text(source_text, encoding="utf-8")
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        for graph_node in self.graph.nodes.values():
            graph_node.metadata["graph_source_sha256"] = self.source_hash
            graph_node.metadata["source_sha256"] = self.source_hash
        candidate = self.ids["candidate_a"]
        caller = self.ids["helper"]
        edge = self._edge(caller, candidate, metadata={
            "derivation": "ast_local_function_call",
            "line": call_line,
        })
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [self._cluster(["candidate_a"], {"candidate_a": "candidate_a"})],
            query_terms=["candidate_a"],
        )
        fallback = nav.nodes[candidate].metadata["candidate_bound_evidence"][
            "candidate_wiring"
        ]["incoming_edge_fallback"]
        forged = next(row for row in fallback["paths"] if row["edges"][0]["edge_id"] == edge.edge_id)
        self.assertEqual(forged["state"], "unavailable_stale_or_unverified_source")

    def test_parameter_shadowed_same_file_ast_edge_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "def candidate_a():\n    return 1\n\n"
            "def helper(candidate_a):\n    return candidate_a()\n",
            5,
        )

    def test_reassigned_same_file_ast_edge_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "def candidate_a():\n    return 1\n\n"
            "def helper():\n    candidate_a = lambda: 2\n    return candidate_a()\n",
            6,
        )

    def test_module_rebound_same_file_ast_edge_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "def candidate_a():\n    return 1\n"
            "candidate_a = lambda: 2\n\n"
            "def helper():\n    return candidate_a()\n",
            6,
        )

    def test_conditional_target_definition_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "if enabled:\n    def candidate_a():\n        return 1\n\n"
            "def helper():\n    return candidate_a()\n",
            6,
        )

    def test_decorated_target_definition_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "def replace(fn):\n    return fn\n\n"
            "@replace\n"
            "def candidate_a():\n    return 1\n\n"
            "def helper():\n    return candidate_a()\n",
            9,
        )

    def test_import_shadowed_same_file_ast_edge_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "def candidate_a():\n    return 1\n\n"
            "def helper():\n    from other import replacement as candidate_a\n"
            "    return candidate_a()\n",
            6,
        )

    def test_closure_shadowed_same_file_ast_edge_is_unavailable(self):
        self._assert_shadowed_local_call_is_unavailable(
            "def candidate_a():\n    return 1\n\n"
            "def outer(candidate_a):\n"
            "    def helper():\n        return candidate_a()\n",
            6,
        )

    def test_mapping_rest_shadowed_edge_is_unavailable_when_supported(self):
        if not hasattr(ast, "MatchMapping"):
            self.skipTest("match statement AST is unavailable in this Python")
        self._assert_shadowed_local_call_is_unavailable(
            "def candidate_a():\n    return 1\n\n"
            "def helper(value):\n"
            "    match value:\n"
            "        case {**candidate_a}:\n            return candidate_a()\n",
            7,
        )

    def test_ownership_only_anchor_does_not_hide_incoming_callable_edge(self):
        # The evidence producer is the owning class/function, so resolving its
        # path yields only an ownership edge. A separate caller's real incoming
        # method-call edge must still be available to candidate validation.
        self.source.write_text(
            "def candidate_a():\n    return 1\n\n"
            "def candidate_b():\n    return 2\n\n"
            "def helper():\n    return candidate_a()\n\n"
            "def producer_a():\n    return 4\n\n"
            "def producer_b():\n    return 5\n",
            encoding="utf-8",
        )
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        for node in self.graph.nodes.values():
            node.metadata["graph_source_sha256"] = self.source_hash
            node.metadata["source_sha256"] = self.source_hash

        candidate = self.ids["candidate_a"]
        owner = self.ids["producer_a"]
        caller = self.ids["helper"]
        self._edge(owner, candidate, EdgeType.OWNERSHIP, metadata={"line": 10})
        call = self._edge(
            caller, candidate, EdgeType.METHOD_CALL,
            metadata={"line": 8, "callsite_line": 8},
        )
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [self._cluster(["candidate_a"], {"candidate_a": "producer_a"})],
            query_terms=["candidate_a"],
        )
        evidence = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        wiring = evidence["candidate_wiring"]
        self.assertEqual(wiring["paths"][0]["edge_types"], ["ownership"])
        fallback = wiring["incoming_edge_fallback"]
        self.assertEqual(fallback["state"], "available")
        callable_rows = [
            edge for path in fallback["paths"] for edge in path["edges"]
            if edge.get("edge_type") == EdgeType.METHOD_CALL.value
        ]
        self.assertEqual([edge["edge_id"] for edge in callable_rows], [call.edge_id])

    def test_current_registered_entrypoint_is_attached_to_its_exact_static_route(self):
        self._edge(self.ids["producer_a"], self.ids["candidate_a"], metadata={"line": 17, "callsite_line": 17})
        self.graph.register_entrypoint(self.ids["producer_a"])
        cluster = self._cluster(["candidate_a"], {"candidate_a": "producer_a"})
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [cluster], query_terms=["candidate_a"]
        )
        evidence = nav.nodes[self.ids["candidate_a"]].metadata["candidate_bound_evidence"]
        path = evidence["candidate_wiring"]["paths"][0]
        anchor = path["registered_entrypoint_anchors"][0]
        self.assertEqual(anchor["state"], "verified_current_graph_entrypoint")
        self.assertEqual(anchor["node_id"], self.ids["producer_a"])
        self.assertEqual(anchor["source_relative_path"], "module.py")
        self.assertEqual(anchor["source_sha256"], self.source_hash)
        self.assertEqual(path["runtime_observation"], "unknown")

    def test_stale_entrypoint_route_has_no_activation_anchor(self):
        self._edge(self.ids["producer_a"], self.ids["candidate_a"], metadata={"line": 17, "callsite_line": 17})
        self.graph.register_entrypoint(self.ids["producer_a"])
        self.source.write_text(self.source.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
        cluster = self._cluster(["candidate_a"], {"candidate_a": "producer_a"})
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [cluster], query_terms=["candidate_a"]
        )
        evidence = nav.nodes[self.ids["candidate_a"]].metadata["candidate_bound_evidence"]
        self.assertNotIn("registered_entrypoint_anchors", evidence["candidate_wiring"]["paths"][0])

    def test_duplicate_definition_uses_its_exact_graph_line_range(self):
        source = self.root / "duplicate.py"
        source.write_text("def render():\n    return 1\ndef render():\n    return 2\n", encoding="utf-8")
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        node_id = "PECS_ID:duplicate.render"
        graph = Graph(workspace_root=str(self.root))
        graph.register_node(Node(
            node_id=node_id, node_type=NodeType.FUNCTION, canonical_name="render",
            method_name="render", source_file="duplicate.py", language="python",
            metadata={"graph_source_sha256": source_hash, "source_sha256": source_hash,
                     "line_range": {"start": 3, "end": 4}},
        ))
        provenance = NavigationGraphBuilder(self.root, graph)._source_object_provenance(node_id)
        self.assertEqual(provenance["source_range"], {"start": 3, "end": 4})
        self.assertEqual(provenance["source_currentness"], "matches_indexed_source")

    def test_direct_path_is_preferred_to_a_longer_available_route(self):
        candidate, helper, producer = (
            self.ids["candidate_a"], self.ids["helper"], self.ids["producer_a"]
        )
        direct = self._edge(candidate, producer, EdgeType.IMPORT)
        self._edge(candidate, helper)
        self._edge(helper, producer)
        result = ContinuityPathQuery.resolve_candidate_path(
            self.graph, candidate, producer, workspace_root=self.root
        )
        self.assertEqual(result["state"], "available")
        self.assertEqual([edge["edge_id"] for edge in result["edges"]], [direct.edge_id])

    def test_multi_edge_path_uses_unselected_intermediate_node(self):
        candidate = self.ids["candidate_a"]
        helper = self.ids["helper"]
        producer = self.ids["producer_a"]
        self._edge(candidate, helper)
        self._edge(helper, producer, EdgeType.IMPORT)
        nav = self._build(["candidate_a"], {"candidate_a": "producer_a"})
        evidence = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        path = evidence["candidate_wiring"]["paths"][0]

        self.assertEqual(path["state"], "available_static_possible_wiring")
        self.assertEqual(path["node_ids"], [candidate, helper, producer])
        self.assertNotIn(helper, nav.nodes)
        self.assertEqual(path["edge_types"], ["method_call", "import"])
        self.assertEqual(len(path["nodes"]), 3)

    def test_incoming_directed_edge_is_reported_producer_to_candidate(self):
        candidate = self.ids["candidate_a"]
        producer = self.ids["producer_a"]
        edge = self._edge(producer, candidate)
        nav = self._build(["candidate_a"], {"candidate_a": "producer_a"})
        path = nav.nodes[candidate].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"][0]
        self.assertEqual(path["state"], "available_static_possible_wiring")
        self.assertEqual(path["route_direction"], "producer_to_candidate")
        self.assertEqual(path["path_source_node_id"], producer)
        self.assertEqual(path["path_target_node_id"], candidate)
        self.assertEqual(path["candidate_node_id"], candidate)
        self.assertEqual(path["producer_node_id"], producer)
        self.assertEqual(path["node_ids"], [producer, candidate])
        self.assertEqual([item["edge_id"] for item in path["edges"]], [edge.edge_id])

        disconnected = NavigationGraphBuilder(
            self.root, self.graph, max_nodes=10, max_depth=0,
        ).build(
            [self._cluster(["candidate_b"], {"candidate_b": "producer_b"})],
            query_terms=["candidate_b"],
        )
        other = disconnected.nodes[self.ids["candidate_b"]].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"][0]
        self.assertEqual(other["state"], "unavailable")
        self.assertEqual(other["unavailable_reason"], "no_directed_route")

    def test_incoming_multi_edge_route_preserves_forward_edge_order(self):
        producer = self.ids["producer_a"]
        helper = self.ids["helper"]
        candidate = self.ids["candidate_a"]
        first = self._edge(producer, helper, EdgeType.IMPORT)
        second = self._edge(helper, candidate, EdgeType.METHOD_CALL)
        result = ContinuityPathQuery.resolve_candidate_path(
            self.graph, candidate, producer, workspace_root=self.root
        )
        self.assertEqual(result["state"], "available")
        self.assertEqual(result["route_direction"], "producer_to_candidate")
        self.assertEqual(result["node_ids"], [producer, helper, candidate])
        self.assertEqual(
            [edge["edge_id"] for edge in result["edges"]],
            [first.edge_id, second.edge_id],
        )
        self.assertEqual(
            [edge["edge_type"] for edge in result["edges"]],
            ["import", "method_call"],
        )

    def test_candidate_bound_route_extends_through_exact_current_upstream_caller(self):
        source = self.root / "flow.py"
        source.write_text(
            "def candidate_a():\n    return 1\n\n"
            "def producer_a():\n    return candidate_a()\n\n"
            "class AutoTOCDialog:\n"
            "    def _run_extraction_standard(self):\n        return producer_a()\n",
            encoding="utf-8",
        )
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        graph = Graph(workspace_root=str(self.root))
        candidate = self.ids["candidate_a"]
        producer = self.ids["producer_a"]
        handler = "PECS_ID:Qt.auto_toc_dialog_rewrite.AutoTOCDialog._run_extraction_standard"
        ranges = {
            candidate: ("candidate_a", NodeType.FUNCTION, {"start": 1, "end": 2}),
            producer: ("producer_a", NodeType.FUNCTION, {"start": 4, "end": 5}),
            handler: ("_run_extraction_standard", NodeType.METHOD, {"start": 8, "end": 9}),
        }
        graph.register_node(Node(
            node_id="PECS_ID:Qt.auto_toc_dialog_rewrite.AutoTOCDialog",
            node_type=NodeType.CLASS, canonical_name="AutoTOCDialog",
            module_path="flow.py", source_file="flow.py",
            metadata={"graph_source_sha256": digest, "line_range": {"start": 7, "end": 9}},
        ))
        for node_id, (name, kind, line_range) in ranges.items():
            graph.register_node(Node(
                node_id=node_id, node_type=kind, canonical_name=name,
                module_path="flow.py", source_file="flow.py",
                class_name="AutoTOCDialog" if node_id == handler else None,
                metadata={"graph_source_sha256": digest, "line_range": line_range},
            ))
        def exact_edge(source_id, target_id, line):
            return Edge(
                edge_id=f"{source_id}->{target_id}",
                source_node_id=source_id, target_node_id=target_id,
                edge_type=EdgeType.METHOD_CALL, direction=EdgeDirection.DIRECTED,
                metadata={
                    "line": line, "callsite_line": line, "callsite_file": "flow.py",
                    "callsite_source_sha256": digest, "source_sha256": digest,
                    "target_sha256": digest,
                    "callsite_workspace_root": str(self.root),
                    "source_workspace_root": str(self.root),
                    "target_workspace_root": str(self.root),
                    "derivation": "ast_same_module_function_call",
                },
            )
        graph.register_edge(exact_edge(producer, candidate, 5))
        graph.register_edge(exact_edge(handler, producer, 9))
        nav = NavigationGraphBuilder(self.root, graph, max_nodes=10, max_depth=0).build(
            [self._cluster(["candidate_a"], {"candidate_a": "producer_a"})],
            query_terms=["candidate_a"],
        )
        paths = nav.nodes[candidate].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"]
        extended = next(path for path in paths if path.get("path_source_node_id") == handler)
        self.assertEqual(extended["node_ids"], [handler, producer, candidate])
        self.assertEqual([edge["callsite_line"] for edge in extended["edges"]], [9, 5])
        self.assertEqual(extended["producer_node_id"], producer)
        self.assertEqual(extended["runtime_observation"], "unknown")
        self.assertEqual(extended["upstream_extension"]["state"], "verified_current_directed_caller")

        fallback_detail, _summary = NavigationGraphBuilder(
            self.root, graph, max_nodes=10, max_depth=0,
        )._candidate_wiring(candidate, [])
        fallback_paths = fallback_detail["incoming_edge_fallback"]["paths"]
        self.assertEqual(fallback_paths[0]["node_ids"], [handler, producer, candidate])
        self.assertEqual(fallback_paths[0]["runtime_observation"], "unknown")
        self.assertEqual(fallback_paths[1]["node_ids"], [producer, candidate])
        self.assertEqual(fallback_paths[1]["runtime_observation"], "unknown")

    def test_candidate_bound_route_keeps_direct_route_when_upstream_hash_is_stale(self):
        source = self.root / "flow.py"
        source.write_text(
            "def candidate_a():\n    return 1\n\n"
            "def producer_a():\n    return candidate_a()\n\n"
            "def helper():\n    return producer_a()\n",
            encoding="utf-8",
        )
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        graph = Graph(workspace_root=str(self.root))
        candidate, producer, helper = (self.ids[name] for name in ("candidate_a", "producer_a", "helper"))
        for node_id, name, line_range in (
            (candidate, "candidate_a", {"start": 1, "end": 2}),
            (producer, "producer_a", {"start": 4, "end": 5}),
            (helper, "helper", {"start": 7, "end": 8}),
        ):
            graph.register_node(Node(
                node_id=node_id, node_type=NodeType.FUNCTION, canonical_name=name,
                module_path="flow.py", source_file="flow.py",
                metadata={"graph_source_sha256": digest, "line_range": line_range},
            ))
        graph.register_edge(Edge(
            edge_id="producer-candidate", source_node_id=producer, target_node_id=candidate,
            edge_type=EdgeType.METHOD_CALL, direction=EdgeDirection.DIRECTED,
            metadata={"line": 5, "callsite_line": 5, "callsite_file": "flow.py",
                      "callsite_source_sha256": digest, "source_sha256": digest,
                      "target_sha256": digest},
        ))
        graph.register_edge(Edge(
            edge_id="helper-producer", source_node_id=helper, target_node_id=producer,
            edge_type=EdgeType.METHOD_CALL, direction=EdgeDirection.DIRECTED,
            metadata={"line": 8, "callsite_line": 8, "callsite_file": "flow.py",
                      "callsite_source_sha256": "0" * 64, "source_sha256": digest,
                      "target_sha256": digest},
        ))
        nav = NavigationGraphBuilder(self.root, graph, max_nodes=10, max_depth=0).build(
            [self._cluster(["candidate_a"], {"candidate_a": "producer_a"})],
            query_terms=["candidate_a"],
        )
        paths = nav.nodes[candidate].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"]
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0]["node_ids"], [producer, candidate])

    def test_same_node_candidate_wiring_includes_actual_incoming_method_call(self):
        caller = self.ids["helper"]
        candidate = self.ids["candidate_a"]
        edge = self._edge(
            caller, candidate,
            metadata={"line": 17, "callsite_line": 17, "derivation": "ast_same_class_instance_method_call"},
        )
        cluster = self._cluster(["candidate_a"], {"candidate_a": "candidate_a"})
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [cluster], query_terms=["candidate_a"]
        )
        evidence = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        fallback = evidence["candidate_wiring"]["incoming_edge_fallback"]
        self.assertEqual(fallback["state"], "available")
        self.assertEqual(fallback["paths"][0]["node_ids"], [caller, candidate])
        self.assertEqual(fallback["paths"][0]["edges"][0]["edge_id"], edge.edge_id)
        self.assertEqual(fallback["paths"][0]["runtime_observation"], "unknown")

    def test_opencv_nested_function_call_emits_incoming_candidate_route(self):
        source = self.root / "auto_toc_camlt.py"
        lines = ["# synthetic source fixture\n" for _ in range(2106)]
        lines[975] = "def _extract_with_opencv_grid():\n"
        for line_index in range(976, 1191):
            lines[line_index] = "    pass\n"
        lines[1191] = "    def _validate_page_sequence():\n"
        lines[1192] = "        return True\n"
        for line_index in range(1193, 2056):
            lines[line_index] = "    pass\n"
        lines[2056] = "    _validate_page_sequence()\n"
        for line_index in range(2057, 2106):
            lines[line_index] = "    pass\n"
        source.write_text("".join(lines), encoding="utf-8")
        current_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        graph = Graph(workspace_root=str(self.root))
        producer = "PECS_ID:auto_toc_camlt._extract_with_opencv_grid"
        candidate = (
            "PECS_ID:auto_toc_camlt._extract_with_opencv_grid."
            "_validate_page_sequence"
        )
        graph.register_node(Node(
            node_id=producer, node_type=NodeType.FUNCTION,
            canonical_name="_extract_with_opencv_grid",
            method_name="_extract_with_opencv_grid", source_file="auto_toc_camlt.py",
            metadata={"graph_source_sha256": current_hash, "source_sha256": current_hash},
        ))
        graph.register_node(Node(
            node_id=candidate, node_type=NodeType.FUNCTION,
            canonical_name="_validate_page_sequence",
            method_name="_validate_page_sequence", source_file="auto_toc_camlt.py",
            metadata={"graph_source_sha256": current_hash, "source_sha256": current_hash},
        ))
        graph.register_edge(Edge(
            edge_id=f"{producer}--ownership--{candidate}",
            source_node_id=producer, target_node_id=candidate,
            edge_type=EdgeType.OWNERSHIP,
        ))
        call_edge = Edge(
            edge_id=f"{producer}--method_call--{candidate}",
            source_node_id=producer, target_node_id=candidate,
            edge_type=EdgeType.METHOD_CALL,
            metadata={"callsite_line": 2057},
        )
        graph.register_edge(call_edge)
        cluster = EvidenceCluster(
            cluster_id="opencv-nested-caller-fixture",
            primary_namespace="auto_toc_camlt",
            root_package="auto_toc_camlt",
            graph_nodes=[candidate],
            evidence_breakdown=EvidenceBreakdown(function_method_name=1.0),
            evidence_contributions=[EvidenceContribution(
                node_id=candidate, evidence_source="function_method_name",
                source_file="auto_toc_camlt.py",
                matches=[EvidenceMatch(
                    query_term="opencv", normalized_term="opencv",
                    matched_value="_extract_with_opencv_grid",
                    producer_node_id=producer,
                )],
            )],
            node_correlation_scores={candidate: 0.8},
            cumulative_correlation_score=1.0,
        )
        nav = NavigationGraphBuilder(
            self.root, graph, max_nodes=4, max_depth=0,
        ).build([cluster], query_terms=["opencv", "grid", "extraction"])
        evidence = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        path = evidence["candidate_wiring"]["paths"][0]
        self.assertEqual(path["state"], "available_static_possible_wiring")
        self.assertEqual(path["route_direction"], "producer_to_candidate")
        self.assertEqual(path["path_source_node_id"], producer)
        self.assertEqual(path["path_target_node_id"], candidate)
        self.assertEqual(path["node_ids"], [producer, candidate])
        self.assertEqual([edge["edge_id"] for edge in path["edges"]], [call_edge.edge_id])
        self.assertEqual(path["edges"][0]["metadata"]["callsite_line"], 2057)
        self.assertEqual(
            [item["source_range"] for item in path["nodes"]],
            [{"start": 976, "end": 2106}, {"start": 1192, "end": 1193}],
        )
        self.assertTrue(all(
            item["current_source_sha256"] == current_hash
            for item in path["nodes"]
        ))
        compact_evidence = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(
            evidence, candidate
        )
        card = ProjectionHardener.render_locality_card({
            "runtime_targets": [{
                "node_id": candidate,
                "file": "auto_toc_camlt.py",
                "probable_method": "_validate_page_sequence",
                "line_range": nav.nodes[candidate].line_range.to_dict(),
                "candidate_bound_evidence": compact_evidence,
                "evidence_score": {"value": 8, "matched_terms": ["grid", "opencv"]},
                "source_pointer": {"source_sha256": current_hash},
            }],
            "locality_assessment": {"acceptance_state": "not_established"},
        })
        self.assertIn("route direction producer to candidate", card)
        self.assertIn(
            "_extract_with_opencv_grid -[method_call]-> _validate_page_sequence",
            card,
        )

    def test_workspace_scope_mismatch_is_unavailable(self):
        result = ContinuityPathQuery.resolve_candidate_path(
            self.graph,
            self.ids["candidate_a"],
            self.ids["producer_a"],
            workspace_root=self.root.parent,
        )
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(
            result["unavailable_reason"],
            "workspace_graph_scope_mismatch",
        )

    def test_cyclic_search_stops_at_exploration_bound(self):
        start, middle, end = self.ids["candidate_a"], self.ids["helper"], self.ids["producer_a"]
        self._edge(start, middle)
        self._edge(middle, start)
        self._edge(middle, end, EdgeType.IMPORT)
        result = ContinuityPathQuery.resolve_candidate_path(
            self.graph, start, end, workspace_root=self.root,
            max_intermediate_nodes=6, max_explored_nodes=1,
        )
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(result["unavailable_reason"], "search_bound_reached")
        self.assertTrue(result["search"]["truncated"])
        self.assertLessEqual(result["search"]["explored_node_count"], 1)

    def test_stale_source_hash_and_missing_symbol_range_make_route_unavailable(self):
        candidate, producer = self.ids["candidate_a"], self.ids["producer_a"]
        self._edge(candidate, producer)
        self.source.write_text(self.source.read_text() + "\n# changed after graph build\n")
        nav = self._build(["candidate_a"], {"candidate_a": "producer_a"})
        path = nav.nodes[candidate].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"][0]
        self.assertEqual(path["state"], "unavailable_stale_or_unverified_source")
        self.assertEqual(path["unavailable_reason"], "stale_source_differs_from_graph")
        self.assertEqual(
            {node["source_currentness"] for node in path["nodes"]},
            {"stale_source_differs_from_graph"},
        )

        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        for graph_node in self.graph.nodes.values():
            graph_node.metadata["graph_source_sha256"] = self.source_hash
            graph_node.metadata["source_sha256"] = self.source_hash
        missing = self.ids["helper"]
        self.graph.nodes[missing].canonical_name = "no_such_symbol"
        self._edge(candidate, missing, EdgeType.IMPORT)
        nav_missing = self._build(["candidate_a"], {"candidate_a": "helper"})
        missing_path = nav_missing.nodes[candidate].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"][0]
        self.assertEqual(missing_path["state"], "unavailable_stale_or_unverified_source")
        self.assertIn(
            "unavailable_current_symbol_range",
            {node["source_currentness"] for node in missing_path["nodes"]},
        )

    def test_paths_are_candidate_isolated(self):
        self._edge(self.ids["candidate_a"], self.ids["producer_a"])
        self._edge(self.ids["candidate_b"], self.ids["producer_b"])
        nav = self._build(
            ["candidate_a", "candidate_b"],
            {"candidate_a": "producer_a", "candidate_b": "producer_b"},
        )
        path_a = nav.nodes[self.ids["candidate_a"]].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"]
        path_b = nav.nodes[self.ids["candidate_b"]].metadata["candidate_bound_evidence"]["candidate_wiring"]["paths"]
        self.assertEqual([path["producer_node_id"] for path in path_a], [self.ids["producer_a"]])
        self.assertEqual([path["producer_node_id"] for path in path_b], [self.ids["producer_b"]])
        self.assertNotIn(self.ids["producer_b"], path_a[0]["node_ids"])
        self.assertNotIn(self.ids["producer_a"], path_b[0]["node_ids"])

    def test_card_adds_one_compact_static_route_with_unknown_runtime(self):
        candidate = self.ids["candidate_a"]
        self._edge(candidate, self.ids["helper"])
        self._edge(self.ids["helper"], self.ids["producer_a"], EdgeType.IMPORT)
        nav = self._build(["candidate_a"], {"candidate_a": "producer_a"})
        node = nav.nodes[candidate]
        evidence = node.metadata["candidate_bound_evidence"]
        compact_evidence = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(
            evidence, candidate
        )
        route_detail = compact_evidence["candidate_wiring"]["paths"][0]
        self.assertEqual(route_detail["node_ids"], evidence["candidate_wiring"]["paths"][0]["node_ids"])
        self.assertEqual(route_detail["edges"], evidence["candidate_wiring"]["paths"][0]["edges"])
        card = ProjectionHardener.render_locality_card({
            "runtime_targets": [{
                "node_id": candidate,
                "file": "module.py",
                "probable_method": "candidate_a",
                "line_range": node.line_range.to_dict(),
                "candidate_bound_evidence": compact_evidence,
                "evidence_score": {"value": 5, "matched_terms": ["candidate"]},
                "source_pointer": {"source_sha256": self.source_hash},
            }],
            "locality_assessment": {"acceptance_state": "not_established"},
        })
        self.assertIn("Static possible wiring (not observed)", card)
        self.assertIn("candidate_a -[method_call]-> helper -[import]-> producer_a", card)
        self.assertIn("runtime unknown", card)
        self.assertIn("route direction candidate to producer", card)
        self.assertLess(len(card), 4_000)

    def test_no_route_same_node_diagnostic_is_not_duplicated_in_consumer_detail(self):
        candidate = self.ids["candidate_a"]
        cluster = self._cluster(["candidate_a"], {"candidate_a": "candidate_a"})
        nav = NavigationGraphBuilder(self.root, self.graph, max_nodes=10, max_depth=0).build(
            [cluster], query_terms=["candidate_a"]
        )
        full = nav.nodes[candidate].metadata["candidate_bound_evidence"]
        compact = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(full, candidate)
        detail = compact["candidate_wiring"]
        path = detail["paths"][0]

        self.assertEqual(path["state"], "unavailable_same_node_no_edge")
        self.assertEqual(path["edge_count"], 0)
        self.assertEqual(path["node_source_detail_ref"]["node_id"], candidate)
        self.assertNotIn("nodes", path)
        self.assertNotIn("incoming_edge_fallback", detail)
        encoded = __import__("json").dumps(compact, sort_keys=True, ensure_ascii=True)
        self.assertLess(len(encoded.encode("utf-8")), 4_000)
        card = ProjectionHardener.render_locality_card({
            "runtime_targets": [{
                "node_id": candidate,
                "file": "module.py",
                "probable_method": "candidate_a",
                "line_range": nav.nodes[candidate].line_range.to_dict(),
                "candidate_bound_evidence": compact,
                "evidence_score": {"value": 1, "matched_terms": ["candidate"]},
                "source_pointer": {"source_sha256": self.source_hash},
            }],
            "locality_assessment": {"acceptance_state": "not_established"},
        })
        self.assertLess(len(card.encode("utf-8")), 4_000)
        self.assertIn("Producer anchor is this candidate; no separate edge path", card)


if __name__ == "__main__":
    unittest.main()
