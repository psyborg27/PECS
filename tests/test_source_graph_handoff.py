import hashlib
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_graph.graph.workspace_graph import Edge, EdgeDirection, EdgeType, Graph, Node, NodeType
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_context_validation import (
    ContextValidityChecker, ProjectionRecoveryController, RunKind, RunRecord,
)
from integrations.pecs_service_facade import PECSServiceFacade
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
from pecs_query.evidence_contract import source_symbols
from pecs_query.pipeline import PECSQueryPipeline
from runtime.workspace.source_symbol_index import _candidate_id


class SourceGraphHandoffTests(unittest.TestCase):
    SOURCE = (
        "def _extract_with_opencv_grid(page):\n"
        "    def _sanitize_page_token(value):\n"
        "        return value\n"
        "    return _sanitize_page_token(page)\n"
    )
    METHOD_SOURCE = (
        "class Parser:\n"
        "    def _extract_with_opencv_grid(self, page):\n"
        "        return self._sanitize_page_token(page)\n"
        "    def _sanitize_page_token(self, value):\n"
        "        return value\n"
    )

    def test_contextual_return_operation_survives_source_only_candidate_gate(self):
        controller = ProjectionRecoveryController(
            lambda **_kwargs: {}, Path("/synthetic/Beta 2"),
            query=(
                "In Beta 2, which callable copies printed table-of-contents page "
                "values into physical PDF page mappings, and which callable "
                "returns the selected mapping?"
            ),
        )
        candidate = {
            "matched_contextual_requirements": ["return selected page mappings"],
            "matched_functional_actions": [],
            "matched_functional_subjects": [],
        }
        self.assertTrue(controller._candidate_covers_query_operation(candidate))
        generic = {
            "matched_contextual_requirements": ["generic UI selection"],
            "matched_functional_actions": ["select"],
            "matched_functional_subjects": ["mapping"],
        }
        self.assertFalse(controller._candidate_covers_query_operation(generic))

    def test_partial_source_action_can_qualify_with_distinguishing_subject(self):
        controller = ProjectionRecoveryController(
            lambda **_kwargs: {}, Path("/synthetic/Beta 2"),
            query="graphical table detection OpenCV grid extraction for table of contents pages",
        )
        candidate = {
            "matched_functional_actions": ["extraction"],
            "matched_functional_subjects": ["opencv", "grid", "table"],
        }
        self.assertTrue(controller._candidate_covers_query_operation(candidate))

        generic = {
            "matched_functional_actions": ["extraction"],
            "matched_functional_subjects": ["table", "pages", "contents"],
        }
        self.assertFalse(controller._candidate_covers_query_operation(generic))

        actions, subjects = controller._query_action_subject_labels()
        matched_actions = actions.intersection(candidate["matched_functional_actions"])
        coverage = {
            "functional_action_hits": sorted(matched_actions),
            "functional_subject_hits": sorted(
                subjects.intersection(candidate["matched_functional_subjects"])
            ),
            "missing_required_actions": sorted(actions - matched_actions),
        }
        self.assertEqual(coverage["missing_required_actions"], ["detection"])

    def test_source_only_fallback_keeps_three_verified_candidates_and_ignores_unrelated(self):
        root = Path(tempfile.mkdtemp()).resolve()
        controller = ProjectionRecoveryController(
            lambda **_kwargs: {}, root,
            query="graphical table detection OpenCV grid extraction for table of contents pages",
        )
        candidates = []
        states = []
        for index in range(5):
            candidate_id = f"candidate-{index}"
            candidate = {
                "candidate_id": candidate_id,
                "file": f"candidate_{index}.py",
                "symbol_name": f"extractor_{index}",
                "candidate_kind": "current_source",
                "source_currentness": "verified_current_source",
                "matched_functional_actions": ["extraction"],
                "matched_functional_subjects": (
                    ["opencv", "grid"] if index < 4 else ["table", "contents"]
                ),
                "source_pointer": {"workspace_root": str(root)},
                "topology_state": "child_scoped_static_possible_wiring",
                "candidate_bound_evidence": {},
            }
            candidates.append(candidate)
            states.append({
                "candidate_id": candidate_id,
                "integrity": "pass",
                "source_currentness": "verified_current_source",
            })
        run = RunRecord(
            run_index=0, kind=RunKind.INITIAL, attempt="initial", valid=True,
            projection={
                "source_candidates": candidates,
                "source_candidate_manifest": [
                    {"candidate_id": item["candidate_id"]} for item in candidates
                ],
                "source_candidate_validation": states,
                "runtime_targets": [],
            },
            target_states=[],
        )
        with patch.object(
            ProjectionRecoveryController, "_verified_current_child_route",
            return_value=True,
        ):
            controller._capture_source_only_fallback(run)

        self.assertIsNotNone(controller._source_only_fallback)
        selected = controller._source_only_fallback.projection["source_candidates"]
        self.assertEqual([item["candidate_id"] for item in selected], [
            "candidate-0", "candidate-1", "candidate-2",
        ])
        self.assertEqual(
            controller._source_only_fallback.projection["source_only_candidate_omitted_count"], 1,
        )

    def test_source_only_fallback_reserves_distinct_contextual_operations(self):
        root = Path(tempfile.mkdtemp()).resolve()
        controller = ProjectionRecoveryController(
            lambda **_kwargs: {}, root,
            query=(
                "In Beta 2, which callable copies printed table-of-contents page "
                "values into physical PDF page mappings, and which callable "
                "returns the selected mapping?"
            ),
        )
        rows = [
            ("copy-backup-a", "_copy_printed_values", ["printed page value mapping"]),
            ("copy-backup-b", "_copy_printed_values", ["printed page value mapping"]),
            ("copy-current", "_copy_printed_values", ["printed page value mapping"]),
            ("get-mapping", "get_mapping", ["return selected page mappings"]),
            ("build-map", "build_printed_map", ["printed page value mapping"]),
        ]
        candidates = [{
            "candidate_id": candidate_id,
            "file": f"{candidate_id}.py",
            "probable_class": "ManualPageMappingDialog",
            "probable_method": method,
            "matched_contextual_requirements": contextual,
            "source_currentness": "verified_current_source",
            "source_pointer": {"workspace_root": str(root)},
            "topology_state": "child_scoped_static_possible_wiring",
            "candidate_bound_evidence": {},
        } for candidate_id, method, contextual in rows]
        states = [{
            "candidate_id": item["candidate_id"], "integrity": "pass",
            "source_currentness": "verified_current_source",
        } for item in candidates]
        run = RunRecord(
            run_index=0, kind=RunKind.INITIAL, attempt="initial", valid=True,
            projection={
                "source_candidates": candidates,
                "source_candidate_manifest": [
                    {"candidate_id": item["candidate_id"]} for item in candidates
                ],
                "source_candidate_validation": states,
                "runtime_targets": [],
            },
            target_states=[],
        )
        with patch.object(
            ProjectionRecoveryController, "_verified_current_child_route",
            return_value=True,
        ):
            controller._capture_source_only_fallback(run)
        selected = controller._source_only_fallback.projection["source_candidates"]
        self.assertEqual(
            [item["candidate_id"] for item in selected],
            ["copy-backup-a", "get-mapping", "build-map"],
        )

    def _fixture(self, *, method=False, edge_type=EdgeType.METHOD_CALL, stale=False,
                 wrong_scope=False, bad_callsite=False, candidate_change=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        relative = "auto_toc_camlt.py"
        source = self.METHOD_SOURCE if method else self.SOURCE
        (root / relative).write_text(source, encoding="utf-8")
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        symbols = source_symbols(source)
        helper = next(row for row in symbols if row["name"].endswith("._sanitize_page_token"))
        caller = next(row for row in symbols if row["name"].endswith("_extract_with_opencv_grid"))
        helper_id = _candidate_id(relative, helper)
        helper_span = {"start": helper["line"], "end": helper["end_line"]}
        caller_span = {"start": caller["line"], "end": caller["end_line"]}

        graph = Graph(workspace_root=str(root))
        caller_graph_id = f"PECS_ID:auto_toc_camlt.{caller['name']}"
        helper_qualified = (
            "auto_toc_camlt.other_scope._sanitize_page_token"
            if wrong_scope else f"auto_toc_camlt.{helper['name']}"
        )
        helper_graph_id = f"PECS_ID:{helper_qualified}"
        if method:
            class_symbol = next(row for row in symbols if row["kind"] == "class")
            class_graph_id = f"PECS_ID:auto_toc_camlt.{class_symbol['name']}"
            graph.register_node(Node(
                node_id=class_graph_id, node_type=NodeType.CLASS,
                canonical_name=class_symbol["name"], source_file=relative,
                metadata={"line_range": {"start": class_symbol["line"], "end": class_symbol["end_line"]},
                          "source_sha256": digest, "graph_source_sha256": digest},
            ))
        else:
            class_graph_id = ""
        graph.register_node(Node(
            node_id=caller_graph_id,
            node_type=NodeType.METHOD if method else NodeType.FUNCTION,
            canonical_name=str(caller.get("method") or caller["name"]),
            source_file=relative,
            class_name=str(caller.get("class") or "") or None,
            method_name=str(caller.get("method") or "") or None,
            metadata={"line_range": caller_span, "source_sha256": digest,
                      "graph_source_sha256": digest,
                      "class": str(caller.get("class") or ""),
                      "method": str(caller.get("method") or "")},
        ))
        helper_node = Node(
            node_id=helper_graph_id,
            node_type=NodeType.METHOD if method else NodeType.FUNCTION,
            canonical_name=str(helper.get("method") or helper["name"]), source_file=relative,
            class_name=str(helper.get("class") or "") or None,
            method_name=str(helper.get("method") or "") or None,
            metadata={"line_range": helper_span, "source_sha256": digest,
                      "graph_source_sha256": "0" * 64 if stale else digest,
                      "class": str(helper.get("class") or ""),
                      "method": str(helper.get("method") or "")},
        )
        if class_graph_id:
            graph.nodes[caller_graph_id].node_id = caller_graph_id
        graph.register_node(helper_node)
        graph.register_edge(Edge(
            edge_id="edge:caller-helper", source_node_id=caller_graph_id,
            target_node_id=helper_graph_id, edge_type=edge_type,
            direction=EdgeDirection.DIRECTED,
            metadata={"line": 99 if bad_callsite else (3 if method else 4),
                      "callsite_file": relative,
                      "callsite_source_sha256": digest,
                      "source_sha256": digest, "target_sha256": digest},
        ))
        # A source candidate remains outside any selected navigation subgraph;
        # the test passes only the already-built full workspace graph.
        nav_builder = NavigationGraphBuilder(root, graph)
        candidate = {
            "candidate_id": helper_id, "node_id": helper_id,
            "file": relative, "probable_file": relative,
            "node_type": helper["kind"], "symbol_name": helper["name"],
            "probable_class": str(helper.get("class") or ""),
            "probable_method": str(helper.get("method") or ""),
            "line_range": helper_span, "source_sha256": digest,
            "source_pointer": {
                "workspace_root": str(root), "file": relative,
                "line_range": dict(helper_span), "source_sha256": digest,
            },
            "matched_function_terms": ["sanitize", "page", "token"],
            "candidate_bound_evidence": {},
        }
        if candidate_change == "id":
            candidate["candidate_id"] = "PECS_SOURCE_ID:stale"
        elif candidate_change == "hash":
            candidate["source_sha256"] = "0" * 64
            candidate["source_pointer"]["source_sha256"] = "0" * 64
        elif candidate_change == "span":
            candidate["line_range"]["end"] += 1
            candidate["source_pointer"]["line_range"]["end"] += 1
        pipeline = PECSQueryPipeline.__new__(PECSQueryPipeline)
        pipeline.workspace_root = root
        return root, pipeline, nav_builder, candidate, helper_id, helper_graph_id

    def test_full_graph_handoff_verifies_nested_source_candidate_and_manifest(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture()
        attached = pipeline._attach_source_candidate_graph_wiring(builder, [candidate])
        self.assertEqual(attached, 1)
        self.assertEqual(candidate["candidate_id"], source_id)
        self.assertEqual(candidate["same_scope_graph_node_id"], graph_id)
        wiring = candidate["candidate_bound_evidence"]["candidate_wiring"]
        self.assertEqual(wiring["candidate_node_id"], graph_id)
        self.assertEqual(wiring["runtime_observation"], "unknown")
        route = wiring["incoming_edge_fallback"]["paths"][0]
        self.assertEqual(route["node_ids"], ["PECS_ID:auto_toc_camlt._extract_with_opencv_grid", graph_id])
        self.assertEqual(route["edges"][0]["callsite_line"], 4)

        selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [candidate], [], "sanitize page token", str(root),
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(len(manifest), 1)
        self.assertEqual(manifest[0]["candidate_id"], source_id)
        self.assertTrue(manifest[0]["same_scope_graph_support"])
        self.assertEqual(manifest[0]["same_scope_graph_node_id"], graph_id)
        self.assertEqual(
            manifest[0]["same_scope_graph_evidence"]["candidate_bound_evidence"]
            ["candidate_wiring"]["runtime_observation"],
            "unknown",
        )

    def test_incomplete_live_route_refresh_preserves_verified_existing_route(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture()
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate.update({
            "workspace_root": str(root),
            "integrity": "pass",
            "validation_checks": {"current_source_identity": "pass"},
        })
        candidate["source_pointer"]["node_id"] = source_id
        original = copy.deepcopy(candidate["candidate_bound_evidence"])
        self.assertGreaterEqual(
            len(PECSLiteRuntimeAdapter._verified_callable_graph_paths(
                {**candidate, "node_id": graph_id}, str(root),
                candidate_node_type_from_exact_join=candidate["node_type"],
            )),
            1,
        )
        missing_refresh = {
            "candidate_line_range": dict(candidate["line_range"]),
            "graph_node_id": graph_id,
            "has_verified_path": False,
            "candidate_wiring": {
                "schema": "pecs.candidate_wiring.v1",
                "state": "unavailable_no_candidate_bound_producer",
                "candidate_node_id": graph_id,
                "runtime_observation": "unknown",
                "incoming_edge_fallback": {
                    "state": "unavailable_no_incoming_edges",
                    "paths": [],
                },
            },
            "candidate_wiring_summary": {"state": "unavailable_no_candidate_bound_producer"},
        }
        projection = {"source_candidates": [candidate], "runtime_targets": []}
        with patch.object(
            PECSServiceFacade, "_nested_static_graph_evidence",
            return_value=({}, {source_id: missing_refresh}),
        ):
            attached = PECSServiceFacade._attach_selected_current_source_routes(
                projection, root,
            )
        self.assertEqual(attached, 0)
        self.assertEqual(candidate["candidate_bound_evidence"], original)
        self.assertEqual(
            candidate["candidate_bound_evidence"]["candidate_wiring"]
            ["incoming_edge_fallback"]["state"],
            "available",
        )

    def test_valid_fresh_direct_route_does_not_replace_existing_multihop_route(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture()
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate.update({
            "workspace_root": str(root),
            "integrity": "pass",
            "validation_checks": {"current_source_identity": "pass"},
        })
        candidate["source_pointer"]["node_id"] = source_id

        existing = candidate["candidate_bound_evidence"]["candidate_wiring"]
        direct_route = existing["incoming_edge_fallback"]["paths"][0]
        launcher_source = "def launch():\n    return _extract_with_opencv_grid(None)\n"
        (root / "launcher.py").write_text(launcher_source, encoding="utf-8")
        launcher_hash = hashlib.sha256(launcher_source.encode("utf-8")).hexdigest()
        launcher_id = "PECS_ID:launcher.launch"
        launcher_node = {
            "node_id": launcher_id,
            "workspace_root": str(root),
            "source_relative_path": "launcher.py",
            "source_file": "launcher.py",
            "source_range": {"start": 1, "end": 2},
            "node_type": "function",
            "class_name": "",
            "method_name": "launch",
            "current_source_sha256": launcher_hash,
            "graph_source_sha256": launcher_hash,
            "source_currentness": "verified_current_graph_source",
        }
        caller_node = direct_route["nodes"][0]
        launcher_edge = {
            "source_node_id": launcher_id,
            "target_node_id": direct_route["node_ids"][0],
            "edge_type": "method_call",
            "direction": "directed",
            "callsite_line": 2,
            "metadata": {
                "line": 2,
                "callsite_line": 2,
                "callsite_file": "launcher.py",
                "callsite_source_sha256": launcher_hash,
                "source_sha256": launcher_hash,
                "target_sha256": caller_node["current_source_sha256"],
            },
        }
        multihop = {
            **direct_route,
            "route_direction": "source_to_candidate",
            "path_source_node_id": launcher_id,
            "node_ids": [launcher_id, *direct_route["node_ids"]],
            "nodes": [launcher_node, *direct_route["nodes"]],
            "edges": [launcher_edge, *direct_route["edges"]],
            "edge_count": 2,
            "edge_types": ["method_call", *direct_route["edge_types"]],
        }
        existing["paths"] = [multihop]
        existing["incoming_edge_fallback"] = {
            "state": "not_needed", "candidate_node_id": graph_id, "paths": [],
        }
        candidate["candidate_bound_evidence"]["candidate_wiring_summary"] = {
            "state": "available", "path_count": 1, "paths_truncated": False,
            "runtime_observation": "unknown",
        }
        retained_before = copy.deepcopy(existing)
        self.assertEqual(
            PECSLiteRuntimeAdapter._verified_callable_graph_paths(
                {**candidate, "node_id": graph_id}, str(root),
                candidate_node_type_from_exact_join=candidate["node_type"],
            ),
            [multihop],
        )

        fresh_direct = {
            "candidate_line_range": dict(candidate["line_range"]),
            "graph_node_id": graph_id,
            "has_verified_path": True,
            "candidate_wiring": {
                "schema": "pecs.candidate_wiring.v1",
                "state": "available",
                "candidate_node_id": graph_id,
                "runtime_observation": "unknown",
                "paths": [],
                "incoming_edge_fallback": {
                    "state": "available",
                    "candidate_node_id": graph_id,
                    "paths": [direct_route],
                },
            },
            "candidate_wiring_summary": {
                "state": "available", "path_count": 1,
                "runtime_observation": "unknown",
            },
        }
        with patch.object(
            PECSServiceFacade, "_nested_static_graph_evidence",
            return_value=({}, {source_id: fresh_direct}),
        ):
            attached = PECSServiceFacade._attach_selected_current_source_routes(
                {"source_candidates": [candidate], "runtime_targets": []}, root,
            )

        self.assertEqual(attached, 0)
        self.assertEqual(
            candidate["candidate_bound_evidence"]["candidate_wiring"],
            retained_before,
        )
        verified = PECSLiteRuntimeAdapter._verified_callable_graph_paths(
            {**candidate, "node_id": graph_id}, str(root),
            candidate_node_type_from_exact_join=candidate["node_type"],
        )
        self.assertEqual(len(verified), 1, "the exact existing route is retained once")
        self.assertEqual(verified[0]["node_ids"], multihop["node_ids"])

    def test_incomplete_live_route_refresh_does_not_preserve_stale_route(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture()
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate.update({
            "workspace_root": str(root),
            "integrity": "pass",
            "validation_checks": {"current_source_identity": "pass"},
        })
        candidate["source_pointer"]["node_id"] = source_id
        route = candidate["candidate_bound_evidence"]["candidate_wiring"]
        for path in route.get("paths", []) + route.get("incoming_edge_fallback", {}).get("paths", []):
            for edge in path.get("edges", []):
                edge.setdefault("metadata", {})["target_sha256"] = "0" * 64
        self.assertEqual(
            PECSLiteRuntimeAdapter._verified_callable_graph_paths(
                {**candidate, "node_id": graph_id}, str(root),
                candidate_node_type_from_exact_join=candidate["node_type"],
            ),
            [],
        )
        missing_refresh = {
            "candidate_line_range": dict(candidate["line_range"]),
            "graph_node_id": graph_id,
            "has_verified_path": False,
            "candidate_wiring": {
                "schema": "pecs.candidate_wiring.v1",
                "state": "unavailable_no_candidate_bound_producer",
                "candidate_node_id": graph_id,
                "runtime_observation": "unknown",
                "incoming_edge_fallback": {
                    "state": "unavailable_no_incoming_edges",
                    "paths": [],
                },
            },
            "candidate_wiring_summary": {"state": "unavailable_no_candidate_bound_producer"},
        }
        projection = {"source_candidates": [candidate], "runtime_targets": []}
        with patch.object(
            PECSServiceFacade, "_nested_static_graph_evidence",
            return_value=({}, {source_id: missing_refresh}),
        ):
            PECSServiceFacade._attach_selected_current_source_routes(projection, root)
        self.assertEqual(
            candidate["candidate_bound_evidence"]["candidate_wiring"]
            ["incoming_edge_fallback"]["state"],
            "unavailable_no_incoming_edges",
        )

    def test_runtime_range_is_refreshed_from_exact_live_source_candidate(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture()
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate["source_currentness"] = "observed_current_at_consultation"
        candidate["source_pointer"]["node_id"] = source_id
        span = dict(candidate["line_range"])
        row = {
            "candidate_id": source_id,
            "same_scope_graph_node_id": graph_id,
            "same_scope_graph_support": True,
            "workspace_root": str(root),
            "file": candidate["file"],
            "node_type": candidate["node_type"],
            "symbol_name": candidate["symbol_name"],
            "line_range": span,
            "source_sha256": candidate["source_sha256"],
            "source_index_sha256": candidate["source_sha256"],
            "source_currentness": candidate["source_currentness"],
            "source_pointer": dict(candidate["source_pointer"]),
        }
        graph_range = {"start": 1, "end": 5416}
        runtime_target = {
            "node_id": graph_id,
            "file": candidate["file"],
            "node_type": candidate["node_type"],
            "line_range": graph_range,
            "source_sha256": candidate["source_sha256"],
            "projection_source_sha256": candidate["source_sha256"],
            "source_pointer": {
                "workspace_root": str(root),
                "file": candidate["file"],
                "line_range": graph_range,
                "source_sha256": candidate["source_sha256"],
            },
            "evidence_score": {"value": 5, "supporting_sources": ["physical_identity"]},
        }
        projection = {
            "workspace_root": str(root),
            "runtime_targets": [runtime_target],
            "source_candidate_manifest": [row],
        }

        count = PECSLiteRuntimeAdapter._refine_runtime_ranges_from_live_source_manifest(
            projection,
        )
        self.assertEqual(count, 1)
        self.assertEqual(runtime_target["graph_line_range"], graph_range)
        self.assertEqual(runtime_target["line_range"], span)
        self.assertEqual(runtime_target["source_pointer"]["line_range"], span)
        self.assertEqual(runtime_target["source_pointer"]["node_id"], source_id)
        self.assertEqual(
            runtime_target["current_source_range_provenance"]["source_candidate_id"],
            source_id,
        )
        self.assertEqual(runtime_target["evidence_score"]["value"], 5)

    def test_runtime_range_refinement_fails_closed_for_stale_or_mismatched_rows(self):
        cases = ("stale_source", "stale_hash", "wrong_graph_id", "wrong_target_root", "wrong_target_file", "ambiguous")
        for case in cases:
            with self.subTest(case=case):
                root, pipeline, builder, candidate, source_id, graph_id = self._fixture()
                self.assertEqual(
                    pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
                )
                candidate["source_currentness"] = "observed_current_at_consultation"
                candidate["source_pointer"]["node_id"] = source_id
                span = dict(candidate["line_range"])
                row = {
                    "candidate_id": source_id,
                    "same_scope_graph_node_id": graph_id,
                    "same_scope_graph_support": True,
                    "workspace_root": str(root),
                    "file": candidate["file"],
                    "node_type": candidate["node_type"],
                    "symbol_name": candidate["symbol_name"],
                    "line_range": span,
                    "source_sha256": candidate["source_sha256"],
                    "source_index_sha256": candidate["source_sha256"],
                    "source_currentness": candidate["source_currentness"],
                    "source_pointer": dict(candidate["source_pointer"]),
                }
                rows = [row]
                if case == "stale_source":
                    row["source_currentness"] = "stale_index"
                elif case == "stale_hash":
                    (root / candidate["file"]).write_text(
                        self.SOURCE + "# changed after discovery\n", encoding="utf-8",
                    )
                elif case == "wrong_graph_id":
                    row["same_scope_graph_node_id"] = "PECS_ID:auto_toc_camlt.other"
                elif case == "ambiguous":
                    duplicate = dict(row)
                    duplicate["candidate_id"] = "PECS_SOURCE_ID:another"
                    duplicate["line_range"] = {
                        "start": span["start"], "end": span["end"] + 1,
                    }
                    duplicate["source_pointer"] = dict(row["source_pointer"])
                    duplicate["source_pointer"]["line_range"] = dict(duplicate["line_range"])
                    rows.append(duplicate)
                graph_range = {"start": 1, "end": 5416}
                runtime_target = {
                    "node_id": graph_id,
                    "file": candidate["file"],
                    "node_type": candidate["node_type"],
                    "line_range": graph_range,
                    "source_sha256": candidate["source_sha256"],
                    "projection_source_sha256": candidate["source_sha256"],
                    "source_pointer": {
                        "workspace_root": str(root),
                        "file": candidate["file"],
                        "line_range": graph_range,
                        "source_sha256": candidate["source_sha256"],
                    },
                }
                if case == "wrong_target_root":
                    runtime_target["source_pointer"]["workspace_root"] = str(root.parent)
                elif case == "wrong_target_file":
                    runtime_target["source_pointer"]["file"] = "outside.py"
                projection = {
                    "workspace_root": str(root),
                    "runtime_targets": [runtime_target],
                    "source_candidate_manifest": rows,
                }
                count = PECSLiteRuntimeAdapter._refine_runtime_ranges_from_live_source_manifest(
                    projection,
                )
                self.assertEqual(count, 0)
                self.assertEqual(runtime_target["line_range"], graph_range)
                self.assertNotIn("current_source_range_provenance", runtime_target)

    def test_class_method_candidate_keeps_method_identity_check(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture(method=True)
        self.assertEqual(pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1)
        self.assertEqual(candidate["candidate_id"], source_id)
        self.assertEqual(candidate["same_scope_graph_node_id"], graph_id)
        candidate["probable_method"] = "different_method"
        _selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [candidate], [], "sanitize page token", str(root),
        )
        self.assertEqual(manifest[0]["same_scope_graph_support"], False)

    def test_wrong_scope_stale_identity_and_malformed_route_are_not_promoted(self):
        cases = (
            {"wrong_scope": True},
            {"stale": True},
            {"candidate_change": "id"},
            {"candidate_change": "hash"},
            {"candidate_change": "span"},
            {"edge_type": EdgeType.IMPORT},
            {"bad_callsite": True},
        )
        for options in cases:
            with self.subTest(options=options):
                root, pipeline, builder, candidate, _source_id, _graph_id = self._fixture(**options)
                attached = pipeline._attach_source_candidate_graph_wiring(builder, [candidate])
                self.assertEqual(attached, 0)
                self.assertNotIn("same_scope_graph_node_id", candidate)

    def _cutoff_case(self, route_state):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        relative = "auto_toc_camlt.py"
        lines = [
            "def _caller(value):",
            "    return normalize_page_label_12(value)",
        ]
        for index in range(13):
            lines.extend((
                f"def normalize_page_label_{index:02d}(value):",
                "    return value",
            ))
        source = "\n".join(lines) + "\n"
        (root / relative).write_text(source, encoding="utf-8")
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        symbols = source_symbols(source)
        candidates = []
        by_name = {row["name"]: row for row in symbols}
        for index in range(13):
            symbol = by_name[f"normalize_page_label_{index:02d}"]
            span = {"start": symbol["line"], "end": symbol["end_line"]}
            candidate_id = _candidate_id(relative, symbol)
            candidates.append({
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "file": relative,
                "probable_file": relative,
                "node_type": "function",
                "symbol_name": symbol["name"],
                "probable_class": "",
                "probable_method": symbol["method"],
                "line_range": span,
                "source_sha256": digest,
                "source_pointer": {
                    "workspace_root": str(root), "file": relative,
                    "line_range": dict(span), "source_sha256": digest,
                },
                "matched_function_terms": ["normalize", "page", "label"],
                "candidate_bound_evidence": {},
            })

        graph = Graph(workspace_root=str(root))
        caller = by_name["_caller"]
        caller_id = "PECS_ID:auto_toc_camlt._caller"
        target_symbol = by_name["normalize_page_label_12"]
        target_id = "PECS_ID:auto_toc_camlt.normalize_page_label_12"
        for symbol, graph_id in ((caller, caller_id), (target_symbol, target_id)):
            span = {"start": symbol["line"], "end": symbol["end_line"]}
            graph.register_node(Node(
                node_id=graph_id,
                node_type=NodeType.FUNCTION,
                canonical_name=symbol["name"],
                source_file=relative,
                metadata={"line_range": span, "source_sha256": digest,
                          "graph_source_sha256": digest,
                          "method": symbol["method"]},
            ))
        if route_state != "none":
            source_node_id = caller_id if route_state != "incomplete" else "PECS_ID:auto_toc_camlt.missing_caller"
            graph.register_edge(Edge(
                edge_id="edge:cutoff-target",
                source_node_id=source_node_id,
                target_node_id=target_id,
                edge_type=EdgeType.METHOD_CALL,
                direction=EdgeDirection.DIRECTED,
                metadata={
                    "line": 99 if route_state == "invalid" else 2,
                    "callsite_file": relative,
                    "callsite_source_sha256": digest,
                    "source_sha256": digest,
                    "target_sha256": digest,
                },
            ))
        pipeline = PECSQueryPipeline.__new__(PECSQueryPipeline)
        pipeline.workspace_root = root
        builder = NavigationGraphBuilder(root, graph)
        pipeline._attach_source_candidate_graph_wiring(builder, candidates)
        selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            candidates, [], "normalize page label", str(root),
        )
        return selected, manifest, counts, candidates

    def test_valid_route_alone_promotes_candidate_across_existing_12_row_cap(self):
        baseline_selected, baseline_manifest, baseline_counts, _ = self._cutoff_case("none")
        baseline_ids = [row["candidate_id"] for row in baseline_manifest]
        target_id = next(
            row["candidate_id"] for row in baseline_manifest
            if row["symbol_name"] == "normalize_page_label_12"
        )
        self.assertEqual(len(baseline_selected), 12)
        self.assertEqual(baseline_counts["materialization_limit"], 12)
        self.assertEqual(baseline_ids[-1], target_id)
        self.assertNotIn(target_id, {row["candidate_id"] for row in baseline_selected})
        self.assertFalse(any(row.get("source_behavior_evidence") for row in baseline_manifest))

        for route_state in ("invalid", "incomplete"):
            with self.subTest(route_state=route_state):
                selected, manifest, counts, _ = self._cutoff_case(route_state)
                self.assertEqual(counts["materialization_limit"], 12)
                self.assertEqual(manifest[-1]["candidate_id"], target_id)
                self.assertNotIn(target_id, {row["candidate_id"] for row in selected})
                self.assertFalse(any(row.get("source_behavior_evidence") for row in manifest))

        selected, manifest, counts, candidates = self._cutoff_case("valid")
        selected_ids = {row["candidate_id"] for row in selected}
        promoted = next(row for row in manifest if row["candidate_id"] == target_id)
        self.assertEqual(counts["materialization_limit"], 12)
        self.assertLess(manifest.index(promoted), 12)
        self.assertIn(target_id, selected_ids)
        self.assertTrue(promoted["same_scope_graph_support"])
        self.assertFalse(promoted.get("source_behavior_evidence"))
        self.assertEqual(
            promoted["same_scope_graph_evidence"]["candidate_bound_evidence"]
            ["candidate_wiring"]["runtime_observation"],
            "unknown",
        )
        self.assertEqual(len(candidates), 13)
        self.assertTrue(all(row["candidate_id"].startswith("PECS_SOURCE_ID:") for row in manifest))


    def test_nested_child_preflight_rebuilds_stale_route_for_action_subject_candidate(self):
        from runtime.workspace.source_symbol_index import SourceSymbolIndex
        from pecs_query.query_parser import QueryParser

        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            relative = "Qt/notes_module_v2.py"
            path = root / relative
            path.parent.mkdir(parents=True)
            decoys = "".join(
                f"    def _paste_pending_annotation_a{index:02d}(self):\n"
                "        return None\n"
                for index in range(12)
            )
            source = (
                "class NotesModuleWindow:\n"
                f"{decoys}"
                "    def _paste_pending_annotations_at(self):\n"
                "        return self._make_annotation_card()\n"
                "    def _dispatch_pending_annotations(self):\n"
                "        return self._paste_pending_annotations_at()\n"
                "    def _make_annotation_card(self):\n"
                "        return {'annotation': 'card'}\n"
            )
            path.write_text(source, encoding="utf-8")
            query = "Where is pending PDF annotation paste into a Notes note page handled?"
            index = SourceSymbolIndex.empty(root)
            index.rebuild([path])
            rows, _stats = index.discover_query_terms(
                QueryParser.parse(query).terms, max_candidates=None,
            )
            target_symbol = next(
                row for row in source_symbols(source)
                if row.get("name") == "NotesModuleWindow._paste_pending_annotations_at"
            )
            target_id = _candidate_id(relative, target_symbol)
            row_ids = [str(row.get("candidate_id") or "") for row in rows]
            self.assertIn(target_id, row_ids[:24])

            attempted = set()
            graph_rows, preflight = PECSLiteRuntimeAdapter._preflight_child_current_source_routes(
                rows, [], query, str(root), PECSServiceFacade._nested_static_graph_evidence,
                attempted_candidate_identities=attempted,
            )
            self.assertIn(preflight["state"], {"routes_refreshed", "no_verified_routes"})
            self.assertEqual(preflight["file_count"], 1)
            self.assertEqual(preflight["source_bytes"], len(source.encode("utf-8")))
            self.assertEqual(preflight["verified_route_count"], 1)
            current = next(row for row in graph_rows if row.get("candidate_id") == target_id)
            target_identity = PECSLiteRuntimeAdapter._source_preflight_identity(
                next(row for row in rows if row.get("candidate_id") == target_id), root,
            )
            self.assertIsNotNone(target_identity)
            self.assertIn(target_identity, attempted)
            current_preflight = current["candidate_bound_evidence"]["current_source_preflight"]
            self.assertEqual(current_preflight["scope"], "nested_child")
            self.assertEqual(current_preflight["workspace_root"], str(root))
            self.assertEqual(current_preflight["source_sha256"], current["source_sha256"])
            route = current["candidate_bound_evidence"]["candidate_wiring"]
            paths = route["incoming_edge_fallback"]["paths"]
            self.assertEqual(len(paths), 1)
            self.assertEqual(paths[0]["route_direction"], "source_to_candidate")
            self.assertEqual(paths[0]["edges"][0]["callsite_line"], 29)
            self.assertEqual(route["runtime_observation"], "unknown")

            selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                rows, graph_rows, query=query, workspace_root=str(root),
                materialization_limit=12,
            )
            self.assertEqual(manifest[0]["candidate_id"], target_id)
            self.assertTrue(manifest[0]["same_scope_graph_support"])
            selected_target = next(
                row for row in selected if row.get("candidate_id") == target_id
            )
            self.assertEqual(
                selected_target.get("same_scope_graph_node_id"),
                current.get("same_scope_graph_node_id"),
            )
            self.assertEqual(
                selected_target["candidate_bound_evidence"]["current_source_preflight"],
                current_preflight,
            )
            selected_route = selected_target["candidate_bound_evidence"]["candidate_wiring"]
            self.assertEqual(selected_route["runtime_observation"], "unknown")
            self.assertEqual(
                selected_route["incoming_edge_fallback"]["paths"][0]["edges"][0]["callsite_line"],
                29,
            )
            self.assertEqual(counts["materialization_limit"], 12)

    def test_second_child_preflight_skips_only_exact_prior_source_attempts(self):
        root = Path("/synthetic/Beta 2").resolve()
        candidate = {
            "candidate_id": "PECS_SOURCE_ID:manual-page-map",
            "node_id": "PECS_SOURCE_ID:manual-page-map",
            "workspace_root": str(root),
            "file": "enhanced_auto_toc_UI_v2.py",
            "probable_class": "EnhancedAutoTOCUI_v2",
            "probable_method": "open_page_mapping_dialog",
            "node_type": "method",
            "line_range": {"start": 1754, "end": 1781},
            "source_sha256": "a" * 64,
            "source_pointer": {
                "workspace_root": str(root),
                "file": "enhanced_auto_toc_UI_v2.py",
                "line_range": {"start": 1754, "end": 1781},
                "source_sha256": "a" * 64,
            },
            "candidate_bound_evidence": {},
        }
        identity = PECSLiteRuntimeAdapter._source_preflight_identity(candidate, root)
        self.assertIsNotNone(identity)

        already_attempted = copy.deepcopy(candidate)
        not_attempted = copy.deepcopy(candidate)
        not_attempted["source_sha256"] = "b" * 64
        not_attempted["source_pointer"]["source_sha256"] = "b" * 64
        already_wired = copy.deepcopy(candidate)
        already_wired["candidate_bound_evidence"] = {
            "current_source_preflight": {
                "state": "verified_current_static_possible_wiring",
                "scope": "nested_child",
                "source_sha256": "a" * 64,
                "line_range": {"start": 1754, "end": 1781},
            },
        }

        needing, skipped = PECSLiteRuntimeAdapter._selected_candidates_needing_preflight(
            [already_attempted, not_attempted, already_wired], root, {identity},
        )

        self.assertEqual(needing, [not_attempted])
        self.assertEqual(skipped, 1)

    def test_current_child_source_route_survives_stale_parallel_topology_lane(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture(method=True)
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate.update({
            "candidate_kind": "current_source",
            "source_match_type": "query_term_overlap",
            "source_currentness": "verified_current_source",
            "topology_state": "current_source_static_possible_wiring",
            "authority_type": "advisory",
            "advisory": True,
            "runtime_status": "not_established",
            "matched_query_terms": ["parser", "sanitize", "page", "token"],
            "matched_file_terms": [],
            "matched_class_terms": ["parser"],
            "matched_function_terms": ["sanitize", "page", "token"],
            "same_scope_graph_node_id": graph_id,
            "workspace_root": str(root),
        })
        candidate["source_pointer"]["node_id"] = source_id
        candidate["candidate_bound_evidence"]["static_graph_evidence"] = {
            "schema": "pecs.candidate_wiring.v1",
            "state": "available_static_possible_wiring",
            "workspace_root": str(root),
            "graph_node_id": graph_id,
            "runtime_observation": "unknown",
        }
        candidate["candidate_bound_evidence"]["current_source_preflight"] = {
            "state": "verified_current_static_possible_wiring",
            "scope": "nested_child",
            "workspace_root": str(root),
            "source_sha256": candidate["source_sha256"],
            "line_range": dict(candidate["line_range"]),
        }

        pecs = root / ".pecs"
        pecs.mkdir(parents=True)
        stale_hash = "0" * 64
        stale_span = {
            "start": candidate["line_range"]["start"] - 1,
            "end": candidate["line_range"]["end"] - 1,
        }
        (pecs / "locality_index.json").write_text(json.dumps({
            graph_id: {
                "file": candidate["file"],
                "source_sha256": stale_hash,
                "line_range": stale_span,
            },
        }), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(json.dumps({
            "workspace_metadata": {"workspace_root": str(root)},
        }), encoding="utf-8")

        target = {
            "node_id": graph_id,
            "same_scope_graph_node_id": graph_id,
            "file": candidate["file"],
            "probable_class": candidate["probable_class"],
            "probable_method": candidate["probable_method"],
            "line_range": dict(candidate["line_range"]),
            "projection_source_sha256": candidate["source_sha256"],
            "source_pointer": {
                "workspace_root": str(root),
                "file": candidate["file"],
                "line_range": dict(candidate["line_range"]),
                "source_sha256": candidate["source_sha256"],
            },
        }
        base_projection = {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "runtime_targets": [target],
            "source_candidates": [candidate],
            "source_candidate_manifest": [{"candidate_id": source_id}],
            "source_candidate_manifest_summary": {
                "total": 1, "materialized": 1, "materialization_offset": 0,
            },
            "locality_assessment": {"state": "candidate"},
            "pecs_lite_status": {"authority_confidence": 0.2},
        }
        checker = ContextValidityChecker(root, query="Parser sanitize page token")
        source_state = checker.classify_source_candidates(base_projection)[0]
        target_state = checker.classify_targets(base_projection)[0]
        self.assertEqual(source_state["integrity"], "pass", source_state)
        self.assertEqual(target_state["checks"]["topology_correspondence"], "fail", target_state)
        self.assertEqual(target_state["checks"]["code_file_correspondence"], "pass", target_state)
        self.assertEqual(target_state["checks"]["symbol_correspondence"], "pass", target_state)
        self.assertTrue(
            ProjectionRecoveryController._verified_current_child_route(candidate, root),
            candidate["candidate_bound_evidence"],
        )
        calls = []

        def runner(**kwargs):
            calls.append(kwargs)
            return copy.deepcopy(base_projection)

        result = ProjectionRecoveryController(
            runner, root, query="Parser sanitize page token", max_recovery_runs=2,
        ).execute()

        self.assertEqual(len(calls), 1, "stale graph evidence must not force offset-12 recovery")
        self.assertEqual(calls[0].get("materialization_offset"), 0)
        self.assertEqual(result["status"], "source_only")
        self.assertEqual(result["runtime_targets"], [])
        self.assertEqual(len(result["source_candidates"]), 1)
        projected = result["source_candidates"][0]
        self.assertEqual(projected["integrity"], "pass")
        self.assertEqual(projected["runtime_status"], "not_established")
        route = projected["candidate_bound_evidence"]["candidate_wiring"]
        self.assertEqual(route["runtime_observation"], "unknown")
        self.assertEqual(
            route["incoming_edge_fallback"]["paths"][0]["edges"][0]["callsite_line"],
            3,
        )
        conflict = projected["candidate_bound_evidence"]["contradictions"]["observed"][0]
        self.assertEqual(
            conflict["type"],
            "persisted_topology_revision_conflicts_with_current_source",
        )
        self.assertEqual(conflict["persisted_source_sha256"], [stale_hash])
        self.assertEqual(conflict["persisted_line_range"], stale_span)
        self.assertEqual(conflict["projected_target_line_range"], candidate["line_range"])
        self.assertEqual(conflict["current_source_pointer"]["line_range"], candidate["line_range"])
        self.assertEqual(result["stale_topology_demotions"][0]["persisted_line_range"], stale_span)
        self.assertEqual(result["stale_topology_demotions"][0]["current_line_range"], candidate["line_range"])
        self.assertEqual(
            conflict["current_source_pointer"]["source_sha256"],
            candidate["source_sha256"],
        )
        enriched_contradictions = PECSLiteRuntimeAdapter._merge_candidate_contradictions(
            projected["candidate_bound_evidence"]["contradictions"],
            {"state": "none_observed", "observed": []},
        )
        self.assertEqual(enriched_contradictions["observed"], [conflict])
        self.assertEqual(result["stale_topology_demotions"][0]["runtime"], "unknown")

        other_path = root / "other.py"
        other_path.write_text(self.METHOD_SOURCE, encoding="utf-8")
        other_symbol = next(
            row for row in source_symbols(self.METHOD_SOURCE)
            if row.get("name") == "Parser._sanitize_page_token"
        )
        other_target = {
            "node_id": "PECS_ID:other.Parser._sanitize_page_token",
            "file": "other.py",
            "probable_class": "Parser",
            "probable_method": "_sanitize_page_token",
            "line_range": {
                "start": other_symbol["line"],
                "end": other_symbol["end_line"],
            },
        }
        mixed_projection = copy.deepcopy(base_projection)
        mixed_projection["runtime_targets"].append(other_target)
        mixed_result = ProjectionRecoveryController(
            lambda **_kwargs: copy.deepcopy(mixed_projection),
            root,
            query="Parser sanitize page token",
            max_recovery_runs=0,
        ).execute()
        self.assertEqual(mixed_result["status"], "source_only")
        self.assertEqual(mixed_result["runtime_targets"], [])
        self.assertEqual(
            [item["candidate_id"] for item in mixed_result["source_candidates"]],
            [source_id],
        )
        self.assertIn(
            other_target["node_id"],
            [
                item.get("node_id")
                for item in mixed_result["runtime_candidate_diagnostics"].get("items", [])
            ],
        )

    def test_stale_sibling_revision_does_not_demote_current_graph_identity(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture(method=True)
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate.update({
            "candidate_kind": "current_source",
            "source_match_type": "query_term_overlap",
            "source_currentness": "verified_current_source",
            "topology_state": "current_source_static_possible_wiring",
            "authority_type": "advisory",
            "advisory": True,
            "matched_query_terms": ["parser", "sanitize", "page", "token"],
            "matched_class_terms": ["parser"],
            "matched_function_terms": ["sanitize", "page", "token"],
            "same_scope_graph_node_id": graph_id,
            "workspace_root": str(root),
        })
        candidate["source_pointer"]["node_id"] = source_id
        candidate["candidate_bound_evidence"]["static_graph_evidence"] = {
            "state": "available_static_possible_wiring",
            "workspace_root": str(root),
            "graph_node_id": graph_id,
            "runtime_observation": "unknown",
        }
        candidate["candidate_bound_evidence"]["current_source_preflight"] = {
            "state": "verified_current_static_possible_wiring",
            "scope": "nested_child",
            "workspace_root": str(root),
            "source_sha256": candidate["source_sha256"],
            "line_range": dict(candidate["line_range"]),
        }
        pecs = root / ".pecs"
        pecs.mkdir(parents=True)
        (pecs / "locality_index.json").write_text(json.dumps({
            graph_id: {
                "file": candidate["file"],
                "source_sha256": candidate["source_sha256"],
                "line_range": dict(candidate["line_range"]),
            },
            "PECS_ID:auto_toc_camlt.Parser._unrelated": {
                "file": candidate["file"],
                "source_sha256": "0" * 64,
                "line_range": {"start": 1, "end": 1},
            },
        }), encoding="utf-8")
        target = {
            "node_id": graph_id,
            "same_scope_graph_node_id": graph_id,
            "file": candidate["file"],
            "probable_class": candidate["probable_class"],
            "probable_method": candidate["probable_method"],
            "line_range": dict(candidate["line_range"]),
            "projection_source_sha256": candidate["source_sha256"],
        }
        projection = {
            "runtime_targets": [target],
            "source_candidates": [candidate],
            "source_candidate_manifest": [{"candidate_id": source_id}],
            "source_candidate_manifest_summary": {"materialized": 1},
        }
        checker = ContextValidityChecker(root, query="Parser sanitize page token")
        target_states = checker.classify_targets(projection)
        source_states = checker.classify_source_candidates(projection)
        controller = ProjectionRecoveryController(
            lambda **_kwargs: copy.deepcopy(projection), root,
            query="Parser sanitize page token", max_recovery_runs=0,
        )
        demoted = controller._demote_stale_topology_with_current_child_route(
            projection, checker, target_states, source_states,
        )
        self.assertEqual(target_states[0]["checks"]["topology_correspondence"], "fail")
        self.assertEqual(demoted, [])
        self.assertEqual(projection["runtime_targets"], [target])
        self.assertNotIn("stale_topology_demotions", projection)

        mismatched_target = copy.deepcopy(target)
        mismatched_target["source_pointer"] = {
            "workspace_root": str(root),
            "file": candidate["file"],
            "line_range": {"start": 1, "end": 2},
            "source_sha256": "0" * 64,
        }
        mismatched_projection = copy.deepcopy(projection)
        mismatched_projection["runtime_targets"] = [mismatched_target]
        mismatched_checker = ContextValidityChecker(
            root, query="Parser sanitize page token",
        )
        mismatched_demotions = controller._demote_stale_topology_with_current_child_route(
            mismatched_projection,
            mismatched_checker,
            mismatched_checker.classify_targets(mismatched_projection),
            mismatched_checker.classify_source_candidates(mismatched_projection),
        )
        self.assertEqual(mismatched_demotions, [])
        self.assertEqual(mismatched_projection["runtime_targets"], [mismatched_target])

    def test_action_grounded_source_fallback_survives_unrelated_recovery_page(self):
        root, pipeline, builder, candidate, source_id, graph_id = self._fixture(method=True)
        self.assertEqual(
            pipeline._attach_source_candidate_graph_wiring(builder, [candidate]), 1,
        )
        candidate.update({
            "candidate_kind": "current_source",
            "source_match_type": "query_term_overlap",
            "source_currentness": "verified_current_source",
            "topology_state": "current_source_static_possible_wiring",
            "authority_type": "advisory",
            "advisory": True,
            "runtime_status": "not_established",
            "matched_query_terms": ["parser", "sanitize", "page", "token"],
            "matched_file_terms": [],
            "matched_class_terms": ["parser"],
            "matched_function_terms": ["sanitize", "page", "token"],
            "matched_functional_actions": ["sanitize"],
            "matched_functional_subjects": ["parser", "page", "token"],
            "same_scope_graph_node_id": graph_id,
            "workspace_root": str(root),
        })
        candidate["source_pointer"]["node_id"] = source_id
        candidate["candidate_bound_evidence"]["static_graph_evidence"] = {
            "state": "available_static_possible_wiring",
            "workspace_root": str(root),
            "graph_node_id": graph_id,
            "runtime_observation": "unknown",
        }
        candidate["candidate_bound_evidence"]["current_source_preflight"] = {
            "state": "verified_current_static_possible_wiring",
            "scope": "nested_child",
            "workspace_root": str(root),
            "source_sha256": candidate["source_sha256"],
            "line_range": dict(candidate["line_range"]),
        }
        (root / ".pecs").mkdir()
        (root / ".pecs/locality_index.json").write_text(json.dumps({
            graph_id: {
                "file": candidate["file"],
                "source_sha256": "0" * 64,
                "line_range": {
                    "start": candidate["line_range"]["start"] - 1,
                    "end": candidate["line_range"]["end"] - 1,
                },
            },
        }), encoding="utf-8")
        (root / ".pecs/topology_compact.json").write_text(json.dumps({
            "workspace_metadata": {"workspace_root": str(root)},
        }), encoding="utf-8")

        stale_target = {
            "node_id": graph_id,
            "same_scope_graph_node_id": graph_id,
            "file": candidate["file"],
            "probable_class": candidate["probable_class"],
            "probable_method": candidate["probable_method"],
            "line_range": dict(candidate["line_range"]),
            "projection_source_sha256": candidate["source_sha256"],
            "source_pointer": {
                "workspace_root": str(root),
                "file": candidate["file"],
                "line_range": dict(candidate["line_range"]),
                "source_sha256": candidate["source_sha256"],
            },
        }
        unrelated_failed = {
            "node_id": "PECS_ID:other.Unrelated", "file": "other.py",
            "probable_method": "unrelated", "line_range": {"start": 1, "end": 2},
            "projection_source_sha256": "0" * 64,
        }
        first = {
            "runtime_targets": [stale_target, unrelated_failed],
            "source_candidates": [candidate],
            "source_candidate_manifest": [{"candidate_id": source_id}],
            "source_candidate_manifest_summary": {
                "total": 1, "materialized": 1, "materialization_offset": 0,
            },
            "locality_assessment": {"state": "candidate"},
            "pecs_lite_status": {"authority_confidence": 0.2},
        }
        unrelated_valid = {
            "node_id": "PECS_ID:other.Unrelated", "file": "other.py",
            "probable_method": "unrelated", "line_range": {"start": 1, "end": 2},
            "integrity": "pass",
            "matched_functional_actions": [],
            "matched_functional_subjects": [],
        }
        other_source = root / "other.py"
        other_source.write_text(self.METHOD_SOURCE, encoding="utf-8")
        other_digest = hashlib.sha256(self.METHOD_SOURCE.encode("utf-8")).hexdigest()
        other_symbol = next(
            row for row in source_symbols(self.METHOD_SOURCE)
            if row.get("name") == "Parser._sanitize_page_token"
        )
        relevant_valid = copy.deepcopy(unrelated_valid)
        relevant_valid.update({
            "node_id": "PECS_ID:other.Parser._sanitize_page_token",
            "file": "other.py",
            "probable_method": "_sanitize_page_token",
            "probable_class": "Parser",
            "line_range": {"start": other_symbol["line"], "end": other_symbol["end_line"]},
            "projection_source_sha256": other_digest,
            "matched_functional_actions": ["sanitize"],
            "matched_functional_subjects": ["parser", "page"],
        })
        calls = []

        def runner(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return copy.deepcopy(first)
            retry = copy.deepcopy(first)
            retry["runtime_targets"] = [unrelated_valid]
            retry["source_candidates"] = []
            retry["source_candidate_manifest"] = []
            retry["source_candidate_manifest_summary"] = {
                "total": 54, "materialized": 12, "materialization_offset": 12,
            }
            return retry

        controller = ProjectionRecoveryController(
            runner, root, query="sanitize page token in Parser", max_recovery_runs=1,
        )
        result = controller.execute()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["materialization_offset"], 0)
        self.assertEqual(calls[1]["materialization_offset"], 12)
        self.assertEqual(result["projection_view"], "same_attempt_verified_source_only")
        self.assertEqual(result["status"], "source_only")
        self.assertEqual(result["runtime_targets"], [])
        self.assertEqual(len(result["source_candidates"]), 1)
        self.assertEqual(
            result["source_candidates"][0]["candidate_id"], source_id,
        )
        self.assertEqual(
            result["source_candidates"][0]["candidate_bound_evidence"]
            ["candidate_wiring"]["runtime_observation"],
            "unknown",
        )
        diagnostics = result["runtime_candidate_diagnostics"]
        self.assertEqual(diagnostics["state"], "retained_for_drilldown")
        self.assertEqual(diagnostics["count"], 1)
        self.assertEqual(len(result["stale_topology_demotions"]), 1)
        self.assertEqual(
            result["pecs_context_validation"]["selected_run_index"], 1,
        )

        # A matching, individually current runtime candidate remains primary;
        # the source-only fallback must not replace supported runtime evidence.
        controller = ProjectionRecoveryController(
            lambda **_kwargs: {
                **copy.deepcopy(first),
                "runtime_targets": [relevant_valid],
            },
            root, query="sanitize page token in Parser", max_recovery_runs=0,
        )
        runtime_result = controller.execute()
        self.assertEqual(runtime_result["status"], "success")
        self.assertEqual(
            runtime_result["runtime_targets"][0]["node_id"],
            relevant_valid["node_id"],
        )


if __name__ == "__main__":
    unittest.main()
