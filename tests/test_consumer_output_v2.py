from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from integrations.consumer_output_v2 import compact_consult_result_v2
from integrations.pecs_mcp_server import _dispatch
from integrations.pecs_service_facade import PECSServiceFacade
from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data


def _card(*, unwired: bool = False) -> dict:
    rows, routes = [], {}
    root = "/workspace/Beta 2"
    symbols = ["_start_missing_ocr", "_retry_failed_ocr", "_filter_missing_pages"]
    paths = ["Qt/pdf_workspace/experimental_shell.py", "Qt/pdf_workspace/experimental_shell.py", "Qt/ocr_module_dialog.py"]
    for index, (symbol, relative) in enumerate(zip(symbols, paths), 1):
        candidate_id = f"PECS_ID:{symbol}"
        rows.append({
            "candidate_id": candidate_id,
            "tier": "provisional",
            "symbol": symbol,
            "role": "possible_beta_or_test_child",
            "score": 11.0 - index / 10,
            "source": {
                "absolute_path": f"{root}/{relative}",
                "range": {"start": 1000 * index, "end": 1000 * index + 20},
                "sha256": f"{index:x}" * 64,
            },
            "term_coverage": {
                "matched": ["workspace", "OCR", "missing"],
                "source_action_hits": ["enqueue"] if index < 3 else [],
                "missing_required_actions": ["add"] if index < 3 else ["add", "enqueue"],
            },
            "source_binding": {"state": "single_definition"},
            "evidence": {
                "physical": "verified_current", "topology": "supported",
                "runtime": "unknown", "history": "unknown",
                "verification": "not_established", "conflicts": "none_observed",
                "causality": "not_established",
            },
        })
        if not (unwired and index == 2):
            routes[candidate_id] = [{
                "nodes": [
                    {"node_id": f"caller-{index}", "path": f"{root}/{relative}",
                     "range": {"start": 100 * index, "end": 100 * index + 9},
                     "symbol": f"_run_ocr_{index}"},
                    {"node_id": candidate_id, "path": f"{root}/{relative}",
                     "range": {"start": 1000 * index, "end": 1000 * index + 20},
                     "symbol": symbol},
                ],
                "edges": [{"type": "method_call", "callsite": f"{root}/{relative}:{100 * index + 3}"}],
            }, {
                "nodes": [
                    {"node_id": f"second-caller-{index}", "path": f"{root}/{relative}",
                     "range": {"start": 200 * index, "end": 200 * index + 9},
                     "symbol": f"_refresh_ocr_{index}"},
                    {"node_id": candidate_id, "path": f"{root}/{relative}",
                     "range": {"start": 1000 * index, "end": 1000 * index + 20},
                     "symbol": symbol},
                ],
                "edges": [{"type": "method_call", "callsite": f"{root}/{relative}:{200 * index + 3}"}],
            }]
    pointer = {
        "thread_id": "thread-12345678", "turn_id": "turn-12345678",
        "message_id": "message-12345678", "text_sha256": "a" * 64,
    }
    return {
        "status": "success",
        "locality_assessment": {"state": "candidate"},
        "candidates": rows,
        "candidate_routes": routes,
        "candidate_coverage": {"total": 6, "returned": 3, "advisory": 1, "omitted": 3},
        "producer_currentness": {"state": "producer_revision_mismatch"},
        "workspace_evidence_scope": {
            "relationship": "nested_child", "source_workspace": root,
            "source_role": "possible_beta_or_test_child",
            "source_role_basis": "workspace_path_label_only",
            "child_code_index": {"state": "ready"},
            "parent_history": {"source_state": "ingested", "indexed_thread_count": 7, "indexed_message_count": 2077},
        },
        "history_evidence": {
            "source_state": "ingested", "source_scope": "parent_workspace",
            "candidate_linkage": "not_established",
            "progress_notes": [{
                "event_id": "progress-event-1", "source": "copilot",
                "timestamp": 1234.0, "relevance": 0.124,
                "summary": "Workspace OCR missing-page progress summary.",
                "candidate_binding": "unbound", "candidate_ids": [],
                "outcome": "not_classified", "implementation_causality": "not_established",
                "independent_verification": "not_established", "source_scope": "parent_workspace",
                "source_pointer": {
                    "artifact": ".pecs/ai_chat_history.json", "event_id": "progress-event-1",
                    "workspace_root": "/workspace/Auto-Toc", "source": "copilot",
                    "text_sha256": "b" * 64,
                    "pointer_basis": "history_artifact_event_id_not_native_chat_message_id",
                },
            }],
            "progress_note_state": "available",
            "cues": [{
                "episode_id": "episode-user-report", "source_role": "user",
                "reported_outcome": "regression_report", "candidate_linkage": "unbound",
                "source_pointer": pointer,
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
            }],
        },
    }


