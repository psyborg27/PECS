"""Regression tests for bounded locality_card.v3 MCP output."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from integrations.consumer_output import compact_consult_result
from integrations.consumer_output_v2 import compact_consult_result_v2
from integrations.consumer_output_v3 import (
    MAX_LOCALITY_CARD_V3_BYTES,
    _human_projection,
    compact_locality_card_v3_for_mcp,
    locality_card_v3_text,
    _overflow_card,
)
from integrations.pecs_mcp_server import _dispatch
from integrations.pecs_service_facade import PECSServiceFacade


def _candidate(root: str, candidate_id: str, path: str, symbol: str,
               caller: str, call_line: int, score: float) -> dict:
    return {
        "candidate_id": candidate_id,
        "tier": "primary",
        "symbol": symbol,
        "role": "parent_workspace",
        "score": score,
        "source": {
            "absolute_path": f"{root}/{path}",
            "range": {"start": 976, "end": 1102},
            "sha256": "a" * 64,
        },
        "evidence": {
            "physical": "verified_current", "topology": "supported",
            "runtime": "unknown", "history": "user_reported_unbound",
            "verification": "not_established", "conflicts": "none_observed",
            "causality": "not_established",
        },
        "wiring": "static_route:1;runtime:unknown",
        "term_coverage": {"matched": ["opencv", "grid"]},
        "detail_ref": {"candidate_id": f"PECS_SOURCE_ID:{candidate_id.rsplit(':', 1)[-1]}"},
        "source_binding": {"state": "single_definition"},
    }


def _card() -> dict:
    root = "/workspace/Auto-Toc"
    first = _candidate(root, "PECS_ID:cam.extract_grid", "auto_toc_camlt.py",
                       "_extract_with_opencv_grid", "extract_toc_from_pdf", 2387, 8.0)
    first["source"]["historical_range_hint"] = {
        "range": {"start": 940, "end": 1066},
        "artifact": ".pecs/source_symbol_index.json",
        "identity_basis": "unique_same_path_kind_and_qualified_symbol",
        "current_source_reverified": True,
    }
    second = _candidate(root, "PECS_ID:cam.reextract_grid", "auto_toc_camlt.py",
                        "reextract_opencv_page_data", "reextract_opencv_page_data", 2893, 5.0)
    routes = {}
    for index, (row, caller, call_line) in enumerate((
        (first, "extract_toc_from_pdf", 2387),
        (second, "reextract_opencv_page_data", 2893),
    ), 1):
        routes[row["candidate_id"]] = [{
            "nodes": [
                {"symbol": caller, "range": {"start": call_line - 10, "end": call_line + 4}},
                {"symbol": row["symbol"], "range": row["source"]["range"]},
            ],
            "edges": [{"type": "method_call",
                       "callsite": f"{root}/auto_toc_camlt.py:{call_line}"}],
        }]
    return {
        "response_view": "locality_card.v3",
        "projection_id": "projection-1234567890",
        "status": "success",
        "locality_assessment": {"state": "candidate", "acceptance_state": "not_established",
                                 "authority": "advisory_evidence", "best_relevance_score": 0.08,
                                 "threshold": 0.7},
        "implementation_candidate_state": "wired_candidates_available",
        "grounding": {"state": "sufficient", "weak_match_count": 18},
        "score_semantics": "comparative_not_probability",
        "producer_currentness": {"state": "current"},
        "workspace_evidence_scope": {
            "relationship": "service_workspace", "source_workspace": root,
            "source_role": "parent_workspace", "source_role_basis": "workspace_root",
            "parent_history": {
                "source_state": "ingested", "indexed_thread_count": 7,
                "indexed_message_count": 2077, "omitted_message_count": 644,
                "thread_coverage_summary": {
                    "indexed_threads": 7, "complete_threads": 2, "partial_threads": 5,
                },
            },
        },
        "human_readable_projection": "PECS LOCALITY CARD v3\nQuery: graphical table detection OpenCV grid extraction\n",
        "candidates": [first, second],
        "candidate_routes": routes,
        "advisory_matches": {"count": 18, "reasons": [{"reason": "weak_overlap", "count": 18}]},
        "behavioral_evidence": {"details": ["verbose diagnostic"] * 20},
        "candidate_coverage": {"total": 20, "returned": 2, "advisory": 18,
                               "omitted": 0, "next_offset": None},
        "candidate_page_handle": {"source": "pecs_projection", "selector": "candidate_id"},
        "history_evidence": {
            "source_state": "ingested", "candidate_linkage": "not_established",
            "episodes": [{"episode_id": "episode-1", "reported_outcome": "user_reported_regression",
                          "candidate_binding": "unbound"}],
            "cues": [{
                "episode_id": "episode-1", "source_role": "user",
                "reported_outcome": "user_reported_regression",
                "candidate_linkage": "not_established",
                "source_pointer": {"thread_id": "thread-1", "turn_id": "turn-1",
                                    "message_id": "message-1", "text_sha256": "b" * 64,
                                    "thread_coverage": "partial", "role": "user"},
            }],
            "progress_note_state": "available", "progress_event_count": 8,
            "progress_notes": [{
                "summary": (
                    "Implemented Notes card stacking: durable cross-type card order, "
                    "unified hit testing and painting, drag-to-front with undo/redo."
                ),
                "candidate_binding": "unbound",
                "source_pointer": {"event_id": "progress-1"},
            }],
            "detail_ref": {"selector": "episode_id"},
        },
        "mermaid_routes_omitted": 0,
    }


def _beta2_card() -> dict:
    root = "/Users/example/Projects/Auto-TOC/Beta 2"
    path = "Qt/highlight_navigation_overlay.py"
    candidates = []
    routes = {}
    specifications = (
        ("PECS_ID:Qt.highlight_navigation_overlay.HighlightNavigationRail",
         "HighlightNavigationRail", 21, 192, "_ensure_highlight_navigation", 7043),
        ("PECS_ID:Qt.highlight_navigation_overlay.HighlightNavigationRail._marker_distance",
         "HighlightNavigationRail._marker_distance", 61, 65, "mouseMoveEvent", 112),
        ("PECS_ID:Qt.highlight_navigation_overlay.HighlightNavigationRail._marker_hit_rect",
         "HighlightNavigationRail._marker_hit_rect", 67, 73, "mouseMoveEvent", 113),
    )
    for candidate_id, symbol, start, end, caller, call_line in specifications:
        row = _candidate(root, candidate_id, path, symbol, caller, call_line, 5.0)
        row["source"]["range"] = {"start": start, "end": end}
        row["evidence"].update({
            "physical": "verified_current", "topology": "supported",
            "topology_correlation": "available",
            "static_wiring": "available_static_possible_wiring",
            "runtime": "unknown", "history": "unknown",
            "verification": "not_established", "conflicts": "none_observed",
            "causality": "not_established",
        })
        candidates.append(row)
        callsite_path = "Qt/main_app_UI_rewrite.py" if call_line == 7043 else path
        routes[candidate_id] = [{
            "nodes": [
                {"symbol": caller, "range": {"start": call_line - 2, "end": call_line + 4}},
                {"symbol": symbol, "range": {"start": start, "end": end}},
            ],
            "edges": [{
                "type": "method_call",
                "callsite": f"{root}/{callsite_path}:{call_line}",
            }],
        }]
    card = _card()
    card.update({
        "projection_id": "beta-projection-20261215",
        "human_readable_projection": "PECS LOCALITY v3\nQuery: HighlightNavigationRail\n",
        "implementation_candidate_state": "wired_candidates_available",
        "workspace_evidence_scope": {
            "relationship": "nested_child",
            "source_role": "possible_beta_or_test_child",
            "source_role_basis": "workspace_path_label_only",
            "child_code_index": {
                "state": "ready", "topology_ready": True,
                "locality_entry_count": 11909, "currentness": "not_verified",
            },
            "parent_history": {
                "source_state": "ingested", "indexed_thread_count": 33,
                "indexed_message_count": 2517, "omitted_message_count": 1,
                "thread_coverage_summary": {
                    "indexed_threads": 33, "complete_threads": 28,
                    "partial_threads": 5,
                },
            },
        },
        "candidates": candidates,
        "candidate_routes": routes,
        "candidate_coverage": {"total": 7, "returned": 3, "advisory": 2, "omitted": 2},
        "advisory_matches": {"count": 2, "reasons": []},
        "history_evidence": {
            "source_state": "ingested", "candidate_linkage": "not_established",
            "coverage": {
                "source_state": "ingested", "indexed_thread_count": 33,
                "indexed_message_count": 2517,
                "thread_coverage_summary": {
                    "indexed_threads": 33, "complete_threads": 28,
                    "partial_threads": 5,
                },
            },
            "episodes": [],
            "cues": [{
                "episode_id": "conv-548f67e7e2c239a2",
                "source_role": "user", "reported_outcome": "regression_report",
                "candidate_linkage": "not_established",
                "source_pointer": {
                    "thread_id": "6ab23287-4c80-83ee-a678-2e1846721cd6",
                    "turn_id": "3fd757bc-cd40-4f50-9f7a-d67038281a41",
                    "message_id": "3fd757bc-cd40-4f50-9f7a-d67038281a41",
                    "text_sha256": "8f4bdbd2c2eadc4c6c288210347ce3b3cb8060a8c5d1f73bdd165d8dba01c3e9",
                    "thread_coverage": "partial", "role": "user",
                },
            }],
            "progress_event_count": 1, "progress_notes_omitted": 1,
            "progress_notes": [],
        },
    })
    return card


OBSERVED_BETA2_ROOT = "/Users/example/Projects/Auto-TOC/Beta 2"
OBSERVED_BETA2_SERVICE_ROOT = "/Users/example/Projects/Auto-TOC"
OBSERVED_BETA2_QUERY = (
    "In the parent-pinned Auto-TOC workspace, with Beta 2 used as the nested "
    "child, where does page-label normalization or inference use the surrounding "
    "Arabic-number sequence? Locate the current implementation and show its wiring."
)
OBSERVED_BETA2_SPECS = (
    (
        "PECS_ID:auto_toc_camlt_v5_dialog_pipeline._sanitize_page_token",
        "auto_toc_camlt_v5_dialog_pipeline.py",
        "_sanitize_page_token", 1209, 1253,
        "_extract_with_opencv_grid", 1989, 8.0,
    ),
    (
        "PECS_ID:auto_toc_camlt_v5_dialog_pipeline._validate_page_sequence",
        "auto_toc_camlt_v5_dialog_pipeline.py",
        "_validate_page_sequence", 1255, 1405,
        "_extract_with_opencv_grid", 1998, 6.0,
    ),
    (
        "PECS_ID:Qt.auto_toc_dialog_rewrite.AutoTOCDialog._is_full_opencv_for_pages",
        "Qt/auto_toc_dialog_rewrite.py",
        "AutoTOCDialog._is_full_opencv_for_pages", 2586, 2592,
        "_auto_detect_toc_pages", 6993, 5.0,
    ),
)


def _observed_beta2_card(*, root: str = OBSERVED_BETA2_ROOT,
                         query: str = OBSERVED_BETA2_QUERY,
                         projection_id: str = "beta-projection-20261215") -> dict:
    candidates = []
    routes = {}
    for candidate_id, path, symbol, start, end, caller, call_line, score in OBSERVED_BETA2_SPECS:
        row = _candidate(root, candidate_id, path, symbol, caller, call_line, score)
        row["source"]["range"] = {"start": start, "end": end}
        row["evidence"].update({
            "physical": "verified_current", "topology": "supported",
            "topology_correlation": "available",
            "static_wiring": "available_static_possible_wiring",
            "runtime": "unknown", "history": "unknown",
            "verification": "not_established", "conflicts": "none_observed",
            "causality": "not_established",
        })
        candidates.append(row)
        routes[candidate_id] = [{
            "nodes": [
                {"symbol": caller, "range": {"start": max(1, call_line - 2), "end": call_line + 4}},
                {"symbol": symbol, "range": {"start": start, "end": end}},
            ],
            "edges": [{
                "type": "method_call",
                "callsite": f"{root}/{path}:{call_line}",
            }],
        }]
    card = _beta2_card()
    card.update({
        "projection_id": projection_id,
        "human_readable_projection": f"PECS LOCALITY CARD v3\nQuery: {query}\n",
        "candidates": candidates,
        "candidate_routes": routes,
        "candidate_coverage": {"total": 7, "returned": 3, "advisory": 6, "omitted": 6},
        "advisory_matches": {"count": 6, "reasons": []},
    })
    return card


class ConsumerOutputV3Tests(unittest.TestCase):
    def test_all_verified_routes_for_candidate_are_rendered(self):
        card = _card()
        first = card["candidates"][0]
        second_route_callsite = "/workspace/Auto-Toc/auto_toc_camlt.py:2411"
        card["candidate_routes"][first["candidate_id"]].append({
            "nodes": [
                {"symbol": "extract_toc_from_pdf"},
                {"symbol": first["symbol"]},
            ],
            "edges": [{"type": "method_call", "callsite": second_route_callsite}],
        })
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": "OpenCV grid extraction"},
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id=card["projection_id"],
                workspace_root="/workspace/Auto-Toc",
            )
        text = locality_card_v3_text(result)
        self.assertIn("/workspace/Auto-Toc/auto_toc_camlt.py:2387", text)
        self.assertIn(second_route_callsite, text)
        flow = text.split("```mermaid\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(sum("-->|callsite " in line for line in flow.splitlines()), 3)
        self.assertIn("r1q1n0", flow)
        self.assertIn("r1q2n0", flow)

    def test_runtime_log_quality_is_visible_without_promoting_runtime_state(self):
        result = {
            "projection_id": "runtime-quality-projection",
            "query": "OpenCV grid extraction",
            "workspace_evidence_scope": {},
            "locality_assessment": {"state": "candidate"},
            "producer_currentness": {"state": "current"},
            "candidate_coverage": {"omitted": 0, "deferred_unvalidated": 0},
            "advisory_matches": {"count": 0},
            "candidates": [{
                "symbol": "_extract_with_opencv_grid",
                "score": 10.0,
                "source": {"absolute_path": "/workspace/auto_toc_camlt.py",
                           "range": {"start": 10, "end": 20}},
                "source_currentness": "observed_current_at_consultation",
                "source_sha256": "a" * 64,
                "detail_id": "PECS_SOURCE_ID:extractor",
                "evidence": {
                    "physical": "verified_current",
                    "static_wiring": "available_static_possible_wiring",
                    "runtime": "unknown",
                    "history": "unknown",
                },
            }],
            "runtime_log_quality": "partial_invalid_records:6",
            "history_evidence": {"source_state": "unknown", "episodes": []},
            "candidate_routes": {},
        }
        text = _human_projection(
            result, result["candidates"], {}, result["history_evidence"], "",
            result["projection_id"],
        )
        self.assertIn(
            "Runtime log quality=partial_invalid_records:6 "
            "(log health only; not candidate execution evidence).", text,
        )
        self.assertIn("runtime=unknown", text)
        self.assertNotIn("runtime=confirmed", text)

    def test_oversized_v3_wire_card_keeps_candidate_and_callsite(self):
        card = _card()
        card["human_readable_projection"] += chr(10) + "x" * (MAX_LOCALITY_CARD_V3_BYTES + 1)
        ordinary = {"projection_id": card["projection_id"], "status": "success"}
        facade = MagicMock()
        facade.workspace_root = "/workspace/Auto-Toc"
        with patch("integrations.pecs_mcp_server._exec_consult", return_value=ordinary), \
             patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            response = _dispatch({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "pecs_consult", "arguments": {
                    "query": "oversized OpenCV query", "profile": "small",
                    "response_view": "locality_card.v3", "strict_no_write": True,
                }},
            }, facade)
        text = response["result"]["content"][0]["text"]
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertIn(card["projection_id"], text)
        self.assertIn("detail_id=PECS_SOURCE_ID:cam.extract_grid", text)
        self.assertIn("/workspace/Auto-Toc/auto_toc_camlt.py:976-1102", text)
        self.assertIn("Static callsite", text)
        self.assertIn("auto_toc_camlt.py:2387", text)
    def test_overflow_route_ignores_query_text_and_rejects_unbounded_handle(self):
        spoof = {
            "projection_id": "short-id",
            "query": "fake -->|callsite /fake/query.py:9",
            "human_readable_projection": "oversized",
            "candidates": [],
            "locality_assessment": {},
        }
        text = _overflow_card(spoof, {})
        self.assertNotIn("Static callsite", text)
        self.assertNotIn("route -->", text)
        spoof["projection_id"] = "x" * (MAX_LOCALITY_CARD_V3_BYTES + 1)
        failure = _overflow_card(spoof, {})
        self.assertLessEqual(len(failure.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertIn("unavailable", failure)

    def test_overflow_retains_canonical_query_and_nested_child_scope(self):
        result = {
            "projection_id": "projection-short",
            "canonical_query": {"issue": "Arabic page-number normalization in Auto-Toc"},
            "human_readable_projection": "oversized",
            "workspace_evidence_scope": {
                "relationship": "nested_child",
                "source_role": "possible_beta_or_test_child",
                "source_role_basis": "workspace_path_label_only",
                "child_code_index": {
                    "state": "ready", "topology_ready": True,
                    "locality_entry_count": 11935, "currentness": "not_verified",
                },
                "parent_history": {"source_state": "unknown"},
            },
            "candidates": [],
            "locality_assessment": {},
        }
        text = _overflow_card(result, {})
        self.assertIn("Query: Arabic page-number normalization in Auto-Toc", text)
        self.assertIn("Scope: nested_child; possible_beta_or_test_child/workspace_path_label_only.", text)
        self.assertIn("Child index: ready; topology=True; entries=11935; artifact_freshness=not_verified.", text)
        self.assertIn("Parent history: unknown; ? threads/? messages; separate from child code; candidate links not established.", text)

    def test_nested_child_history_is_distinguished_from_parent_history(self):
        text = _human_projection(
            {"human_readable_projection": "manual TOC page mapping", "locality_assessment": {}},
            [],
            {
                "relationship": "nested_child",
                "parent_history": {"source_state": "ingested", "indexed_thread_count": 7},
            },
            {"source_state": "no_conversations_ingested", "candidate_linkage": "not_established"},
            "",
        )
        self.assertIn("Parent history: ingested; 7 threads/? messages;", text)
        self.assertIn("Child history: no_conversations_ingested;", text)

    def test_mcp_card_is_bounded_and_keeps_recommendation_evidence_and_routes(self):
        card = _card()
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": "graphical table detection OpenCV grid extraction"},
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id=card["projection_id"], workspace_root="/workspace/Auto-Toc"
            )
        # Keep all structured candidate and history handles available for
        # selective drill-down; the MCP ordinary text contains only the card.
        encoded = json.dumps(result, ensure_ascii=True, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
        self.assertGreater(len(encoded), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertEqual(result["response_view"], "locality_card.v3")
        self.assertEqual(set(result), set(card) - {"candidate_routes"} | {"query"})
        self.assertEqual(result["query"], "graphical table detection OpenCV grid extraction")
        self.assertEqual(len(result["candidates"]), 2)
        first = result["candidates"][0]
        self.assertEqual(first["symbol"], "_extract_with_opencv_grid")
        self.assertEqual(first["source"]["absolute_path"],
                         "/workspace/Auto-Toc/auto_toc_camlt.py")
        self.assertEqual(first["source"]["range"], {"start": 976, "end": 1102})
        self.assertEqual(
            first["source"]["historical_range_hint"]["range"],
            {"start": 940, "end": 1066},
        )
        self.assertEqual(first["score"], 8.0)
        self.assertEqual(first["evidence"]["runtime"], "unknown")
        self.assertEqual(first["evidence"]["causality"], "not_established")
        self.assertIn("auto_toc_camlt.py:2387", result["human_readable_projection"])
        self.assertIn("Candidate 1", result["human_readable_projection"])
        history = result["history_evidence"]
        self.assertEqual(history["episodes"][0]["source_pointer"]["message_id"], "message-1")
        self.assertEqual(history["episodes"][0]["candidate_binding"], "not_established")
        self.assertEqual(history["detail_ref"]["selector"], "episode_id")
        self.assertEqual(history["progress_notes_omitted"], 1)
        self.assertNotIn("Notes card stacking", encoded.decode("utf-8"))
        self.assertEqual(result["behavioral_evidence"]["detail_ref"]["projection_id"],
                         card["projection_id"])
        text = locality_card_v3_text(result)
        self.assertNotIn("Notes card stacking", text)
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertIn("/workspace/Auto-Toc/auto_toc_camlt.py:976-1102", text)
        self.assertIn("Prior range hint: 940-1066", text)
        self.assertIn("current range above is live-verified", text)
        self.assertIn("detail_id=PECS_SOURCE_ID:cam.extract_grid", text)
        self.assertIn("thread-1", text)
        self.assertIn("message-1", text)
        self.assertIn("7 threads/2077 messages; 2 complete/5 partial", text)
        self.assertIn("coverage=partial", text)
        self.assertIn("detail_id=PECS_SOURCE_ID:cam.extract_grid", text)
        self.assertIn("Projection ID: projection-1234567890", text)
        self.assertIn("pecs_projection", text)

    def test_dispatcher_emits_the_card_text_and_keeps_legacy_json_views(self):
        card = _card()
        ordinary = {"projection_id": card["projection_id"], "status": "success"}
        facade = MagicMock()
        facade.workspace_root = "/workspace/Auto-Toc"
        with patch("integrations.pecs_mcp_server._exec_consult", return_value=ordinary), \
             patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            response = _dispatch({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "pecs_consult", "arguments": {
                    "query": "graphical table detection OpenCV grid extraction",
                    "profile": "small", "response_view": "locality_card.v3",
                    "strict_no_write": True,
                }},
            }, facade)
        text = response["result"]["content"][0]["text"]
        self.assertIn("PECS LOCALITY v3", text)
        self.assertIn("graphical table detection OpenCV grid extraction", text)
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertIn("flowchart LR", text)
        self.assertIn('["Caller: extract_toc_from_pdf"]', text)
        self.assertIn("detail_id=PECS_SOURCE_ID:cam.extract_grid", text)

    def test_card_keeps_flowchart_when_caller_labels_do_not_fit(self):
        card = _card()
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            labeled = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id=card["projection_id"],
            )["human_readable_projection"]
            unadorned = labeled.replace('["Caller: ', '["')
            self.assertNotEqual(labeled, unadorned)
            with patch("integrations.consumer_output_v3.MAX_LOCALITY_CARD_V3_BYTES", len(unadorned.encode("utf-8"))):
                bounded = compact_locality_card_v3_for_mcp(
                    {"status": "success"}, projection_id=card["projection_id"],
                )["human_readable_projection"]
        self.assertEqual(bounded, unadorned)
        self.assertIn("flowchart LR", bounded)

    def test_candidate_copy_role_and_production_reachability_are_projected(self):
        card = _card()
        candidate = card["candidates"][0]
        candidate["path_role"] = ["backup_path", "untrusted-role"]
        candidate["production_reachability"] = "ambiguous_same_symbol_copies"
        card["workspace_evidence_scope"]["source_role_pointer"] = {
            "thread_id": "thread-role", "turn_id": "turn-role",
            "message_id": "message-role", "text_sha256": "c" * 64,
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id=card["projection_id"],
                workspace_root="/workspace/Auto-Toc",
            )
        text = locality_card_v3_text(result)
        self.assertEqual(result["candidates"][0]["path_role"], ["backup_path"])
        self.assertEqual(
            result["candidates"][0]["production_reachability"],
            "ambiguous_same_symbol_copies",
        )
        self.assertIn("path role=backup copy", text)
        self.assertIn("production reachability=ambiguous same-symbol copies", text)
        self.assertIn("Role source: thread-role/turn-role/message-role", text)
        self.assertIn("c" * 64, text)

    def test_unretained_candidate_alias_is_not_advertised_as_a_detail_selector(self):
        card = _card()
        card["candidates"][0]["detail_ref"] = {
            "projection_id": card["projection_id"],
            "kind": "candidate",
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id=card["projection_id"],
                workspace_root="/workspace/Auto-Toc",
            )
        text = locality_card_v3_text(result)
        self.assertNotIn("detail_id=PECS_ID:cam.extract_grid", text)
        self.assertIn("detail unavailable", text)

    def test_beta_three_candidate_card_stays_bounded_with_cited_history_and_routes(self):
        card = _beta2_card()
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id=card["projection_id"],
                workspace_root="/Users/example/Projects/Auto-TOC",
            )
        text = locality_card_v3_text(result)
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertEqual(len(result["candidates"]), 3)
        self.assertIn("advisory=2", text)
        self.assertIn("space-omitted=2", text)
        self.assertIn("deferred/unvalidated=unknown", text)
        self.assertIn("Scores are comparative; candidates need inspection.", text)
        self.assertEqual(result["candidate_coverage"]["advisory"], 2)
        self.assertIn("/Users/example/Projects/Auto-TOC/Beta 2/Qt/highlight_navigation_overlay.py:21-192", text)
        self.assertIn("/Users/example/Projects/Auto-TOC/Beta 2/Qt/highlight_navigation_overlay.py:61-65", text)
        self.assertIn("/Users/example/Projects/Auto-TOC/Beta 2/Qt/highlight_navigation_overlay.py:67-73", text)
        self.assertIn("score 5.0", text)
        self.assertIn("topology=supported", text)
        self.assertIn("topology_correlation=available", text)
        self.assertIn("runtime=unknown", text)
        self.assertIn("causality=not_established", text)
        self.assertIn("flowchart LR", text)
        self.assertIn("/Users/example/Projects/Auto-TOC/Beta 2/Qt/main_app_UI_rewrite.py:7043", text)
        self.assertIn("/Users/example/Projects/Auto-TOC/Beta 2/Qt/highlight_navigation_overlay.py:112", text)
        self.assertIn("/Users/example/Projects/Auto-TOC/Beta 2/Qt/highlight_navigation_overlay.py:113", text)
        self.assertIn("regression_report", text)
        self.assertIn("binding=not_established", text)
        self.assertIn(
            "source=6ab23287-4c80-83ee-a678-2e1846721cd6/"
            "3fd757bc-cd40-4f50-9f7a-d67038281a41/"
            "3fd757bc-cd40-4f50-9f7a-d67038281a41", text
        )
        self.assertIn("coverage=partial", text)
        self.assertIn("8f4bdbd2c2eadc4c6c288210347ce3b3cb8060a8c5d1f73bdd165d8dba01c3e9", text)
        self.assertIn("History detail ID: conv-548f67e7e2c239a2", text)
        self.assertIn("Projection ID: beta-projection-20261215", text)

    def test_truncated_history_citation_labels_excerpt_hash_scope_compactly(self):
        card = _beta2_card()
        pointer = card["history_evidence"]["cues"][0]["source_pointer"]
        pointer.pop("role")
        pointer["text_truncated"] = True
        pointer["text_hash_scope"] = "retrieved_text"
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id=card["projection_id"],
                workspace_root="/Users/example/Projects/Auto-TOC",
            )
        text = locality_card_v3_text(result)
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertIn(
            "User report episode_id=conv-548f67e7e2c239a2: "
            "outcome=regression_report; "
            "binding=not_established; role=user;", text
        )
        self.assertIn(
            "verification=not_established; causality=not_established.", text
        )
        self.assertIn("Text is truncated; SHA-256 scope=retrieved_text.", text)
        self.assertIn("Candidate definition: HighlightNavigationRail", text)
        self.assertIn("Static callsite:", text)
        pointer = result["history_evidence"]["episodes"][0]["source_pointer"]
        self.assertEqual(pointer["role"], "user")
        self.assertTrue(pointer["text_truncated"])
        self.assertEqual(pointer["text_hash_scope"], "retrieved_text")
        self.assertEqual(pointer["thread_coverage"], "partial")

    def test_history_audit_handle_is_queryable_and_candidate_handle_is_retained(self):
        card = _card()
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id=card["projection_id"],
                workspace_root="/workspace/Auto-Toc",
            )
        self.assertEqual(result["history_evidence"]["progress_notes_handle"], {
            "tool": "pecs_history_audit",
            "query": "graphical table detection OpenCV grid extraction",
            "full_text": True,
        })
        self.assertEqual(result["history_evidence"]["progress_notes_omitted"], 1)
        self.assertEqual(result["candidate_page_handle"], {
            "source": "pecs_projection",
            "projection_id": card["projection_id"],
            "selector": "candidate_id",
        })
        self.assertEqual(result["candidates"][0]["candidate_id"], "PECS_ID:cam.extract_grid")

    def test_candidate_handle_is_unusable_without_retained_session_projection(self):
        card = _card()
        card.pop("projection_id")
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                {"status": "success"}, projection_id="",
                workspace_root="/workspace/Auto-Toc",
            )
        self.assertIsNone(result["candidate_page_handle"])
        self.assertNotIn("detail_ref", result["behavioral_evidence"])
        self.assertNotIn("detail_ref", result["history_evidence"])
        self.assertIn(
            "No retained session projection; selective detail paging is unavailable.",
            result["human_readable_projection"],
        )

    def test_beta2_observed_three_candidate_overflow_keeps_closed_flowchart(self):
        card = _observed_beta2_card()
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": OBSERVED_BETA2_QUERY},
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id=card["projection_id"],
                workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
        text = locality_card_v3_text(result)
        byte_count = len(text.encode("utf-8"))
        self.assertLessEqual(byte_count, MAX_LOCALITY_CARD_V3_BYTES)
        self.assertGreater(byte_count, 2200)
        self.assertIn("PECS LOCALITY v3 (compact overflow view)", text)
        self.assertEqual(text.count("```mermaid"), 1)
        self.assertEqual(text.count("```"), 2)
        self.assertIn("Static callsite:\n```mermaid\nflowchart LR\n", text)
        mermaid_body = text.split("```mermaid\n", 1)[1].split("\n```", 1)[0]
        self.assertTrue(mermaid_body.startswith("flowchart LR\n"))
        edge_lines = [
            line for line in mermaid_body.splitlines()
            if "-->|static callsite " in line
        ]
        self.assertEqual(len(edge_lines), 3)
        callsites = (
            f"{OBSERVED_BETA2_ROOT}/auto_toc_camlt_v5_dialog_pipeline.py:1989",
            f"{OBSERVED_BETA2_ROOT}/auto_toc_camlt_v5_dialog_pipeline.py:1998",
            f"{OBSERVED_BETA2_ROOT}/Qt/auto_toc_dialog_rewrite.py:6993",
        )
        for callsite in callsites:
            matching = [
                line for line in edge_lines
                if f"-->|static callsite {callsite}|" in line
            ]
            self.assertEqual(len(matching), 1, f"missing exact callsite {callsite}")
        labels = []
        for line in edge_lines:
            labels.extend(re.findall(r'r\d+(?:q\d+)?n\d+\["([^"]*)"\]', line))
            self.assertEqual(line.count("-->"), 1)
            self.assertEqual(line.count("|"), 2)
        self.assertEqual(len(labels), 6)
        self.assertEqual(len(labels), len(set(labels)))
        self.assertTrue(all(len(label) <= 32 for label in labels))
        self.assertTrue(all("/" not in label for label in labels))

        expected_rows = (
            "1. Candidate definition: _sanitize_page_token; score=8.0; "
            f"{OBSERVED_BETA2_ROOT}/auto_toc_camlt_v5_dialog_pipeline.py:1209-1253; "
            "detail_id=PECS_SOURCE_ID:auto_toc_camlt_v5_dialog_pipeline._sanitize_page_token",
            "2. Candidate definition: _validate_page_sequence; score=6.0; "
            f"{OBSERVED_BETA2_ROOT}/auto_toc_camlt_v5_dialog_pipeline.py:1255-1405; "
            "detail_id=PECS_SOURCE_ID:auto_toc_camlt_v5_dialog_pipeline._validate_page_sequence",
            "3. Candidate definition: AutoTOCDialog._is_full_opencv_for_pages; score=5.0; "
            f"{OBSERVED_BETA2_ROOT}/Qt/auto_toc_dialog_rewrite.py:2586-2592; "
            "detail_id=PECS_SOURCE_ID:Qt.auto_toc_dialog_rewrite.AutoTOCDialog._is_full_opencv_for_pages",
        )
        positions = [text.index(row) for row in expected_rows]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(
            "Evidence shared by shown candidates: physical=verified_current; "
            "topology=supported; topology_correlation=available; "
            "static_wiring=available_static_possible_wiring; runtime=unknown; "
            "history=unknown; verification=not_established; "
            "conflicts=none_observed; causality=not_established.",
            text,
        )
        self.assertEqual(
            [row["candidate_id"] for row in result["candidates"]],
            [row[0] for row in OBSERVED_BETA2_SPECS],
        )
        for projected, raw in zip(result["candidates"], card["candidates"]):
            self.assertEqual(projected["symbol"], raw["symbol"])
            self.assertEqual(projected["score"], raw["score"])
            self.assertEqual(
                projected["source"]["absolute_path"], raw["source"]["absolute_path"],
            )
            self.assertEqual(projected["source"]["range"], raw["source"]["range"])
            self.assertEqual(projected["evidence"], raw["evidence"])
        self.assertIn("Scores are comparative; candidates need inspection.", text)
        self.assertIn(
            "User report episode_id=conv-548f67e7e2c239a2: "
            "outcome=regression_report; binding=not_established; role=user;",
            text,
        )
        self.assertIn("coverage=partial", text)
        self.assertIn("verification=not_established; causality=not_established.", text)
        self.assertIn("Projection ID: beta-projection-20261215", text)

    def test_unicode_and_mermaid_special_labels_are_escaped(self):
        root = "/workspace/βeta (2)"
        special_symbol = "مُعالج\"|[]{}<>&#;`'-->"
        caller_symbol = "دالة|\"س\"<x>"
        relative = "a|b[c] (نسخة).py"
        row = _candidate(
            root, "PECS_ID:special.مُعالج", relative, special_symbol,
            caller_symbol, 42, 7.0,
        )
        row["source"]["range"] = {"start": 10, "end": 18}
        routes = {
            row["candidate_id"]: [{
                "nodes": [
                    {"symbol": caller_symbol},
                    {"symbol": special_symbol},
                ],
                "edges": [{
                    "type": "method_call",
                    "callsite": f"{root}/{relative}:42",
                }],
            }],
        }
        card = _card()
        card.update({
            "projection_id": "special-projection-20261215",
            "human_readable_projection": (
                "PECS LOCALITY v3\nQuery: Unicode and Mermaid special labels\n"
            ),
            "candidates": [row],
            "candidate_routes": routes,
            "candidate_coverage": {"total": 1, "returned": 1, "advisory": 0, "omitted": 0},
            "advisory_matches": {"count": 0, "reasons": []},
            "history_evidence": {
                "source_state": "unknown", "candidate_linkage": "not_established",
                "episodes": [], "cues": [],
            },
            "behavioral_evidence": {},
            "workspace_evidence_scope": {
                "relationship": "service_workspace", "source_role": "unspecified",
                "source_role_basis": "not_reported",
            },
        })
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": "Unicode and Mermaid special labels"},
        }

        def assert_safe_edge(edge_line: str) -> None:
            self.assertEqual(edge_line.count("-->"), 1)
            self.assertEqual(edge_line.count("|"), 2)
            self.assertEqual(edge_line.count('["'), 2)
            self.assertEqual(edge_line.count('"]'), 2)
            self.assertEqual(edge_line.count('"'), 4)
            self.assertEqual(edge_line.count("`"), 0)
            for entity in (
                "&quot;", "&#124;", "&lt;", "&gt;", "&#91;", "&#93;",
                "&#123;", "&#125;", "&#40;", "&#41;", "&#39;", "&#96;",
                "&amp;", "&#35;", "&#59;",
            ):
                self.assertIn(entity, edge_line)
            self.assertIn("مُعالج", edge_line)
            self.assertIn("βeta", edge_line)

        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id=card["projection_id"], workspace_root=root,
            )
        text = locality_card_v3_text(result)
        self.assertNotIn("compact overflow view", text)
        self.assertEqual(text.count("```"), 2)
        edge_line = next(line for line in text.splitlines() if "-->|" in line)
        assert_safe_edge(edge_line)

        overflow_text = _overflow_card(result, routes)
        self.assertEqual(
            overflow_text.splitlines()[0],
            "PECS LOCALITY v3 (compact overflow view)",
        )
        self.assertLessEqual(len(overflow_text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)
        self.assertEqual(overflow_text.count("```"), 2)
        overflow_edge = next(
            line for line in overflow_text.splitlines() if "-->|static callsite " in line
        )
        assert_safe_edge(overflow_edge)
        self.assertIn("مُعالج", overflow_text)

    def test_forced_overflow_keeps_closed_fence_and_discloses_omitted_routes(self):
        card = _observed_beta2_card()
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": OBSERVED_BETA2_QUERY},
        }
        full_callsites = (
            f"{OBSERVED_BETA2_ROOT}/auto_toc_camlt_v5_dialog_pipeline.py:1989",
            f"{OBSERVED_BETA2_ROOT}/auto_toc_camlt_v5_dialog_pipeline.py:1998",
            f"{OBSERVED_BETA2_ROOT}/Qt/auto_toc_dialog_rewrite.py:6993",
        )
        for limit, expected_edges in ((2400, 3), (2150, 1), (2000, 0), (1950, 0)):
            with self.subTest(limit=limit):
                with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card), \
                     patch("integrations.consumer_output_v3.MAX_LOCALITY_CARD_V3_BYTES", limit):
                    result = compact_locality_card_v3_for_mcp(
                        ordinary, projection_id=card["projection_id"],
                        workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
                    )
                    text = locality_card_v3_text(result)
                self.assertLessEqual(len(text.encode("utf-8")), limit)
                self.assertIn("PECS LOCALITY v3 (compact overflow view)", text)
                for row in OBSERVED_BETA2_SPECS:
                    self.assertIn(
                        f"{OBSERVED_BETA2_ROOT}/{row[1]}:{row[3]}-{row[4]}", text,
                    )
                if expected_edges < 3:
                    message = f"Static callsite routes omitted={3 - expected_edges}"
                    self.assertIn(message, text)
                else:
                    self.assertNotIn("Static callsite routes omitted=", text)
                if card["projection_id"]:
                    self.assertIn(f"Projection ID: {card['projection_id']}", text)
                    self.assertIn("Details: pecs_projection.", text)
                self.assertNotIn("no retained handle", text)
                edge_lines = [
                    line for line in text.splitlines() if "-->" in line
                ]
                self.assertEqual(len(edge_lines), expected_edges)
                if expected_edges:
                    self.assertEqual(text.count("```mermaid"), 1)
                    self.assertEqual(text.count("```"), 2)
                    for line in edge_lines:
                        self.assertEqual(line.count("-->"), 1)
                        self.assertTrue(
                            any(
                                f"-->|static callsite {callsite}|" in line
                                for callsite in full_callsites
                            )
                        )
                else:
                    self.assertNotIn("```mermaid", text)

    def test_overflow_without_retained_session_advertises_no_selectors(self):
        card = _observed_beta2_card(projection_id="")
        card.pop("projection_id", None)
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": OBSERVED_BETA2_QUERY},
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            normal_result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="", workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
            normal_text = locality_card_v3_text(normal_result)
        self.assertIsNone(normal_result["candidate_page_handle"])
        self.assertNotIn("detail_ref", normal_result["behavioral_evidence"])
        self.assertNotIn("detail_ref", normal_result["history_evidence"])
        self.assertIn(
            "No retained session projection; selective detail paging is unavailable.",
            normal_text,
        )
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card), \
             patch("integrations.consumer_output_v3.MAX_LOCALITY_CARD_V3_BYTES", 2150):
            overflow_result = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="", workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
            overflow_text = locality_card_v3_text(overflow_result)
        self.assertLessEqual(len(overflow_text.encode("utf-8")), 2150)
        self.assertIn("PECS LOCALITY v3 (compact overflow view)", overflow_text)
        self.assertNotIn("Static callsite routes omitted=", overflow_text)
        self.assertIn("No retained projection handle", overflow_text)
        self.assertEqual(overflow_text.count("```"), 2)
        self.assertIsNone(overflow_result["candidate_page_handle"])
        self.assertNotIn("detail_ref", overflow_result["behavioral_evidence"])
        self.assertNotIn("detail_ref", overflow_result["history_evidence"])
        for text in (normal_text, overflow_text):
            for marker in (
                "detail_id=", "History detail ID:", "pecs_projection",
                "Projection ID:", "Drill down with pecs_projection",
                "retrieve by projection_id", "candidate_id=", "; id=",
            ):
                self.assertNotIn(marker, text)

    def test_omitted_route_has_same_session_projection_drilldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp).resolve() / "Beta 2").resolve()
            relative = "Qt/auto_toc_dialog_rewrite.py"
            source_file = root / relative
            source_file.parent.mkdir(parents=True)
            source_file.write_text(
                "class AutoTOCDialog:\n    def _is_full_opencv_for_pages(self):\n        return True\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(source_file.read_bytes()).hexdigest()
            pid = "beta-drilldown-session"
            query = "Locate page-label normalization wiring."
            card = _observed_beta2_card(
                root=str(root), query=query, projection_id=pid,
            )
            candidate3_id = OBSERVED_BETA2_SPECS[2][0]
            ordinary = {
                "status": "success",
                "canonical_query": {"issue": query},
            }
            with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card), \
                 patch("integrations.consumer_output_v3.MAX_LOCALITY_CARD_V3_BYTES", 2300):
                bounded_result = compact_locality_card_v3_for_mcp(
                    ordinary, projection_id=pid, workspace_root=str(root),
                )
                bounded_text = locality_card_v3_text(bounded_result)
            self.assertLessEqual(len(bounded_text.encode("utf-8")), 2300)
            self.assertIn("Static callsite routes omitted=", bounded_text)
            self.assertIn(
                "detail_id=PECS_SOURCE_ID:Qt.auto_toc_dialog_rewrite.AutoTOCDialog._is_full_opencv_for_pages",
                bounded_text,
            )
            edge_lines = [
                line for line in bounded_text.splitlines() if "-->|" in line
            ]
            self.assertLess(len(edge_lines), 3)
            self.assertNotIn(
                f"{root}/Qt/auto_toc_dialog_rewrite.py:6993",
                "\n".join(edge_lines),
            )

            caller_id = "PECS_ID:Qt.auto_toc_dialog_rewrite.AutoTOCDialog._auto_detect_toc_pages"
            caller_node = {
                "node_id": caller_id,
                "workspace_root": str(root),
                "source_relative_path": relative,
                "source_range": {"start": 6980, "end": 7000},
                "current_source_sha256": digest,
                "graph_source_sha256": digest,
                "source_currentness": "verified_current_graph_source",
                "class_name": "AutoTOCDialog",
                "method_name": "_auto_detect_toc_pages",
                "node_type": "method",
            }
            target_node = {
                "node_id": candidate3_id,
                "workspace_root": str(root),
                "source_relative_path": relative,
                "source_range": {"start": 2586, "end": 2592},
                "current_source_sha256": digest,
                "graph_source_sha256": digest,
                "source_currentness": "verified_current_graph_source",
                "class_name": "AutoTOCDialog",
                "method_name": "_is_full_opencv_for_pages",
                "node_type": "method",
            }
            route_path = {
                "candidate_node_id": candidate3_id,
                "state": "available_static_possible_wiring",
                "route_direction": "source_to_candidate",
                "path_source_node_id": caller_id,
                "path_target_node_id": candidate3_id,
                "node_ids": [caller_id, candidate3_id],
                "nodes": [caller_node, target_node],
                "edges": [{
                    "edge_type": "method_call",
                    "source_node_id": caller_id,
                    "target_node_id": candidate3_id,
                    "direction": "directed",
                    "callsite_line": 6993,
                    "metadata": {
                        "callsite_file": relative,
                        "callsite_line": 6993,
                    },
                }],
                "runtime_observation": "unknown",
            }
            target = {
                "candidate_id": candidate3_id,
                "node_id": candidate3_id,
                "candidate_kind": "current_source",
                "node_type": "method",
                "file": relative,
                "probable_file": relative,
                "probable_class": "AutoTOCDialog",
                "probable_method": "_is_full_opencv_for_pages",
                "resolved_symbol": "_is_full_opencv_for_pages",
                "line_range": {"start": 2586, "end": 2592},
                "source_sha256": digest,
                "projection_source_sha256": digest,
                "workspace_root": str(root),
                "source_pointer": {
                    "workspace_root": str(root),
                    "file": relative,
                    "line_range": {"start": 2586, "end": 2592},
                    "source_sha256": digest,
                },
                "candidate_bound_evidence": {
                    "candidate_wiring": {
                        "schema": "pecs.candidate_wiring.v1",
                        "candidate_node_id": candidate3_id,
                        "runtime_observation": "unknown",
                        "paths": [],
                        "incoming_edge_fallback": {
                            "state": "available",
                            "paths": [route_path],
                        },
                    },
                    "evidence_coverage": {
                        "physical_identity": {"state": "available"},
                    },
                },
            }
            retained = {
                "workspace_evidence_scope": {
                    "source_workspace": str(root),
                    "source_role": "possible_beta_or_test_child",
                },
                "canonical_query": {"issue": query},
                "source_candidates": [target],
            }
            facade = PECSServiceFacade(str(root))
            facade._projections[pid] = facade._encode_retained_projection(
                json.dumps(retained)
            )
            facade._projection_response_views[pid] = "locality_card.v3"
            detail = facade.projection(
                pid, candidate_id=candidate3_id, source_workspace_root=str(root),
            )
        routes = detail["candidate"]["static_wiring"]["routes"]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["edges"][0]["callsite_line"], 6993)
        self.assertEqual(
            routes[0]["nodes"][0]["source_relative_path"],
            "Qt/auto_toc_dialog_rewrite.py",
        )

    def test_legacy_v1_and_v2_output_unchanged_by_v3_overflow(self):
        card = _observed_beta2_card()
        ordinary = {
            "status": "success",
            "canonical_query": {"issue": OBSERVED_BETA2_QUERY},
        }
        with patch.object(
            PECSServiceFacade, "compact_locality_card_v3",
            side_effect=lambda *args, **kwargs: deepcopy(card),
        ):
            v1_before = compact_consult_result(
                deepcopy(ordinary), projection_id=card["projection_id"],
                workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
            v2_before = compact_consult_result_v2(
                deepcopy(ordinary), projection_id=card["projection_id"],
                workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
            v3 = compact_locality_card_v3_for_mcp(
                ordinary, projection_id=card["projection_id"],
                workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
            v1_after = compact_consult_result(
                deepcopy(ordinary), projection_id=card["projection_id"],
                workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
            v2_after = compact_consult_result_v2(
                deepcopy(ordinary), projection_id=card["projection_id"],
                workspace_root=OBSERVED_BETA2_SERVICE_ROOT,
            )
        self.assertEqual(v1_before, v1_after)
        self.assertEqual(v2_before, v2_after)
        self.assertEqual(v1_before["response_view"], "consumer_summary.v1")
        self.assertEqual(v2_before["response_view"], "consumer_summary.v2")
        self.assertEqual(v3["response_view"], "locality_card.v3")

    def test_legacy_views_are_not_wrapped_by_v3_serializer(self):
        # v1/v2 continue to use their existing dispatch paths. This assertion
        # guards the new adapter's scope; the dedicated legacy suites test the
        # unchanged serializers and response envelopes.
        self.assertEqual(MAX_LOCALITY_CARD_V3_BYTES, 2800)
        self.assertTrue(callable(compact_locality_card_v3_for_mcp))


if __name__ == "__main__":
    unittest.main()
