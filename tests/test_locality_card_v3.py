"""Focused contract tests for the opt-in, copy-aware locality card v3."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integrations.pecs_service_facade import PECSServiceFacade
from integrations.pecs_service_facade import (
    _compact_candidate_evidence,
    _runtime_log_quality_from_targets,
)
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_mcp_server import _dispatch
from integrations.consumer_output_v3 import (
    MAX_LOCALITY_CARD_V3_BYTES,
    _human_projection,
    compact_locality_card_v3_for_mcp,
    locality_card_v3_text,
)


def candidate(root, relative, node_id, method, matched, *, score=4, route=True,
              role=None, binding_state="effective", entrypoint=False):
    source_hash = hashlib.sha256((relative + method).encode()).hexdigest()
    source_object = {
        "workspace_root": str(root),
        "source_relative_path": relative,
        "source_range": {"start": 10, "end": 18},
        "current_source_sha256": source_hash,
        "indexed_source_sha256": source_hash,
        "source_currentness": "matches_indexed_source",
        "source_binding": {
            "state": binding_state,
            "group_id": f"group-{node_id}",
            "definition_index": 1,
            "definition_count": 1,
            "evidence_basis": "same_scope_ast",
        },
    }
    evidence = {
        "matched_query_terms": matched,
        "source_provenance": {"source_objects": {node_id: source_object}},
    }
    if route:
        upstream_id = f"{node_id}-caller"
        upstream_hash = hashlib.sha256((relative + "caller").encode()).hexdigest()
        nodes = [
            {
                "node_id": upstream_id,
                "workspace_root": str(root),
                "source_relative_path": relative,
                "source_range": {"start": 2, "end": 8},
                "current_source_sha256": upstream_hash,
                "graph_source_sha256": upstream_hash,
                "source_currentness": "verified_current_graph_source",
                "qualified_name": "ViewController.open_viewer",
                "source_binding": {"state": "single_definition"},
            },
            {
                "node_id": node_id,
                "workspace_root": str(root),
                "source_relative_path": relative,
                "source_range": {"start": 10, "end": 18},
                "current_source_sha256": source_hash,
                "graph_source_sha256": source_hash,
                "source_currentness": "verified_current_graph_source",
                "qualified_name": method,
                "source_binding": source_object["source_binding"],
            },
        ]
        route_path = {
            "state": "available_static_possible_wiring",
            "route_direction": "source_to_candidate",
            "path_source_node_id": upstream_id,
            "path_target_node_id": node_id,
            "node_ids": [upstream_id, node_id],
            "nodes": nodes,
            "edges": [{
                "edge_id": f"edge-{node_id}",
                "source_node_id": upstream_id,
                "target_node_id": node_id,
                "edge_type": "method_call",
                "direction": "source_to_target",
                "callsite_line": 7,
                "metadata": {"callsite_file": relative, "callsite_line": 7},
            }],
        }
        if entrypoint:
            route_path["registered_entrypoint_anchors"] = [{
                "state": "verified_current_graph_entrypoint",
                "node_id": upstream_id,
                "source_relative_path": relative,
                "source_range": {"start": 2, "end": 8},
                "source_sha256": upstream_hash,
            }]
        evidence["candidate_wiring"] = {
            "incoming_edge_fallback": {
                "state": "available",
                "candidate_node_id": node_id,
                "paths": [route_path],
            },
        }
    value = {
        "node_id": node_id,
        "candidate_id": node_id,
        "candidate_kind": "current_source",
        "file": relative,
        "probable_file": relative,
        "probable_class": "ViewController",
        "probable_method": method,
        "node_type": "method",
        "line_range": {"start": 10, "end": 18},
        "source_pointer": {
            "workspace_root": str(root),
            "file": relative,
            "line_range": {"start": 10, "end": 18},
            "source_sha256": source_hash,
        },
        "integrity": "pass",
        "validation_checks": {"current_source_identity": "pass"},
        "evidence_score": {"value": score, "matched_terms": matched},
        "matched_query_terms": matched,
        "candidate_bound_evidence": evidence,
    }
    if role:
        value["candidate_role"] = role
    return value


class LocalityCardV3Tests(unittest.TestCase):
    def test_runtime_log_quality_is_separate_from_candidate_execution_state(self):
        target = {
            "candidate_bound_evidence": {
                "evidence_coverage": {
                    "runtime_observation": {"state": "unknown"},
                },
                "runtime_activation_context": {
                    "state": "partial",
                    "invalid_record_count": 6,
                    "record_count": 0,
                    "application_runtime_confirmation": "not_established",
                    "source_pointer": {
                        "artifact": ".pecs/runtime_activation.jsonl",
                        "artifact_sha256": "a" * 64,
                    },
                },
            },
        }
        evidence = _compact_candidate_evidence(target, "runtime_targets")
        self.assertEqual(evidence["runtime_observation"], "unknown")
        self.assertEqual(
            _runtime_log_quality_from_targets([target]),
            "partial_invalid_records:6",
        )

    def test_runtime_log_quality_does_not_claim_candidate_execution(self):
        target = {
            "candidate_bound_evidence": {
                "runtime_activation_context": {
                    "state": "unavailable",
                    "invalid_record_count": 0,
                    "application_runtime_confirmation": "not_established",
                },
            },
        }
        evidence = _compact_candidate_evidence(target, "runtime_targets")
        self.assertEqual(evidence["runtime_observation"], "unknown")
        self.assertEqual(_runtime_log_quality_from_targets([target]), "unavailable")

    def test_runtime_log_quality_is_workspace_level_not_candidate_binding(self):
        target = {
            "candidate_bound_evidence": {
                "runtime_activation_context": {
                    "state": "partial",
                    "invalid_record_count": 6,
                },
            },
        }
        self.assertEqual(
            _runtime_log_quality_from_targets([target]),
            "partial_invalid_records:6",
        )

    def test_source_index_candidate_uses_exact_live_graph_alias_for_route(self):
        from runtime.workspace.source_symbol_index import _candidate_id

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            relative = "auto_toc_camlt.py"
            source = (
                "def caller():\n"
                "    return _extract_with_opencv_grid()\n"
                "\n"
                "def _extract_with_opencv_grid():\n"
                "    return None\n"
            )
            path = root / relative
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
            source_id = _candidate_id(relative, {
                "kind": "function", "name": "_extract_with_opencv_grid", "line": 4,
            })
            graph_id = "PECS_ID:auto_toc_camlt._extract_with_opencv_grid"
            item = candidate(
                root, relative, source_id, "_extract_with_opencv_grid",
                ["graphical", "table", "detection", "opencv", "grid",
                 "extraction", "contents", "pages"], score=10,
            )
            item.update({
                "node_type": "function",
                "symbol_name": "_extract_with_opencv_grid",
                "probable_class": "",
                "probable_method": "_extract_with_opencv_grid",
                "line_range": {"start": 4, "end": 5},
                "source_sha256": digest,
                "same_scope_graph_node_id": graph_id,
                "source_currentness": "observed_current_at_consultation",
                "source_pointer": {
                    "workspace_root": str(root), "file": relative,
                    "line_range": {"start": 4, "end": 5},
                    "source_sha256": digest,
                },
            })
            evidence = item["candidate_bound_evidence"]
            source_object = evidence["source_provenance"]["source_objects"][source_id]
            source_object.update({
                "source_range": {"start": 4, "end": 5},
                "current_source_sha256": digest,
                "indexed_source_sha256": digest,
            })
            caller_id = "PECS_ID:auto_toc_camlt.caller"
            graph_caller = {
                "node_id": caller_id, "workspace_root": str(root),
                "source_relative_path": relative, "source_file": relative,
                "class_name": None, "method_name": "caller",
                "source_range": {"start": 1, "end": 2},
                "current_source_sha256": digest, "graph_source_sha256": digest,
                "source_currentness": "verified_current_graph_source",
                "source_binding": {"state": "single_definition"},
            }
            graph_target = {
                "node_id": graph_id, "workspace_root": str(root),
                "source_relative_path": relative, "source_file": relative,
                "class_name": None, "method_name": "_extract_with_opencv_grid",
                "source_range": {"start": 4, "end": 5},
                "current_source_sha256": digest, "graph_source_sha256": digest,
                "source_currentness": "verified_current_graph_source",
                "source_binding": {"state": "single_definition"},
            }
            route = {
                "candidate_node_id": graph_id,
                "path_source_node_id": caller_id,
                "path_target_node_id": graph_id,
                "route_direction": "source_to_candidate",
                "state": "available_static_possible_wiring",
                "node_ids": [caller_id, graph_id],
                "nodes": [graph_caller, graph_target],
                "edges": [{
                    "source_node_id": caller_id, "target_node_id": graph_id,
                    "edge_type": "method_call", "direction": "source_to_target",
                    "callsite_line": 2,
                    "metadata": {"callsite_file": relative, "callsite_line": 2},
                }],
            }
            evidence["candidate_wiring"] = {
                "schema": "pecs.candidate_wiring.v1",
                "candidate_node_id": graph_id,
                "runtime_observation": "unknown",
                "paths": [],
                "incoming_edge_fallback": {"state": "available", "paths": [route]},
            }

            card = self.card(
                root,
                "graphical table detection OpenCV grid extraction for table of contents pages",
                [item],
                include_verified_routes=True,
            )

        self.assertEqual([row["candidate_id"] for row in card["candidates"]], [source_id])
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertEqual(
            card["candidates"][0]["source"]["range"], {"start": 4, "end": 5},
        )
        self.assertIn("caller", card["human_readable_projection"])

    def test_source_index_candidate_rejects_mismatched_graph_alias(self):
        from runtime.workspace.source_symbol_index import _candidate_id

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            relative = "auto_toc_camlt.py"
            source = "def caller():\n    return _extract_with_opencv_grid()\n\ndef _extract_with_opencv_grid():\n    return None\n"
            digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
            source_id = _candidate_id(relative, {
                "kind": "function", "name": "_extract_with_opencv_grid", "line": 4,
            })
            item = candidate(
                root, relative, source_id, "_extract_with_opencv_grid",
                ["graphical", "table", "detection", "opencv", "grid",
                 "extraction", "contents", "pages"], score=10,
            )
            item.update({
                "workspace_root": str(root), "node_type": "function",
                "symbol_name": "_extract_with_opencv_grid", "probable_class": "",
                "probable_method": "_extract_with_opencv_grid",
                "line_range": {"start": 4, "end": 5},
                "source_sha256": digest,
                "same_scope_graph_node_id": "PECS_ID:auto_toc_camlt.wrong_symbol",
                "source_currentness": "observed_current_at_consultation",
                "source_pointer": {
                    "workspace_root": str(root), "file": relative,
                    "line_range": {"start": 4, "end": 5},
                    "source_sha256": digest,
                },
            })
            evidence = item["candidate_bound_evidence"]
            evidence["candidate_wiring"] = {
                "schema": "pecs.candidate_wiring.v1",
                "candidate_node_id": "PECS_ID:auto_toc_camlt._extract_with_opencv_grid",
                "runtime_observation": "unknown", "paths": [],
                "incoming_edge_fallback": {"state": "available", "paths": []},
            }
            item["candidate_bound_evidence"]["source_provenance"]["source_objects"][source_id].update({
                "source_range": {"start": 4, "end": 5},
                "current_source_sha256": digest,
                "indexed_source_sha256": digest,
            })
            card = self.card(
                root,
                "graphical table detection OpenCV grid extraction for table of contents pages",
                [item],
            )

        self.assertEqual(card["candidates"], [])
        self.assertEqual(
            card["advisory_matches"]["reasons"],
            [{"reason": "wiring_not_established", "count": 1}],
        )

    def test_v3_renders_source_freshness_separately_from_index_freshness(self):
        digest = "a" * 64
        card = {
            "human_readable_projection": "query: example",
            "producer_currentness": {"state": "current"},
            "locality_assessment": {
                "state": "candidate", "acceptance_state": "not_established",
            },
            "candidate_coverage": {"omitted": 0},
            "advisory_matches": {"count": 0},
            "projection_id": "freshness-test",
        }
        candidate_row = {
            "candidate_id": "PECS_ID:module.function",
            "symbol": "function", "score": 3,
            "source": {"absolute_path": "/workspace/module.py",
                       "range": {"start": 10, "end": 20}},
            "source_currentness": "observed_current_at_consultation",
            "source_sha256": digest,
            "evidence": {"physical": "verified_current"},
        }
        scope = {"relationship": "nested_child", "child_code_index": {
            "state": "ready", "topology_ready": True,
            "locality_entry_count": 10, "currentness": "not_verified",
        }}
        rendered = _human_projection(card, [candidate_row], scope, {}, "")
        self.assertIn("artifact_freshness=not_verified", rendered)
        self.assertIn("producer_revision=current", rendered)
        self.assertIn(f"src=current@query sha={digest[:12]}", rendered)

    def test_verified_physical_candidate_gets_consultation_currentness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            item = candidate(root, "src/viewer.py", "viewer", "open_viewer", ["viewer"])
            card = self.card(root, "viewer", [item])
        projected = card["candidates"][0]
        self.assertEqual(projected["evidence"]["physical"], "verified_current")
        self.assertEqual(projected["source_currentness"], "verified_current_at_consultation")
        self.assertEqual(len(projected["source_sha256"]), 64)

    def test_card_discloses_low_relevance_unbound_history_omission(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ordinary = {
                "canonical_query": {"issue": "HighlightNavigationRail wrong place"},
                "workspace_root": str(root),
                "workspace_evidence_scope": {
                    "relationship": "nested_child",
                    "source_workspace": str(root),
                    "source_role": "possible_beta_or_test_child",
                    "child_code": {"index": {
                        "state": "ready", "topology_ready": True,
                        "locality_entry_count": 1, "currentness": "not_verified",
                    }},
                    "parent_history": {
                        "workspace": str(root.parent),
                        "source_state": "ingested",
                        "indexed_thread_count": 1,
                        "indexed_message_count": 2,
                        "decision_history": {
                            "episode_count": 1,
                            "qualifying_report_count": 0,
                            "returned_report_count": 0,
                            "low_relevance_unbound_omitted": 1,
                            "reports": [],
                        },
                    },
                },
                "locality_assessment": {
                    "state": "candidate", "acceptance_state": "not_established",
                    "authority": "advisory", "best_relevance_score": 0.1,
                },
                "source_candidates": [],
                "conversation_episode_evidence": {
                    "source_state": "ingested", "episodes": [],
                    "candidate_linkage": "not_established",
                },
            }
            rendered = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="history-threshold-test", workspace_root=str(root),
            )
            body = locality_card_v3_text(rendered)
        self.assertIn("Low-relevance unbound history reads omitted=1", body)
        self.assertIn("pecs_history_audit", body)

    def test_low_relevance_unbound_episode_does_not_abort_v3_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pointer = {
                "role": "user", "thread_id": "thread-low-relevance",
                "turn_id": "turn-2", "message_id": "message-low-relevance",
                "text_sha256": "a" * 64,
            }
            ordinary = {
                "canonical_query": {"issue": "HighlightNavigationRail appears in the wrong place"},
                "workspace_root": str(root),
                "workspace_evidence_scope": {
                    "source_workspace": str(root),
                    "source_role": "parent_workspace",
                },
                "locality_assessment": {
                    "state": "insufficient_locality",
                    "acceptance_state": "not_established",
                },
                "source_candidates": [],
                "conversation_episode_evidence": {
                    "source_state": "ingested",
                    "episodes": [{
                        "episode_id": "episode-low-relevance-unbound",
                        "causality_assessment": {
                            "reported_outcome": "user_reported_regression",
                            "claim_status": "source_reported_not_independently_verified",
                            "implementation_causality": "not_established",
                        },
                        "pairing": {"query_similarity": 0.0577},
                        "candidate_binding": {"state": "unbound", "object_ids": []},
                        "reaction_attribution": {"state": "source_role_user"},
                        "reaction_signals": [{"type": "regression_report"}],
                        "user_source_pointer": pointer,
                        "source_pointers": [pointer],
                    }],
                    "candidate_linkage": "not_established",
                },
            }
            result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="low-relevance-render-test",
                workspace_root=str(root),
            )

        self.assertEqual(result["response_view"], "locality_card.v3")
        self.assertNotEqual(
            result["human_readable_projection"],
            "PECS could not safely create the compact locality card.",
        )
        self.assertIn("PECS LOCALITY v3", result["human_readable_projection"])
        history = result["history_evidence"]
        self.assertEqual(history["episodes"], [])
        self.assertEqual(history["low_relevance_unbound_omitted"], 1)
        self.assertIn("history reads omitted=1", result["human_readable_projection"])

    def card(self, root, query, candidates, role="parent_workspace", include_verified_routes=False,
             locality_state="candidate"):
        ordinary = {
            "canonical_query": {"issue": query},
            "workspace_root": str(root),
            "workspace_evidence_scope": {
                "source_workspace": str(root),
                "source_role": role,
            },
            "locality_assessment": {
                "state": locality_state,
                "acceptance_state": "not_established",
                "authority": "advisory",
                "best_relevance_score": 0.61,
                "threshold": 0.7,
            },
            "source_candidates": candidates,
        }
        return PECSServiceFacade.compact_locality_card_v3(
            ordinary, "v3-test-projection", str(root),
            include_verified_routes=include_verified_routes,
        )

    def test_verified_static_candidate_is_not_suppressed_by_generic_score_threshold(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            item = candidate(
                root, "src/grid.py", "grid-candidate", "extract_grid",
                ["opencv", "grid", "extraction"], score=10,
            )
            card = self.card(
                root, "OpenCV grid extraction", [item],
                locality_state="insufficient_locality",
                include_verified_routes=True,
            )

        self.assertEqual(card["locality_assessment"]["state"], "candidate")
        self.assertEqual(
            card["locality_assessment"]["acceptance_state"], "not_established",
        )
        self.assertEqual(card["locality_assessment"]["best_relevance_score"], 0.61)
        self.assertEqual(len(card["candidates"]), 1)
        self.assertIn("grid-candidate", card["candidate_routes"])

    def test_compact_card_cites_related_progress_summary_separately_from_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            continuity = root / ".pecs" / "continuity"
            continuity.mkdir(parents=True)
            event_id = "progress-event-test"
            summary = "Repaired OpenCV table grid extraction while preserving row anchors."
            (continuity / "conversation_history_index.json").write_text(json.dumps({
                "schema": "pecs.conversation_history.v1",
                "threads": {}, "thread_count": 0, "message_count": 0,
                "progress_events": [{
                    "event_id": event_id, "event_type": "chat_event",
                    "evidence_class": "consumer_progress_summary", "source": "copilot",
                    "timestamp": 100.0, "text": summary,
                    "text_sha256": hashlib.sha256(summary.encode()).hexdigest(),
                    "candidate_binding": "unbound", "candidate_ids": [],
                    "source_pointer": {
                        "artifact": ".pecs/ai_chat_history.json", "event_id": event_id,
                        "workspace_root": str(root), "source": "copilot",
                        "text_sha256": hashlib.sha256(summary.encode()).hexdigest(),
                        "pointer_basis": "history_artifact_event_id_not_native_chat_message_id",
                    },
                }], "progress_event_count": 1,
            }))
            row = candidate(root, "src/grid.py", "node-grid", "extract_grid", ["opencv", "grid", "extraction"])
            card = self.card(root, "OpenCV table grid extraction", [row])

        notes = card["history_evidence"]["progress_notes"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["event_id"], event_id)
        self.assertEqual(notes[0]["candidate_binding"], "unbound")
        self.assertEqual(notes[0]["outcome"], "not_classified")
        self.assertEqual(notes[0]["implementation_causality"], "not_established")
        self.assertEqual(notes[0]["source_scope"], "workspace")

    def test_verified_candidate_routes_are_available_only_by_internal_opt_in(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/viewer.py", "viewer", "open_viewer", ["viewer"], route=True)
        legacy = self.card(root, "open_viewer", [item])
        self.assertNotIn("candidate_routes", legacy)
        compact = self.card(root, "open_viewer", [item], include_verified_routes=True)
        route = compact["candidate_routes"]["viewer"][0]
        self.assertEqual(route["edges"][0]["type"], "method_call")
        self.assertEqual(route["edges"][0]["callsite"], str(root / "src/viewer.py") + ":7")
        self.assertEqual(route["nodes"][-1]["path"], str(root / "src/viewer.py"))

    def test_stale_graph_producer_is_disclosed_without_suppressing_current_source(self):
        from pecs_pro.artifact_provenance import publish_currentness

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            artifact_dir = root / ".pecs"
            artifact_dir.mkdir()
            (artifact_dir / "locality_index.json").write_text(
                json.dumps({"PECS_ID:viewer": {"file": "src/viewer.py"}}),
                encoding="utf-8",
            )
            (artifact_dir / "topology_compact.json").write_text(
                json.dumps({"entrypoints": ["PECS_ID:viewer"], "edges": []}),
                encoding="utf-8",
            )
            marker = publish_currentness(root, Path(__file__).resolve().parents[1])
            marker["producer"]["fingerprint"] = "0" * 64
            (artifact_dir / "producer_currentness.json").write_text(
                json.dumps(marker), encoding="utf-8",
            )

            item = candidate(root, "src/viewer.py", "viewer", "open_viewer",
                             ["pdf", "viewer"], route=True)
            card = self.card(root, "Open PDF viewer", [item])

        self.assertEqual(card["producer_currentness"]["state"],
                         "producer_revision_mismatch")
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertIn("Index producer mismatch;",
                      card["human_readable_projection"])

    def test_candidate_history_read_is_cited_and_keeps_uncertainty_separate(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/viewer.py", "viewer", "open_viewer", ["viewer"])
        item["candidate_bound_evidence"]["historical_evidence"] = {
            "state": "unbound",
            "inferred_episode_associations": [{
                "episode_id": "episode-user-rejection",
                "association_type": "reported_code_reference",
                "association_state": "reported_reference",
                "reported_outcome": "user_reported_rejection",
                "outcome_scope": "episode_level_unattributed",
                "source_pointers": [{
                    "role": "user", "thread_id": "thread-1", "turn_id": "turn-2",
                    "message_id": "message-user", "text_sha256": "a" * 64,
                }],
                "identity": "not_established",
                "implementation_causality": "not_established",
                "independent_verification": "not_established",
                "uncertainty": "The user reported rejection in this episode; no exact edit link is established.",
            }],
        }
        card = self.card(root, "viewer", [item], include_verified_routes=True)
        read = card["candidates"][0]["history_reads"][0]
        self.assertEqual(read["episode_id"], "episode-user-rejection")
        self.assertEqual(read["reported_outcome"], "user_reported_rejection")
        self.assertEqual(read["source_pointer"]["message_id"], "message-user")
        self.assertEqual(read["source_pointer"]["text_sha256"], "a" * 64)
        self.assertEqual(read["identity"], "not_established")
        self.assertEqual(read["implementation_causality"], "not_established")
        self.assertIn("identity/cause/verification not established", card["human_readable_projection"])
        self.assertNotIn("history_reads", card["candidates"][0]["evidence"])

    def test_candidate_history_without_cited_user_pointer_is_not_projected(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/viewer.py", "viewer", "open_viewer", ["viewer"])
        item["candidate_bound_evidence"]["historical_evidence"] = {
            "inferred_episode_associations": [{
                "episode_id": "assistant-only", "association_type": "inferred_language_match",
                "source_pointers": [{"role": "assistant", "message_id": "assistant-message"}],
            }],
        }
        card = self.card(root, "viewer", [item])
        self.assertNotIn("history_reads", card["candidates"][0])
        self.assertNotIn("Chat read:", card["human_readable_projection"])

    def test_cited_event_gets_exact_partial_thread_coverage_and_source_hash_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            continuity = root / ".pecs" / "continuity"
            continuity.mkdir(parents=True)
            text = "User reported a prior OpenCV extraction change."
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            pointer = {
                "thread_id": "thread-partial", "turn_id": "turn-user",
                "message_id": "message-user", "text_sha256": digest,
                "text_truncated": True, "text_hash_scope": "retrieved_text",
            }
            (continuity / "conversation_history_index.json").write_text(
                json.dumps({
                    "schema": "pecs.conversation_history.v1",
                    "threads": {"thread-partial": {
                        "complete": False,
                        "events": [{
                            "thread_id": "thread-partial", "turn_id": "turn-user",
                            "message_id": "message-user", "role": "user",
                            "text": text, "sha256": digest,
                            "text_truncated": True,
                            "text_hash_scope": "retrieved_text",
                        }],
                    }},
                    "thread_count": 1, "message_count": 1,
                }), encoding="utf-8",
            )
            row = candidate(root, "src/grid.py", "grid", "extract_grid",
                            ["opencv", "grid"])
            ordinary = {
                "canonical_query": {"issue": "OpenCV grid extraction"},
                "workspace_root": str(root),
                "workspace_evidence_scope": {
                    "source_workspace": str(root), "source_role": "primary_workspace",
                },
                "locality_assessment": {
                    "state": "candidate", "acceptance_state": "not_established",
                    "authority": "advisory", "best_relevance_score": 0.5,
                    "threshold": 0.7,
                },
                "source_candidates": [row],
                "conversation_episode_evidence": {
                    "source_state": "ingested",
                    "episodes": [{
                        "episode_id": "episode-partial",
                        "reported_outcome": "unclassified",
                        "user_source_pointer": pointer,
                        "source_pointers": [pointer],
                        "candidate_binding": {"state": "unbound"},
                        "causality_assessment": {
                            "claim_status": "source_reported_not_independently_verified",
                            "implementation_causality": "not_established",
                            "independent_verification": "not_established",
                        },
                    }],
                },
                "conversation_history_coverage": {
                    "source_state": "ingested", "indexed_thread_count": 1,
                    "indexed_message_count": 1,
                    "thread_coverage_summary": {
                        "indexed_threads": 1, "complete_threads": 0,
                        "partial_threads": 1,
                    },
                },
            }

            rendered = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="partial-history-projection",
                workspace_root=str(root),
            )

        cited = rendered["history_evidence"]["episodes"][0]["source_pointer"]
        self.assertEqual(cited["thread_coverage"], "partial")
        self.assertTrue(cited["text_truncated"])
        self.assertEqual(cited["role"], "user")
        self.assertEqual(cited["text_hash_scope"], "retrieved_text")
        self.assertNotIn("source_text_sha256", cited)
        body = locality_card_v3_text(rendered)
        self.assertIn("coverage=partial", body)
        self.assertIn("Text is truncated; SHA-256 scope=retrieved_text.", body)

    def test_multiconcept_weak_overlap_is_drilldown_only(self):
        with self.subTest("named callable remains eligible"):
            root = Path("/workspace").resolve()
            named = candidate(root, "src/render.py", "render-table", "render_table",
                              ["render_table", "selected", "cells"], score=8)
            weak = candidate(root, "src/gpu.py", "gpu-helper", "gpu_helper",
                             ["gpu"], score=7)
            card = self.card(root, "Call render_table for selected cells across GPU workloads",
                             [weak, named])
            self.assertEqual(card["candidates"][0]["candidate_id"], "render-table")
            self.assertNotIn("gpu-helper", [item["candidate_id"] for item in card["candidates"]])
            self.assertEqual(card["advisory_matches"]["count"], 1)
            self.assertEqual(card["advisory_matches"]["reasons"], [{
                "reason": "requested_operation_not_supported", "count": 1,
            }])
            self.assertEqual(card["locality_assessment"]["acceptance_state"], "not_established")

    def test_unwired_extractor_and_unmatched_technology_helper_are_advisory(self):
        root = Path("/workspace").resolve()
        warning = candidate(
            root, "Qt/auto_toc_dialog_rewrite.py", "warning",
            "_warn_custom_graphical_table_requirement", ["graphical", "table"],
            route=True,
        )
        grid_helper = candidate(
            root, "AR backed up script files/auto_toc_v1.py", "grid-helper",
            "_word_grid_from_page", ["graphical", "table", "grid"],
            route=False,
        )
        extractor = candidate(
            root, "auto_toc_camlt.py", "opencv-extractor",
            "_extract_with_opencv_grid", ["extract", "opencv", "grid"],
            route=False,
        )
        warning["probable_class"] = "AutoTOCDialog"
        grid_helper["probable_class"] = "GraphicalTableDetector"
        extractor["probable_class"] = "AutoTOC"

        card = self.card(
            root,
            "graphical table detection OpenCV grid extraction for table of contents pages",
            [warning, grid_helper, extractor],
        )

        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["locality_assessment"]["state"], "insufficient_locality")
        self.assertIn({"reason": "wiring_not_established", "count": 1}, card["advisory_matches"]["reasons"])
        self.assertIn("No candidate meets all primary criteria; routed provisional candidates follow.",
                      card["human_readable_projection"])

    def test_wiring_qualification_precedes_callable_compound_coverage(self):
        root = Path("/workspace").resolve()
        detector = candidate(
            root, "deskewing_extraction.py", "deskew-detector",
            "enhanced_toc_detection", ["detection", "extraction", "opencv"],
            route=True,
        )
        detector["matched_function_terms"] = ["detection"]
        detector["matched_file_terms"] = ["extraction"]
        extractor = candidate(
            root, "auto_toc_camlt.py", "opencv-grid-extractor",
            "_extract_with_opencv_grid", ["extract", "opencv", "grid"],
            route=False,
        )
        extractor["matched_function_terms"] = ["extract", "opencv", "grid"]
        wrapper = candidate(
            root, "deskewing_extraction.py", "deskew-wrapper",
            "extract_with_deskewing", ["extract", "extraction"],
            route=True,
        )
        wrapper["matched_function_terms"] = ["extract"]
        for item in (detector, extractor, wrapper):
            item["probable_class"] = "TOCProcessor"

        card = self.card(
            root,
            "graphical table detection OpenCV grid extraction for table of contents pages",
            [detector, wrapper, extractor],
        )
        rows = {item["candidate_id"]: item for item in card["candidates"]}

        self.assertEqual(card["candidates"][0]["candidate_id"], "deskew-detector")
        self.assertEqual(
            rows["deskew-detector"]["term_coverage"]["functional_action_hits"],
            ["detection"],
        )
        self.assertEqual(rows["deskew-detector"]["tier"], "primary")
        self.assertIn({"reason": "wiring_not_established", "count": 1}, card["advisory_matches"]["reasons"])

    def test_wired_subject_only_helper_is_advisory_below_action_matched_extractor(self):
        root = Path("/workspace").resolve()
        helper = candidate(
            root, "Qt/auto_toc_dialog_rewrite.py", "opencv-mode-check",
            "_is_full_opencv_for_pages", ["opencv", "pages"], route=True,
        )
        extractor = candidate(
            root, "auto_toc_camlt.py", "opencv-grid-extractor",
            "_extract_with_opencv_grid", ["extract", "opencv", "grid"], route=True,
        )
        card = self.card(
            root,
            "graphical table detection OpenCV grid extraction for table of contents pages",
            [helper, extractor],
        )

        rows = {row["candidate_id"]: row for row in card["candidates"]}
        self.assertEqual(card["candidates"][0]["candidate_id"], "opencv-grid-extractor")
        self.assertEqual(rows["opencv-grid-extractor"]["tier"], "primary")
        self.assertNotIn("opencv-mode-check", rows)
        self.assertIn({
            "reason": "requested_operation_not_supported", "count": 1,
        }, card["advisory_matches"]["reasons"])

    def test_hash_bound_current_source_operation_evidence_reaches_candidate_coverage(self):
        root = Path("/workspace").resolve()
        query = (
            "In Beta 2, where does the manual table-of-contents page-mapping "
            "workflow write selected physical PDF page numbers back to TOC "
            "entries, and how does the UI navigate to those mapped pages?"
        )
        row = candidate(
            root, "enhanced_auto_toc_UI_v2.py", "manual-map",
            "open_page_mapping_dialog",
            ["manual", "page-mapping", "toc", "mapped", "entries"],
            route=True,
        )
        row["current_source_operation_evidence"] = {
            "state": "hash_verified_current_python",
            "source_sha256": row["source_pointer"]["source_sha256"],
            "line_range": dict(row["line_range"]),
            "matched_requirements": ["apply page mapping to TOC entries"],
        }
        card = self.card(root, query, [row], role="branch_or_test_child")
        self.assertEqual(
            card["candidates"][0]["term_coverage"]["operation_hits"],
            ["apply page mapping to TOC entries"],
        )
        self.assertEqual(card["candidates"][0]["tier"], "primary")

    def test_explicit_notes_exclusion_applies_to_functions_in_the_same_file(self):
        root = Path("/workspace").resolve()
        selection = candidate(root, "pdf_canvas_viewer.py", "drag-selection",
                              "_update_cross_page_selection", ["pdf", "selection", "pages"])
        send = candidate(root, "pdf_canvas_viewer.py", "send-notes",
                         "_send_selected_text_to_notes_direct", ["pdf", "text", "notes"], score=100)
        drag = self.card(
            root, "Where does dragging a text selection across pages work in the PDF viewer, excluding Notes?",
            [send, selection],
        )
        self.assertEqual([row["candidate_id"] for row in drag["candidates"]], ["drag-selection"])
        self.assertEqual(drag["candidates"][0]["term_coverage"]["operation_hits"], ["cross-page selection"])
        self.assertIn({"reason": "explicit_subject_exclusion", "count": 1},
                      drag["advisory_matches"]["reasons"])
        notes = self.card(
            root, "Where does the PDF viewer send selected text to the Notes module?",
            [send, selection],
        )
        self.assertEqual([row["candidate_id"] for row in notes["candidates"]], ["send-notes"])

    def test_related_bookmark_route_is_not_implementation_of_an_unsupported_feature(self):
        root = Path("/workspace").resolve()
        bookmark = candidate(root, "editor.py", "bookmark-remap",
                             "_remap_toc_bookmarks", ["pdf", "bookmarks"], score=100)
        card = self.card(
            root, "Where is the quantum waveform synthesizer for PDF bookmarks implemented?",
            [bookmark],
        )
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["locality_assessment"]["state"], "insufficient_locality")

    def test_explicit_action_missing_from_callable_is_advisory(self):
        root = Path("/workspace").resolve()
        click_handler = candidate(
            root, "Beta 2/annotations.py", "annotation-click",
            "_handle_annotation_click", ["annotation", "render"], route=True,
        )
        card = self.card(
            root, "Select and render annotation preview", [click_handler],
            role="branch_or_test_child", include_verified_routes=True,
        )

        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["advisory_matches"]["count"], 1)
        self.assertEqual(card["advisory_matches"]["reasons"], [{
            "reason": "requested_operation_not_supported", "count": 1,
        }])
        self.assertIn({
            "reason": "requested_operation_not_supported", "count": 1,
        }, card["advisory_matches"]["reasons"])

    def test_existence_negated_action_nominal_does_not_gain_action_priority(self):
        root = Path("/workspace").resolve()
        extractor = candidate(
            root, "auto_toc_camlt.py", "opencv-extractor",
            "_extract_with_opencv_grid", ["extract"], route=True,
        )
        card = self.card(
            root,
            "The graphical table extraction does not exist",
            [extractor],
        )

        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["advisory_matches"]["count"], 1)
        self.assertEqual(card["advisory_matches"]["reasons"], [{
            "reason": "weak_query_term_overlap", "count": 1,
        }])

    def test_shared_menu_routes_do_not_rescue_dominated_annotation_candidates(self):
        root = Path("/workspace").resolve()
        transfer = candidate(
            root, "Qt/main_app.py", "transfer", "_send_selected_annotations_to_notes",
            ["notes", "annotation", "selected"], score=8,
        )
        assign = candidate(
            root, "Qt/main_app.py", "assign", "_assign_tag_to_selected_pdf_annotations",
            ["annotation", "selected"], score=7,
        )
        copy_links = candidate(
            root, "Qt/main_app.py", "copy-links", "_copy_selected_annotations_as_hyperlinks",
            ["annotation", "selected"], score=7,
        )
        for item in (transfer, assign, copy_links):
            item["probable_class"] = "MainAppUI"
        card = self.card(
            root,
            "Notes annotation transfer selected annotations sent to notes module",
            [transfer, assign, copy_links],
        )

        self.assertEqual([item["candidate_id"] for item in card["candidates"]], ["transfer"])
        self.assertEqual(card["advisory_matches"]["count"], 2)
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertEqual(card["advisory_matches"]["reasons"], [{
            "reason": "dominated_query_concept_coverage", "count": 2,
        }])

    def test_negative_gpu_autoscaler_query_has_no_numbered_candidates(self):
        root = Path("/workspace").resolve()
        unrelated = candidate(root, "Qt/gpu_helpers.py", "gpu-helper", "get_gpu_flag", ["gpu"])
        card = self.card(
            root,
            "Add a Kubernetes cluster autoscaler policy for GPU workloads across cloud regions",
            [unrelated],
        )
        self.assertEqual(card["candidates"], [])
        self.assertTrue(card["advisory_matches"])
        self.assertNotRegex(card["human_readable_projection"], r"(?m)^1\.")

    def test_scope_only_live_workspace_match_cannot_become_primary_ocr_locality(self):
        root = Path("/workspace").resolve()
        metadata = candidate(
            root,
            "Qt/pdf_workspace/experimental_shell.py",
            "workspace-live-metadata",
            "_install_workspace_live_metadata",
            ["live", "workspace"],
            score=8,
            route=True,
        )
        card = self.card(
            root,
            "PaddleOCR OCR processing pipeline main OCR and live workspace OCR on Windows",
            [metadata],
        )

        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["locality_assessment"]["state"], "insufficient_locality")
        self.assertEqual(card["grounding"]["state"], "insufficient")
        self.assertEqual(card["advisory_matches"]["count"], 1)
        self.assertIn("No candidate meets all primary criteria; routed provisional candidates follow.",
                      card["human_readable_projection"])

    def test_acronym_technology_must_match_as_a_complete_query_concept(self):
        root = Path("/workspace").resolve()
        generic_ocr = candidate(
            root,
            "ocr_workspace_controller.py",
            "ocr-processing-stack",
            "processing_stack",
            ["ocr", "processing", "workspace"],
            score=8,
            route=True,
        )
        card = self.card(
            root,
            "PaddleOCR OCR processing pipeline main OCR and live workspace OCR on Windows",
            [generic_ocr],
        )

        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["locality_assessment"]["state"], "insufficient_locality")
        self.assertEqual(card["advisory_matches"]["count"], 1)
        self.assertEqual(card["implementation_candidate_state"], "insufficient_grounding")

    def test_rich_v3_prose_does_not_repeat_structured_identity_and_route(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "Qt/main_app.py", "transfer", "send_annotations",
                         ["notes", "annotation"], score=8)
        ordinary = {
            "canonical_query": {"issue": "Notes annotation transfer selected annotations"},
            "workspace_root": str(root),
            "workspace_evidence_scope": {"source_workspace": str(root), "source_role": "parent_workspace"},
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            "runtime_targets": [item],
        }
        history = {"history_evidence": {
            "source_state": "ingested", "candidate_linkage": "not_established",
            "outcome_counts": {"correction_or_direction": 2, "regression_report": 2},
            "episodes": [{"episode_id": "episode-a", "reported_outcome": "regression_report"}],
            "detail_ref": {"source": "pecs_projection"},
        }}
        with patch.object(PECSServiceFacade, "compact_locality_card_v2", return_value=history):
            card = PECSServiceFacade.compact_locality_card_v3(ordinary, "rich-projection")
            wire_result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="rich-projection", workspace_root=str(root)
            )
        wire_text = locality_card_v3_text(wire_result)
        self.assertLessEqual(
            len(wire_text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES,
            f"rich v3 MCP text is {len(wire_text.encode('utf-8'))} bytes",
        )
        self.assertNotIn(str(root / "Qt/main_app.py"), wire_text)
        self.assertNotIn(f"{root / 'Qt/main_app.py'}:7", wire_text)
        self.assertIn("accepted=not_established", wire_text)
        self.assertIn("cause unverified", wire_text)
        self.assertIn("space-omitted=0", wire_text)
        self.assertIn("advisory=1", wire_text)
        self.assertEqual(wire_result["history_evidence"]["detail_ref"]["selector"],
                         "episode_id")
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["advisory_matches"]["count"], 1)
        self.assertEqual(card["history_evidence"]["detail_ref"]["selector"], "episode_id")
        self.assertNotIn("```mermaid", card["human_readable_projection"])
        self.assertNotIn("@ call 7", card["human_readable_projection"])
        self.assertNotIn(str(root / "Qt/main_app.py"), card["human_readable_projection"])

    def test_exact_copy_route_keeps_root_relative_path_binding_and_callsite(self):
        parent = Path("/workspace").resolve()
        child = parent / "Beta 2"
        wired = candidate(child, "src/viewer.py", "child-viewer", "open_viewer",
                          ["pdf", "viewer"], route=True)
        wired["probable_method"] = "open_viewer"
        unwired_backup = candidate(child, "backups/viewer.py", "backup-viewer",
                                   "open_viewer", ["pdf", "viewer"], route=False)
        weak = candidate(child, "src/gpu.py", "gpu-helper", "gpu_helper",
                         ["pdf"], route=False)
        card = self.card(child, "Open PDF viewer", [unwired_backup, wired, weak],
                         role="branch_or_test_child")
        by_id = {row["candidate_id"]: row for row in card["candidates"]}
        self.assertEqual(by_id["child-viewer"]["tier"], "primary")
        self.assertEqual(by_id["child-viewer"]["source"]["absolute_path"],
                         str(child / "src/viewer.py"))
        self.assertEqual(by_id["child-viewer"]["source_binding"]["state"], "effective")
        self.assertNotIn("backup-viewer", by_id)
        self.assertIn({"reason": "non_primary_path_role", "count": 1},
                      card["advisory_matches"]["reasons"])
        self.assertEqual(by_id["child-viewer"]["role"], "branch_or_test_child")
        self.assertEqual(by_id["child-viewer"]["path_role"],
                         ["branch_or_test_child"])
        self.assertEqual(card["advisory_matches"]["count"], 2)
        self.assertIn({"reason": "weak_query_term_overlap", "count": 1},
                      card["advisory_matches"]["reasons"])
        self.assertIn(str(child / "src/viewer.py"), card["human_readable_projection"])
        self.assertIn("@ call 7", card["human_readable_projection"])
        self.assertNotIn("No candidate meets all primary criteria; routed provisional candidates follow.",
                         card["human_readable_projection"])
        self.assertEqual(card["implementation_candidate_state"], "wired_candidates_available")
        self.assertEqual(card["advisory_matches"]["count"], 2)
        self.assertEqual(card["candidate_page_handle"]["projection_id"],
                         "v3-test-projection")
        ordinary = {
            "canonical_query": {"issue": "Open PDF viewer"},
            "workspace_root": str(child),
            "workspace_evidence_scope": {
                "source_workspace": str(child), "source_role": "branch_or_test_child",
            },
            "locality_assessment": {
                "state": "candidate", "acceptance_state": "not_established",
                "authority": "advisory", "threshold": 0.7,
            },
            "source_candidates": [unwired_backup, wired, weak],
        }
        wire_result = compact_locality_card_v3_for_mcp(
            ordinary, projection_id="v3-test-projection", workspace_root=str(child)
        )
        wire_text = locality_card_v3_text(wire_result)
        wire_bytes = len(wire_text.encode("utf-8"))
        self.assertLessEqual(
            wire_bytes, MAX_LOCALITY_CARD_V3_BYTES,
            f"v3 MCP text is {wire_bytes} bytes",
        )
        self.assertIn("detail unavailable", wire_text)
        self.assertIn(str(child / "src/viewer.py"), wire_text)
        self.assertIn(f"{child / 'src/viewer.py'}:7", wire_text)
        self.assertIn("score 4.0", wire_text)
        self.assertIn(
            "Scores are comparative", wire_text
        )
        self.assertIn("runtime=unknown", wire_text)
        self.assertIn("history=unbound", wire_text)
        self.assertIn("space-omitted=0", wire_text)
        self.assertIn("advisory=2", wire_text)

    def test_single_concept_unwired_match_is_advisory_and_size_bounded(self):
        root = Path("/workspace").resolve()
        one = candidate(root, "src/refresh.py", "refresh", "refresh_view",
                        ["refresh"], route=False)
        card = self.card(root, "refresh", [one])
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["implementation_candidate_state"], "insufficient_grounding")
        self.assertEqual(card["advisory_matches"]["reasons"], [{"reason": "wiring_not_established", "count": 1}])
        self.assertIsNone(card["candidate_coverage"]["next_offset"])
        self.assertIn("not locality recommendations", card["human_readable_projection"])
        encoded = json.dumps(card, ensure_ascii=True, allow_nan=False).encode("utf-8")
        self.assertLessEqual(len(encoded), 3500, f"v3 envelope is {len(encoded)} bytes")

    def test_same_symbol_copies_without_entrypoint_stay_provisional_and_keep_routes(self):
        root = Path("/workspace").resolve()
        first = candidate(root, "src/pdf_viewer.py", "viewer-src", "render_page",
                          ["pdf", "viewer", "render"], route=True)
        second = candidate(root, "new files/pdf_viewer.py", "viewer-copy", "render_page",
                           ["pdf", "viewer", "render"], route=True)
        first["probable_class"] = second["probable_class"] = "PDFViewer"
        card = self.card(root, "Render PDF viewer page", [first, second])
        by_id = {row["candidate_id"]: row for row in card["candidates"]}
        self.assertEqual(set(by_id), {"viewer-src", "viewer-copy"})
        self.assertEqual({row["tier"] for row in by_id.values()}, {"provisional"})
        self.assertEqual(by_id["viewer-src"]["production_reachability"], "ambiguous_same_symbol_copies")
        self.assertEqual(by_id["viewer-copy"]["production_reachability"], "ambiguous_same_symbol_copies")
        self.assertEqual(by_id["viewer-src"]["source"]["absolute_path"], str(root / "src/pdf_viewer.py"))
        self.assertEqual(by_id["viewer-copy"]["source"]["absolute_path"], str(root / "new files/pdf_viewer.py"))
        self.assertIn("static_route:1", by_id["viewer-copy"]["wiring"])

    def test_compact_v3_preserves_both_current_selector_routes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            selector = root / "dialog.py"
            selector.write_text(
                "import standard, v5\n"
                "def select(use_v5):\n"
                "    if use_v5:\n"
                "        return v5.extract()\n"
                "    return standard.extract()\n",
                encoding="utf-8",
            )
            selector_hash = hashlib.sha256(selector.read_bytes()).hexdigest()
            rows = []
            expected = {}
            for branch, callsite in (("standard", 5), ("v5", 4)):
                relative = f"{branch}.py"
                source = root / relative
                source.write_text(
                    "def extract():\n"
                    "    return _detect_table_bounds()\n"
                    "def _detect_table_bounds():\n"
                    f"    return {branch!r}\n",
                    encoding="utf-8",
                )
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                span = {"start": 3, "end": 4}
                expected[branch] = (source, digest, span, callsite)
                row = candidate(root, relative, branch, "_detect_table_bounds",
                                ["detect", "table", "bounds"])
                row.update(probable_class="", node_type="function", line_range=span)
                row["source_pointer"].update(line_range=span, source_sha256=digest)
                evidence = row["candidate_bound_evidence"]
                evidence["source_provenance"]["source_objects"][branch].update(
                    source_range=span, current_source_sha256=digest, indexed_source_sha256=digest,
                )
                route = evidence["candidate_wiring"]["incoming_edge_fallback"]["paths"][0]
                caller, endpoint = route["nodes"]
                caller.update(
                    source_range={"start": 1, "end": 2}, qualified_name=f"{branch}.extract",
                    current_source_sha256=digest, graph_source_sha256=digest,
                )
                endpoint.update(
                    source_range=span, current_source_sha256=digest, graph_source_sha256=digest,
                )
                selector_node = dict(
                    caller, node_id="dialog-selector", qualified_name="select",
                    source_relative_path=selector.name, source_range={"start": 2, "end": 5},
                    current_source_sha256=selector_hash, graph_source_sha256=selector_hash,
                )
                edge = route["edges"][0]
                selector_edge = dict(
                    edge, edge_id=f"selector-{branch}", source_node_id="dialog-selector",
                    target_node_id=caller["node_id"], callsite_line=callsite,
                    metadata={"callsite_file": selector.name, "callsite_line": callsite},
                )
                edge.update(callsite_line=2, metadata={"callsite_file": relative, "callsite_line": 2})
                route["nodes"].insert(0, selector_node)
                route["node_ids"].insert(0, "dialog-selector")
                route["edges"].insert(0, selector_edge)
                route["path_source_node_id"] = "dialog-selector"
                rows.append(row)

            ordinary = {
                "canonical_query": {"issue": "Compare _detect_table_bounds"},
                "workspace_root": str(root),
                "workspace_evidence_scope": {"source_workspace": str(root)},
                "source_candidates": rows,
            }
            card = PECSServiceFacade.compact_locality_card_v3(
                ordinary, "selector-fixture", str(root), include_verified_routes=True,
            )
            self.assertEqual({row["candidate_id"] for row in card["candidates"]}, set(expected))
            for row in card["candidates"]:
                branch = row["candidate_id"]
                source, digest, span, callsite = expected[branch]
                self.assertEqual(row["source"]["absolute_path"], str(source))
                self.assertEqual(row["source"]["sha256"], digest)
                self.assertEqual(row["source"]["range"], span)
                self.assertEqual(row["evidence"]["physical"], "verified_current")
                self.assertEqual(row["evidence"]["runtime"], "unknown")
                self.assertEqual(row["production_reachability"], "ambiguous_same_symbol_copies")
                route, = card["candidate_routes"][branch]
                self.assertEqual(
                    [edge["callsite"] for edge in route["edges"]],
                    [f"{selector}:{callsite}", f"{source}:2"],
                )
                self.assertEqual(route["nodes"][-1]["node_id"], branch)

            compact = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="selector-fixture", workspace_root=str(root),
            )
            text = locality_card_v3_text(compact)
            self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
            self.assertIn("runtime=unknown", text)
            self.assertIn("ambiguous same-symbol copies", text)
            for source, _, _, callsite in expected.values():
                self.assertIn(f"{source}:3-4", text)
                self.assertIn(f"{selector}:{callsite}", text)
                self.assertIn(f"{source}:2", text)

    def test_branch_neutrality_instruction_keeps_both_selector_callees(self):
        from copy import deepcopy

        root = Path("/workspace/Auto-TOC comparison fixture with long paths/auto OCR app/Beta 2")
        caller_file = "Qt/auto_toc_dialog_rewrite.py"
        rows = []
        for relative, branch, method, callsite in (
            ("auto_toc_camlt.py", "standard", "extract_toc_from_pdf", 8008),
            (caller_file, "v5", "_extract_with_v5_wireframe", 7968),
        ):
            row = candidate(root, relative, branch, method, [branch, "wireframe", "extract"])
            route = row["candidate_bound_evidence"]["candidate_wiring"]["incoming_edge_fallback"]["paths"][0]
            caller = route["nodes"][0]
            caller.update(
                source_relative_path=caller_file, qualified_name="AutoTOCDialog._run_extraction_standard",
                source_range={"start": 7727, "end": 8081},
            )
            caller["node_id"] = route["node_ids"][0] = route["path_source_node_id"] = "dialog-selector"
            route["edges"][0]["source_node_id"] = "dialog-selector"
            digest = hashlib.sha256(b"selector").hexdigest()
            caller.update(current_source_sha256=digest, graph_source_sha256=digest)
            route["edges"][0].update(
                callsite_line=callsite,
                metadata={"callsite_file": caller_file, "callsite_line": callsite},
            )
            fallback = row["candidate_bound_evidence"]["candidate_wiring"]["incoming_edge_fallback"]
            for index in range(6):
                outer = deepcopy(route)
                caller_id = f"{branch}-outer-{index}"
                outer["nodes"][0].update(node_id=caller_id, qualified_name=f"outer_{index}")
                outer["node_ids"][0] = outer["path_source_node_id"] = caller_id
                outer["nodes"][0]["source_range"] = {"start": 7200, "end": 7300}
                outer["edges"][0].update(
                    source_node_id=caller_id, callsite_line=7276,
                    metadata={"callsite_file": caller_file, "callsite_line": 7276},
                )
                fallback["paths"].insert(0, outer)
            rows.append(row)

        query = (
            "Trace AutoTOCDialog._run_extraction_standard for OpenCV-metadata-present and metadata-missing "
            "branches, the V5 wireframe call, and standard extract_toc_from_pdf. "
            "Do not choose which branch is correct."
        )
        from pecs_query.query_parser import QueryParser, query_term_roles

        self.assertNotIn("correct", query_term_roles(QueryParser.parse(query).terms, raw_query=query)["actions"])
        positive = "Correct page labels. " + query
        self.assertIn("correct", query_term_roles(QueryParser.parse(positive).terms, raw_query=positive)["actions"])
        card = self.card(root, query, rows, include_verified_routes=True)
        self.assertEqual({row["candidate_id"] for row in card["candidates"]}, {"standard", "v5"})
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=dict(card, projection_id="")):
            text = locality_card_v3_text(compact_locality_card_v3_for_mcp(
                {"canonical_query": {"issue": query}}, workspace_root=str(root),
            ))
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertIn("compact overflow view", text)
        self.assertIn(f"{root / caller_file}:7968", text)
        self.assertIn(f"{root / caller_file}:8008", text)
        self.assertIn("runtime=unknown", text)
        self.assertIn("no retained handle for paging", text)
        self.assertIn(f"Static callsite routes omitted={14 - text.count('-->|')}", text)

        neutral_query = "Where are the standard and V5 wireframe extraction calls?"
        neutral_card = self.card(root, neutral_query, rows, include_verified_routes=True)
        self.assertEqual(set(neutral_card["candidate_routes"]), {"standard", "v5"})
        for routes in neutral_card["candidate_routes"].values():
            self.assertGreaterEqual(len(routes), 2)

    def test_explicit_sibling_trace_keeps_distinct_destinations_in_compact_card(self):
        root = Path("/workspace")
        rows = [
            candidate(
                root, f"branch_{index}.py", f"v5-{index}", "_extract_with_v5_wireframe",
                ["v5", "wireframe", "extract"], score=7,
            )
            for index in range(3)
        ]
        rows.append(candidate(
            root, "standard.py", "standard", "extract_toc_from_pdf",
            ["standard", "extract", "toc", "pdf"], score=3,
        ))
        query = "Trace ViewController.open_viewer to the V5 wireframe and standard extract_toc_from_pdf."
        card = self.card(root, query, rows, include_verified_routes=True)
        shown = [row["candidate_id"] for row in card["candidates"]]
        self.assertIn("standard", shown)
        self.assertEqual(len(shown), 3)
        self.assertIn("standard", card["candidate_routes"])
        self.assertEqual([row["score"] for row in card["candidates"]], [7.0, 7.0, 3.0])

    def test_exact_registered_entrypoint_disambiguates_one_physical_copy(self):
        root = Path("/workspace").resolve()
        active = candidate(root, "app/pdf_viewer.py", "viewer-active", "render_page",
                           ["pdf", "viewer", "render"], route=True, entrypoint=True)
        copy = candidate(root, "new files/pdf_viewer.py", "viewer-copy", "render_page",
                         ["pdf", "viewer", "render"], route=True)
        active["probable_class"] = copy["probable_class"] = "PDFViewer"
        card = self.card(root, "Render PDF viewer page", [active, copy])
        by_id = {row["candidate_id"]: row for row in card["candidates"]}
        self.assertEqual(by_id["viewer-active"]["tier"], "primary")
        self.assertEqual(by_id["viewer-active"]["production_reachability"], "registered_entrypoint_static_route")
        self.assertEqual(by_id["viewer-copy"]["tier"], "provisional")
        self.assertEqual(by_id["viewer-copy"]["production_reachability"], "another_copy_has_registered_entrypoint_anchor")
        self.assertEqual(by_id["viewer-copy"]["source"]["sha256"], copy["source_pointer"]["source_sha256"])

    def test_unique_routed_candidate_remains_primary_without_history_claim(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "app/pdf_viewer.py", "viewer", "render_page",
                         ["open", "pdf", "viewer", "render"], route=True)
        card = self.card(root, "Open PDF viewer render", [item])
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertEqual(card["candidates"][0]["production_reachability"], "not_established")
        self.assertEqual(card["history_evidence"]["source_state"], "unknown")

    def test_backup_and_example_paths_are_advisory_not_provisional(self):
        root = Path("/workspace/Beta 2").resolve()
        backup = candidate(
            root, "backups/pdf_viewer.py", "backup-viewer", "open_pdf_viewer",
            ["pdf", "viewer"], route=False,
        )
        example = candidate(
            root, "viewer_integration_example.py", "example-viewer", "open_pdf_viewer",
            ["pdf", "viewer"], route=False,
        )
        card = self.card(root, "Open PDF viewer", [backup, example], role="unspecified")
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["advisory_matches"]["count"], 2)
        self.assertEqual(card["implementation_candidate_state"], "insufficient_grounding")

    def test_parent_primary_keeps_distinct_child_copy_and_drops_duplicate_row(self):
        root = Path("/workspace").resolve()
        primary = candidate(
            root, "Qt/main_app.py", "notes-primary", "send_selected_annotations_to_notes",
            ["notes", "annotation", "selected", "transfer"], score=8, entrypoint=True,
        )
        primary["probable_class"] = "MainAppUI"
        copies = []
        for number in range(2):
            copy = candidate(
                root, "Beta 2/Qt/main_app.py", f"notes-child-{number}",
                "send_selected_annotations_to_notes",
                ["notes", "annotation", "selected", "transfer"], score=7-number,
                route=False, role="branch_or_test_child_path", binding_state="not_reported",
            )
            copy["probable_class"] = "MainAppUI"
            copies.append(copy)
        advisories = [
            candidate(root, f"Qt/weak_{i}.py", f"weak-{i}", f"weak_match_{i}",
                      ["annotation"], score=2, route=False)
            for i in range(3)
        ]
        ordinary = {
            "canonical_query": {"issue": "Notes annotation transfer selected annotations sent to notes module"},
            "workspace_root": str(root),
            "workspace_evidence_scope": {
                "source_workspace": str(root), "source_role": "parent_workspace",
            },
            "locality_assessment": {
                "state": "candidate", "acceptance_state": "not_established",
                "authority": "advisory_evidence", "best_relevance_score": 0.19,
                "threshold": 0.7, "structural_relevance_state": "below_threshold",
            },
            "runtime_targets": [primary],
            "source_candidates": copies + advisories,
        }
        history = {"history_evidence": {
            "source_state": "ingested", "candidate_linkage": "not_established",
            "outcome_counts": {"correction_or_direction": 2, "regression_report": 2},
        }}
        with patch.object(PECSServiceFacade, "compact_locality_card_v2", return_value=history):
            card = PECSServiceFacade.compact_locality_card_v3(
                ordinary, "notes-rich-projection", str(root)
            )

        by_id = {item["candidate_id"]: item for item in card["candidates"]}
        self.assertEqual(set(by_id), {"notes-primary"})
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertEqual(by_id["notes-primary"]["production_reachability"], "registered_entrypoint_static_route")
        self.assertEqual(card["candidate_coverage"]["omitted_redundant_copy_count"], 0)
        self.assertEqual(card["advisory_matches"]["count"], 4)
        self.assertIn({"reason": "wiring_not_established", "count": 1},
                      card["advisory_matches"]["reasons"])
        self.assertNotIn("child/backup copy match(es)", card["human_readable_projection"])
        self.assertIn("4 weaker match(es)", card["human_readable_projection"])
        self.assertIn("candidate_offset/candidate_limit", card["candidate_page_handle"]["selector"])
        self.assertEqual(card["status"], "unknown")
        encoded = json.dumps(card, ensure_ascii=True, allow_nan=False).encode("utf-8")
        self.assertLessEqual(len(encoded), 6000, f"Notes-shaped v3 envelope is {len(encoded)} bytes")
        from integrations.consumer_output import MAX_CONSUMER_RESPONSE_BYTES, compact_consult_result
        summary = compact_consult_result(
            ordinary, projection_id="notes-rich-projection", workspace_root=str(root)
        )
        summary_bytes = json.dumps(summary, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(summary_bytes), MAX_CONSUMER_RESPONSE_BYTES)
        summary_by_id = {item["candidate_id"]: item for item in summary["candidates"]}
        self.assertEqual(set(summary_by_id), {"notes-primary"})
        self.assertEqual(summary_by_id["notes-primary"]["production_reachability"], "registered_entrypoint_static_route")
        self.assertNotIn("notes-child-0", summary_by_id)

    def test_pending_annotation_paste_candidate_outranks_generic_paste_routes(self):
        root = Path("/workspace/Beta 2").resolve()
        generic_clipboard = candidate(
            root, "Qt/notes/services/clipboard_service.py", "clipboard-paste",
            "ClipboardService._paste_mixed_text_selection",
            ["pending", "paste", "notes", "page"], score=8, route=True,
        )
        intended = candidate(
            root, "Qt/notes_module_v2.py", "notes-pending-annotations",
            "NotesModuleWindow._paste_pending_annotations_at",
            ["pending", "pdf", "annotations", "paste", "notes", "page"],
            score=11, route=True,
        )
        intended["probable_class"] = "NotesModuleWindow"
        route_container = intended["candidate_bound_evidence"]["candidate_wiring"][
            "incoming_edge_fallback"
        ]
        second_route = json.loads(json.dumps(route_container["paths"][0]))
        second_route["path_source_node_id"] = "notes-paste-caller-2"
        second_route["node_ids"][0] = "notes-paste-caller-2"
        second_route["nodes"][0]["node_id"] = "notes-paste-caller-2"
        second_route["edges"][0]["source_node_id"] = "notes-paste-caller-2"
        second_route["edges"][0]["edge_id"] = "edge-notes-paste-caller-2"
        second_route["edges"][0]["callsite_line"] = 22
        second_route["edges"][0]["metadata"]["callsite_line"] = 22
        route_container["paths"].append(second_route)
        unrelated_pdf_paste = candidate(
            root, "Qt/pdf_pages_editor_dialog.py", "pdf-page-paste",
            "PDFPagesEditorDialog._paste_pages_at_position",
            ["pdf", "paste", "page"], score=10, route=True,
        )
        ordinary = {
            "canonical_query": {
                "issue": "Where are pending PDF annotations pasted into a Notes page, and which static call path invokes that handler?",
            },
            "workspace_root": str(root),
            "workspace_evidence_scope": {
                "source_workspace": str(root), "source_role": "branch_or_test_child",
            },
            "locality_assessment": {
                "state": "candidate", "acceptance_state": "not_established",
                "authority": "advisory_evidence", "best_relevance_score": 0.2,
                "threshold": 0.7, "structural_relevance_state": "below_threshold",
            },
            "source_candidates": [generic_clipboard, unrelated_pdf_paste, intended],
        }

        card = PECSServiceFacade.compact_locality_card_v3(
            ordinary, "pending-annotation-paste-order", str(root),
            include_verified_routes=True,
        )

        self.assertEqual(
            [item["candidate_id"] for item in card["candidates"]],
            ["notes-pending-annotations"],
        )
        self.assertEqual(card["candidates"][0]["score"], 11)
        self.assertEqual(
            card["candidates"][0]["term_coverage"]["functional_subject_hits"],
            ["annotations", "pending"],
        )
        self.assertGreaterEqual(
            len(card["candidate_routes"]["notes-pending-annotations"]), 1,
        )
        self.assertEqual(card["advisory_matches"]["count"], 2)
        self.assertIn(
            {"reason": "requested_operation_not_supported", "count": 2},
            card["advisory_matches"]["reasons"],
        )
        self.assertTrue(all(
            item["evidence"]["runtime"] == "unknown"
            for item in card["candidates"]
        ))

    def test_same_physical_callable_from_source_and_graph_lanes_is_shown_once(self):
        root = Path("/workspace").resolve()
        source_row = candidate(
            root, "Qt/viewer.py", "PECS_SOURCE_ID:viewer", "open_pdf_viewer",
            ["open", "pdf", "viewer"], score=7, route=False,
        )
        graph_row = candidate(
            root, "Qt/viewer.py", "PECS_ID:Qt.viewer.Viewer.open_pdf_viewer",
            "open_pdf_viewer", ["open", "pdf", "viewer"], score=9, route=True,
        )
        source_row["probable_class"] = graph_row["probable_class"] = "Viewer"
        # Runtime graph rows may omit the workspace on their direct pointer;
        # the projection's pinned workspace still binds the exact physical row.
        graph_row["source_pointer"].pop("workspace_root")
        ordinary = {
            "canonical_query": {"issue": "Open PDF viewer"},
            "workspace_root": str(root),
            "workspace_evidence_scope": {
                "source_workspace": str(root), "source_role": "service_workspace",
            },
            "locality_assessment": {
                "state": "candidate", "acceptance_state": "not_established",
                "authority": "advisory_evidence", "best_relevance_score": 0.4,
                "threshold": 0.7,
            },
            "source_candidates": [source_row],
            "runtime_targets": [graph_row],
        }

        card = PECSServiceFacade.compact_locality_card_v3(
            ordinary, "duplicate-physical-callable", str(root),
        )

        self.assertEqual(len(card["candidates"]), 1)
        self.assertEqual(
            card["candidates"][0]["candidate_id"],
            "PECS_ID:Qt.viewer.Viewer.open_pdf_viewer",
        )

    def test_saved_rich_v3_records_measure_real_notes_and_negative_shapes(self):
        records_root = Path("/private/tmp")
        notes_path = records_root / "pecs_parent_v3_notes_transfer.json"
        negative_path = records_root / "pecs_parent_v3_negative_control.json"
        if not notes_path.is_file() or not negative_path.is_file():
            self.skipTest("saved parent v3 measurement records are unavailable")

        notes = json.loads(notes_path.read_text(encoding="utf-8"))["compact_response"]
        negative = json.loads(negative_path.read_text(encoding="utf-8"))["compact_response"]
        candidates = notes["candidates"]
        advisory = notes["advisory_matches"]
        human = notes["human_card_without_history_details"]

        self.assertEqual(len(candidates), 3)
        self.assertEqual(candidates[0]["tier"], "primary")
        self.assertEqual(candidates[0]["candidate_id"],
                         "PECS_ID:Qt.main_app_UI_rewrite.MainAppUI._send_selected_annotations_to_notes")
        self.assertEqual(candidates[0]["source"]["range"], {"start": 4465, "end": 4576})
        self.assertEqual(candidates[0]["wiring"], "static_route:1;runtime:unknown")
        self.assertIn("call 4226", human)
        self.assertIn("Beta 2/Qt/main_app_UI_rewrite.py", candidates[1]["source"]["absolute_path"])
        self.assertTrue(all(row["evidence"]["runtime"] == "unknown" for row in candidates))
        self.assertEqual(len(json.dumps(candidates, ensure_ascii=True, separators=(",", ":")).encode()), 2588)
        self.assertEqual(len(json.dumps(advisory, ensure_ascii=True, separators=(",", ":")).encode()), 1500)
        self.assertEqual(len(human.encode("utf-8")), 1357)

        # The real record deliberately omits the candidate pool and page data;
        # only its compact-field economics and statuses are replayable here.
        for key in ("source_candidates", "projection", "full_response"):
            self.assertNotIn(key, json.loads(notes_path.read_text(encoding="utf-8")))
        self.assertEqual(negative["implementation_candidate_state"], "insufficient_grounding")
        self.assertEqual(negative["candidates"], [])
        self.assertNotRegex(negative["human_card_without_history_details"], r"(?m)^1\.")

    def test_late_wired_candidate_outranks_lexical_prefix_without_inventing_route(self):
        root = Path("/workspace").resolve()
        decoys = [
            candidate(root, f"src/copy_{i:02}.py", f"copy-{i:02}", "open_viewer",
                      ["pdf", "viewer"], score=3, route=False)
            for i in range(12)
        ]
        wired = candidate(
            root, "src/current_pdf_viewer.py", "late-wired", "open_pdf_viewer",
            ["pdf", "viewer", "render", "pages"], score=9, route=True,
        )
        card = self.card(
            root, "Open PDF viewer and render pages", decoys + [wired],
        )

        self.assertEqual(card["candidates"][0]["candidate_id"], "late-wired")
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertEqual(card["candidates"][0]["source"]["absolute_path"],
                         str(root / "src/current_pdf_viewer.py"))
        self.assertEqual(card["candidates"][0]["source"]["range"], {"start": 10, "end": 18})
        self.assertEqual(card["candidates"][0]["wiring"], "static_route:1;runtime:unknown")
        self.assertIn("@ call 7", card["human_readable_projection"])
        self.assertEqual(card["candidate_coverage"]["total"], 13)

    def test_tied_unwired_parent_source_copies_remain_advisory_and_unforced(self):
        root = Path("/workspace").resolve()
        copies = [
            candidate(root, f"src/{name}.py", name, "open_pdf_viewer",
                      ["pdf", "viewer"], score=5, route=False)
            for name in ("copy_b", "copy_a", "copy_c", "copy_d")
        ]
        card = self.card(root, "Open PDF viewer", copies)

        self.assertEqual(card["implementation_candidate_state"], "insufficient_grounding")
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["advisory_matches"]["reasons"], [{"reason": "wiring_not_established", "count": 4}])

    def test_reserved_current_component_leads_ownership_card_after_strong_pool_rank(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wrapper = candidate(
                root, "qt_large_pdf_viewer_new_20251201.py", "active-wrapper",
                "", ["pdf", "viewer"], score=2, route=True, entrypoint=True,
            )
            wrapper.update({
                "probable_class": "QtLargePDFViewer_new_20251201",
                "node_type": "class",
                "ownership_component_ast_verified": True,
            })
            logic = candidate(
                root, "Qt/pdf_viewer_logic.py", "viewer-logic",
                "", ["pdf", "viewer"], score=6, route=True,
            )
            logic.update({
                "probable_class": "PDFViewerLogic",
                "node_type": "class",
            })
            helper = candidate(
                root, "Qt/auto_toc_dialog_rewrite.py", "toc-helper",
                "_setup_pdf_viewer_scroll_zoom", ["pdf", "viewer"], score=8, route=True,
            )
            ordinary = {
                "canonical_query": {"issue": "Where is the PDF viewer implemented?"},
                "workspace_root": str(root),
                "workspace_evidence_scope": {
                    "source_workspace": str(root), "source_role": "service_workspace",
                },
                "locality_assessment": {
                    "state": "candidate", "acceptance_state": "not_established",
                    "authority": "advisory", "best_relevance_score": 0.6,
                },
                "source_candidates": [logic, helper, wrapper],
                "source_candidate_manifest_summary": {
                    "materialization_limit": 12,
                    "component_definition_slot_reserved": "active-wrapper",
                },
            }
            card = PECSServiceFacade.compact_locality_card_v3(
                ordinary, "ownership-component-order", str(root),
            )
        self.assertEqual(card["candidates"][0]["candidate_id"], "active-wrapper")
        self.assertEqual(len(card["candidates"]), 3)

    def test_ownership_only_edge_is_not_a_primary_wiring_route(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/viewer.py", "viewer", "open_viewer",
                         ["pdf", "viewer"], route=True)
        edge = item["candidate_bound_evidence"]["candidate_wiring"]
        edge = edge["incoming_edge_fallback"]["paths"][0]["edges"][0]
        edge["edge_type"] = "ownership"
        card = self.card(root, "Open PDF viewer", [item])
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["advisory_matches"]["reasons"], [{"reason": "wiring_not_established", "count": 1}])
        self.assertNotIn("```mermaid", card["human_readable_projection"])
        self.assertIn("No candidate meets all primary criteria; routed provisional candidates follow.",
                      card["human_readable_projection"])

    def test_producer_to_candidate_direction_keeps_verified_route(self):
        root = Path("/workspace").resolve()
        item = candidate(
            root, "src/viewer.py", "producer-direction", "open_viewer",
            ["pdf", "viewer"], route=True,
        )
        path = item["candidate_bound_evidence"]["candidate_wiring"]
        path = path["incoming_edge_fallback"]["paths"][0]
        path["route_direction"] = "producer_to_candidate"

        card = self.card(root, "Open PDF viewer", [item])

        self.assertEqual(len(card["candidates"]), 1)
        self.assertEqual(card["candidates"][0]["wiring"], "static_route:1;runtime:unknown")
        self.assertIn("```mermaid", card["human_readable_projection"])
        self.assertIn("route=1", card["human_readable_projection"])

    def test_provisional_candidate_still_shows_its_verified_static_route(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/viewer.py", "provisional-viewer", "open_viewer",
                         ["pdf", "viewer"], route=True, binding_state="shadowed")
        card = self.card(root, "Open PDF viewer", [item])
        self.assertEqual(card["candidates"][0]["tier"], "provisional")
        self.assertEqual(card["candidates"][0]["wiring"], "static_route:1;runtime:unknown")
        line = next(
            row for row in card["human_readable_projection"].splitlines()
            if row.startswith("1 provisional")
        )
        self.assertIn("route=1", line)
        self.assertNotIn("unverified", line)

    def test_ast_edge_uses_verified_source_node_when_callsite_file_is_omitted(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/extract.py", "extractor",
                         "_extract_with_opencv_grid", ["extract", "opencv", "grid"], route=True)
        edge = item["candidate_bound_evidence"]["candidate_wiring"]["incoming_edge_fallback"]["paths"][0]["edges"][0]
        edge["metadata"].pop("callsite_file")
        card = self.card(root, "OpenCV grid extraction", [item])
        self.assertEqual(card["candidates"][0]["candidate_id"], "extractor")
        self.assertEqual(card["candidates"][0]["tier"], "primary")
        self.assertIn("@ call 7 src/extract.py:7", card["human_readable_projection"])

        wrong = candidate(root, "src/extract.py", "wrong-callsite",
                          "_extract_with_opencv_grid", ["extract", "opencv", "grid"], route=True)
        wrong_edge = wrong["candidate_bound_evidence"]["candidate_wiring"]["incoming_edge_fallback"]["paths"][0]["edges"][0]
        wrong_edge["metadata"]["callsite_file"] = "src/other.py"
        rejected = self.card(root, "OpenCV grid extraction", [wrong])
        self.assertEqual(rejected["candidates"], [])
        self.assertEqual(rejected["advisory_matches"]["reasons"], [
            {"reason": "wiring_not_established", "count": 1},
        ])

    def test_history_without_outcome_counts_remains_serializable(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/refresh.py", "refresh", "refresh_view",
                         ["refresh"], route=False)
        ordinary = {
            "canonical_query": {"issue": "refresh"},
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            "runtime_targets": [item],
        }
        fallback_history = {"history_evidence": {
            "source_state": "ingested", "candidate_linkage": "not_established",
            "episodes": [{"episode_id": "episode-without-counts", "reported_outcome": "regression_report"}],
        }}
        with patch.object(PECSServiceFacade, "compact_locality_card_v2", return_value=fallback_history):
            card = PECSServiceFacade.compact_locality_card_v3(ordinary, "projection")
        self.assertEqual(card["history_evidence"]["episodes"][0]["episode_id"],
                         "episode-without-counts")
        self.assertIn("History: ingested; linkage=not_established; user reports unverified; causality unknown", card["human_readable_projection"])

    def test_compact_evidence_preserves_copy_identity_binding_and_incoming_route(self):
        evidence = {
            "source_provenance": {"source_objects": {"candidate": {
                "workspace_root": "/workspace/Beta 2",
                "source_relative_path": "src/viewer.py",
                "source_binding": {"state": "effective", "group_id": "g1"},
            }}},
            "candidate_wiring": {"incoming_edge_fallback": {
                "state": "available",
                "candidate_node_id": "candidate",
                "paths": [{"edges": [{"edge_id": "e1", "callsite_line": 7}]}],
            }},
        }
        compact = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(
            evidence, "candidate"
        )
        self.assertEqual(
            compact["source_provenance"]["source_objects"]["candidate"]["workspace_root"],
            "/workspace/Beta 2",
        )
        self.assertEqual(
            compact["source_provenance"]["source_objects"]["candidate"]["source_binding"]["state"],
            "effective",
        )
        self.assertEqual(
            compact["candidate_wiring"]["incoming_edge_fallback"]["paths"][0]
            ["edges"][0]["callsite_line"],
            7,
        )

    def test_compact_evidence_preserves_runtime_log_health_provenance_only(self):
        evidence = {
            "runtime_activation_context": {
                "state": "partial",
                "record_count": 0,
                "invalid_record_count": 6,
                "application_runtime_confirmation": "not_established",
                "source_pointer": {
                    "artifact": ".pecs/runtime_activation.jsonl",
                    "artifact_sha256": "a" * 64,
                    "records": [{"secret_or_raw_payload": "must be dropped"}],
                },
                "records": [{"raw": "must be dropped"}],
            },
        }
        compact = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(
            evidence, "candidate"
        )
        activation = compact["runtime_activation_context"]
        self.assertEqual(activation["invalid_record_count"], 6)
        self.assertEqual(activation["record_count"], 0)
        self.assertEqual(
            activation["application_runtime_confirmation"], "not_established"
        )
        self.assertEqual(
            activation["source_pointer"],
            {
                "artifact": ".pecs/runtime_activation.jsonl",
                "artifact_sha256": "a" * 64,
            },
        )
        self.assertNotIn("records", activation)

    def test_mcp_dispatch_routes_v3_text_and_keeps_legacy_json_views(self):
        with tempfile.TemporaryDirectory() as root:
            facade = PECSServiceFacade(root)
            facade.consult = lambda **_kwargs: {
                "projection_id": "dispatch-v3",
                "canonical_query": {"issue": "viewer"},
                "status": "partial",
            }
            v3 = _dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pecs_consult", "arguments": {
                "query": "viewer", "response_view": "locality_card.v3",
            }}}, facade)
            v3_body = v3["result"]["content"][0]["text"]
            self.assertTrue(v3_body.startswith("PECS LOCALITY v3"))
            ordinary = _dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "pecs_consult", "arguments": {
                "query": "viewer",
            }}}, facade)
            ordinary_body = json.loads(ordinary["result"]["content"][0]["text"])
            self.assertEqual(ordinary_body["response_view"], "consumer_summary.v1")
            legacy_v2 = _dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pecs_consult", "arguments": {
                "query": "viewer", "response_view": "consumer_summary.v2",
            }}}, facade)
            legacy_v2_body = json.loads(legacy_v2["result"]["content"][0]["text"])
            self.assertEqual(legacy_v2_body["response_view"], "consumer_summary.v2")



    def test_same_relative_parent_and_child_copies_do_not_share_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            child = parent / "Beta 2"
            child.mkdir()
            parent_row = candidate(parent, "src/viewer.py", "parent-viewer", "open_viewer", ["pdf", "viewer"])
            child_row = candidate(child, "src/viewer.py", "child-viewer", "open_viewer", ["pdf", "viewer"])
            card = self.card(child, "Open PDF viewer", [parent_row, child_row], role="branch_or_test_child")
        rows = {row["candidate_id"]: row for row in card["candidates"]}
        self.assertEqual(rows["child-viewer"]["tier"], "primary")
        self.assertNotIn("parent-viewer", rows)
        self.assertIn({"reason": "wiring_not_established", "count": 1},
                      card["advisory_matches"]["reasons"])
        self.assertIn(f"branch_or_test_child={child}", card["human_readable_projection"])
        self.assertNotIn(f"parent_workspace={parent}", card["human_readable_projection"])
        self.assertNotIn(str(parent / "src/viewer.py") + ":10-18", "\n".join(
            line for line in card["human_readable_projection"].splitlines()
            if line.startswith("  n")
        ))

    def test_missing_stale_and_malformed_graph_routes_do_not_qualify(self):
        root = Path("/workspace/Beta 2").resolve()
        fixtures = []
        for name in ("missing-hash", "stale-hash", "reversed-edge", "reversed-route"):
            item = candidate(root, f"src/{name}.py", name, name, ["pdf", "viewer"])
            route = item["candidate_bound_evidence"]["candidate_wiring"]["incoming_edge_fallback"]["paths"][0]
            if name == "missing-hash":
                route["nodes"][0].pop("graph_source_sha256")
            elif name == "stale-hash":
                route["nodes"][0]["graph_source_sha256"] = "0" * 64
            elif name == "reversed-edge":
                route["edges"][0]["source_node_id"], route["edges"][0]["target_node_id"] = (
                    route["edges"][0]["target_node_id"], route["edges"][0]["source_node_id"]
                )
            else:
                route["node_ids"] = list(reversed(route["node_ids"]))
            fixtures.append(item)
        card = self.card(root, "Open PDF viewer", fixtures, role="branch_or_test_child")
        self.assertEqual(card["candidates"], [])
        self.assertEqual(card["implementation_candidate_state"], "insufficient_grounding")
        self.assertEqual(card["advisory_matches"]["reasons"], [
            {"reason": "wiring_not_established", "count": len(fixtures)},
        ])

    def test_shadowed_and_uncertain_bindings_are_not_promoted(self):
        root = Path("/workspace/Beta 2").resolve()
        shadowed = candidate(root, "src/shadowed.py", "shadowed", "open_viewer", ["pdf", "viewer"], binding_state="shadowed")
        uncertain = candidate(root, "src/uncertain.py", "uncertain", "open_viewer", ["pdf", "viewer"], binding_state="uncertain")
        card = self.card(root, "Open PDF viewer", [shadowed, uncertain], role="branch_or_test_child")
        self.assertEqual({row["candidate_id"]: row["tier"] for row in card["candidates"]}, {
            "shadowed": "provisional", "uncertain": "provisional",
        })

    def test_empty_history_is_explicitly_unknown_and_unlinked(self):
        root = Path("/workspace").resolve()
        item = candidate(root, "src/viewer.py", "viewer", "open_viewer", ["viewer"], route=False)
        card = self.card(root, "Open viewer", [item])
        self.assertIn("History: unknown; linkage=not_established", card["human_readable_projection"])
        self.assertIn("user reports unverified; causality unknown", card["human_readable_projection"])


if __name__ == "__main__":
    unittest.main()