class ConsumerOutputV2Tests(unittest.TestCase):
    def test_three_wired_candidates_fit_with_routes_and_a_cited_parent_read(self):
        card = _card()
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_consult_result_v2(
                {"status": "success", "canonical_query": {"issue": "workspace OCR add missing pages"}},
                projection_id="projection-12345678901234567890123456789012",
                workspace_root="/workspace/Auto-Toc",
            )
        encoded = json.dumps(result, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode("utf-8")), 3000)
        self.assertEqual(result["response_view"], "consumer_summary.v2")
        projection = result["projection"]
        self.assertEqual(len(projection["candidates"]), 3)
        self.assertTrue(projection["candidates"][0]["source"].endswith(":1000-1020"))
        self.assertIn("/workspace/Beta 2/Qt/pdf_workspace/experimental_shell.py", encoded)
        self.assertEqual(projection["candidates"][0]["missing_actions"], ["add"])
        self.assertEqual(projection["candidates"][2]["missing_actions"], ["add", "enqueue"])
        self.assertIn("experimental_shell.py:103", projection["flowchart"])
        self.assertIn(
            "/workspace/Beta 2/Qt/pdf_workspace/experimental_shell.py:1000-1020",
            projection["candidates"][0]["source"],
        )
        self.assertIn(
            "#1 _start_missing_ocr [1000-1020]",
            projection["flowchart"],
        )
        self.assertEqual(projection["candidates"][0]["sha256_prefix"], "1" * 16)
        self.assertEqual(projection["shared_evidence"]["physical"], "verified_current")
        self.assertEqual(projection["shared_evidence"]["runtime"], "unknown")
        self.assertNotIn("history", projection["shared_evidence"])
        self.assertTrue(all(
            candidate["evidence"]["history"] == "unknown"
            for candidate in projection["candidates"]
        ))
        self.assertIn("Shared evidence applies to every candidate", projection["evidence_scope"])
        self.assertEqual(projection["score_semantics"], "comparative_not_probability")
        self.assertEqual(projection["producer_currentness"], "producer_revision_mismatch")
        self.assertEqual(projection["history"]["candidate_linkage"], "not_established")
        self.assertEqual(projection["additional_route_count"], 3)
        read = projection["recommended_chat_reads"][0]
        self.assertEqual(read["candidate_linkage"], "unbound")
        self.assertEqual(projection["history"]["causality"], "not_established")
        self.assertEqual(read["source"]["text_sha256"], "a" * 64)
        self.assertNotIn("related_progress_notes", projection)
        self.assertEqual(projection["progress_notes_omitted"], 1)
        self.assertNotIn("candidate_page", projection)

    def test_v2_keeps_unbound_progress_note_only_with_shared_subject_and_action(self):
        card = _card()
        candidate = card["candidates"][0]
        card["candidates"] = [candidate]
        card["candidate_routes"] = {
            candidate["candidate_id"]: card["candidate_routes"][candidate["candidate_id"]][:1]
        }
        card["candidate_coverage"] = {"total": 1, "returned": 1, "advisory": 0, "omitted": 0}
        note = card["history_evidence"]["progress_notes"][0]
        note["summary"] = "Added missing page OCR queue handling in workspace mode."
        query = "add missing page OCR queue handling"
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_consult_result_v2(
                {"status": "success", "canonical_query": {"issue": query}},
                projection_id="projection-relevant-progress-note",
                workspace_root="/workspace/Auto-Toc",
            )
        projection = result["projection"]
        read = projection["related_progress_notes"][0]
        self.assertEqual(read["summary"], note["summary"])
        self.assertEqual(read["candidate_binding"], "unbound")
        self.assertEqual(read["outcome"], "not_classified")
        self.assertEqual(read["causality"], "not_established")
        self.assertEqual(read["source"]["event_id"], "progress-event-1")
        self.assertEqual(read["source"]["text_sha256"], "b" * 64)
        self.assertEqual(
            read["source"]["pointer_basis"],
            "history_artifact_event_id_not_native_chat_message_id",
        )

    def test_v2_omits_unrelated_notes_progress_but_keeps_audit_state(self):
        card = _card()
        card["history_evidence"]["progress_notes"][0]["summary"] = (
            "Implemented the first Notes stacking issue locally: durable cross-type "
            "card order in the live NotePage, unified hit testing and painting, "
            "drag-to-front with undo/redo and save/reopen. Focused card suites: 35 passed."
        )
        query = "The HighlightNavigationRail appears in the wrong place after changing a selection."
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_consult_result_v2(
                {"status": "success", "canonical_query": {"issue": query}},
                projection_id="projection-unrelated-progress-note",
                workspace_root="/workspace/Auto-Toc",
            )
        projection = result["projection"]
        self.assertNotIn("related_progress_notes", projection)
        self.assertEqual(projection["progress_notes_omitted"], 1)
        self.assertEqual(projection["history"]["progress_note_state"], "available")

    def test_v2_includes_explicitly_candidate_bound_progress_note(self):
        card = _card()
        candidate = card["candidates"][0]
        card["candidates"] = [candidate]
        card["candidate_routes"] = {
            candidate["candidate_id"]: card["candidate_routes"][candidate["candidate_id"]][:1]
        }
        card["candidate_coverage"] = {"total": 1, "returned": 1, "advisory": 0, "omitted": 0}
        note = card["history_evidence"]["progress_notes"][0]
        note["candidate_binding"] = "exact_object_ids_present"
        note["candidate_ids"] = [card["candidates"][0]["candidate_id"]]
        note["summary"] = "Unrelated Notes card stacking progress record."
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_consult_result_v2(
                {"status": "success", "canonical_query": {
                    "issue": "The HighlightNavigationRail appears in the wrong place after changing a selection."
                }},
                projection_id="projection-bound-progress-note",
                workspace_root="/workspace/Auto-Toc",
            )
        read = result["projection"]["related_progress_notes"][0]
        self.assertEqual(read["candidate_binding"], "exact_object_ids_present")
        self.assertEqual(read["source"]["event_id"], "progress-event-1")

    def test_over_budget_projection_keeps_flowchart_and_reports_trimmed_candidates(self):
        card = _card()
        segments = [f"section_{index}_" + "x" * 75 for index in range(7)]
        relative = "/".join(segments + ["ocr_module.py"])
        for row in card["candidates"]:
            candidate_id = row["candidate_id"]
            row["source"]["absolute_path"] = f"/workspace/Beta 2/{relative}"
            for route in card["candidate_routes"][candidate_id]:
                for node in route["nodes"]:
                    node["path"] = f"/workspace/Beta 2/{relative}"
                route["edges"][0]["callsite"] = (
                    f"/workspace/Beta 2/{relative}:123"
                )
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            result = compact_consult_result_v2(
                {"status": "success", "canonical_query": {"issue": "OCR " * 80}},
                projection_id="projection-over-budget",
                workspace_root="/workspace/Auto-Toc",
            )
        encoded = json.dumps(result, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode("utf-8")), 3000)
        projection = result["projection"]
        self.assertIn("flowchart", projection)
        self.assertNotIn("flowchart_detail", projection)
        self.assertLess(len(projection["candidates"]), 3)
        self.assertGreater(projection["candidate_coverage"]["omitted"], 0)
        self.assertIn("recommended_chat_reads", projection)
        self.assertNotIn("recommended_chat_reads_omitted", projection)
        self.assertEqual(
            projection["additional_route_count"],
            len(projection["candidates"]),
        )
        self.assertLessEqual(len(projection["query"]), 160)
        self.assertIn("/workspace/Beta 2/", projection["candidates"][0]["source"])
        self.assertIn("ocr_module.py:123", projection["flowchart"])
        self.assertNotIn("c3[", projection["flowchart"])

    def test_candidates_without_a_cited_route_are_not_recommended(self):
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=_card(unwired=True)):
            result = compact_consult_result_v2({"status": "partial"}, projection_id="p")
        candidates = result["projection"]["candidates"]
        self.assertEqual([item["symbol"] for item in candidates], ["_start_missing_ocr", "_filter_missing_pages"])
        self.assertGreaterEqual(result["projection"]["candidate_coverage"]["omitted"], 1)

    def test_dispatch_keeps_current_runtime_confirmation_candidate_bound(self):
        source = (
            "class NotesPanel:\n"
            "    def on_refresh(self):\n"
            "        return self.refresh_notes()\n"
            "    def refresh_notes(self):\n"
            "        return 'ready'\n"
        )
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "notes.py").write_text(source, encoding="utf-8")
            artifact_dir = root / ".pecs"
            (artifact_dir / "continuity").mkdir(parents=True)
            graph = build_static_workspace_graph_data(str(root), {"notes.py": source.encode()})
            locality = graph.runtime_locality_payload
            target = next(node for node, row in locality.items() if row.get("method") == "refresh_notes")
            caller = next(node for node, row in locality.items() if row.get("method") == "on_refresh")
            (artifact_dir / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
            (artifact_dir / "topology_compact.json").write_text(json.dumps({
                "entrypoints": [caller], "edges": graph.runtime_topology_edges,
                "workspace_metadata": {"workspace_root": str(root)},
            }), encoding="utf-8")
            now = datetime.now(timezone.utc)
            observation = {
                "file": "notes.py", "node_id": target, "workspace_root": str(root),
                "domain": "application_runtime", "confirmed": True,
                "source_sha256": locality[target]["source_sha256"],
                "observed_at": (now - timedelta(seconds=10)).isoformat(),
                "valid_until": (now + timedelta(minutes=10)).isoformat(),
            }
            cases = (
                ("absent", [], "unknown", 0),
                ("current", [observation], "confirmed", 3),
                ("wrong candidate", [{**observation, "node_id": caller}], "other_candidate", 0),
                ("expired", [dict(observation, valid_until=(now - timedelta(seconds=2)).isoformat())], "expired", 0),
            )
            baseline_score = None
            for label, records, expected_state, score_delta in cases:
                with self.subTest(label=label):
                    (artifact_dir / "continuity" / "active_topology.json").write_text(
                        json.dumps({"runtime_evidence": records}), encoding="utf-8",
                    )
                    response = _dispatch({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "pecs_consult", "arguments": {
                            "query": "refresh notes", "profile": "small", "strict_no_write": True,
                            "response_view": "consumer_summary.v2",
                        }},
                    }, PECSServiceFacade(str(root)))
                    result = response["result"]
                    self.assertFalse(result.get("isError", False))
                    payload = result["content"][0]["text"]
                    self.assertLessEqual(len(payload.encode("utf-8")), 3000)
                    projection = json.loads(payload)["projection"]
                    candidate = next(row for row in projection["candidates"]
                                     if row["symbol"] == "NotesPanel.refresh_notes")
                    runtime = candidate["evidence"].get(
                        "runtime", projection["shared_evidence"].get("runtime"),
                    )
                    self.assertEqual(runtime, expected_state)
                    self.assertIn("notes.py:3", projection["flowchart"])
                    if label == "absent":
                        baseline_score = candidate["score"]
                    self.assertEqual(candidate["score"], baseline_score + score_delta)

    def test_dispatch_exposes_v2_without_changing_v1_default(self):
        facade = PECSServiceFacade("/tmp")
        with patch.object(PECSServiceFacade, "consult", return_value={
            "status": "success", "projection_id": "projection-test",
            "canonical_query": {"issue": "OCR"},
        }), patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=_card()), \
                patch.object(facade, "_remember_projection_response_view") as remember_view:
            response = _dispatch({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "pecs_consult", "arguments": {
                    "query": "OCR", "strict_no_write": True,
                    "response_view": "consumer_summary.v2",
                }},
            }, facade)
        body = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(body["response_view"], "consumer_summary.v2")
        self.assertEqual(len(body["projection"]["candidates"]), 3)
        remember_view.assert_called_once_with("projection-test", "locality_card.v3")


if __name__ == "__main__":
    unittest.main()
