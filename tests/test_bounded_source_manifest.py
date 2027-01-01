from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.consumer_output import compact_consult_result
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_service_facade import PECSServiceFacade


def _row(index: int, root: str, *, wired: bool = False) -> dict:
    path = f"src/candidate_{index:05}.py"
    node_id = f"PECS_SOURCE_ID:{index:024x}"
    digest = hashlib.sha256(path.encode()).hexdigest()
    start = index + 2
    candidate = {
        "candidate_id": node_id,
        "node_id": node_id,
        "candidate_kind": "current_source",
        "authority_type": "advisory",
        "advisory": True,
        "source_match_type": "query_term_overlap",
        "source_sha256": digest,
        "source_index_sha256": digest,
        "file": path,
        "probable_file": path,
        "probable_class": "PdfViewer",
        "probable_method": "open_pdf_viewer" if wired else "open_viewer",
        "symbol_name": "PdfViewer.open_pdf_viewer" if wired else "PdfViewer.open_viewer",
        "node_type": "method",
        "line_range": {"start": start, "end": start + 2},
        "matched_query_terms": ["pdf", "viewer", "render", "pages"] if wired else ["pdf", "viewer"],
        "matched_file_terms": ["pdf"] if wired else [],
        "matched_class_terms": ["viewer"],
        "matched_function_terms": ["pdf", "viewer", "render", "pages"] if wired else ["viewer"],
        "matched_context": {"file": ["pdf"] if wired else [], "class": ["viewer"], "function": ["pdf", "viewer", "render", "pages"] if wired else ["viewer"]},
        "source_pointer": {
            "schema": "pecs.source_pointer.v1",
            "workspace_root": root,
            "file": path,
            "line_range": {"start": start, "end": start + 2},
            "node_id": node_id,
            "source_sha256": digest,
        },
    }
    if wired:
        candidate["exact_symbol_matches"] = ["open_pdf_viewer"]
    return candidate


def _callable_graph(source_candidate: dict, root: str, *, node_id: str | None = None) -> dict:
    """A current candidate-bound caller route with an actual directed call edge."""
    node_id = node_id or "PECS_ID:src.candidate_20274.PdfViewer.open_pdf_viewer"
    source_digest = hashlib.sha256(b"caller current source").hexdigest()
    target_digest = source_candidate["source_sha256"]
    target_range = source_candidate["line_range"]
    source_id = "PECS_ID:src.entry.open_viewer"
    nodes = [
        {
            "node_id": source_id, "workspace_root": root,
            "source_relative_path": "src/entry.py", "source_range": {"start": 1, "end": 20},
            "class_name": "Entry", "method_name": "open_viewer",
            "current_source_sha256": source_digest, "graph_source_sha256": source_digest,
            "source_currentness": "verified_current_graph_source",
        },
        {
            "node_id": node_id, "workspace_root": root,
            "source_relative_path": source_candidate["file"], "source_range": target_range,
            "class_name": source_candidate["probable_class"],
            "method_name": source_candidate["probable_method"],
            "current_source_sha256": target_digest, "graph_source_sha256": target_digest,
            "source_currentness": "verified_current_graph_source",
        },
    ]
    route = {
        "candidate_node_id": node_id, "producer_node_id": source_id,
        "route_direction": "source_to_candidate",
        "state": "available_static_possible_wiring", "runtime_observation": "unknown",
        "node_ids": [source_id, node_id], "nodes": nodes,
        "edges": [{
            "edge_id": "edge:entry-to-viewer", "edge_type": "method_call",
            "source_node_id": source_id, "target_node_id": node_id,
            "callsite_line": 10,
            "metadata": {
                "line": 10, "callsite_file": "src/entry.py",
                "callsite_source_sha256": source_digest,
                "source_sha256": source_digest, "target_sha256": target_digest,
                "derivation": "ast_call",
            },
        }],
    }
    graph = {
        "node_id": node_id, "file": source_candidate["file"],
        "probable_file": source_candidate["file"],
        "probable_class": source_candidate["probable_class"],
        "probable_method": source_candidate["probable_method"],
        "line_range": target_range, "projection_source_sha256": target_digest,
        "source_currentness": "observed_current_at_consultation",
        "source_pointer": {**source_candidate["source_pointer"], "workspace_root": root},
        "candidate_bound_evidence": {
            "source_provenance": {"source_objects": {
                node_id: {"source_range": target_range, "current_source_sha256": target_digest},
            }},
            "candidate_wiring": {
                "schema": "pecs.candidate_wiring.v1", "candidate_node_id": node_id,
                "runtime_observation": "unknown", "paths": [route],
            },
        },
    }
    return graph


