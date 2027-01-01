"""Exact locality joins and v3 card/detail evidence parity."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.pecs_service_facade import (
    _candidate_at_retrieval,
    _candidate_physical_identity,
    _decorate_v3_candidate_detail,
    _merge_exact_locality_projection_evidence,
    _retained_source_selector_for_candidate,
    PECSServiceFacade,
)
from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data


class ProjectionDetailEvidenceParityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "module.py"
        self.source.write_text(
            "class Widget:\n    def do_it(self):\n        return 1\n"
            "\ndef caller(widget):\n    return widget.do_it()\n",
            encoding="utf-8",
        )
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.function_span = {"start": 2, "end": 3}
        self.class_span = {"start": 1, "end": 3}

    def tearDown(self):
        self.temp.cleanup()

    def _candidate(self, kind="method", *, path=None, digest=None, span=None,
                   class_name="Widget", method_name="do_it"):
        span = span or (self.class_span if kind == "class" else self.function_span)
        return {
            "candidate_id": f"id-{kind}",
            "candidate_kind": "current_source",
            "node_type": kind,
            "file": path or "module.py",
            "probable_file": path or "module.py",
            "probable_class": class_name,
            "probable_method": "" if kind == "class" else method_name,
            "resolved_symbol": class_name if kind == "class" else method_name,
            "line_range": dict(span),
            "source_sha256": digest or self.digest,
            "source_pointer": {
                "workspace_root": str(self.root),
                "file": path or "module.py",
                "line_range": dict(span),
                "source_sha256": digest or self.digest,
            },
        }

    def test_exact_identity_join_supports_function_and_class_candidates(self):
        for kind in ("method", "class"):
            with self.subTest(kind=kind):
                source = self._candidate(kind)
                displayed = self._candidate(kind)
                identity = _candidate_physical_identity(source, self.root)
                self.assertIsNotNone(identity)
                self.assertEqual(identity, _candidate_physical_identity(displayed, self.root))
                displayed["candidate_wiring"] = {"state": "available"}
                merged = _merge_exact_locality_projection_evidence(
                    source, displayed, self.root, displayed["candidate_id"],
                )
                self.assertEqual(merged["candidate_wiring"], {"state": "available"})
                self.assertEqual(
                    merged["projection_evidence_join"]["state"],
                    "exact_same_physical_locality",
                )

    def test_v3_detail_selector_uses_exact_retained_source_identity(self):
        candidate = {
            "candidate_id": "PECS_ID:module.Widget.do_it",
            "source": {
                "file": "module.py",
                "line_range": dict(self.function_span),
                "source_sha256": self.digest,
            },
            "source_pointer": {"workspace_root": str(self.root)},
            "_scope_root": str(self.root),
        }
        manifest_row = self._candidate("method")
        manifest_row["candidate_id"] = "PECS_SOURCE_ID:verified-source-row"
        manifest_row["node_id"] = manifest_row["candidate_id"]
        self.assertEqual(
            _retained_source_selector_for_candidate(
                candidate, [manifest_row], str(self.root)
            ),
            manifest_row["candidate_id"],
        )
        changed_hash = dict(manifest_row, source_sha256="b" * 64)
        self.assertEqual(
            _retained_source_selector_for_candidate(
                candidate, [changed_hash], str(self.root)
            ),
            "",
        )
        self.assertEqual(
            _retained_source_selector_for_candidate(
                candidate, [manifest_row, dict(manifest_row)], str(self.root)
            ),
            "",
        )

    def test_identity_mismatches_never_join(self):
        source = self._candidate("method")
        mismatches = (
            self._candidate("method", path="other.py"),
            self._candidate("method", digest="b" * 64),
            self._candidate("method", span={"start": 2, "end": 4}),
            self._candidate("method", class_name="OtherWidget"),
            self._candidate("method", method_name="other_method"),
            self._candidate("function", class_name="Widget", method_name="do_it"),
        )
        for displayed in mismatches:
            with self.subTest(displayed=displayed):
                displayed["candidate_wiring"] = {"state": "must_not_borrow"}
                merged = _merge_exact_locality_projection_evidence(
                    source, displayed, self.root, displayed["candidate_id"],
                )
                self.assertIs(merged, source)
                self.assertNotIn("candidate_wiring", merged)
        outside = self._candidate("method")
        outside["source_pointer"]["workspace_root"] = str(self.root.parent)
        self.assertIsNone(_candidate_physical_identity(outside, self.root))

    def test_detail_uses_graph_node_id_when_source_index_id_is_a_different_alias(self):
        self.source.write_text(
            "class Writer:\n"
            "    pass\n"
            "class Area:\n"
            "    @contextmanager\n"
            "    def begin(self):\n"
            "        yield Writer()\n",
            encoding="utf-8",
        )
        raw = self.source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        graph_data = build_static_workspace_graph_data(
            str(self.root), {"module.py": raw}, {"module.py": digest},
        )
        graph_id = "PECS_ID:module.Writer"
        graph_node = graph_data.runtime_locality_payload[graph_id]
        caller_id = "PECS_ID:module.Area.begin"
        self.assertEqual(
            graph_data.runtime_locality_payload[caller_id]["source_binding"]["state"],
            "uncertain",
        )

        source_index_id = "PECS_SOURCE_ID:source-index-writer"
        target = {
            "candidate_id": source_index_id,
            "node_id": source_index_id,
            "candidate_kind": "current_source",
            "node_type": graph_node["symbol_kind"],
            "file": "module.py",
            "probable_file": "module.py",
            "probable_class": graph_node["class"],
            "probable_method": graph_node["method"] or "",
            "resolved_symbol": graph_node["class"],
            "line_range": dict(graph_node["line_range"]),
            "source_sha256": digest,
            "workspace_root": str(self.root),
            "source_pointer": {
                "workspace_root": str(self.root),
                "file": "module.py",
                "line_range": dict(graph_node["line_range"]),
                "source_sha256": digest,
            },
        }
        graph_summary, graph_rows = PECSServiceFacade._nested_static_graph_evidence(
            self.root, [target], source_paths=[self.source],
        )
        self.assertEqual(graph_summary["wired_candidate_count"], 1)
        PECSServiceFacade._attach_nested_static_graph_evidence(
            self.root, [target], graph_rows,
        )
        wiring = target["candidate_bound_evidence"]["candidate_wiring"]
        self.assertEqual(wiring["candidate_node_id"], graph_id)

        # The source row and displayed card are the same exact physical object,
        # while their display selector remains PECS_SOURCE_ID rather than PECS_ID.
        merged = _merge_exact_locality_projection_evidence(
            target, dict(target), self.root, source_index_id,
        )
        self.assertEqual(
            merged["projection_evidence_join"]["state"],
            "exact_same_physical_locality",
        )
        self.assertEqual(
            merged["projection_evidence_join"]["display_candidate_id"],
            source_index_id,
        )
        detail = _decorate_v3_candidate_detail(
            {"recommendation": False, "evidence_state": {}}, merged, self.root,
        )
        self.assertEqual(
            detail["evidence_state"]["static_wiring"],
            "available_static_possible_wiring",
        )
        route = detail["static_wiring"]["routes"][0]
        self.assertEqual(route["path_target_node_id"], graph_id)
        self.assertEqual(route["edges"][0]["metadata"]["line"], 6)
        self.assertEqual(route["runtime_observation"], "unknown")
        self.assertFalse(detail["recommendation"])

        class FreshSourceAdapter:
            def build_projection_safe(self, **_kwargs):
                fresh = {
                    key: value for key, value in target.items()
                    if key not in {
                        "candidate_bound_evidence", "candidate_wiring",
                        "candidate_wiring_summary", "topology_state",
                    }
                }
                fresh.update({
                    "integrity": "pass",
                    "source_currentness": "verified_current_source",
                    "validation_checks": {"current_source_identity": "pass"},
                    "candidate_bound_evidence": {
                        "evidence_coverage": {
                            "static_topology": {"state": "not_correlated"},
                        },
                    },
                })
                return {
                    "source_candidates": [fresh],
                    "source_candidate_manifest_summary": {},
                }

        facade = PECSServiceFacade(str(self.root))
        projection_id = "beta-detail-graph-alias-parity"
        retained = {
            "workspace_evidence_scope": {"source_workspace": str(self.root)},
            "canonical_query": {"issue": "Locate Writer construction"},
            "profile_class": "small",
            "source_candidate_manifest": [dict(target)],
            "source_candidates": [target],
        }
        facade._projections[projection_id] = facade._encode_retained_projection(
            json.dumps(retained)
        )
        facade._projection_response_views[projection_id] = "locality_card.v3"
        with patch.object(facade, "_resolve_adapter", return_value=FreshSourceAdapter()):
            detail_response = facade.projection(
                projection_id,
                candidate_id=source_index_id,
                source_workspace_root=str(self.root),
            )
        same_session_detail = detail_response["candidate"]
        self.assertEqual(
            same_session_detail["evidence_state"]["static_wiring"],
            "available_static_possible_wiring",
        )
        self.assertEqual(
            same_session_detail["static_wiring"]["routes"][0]["path_target_node_id"],
            graph_id,
        )
        self.assertEqual(
            same_session_detail["static_wiring"]["routes"][0]["edges"][0]["metadata"]["line"],
            6,
        )
        self.assertEqual(
            same_session_detail["static_wiring"]["runtime_observation"],
            "unknown",
        )

    def test_detail_route_is_withheld_when_any_cited_source_file_changed(self):
        caller = self.root / "caller.py"
        caller.write_text("def caller(widget):\n    return widget.do_it()\n", encoding="utf-8")
        caller_hash = hashlib.sha256(caller.read_bytes()).hexdigest()
        target = self._candidate("method")
        target["candidate_id"] = "candidate"
        target["node_id"] = "candidate"
        route = {
            "candidate_node_id": "candidate",
            "nodes": [
                {
                    "node_id": "caller", "workspace_root": str(self.root),
                    "source_relative_path": "caller.py",
                    "current_source_sha256": caller_hash,
                    "graph_source_sha256": caller_hash,
                },
                {
                    "node_id": "candidate", "workspace_root": str(self.root),
                    "source_relative_path": "module.py",
                    "current_source_sha256": self.digest,
                    "graph_source_sha256": self.digest,
                },
            ],
        }
        with patch(
            "integrations.pecs_lite_runtime_adapter.PECSLiteRuntimeAdapter._verified_callable_graph_paths",
            return_value=[route],
        ):
            fresh = _decorate_v3_candidate_detail(
                _candidate_at_retrieval(target, self.root), target, self.root,
            )
            self.assertEqual(
                fresh["static_wiring"]["source_currentness"],
                "verified_unchanged_since_consultation",
            )
            self.assertEqual(len(fresh["static_wiring"]["routes"]), 1)
            caller.write_text(
                "def caller(widget):\n    return None  # changed route source\n",
                encoding="utf-8",
            )
            stale = _decorate_v3_candidate_detail(
                _candidate_at_retrieval(target, self.root), target, self.root,
            )
        self.assertEqual(
            stale["static_wiring"]["source_currentness"],
            "stale_source_changed_since_consultation",
        )
        self.assertEqual(stale["evidence_state"]["static_wiring"], "stale_since_consultation")
        self.assertEqual(stale["static_wiring"]["routes"], [])

    def test_detail_preserves_candidate_runtime_but_not_static_route_execution(self):
        target = self._candidate("method")
        target["candidate_bound_evidence"] = {
            "evidence_coverage": {
                "runtime_observation": {"state": "confirmed_application_runtime"},
            },
        }
        candidate = _candidate_at_retrieval(target, self.root)
        with patch(
            "integrations.pecs_lite_runtime_adapter.PECSLiteRuntimeAdapter._verified_callable_graph_paths",
            return_value=[],
        ):
            detail = _decorate_v3_candidate_detail(candidate, target, self.root)
        self.assertEqual(
            detail["evidence_state"]["runtime_observation"],
            "confirmed_application_runtime",
        )
        self.assertEqual(detail["static_wiring"]["runtime_observation"], "unknown")

    def test_detail_separates_validated_static_route_from_query_correlation(self):
        caller = {
            "node_id": "caller", "workspace_root": str(self.root),
            "source_relative_path": "module.py", "source_range": {"start": 5, "end": 6},
            "current_source_sha256": self.digest, "graph_source_sha256": self.digest,
            "source_currentness": "verified_current_graph_source",
            "class_name": "", "method_name": "caller", "node_type": "method",
        }
        target_node = {
            "node_id": "candidate", "workspace_root": str(self.root),
            "source_relative_path": "module.py", "source_range": self.function_span,
            "current_source_sha256": self.digest, "graph_source_sha256": self.digest,
            "source_currentness": "verified_current_graph_source",
            "class_name": "Widget", "method_name": "do_it", "node_type": None,
        }
        fallback_path = {
            "candidate_node_id": "candidate", "state": "available_static_possible_wiring",
            "route_direction": "source_to_candidate", "path_source_node_id": "caller",
            "path_target_node_id": "candidate", "node_ids": ["caller", "candidate"],
            "nodes": [caller, target_node], "runtime_observation": "unknown",
            "edges": [{
                "edge_type": "method_call", "source_node_id": "caller",
                "target_node_id": "candidate", "direction": "directed",
                "callsite_line": 6,
                "metadata": {"callsite_file": "module.py", "callsite_source_sha256": self.digest},
            }],
        }
        displayed = self._candidate("method")
        displayed["candidate_id"] = "candidate"
        displayed["node_id"] = "candidate"
        displayed["evidence_score"] = {
            "sources": {"static_topology": {
                "state": "supported", "citations": [{"artifact": "graph.json", "node_id": "candidate"}],
            }},
        }
        displayed["candidate_bound_evidence"] = {
            "candidate_node_id": "candidate",
            "evidence_coverage": {"static_topology": {"state": "not_correlated"}},
            "candidate_wiring": {
                "schema": "pecs.candidate_wiring.v1", "candidate_node_id": "candidate",
                "runtime_observation": "unknown", "paths": [{
                    "candidate_node_id": "candidate", "state": "unavailable_same_node_no_edge",
                    "edge_count": 0,
                }],
                "incoming_edge_fallback": {"state": "available", "paths": [fallback_path]},
            },
        }
        unjoined = self._candidate("method")
        unjoined["candidate_id"] = "candidate"
        unjoined["node_id"] = "candidate"
        unjoined["candidate_bound_evidence"] = displayed["candidate_bound_evidence"]
        unjoined_detail = _decorate_v3_candidate_detail(
            {"evidence_state": {}}, unjoined, self.root,
        )
        self.assertEqual(unjoined_detail["static_wiring"]["routes"], [])

        # Current source materialization has a distinct source-index ID; only
        # the exact workspace/path/hash/range/scope join may reuse the graph ID.
        target = self._candidate("method")
        target["candidate_id"] = "PECS_SOURCE_ID:source"
        target["node_id"] = "PECS_SOURCE_ID:source"
        target["candidate_bound_evidence"] = {
            "evidence_coverage": {"static_topology": {"state": "not_correlated"}},
        }
        target = _merge_exact_locality_projection_evidence(
            target, displayed, self.root, "candidate",
        )
        self.assertEqual(
            target["projection_evidence_join"]["state"],
            "exact_same_physical_locality",
        )
        self.assertEqual(
            target["projection_evidence_join"]["identity_key"][7], "method",
        )
        detail = {"recommendation": False, "evidence_state": {"static_topology": "not_correlated"}}
        result = _decorate_v3_candidate_detail(detail, target, self.root)

        self.assertEqual(result["evidence_state"]["static_wiring"], "available_static_possible_wiring")
        self.assertEqual(result["evidence_state"]["static_topology"], "supported")
        self.assertEqual(result["evidence_state"]["static_topology_correlation"], "not_correlated")
        self.assertEqual(result["evidence_state"]["runtime_observation"], "unknown")
        self.assertEqual(result["static_wiring"]["routes"][0]["edges"][0]["callsite_line"], 6)
        self.assertFalse(result["recommendation"])

        facade = PECSServiceFacade(str(self.root))
        projection_id = "projection-parity-fixture"
        projection = {
            "workspace_root": str(self.root),
            "canonical_query": {"issue": "Widget do_it route"},
            "workspace_evidence_scope": {"source_workspace": str(self.root)},
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            "source_candidates": [target],
        }
        facade._projections[projection_id] = facade._encode_retained_projection(
            json.dumps(projection)
        )
        facade._projection_response_views[projection_id] = "locality_card.v3"
        detail = facade.projection(
            projection_id, candidate_id="PECS_SOURCE_ID:source",
        )["candidate"]
        self.assertEqual(detail["evidence_state"]["static_wiring"], "available_static_possible_wiring")
        self.assertEqual(detail["evidence_state"]["static_topology"], "supported")
        self.assertEqual(detail["evidence_state"]["static_topology_correlation"], "not_correlated")
        self.assertEqual(detail["static_wiring"]["routes"][0]["edges"][0]["callsite_line"], 6)
        self.assertFalse(detail.get("recommendation", False))

    def test_exact_current_detail_preserves_context_validator_rejection(self):
        target = self._candidate("method")
        target["candidate_id"] = "PECS_SOURCE_ID:context-rejected"
        target["node_id"] = target["candidate_id"]
        target["source_currentness"] = "observed_current_at_consultation"

        class ContextRejectedAdapter:
            def build_projection_safe(self, **_kwargs):
                fresh = dict(target)
                fresh.update({
                    "integrity": "fail",
                    "source_currentness": "unverified",
                    "validation_checks": {"current_source_identity": "fail"},
                    "validation_reasons": [
                        "function-term evidence does not match current AST"
                    ],
                    "recommendation": False,
                })
                return {
                    "source_candidates": [fresh],
                    "source_candidate_manifest_summary": {},
                }

        facade = PECSServiceFacade(str(self.root))
        projection_id = "context-rejected-detail"
        retained = {
            "workspace_evidence_scope": {"source_workspace": str(self.root)},
            "canonical_query": {"issue": "Locate the current function"},
            "profile_class": "small",
            "source_candidate_manifest": [dict(target)],
            "source_candidates": [dict(target)],
        }
        facade._projections[projection_id] = facade._encode_retained_projection(
            json.dumps(retained)
        )
        facade._projection_response_views[projection_id] = "locality_card.v3"
        with patch.object(facade, "_resolve_adapter", return_value=ContextRejectedAdapter()):
            detail_response = facade.projection(
                projection_id,
                candidate_id=target["candidate_id"],
                source_workspace_root=str(self.root),
            )
        detail = detail_response["candidate"]
        self.assertEqual(detail["integrity"], "fail")
        self.assertEqual(detail["detail_validation_state"], "validator_rejected")
        self.assertEqual(
            detail["validation_reasons"],
            ["function-term evidence does not match current AST"],
        )
        self.assertFalse(detail["recommendation"])
        self.assertEqual(
            detail["line_range_currentness_at_retrieval"],
            "verified_unchanged_since_consultation",
        )


if __name__ == "__main__":
    unittest.main()
