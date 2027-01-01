"""Disposable acceptance harness for nested-child MCP source evidence.

Run only after the parent confirms a stable source snapshot. This harness creates
all workspaces under TemporaryDirectory and routes consultations through the
public MCP JSON-RPC tools/call contract with STRICT_NO_WRITE enabled.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from integrations.pecs_mcp_server import _dispatch
from integrations.pecs_service_facade import PECSServiceFacade
from integrations.consumer_output import MAX_CONSUMER_RESPONSE_BYTES

QUERY = "MainWindow.open_pdf_viewer creates PdfViewer and calls PdfViewer.load_pdf"
ACTIVE_WRAPPER = "zz_active/controller.py"
ACTIVE_VIEWER = "zz_active/pdf_viewer.py"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mcp(facade: PECSServiceFacade, name: str, arguments: dict) -> dict:
    """Call only the existing MCP JSON-RPC tools/call surface."""
    response = _dispatch({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, facade)
    if not isinstance(response, dict) or "error" in response:
        raise AssertionError(f"MCP {name} failed: {response!r}")
    result = response.get("result")
    if not isinstance(result, dict):
        raise AssertionError(f"MCP {name} omitted result: {response!r}")
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        raise AssertionError(f"MCP {name} omitted text content: {result!r}")
    raw = content[0].get("text", "")
    if result.get("isError"):
        return {"_mcp_error": str(raw)}
    return json.loads(raw)


def _history_fixture(enabled: bool) -> dict:
    if not enabled:
        return {
            "evidence_class": "historical_conversation",
            "source_state": "unavailable",
            "indexed_thread_count": 0,
            "indexed_message_count": 0,
            "matched_message_count": 0,
            "events": [],
        }
    text = "Beta 2 is the isolated test branch for the PDF viewer experiment."
    return {
        "evidence_class": "historical_conversation",
        "source_state": "ingested",
        "indexed_thread_count": 1,
        "indexed_message_count": 1,
        "matched_message_count": 1,
        "events": [{
            "thread_id": "fixture-thread",
            "turn_id": "fixture-turn",
            "message_id": "fixture-parent-message",
            "text_sha256": _sha(text.encode("utf-8")),
            "role": "user",
            "text": text,
        }],
    }


def _adapter_fixture() -> Mock:
    adapter = Mock()
    adapter.build_projection_safe.return_value = {
        "schema": "pecs_lite.runtime_projection.locality_authority.v3",
        "status": "failed",
        "validation_state": "integrity_failed",
        "validated_confidence": 0.0,
        "locality_assessment": {
            "state": "insufficient_locality",
            "best_relevance_score": 0.0,
            "threshold": 0.7,
        },
        "runtime_targets": [],
        "source_candidates": [],
        "advisory_localities": [],
    }
    return adapter


def _controller_source() -> str:
    return (
        "from pdf_viewer import PdfViewer\n"
        "class MainWindow:\n"
        "    def __init__(self):\n"
        "        self.viewer = PdfViewer()\n"
        "    def open_pdf_viewer(self):\n"
        "        self.viewer.load_pdf()\n"
        "    def dispatch_pdf_viewer(self):\n"
        "        self.open_pdf_viewer()\n"
    )


def _viewer_source() -> str:
    return (
        "class PdfViewer:\n"
        "    def load_pdf(self):\n"
        "        return True\n"
    )


def _write_fixture(parent: Path, backup_count: int = 14) -> Path:
    child = parent / "Beta 2"
    (child / "zz_active").mkdir(parents=True)
    (child / ACTIVE_WRAPPER).write_text(_controller_source(), encoding="utf-8")
    (child / ACTIVE_VIEWER).write_text(_viewer_source(), encoding="utf-8")
    for number in range(backup_count):
        backup = child / "copies" / f"copy_{number:02d}"
        backup.mkdir(parents=True)
        # Same named physical copy, but its dynamic receiver has no statically
        # resolvable incoming route. It should remain a backup candidate.
        (backup / "controller.py").write_text(
            "class MainWindow:\n"
            "    def open_pdf_viewer(self):\n"
            "        viewer = resolve_dynamic_pdf_viewer()\n"
            "        viewer.load_pdf()\n",
            encoding="utf-8",
        )
        (backup / "pdf_viewer.py").write_text(_viewer_source(), encoding="utf-8")
    # Parent-only wiring must never become child evidence.
    (parent / "parent_only.py").write_text(
        "class MainWindow:\n"
        "    def open_pdf_viewer(self):\n"
        "        return PdfViewer().load_pdf()\n",
        encoding="utf-8",
    )
    return child


def _consult(parent: Path, child: Path, with_history: bool) -> tuple[PECSServiceFacade, dict, dict]:
    facade = PECSServiceFacade(str(parent))
    facade.history_audit = Mock(return_value=_history_fixture(with_history))
    adapter = _adapter_fixture()
    with patch.object(facade, "_resolve_adapter", return_value=adapter):
        compact = _mcp(facade, "pecs_consult", {
            "query": QUERY,
            "profile": "small",
            "source_workspace_root": str(child),
            "strict_no_write": True,
        })
    full = _mcp(facade, "pecs_projection", {
        "projection_id": compact["projection_id"],
    })
    return facade, compact, full


def _manifest_item(full: dict, relative_file: str, method: str) -> dict:
    rows = full.get("source_candidate_manifest")
    if not isinstance(rows, list):
        raise AssertionError("full projection omitted source_candidate_manifest")
    found = [row for row in rows if (
        row.get("file") == relative_file
        and row.get("probable_method") == method
    )]
    if not found:
        raise AssertionError(f"manifest omitted {relative_file}:{method}")
    return found[0]


def _candidate_detail(facade: PECSServiceFacade, projection_id: str, candidate_id: str) -> dict:
    result = _mcp(facade, "pecs_projection", {
        "projection_id": projection_id,
        "candidate_id": candidate_id,
    })
    if "_mcp_error" in result:
        raise AssertionError(f"candidate detail failed: {result['_mcp_error']}")
    return result


def _wiring_fingerprint(candidate: dict) -> tuple:
    """Compare routes across independent temporary roots without path leakage."""
    evidence = candidate.get("candidate_bound_evidence", {})
    wiring = evidence.get("candidate_wiring", {})
    rows = []
    path_rows = list(wiring.get("paths", []))
    fallback = wiring.get("incoming_edge_fallback", {})
    path_rows.extend(fallback.get("paths", []) if isinstance(fallback, dict) else [])
    for path in path_rows:
        nodes = tuple((
            node.get("source_relative_path"),
            node.get("source_range"),
            node.get("current_source_sha256"),
            node.get("source_currentness"),
        ) for node in path.get("nodes", []))
        edges = tuple((
            edge.get("edge_type"),
            edge.get("direction"),
            edge.get("callsite_line"),
            (edge.get("metadata") or {}).get("callsite_file"),
            (edge.get("metadata") or {}).get("derivation"),
            (edge.get("metadata") or {}).get("runtime_observation"),
        ) for edge in path.get("edges", []))
        rows.append((path.get("route_direction"), path.get("runtime_observation"), nodes, edges))
    return tuple(rows)


class NestedChildAcceptanceTests(unittest.TestCase):
    def _run_fixture(self, with_history: bool) -> dict:
        temp = tempfile.TemporaryDirectory(prefix="pecs-nested-child-acceptance-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        parent = root / "service"
        parent.mkdir()
        child = _write_fixture(parent)
        self.assertFalse((child / ".pecs").exists())
        self.assertFalse((parent / ".pecs").exists())

        facade, compact, full = _consult(parent, child, with_history)
        projection_id = compact["projection_id"]
        scope = full["workspace_evidence_scope"]
        self.assertEqual(scope["relationship"], "nested_child")
        self.assertEqual(scope["child_code"]["index"]["state"], "missing")
        self.assertEqual(scope["child_code"]["source_scan"]["parent_graph_used"], False)
        self.assertEqual(scope["child_code"]["source_scan"]["persisted"], False)
        self.assertEqual(
            scope["parent_history"]["association"],
            "query-matched conversation only; no child-code link",
        )
        self.assertEqual(scope["cross_workspace_code_link"], "not_established")
        self.assertFalse((child / ".pecs").exists())
        self.assertFalse((parent / ".pecs").exists())

        manifest = full["source_candidate_manifest"]
        summary = full["source_candidate_manifest_summary"]
        self.assertGreater(summary["total"], 12)
        self.assertEqual(summary["materialized"], 12)
        self.assertGreater(summary["deferred_unvalidated"], 0)
        self.assertEqual(len({row["candidate_id"] for row in manifest}), len(manifest))
        self.assertTrue(all(row["materialization_state"] == "unvalidated_deferred" for row in manifest))
        self.assertTrue(all(row["recommendation"] is False for row in manifest))
        self.assertTrue(any(row["file"].startswith("copies/") for row in manifest))
        self.assertTrue(any(row["file"] == ACTIVE_WRAPPER for row in manifest))

        active = _manifest_item(full, ACTIVE_VIEWER, "load_pdf")
        active_id = active["candidate_id"]
        materialized = full.get("nested_source_candidates", [])
        active_rows = [row for row in materialized if row.get("candidate_id") == active_id]
        self.assertEqual(len(active_rows), 1, "late wired active method must survive the first bounded page")
        self.assertTrue(active["same_scope_graph_support"])
        backup_rows = [row for row in materialized if (
            row.get("file", "").startswith("backups/")
            and row.get("probable_method") == "open_pdf_viewer"
        )]
        if backup_rows:
            self.assertLess(
                materialized.index(active_rows[0]),
                min(materialized.index(row) for row in backup_rows),
                "current directed wiring should rank the late active wrapper above generic backup copies",
            )

        active_detail = _candidate_detail(facade, projection_id, active_id)
        self.assertTrue(active_detail["selection"]["fresh_materialization"])
        candidate = active_detail["candidate"]
        cbe = candidate["candidate_bound_evidence"]
        wiring = cbe["candidate_wiring"]
        paths = list(wiring.get("paths", []))
        fallback = wiring.get("incoming_edge_fallback", {})
        paths.extend(fallback.get("paths", []) if isinstance(fallback, dict) else [])
        path = next(
            row for row in paths
            if any(
                edge.get("metadata", {}).get("derivation")
                == "ast_unique_instance_member_method_call"
                and edge.get("metadata", {}).get("callsite_file") == ACTIVE_WRAPPER
                for edge in row.get("edges", [])
            )
        )
        self.assertEqual(path["route_direction"], "source_to_candidate")
        self.assertEqual(path["runtime_observation"], "unknown")
        nodes = path["nodes"]
        self.assertGreaterEqual(len(nodes), 2)
        self.assertLessEqual(len(nodes), 4)
        for node in nodes:
            self.assertEqual(node["workspace_root"], str(child.resolve()))
            self.assertTrue(node["source_range"]["start"] > 0)
            self.assertTrue(node["source_range"]["end"] >= node["source_range"]["start"])
            self.assertEqual(node["current_source_sha256"], node["graph_source_sha256"])
            self.assertEqual(len(node["current_source_sha256"]), 64)
            self.assertEqual(node["source_currentness"], "verified_current_graph_source")
        edge = next(
            row for row in path["edges"]
            if row.get("metadata", {}).get("derivation")
            == "ast_unique_instance_member_method_call"
        )
        self.assertEqual(edge["edge_type"], "method_call")
        self.assertEqual(edge["direction"], "directed")
        self.assertEqual(edge["metadata"]["runtime_observation"], "unknown")
        self.assertEqual(edge["metadata"]["callsite_file"], ACTIVE_WRAPPER)
        self.assertEqual(edge["metadata"]["derivation"], "ast_unique_instance_member_method_call")
        self.assertGreater(edge["callsite_line"], 0)
        self.assertTrue(all(not node["source_file"].startswith("../") for node in nodes))

        # Separately retrieve actual class construction and method-call edges.
        class_row = next(row for row in manifest if (
            row.get("file") == ACTIVE_VIEWER and row.get("probable_class") == "PdfViewer"
            and not row.get("probable_method")
        ))
        class_detail = _candidate_detail(facade, projection_id, class_row["candidate_id"])
        class_wiring = class_detail["candidate"]["candidate_bound_evidence"]["candidate_wiring"]
        class_paths = list(class_wiring.get("paths", [])) + class_wiring.get("incoming_edge_fallback", {}).get("paths", [])
        self.assertTrue(any(
            item["edges"][0]["metadata"]["derivation"] == "ast_constructor_call"
            and item["edges"][0]["metadata"]["callsite_file"] == ACTIVE_WRAPPER
            for item in class_paths
        ))
        method_row = next(row for row in manifest if (
            row.get("file") == ACTIVE_VIEWER and row.get("probable_method") == "load_pdf"
        ))
        method_detail = _candidate_detail(facade, projection_id, method_row["candidate_id"])
        method_wiring = method_detail["candidate"]["candidate_bound_evidence"]["candidate_wiring"]
        method_paths = list(method_wiring.get("paths", [])) + method_wiring.get("incoming_edge_fallback", {}).get("paths", [])
        self.assertTrue(any(
            any(
                edge.get("metadata", {}).get("derivation")
                == "ast_unique_instance_member_method_call"
                and edge.get("metadata", {}).get("callsite_file") == ACTIVE_WRAPPER
                for edge in item.get("edges", [])
            )
            for item in method_paths
        ))

        page = _mcp(facade, "pecs_projection", {
            "projection_id": projection_id,
            "candidate_offset": 12,
            "candidate_limit": 3,
        })
        self.assertTrue(page["selection"]["fresh_materialization"])
        self.assertEqual(page["total_candidates"], summary["total"])
        self.assertLessEqual(len(page["candidates"]), 3)
        self.assertEqual(page["materialization_summary"]["history_scope"],
                         "parent_history_separate_no_child_candidate_link_inferred")
        self.assertGreater(page["materialization_summary"]["deferred_unvalidated"], 0)
        for row in page["candidates"]:
            self.assertIn(row["integrity"], {"pass", "fail", "unknown"})
            if row["integrity"] == "pass":
                self.assertEqual(row["materialization_state"], "verified_current_source")

        # The parent source exists in scope, but it must not appear as child graph
        # evidence or as a child candidate's historical proof.
        self.assertTrue(all(
            node["workspace_root"] == str(child.resolve())
            for item in [candidate]
            for route in (list(item["candidate_bound_evidence"]["candidate_wiring"].get("paths", [])) + item["candidate_bound_evidence"]["candidate_wiring"].get("incoming_edge_fallback", {}).get("paths", []))
            for node in route["nodes"]
        ))
        historical = candidate["candidate_bound_evidence"]["historical_evidence"]
        self.assertEqual(historical["state"], "unknown")
        self.assertEqual(historical["records"], [])
        self.assertEqual(historical["episodes"], [])
        self.assertFalse((child / ".pecs").exists())
        self.assertFalse((parent / ".pecs").exists())
        return {
            "score": active_rows[0].get("evidence_score", {}).get("value"),
            "active_id": active_id,
            "active_file": active_rows[0]["file"],
            "manifest_total": summary["total"],
            "source_hash": active.get("source_sha256"),
            "facade": facade,
            "parent": parent,
            "child": child,
            "projection_id": projection_id,
            "active_detail": candidate,
            "manifest": manifest,
        }

    def test_default_consumer_summary_keeps_cited_unbound_parent_history(self):
        with tempfile.TemporaryDirectory(prefix="pecs-parent-history-summary-") as temp_dir:
            parent = Path(temp_dir).resolve()
            parent.mkdir(parents=True, exist_ok=True)
            child = _write_fixture(parent, backup_count=0)
            facade = PECSServiceFacade(str(parent))
            history_events = [{
                "thread_id": "parent-thread",
                "turn_id": f"turn-{index}",
                "message_id": f"parent-message-{index}",
                "text_sha256": _sha(f"parent message {index}".encode()),
                "role": "user",
                "text": "Prior decision report; not linked to Beta 2 source.",
            } for index in range(3)]
            facade.history_audit = Mock(return_value={
                "evidence_class": "historical_conversation",
                "source_state": "ingested",
                "indexed_thread_count": 1,
                "indexed_message_count": 3,
                "matched_message_count": 3,
                "events": history_events,
            })
            reports = [{
                "episode_id": f"parent-episode-{index}",
                "reported_outcome": "architectural_constraint",
                "query_similarity": 0.9 - index / 100,
                "candidate_binding": "unbound",
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
                "reaction_signals": [{
                    "type": "architectural_constraint",
                    "basis": "source_reported",
                }],
                "source_pointers": [{
                    "role": "user",
                    "thread_id": "parent-thread",
                    "turn_id": f"turn-{index}",
                    "message_id": f"parent-message-{index}",
                    "text_sha256": _sha(f"parent message {index}".encode()),
                }],
            } for index in range(3)]
            with patch.object(
                facade, "_parent_history_decision_reports",
                return_value={"episode_count": 3, "qualifying_report_count": 3,
                              "reports": reports},
            ), patch.object(facade, "_resolve_adapter", return_value=_adapter_fixture()):
                compact = _mcp(facade, "pecs_consult", {
                    "query": QUERY,
                    "profile": "small",
                    "source_workspace_root": str(child),
                    "strict_no_write": True,
                })

            self.assertEqual(compact["response_view"], "consumer_summary.v1")
            self.assertLessEqual(
                len(json.dumps(
                    compact, ensure_ascii=True, separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")),
                MAX_CONSUMER_RESPONSE_BYTES,
            )
            self.assertEqual(compact["history"], "ingested")
            full = _mcp(facade, "pecs_projection", {
                "projection_id": compact["projection_id"],
            })
            full_card = PECSServiceFacade.compact_locality_card_v3(
                full, compact["projection_id"], str(parent),
                include_history_cues=True,
            )
            if full_card.get("candidates"):
                self.assertTrue(compact.get("candidates"))
                self.assertEqual(
                    compact["candidates"][0]["candidate_id"],
                    full_card["candidates"][0]["candidate_id"],
                )
            opt_v1 = PECSServiceFacade.compact_locality_card_v1(
                full, compact["projection_id"], include_history_cues=True
            )
            opt_v2 = PECSServiceFacade.compact_locality_card_v2(
                full, compact["projection_id"], include_history_cues=True
            )
            self.assertEqual(
                opt_v1["workspace_evidence_scope"]["parent_history"]["decision_history"]["reports_shown"],
                3,
                repr(opt_v1.get("workspace_evidence_scope", {}).get("parent_history")),
            )
            self.assertEqual(
                len(opt_v2["history_evidence"]["cues"]), 2,
                repr({
                    "reports": opt_v1["workspace_evidence_scope"]["parent_history"]["decision_history"]["reports"],
                    "cues": opt_v2["history_evidence"].get("cues"),
                }),
            )
            self.assertTrue(all(
                cue.get("source_role") == "user"
                and cue.get("source_pointer", {}).get("message_id")
                for cue in opt_v2["history_evidence"]["cues"]
            ), repr(opt_v2["history_evidence"]["cues"]))
            self.assertEqual(
                compact.get("history_scope"), "parent_workspace",
                repr({key: compact.get(key) for key in (
                    "history", "history_linkage", "history_cues",
                    "history_cues_omitted_count", "history_scope",
                    "history_child_candidate_linkage",
                )}),
            )
            self.assertEqual(compact["history_child_candidate_linkage"], "not_established")
            self.assertEqual(
                compact["workspace_scope"]["source_workspace"], str(child)
            )
            self.assertEqual(
                compact["workspace_scope"]["source_role"],
                "possible_beta_or_test_child",
            )
            self.assertEqual(
                compact["workspace_scope"]["role_basis"],
                "workspace_path_label_only",
            )
            self.assertGreaterEqual(len(compact["history_cues"]), 1)
            self.assertLessEqual(len(compact["history_cues"]), 2)
            self.assertEqual(
                compact["history_cues_omitted_count"],
                3 - len(compact["history_cues"]),
            )
            for cue in compact["history_cues"]:
                self.assertEqual(cue["source_scope"], "parent_workspace")
                self.assertEqual(cue["source_role"], "user")
                self.assertEqual(cue["candidate_linkage"], "unbound")
                self.assertEqual(cue["child_candidate_linkage"], "not_established")
                self.assertTrue(cue["source_pointer"]["message_id"].startswith("parent-message-"))
                self.assertEqual(cue["candidate_ids"], [])
                self.assertEqual(cue["inferred_candidate_ids"], [])

            legacy = PECSServiceFacade.compact_locality_card_v1(
                full, compact["projection_id"]
            )
            legacy_parent = legacy["workspace_evidence_scope"]["parent_history"]
            self.assertEqual(legacy_parent["decision_history"]["reports_shown"], 1)
            self.assertNotIn("source_state", legacy_parent)

    def test_invalid_child_index_uses_current_child_source_without_parent_graph(self):
        with tempfile.TemporaryDirectory(prefix="pecs-invalid-child-") as directory:
            parent = Path(directory)
            child = _write_fixture(parent)
            with patch.object(PECSServiceFacade, "_source_index_summary", return_value={"state": "invalid"}):
                _, _, full = _consult(parent, child, with_history=True)

            scope = full["workspace_evidence_scope"]
            self.assertEqual(scope["child_code"]["index"]["state"], "invalid")
            self.assertFalse(scope["child_code"]["source_scan"]["parent_graph_used"])
            self.assertFalse(scope["child_code"]["source_scan"]["persisted"])
            self.assertEqual(full["validation_state"], "source_scan_fallback_not_validated")
            self.assertTrue(full["source_candidate_manifest"])
            self.assertEqual(scope["parent_history"]["source_state"], "ingested")
            self.assertFalse((child / ".pecs").exists())
            card = PECSServiceFacade.compact_locality_card_v3(
                full, "fixture", include_verified_routes=True,
            )
            viewer = next(
                row for row in card["candidates"]
                if row["source"]["absolute_path"] == str((child / ACTIVE_VIEWER).resolve())
                and row["symbol"] == "PdfViewer.load_pdf"
            )
            self.assertIn(viewer["candidate_id"], card["candidate_routes"])
            self.assertEqual(viewer["evidence"]["runtime"], "unknown")

    def test_nested_child_graph_paging_and_parent_history_separation(self):
        with_history = self._run_fixture(with_history=True)
        without_history = self._run_fixture(with_history=False)
        self.assertEqual(with_history["active_file"], ACTIVE_VIEWER)
        self.assertEqual(with_history["manifest_total"], without_history["manifest_total"])
        self.assertEqual(with_history["score"], without_history["score"],
                         "parent history presence must not boost or penalize child source evidence")
        self.assertEqual(_wiring_fingerprint(with_history["active_detail"]),
                         _wiring_fingerprint(without_history["active_detail"]))

    def test_stale_child_source_is_rejected_or_refreshed(self):
        result = self._run_fixture(with_history=False)
        child = result["child"]
        path = child / ACTIVE_VIEWER
        old_hash = result["source_hash"]
        old_source = path.read_text(encoding="utf-8")
        path.write_text("# manual edit after consultation\n" + old_source, encoding="utf-8")
        detail = _mcp(result["facade"], "pecs_projection", {
            "projection_id": result["projection_id"],
            "candidate_id": result["active_id"],
        })
        if "_mcp_error" in detail:
            self.assertIn("stale or missing", detail["_mcp_error"])
        else:
            fresh = detail["candidate"]
            current_hash = _sha(path.read_bytes())
            self.assertEqual(fresh["integrity"], "fail")
            self.assertEqual(fresh["materialization_state"], "stale_or_rejected")
            self.assertEqual(fresh["line_range_currentness_at_retrieval"], "stale_source_changed_since_consultation")
            self.assertIsNone(fresh["current_line_range"])
            self.assertEqual(fresh["source_sha256"], old_hash)
            self.assertEqual(fresh["current_source_sha256_at_retrieval"], current_hash)
            self.assertFalse(fresh.get("recommendation", False))
        self.assertFalse((child / ".pecs").exists())
        self.assertFalse((result["parent"] / ".pecs").exists())


    def test_unknown_child_candidate_id_remains_an_error(self):
        result = self._run_fixture(with_history=False)
        response = _mcp(result["facade"], "pecs_projection", {
            "projection_id": result["projection_id"],
            "candidate_id": "PECS_SOURCE_ID:unknown",
        })
        self.assertIn("_mcp_error", response)
        self.assertIn("Candidate not found in retained manifest", response["_mcp_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