class BoundedSourceManifestTests(unittest.TestCase):
    def test_recovery_page_retains_exact_current_graph_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = str(Path(directory).resolve())
            current = [_row(index, root, wired=True) for index in range(3)]
            copies = [_row(index, root, wired=True) for index in range(3, 27)]
            current_ids = {row["candidate_id"] for row in current}

            def verified_routes(row, _root, **_kwargs):
                return [{"edge_type": "method_call"}] if row["candidate_id"] in current_ids else []

            with patch.object(
                PECSLiteRuntimeAdapter, "_verified_callable_graph_paths",
                side_effect=verified_routes,
            ):
                initial, _, _ = PECSLiteRuntimeAdapter._source_manifest_boundary(
                    current + copies, [], "Compare open_pdf_viewer", root,
                )
                recovered, _, summary = PECSLiteRuntimeAdapter._source_manifest_boundary(
                    current + copies, [], "Compare open_pdf_viewer", root, recovery_offset=12,
                )

            initial_ids = {row["candidate_id"] for row in initial}
            recovered_ids = {row["candidate_id"] for row in recovered}
            self.assertTrue(current_ids <= initial_ids)
            self.assertEqual(recovered_ids & initial_ids, current_ids)
            self.assertEqual(len(recovered), 12)
            self.assertEqual(summary["materialization_offset"], 12)

    def test_manifest_reuses_same_row_locality_within_one_request(self):
        from pecs_query.evidence_contract import contained_relative_path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            candidate = _row(1, str(root))
            with patch(
                "pecs_query.evidence_contract.contained_relative_path",
                wraps=contained_relative_path,
            ) as contained:
                PECSLiteRuntimeAdapter._source_manifest_boundary(
                    [candidate], [], query="PDF viewer", workspace_root=str(root),
                )

            # One locality check plus one independent route identity check.
            self.assertEqual(contained.call_count, 2)

    def test_nested_card_prefers_compound_extractor_over_mode_check_helper(self):
        parent = {
            "symbol_name": "_extract_with_opencv_grid",
            "file": "auto_toc_camlt.py",
            "line_range": {"start": 976, "end": 2106},
            "source_pointer": {"source_sha256": "p" * 64},
            "matched_query_terms": ["extract", "grid", "opencv"],
            "matched_function_terms": ["extract", "grid", "opencv"],
            "matched_functional_actions": ["extraction"],
            "matched_functional_subjects": ["grid", "opencv"],
            "matched_context_dimensions": ["function"],
            "source_observed_call_count": 2,
            "source_observed_call_lines": [2387, 2893],
            "evidence_score": {"value": 8},
        }
        helper = {
            "symbol_name": "AutoTOCDialog._is_full_opencv_for_pages",
            "file": "Qt/auto_toc_dialog_rewrite.py",
            "line_range": {"start": 2578, "end": 2584},
            "source_pointer": {"source_sha256": "h" * 64},
            "matched_query_terms": ["detection", "opencv", "pages"],
            "matched_function_terms": ["opencv", "pages"],
            "matched_functional_actions": [],
            "matched_functional_subjects": ["opencv", "pages"],
            "matched_context_dimensions": ["function"],
            "source_observed_call_count": 1,
            "source_observed_call_lines": [6975],
            "evidence_score": {"value": 7},
        }
        card = PECSServiceFacade._nested_source_card(
            "graphical table detection OpenCV grid extraction for table of contents pages",
            Path("/workspace"), "child",
            [helper, parent],
            {"state": "available", "source_scan_truncated": False},
            {"source_state": "unknown", "returned_citation_count": 0},
        )
        self.assertLess(card.index("_extract_with_opencv_grid"), card.index("_is_full_opencv_for_pages"))

    def test_main_manifest_prioritizes_verified_sequence_transform_over_validator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "auto_toc_camlt.py").write_text(
                "def normalize_page_token(value):\n"
                "    return value.strip()\n"
                "\n"
                "def _extract_with_opencv_grid():\n"
                "    def _sanitize_page_token(page_val, prev_pages):\n"
                "        if prev_pages:\n"
                "            return f'{prev_pages[-1] + 1}-{page_val}', 'inferred'\n"
                "        return page_val, None\n"
                "    def _validate_page_sequence(page_val, prev_pages):\n"
                "        return page_val > prev_pages[-1]\n"
                "    return _sanitize_page_token('1-2', [])\n",
                encoding="utf-8",
            )
            query = (
                "In Auto-TOC, where does page-label normalization or inference "
                "use the surrounding Arabic-number sequence?"
            )
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=12,
            )
            selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                discovered, [], query, str(root), materialization_limit=1,
            )
            transform = next(
                row for row in manifest
                if row.get("probable_method") == "_sanitize_page_token"
            )
            validator = next(
                row for row in manifest
                if row.get("probable_method") == "_validate_page_sequence"
            )
            self.assertEqual(manifest[0]["candidate_id"], transform["candidate_id"])
            self.assertEqual(selected[0]["candidate_id"], transform["candidate_id"])
            self.assertEqual(
                selected[0]["source_behavior_evidence"]["effect"],
                "context_parameter_in_computed_return",
            )
            self.assertEqual(
                transform["source_behavior_evidence"]["runtime_execution"],
                "not_established",
            )
            self.assertEqual(validator["source_behavior_evidence"], {})

            def verified_path(candidate, _root, **_kwargs):
                if candidate.get("probable_method") == "_sanitize_page_token":
                    return [{"edge_type": "ast_local_function_call"}]
                return []

            with patch.object(
                PECSLiteRuntimeAdapter,
                "_verified_callable_graph_paths",
                side_effect=verified_path,
            ):
                recovery_selected, _recovery_manifest, recovery_counts = (
                    PECSLiteRuntimeAdapter._source_manifest_boundary(
                        discovered, [], query, str(root), recovery_offset=12,
                        materialization_limit=1,
                    )
                )
            self.assertEqual(recovery_counts["materialization_offset"], 12)
            self.assertEqual(
                recovery_selected[0]["probable_method"], "_sanitize_page_token"
            )

    def test_nested_manifest_ranks_source_supported_contextual_transform_over_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "auto_toc_camlt.py").write_text(
                "def normalize_page_token(value):\n"
                "    \"Normalize page-token punctuation.\"\n"
                "    return value.strip()\n"
                "\n"
                "def _extract_with_opencv_grid():\n"
                "    def _sanitize_page_token(page_val, prev_pages):\n"
                "        \"Fix a page range using the previous page sequence.\"\n"
                "        if prev_pages:\n"
                "            return f'{prev_pages[-1] + 1}-{page_val}', 'inferred'\n"
                "        return page_val, None\n"
                "    def _validate_page_sequence(page_val, prev_pages):\n"
                "        \"Validate the page number sequence.\"\n"
                "        return page_val > prev_pages[-1]\n"
                "    return _sanitize_page_token('1-2', [])\n",
                encoding="utf-8",
            )
            query = (
                "In Auto-TOC, where does page-label normalization or inference "
                "use the surrounding Arabic-number sequence?"
            )
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=12,
            )
            selected, manifest, _counts = PECSServiceFacade._nested_source_manifest_boundary(
                query, discovered, root, offset=0, limit=1,
            )
            transform = next(
                row for row in manifest
                if row.get("probable_method") == "_sanitize_page_token"
            )
            validator = next(
                row for row in manifest
                if row.get("probable_method") == "_validate_page_sequence"
            )
            normalizer = next(
                row for row in manifest
                if row.get("probable_method") == "normalize_page_token"
            )
            self.assertEqual(manifest[0]["candidate_id"], transform["candidate_id"])
            self.assertEqual(selected[0]["candidate_id"], transform["candidate_id"])
            self.assertEqual(
                transform["source_behavior_evidence"]["effect"],
                "context_parameter_in_computed_return",
            )
            self.assertEqual(
                transform["source_behavior_evidence"]["runtime_execution"],
                "not_established",
            )
            self.assertEqual(validator["source_behavior_evidence"], {})
            self.assertEqual(normalizer["source_behavior_evidence"], {})
            self.assertGreater(transform["source_observed_call_count"], 0)

    def test_nested_manifest_prioritizes_same_callable_page_mapping_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "mapping_ui.py").write_text(
                "class ManualPageMappingDialog:\n"
                "    def _copy_printed_values(self, printed_values):\n"
                "        self.page_values = list(printed_values)\n"
                "\n"
                "    def get_mapping(self):\n"
                "        return self.mapping\n"
                "\n"
                "class MainAppUI:\n"
                "    def _map_selected_bookmarks_to_current_page(self):\n"
                "        return self.current_page\n"
                "\n"
                "class PDFPagesEditorDialog:\n"
                "    def _copy_selected_pages(self):\n"
                "        return self.selected_pages\n",
                encoding="utf-8",
            )
            query = (
                "In Beta 2 table-of-contents correction, where does the user map "
                "printed page values to physical PDF pages, and which method "
                "returns the selected mappings?"
            )
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=20,
            )
            selected, manifest, _counts = (
                PECSServiceFacade._nested_source_manifest_boundary(
                    query, discovered, root, offset=0, limit=2,
                )
            )
            top_methods = [row.get("probable_method") for row in manifest[:2]]
            self.assertCountEqual(
                top_methods, ["_copy_printed_values", "get_mapping"]
            )
            self.assertEqual(
                {row.get("probable_method") for row in selected},
                {"_copy_printed_values", "get_mapping"},
            )
            for row in manifest:
                if row.get("probable_method") == "_copy_printed_values":
                    self.assertIn(
                        "printed page value mapping",
                        row["matched_contextual_requirements"],
                    )
                if row.get("probable_method") == "get_mapping":
                    self.assertIn(
                        "return selected page mappings",
                        row["matched_contextual_requirements"],
                    )

    def test_ready_index_manifest_reserves_explicit_page_mapping_callables(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "mapping_ui.py").write_text(
                "class ManualPageMappingDialog:\n"
                "    def _copy_printed_values(self, printed_values):\n"
                "        self.page_values = list(printed_values)\n"
                "\n"
                "    def get_mapping(self):\n"
                "        return self.mapping\n"
                "\n"
                "class MainAppUI:\n"
                "    def _map_selected_bookmarks_to_current_page(self):\n"
                "        return self.current_page\n"
                "\n"
                "class PDFPagesEditorDialog:\n"
                "    def _copy_selected_pages(self):\n"
                "        return self.selected_pages\n",
                encoding="utf-8",
            )
            query = (
                "In Beta 2, which callable copies the printed table-of-contents "
                "page values into physical PDF page mappings, and which callable "
                "returns the selected mapping?"
            )
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=20,
            )
            selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                discovered, [], query, str(root), materialization_limit=2,
            )
            expected = {"_copy_printed_values", "get_mapping"}
            self.assertEqual(
                {row.get("probable_method") for row in manifest[:2]}, expected
            )
            self.assertEqual(
                {row.get("probable_method") for row in selected}, expected
            )
            for row in manifest:
                if row.get("probable_method") in expected:
                    self.assertTrue(row.get("matched_contextual_requirements"))

    def test_ready_index_materializes_wired_graph_only_callable_for_query_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "mapping_ui.py"
            source.write_text(
                "class ManualPageMappingDialog:\n"
                "    def _copy_printed_values(self, printed_values):\n"
                "        self.page_values = list(printed_values)\n"
                "\n"
                "    def get_mapping(self):\n"
                "        return self.mapping\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            from runtime.workspace.source_symbol_index import _candidate_id

            copy_id = _candidate_id("mapping_ui.py", {
                "kind": "method", "name": "ManualPageMappingDialog._copy_printed_values",
                "line": 2,
            })
            mapping_id = _candidate_id("mapping_ui.py", {
                "kind": "method", "name": "ManualPageMappingDialog.get_mapping",
                "line": 5,
            })

            def row(node_id, method, start, end):
                span = {"start": start, "end": end}
                return {
                    "candidate_id": node_id, "node_id": node_id,
                    "candidate_kind": "current_source", "node_type": "method",
                    "file": "mapping_ui.py", "probable_file": "mapping_ui.py",
                    "probable_class": "ManualPageMappingDialog",
                    "probable_method": method,
                    "symbol_name": f"ManualPageMappingDialog.{method}",
                    "line_range": span, "source_sha256": digest,
                    "source_index_sha256": digest,
                    "projection_source_sha256": digest,
                    "source_pointer": {
                        "workspace_root": str(root), "file": "mapping_ui.py",
                        "line_range": span, "source_sha256": digest,
                    },
                    "matched_query_terms": ["mapping", "page", "printed"],
                    "matched_context": {"file": [], "class": ["mapping", "page"],
                                        "function": ["printed"]},
                }

            copy_source = row(copy_id, "_copy_printed_values", 2, 3)
            graph_mapping = row(mapping_id, "get_mapping", 5, 6)
            graph_mapping.pop("symbol_name")
            graph_mapping.pop("node_type")
            graph_mapping["source_currentness"] = "observed_current_at_consultation"
            graph_id = "PECS_ID:mapping_ui.ManualPageMappingDialog.get_mapping"
            graph_mapping["candidate_bound_evidence"] = {
                "current_source_preflight": {
                    "state": "verified_current_static_possible_wiring",
                    "scope": "nested_child", "workspace_root": str(root),
                    "source_sha256": digest,
                    "line_range": {"start": 5, "end": 6},
                },
                "static_graph_evidence": {
                    "state": "available_static_possible_wiring",
                    "workspace_root": str(root), "graph_node_id": graph_id,
                },
                "candidate_wiring": {
                    "candidate_node_id": graph_id,
                    "incoming_edge_fallback": {"paths": [{
                        "state": "available_static_possible_wiring",
                        "route_direction": "source_to_candidate",
                        "candidate_node_id": graph_id,
                        "path_target_node_id": graph_id,
                        "node_ids": ["PECS_ID:mapping_ui.open_dialog", graph_id],
                        "nodes": [
                            {"node_id": "PECS_ID:mapping_ui.open_dialog"},
                            {"node_id": graph_id},
                        ],
                        "edges": [{"edge_type": "method_call"}],
                    }]},
                },
            }
            query = (
                "In Beta 2, which callable copies the printed table-of-contents "
                "page values into physical PDF page mappings, and which callable "
                "returns the selected mapping?"
            )

            def verified_path(candidate, _root, **kwargs):
                return ([{"state": "available_static_possible_wiring"}]
                        if candidate.get("probable_method") == "get_mapping"
                        and kwargs.get("candidate_node_type_from_exact_join") is None
                        else [])

            with patch.object(
                PECSLiteRuntimeAdapter, "_verified_callable_graph_paths",
                side_effect=verified_path,
            ):
                selected, manifest, _counts = (
                    PECSLiteRuntimeAdapter._source_manifest_boundary(
                        [copy_source], [graph_mapping], query, str(root),
                        materialization_limit=2,
                    )
                )
            self.assertEqual(
                {item.get("probable_method") for item in selected},
                {"_copy_printed_values", "get_mapping"},
            )
            mapping_manifest = next(
                item for item in manifest
                if item.get("probable_method") == "get_mapping"
            )
            self.assertEqual(mapping_manifest["_manifest_origin"], "navigation_graph")
            self.assertTrue(mapping_manifest["same_scope_graph_support"])
            self.assertIn(
                "return selected page mappings",
                mapping_manifest["matched_contextual_requirements"],
            )
            mapping_candidate = next(
                item for item in selected
                if item.get("probable_method") == "get_mapping"
            )
            self.assertIn(
                "return selected page mappings",
                mapping_candidate["matched_contextual_requirements"],
            )

    def test_ready_index_materializes_page_mapping_write_and_navigation_callables(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "enhanced_auto_toc_UI_v2.py").write_text(
                "class ManualPageMappingDialog:\n"
                "    def get_mapping(self):\n"
                "        return self.mapping\n"
                "\n"
                "class EnhancedAutoTOCUI_v2:\n"
                "    def _build_menu_bar(self):\n"
                "        self.map_button.clicked.connect(self.open_page_mapping_dialog)\n"
                "\n"
                "    def create_toc_frame(self):\n"
                "        self.toc_tree.selectionChanged.connect(self.on_toc_selection_changed)\n"
                "    def open_page_mapping_dialog(self, dialog, entries):\n"
                "        dialog = ManualPageMappingDialog()\n"
                "        mapping = dialog.get_mapping()\n"
                "        for entry, mapped in zip(entries, mapping):\n"
                "            entry['mapped_page'] = mapped\n"
                "        self.mapping_completed = True\n"
                "        self.map_button.setEnabled(True)\n"
                "\n"
                "    def on_toc_selection_changed(self, entries, row):\n"
                "        entry = entries[row]\n"
                "        mapped_page = entry.get('mapped_page')\n"
                "        self.show_page(mapped_page - 1)\n"
                "\n"
                "    def show_page(self, page_index):\n"
                "        self.current_page = page_index\n"
                "\n"
                "class OcrRowParser:\n"
                "    def accept_entry(self, serial, description, page_text):\n"
                "        return {'status': 'complete'}\n",
                encoding="utf-8",
            )
            test_copy = root / "internal_test_builds" / "202612" / "enhanced_auto_toc_UI_v2.py"
            test_copy.parent.mkdir(parents=True)
            test_copy.write_bytes((root / "enhanced_auto_toc_UI_v2.py").read_bytes())
            query = (
                "In Beta 2, where does the manual table-of-contents page-mapping "
                "workflow write selected physical PDF page numbers back to TOC "
                "entries, and how does the UI navigate to those mapped pages?"
            )
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=20,
            )
            graph_rows, preflight = PECSLiteRuntimeAdapter._preflight_child_current_source_routes(
                discovered, [], query, str(root), PECSServiceFacade._nested_static_graph_evidence,
            )
            self.assertEqual(preflight["candidate_limit"], 6)
            self.assertEqual(preflight["candidate_count"], 2)
            self.assertEqual(preflight["verified_route_count"], 2)
            selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                discovered, graph_rows, query, str(root), materialization_limit=3,
            )
            selected_methods = {row.get("probable_method") for row in selected}
            self.assertIn("open_page_mapping_dialog", selected_methods)
            self.assertIn("on_toc_selection_changed", selected_methods)
            selected_by_method = {
                row.get("probable_method"): row for row in selected
            }
            self.assertIn(
                "apply page mapping to TOC entries",
                selected_by_method["open_page_mapping_dialog"][
                    "matched_contextual_requirements"
                ],
            )
            self.assertIn(
                "navigate to mapped TOC pages",
                selected_by_method["on_toc_selection_changed"][
                    "matched_contextual_requirements"
                ],
            )

            fallback, _, _ = PECSServiceFacade._nested_source_manifest_boundary(
                query, discovered, root, offset=0, limit=12,
            )
            fallback_writer = next(row for row in fallback if row.get("probable_method") == "open_page_mapping_dialog")
            operation = fallback_writer["current_source_operation_evidence"]
            self.assertEqual(operation["state"], "hash_verified_current_python")
            self.assertEqual(operation["source_sha256"], fallback_writer["source_sha256"])
            self.assertEqual(operation["line_range"], fallback_writer["line_range"])
            self.assertIn("apply page mapping to TOC entries", operation["matched_requirements"])

    def test_nested_trace_reserves_siblings_from_the_same_physical_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "standard.py").write_text(
                "def extract_toc_from_pdf():\n    return []\n", encoding="utf-8",
            )
            for index in range(4):
                (root / f"dialog_{index}.py").write_text(
                    "from standard import extract_toc_from_pdf\n"
                    "class TOCDialog:\n"
                    "    def _run_extraction_standard(self, use_v5):\n"
                    "        if use_v5:\n"
                    "            return self._extract_with_v5_wireframe()\n"
                    "        return extract_toc_from_pdf()\n"
                    "    def _extract_with_v5_wireframe(self):\n"
                    "        return []\n"
                    + "".join(
                        f"def alternate_caller_{caller}():\n"
                        "    return extract_toc_from_pdf()\n"
                        for caller in range(6)
                    ),
                    encoding="utf-8",
                )
            query = (
                "Trace TOCDialog._run_extraction_standard to the V5 wireframe "
                "and standard extract_toc_from_pdf."
            )
            scan, rows = PECSServiceFacade._nested_source_discovery(root, query)
            _, wiring = PECSServiceFacade._nested_static_graph_evidence(
                root, rows, source_paths=scan["_scoped_source_paths"], trace_query=query,
            )
            selected, manifest, _ = PECSServiceFacade._nested_source_manifest_boundary(
                query, rows, root, offset=0, limit=2, graph_by_candidate=wiring,
            )
            self.assertCountEqual(
                [row["probable_method"] for row in selected],
                ["_extract_with_v5_wireframe", "extract_toc_from_pdf"],
            )
            self.assertEqual(sum(row["probable_method"] == "_extract_with_v5_wireframe" for row in manifest), 4)

    def test_hyphenated_descriptive_terms_are_secondary_context_in_one_concept(self):
        from pecs_query.evidence_contract import query_term_groups

        groups = query_term_groups(["page-label", "arabic-number", "OpenCV"], atomic_acronym_compounds=True)
        by_label = dict(groups)
        self.assertEqual(by_label["page-label"], {"page-label", "page_label", "page", "label"})
        self.assertEqual(by_label["arabic-number"], {"arabic-number", "arabic_number", "arabic", "number"})
        self.assertEqual(by_label["opencv"], {"opencv"})

    def test_nested_indexed_workspace_copy_is_retained_but_below_parent_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "auto_toc_camlt.py").write_text(
                "def normalize_page_token(value):\n    return value\n"
                "def _validate_page_sequence(value, previous):\n    return value > previous\n",
                encoding="utf-8",
            )
            child = root / "nested-workspace"
            (child / ".pecs").mkdir(parents=True)
            (child / "auto_toc_camlt.py").write_text(
                "def normalize_page_token(value):\n    return value\n",
                encoding="utf-8",
            )
            query = "Where is page-label normalization and sequence validation implemented?"
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=12,
            )
            selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                discovered, [], query, str(root), materialization_limit=1,
            )
            child_copy = next(
                row for row in manifest
                if row.get("file") == "nested-workspace/auto_toc_camlt.py"
            )
            self.assertIn("nested_workspace_copy", child_copy.get("candidate_roles", []))
            self.assertEqual(selected[0]["file"], "auto_toc_camlt.py")
            self.assertTrue(any(
                row.get("candidate_id") == child_copy["candidate_id"] for row in manifest
            ))

    def test_normalization_query_concept_matches_normalize_identifier_once(self):
        from pecs_query.evidence_contract import query_term_groups

        groups = query_term_groups(["normalization"])
        self.assertEqual(groups, [("normalization", {"normalization", "normalize"})])

    def test_generic_behavioral_query_prefers_extraction_over_detection_helper(self):
        from integrations.pecs_service_facade import _ranked_locality_candidates

        projection = {
            "canonical_query": {
                "issue": (
                    "graphical table detection OpenCV grid extraction "
                    "for table of contents pages"
                ),
            },
            "source_candidates": [
                {
                    "node_id": "PECS_SOURCE_ID:helper",
                    "candidate_id": "PECS_SOURCE_ID:helper",
                    "node_type": "method",
                    "probable_method": "_is_full_opencv_for_pages",
                    "symbol_name": "_is_full_opencv_for_pages",
                    "file": "Qt/auto_toc_dialog_rewrite.py",
                    "line_range": {"start": 2578, "end": 2584},
                    "matched_query_terms": ["table", "detection", "opencv", "pages"],
                    "matched_query_concepts": ["detection", "table", "opencv", "pages"],
                    "matched_context": {"function": ["table", "detection", "opencv", "pages"]},
                    "exact_symbol_matches": [],
                    "evidence_score": {"value": 7.0},
                    "candidate_kind": "current_source",
                },
                {
                    "node_id": "PECS_SOURCE_ID:extractor",
                    "candidate_id": "PECS_SOURCE_ID:extractor",
                    "node_type": "method",
                    "probable_method": "_extract_with_opencv_grid",
                    "symbol_name": "_extract_with_opencv_grid",
                    "file": "auto_toc_camlt.py",
                    "line_range": {"start": 976, "end": 2108},
                    "matched_query_terms": [
                        "table", "detection", "opencv", "grid",
                        "extraction", "contents", "pages",
                    ],
                    "matched_query_concepts": [
                        "table", "detection", "opencv", "grid",
                        "extraction", "contents", "pages",
                    ],
                    "matched_context": {
                        "file": ["opencv", "grid", "table"],
                        "class": [],
                        "function": [
                            "opencv", "grid", "extraction",
                            "table", "detection", "contents", "pages",
                        ],
                    },
                    "exact_symbol_matches": [],
                    "evidence_score": {"value": 7.0},
                    "candidate_kind": "current_source",
                },
                {
                    "node_id": "PECS_SOURCE_ID:generic",
                    "candidate_id": "PECS_SOURCE_ID:generic",
                    "node_type": "method",
                    "probable_method": "_word_grid_from_page",
                    "symbol_name": "_word_grid_from_page",
                    "file": "graphical_table_helpers.py",
                    "line_range": {"start": 1, "end": 5},
                    "matched_query_terms": ["grid"],
                    "matched_query_concepts": ["grid"],
                    "matched_context": {"function": ["grid"]},
                    "exact_symbol_matches": [],
                    "evidence_score": {"value": 2.0},
                    "candidate_kind": "current_source",
                },
            ],
        }

        ranked = _ranked_locality_candidates(projection)
        ranked_ids = [node_id for _target, node_id, _collection in ranked]
        self.assertEqual(ranked_ids[0], "PECS_SOURCE_ID:extractor")
        self.assertEqual(ranked_ids[-1], "PECS_SOURCE_ID:generic")

    def test_unreadable_edit_journal_is_optional_and_history_neutral(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            journal = root / ".pecs" / "continuity" / "edit_journal.jsonl"
            journal.parent.mkdir(parents=True)
            journal.write_text("{}\n", encoding="utf-8")

            from integrations.pecs_pro_query_adapter import PECSProQueryAdapter

            adapter = PECSProQueryAdapter(root)
            with patch("pecs_pro.secure_fs.os.open", side_effect=PermissionError("journal unavailable")):
                result = adapter.edit_journal_lookup()

            self.assertEqual(result["source_state"], "journal_unavailable")
            self.assertEqual(result["events"], [])
            self.assertEqual(result["event_count"], 0)

            extractor = _row(1, str(root), wired=True)
            helper = _row(2, str(root), wired=False)
            extractor["evidence_score"] = {"value": 12.0}
            helper["evidence_score"] = {"value": 12.0}
            projection = {
                "canonical_query": {"issue": "graphical table detection and extraction"},
                "source_candidates": [helper, extractor],
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)
            self.assertEqual(
                extractor["evidence_score"].get("value"),
                helper["evidence_score"].get("value"),
            )

    def test_action_nominal_alias_moves_extractor_into_first_manifest_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "auto_toc_camlt.py").write_text(
                "def _extract_with_opencv_grid(page):\n"
                "    return page\n"
                "\n"
                "def extract_toc_from_pdf():\n"
                "    return _extract_with_opencv_grid(None)\n",
                encoding="utf-8",
            )
            (root / "graphical_table_helpers.py").write_text(
                "def _warn_custom_graphical_table_requirement():\n"
                "    return True\n"
                "\n"
                "def _word_grid_from_page(page):\n"
                "    return page\n",
                encoding="utf-8",
            )
            (root / "Qt").mkdir()
            (root / "Qt" / "auto_toc_dialog_rewrite.py").write_text(
                "class AutoTOCDialog:\n"
                "    def _is_full_opencv_for_pages(self, pages, detection_meta):\n"
                "        return True\n",
                encoding="utf-8",
            )
            (root / "backup").mkdir()
            (root / "backup" / "auto_toc_camlt.py").write_text(
                "def _extract_with_opencv_grid(page):\n"
                "    return page\n",
                encoding="utf-8",
            )
            query = (
                "graphical table detection OpenCV grid extraction "
                "for table of contents pages"
            )
            _summary, discovered = PECSServiceFacade._nested_source_discovery(
                root, query, max_candidates=12,
            )
            selected, manifest, counts = PECSServiceFacade._nested_source_manifest_boundary(
                query, discovered, root, offset=0, limit=1,
            )

            extractor_id = next(
                item["candidate_id"] for item in discovered
                if item.get("probable_method") == "_extract_with_opencv_grid"
            )
            extractor_manifest = next(
                item for item in manifest if item["candidate_id"] == extractor_id
            )
            self.assertIn("extraction", extractor_manifest["matched_query_concepts"])
            self.assertIn("extract", extractor_manifest["matched_query_terms"])
            self.assertEqual(extractor_manifest["source_observed_call_count"], 1)
            self.assertEqual(extractor_manifest["source_observed_call_lines"], [5])
            self.assertEqual(counts["materialized"], 1)
            self.assertEqual(selected[0]["candidate_id"], extractor_id)
            competitor_ids = [
                item["candidate_id"] for item in discovered
                if item.get("probable_method") == "_is_full_opencv_for_pages"
            ]
            self.assertTrue(competitor_ids)
            self.assertNotEqual(selected[0]["candidate_id"], competitor_ids[0])
            backup_rows = [
                item for item in manifest
                if item.get("file") == "backup/auto_toc_camlt.py"
                and item.get("probable_method") == "_extract_with_opencv_grid"
            ]
            self.assertTrue(backup_rows)
            self.assertNotIn(
                backup_rows[0]["candidate_id"],
                [item["candidate_id"] for item in selected],
            )

            parent_selected, parent_manifest, parent_counts = (
                PECSLiteRuntimeAdapter._source_manifest_boundary(
                    discovered, [], query, str(root), materialization_limit=1,
                )
            )
            self.assertEqual(parent_counts["materialized"], 1)
            self.assertEqual(parent_selected[0]["candidate_id"], extractor_id)
            parent_extractor = next(
                item for item in parent_manifest if item["candidate_id"] == extractor_id
            )
            self.assertEqual(parent_extractor["matched_functional_actions"], ["extraction"])

    def test_page_correction_competition_materializes_only_current_sequence_transform(self):
        import ast

        from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
        from integrations.pecs_service_facade import PECSServiceFacade
        from pecs_query.query_parser import QueryParser

        query = (
            "Which Auto-Toc code path corrects a misread page number in an "
            "extracted table of contents by comparing it with the preceding "
            "Arabic-number sequence?"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            sources = {
                "auto_toc_camlt.py": """def normalize_page_token(value):
    return value.strip()

def _extract_with_opencv_grid(page):
    corrected, reason = _sanitize_page_token(page, [])
    return corrected

def _sanitize_page_token(page_val, prev_pages):
    fixes = []
    last_end = None
    for previous in reversed(prev_pages):
        match = parse_page_range(previous)
        if match:
            last_end = int(match.group(2))
            break
    if last_end is not None:
        candidate = last_end + 1
        fixes.append((\"from_previous\", candidate))
    if fixes:
        reason, new_start = fixes[0]
        return f\"{new_start}-{page_val}\", reason
    return page_val, None
""",
                "ocr_page_correction.py": """class PageNumberCorrector:
    def extract_header_number(self, physical_page):
        return read_pdf_header(physical_page)
""",
                "auto-toc-extras/Qt/auto_toc_camlt.py": """class ManualPageMappingDialog:
    def _extract_first_page_number(self, printed_str):
        return parse_first_integer(printed_str)
    def _recalculate_arabic(self, entries, toc_end):
        return [toc_end + self._extract_first_page_number(row) for row in entries]
""",
                "auto-toc-extras/Qt/auto_toc_dialog_rewrite-dump.py": """class ManualPageMappingDialog:
    def _extract_first_page_number(self, printed_str):
        return parse_first_integer(printed_str)
    def _auto_fill_arabic(self, entries, toc_end):
        return [toc_end + self._extract_first_page_number(row) for row in entries]
""",
                "backups/auto_toc_camlt.py": """def _sanitize_page_token(page_val, prev_pages):
    fixes = []
    candidate = previous_page_end(prev_pages) + 1
    fixes.append((\"from_previous\", candidate))
    if fixes:
        reason, new_start = fixes[0]
        return f\"{new_start}-{page_val}\", reason
    return page_val, None
""",
            }
            for relative, source in sources.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source, encoding="utf-8")

            from runtime.workspace.source_symbol_index import _candidate_id

            source_rows = []
            function_nodes = {}
            for relative, source in sources.items():
                data = (root / relative).read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                tree = ast.parse(source)
                for node in ast.walk(tree):
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    parent = next((item for item in ast.walk(tree) if node in ast.iter_child_nodes(item)), None)
                    owner = parent.name if isinstance(parent, ast.ClassDef) else ""
                    method = node.name
                    qualified = f"{owner}.{method}" if owner else method
                    line_range = {"start": node.lineno, "end": node.end_lineno}
                    file_terms = set(relative.casefold().replace(".py", "").replace("/", " ").replace("_", " ").split())
                    symbol_terms = set(qualified.casefold().replace("_", " ").replace(".", " ").split())
                    query_terms = set(QueryParser.parse(query).terms)
                    source_id = _candidate_id(relative, {
                        "kind": "method" if owner else "function",
                        "name": qualified,
                        "line": node.lineno,
                    })
                    graph_id = f"PECS_ID:{Path(relative).with_suffix('').as_posix().replace('/', '.')}.{qualified}"
                    function_nodes[(relative, method)] = (graph_id, line_range, digest, owner)
                    source_rows.append({
                        "candidate_id": source_id,
                        "node_id": source_id,
                        "candidate_kind": "current_source",
                        "authority_type": "advisory",
                        "advisory": True,
                        "file": relative,
                        "probable_file": relative,
                        "probable_class": owner,
                        "probable_method": method,
                        "symbol_name": qualified,
                        "node_type": "method" if owner else "function",
                        "line_range": line_range,
                        "source_sha256": digest,
                        "source_index_sha256": digest,
                        "matched_query_terms": sorted(query_terms.intersection(file_terms | symbol_terms)),
                        "matched_file_terms": sorted(query_terms.intersection(file_terms)),
                        "matched_class_terms": [],
                        "matched_function_terms": sorted(query_terms.intersection(symbol_terms)),
                        "matched_context": {
                            "file": sorted(query_terms.intersection(file_terms)),
                            "class": [],
                            "function": sorted(query_terms.intersection(symbol_terms)),
                        },
                        "exact_symbol_matches": [],
                        "source_pointer": {
                            "schema": "pecs.source_pointer.v1",
                            "workspace_root": str(root),
                            "file": relative,
                            "line_range": line_range,
                            "node_id": f"{relative}::{qualified}",
                            "source_sha256": digest,
                        },
                    })

            sanitizer = next(row for row in source_rows if row["probable_method"] == "_sanitize_page_token" and row["file"] == "auto_toc_camlt.py")
            manual_rows = [row for row in source_rows if row["probable_method"] == "_extract_first_page_number"]
            header = next(row for row in source_rows if row["probable_method"] == "extract_header_number")
            current_caller = next(row for row in source_rows if row["probable_method"] == "_extract_with_opencv_grid")
            current_path = root / current_caller["file"]
            caller_hash = current_caller["source_sha256"]
            sanitizer_hash = sanitizer["source_sha256"]
            caller_graph_id, caller_range, _caller_digest, caller_class = function_nodes[("auto_toc_camlt.py", "_extract_with_opencv_grid")]
            sanitizer_graph_id, sanitizer_range, _sanitizer_digest, sanitizer_class = function_nodes[("auto_toc_camlt.py", "_sanitize_page_token")]
            caller_id = current_caller["candidate_id"]
            sanitizer_id = sanitizer["candidate_id"]
            callsite_line = next(
                node.lineno for node in ast.walk(ast.parse(sources["auto_toc_camlt.py"]))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_sanitize_page_token"
            )
            route = {
                "candidate_node_id": sanitizer_graph_id,
                "producer_node_id": caller_graph_id,
                "route_direction": "source_to_candidate",
                "state": "available_static_possible_wiring",
                "runtime_observation": "unknown",
                "node_ids": [caller_graph_id, sanitizer_graph_id],
                "nodes": [
                    {
                        "node_id": caller_graph_id, "workspace_root": str(root),
                        "source_relative_path": current_caller["file"],
                        "source_range": caller_range,
                        "class_name": caller_class, "method_name": "_extract_with_opencv_grid",
                        "node_type": "function",
                        "current_source_sha256": caller_hash,
                        "graph_source_sha256": caller_hash,
                        "source_currentness": "verified_current_graph_source",
                    },
                    {
                        "node_id": sanitizer_graph_id, "workspace_root": str(root),
                        "source_relative_path": sanitizer["file"],
                        "source_range": sanitizer_range,
                        "class_name": sanitizer_class, "method_name": "_sanitize_page_token",
                        "node_type": "function",
                        "current_source_sha256": sanitizer_hash,
                        "graph_source_sha256": sanitizer_hash,
                        "source_currentness": "verified_current_graph_source",
                    },
                ],
                "edges": [{
                    "edge_id": "current-extractor-sanitizer",
                    "edge_type": "method_call", "direction": "directed",
                    "source_node_id": caller_graph_id, "target_node_id": sanitizer_graph_id,
                    "callsite_line": callsite_line,
                    "metadata": {
                        "line": callsite_line, "callsite_line": callsite_line,
                        "callsite_file": current_caller["file"],
                        "callsite_source_sha256": caller_hash,
                        "source_sha256": caller_hash,
                        "target_sha256": sanitizer_hash,
                        "derivation": "ast_call",
                    },
                }],
            }
            graph = {
                "node_id": sanitizer_graph_id,
                "file": sanitizer["file"],
                "probable_file": sanitizer["file"],
                "probable_class": "",
                "probable_method": "_sanitize_page_token",
                "line_range": sanitizer["line_range"],
                "projection_source_sha256": sanitizer_hash,
                "source_currentness": "observed_current_at_consultation",
                "source_pointer": sanitizer["source_pointer"],
                "candidate_bound_evidence": {
                    "candidate_wiring": {
                        "schema": "pecs.candidate_wiring.v1",
                        "candidate_node_id": sanitizer_graph_id,
                        "runtime_observation": "unknown",
                        "paths": [route],
                    },
                },
            }
            selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                source_rows, [graph], query, str(root), materialization_limit=12,
            )
            by_id = {row["candidate_id"]: row for row in manifest}
            materialized_ids = {row["candidate_id"] for row in selected}
            sanitizer_manifest = by_id[sanitizer_id]
            self.assertEqual(counts["materialization_limit"], 12)
            self.assertTrue(sanitizer_manifest["same_scope_graph_support"])
            self.assertEqual(sanitizer_manifest["source_behavior_evidence"]["state"], "supported")
            self.assertEqual(sanitizer_manifest["source_behavior_evidence"]["runtime_execution"], "not_established")
            self.assertIn(sanitizer_id, materialized_ids)
            self.assertEqual(sanitizer_manifest["source_sha256"], hashlib.sha256(current_path.read_bytes()).hexdigest())
            self.assertEqual(sanitizer_manifest["line_range"], sanitizer["line_range"])

            self.assertEqual(len({row["file"] for row in manual_rows}), 2)
            self.assertTrue(all(row["probable_method"] == "_extract_first_page_number" for row in manual_rows))
            self.assertEqual(by_id[header["candidate_id"]]["matched_functional_actions"], ["extract"])
            self.assertNotIn("contextual page correction", by_id[header["candidate_id"]]["matched_functional_actions"])
            backup = next(row for row in manifest if row["file"] == "backups/auto_toc_camlt.py")
            self.assertGreater(manifest.index(backup), manifest.index(sanitizer_manifest))
            self.assertNotEqual(backup["candidate_id"], sanitizer_id)

    def test_20k_manifest_retains_late_exact_scope_graph_candidate_without_lexical_prefix(self):
        root = str(Path("/workspace").resolve())
        rows = [_row(i, root) for i in range(20_274)]
        winner = _row(20_274, root, wired=True)
        rows.append(winner)
        graph = _callable_graph(winner, root)

        selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            rows, [graph], "Open PDF viewer render pages", root,
        )
        self.assertEqual(len(manifest), 20_275)
        self.assertEqual(counts["lightweight_scored"], 20_275)
        self.assertEqual(counts["materialized"], 12)
        self.assertEqual(counts["deferred_unvalidated"], 20_263)
        self.assertEqual(manifest[0]["candidate_id"], winner["candidate_id"])
        self.assertEqual(selected[0]["candidate_id"], winner["candidate_id"])
        self.assertEqual(manifest[0]["same_scope_graph_node_id"], graph["node_id"])
        self.assertFalse(any(item["recommendation"] for item in manifest))

    def test_exact_current_callable_route_can_support_static_scoring(self):
        root = str(Path("/workspace").resolve())
        row = _row(8, root, wired=True)
        row["integrity"] = "pass"
        row["source_currentness"] = "observed_current_at_consultation"
        graph = _callable_graph(row, root)
        graph["candidate_bound_evidence"]["evidence_coverage"] = {
            "static_topology": {"state": "available", "contribution_count": 1},
        }
        graph["candidate_bound_evidence"]["clusters"] = [{
            "cluster_id": "current-call-route",
            "evidence_artifact_refs": [".pecs/topology_compact.json"],
        }]
        view = {
            "workspace_root": root,
            "canonical_query": {"issue": "Open PDF viewer render pages"},
            "runtime_targets": [graph],
            "source_candidates": [row],
        }
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(view)
        score = view["source_candidates"][0]["evidence_score"]
        self.assertIn("static_topology", score["supporting_sources"])
        self.assertEqual(score["sources"]["static_topology"]["state"], "supported")
        citation = score["sources"]["static_topology"]["citations"][0]
        self.assertEqual(citation["node_id"], graph["node_id"])
        self.assertEqual(citation["cluster_id"], "current-call-route")
        self.assertEqual(
            citation["correlation_basis"],
            "same_current_file_hash_ast_range_and_symbol",
        )

    def test_graph_candidate_id_is_retained_as_alias_for_same_physical_source_selector(self):
        root = str(Path("/workspace").resolve())
        source = _row(19, root, wired=True)
        graph_id = "PECS_ID:src.candidate_00019.PdfViewer.open_pdf_viewer"
        graph = _callable_graph(source, root, node_id=graph_id)

        _selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [source], [graph], "Open PDF viewer render pages", root,
        )

        self.assertEqual(len(manifest), 1)
        self.assertEqual(manifest[0]["candidate_id"], source["candidate_id"])
        self.assertIn(graph_id, manifest[0]["candidate_aliases"])

    def test_current_graph_only_row_stays_deferred_without_being_fabricated_as_source(self):
        root = str(Path("/workspace").resolve())
        graph_only_source = _row(12, root, wired=True)
        graph = _callable_graph(graph_only_source, root)
        selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [], [graph], "Open PDF viewer", root,
        )
        self.assertEqual(selected, [])
        self.assertEqual(len(manifest), 1)
        self.assertTrue(manifest[0]["same_scope_graph_support"])
        self.assertEqual(manifest[0]["_manifest_origin"], "navigation_graph")
        self.assertEqual(manifest[0]["materialization_state"], "unvalidated_deferred")
        self.assertEqual(counts["materialized"], 0)
        self.assertFalse(manifest[0]["recommendation"])

    def test_only_exact_candidate_local_graph_evidence_supports_manifest_graph_join(self):
        root = str(Path("/workspace").resolve())
        candidate = _row(1, root)
        graph = {
            "node_id": "PECS_ID:unrelated.graph.node",
            "file": candidate["file"],
            "probable_class": candidate["probable_class"],
            "probable_method": candidate["probable_method"],
            "line_range": candidate["line_range"],
            "projection_source_sha256": candidate["source_sha256"],
            "source_pointer": candidate["source_pointer"],
            # Mere cluster presence / term overlap is not callable wiring.
            "candidate_bound_evidence": {"clusters": [{"contributions": [{"matches": []}]}]},
        }
        _selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [candidate], [graph], "Open PDF viewer", root,
        )
        self.assertIsNone(manifest[0]["same_scope_graph_node_id"])
        self.assertFalse(manifest[0]["lightweight_evidence"]["exact_same_scope_graph_support"])

    def test_parent_scoring_does_not_promote_cluster_contributions_into_static_route(self):
        root = str(Path("/workspace").resolve())
        row = _row(7, root)
        row["integrity"] = "pass"
        row["source_currentness"] = "observed_current_at_consultation"
        graph = {
            "node_id": "PECS_ID:src.candidate_00007.PdfViewer.open_viewer",
            "file": row["file"], "probable_class": row["probable_class"],
            "probable_method": row["probable_method"], "line_range": row["line_range"],
            "projection_source_sha256": row["source_sha256"],
            "source_pointer": row["source_pointer"],
            "candidate_bound_evidence": {
                "source_provenance": {"source_objects": {
                    "PECS_ID:src.candidate_00007.PdfViewer.open_viewer": {
                        "state": "available", "source_range": row["line_range"],
                        "current_source_sha256": row["source_sha256"],
                        "indexed_source_sha256": row["source_sha256"],
                        "source_currentness": "matches_indexed_source",
                    },
                }},
                "evidence_coverage": {"static_topology": {"state": "available", "contribution_count": 1}},
                "clusters": [{"cluster_id": "cluster-only", "contributions": [{"matches": [{"query_term": "pdf"}]}], "evidence_artifact_refs": [".pecs/topology_compact.json"]}],
            },
        }
        view = {
            "workspace_root": root,
            "canonical_query": {"issue": "Open PDF viewer"},
            "runtime_targets": [graph],
            "source_candidates": [row],
        }
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(view)
        score = view["source_candidates"][0]["evidence_score"]
        self.assertNotIn("static_topology", score["supporting_sources"])

    def test_callable_route_rejects_cross_root_and_reversed_edge(self):
        root = str(Path("/workspace").resolve())
        candidate = _row(4, root, wired=True)
        graph = _callable_graph(candidate, root)
        graph["candidate_bound_evidence"]["candidate_wiring"]["paths"][0]["nodes"][0]["workspace_root"] = "/other-workspace"
        _selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [candidate], [graph], "Open PDF viewer", root,
        )
        self.assertFalse(manifest[0]["same_scope_graph_support"])

        graph = _callable_graph(candidate, root)
        edge = graph["candidate_bound_evidence"]["candidate_wiring"]["paths"][0]["edges"][0]
        edge["source_node_id"], edge["target_node_id"] = edge["target_node_id"], edge["source_node_id"]
        _selected, manifest, _counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            [candidate], [graph], "Open PDF viewer", root,
        )
        self.assertFalse(manifest[0]["same_scope_graph_support"])

    def test_exact_candidate_ids_preserve_order_and_never_substitute(self):
        root = str(Path("/workspace").resolve())
        rows = [_row(i, root) for i in range(5)]
        selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            rows, [], "Open PDF viewer", root,
            materialization_ids=[rows[3]["candidate_id"], "missing-candidate", rows[1]["candidate_id"]],
            materialization_limit=3,
        )
        self.assertEqual([item["candidate_id"] for item in selected], [
            rows[3]["candidate_id"], rows[1]["candidate_id"],
        ])
        self.assertEqual(counts["requested_candidate_ids"], [
            rows[3]["candidate_id"], "missing-candidate", rows[1]["candidate_id"],
        ])
        self.assertEqual(counts["materialized_candidate_ids"], [
            rows[3]["candidate_id"], rows[1]["candidate_id"],
        ])
        self.assertEqual(len(manifest), 5)
        empty_selected, _manifest, empty_counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            rows, [], "Open PDF viewer", root,
            materialization_ids=[], materialization_limit=3,
        )
        self.assertEqual(empty_selected, [])
        self.assertEqual(empty_counts["requested_candidate_ids"], [])

    def test_child_static_graph_is_child_contained_and_cites_callsite_without_runtime_claim(self):
        with tempfile.TemporaryDirectory() as parent_dir:
            parent = Path(parent_dir).resolve()
            child = parent / "Child"
            child.mkdir()
            wrapper = child / "dialog.py"
            target = child / "viewer.py"
            wrapper.write_text(
                "from viewer import Viewer\n"
                "class Dialog:\n"
                "    def __init__(self):\n"
                "        self.viewer = Viewer()\n"
                "    def open(self):\n"
                "        self.viewer.load_pdf()\n",
                encoding="utf-8",
            )
            target.write_text(
                "class Viewer:\n"
                "    def load_pdf(self):\n"
                "        return True\n",
                encoding="utf-8",
            )
            from runtime.workspace.source_symbol_index import SourceSymbolIndex
            child_index = SourceSymbolIndex.empty(child)
            child_index.rebuild([wrapper, target])
            candidates, _ = child_index.discover_query_terms(["pdf", "viewer", "open"], max_candidates=None)
            # Build the real nested discovery envelope to preserve exact root, ID and digest.
            _scan, candidates = PECSServiceFacade._nested_source_discovery(child, "open pdf viewer", max_candidates=12)
            summary, graph = PECSServiceFacade._nested_static_graph_evidence(child, candidates)
            self.assertFalse(summary["parent_graph_used"])
            self.assertEqual(summary["runtime_observation"], "unknown")
            wired = next(item for item in candidates if item["probable_method"] == "load_pdf")
            self.assertIn(wired["candidate_id"], graph)
            route = graph[wired["candidate_id"]]["paths"][0]
            edge = route["edges"][0]
            self.assertEqual(edge["edge_type"], "method_call")
            self.assertEqual(edge["callsite_line"], 6)
            self.assertEqual(edge["metadata"]["runtime_observation"], "unknown")
            self.assertEqual(route["nodes"][0]["workspace_root"], str(child))
            self.assertEqual(route["nodes"][1]["workspace_root"], str(child))

    def test_child_candidate_uses_current_incoming_caller_path_without_producer_anchor(self):
        with tempfile.TemporaryDirectory() as parent_dir:
            child = Path(parent_dir).resolve() / "Child"
            child.mkdir()
            viewer = child / "pdf_canvas_viewer.py"
            viewer.write_text(
                "class PDFCanvasViewer:\n"
                "    def mouseMoveEvent(self, event):\n"
                "        self._update_selected_boxes()\n"
                "    def _update_selected_boxes(self):\n"
                "        self._update_cross_page_selection()\n"
                "    def _update_cross_page_selection(self):\n"
                "        return True\n",
                encoding="utf-8",
            )
            _scan, candidates = PECSServiceFacade._nested_source_discovery(
                child, "PDF viewer selection events", max_candidates=12,
            )
            chosen = [
                item for item in candidates
                if item.get("probable_method") == "_update_cross_page_selection"
            ]
            self.assertEqual(len(chosen), 1)
            graph_summary, graph_by_candidate = PECSServiceFacade._nested_static_graph_evidence(
                child, chosen, source_paths=[viewer],
            )
            self.assertEqual(graph_summary["parent_graph_used"], False)
            route = graph_by_candidate[chosen[0]["candidate_id"]]["paths"][0]
            self.assertEqual(route["route_direction"], "source_to_candidate")
            self.assertEqual(
                [node["method_name"] for node in route["nodes"]],
                ["mouseMoveEvent", "_update_selected_boxes", "_update_cross_page_selection"],
            )
            self.assertEqual([edge["edge_type"] for edge in route["edges"]], [
                "method_call", "method_call",
            ])
            self.assertEqual([edge["callsite_line"] for edge in route["edges"]], [3, 5])
            self.assertEqual(route["runtime_observation"], "unknown")

    def test_exact_selective_child_materialization_revalidates_after_manual_edit(self):
        with tempfile.TemporaryDirectory() as parent_dir:
            parent = Path(parent_dir).resolve()
            child = parent / "Child"
            (child / "src").mkdir(parents=True)
            source = child / "src" / "viewer.py"
            source.write_text("class Viewer:\n    def open_pdf_viewer(self):\n        return True\n", encoding="utf-8")
            facade = PECSServiceFacade(str(parent))
            query = "Open PDF viewer"
            _scan, rows = facade._nested_source_discovery(child, query, max_candidates=20)
            selected, manifest, counts = facade._nested_source_manifest_boundary(
                query, rows, child, offset=0, limit=12,
            )
            projection = {
                "canonical_query": {"issue": query},
                "workspace_evidence_scope": {
                    "source_workspace": str(child), "relationship": "nested_child",
                    "child_code": {"index": {"state": "missing"}},
                },
                "source_candidate_manifest": manifest,
                "nested_source_candidates": selected,
            }
            encoded = __import__("json").dumps(projection)
            facade._projections["child-manifest"] = (encoded, len(encoded.encode()))
            facade._projection_bytes = len(encoded.encode())
            candidate_id = selected[0]["candidate_id"]
            source.write_text("class Viewer:\n    def other(self):\n        return False\n", encoding="utf-8")
            detail = facade.projection("child-manifest", candidate_id=candidate_id)
            self.assertTrue(detail["selection"]["fresh_materialization"])
            self.assertEqual(detail["candidate"]["integrity"], "fail")
            self.assertEqual(detail["candidate"]["materialization_state"], "stale_or_rejected")
            self.assertFalse(detail["candidate"].get("recommendation", False))
            self.assertEqual(detail["materialization_summary"]["runtime_observation"], "unknown")
            self.assertGreaterEqual(counts["materialized"], 1)

    def test_ownership_card_prefers_wired_component_over_incidental_helper(self):
        from integrations.pecs_service_facade import _ranked_locality_candidates

        def candidate(node_id: str, *, class_name: str, method: str, path: str, score: float) -> dict:
            digest = hashlib.sha256(path.encode()).hexdigest()
            span = {"start": 10, "end": 20}
            source_node_id = f"PECS_ID:caller.{node_id}"
            route = {
                "state": "available_static_possible_wiring",
                "route_direction": "source_to_candidate",
                "path_target_node_id": node_id,
                "nodes": [
                    {"node_id": source_node_id},
                    {"node_id": node_id},
                ],
                "edges": [{
                    "edge_type": "method_call",
                    "direction": "directed",
                    "callsite_line": 15,
                }],
            }
            return {
                "node_id": node_id,
                "candidate_id": node_id,
                "node_type": "unknown" if not method else "method",
                "probable_class": class_name,
                "probable_method": method,
                "symbol_name": f"{class_name}.{method}" if method else class_name,
                "file": path,
                "line_range": span,
                "matched_query_terms": ["pdf", "viewer"],
                "matched_query_concepts": ["pdf", "viewer"],
                "matched_identifier_terms": [],
                "evidence_score": {"value": score},
                "source_pointer": {
                    "workspace_root": "/workspace",
                    "file": path,
                    "line_range": span,
                    "source_sha256": digest,
                },
                "candidate_bound_evidence": {
                    "candidate_wiring": {
                        "schema": "pecs.candidate_wiring.v1",
                        "candidate_node_id": node_id,
                        "runtime_observation": "unknown",
                        "paths": [route],
                    },
                    "static_graph_evidence": {"graph_node_id": node_id},
                },
            }

        component = candidate(
            "PECS_SOURCE_ID:main-viewer",
            class_name="QtLargePDFViewer_new_20251201",
            method="",
            path="Qt/main_app_UI_rewrite.py",
            score=1.0,
        )
        helper = candidate(
            "PECS_SOURCE_ID:scroll-helper",
            class_name="AutoTOCDialog",
            method="_setup_pdf_viewer_scroll_zoom",
            path="Qt/auto_toc_dialog_rewrite.py",
            score=99.0,
        )
        projection = {
            "canonical_query": {"issue": "Where is the PDF viewer implemented?"},
            "source_candidates": [helper, component],
            "workspace_evidence_scope": {
                "source_workspace": "/workspace",
                "child_code": {"index": {"state": "ready"}},
            },
        }
        ranked = _ranked_locality_candidates(projection)
        self.assertEqual(ranked[0][1], component["candidate_id"])
        self.assertEqual(ranked[1][1], helper["candidate_id"])

    def test_indexed_child_exact_materialization_requires_unambiguous_source_identity(self):
        query_symbol = "_MacBoundedArtifactWriter"

        def source_row(root: Path, relative: str, candidate_id: str) -> dict:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "class _MacBoundedArtifactWriter:\n"
                "    def begin_stream(self):\n"
                "        return True\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            span = {"start": 1, "end": 3}
            return {
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "workspace_root": str(root),
                "candidate_kind": "current_source",
                "authority_type": "advisory",
                "file": relative,
                "probable_file": relative,
                "probable_class": query_symbol,
                "probable_method": "",
                "symbol_name": query_symbol,
                "node_type": "class",
                "line_range": span,
                "source_sha256": digest,
                "source_index_sha256": digest,
                "source_pointer": {
                    "schema": "pecs.source_pointer.v1",
                    "workspace_root": str(root),
                    "file": relative,
                    "line_range": span,
                    "node_id": candidate_id,
                    "source_sha256": digest,
                },
                "exact_symbol_matches": [query_symbol],
                "matched_query_terms": [query_symbol.casefold()],
                "matched_context": {"file": [], "class": [query_symbol], "function": []},
                "matched_class_terms": [query_symbol],
                "matched_function_terms": [],
            }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            left = source_row(root, "copies/left/publication_mac.py", "PECS_SOURCE_ID:left")
            right = source_row(root, "workspace_orchestrator/publication_mac.py", "PECS_SOURCE_ID:right")

            ambiguous_query = (
                f"Locate {query_symbol} and show its recent edit provenance."
            )
            selected, _manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                [left, right], [], ambiguous_query, str(root), materialize=False,
            )
            self.assertEqual(selected, [])
            self.assertFalse(counts["selective_exact_fallback"])

            explicit_path_query = (
                f"Locate {query_symbol} in workspace_orchestrator/publication_mac.py "
                "and show its recent edit provenance."
            )
            selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                [left, right], [], explicit_path_query, str(root), materialize=False,
            )
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["candidate_id"], right["candidate_id"])
            self.assertTrue(counts["selective_exact_fallback"])
            self.assertEqual(counts["materialized_candidate_ids"], [right["candidate_id"]])
            self.assertEqual(counts["materialization_limit"], 12)
            self.assertEqual(len(manifest), 2)

            outside_path_query = (
                f"Locate {query_symbol} in /tmp/other-workspace/publication_mac.py "
                "and show its recent edit provenance."
            )
            selected, _manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                [right], [], outside_path_query, str(root), materialize=False,
            )
            self.assertEqual(selected, [])
            self.assertFalse(counts["selective_exact_fallback"])

    def test_indexed_child_exact_candidate_gets_only_child_scoped_wiring(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "workspace_orchestrator" / "publication_mac.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                "class _MacBoundedArtifactWriter:\n"
                "    def __init__(self):\n"
                "        pass\n"
                "\n"
                "class _MacArtifactArea:\n"
                "    def begin_stream(self):\n"
                "        writer = _MacBoundedArtifactWriter()\n"
                "        return writer\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            candidate_id = "PECS_SOURCE_ID:writer"
            span = {"start": 1, "end": 3}
            candidate = {
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "workspace_root": str(root),
                "candidate_kind": "current_source",
                "authority_type": "advisory",
                "file": "workspace_orchestrator/publication_mac.py",
                "probable_file": "workspace_orchestrator/publication_mac.py",
                "probable_class": "_MacBoundedArtifactWriter",
                "probable_method": "",
                "symbol_name": "_MacBoundedArtifactWriter",
                "node_type": "class",
                "line_range": span,
                "source_sha256": digest,
                "source_pointer": {
                    "schema": "pecs.source_pointer.v1",
                    "workspace_root": str(root),
                    "file": "workspace_orchestrator/publication_mac.py",
                    "line_range": span,
                    "node_id": candidate_id,
                    "source_sha256": digest,
                },
                "candidate_bound_evidence": {},
                "recommendation": False,
            }
            projection = {
                "source_candidate_manifest": [{
                    "candidate_id": candidate_id,
                    "file": candidate["file"],
                    "line_range": span,
                    "source_sha256": digest,
                    "exact_symbol_matches": ["_MacBoundedArtifactWriter"],
                }],
                "source_candidates": [candidate],
            }
            query = (
                "Locate _MacBoundedArtifactWriter in "
                "workspace_orchestrator/publication_mac.py and show its recent edit provenance."
            )
            summary = PECSServiceFacade._attach_indexed_child_exact_graph_evidence(
                projection, root, query,
            )
            self.assertEqual(summary["candidate_id"], candidate_id)
            self.assertEqual(summary["scope"], "nested_child_exact_source_snapshots_only")
            self.assertEqual(summary["runtime_observation"], "unknown")
            self.assertEqual(summary["static_route_count"], 1)
            self.assertFalse(candidate["recommendation"])
            self.assertEqual(
                candidate["nested_child_graph_scope"],
                "nested_child_exact_source_snapshots_only",
            )
            wiring = candidate["candidate_bound_evidence"]["candidate_wiring"]
            incoming = wiring.get("incoming_edge_fallback", {})
            paths = incoming.get("paths", [])
            self.assertTrue(paths)
            self.assertEqual(paths[0]["runtime_observation"], "unknown")
            self.assertEqual(paths[0]["route_direction"], "source_to_candidate")
            self.assertEqual(
                paths[0]["edges"][0]["metadata"]["derivation"],
                "ast_constructor_call",
            )

            source.write_text(
                "class _MacBoundedArtifactWriter:\n"
                "    def __init__(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            candidate["source_sha256"] = digest
            candidate["source_pointer"]["source_sha256"] = digest
            projection["source_candidate_manifest"][0]["source_sha256"] = digest
            summary = PECSServiceFacade._attach_indexed_child_exact_graph_evidence(
                projection, root, query,
            )
            self.assertEqual(summary["state"], "advisory_route_unavailable")
            self.assertEqual(summary["static_route_count"], 0)
            self.assertFalse(candidate["recommendation"])
            self.assertEqual(
                candidate["nested_child_static_wiring_state"],
                "advisory_route_unavailable",
            )
            self.assertEqual(
                candidate["candidate_bound_evidence"]["candidate_wiring"]["paths"],
                [],
            )

    def test_ownership_slot_promotes_only_current_ast_verified_graph_class(self):
        query = "Where is the PDF viewer implemented?"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "Qt" / "qt_large_pdf_viewer.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                "class QtLargePDFViewer:\n"
                "    pass\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            candidate_id = "PECS_ID:Qt.qt_large_pdf_viewer.QtLargePDFViewer"
            span = {"start": 1, "end": 2}
            caller_id = "PECS_ID:MainAppUI._open_pdf_in_tab"
            route = {
                "state": "available_static_possible_wiring",
                "route_direction": "source_to_candidate",
                "runtime_observation": "unknown",
                "candidate_node_id": candidate_id,
                "path_target_node_id": candidate_id,
                "node_ids": [caller_id, candidate_id],
                "nodes": [{"node_id": caller_id}, {"node_id": candidate_id}],
                "edges": [{
                    "source_node_id": caller_id,
                    "target_node_id": candidate_id,
                    "edge_type": "method_call",
                    "direction": "directed",
                    "callsite_line": 8669,
                    "metadata": {"derivation": "ast_constructor_call"},
                }],
            }
            candidate = {
                "candidate_id": candidate_id,
                "node_id": candidate_id,
                "workspace_root": str(root),
                "candidate_kind": "current_source",
                "file": "Qt/qt_large_pdf_viewer.py",
                "probable_file": "Qt/qt_large_pdf_viewer.py",
                "probable_class": "QtLargePDFViewer",
                "probable_method": "",
                "symbol_name": "QtLargePDFViewer",
                "node_type": "unknown",
                "line_range": span,
                "source_sha256": digest,
                "exact_symbol_matches": [],
                "candidate_bound_evidence": {
                    "matched_query_terms": ["pdf", "viewer"],
                    "source_provenance": {
                        "source_objects": {
                            candidate_id: {
                                "workspace_root": str(root),
                                "source_relative_path": "Qt/qt_large_pdf_viewer.py",
                                "source_range": span,
                                "current_source_sha256": digest,
                                "indexed_source_sha256": digest,
                                "class_name": "QtLargePDFViewer",
                            },
                        },
                    },
                    "candidate_wiring": {
                        "incoming_edge_fallback": {"paths": [route]},
                    },
                    "static_graph_evidence": {"graph_node_id": candidate_id},
                },
            }
            with patch.object(
                PECSLiteRuntimeAdapter,
                "_verified_callable_graph_paths",
                return_value=[{"state": "available_static_possible_wiring"}],
            ):
                selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                    [], [candidate], query, str(root), materialization_limit=12,
                )
            self.assertEqual(len(manifest), 1)
            self.assertEqual(counts["component_definition_slot_reserved"], candidate_id)
            self.assertEqual(counts["materialized_candidate_ids"], [candidate_id])
            self.assertEqual(selected[0]["node_type"], "class")
            self.assertEqual(selected[0]["probable_class"], "QtLargePDFViewer")
            self.assertEqual(
                manifest[0]["materialization_state"],
                "current_ast_definition_verified",
            )
            from integrations.pecs_context_validation import ContextValidityChecker
            checker = ContextValidityChecker(root, query=query)
            validation = checker.classify_source_candidates({
                "source_candidates": selected,
                "source_candidate_manifest": manifest,
                "source_candidate_manifest_summary": counts,
            })
            self.assertEqual(validation[0]["integrity"], "pass", validation[0]["reasons"])
            self.assertEqual(validation[0]["source_currentness"], "verified_current_source")
            from integrations.pecs_service_facade import _ranked_locality_candidates
            ranked = _ranked_locality_candidates({
                "canonical_query": {"issue": query},
                "source_candidates": selected,
                "workspace_evidence_scope": {
                    "source_workspace": str(root),
                    "child_code": {"index": {"state": "ready"}},
                },
            })
            self.assertEqual(ranked[0][1], candidate_id)

            candidate["source_pointer"] = {
                "workspace_root": str(root),
                "file": "Qt/qt_large_pdf_viewer.py",
                "line_range": span,
                "source_sha256": digest,
            }
            with patch.object(
                PECSLiteRuntimeAdapter,
                "_verified_callable_graph_paths",
                return_value=[{"state": "available_static_possible_wiring"}],
            ):
                pointer_selected, _manifest, pointer_counts = (
                    PECSLiteRuntimeAdapter._source_manifest_boundary(
                        [], [candidate], query, str(root), materialization_limit=12,
                    )
                )
            self.assertEqual(pointer_counts["component_definition_slot_reserved"], candidate_id)
            self.assertEqual(len(pointer_selected), 1)

            source.write_text("class DifferentViewer:\n    pass\n", encoding="utf-8")
            with patch.object(
                PECSLiteRuntimeAdapter,
                "_verified_callable_graph_paths",
                return_value=[{"state": "available_static_possible_wiring"}],
            ):
                stale_selected, _manifest, stale_counts = (
                    PECSLiteRuntimeAdapter._source_manifest_boundary(
                        [], [candidate], query, str(root), materialization_limit=12,
                    )
                )
            self.assertNotIn(candidate_id, stale_counts["materialized_candidate_ids"])
            self.assertEqual(stale_selected, [])

    def test_ownership_query_reserves_one_wired_component_validation_slot(self):
        query = "Where is the PDF viewer implemented?"
        imperative = "Implement the PDF viewer feature"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            rows = []
            for index in range(12):
                row = _row(index, str(root))
                path = root / row["file"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "class PdfViewer:\n"
                    f"    def open_pdf_viewer_{index}(self):\n"
                    "        return True\n",
                    encoding="utf-8",
                )
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                row["source_sha256"] = digest
                row["source_index_sha256"] = digest
                row["source_pointer"]["source_sha256"] = digest
                row["probable_method"] = f"open_pdf_viewer_{index}"
                row["symbol_name"] = f"PdfViewer.open_pdf_viewer_{index}"
                row["matched_query_terms"] = ["pdf", "viewer"]
                row["matched_file_terms"] = ["pdf"]
                row["matched_class_terms"] = ["viewer"]
                row["matched_function_terms"] = ["pdf", "viewer"]
                row["exact_symbol_matches"] = []
                rows.append(row)

            component_file = "src/z_pdf_viewer_component.py"
            component_path = root / component_file
            component_path.write_text(
                "class QtLargePDFViewer_new_20251201:\n"
                "    pass\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(component_path.read_bytes()).hexdigest()
            component_id = "PECS_SOURCE_ID:component"
            span = {"start": 1, "end": 2}
            component = {
                "candidate_id": component_id,
                "node_id": component_id,
                "workspace_root": str(root),
                "candidate_kind": "current_source",
                "file": component_file,
                "probable_file": component_file,
                "probable_class": "QtLargePDFViewer_new_20251201",
                "probable_method": "",
                "symbol_name": "QtLargePDFViewer_new_20251201",
                "node_type": "unknown",
                "line_range": span,
                "source_sha256": digest,
                "source_index_sha256": digest,
                "source_pointer": {
                    "schema": "pecs.source_pointer.v1",
                    "workspace_root": str(root),
                    "file": component_file,
                    "line_range": span,
                    "node_id": component_id,
                    "source_sha256": digest,
                },
                "matched_query_terms": ["pdf", "viewer"],
                "matched_file_terms": ["pdf"],
                "matched_class_terms": ["pdf", "viewer"],
                "matched_function_terms": [],
                "matched_context": {
                    "file": ["pdf"], "class": ["pdf", "viewer"], "function": [],
                },
                "exact_symbol_matches": [],
            }
            component["candidate_bound_evidence"] = {
                "candidate_wiring": {
                    "incoming_edge_fallback": {
                        "paths": [{
                            "route_direction": "source_to_candidate",
                            "edges": [{
                                "metadata": {"derivation": "ast_constructor_call"},
                            }],
                        }],
                    },
                },
            }
            rows.append(component)

            with patch.object(
                PECSLiteRuntimeAdapter,
                "_verified_callable_graph_paths",
                return_value=[{"state": "available_static_possible_wiring"}],
            ):
                selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                    rows, rows, query, str(root), materialization_limit=12,
                )
                imperative_selected, _manifest, imperative_counts = (
                    PECSLiteRuntimeAdapter._source_manifest_boundary(
                        rows, rows, imperative, str(root), materialization_limit=12,
                    )
                )

            selected_ids = {
                str(row.get("candidate_id") or row.get("node_id") or "")
                for row in selected
            }
            imperative_ids = {
                str(row.get("candidate_id") or row.get("node_id") or "")
                for row in imperative_selected
            }
            self.assertEqual(len(manifest), 13)
            self.assertEqual(counts["materialization_limit"], 12)
            self.assertEqual(counts["component_definition_slot_reserved"], component_id)
            self.assertIn(component_id, selected_ids)
            self.assertNotIn(component_id, imperative_ids)
            self.assertIsNone(imperative_counts["component_definition_slot_reserved"])

    def test_manifest_does_not_attach_history_when_unavailable(self):
        root = str(Path("/workspace").resolve())
        rows = [_row(i, root) for i in range(15)]
        selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
            rows, [], "Open PDF viewer", root,
        )
        self.assertEqual(counts["materialized"], 12)
        self.assertTrue(all("history" not in item for item in manifest))
        self.assertTrue(all(item["materialization_state"] == "unvalidated_deferred" for item in manifest))
        self.assertEqual(len(selected), 12)

    def test_validator_and_sanitizer_actions_survive_materialization_limit(self):
        import ast

        query = "Locate the sequence validator and page-token sanitizer for table extraction"
        definitions = [
            "def _sanitize_page_token(value): return value",
            "def _validate_page_sequence(values): return bool(values)",
        ] + [
            f"def table_page_token_parser_{index}(value): return value"
            for index in range(11)
        ]
        source = "\n".join(definitions) + "\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            relative = "auto_toc_pipeline.py"
            path = root / relative
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            parsed = ast.parse(source)
            rows = []
            for index, node in enumerate(
                item for item in parsed.body if isinstance(item, ast.FunctionDef)
            ):
                node_id = f"PECS_SOURCE_ID:{index:024x}"
                span = {"start": node.lineno, "end": node.end_lineno}
                rows.append({
                    "candidate_id": node_id,
                    "node_id": node_id,
                    "candidate_kind": "current_source",
                    "file": relative,
                    "probable_file": relative,
                    "probable_method": node.name,
                    "symbol_name": node.name,
                    "node_type": "function",
                    "line_range": span,
                    "source_sha256": digest,
                    "source_index_sha256": digest,
                    "matched_query_terms": [
                        "sequence", "page", "token", "table", "extraction",
                    ],
                    "matched_context": {
                        "file": ["table", "extraction"],
                        "class": [],
                        "function": ["sequence", "page", "token"],
                    },
                    "source_pointer": {
                        "workspace_root": str(root),
                        "file": relative,
                        "line_range": span,
                        "source_sha256": digest,
                    },
                })

            selected, manifest, counts = PECSLiteRuntimeAdapter._source_manifest_boundary(
                rows, [], query, str(root), materialization_limit=12,
            )
            selected_ids = {row["candidate_id"] for row in selected}
            exact_targets = {
                row["candidate_id"]
                for row in rows
                if row["probable_method"] in {
                    "_sanitize_page_token", "_validate_page_sequence",
                }
            }
            self.assertEqual(len(manifest), 13)
            self.assertEqual(counts["materialization_limit"], 12)
            self.assertTrue(exact_targets.issubset(selected_ids))
            manifest_by_id = {row["candidate_id"]: row for row in manifest}
            self.assertIn("sanitize", manifest_by_id[next(
                row["candidate_id"] for row in rows
                if row["probable_method"] == "_sanitize_page_token"
            )]["matched_functional_actions"])
            self.assertIn("validate", manifest_by_id[next(
                row["candidate_id"] for row in rows
                if row["probable_method"] == "_validate_page_sequence"
            )]["matched_functional_actions"])

    def test_notes_static_route_and_cited_chat_read_survive_compaction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source_path = root / "Qt" / "notes_module_v2.py"
            source_path.parent.mkdir(parents=True)
            source_path.write_text(
                "class NotesModuleWindow:\n"
                "    def _complete_pending_context_notebook_selection(self):\n"
                "        return True\n",
                encoding="utf-8",
            )
            digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
            visible_id = (
                "PECS_ID:Qt.notes_module_v2."
                "NotesModuleWindow._complete_pending_context_notebook_selection"
            )
            selector_id = "PECS_SOURCE_ID:" + "n" * 48
            projection_id = "7c1a5f2d"
            cue = {
                "episode_id": "notes-regression-1",
                "reported_outcome": "regression_report",
                "source_role": "user",
                "source_pointer": {
                    "message_id": "message-notes",
                    "text_sha256": "a" * 64,
                },
                "candidate_linkage": "not_established",
                "candidate_ids": [],
                "inferred_candidate_ids": [],
                "signals": ["regression_report"],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
            }
            card = {
                "status": "partial",
                "candidate_routes": {
                    visible_id: [{
                        "nodes": [
                            {
                                "node_id": "caller",
                                "path": str(source_path),
                                "range": {"start": 21659, "end": 21680},
                                "symbol": "NotesModuleWindow._on_notebook_selected",
                            },
                            {
                                "node_id": "candidate",
                                "path": str(source_path),
                                "range": {"start": 21700, "end": 21715},
                                "symbol": (
                                    "NotesModuleWindow."
                                    "_complete_pending_context_notebook_selection"
                                ),
                            },
                        ],
                        "edges": [{
                            "type": "method_call",
                            "from_node_id": "caller",
                            "to_node_id": "candidate",
                            "callsite": str(source_path) + ":21671",
                        }],
                        "runtime_observation": "unknown",
                        "state": "available_static_possible_wiring",
                    }],
                },
                "candidates": [{
                    "candidate_id": visible_id,
                    "tier": "provisional",
                    "symbol": (
                        "NotesModuleWindow."
                        "_complete_pending_context_notebook_selection"
                    ),
                    "source": {
                        "absolute_path": str(source_path),
                        "range": {"start": 21700, "end": 21715},
                        "sha256": digest,
                    },
                    "score": 10.0,
                    "evidence": {
                        "physical": "verified_current",
                        "topology": "supported",
                        "runtime": "unknown",
                    },
                    "term_coverage": {
                        "matched": ["pending", "notebook", "selection"],
                    },
                    "wiring": "static_route:1;runtime:unknown",
                }],
                "history_evidence": {
                    "source_state": "ingested",
                    "candidate_linkage": "not_established",
                    "cues": [cue],
                    "cues_available": 1,
                },
            }
            manifest = [{
                "candidate_id": selector_id,
                "workspace_root": str(root),
                "file": "Qt/notes_module_v2.py",
                "source_sha256": digest,
                "line_range": {"start": 21700, "end": 21715},
                "probable_class": "NotesModuleWindow",
                "probable_method": "_complete_pending_context_notebook_selection",
            }]
            with patch.object(
                PECSServiceFacade,
                "compact_locality_card_v3",
                return_value=card,
            ):
                value = compact_consult_result(
                    {"status": "partial"},
                    projection_id=projection_id,
                    workspace_root=str(root),
                    retained_manifest=manifest,
                )

        # Match the compact JSON encoding used by the CLI and MCP wire paths.
        self.assertLessEqual(
            len(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8")),
            3000,
        )
        self.assertEqual(value["candidates"][0]["candidate_id"], visible_id)
        self.assertEqual(value["candidates"][0]["detail"]["selector_id"], selector_id)
        self.assertIn("static_route", value["candidates"][0]["wiring"])
        read = value["recommended_chat_reads"]["items"][0]
        cited_cue = value["history_cues"][read["cue_index"]]
        self.assertEqual(cited_cue["source_pointer"]["message_id"], "message-notes")


if __name__ == "__main__":
    unittest.main()
