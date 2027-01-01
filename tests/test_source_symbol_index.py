from __future__ import annotations

import json
import hashlib
import ast
import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.pecs_context_validation import (
    ContextValidityChecker,
    ProjectionRecoveryController,
)
from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_service_facade import PECSServiceFacade
from pecs_query.evidence_contract import query_requirements
from pecs_query.pipeline import PECSQueryPipeline
from pecs_query.query_parser import QueryParser
import runtime.workspace.source_symbol_index as source_symbol_index_module
from runtime.workspace.source_symbol_index import SourceSymbolIndex


class SourceSymbolIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "Qt").mkdir()
        self.source = self.root / "Qt" / "highlight_navigation_overlay.py"
        self.source.write_text(
            "class HighlightNavigationRail:\n"
            "    def navigate(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        self.index = SourceSymbolIndex.empty(self.root)
        self.index.update_file(self.source)

    def test_child_missing_index_materializes_only_requested_page_and_revalidates(self) -> None:
        with tempfile.TemporaryDirectory() as parent_dir:
            parent = Path(parent_dir).resolve()
            child = parent / "Child"
            source_dir = child / "src"
            source_dir.mkdir(parents=True)
            candidates = []
            for index in range(24):
                path = source_dir / f"viewer_{index:02}.py"
                path.write_text(
                    f"class PdfViewer{index}:\n"
                    f"    def open_pdf_viewer(self):\n"
                    f"        return {index}\n",
                    encoding="utf-8",
                )
                candidates.append(path)
            facade = PECSServiceFacade(str(parent))
            _scan, initial_candidates = facade._nested_source_discovery(child, "Open PDF viewer", max_candidates=12)
            _initial_page, initial_manifest, _counts = facade._nested_source_manifest_boundary(
                "Open PDF viewer", initial_candidates, child, offset=0, limit=12,
            )
            projection = {
                "canonical_query": {"issue": "Open PDF viewer"},
                "workspace_evidence_scope": {
                    "source_workspace": str(child),
                    "relationship": "nested_child",
                    "child_code": {"index": {"state": "missing"}},
                },
                "source_candidate_manifest": initial_manifest,
                "nested_source_candidates": [],
                "runtime_targets": [],
            }
            encoded = json.dumps(projection)
            facade._projections["child-page"] = (encoded, len(encoded.encode()))
            facade._projection_bytes = len(encoded.encode())

            scanned = []
            original = facade._nested_source_discovery

            def counted_discovery(root, query, max_candidates=12):
                result = original(root, query, max_candidates=max_candidates)
                scanned.extend(result[1])
                return result

            with patch.object(facade, "_nested_source_discovery", side_effect=counted_discovery):
                page = facade.projection(
                    "child-page", candidate_offset=0, candidate_limit=3,
                )
            self.assertEqual(len(scanned), 48)
            self.assertEqual(len(page["candidates"]), 3)
            self.assertTrue(all(item["line_range_currentness_at_retrieval"] == "verified_unchanged_since_consultation" for item in page["candidates"]))
            self.assertEqual(page["materialization_summary"]["fully_validated"], 3)
            self.assertEqual(page["materialization_summary"]["runtime_observation"], "unknown")

            selected_id = page["candidates"][0]["candidate_id"]
            selected_row = next(item for item in scanned if item["candidate_id"] == selected_id)
            selected_path = child / selected_row["file"]
            selected_path.write_text("class Removed:\n    pass\n", encoding="utf-8")
            stale_detail = facade.projection("child-page", candidate_id=selected_id)
            stale = stale_detail["candidate"]
            self.assertEqual(stale["candidate_id"], selected_id)
            self.assertEqual(stale["integrity"], "fail")
            self.assertEqual(stale["materialization_state"], "stale_or_rejected")
            self.assertEqual(stale["source_currentness"], "stale_or_rejected")
            self.assertEqual(stale["line_range_currentness_at_retrieval"], "stale_source_changed_since_consultation")
            self.assertIsNone(stale["current_line_range"])
            self.assertEqual(stale["source_sha256"], selected_row["source_sha256"])
            self.assertEqual(stale["current_source_sha256_at_retrieval"], hashlib.sha256(selected_path.read_bytes()).hexdigest())
            self.assertFalse(stale.get("recommendation", False))
            self.assertEqual(stale_detail["materialization_summary"]["rejected_or_stale"], 1)
            with self.assertRaisesRegex(LookupError, "Candidate not found in retained manifest"):
                facade.projection("child-page", candidate_id="unknown-candidate")


    def test_parent_deferred_page_requests_exact_cached_ids_and_rejects_substitution(self) -> None:
        with tempfile.TemporaryDirectory() as root_dir:
            root = Path(root_dir).resolve()
            rows = []
            fresh_rows = []
            for index in range(3):
                relative = f"src/viewer_{index}.py"
                digest = hashlib.sha256(f"source-{index}".encode()).hexdigest()
                row = {
                    "candidate_id": f"candidate-{index}", "workspace_root": str(root),
                    "file": relative, "source_sha256": digest,
                    "line_range": {"start": index + 1, "end": index + 3},
                    "probable_class": f"Viewer{index}", "probable_method": "open",
                    "node_type": "method",
                }
                rows.append(row)
                fresh_rows.append({
                    **row, "node_id": row["candidate_id"], "integrity": "pass",
                    "source_pointer": {
                        "workspace_root": str(root), "file": relative,
                        "line_range": row["line_range"], "source_sha256": digest,
                    },
                })
            projection = {
                "canonical_query": {"issue": "open viewer"}, "profile_class": "small",
                "workspace_root": str(root), "workspace_evidence_scope": {
                    "source_workspace": str(root), "relationship": "same_workspace",
                    "source_role": "parent_workspace",
                },
                "source_candidate_manifest": rows, "source_candidates": [],
            }
            encoded = json.dumps(projection)
            facade = PECSServiceFacade(str(root))
            facade._projections["parent-page"] = (encoded, len(encoded.encode()))
            facade._projection_bytes = len(encoded.encode())
            adapter = unittest.mock.Mock()
            adapter.build_projection_safe.return_value = {
                "source_candidates": fresh_rows[:2],
                "source_candidate_manifest_summary": {
                    "requested_candidate_ids": ["candidate-0", "candidate-1"],
                    "materialized_candidate_ids": ["candidate-0", "candidate-1"],
                },
            }
            with patch.object(facade, "_resolve_adapter", return_value=adapter):
                page = facade.projection("parent-page", candidate_offset=0, candidate_limit=2)
            kwargs = adapter.build_projection_safe.call_args.kwargs
            self.assertEqual(kwargs["candidate_ids"], ["candidate-0", "candidate-1"])
            self.assertEqual(kwargs["candidate_offset"], 0)
            self.assertEqual(kwargs["candidate_limit"], 2)
            self.assertTrue(kwargs["no_write"])
            self.assertEqual([row["candidate_id"] for row in page["candidates"]], ["candidate-0", "candidate-1"])
            self.assertEqual(page["materialization_summary"]["materialized_candidate_ids"], ["candidate-0", "candidate-1"])

            adapter.build_projection_safe.return_value = {
                "source_candidates": [fresh_rows[0], fresh_rows[2]],
                "source_candidate_manifest_summary": {},
            }
            with patch.object(facade, "_resolve_adapter", return_value=adapter):
                with self.assertRaisesRegex(LookupError, "stale or missing"):
                    facade.projection("parent-page", candidate_offset=0, candidate_limit=2)

    def test_exact_symbol_returns_current_source_not_runtime_target(self) -> None:
        candidates, status = self.index.resolve_explicit_symbols(
            "Find HighlightNavigationRail"
        )

        self.assertEqual(status["state"], "matched")
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["file"], "Qt/highlight_navigation_overlay.py")
        self.assertEqual(candidate["probable_class"], "HighlightNavigationRail")
        self.assertEqual(candidate["probable_method"], "")
        self.assertEqual(candidate["line_range"], {"start": 1, "end": 3})
        self.assertEqual(candidate["candidate_kind"], "current_source")
        self.assertFalse(candidate["advisory"])
        self.assertEqual(candidate["runtime_status"], "not_established")
        self.assertEqual(
            candidate["source_pointer"]["source_sha256"],
            candidate["source_sha256"],
        )

    def test_module_qualified_top_level_function_resolves_in_named_module(self) -> None:
        module = self.root / "auto_toc_camlt.py"
        module.write_text(
            "def extract_toc_from_pdf(document):\n"
            "    return document\n",
            encoding="utf-8",
        )
        unrelated = self.root / "other_module.py"
        unrelated.write_text(
            "def extract_toc_from_pdf(document):\n"
            "    return None\n",
            encoding="utf-8",
        )
        self.index.update_file(module)
        self.index.update_file(unrelated)

        candidates, status = self.index.resolve_explicit_symbols(
            "Trace auto_toc_camlt.extract_toc_from_pdf"
        )

        self.assertEqual(status["state"], "matched")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["file"], "auto_toc_camlt.py")
        self.assertEqual(candidates[0]["symbol_name"], "extract_toc_from_pdf")
        self.assertEqual(
            candidates[0]["exact_symbol_matches"],
            ["auto_toc_camlt.extract_toc_from_pdf"],
        )

    def test_duplicate_physical_definitions_keep_distinct_source_ids_and_bindings(self) -> None:
        duplicate = self.root / "Qt" / "duplicate_render.py"
        duplicate.write_text(
            "def render():\n    return 1\ndef render():\n    return 2\n",
            encoding="utf-8",
        )
        self.index.update_file(duplicate)
        candidates, status = self.index.discover_query_terms(["render"])
        candidates = [item for item in candidates if item["file"] == "Qt/duplicate_render.py"]
        self.assertEqual(status["state"], "matched")
        self.assertEqual(len(candidates), 2)
        self.assertNotEqual(candidates[0]["candidate_id"], candidates[1]["candidate_id"])
        self.assertEqual([item["source_binding"]["state"] for item in candidates], ["shadowed", "effective"])
        self.assertEqual([item["line_range"]["start"] for item in candidates], [1, 3])

    def test_toc_normalization_query_matches_source_filename_and_callable_terms(self) -> None:
        source = self.root / "auto_toc_camlt.py"
        source.write_text(
            "def normalize_page_token(value):\n"
            "    return value\n"
            "\n"
            "def _extract_with_opencv_grid():\n"
            "    def _validate_page_sequence(page, previous):\n"
            "        return page > previous\n"
            "    return _validate_page_sequence(1, 0)\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(source)
        query = (
            "In Auto-TOC, where does page-label normalization or inference use "
            "the surrounding Arabic-number sequence? Locate the current implementation."
        )
        candidates, status = index.discover_query_terms(QueryParser.parse(query).terms)
        self.assertEqual(status["state"], "matched")
        normalizer = next(row for row in candidates if row["probable_method"] == "normalize_page_token")
        validator = next(row for row in candidates if row["probable_method"] == "_validate_page_sequence")
        self.assertIn("auto_toc", normalizer["matched_file_terms"])
        self.assertIn("normalization", normalizer["matched_query_concepts"])
        self.assertIn("auto_toc", validator["matched_file_terms"])
        self.assertIn("sequence", validator["matched_function_terms"])
        self.assertIn("normalization", normalizer["matched_query_concepts"])
        self.assertIn("page-label", validator["matched_query_concepts"])

    def test_compound_auto_toc_filename_evidence_passes_current_source_validation(self) -> None:
        source = self.root / "Qt" / "auto_toc_camlt.py"
        source.write_text(
            "class AutoTOCDialog:\n"
            "    def normalize_page(self, value):\n"
            "        return value\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(source)
        query = "In Auto-TOC, where is page normalization implemented?"
        candidates, status = index.discover_query_terms(QueryParser.parse(query).terms)
        self.assertEqual(status["state"], "matched")
        candidate = next(
            row for row in candidates
            if row.get("probable_method") == "normalize_page"
        )
        candidate.update({
            "candidate_kind": "current_source",
            "source_match_type": "query_term_overlap",
            "authority_type": "advisory",
            "advisory": True,
            "runtime_status": "not_established",
        })
        self.assertIn("auto_toc", candidate["matched_file_terms"])

        validation = ContextValidityChecker(
            self.root, query=query, source_symbol_index=index,
        ).classify_source_candidates({"source_candidates": [candidate]})[0]
        self.assertEqual(validation["integrity"], "pass", validation["reasons"])
        self.assertEqual(validation["source_currentness"], "verified_current_source")

    def test_nested_callable_validation_keeps_qualified_enclosing_scope_terms(self) -> None:
        source = self.root / "auto_toc_camlt_v5_dialog_pipeline.py"
        source.write_text(
            "def _extract_with_opencv_grid():\n"
            "    def _sanitize_page_token(value):\n"
            "        return value\n"
            "    return _sanitize_page_token('1')\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(source)
        query = "OpenCV page token sanitize"
        candidates, status = index.discover_query_terms(QueryParser.parse(query).terms)
        self.assertEqual(status["state"], "matched")
        candidate = next(
            row for row in candidates
            if row.get("probable_method") == "_sanitize_page_token"
        )
        self.assertIn("opencv", candidate["matched_function_terms"])
        candidate.update({
            "candidate_kind": "current_source",
            "source_match_type": "query_term_overlap",
            "authority_type": "advisory",
            "advisory": True,
            "runtime_status": "not_established",
        })
        state = ContextValidityChecker(
            self.root, query=query, source_symbol_index=index,
        ).classify_source_candidates({"source_candidates": [candidate]})[0]
        self.assertEqual(state["integrity"], "pass", state["reasons"])
        self.assertEqual(state["source_currentness"], "verified_current_source")

    def test_query_term_discovery_returns_advisory_current_source_without_score(self) -> None:
        candidates, status = self.index.discover_query_terms(
            ["navigation", "rail", "navigate"]
        )

        self.assertEqual(status["state"], "matched")
        self.assertEqual(len(candidates), 2)
        candidate = next(
            item for item in candidates
            if item["symbol_name"] == "HighlightNavigationRail.navigate"
        )
        self.assertEqual(candidate["candidate_kind"], "nested_source_discovery")
        self.assertEqual(candidate["matched_query_terms"], ["navigate", "navigation", "rail"])
        self.assertEqual(candidate["line_range"], {"start": 2, "end": 3})
        self.assertEqual(candidate["source_currentness"], "observed_current_at_consultation")
        self.assertNotIn("relevance_score", candidate)
        self.assertEqual(candidate["topology_state"], "unknown_child_index_missing")

    def test_query_discovery_reuses_repeated_tokenization_without_reusing_snapshots(self) -> None:
        paths = []
        for number in range(12):
            path = self.root / f"viewer_copy_{number}.py"
            path.write_text(
                "class PdfViewerController:\n"
                "    def open_pdf_viewer(self, path):\n"
                "        return path\n",
                encoding="utf-8",
            )
            paths.append(path)
        index = SourceSymbolIndex.empty(self.root)
        index.update_files(paths)

        with patch.object(
            source_symbol_index_module,
            "words",
            wraps=source_symbol_index_module.words,
        ) as token_words, patch.object(
            source_symbol_index_module,
            "source_snapshot",
            wraps=source_symbol_index_module.source_snapshot,
        ) as snapshots:
            candidates, status = index.discover_query_terms(["pdf", "viewer"])

        self.assertEqual(status["state"], "matched")
        snapshots.assert_not_called()
        self.assertEqual(len(candidates), 12)
        self.assertLess(token_words.call_count, len(paths) * 6)
        self.assertTrue(all(item["source_sha256"] for item in candidates))

    def test_query_discovery_reuses_indexed_ast_only_after_fresh_hash_match(self) -> None:
        paths = []
        for number in range(8):
            path = self.root / f"pdf_viewer_copy_{number}.py"
            path.write_text(
                "class PdfViewer:\n"
                "    def load_pdf(self, source):\n"
                "        return source\n",
                encoding="utf-8",
            )
            paths.append(path)
        index = SourceSymbolIndex.empty(self.root)
        index.update_files(paths)

        with patch.object(source_symbol_index_module, "source_snapshot") as snapshot:
            current, status = index.discover_query_terms(["pdf", "viewer"])
        self.assertEqual(status["stale_file_count"], 0)
        self.assertEqual(len(current), 12)
        snapshot.assert_not_called()

        changed = paths[0]
        changed.write_text(
            "class PdfViewer:\n"
            "    def unrelated(self, source):\n"
            "        return source\n",
            encoding="utf-8",
        )
        after_edit, status = index.discover_query_terms(["pdf", "viewer"])
        self.assertEqual(status["stale_file_count"], 1)
        self.assertEqual({row["file"] for row in after_edit},
                         {str(path.relative_to(self.root)) for path in paths})
        self.assertNotIn("load_pdf", {row["symbol_name"] for row in after_edit
                                      if row["file"] == str(changed.relative_to(self.root))})

    def test_changed_hash_query_returns_current_range_not_indexed_range(self) -> None:
        source = self.root / "pdf_viewer_refresh.py"
        source.write_text(
            "class PdfViewer:\n"
            "    def load_pdf(self, source):\n"
            "        return source\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(source)

        source.write_text(
            "# inserted before symbol\n"
            "class PdfViewer:\n"
            "    def load_pdf(self, source):\n"
            "        return source\n",
            encoding="utf-8",
        )
        rows, status = index.discover_query_terms(["pdf", "viewer"])
        current = next(row for row in rows if row["file"] == source.name
                       and row["symbol_name"] == "PdfViewer.load_pdf")

        self.assertEqual(current["line_range"], {"start": 3, "end": 4})
        self.assertEqual(current["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual(status["stale_file_count"], 1)

    def test_nested_source_refresh_after_rename_and_new_file_is_visible(self) -> None:
        root = self.root / "Beta 2"
        root.mkdir()
        old = root / "a_pdf_viewer.py"
        old.write_text(
            "class PdfViewer:\n    def load_pdf(self, source):\n        return source\n",
            encoding="utf-8",
        )
        before_status, before = PECSServiceFacade._nested_source_discovery(root, "PDF viewer")
        self.assertTrue(any(row["file"] == old.name for row in before))

        renamed = root / "z_pdf_viewer_current.py"
        old.rename(renamed)
        fresh = root / "zz_pdf_viewer_new.py"
        fresh.write_text(
            "class PdfViewer:\n    def open_pdf_viewer(self, source):\n        return source\n",
            encoding="utf-8",
        )
        after_status, after = PECSServiceFacade._nested_source_discovery(root, "PDF viewer")
        files = {row["file"] for row in after}
        self.assertNotIn(old.name, files)
        self.assertIn(renamed.name, files)
        self.assertIn(fresh.name, files)
        self.assertEqual(before_status["scope"], "nested_child_current_source_only")
        self.assertEqual(after_status["scope"], "nested_child_current_source_only")
        self.assertEqual(after_status["static_topology"], "unknown_child_index_missing")

    def test_query_discovery_keeps_identical_content_in_distinct_physical_copies(self) -> None:
        first = self.root / "copy_a" / "viewer.py"
        second = self.root / "copy_b" / "viewer.py"
        first.parent.mkdir()
        second.parent.mkdir()
        code = "class PdfViewer:\n    def load_pdf(self, source):\n        return source\n"
        first.write_text(code, encoding="utf-8")
        second.write_text(code, encoding="utf-8")
        index = SourceSymbolIndex.empty(self.root)
        index.update_files([first, second])

        rows, _status = index.discover_query_terms(["pdf", "viewer"])
        by_file = {row["file"]: row for row in rows}
        self.assertEqual(by_file["copy_a/viewer.py"]["source_sha256"],
                         by_file["copy_b/viewer.py"]["source_sha256"])
        self.assertNotEqual(by_file["copy_a/viewer.py"]["node_id"],
                            by_file["copy_b/viewer.py"]["node_id"])

    def test_nested_source_discovery_reports_lexical_candidate_truncation(self) -> None:
        root = self.root / "Beta 2"
        root.mkdir()
        for number in range(16):
            (root / f"a_pdf_candidate_{number:02}.py").write_text(
                "class PDFViewer:\n"
                "    def load_pdf(self, path):\n        return path\n",
                encoding="utf-8",
            )
        active = root / "z_qt_large_pdf_viewer_new_20251201.py"
        active.write_text(
            "class PDFViewer:\n"
            "    def load_pdf(self, path):\n        return path\n",
            encoding="utf-8",
        )

        summary, candidates = PECSServiceFacade._nested_source_discovery(
            root, "PDF viewer", max_candidates=12
        )

        self.assertEqual(len(candidates), 17)
        self.assertEqual(summary["candidate_limit"], 12)
        self.assertFalse(summary["truncated"])
        self.assertEqual(summary["omitted_candidate_count"], 0)
        self.assertEqual(summary["static_topology"], "unknown_child_index_missing")
        active_rows = [
            item for item in candidates
            if item["file"] == "z_qt_large_pdf_viewer_new_20251201.py"
        ]
        # With identical lexical/source evidence the bounded source-only API has
        # no basis to choose one physical copy as active. Inclusion is advisory;
        # omission is explicit, and neither case establishes child runtime.
        self.assertTrue(not active_rows or all(
            item["candidate_kind"] == "nested_source_discovery"
            and item["runtime_state"] == "unknown"
            for item in active_rows
        ))

    def test_equal_evidence_copies_beyond_lexical_rank_76_remain_unresolved(self) -> None:
        root = self.root / "ranked-child"
        root.mkdir()
        for number in range(75):
            (root / f"a_pdf_viewer_copy_{number:03}.py").write_text(
                "class PDFViewer:\n"
                "    def open_viewer(self, payload):\n        return payload\n",
                encoding="utf-8",
            )
        strong = root / "z_qt_large_pdf_viewer_new_20251201.py"
        strong.write_text(
            "class PDFViewer:\n"
            "    def load_pdf(self, payload):\n"
            "        return payload.open_pdf(viewer=payload)\n",
            encoding="utf-8",
        )
        for number in range(4):
            (root / f"zz_pdf_viewer_copy_{number:03}.py").write_text(
                "class PDFViewer:\n"
                "    def open_viewer(self, payload):\n        return payload\n",
                encoding="utf-8",
            )

        _summary, source_rows = PECSServiceFacade._nested_source_discovery(
            root, "PDF viewer", max_candidates=12
        )
        position = next(i for i, row in enumerate(source_rows, 1)
                        if row["file"] == strong.name)
        self.assertEqual(position, 76)
        source_hash = source_rows[position - 1]["source_sha256"]
        for row in source_rows:
            row["integrity"] = "pass"
            row["source_currentness"] = "observed_current_at_consultation"
            row["source_pointer"]["source_sha256"] = row["source_sha256"]
            row["candidate_bound_evidence"]["source_provenance"] = {
                "source_objects": {row["node_id"]: {
                    "source_currentness": "matches_indexed_source",
                    "current_source_sha256": row["source_sha256"],
                    "indexed_source_sha256": row["source_sha256"],
                    "source_range": dict(row["line_range"]),
                }}
            }
        query = "PDF viewer"
        page, page_summary = PECSServiceFacade._score_and_page_nested_source_candidates(
            query, source_rows, candidate_limit=12
        )

        self.assertEqual(page_summary["scored_candidate_count"], 80)
        self.assertEqual(page_summary["omitted_candidate_count"], 68)
        self.assertEqual(page[0]["evidence_score"]["value"],
                         page[1]["evidence_score"]["value"])
        self.assertEqual(page[0]["source_sha256"], page[1]["source_sha256"])
        self.assertEqual(page[0]["runtime_state"], "unknown")
        self.assertEqual(page[1]["runtime_state"], "unknown")
        self.assertNotEqual(page[0]["file"], page[1]["file"])
        self.assertEqual(page[0]["candidate_kind"], "nested_source_discovery")
        self.assertEqual(page[1]["candidate_kind"], "nested_source_discovery")
        # With equal source evidence, selection is deterministic but not an
        # active-copy judgment. This late physical copy may be omitted by the
        # page, and the omission count makes that incompleteness explicit.
        self.assertNotIn(strong.name, {row["file"] for row in page})
        self.assertTrue(all(row["candidate_kind"] == "nested_source_discovery"
                            and row["runtime_state"] == "unknown"
                            for row in page))
        self.assertEqual(page_summary["truncated"], True)

    def test_source_only_candidates_beyond_rank_76_stay_provisional(self) -> None:
        root = self.root / "ranked-child-evidence"
        root.mkdir()
        query = "PDF viewer render pages handle mouse selection events in the PDF workspace"
        generic = "class PDFViewer:\n    def load_pdf(self, payload):\n        return payload\n"
        for number in range(79):
            (root / f"a_pdf_viewer_copy_{number:03}.py").write_text(generic, encoding="utf-8")
        current_copy = root / "z_qt_large_pdf_viewer_new_20251201.py"
        current_copy.write_text(
            "class PDFViewer:\n"
            "    def load_pdf(self, payload):\n"
            "        return render_pages(handle_mouse_selection_events(workspace_pdf_viewer(payload)))\n",
            encoding="utf-8",
        )

        scan, source_rows = PECSServiceFacade._nested_source_discovery(root, query)
        late = next(row for row in source_rows if row["file"] == current_copy.name
                    and row["symbol_name"] == "PDFViewer.load_pdf")
        self.assertGreater(source_rows.index(late) + 1, 76)
        self.assertEqual(scan["static_topology"], "unknown_child_index_missing")
        self.assertEqual(scan["runtime_observation"], "unknown")

        page, page_summary = PECSServiceFacade._score_and_page_nested_source_candidates(
            query, source_rows, 12, workspace_root=str(root)
        )
        self.assertEqual(page_summary["scored_candidate_count"], len(source_rows))
        self.assertEqual(page_summary["omitted_candidate_count"], len(source_rows) - 12)
        self.assertTrue(page_summary["truncated"])
        self.assertEqual(page[0]["runtime_state"], "unknown")
        self.assertEqual(page[0]["topology_state"], "unknown_child_index_missing")
        self.assertTrue(all(row["candidate_kind"] == "nested_source_discovery"
                            and row["recommendation"] is False for row in page))

    def test_camel_case_symbol_query_outranks_generic_selection_match(self) -> None:
        generic_source = self.root / "Qt" / "selection_menu.py"
        generic_source.write_text(
            "class SelectionController:\n"
            "    def update_selection(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        for number in range(13):
            decoy_source = (
                self.root / "noise" / "highlight_navigation_rail_selection_wrong_place"
                / f"candidate_{number}.py"
            )
            decoy_source.parent.mkdir(parents=True, exist_ok=True)
            decoy_source.write_text(
                "class HighlightNavigationRailSelectionWrongPlace:\n"
                "    def unrelated(self):\n"
                "        return True\n",
                encoding="utf-8",
            )
        self.index.update_file(generic_source)

        query = "The HighlightNavigationRail appears in the wrong place after changing a selection"
        parsed = QueryParser.parse(query)
        candidates, status = self.index.discover_query_terms(parsed.terms)

        self.assertIn("highlightnavigationrail", parsed.terms)
        self.assertTrue({"highlight", "navigation", "rail"} <= set(parsed.terms))
        self.assertEqual(status["state"], "matched")
        self.assertEqual(candidates[0]["symbol_name"], "HighlightNavigationRail")
        self.assertEqual(
            candidates[0]["matched_query_terms"],
            ["highlight", "navigation", "rail"],
        )
        self.assertIn("SelectionController", {item["symbol_name"] for item in candidates})

    def test_workspace_scan_excludes_packaged_app_copies(self) -> None:
        from runtime.workspace.workspace_scanner import scan_workspace_source_files

        source = self.root / "Qt" / "package_scan_probe.py"
        source.write_text("def source_probe(): pass\n", encoding="utf-8")
        package = self.root / "internal_test_builds" / "Reader.APP" / "Contents" / "Resources"
        package.mkdir(parents=True)
        packaged = package / source.name
        packaged.write_bytes(source.read_bytes())

        discovered = scan_workspace_source_files(self.root)

        self.assertIn(source, discovered)
        self.assertNotIn(packaged, discovered)

    def test_nested_scan_preserves_exact_symbol_as_a_distinct_advisory_match(self) -> None:
        generic_source = self.root / "Qt" / "selection_menu.py"
        generic_source.write_text(
            "class SelectionController:\n"
            "    def update_selection(self):\n"
            "        return True\n",
            encoding="utf-8",
        )

        summary, candidates = PECSServiceFacade._nested_source_discovery(
            self.root,
            "The HighlightNavigationRail appears in the wrong place after changing a selection",
        )

        self.assertEqual(candidates[0]["symbol_name"], "HighlightNavigationRail")
        self.assertEqual(candidates[0]["match_basis"], "exact_current_source_symbol")
        self.assertEqual(
            candidates[0]["exact_symbol_matches"], ["HighlightNavigationRail"]
        )
        self.assertEqual(candidates[0]["candidate_kind"], "nested_source_discovery")
        self.assertTrue(candidates[0]["advisory"])
        self.assertEqual(candidates[0]["runtime_state"], "unknown")
        self.assertEqual(candidates[0]["matched_query_terms"],
                         ["highlight", "navigation", "rail"])
        self.assertEqual(candidates[0]["source_currentness"],
                         "observed_current_at_consultation")
        self.assertEqual(
            candidates[0]["source_pointer"]["line_range"],
            candidates[0]["line_range"],
        )
        self.assertEqual(len(candidates[0]["source_pointer"]["source_sha256"]), 64)
        self.assertEqual(candidates[0]["source_pointer"]["file"],
                         "Qt/highlight_navigation_overlay.py")
        self.assertEqual(summary["exact_symbol_match_count"], 1)
        self.assertEqual(summary["score"], "not_computed")
        self.assertEqual(summary["static_topology"], "unknown_child_index_missing")
        self.assertFalse(summary["parent_graph_used"])

        card = PECSServiceFacade.compact_locality_card_v1(
            {
                "status": "partial",
                "canonical_query": {
                    "issue": "The HighlightNavigationRail appears in the wrong place after changing a selection"
                },
                "locality_assessment": {"state": "insufficient_locality"},
                "nested_source_candidates": candidates,
                "workspace_evidence_scope": {
                    "source_workspace": str(self.root),
                    "source_role": "branch_or_test_child",
                    "child_code": {
                        "index": {"state": "missing"},
                        "source_scan": summary,
                    },
                    "parent_history": {
                        "source_state": "unknown",
                        "decision_history": {"reports": []},
                    },
                },
            },
            "nested-exact-symbol-test",
        )
        self.assertIn("exact:HighlightNavigationRail",
                      card["human_readable_projection"])
        exact_reference = card["exact_symbol_references"][0]
        self.assertEqual(exact_reference["symbol"], "HighlightNavigationRail")
        self.assertEqual(exact_reference["exact_symbol_matches"],
                         ["HighlightNavigationRail"])
        self.assertEqual(exact_reference["status"],
                         "exact_current_source_reference_only")
        self.assertEqual(exact_reference["wiring"], "not_established")
        self.assertEqual(exact_reference["source_ref"]["absolute_path"],
                         str(self.source))

    def test_terms_across_module_path_and_function_rank_related_notes_candidate(self) -> None:
        notes_source = self.root / "app" / "notes_module.py"
        notes_source.parent.mkdir(parents=True)
        notes_source.write_text(
            "class NotesPanel:\n"
            "    def add_annotation(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        pdf_source = self.root / "app" / "pdf_reader.py"
        pdf_source.write_text(
            "class PdfReader:\n"
            "    def add_annotation(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_files([notes_source, pdf_source])

        candidates, _ = index.discover_query_terms(
            QueryParser.parse("In the notes module, annotation is misplaced").terms
        )

        self.assertEqual(candidates[0]["file"], "app/notes_module.py")
        self.assertEqual(candidates[0]["symbol_name"], "NotesPanel.add_annotation")
        self.assertEqual(candidates[0]["matched_query_terms"], ["annotation", "notes"])
        self.assertEqual(candidates[0]["matched_file_terms"], ["notes"])
        self.assertEqual(candidates[0]["matched_function_terms"], ["annotation"])
        self.assertEqual(candidates[0]["ranking_basis"],
                         "distinct query-term coverage plus matched file/class/function "
                         "dimensions; at least one AST identifier term is required")
        pdf = next(item for item in candidates if item["file"] == "app/pdf_reader.py")
        self.assertEqual(pdf["matched_query_terms"], ["annotation"])
        self.assertEqual(candidates[0]["matched_context_dimensions"], ["file", "class", "function"])
        self.assertEqual(candidates[0]["context_match_count"], 3)
        self.assertEqual(pdf["matched_context_dimensions"], ["function"])

    def test_contextual_dimensions_contribute_to_comparative_evidence_score(self) -> None:
        def candidate(node_id, file, terms, context):
            line_range = {"start": 1, "end": 2}
            return {
                "node_id": node_id,
                "file": file,
                "integrity": "pass",
                "source_sha256": "same-hash",
                "source_pointer": {"file": file, "line_range": line_range,
                                   "source_sha256": "same-hash"},
                "line_range": line_range,
                "matched_query_terms": terms,
                "matched_context": context,
            }

        projection = {
            "source_candidates": [
                candidate("pdf", "app/pdf_reader.py", ["annotation"],
                          {"file": [], "class": [], "function": ["annotation"]}),
                candidate("notes", "app/notes_module.py", ["notes", "annotation"],
                          {"file": ["notes"], "class": [], "function": ["annotation"]}),
            ],
            "runtime_targets": [],
            "locality_assessment": {"acceptance_state": "not_established"},
        }

        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)

        notes, pdf = projection["source_candidates"]
        self.assertEqual(notes["evidence_score"]["query_match_points"], 2)
        self.assertEqual(notes["evidence_score"]["context_match_points"], 2)
        self.assertEqual(notes["evidence_score"]["value"], 5)
        self.assertEqual(notes["evidence_score"]["matched_context_dimensions"],
                         ["file", "function"])
        self.assertEqual(pdf["evidence_score"]["query_match_points"], 1)
        self.assertEqual(pdf["evidence_score"]["context_match_points"], 1)
        self.assertEqual(pdf["evidence_score"]["value"], 3)
        self.assertEqual(projection["locality_assessment"]["acceptance_state"],
                         "not_established")

    def test_candidate_code_name_cache_parses_once_per_current_physical_file(self) -> None:
        root = self.root / "score-cache"
        query_files = 4
        candidates_per_file = 24
        projections = []
        source_hashes = {}
        for file_index in range(query_files):
            relative = f"src/copy_{file_index}.py"
            source_path = root / relative
            source_path.parent.mkdir(parents=True, exist_ok=True)
            lines = ["import cv2"]
            spans = []
            for function_index in range(candidates_per_file):
                method = f"extract_opencv_table_grid_{function_index:02}"
                start = len(lines) + 1
                lines.extend([
                    f"def {method}(image):",
                    "    grid = cv2.find_grid(image)",
                    "    return cv2.extract_table(grid)",
                    "",
                ])
                spans.append((method, start, len(lines) - 1))
            source = "\n".join(lines) + "\n"
            source_path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
            source_hashes[relative] = digest
            targets = []
            for method, start, end in spans:
                node_id = f"PECS_SOURCE_ID:{file_index}:{method}"
                span = {"start": start, "end": end}
                targets.append({
                    "node_id": node_id,
                    "candidate_id": node_id,
                    "candidate_kind": "current_source",
                    "file": relative,
                    "probable_file": relative,
                    "probable_method": method,
                    "symbol_name": method,
                    "node_type": "function",
                    "line_range": span,
                    "source_sha256": digest,
                    "integrity": "pass",
                    "source_currentness": "observed_current_at_consultation",
                    "matched_query_terms": ["opencv", "table", "grid", "extraction"],
                    "matched_context": {"file": [], "class": [], "function": []},
                    "source_pointer": {
                        "workspace_root": str(root),
                        "file": relative,
                        "line_range": span,
                        "source_sha256": digest,
                    },
                    "candidate_bound_evidence": {
                        "source_provenance": {"source_objects": {node_id: {
                            "source_currentness": "matches_indexed_source",
                            "current_source_sha256": digest,
                            "indexed_source_sha256": digest,
                            "source_range": span,
                        }}},
                        "evidence_coverage": {
                            "static_topology": {"state": "unknown"},
                            "runtime_observation": {"state": "unknown"},
                        },
                        "historical_evidence": {"state": "unknown", "records": []},
                    },
                })
            if not projections:
                projections.append({
                    "workspace_root": str(root),
                    "canonical_query": {"issue": "OpenCV table grid extraction"},
                    "runtime_targets": [],
                    "source_candidates": [],
                    "locality_assessment": {
                        "state": "candidate", "acceptance_state": "not_established",
                    },
                })
            projections[0]["source_candidates"].extend(targets)

        def run_score(projection, *, use_cache):
            calls = {"parse": 0, "read": 0}
            real_parse = ast.parse
            real_read_bytes = Path.read_bytes
            real_helper = PECSLiteRuntimeAdapter._verified_candidate_code_names

            def counted_parse(*args, **kwargs):
                calls["parse"] += 1
                return real_parse(*args, **kwargs)

            def counted_read(path):
                calls["read"] += 1
                return real_read_bytes(path)

            def uncached_helper(projection_arg, target, source_range, expected_hash,
                                parse_cache=None, source_snapshot_cache=None):
                return real_helper(
                    projection_arg, target, source_range, expected_hash,
                    parse_cache=None,
                )

            started = time.perf_counter()
            helper_patch = (
                patch.object(
                    PECSLiteRuntimeAdapter, "_verified_candidate_code_names",
                    staticmethod(real_helper if use_cache else uncached_helper),
                )
            )
            with patch.object(ast, "parse", counted_parse), \
                    patch.object(Path, "read_bytes", counted_read), helper_patch:
                PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(
                    projection,
                    source_snapshot_cache={} if use_cache else None,
                )
            elapsed = time.perf_counter() - started
            rows = [{
                "node_id": target.get("node_id"),
                "evidence_rank": target.get("evidence_rank"),
                "evidence_score": target.get("evidence_score"),
                "matched_code_terms": target.get("matched_code_terms"),
                "matched_query_terms": target.get("matched_query_terms"),
                "history": target.get("candidate_bound_evidence", {}).get(
                    "historical_evidence"
                ),
                "wiring": target.get("candidate_bound_evidence", {}).get(
                    "candidate_wiring"
                ),
            } for target in projection["source_candidates"]]
            return calls, elapsed, rows

        uncached_projection = copy.deepcopy(projections[0])
        cached_projection = copy.deepcopy(projections[0])
        uncached_calls, uncached_elapsed, uncached_rows = run_score(
            uncached_projection, use_cache=False
        )
        cached_calls, cached_elapsed, cached_rows = run_score(
            cached_projection, use_cache=True
        )

        self.assertEqual(len(uncached_rows), query_files * candidates_per_file)
        self.assertEqual(cached_rows, uncached_rows)
        self.assertEqual(uncached_calls, {"parse": 96, "read": 96})
        self.assertEqual(cached_calls, {"parse": 4, "read": 4})
        self.assertEqual(len(set(source_hashes.values())), 1,
                         "fixture copies should be byte-identical")
        self.assertEqual(len(source_hashes), 4,
                         "each physical copy path must have an independent cache entry")
        self.assertLessEqual(cached_calls["parse"], len(source_hashes))
        self.assertGreaterEqual(uncached_elapsed, 0.0)
        self.assertGreaterEqual(cached_elapsed, 0.0)
        self.assertEqual(
            {row["node_id"] for row in cached_rows},
            {row["node_id"] for row in uncached_rows},
        )
        self.assertTrue(all(
            row["evidence_score"]["sources"]["runtime_observation"]["state"] == "unknown"
            and row["evidence_score"]["sources"]["engineering_history"]["state"] == "unknown"
            and row["wiring"] is None
            for row in cached_rows
        ))

        # A scoring snapshot is request-local only. If the selected source
        # changes after scoring, the bounded materialization boundary must
        # reject it using the current physical bytes.
        changed = copy.deepcopy(cached_projection["source_candidates"][0])
        changed_path = root / changed["file"]
        changed_path.write_text(changed_path.read_text(encoding="utf-8") + "# changed\n",
                                encoding="utf-8")
        selected, manifest, counts = PECSServiceFacade._nested_source_manifest_boundary(
            "OpenCV table grid extraction", [changed], root,
            offset=0, limit=1,
        )
        self.assertEqual(selected, [])
        self.assertEqual(counts["rejected_from_materialization"], 1)
        self.assertEqual(manifest[0]["materialization_state"], "stale_or_rejected")
        self.assertEqual(
            manifest[0]["source_currentness"],
            "stale_source_changed_during_consultation",
        )

    def test_candidate_code_name_lookup_revalidates_changed_renamed_and_deleted_files(self) -> None:
        source = self.root / "Qt" / "cache_freshness.py"
        source.write_text(
            "def detect_grid(image):\n"
            "    return cv2.find_grid(image)\n",
            encoding="utf-8",
        )
        old_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        target = {
            "file": "Qt/cache_freshness.py",
            "probable_method": "detect_grid",
            "source_pointer": {"workspace_root": str(self.root)},
        }
        projection = {"workspace_root": str(self.root)}
        span = {"start": 1, "end": 2}

        first_cache = {}
        first_names = PECSLiteRuntimeAdapter._verified_candidate_code_names(
            projection, target, span, old_hash, parse_cache=first_cache,
        )
        self.assertIn("cv2", first_names)
        self.assertEqual(len(first_cache), 1)

        source.write_text(
            "def detect_grid(image):\n"
            "    return extract_lines(image)\n",
            encoding="utf-8",
        )
        new_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertNotEqual(old_hash, new_hash)
        # Reuse the cache that contains the old digest to prove a newly edited
        # file cannot hit the old AST entry within the same scoring invocation.
        changed_cache = first_cache
        real_parse = ast.parse
        parse_calls = []
        def counted_parse(*args, **kwargs):
            parse_calls.append(1)
            return real_parse(*args, **kwargs)
        with patch.object(ast, "parse", counted_parse):
            self.assertEqual(
                PECSLiteRuntimeAdapter._verified_candidate_code_names(
                    projection, target, span, old_hash, parse_cache=changed_cache,
                ),
                set(),
                "old expected digest must reject modified bytes",
            )
            fresh_names = PECSLiteRuntimeAdapter._verified_candidate_code_names(
                projection, target, span, new_hash, parse_cache=changed_cache,
            )
        self.assertIn("extract_lines", fresh_names)
        self.assertNotIn("cv2", fresh_names)
        self.assertEqual(len(changed_cache), 2)
        self.assertEqual(len(parse_calls), 1,
                         "old digest is rejected before parse; new digest is parsed once")

        renamed = source.with_name("renamed_cache_freshness.py")
        source.rename(renamed)
        target["file"] = "Qt/cache_freshness.py"
        self.assertEqual(
            PECSLiteRuntimeAdapter._verified_candidate_code_names(
                projection, target, span, new_hash, parse_cache={},
            ),
            set(),
            "renamed-away source path must not resolve from an earlier parse",
        )
        target["file"] = "Qt/renamed_cache_freshness.py"
        self.assertEqual(
            PECSLiteRuntimeAdapter._verified_candidate_code_names(
                projection, target, span, new_hash, parse_cache={},
            ),
            fresh_names,
        )
        renamed.unlink()
        self.assertEqual(
            PECSLiteRuntimeAdapter._verified_candidate_code_names(
                projection, target, span, new_hash, parse_cache={},
            ),
            set(),
            "deleted source must not resolve from a prior invocation's cache",
        )

    def test_final_source_validation_rejects_edit_after_scoring_snapshot(self) -> None:
        source = self.root / "Qt" / "detect_grid_current.py"
        source.write_text(
            "def detect_grid(image):\n"
            "    return cv2.find_grid(image)\n",
            encoding="utf-8",
        )
        relative = source.relative_to(self.root).as_posix()
        old_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        node_id = "PECS_SOURCE_ID:Qt.detect_grid_current.detect_grid"
        span = {"start": 1, "end": 2}
        candidate = {
            "candidate_id": node_id,
            "node_id": node_id,
            "candidate_kind": "current_source",
            "source_match_type": "exact_symbol",
            "authority_type": "source_current",
            "advisory": False,
            "runtime_status": "not_established",
            "file": relative,
            "probable_file": relative,
            "probable_method": "detect_grid",
            "symbol_name": "detect_grid",
            "line_range": span,
            "source_sha256": old_hash,
            "exact_symbol_matches": ["detect_grid"],
            "matched_query_terms": ["detect", "grid"],
            "matched_context": {"file": ["grid"], "class": [], "function": ["detect", "grid"]},
            "candidate_bound_evidence": {
                "matched_query_terms": ["detect", "grid"],
                "source_provenance": {"source_objects": {node_id: {
                    "source_currentness": "matches_indexed_source",
                    "current_source_sha256": old_hash,
                    "indexed_source_sha256": old_hash,
                    "source_range": span,
                }}},
                "evidence_coverage": {
                    "static_topology": {"state": "unknown"},
                    "runtime_observation": {"state": "unknown"},
                },
                "historical_evidence": {"state": "unknown", "records": []},
            },
            "source_pointer": {
                "workspace_root": str(self.root),
                "file": relative,
                "line_range": span,
                "source_sha256": old_hash,
                "node_id": node_id,
            },
        }
        projection = {
            "workspace_root": str(self.root),
            "canonical_query": {"issue": "detect grid"},
            "source_candidates": [candidate],
            "runtime_targets": [],
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
        }
        before = ContextValidityChecker(self.root, query="detect_grid")
        before_state = before.classify_source_candidates(projection)[0]
        self.assertEqual(before_state["integrity"], "pass")
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)

        source.write_text(
            "# edited after scoring\n"
            "def detect_grid(image):\n"
            "    return extract_lines(image)\n",
            encoding="utf-8",
        )
        # Re-scoring performs its own fresh read/hash; it must not reuse the
        # first invocation's parse or accept the old expected source revision.
        stale_score_projection = copy.deepcopy(projection)
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(stale_score_projection)
        self.assertNotIn(
            "cv2",
            stale_score_projection["source_candidates"][0].get("matched_code_terms", []),
        )
        after = ContextValidityChecker(self.root, query="detect_grid")
        after_state = after.classify_source_candidates(projection)[0]
        self.assertEqual(after_state["integrity"], "fail")
        self.assertNotEqual(after_state["source_sha256"], old_hash)
        self.assertIn("candidate range does not match current source", after_state["reasons"])
        self.assertIn("source citation does not match current source", after_state["reasons"])

    def test_exact_current_locality_correlates_static_topology_without_history(self) -> None:
        source_id = "PECS_SOURCE_ID:source-grid"
        runtime_id = "PECS_ID:app.grid.GridDetector.detect_cells"
        source_range = {"start": 20, "end": 34}
        source_hash = "a" * 64

        def make_projection(runtime_hash=source_hash, runtime_range=None, runtime_method="detect_cells"):
            runtime_range = runtime_range or dict(source_range)
            source = {
                "node_id": source_id,
                "candidate_kind": "current_source",
                "file": "app/grid.py",
                "probable_class": "GridDetector",
                "probable_method": "detect_cells",
                "line_range": dict(source_range),
                "source_sha256": source_hash,
                "source_pointer": {
                    "file": "app/grid.py", "line_range": dict(source_range),
                    "source_sha256": source_hash,
                },
                "integrity": "pass",
                "matched_query_terms": ["grid"],
                "candidate_bound_evidence": {
                    "evidence_coverage": {"static_topology": {"state": "unknown"}},
                },
            }
            runtime = {
                "node_id": runtime_id,
                "file": "app/grid.py",
                "probable_class": "GridDetector",
                "probable_method": runtime_method,
                "line_range": dict(runtime_range),
                "projection_source_sha256": runtime_hash,
                "source_pointer": {
                    "file": "app/grid.py", "line_range": dict(runtime_range),
                    "source_sha256": runtime_hash,
                },
                "integrity": "pass",
                "matched_query_terms": ["grid"],
                "candidate_bound_evidence": {
                    "evidence_coverage": {
                        "static_topology": {"state": "available", "contribution_count": 1},
                    },
                    "clusters": [{
                        "cluster_id": "cluster-grid-current",
                        "evidence_artifact_refs": [".pecs/topology_compact.json"],
                    }],
                    "source_provenance": {"source_objects": {runtime_id: {
                        "source_currentness": "matches_indexed_source",
                        "current_source_sha256": runtime_hash,
                        "indexed_source_sha256": runtime_hash,
                        "source_range": dict(runtime_range),
                    }}},
                },
            }
            return {
                "workspace_root": "/tmp/grid-workspace",
                "canonical_query": {"issue": "grid detection"},
                "source_candidates": [source],
                "runtime_targets": [runtime],
                "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            }

        projection = make_projection()
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)
        source = projection["source_candidates"][0]
        static = source["evidence_score"]["sources"]["static_topology"]
        self.assertEqual(static["state"], "supported")
        self.assertEqual(source["evidence_score"]["supporting_sources"],
                         ["physical_identity", "static_topology"])
        self.assertEqual(static["citations"][0], {
            "artifact": ".pecs/topology_compact.json",
            "node_id": runtime_id,
            "cluster_id": "cluster-grid-current",
            "correlation_basis": "same_current_file_hash_ast_range_and_symbol",
        })
        self.assertEqual(source["evidence_score"]["sources"]["engineering_history"]["state"],
                         "unknown")
        self.assertEqual(source["evidence_score"]["sources"]["independent_outcome"]["state"],
                         "not_established")
        self.assertEqual(source["candidate_bound_evidence"]["evidence_coverage"]["static_topology"]["state"],
                         "unknown", "correlation must not rewrite source-index authority")

        card = PECSServiceFacade.compact_locality_card_v2(
            projection, "exact-locality-topology-test"
        )
        source_card = next(item for item in card["candidates"]
                           if item["candidate_id"] == source_id)
        citation = source_card["static_topology_citations"][0]
        self.assertEqual(citation["node_id"], runtime_id)
        self.assertEqual(citation["cluster_id"], "cluster-grid-current")
        self.assertIn("topology citation", card["human_readable_projection"])
        self.assertIn("cluster-grid-current", card["human_readable_projection"])

        for changed in (
            make_projection(runtime_hash="b" * 64),
            make_projection(runtime_range={"start": 21, "end": 34}),
            make_projection(runtime_method="extract_cells"),
        ):
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(changed)
            changed_static = changed["source_candidates"][0]["evidence_score"]["sources"]["static_topology"]
            self.assertNotEqual(changed_static["state"], "supported")
            self.assertEqual(changed_static["citations"], [])

    def test_camelcase_aliases_count_as_one_query_concept(self) -> None:
        def candidate(node_id, terms):
            line_range = {"start": 1, "end": 2}
            return {
                "node_id": node_id,
                "file": f"app/{node_id}.py",
                "integrity": "pass",
                "source_sha256": "same-hash",
                "source_pointer": {"file": f"app/{node_id}.py",
                                   "line_range": line_range,
                                   "source_sha256": "same-hash"},
                "line_range": line_range,
                "matched_query_terms": terms,
            }

        projection = {
            "canonical_query": {"issue": "OpenCV table grid extraction"},
            "source_candidates": [
                candidate("opencv", ["opencv", "open", "cv"]),
                candidate("table_grid", ["table", "grid"]),
            ],
            "runtime_targets": [],
            "locality_assessment": {"acceptance_state": "not_established"},
        }
        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)
        by_id = {item["node_id"]: item["evidence_score"]
                 for item in projection["source_candidates"]}
        self.assertEqual(by_id["opencv"]["query_match_points"], 1)
        self.assertEqual(by_id["opencv"]["matched_terms"], ["opencv"])
        self.assertEqual(by_id["table_grid"]["query_match_points"], 2)
        self.assertEqual(by_id["table_grid"]["matched_terms"], ["grid", "table"])
        self.assertGreater(by_id["table_grid"]["value"], by_id["opencv"]["value"])
        self.assertEqual(
            projection["source_candidates"][0]["node_id"],
            "table_grid",
            "candidate ordering must follow evidence score, not legacy relevance",
        )
        self.assertEqual(projection["source_candidates"][0]["evidence_rank"], 1)
        self.assertEqual(
            projection["locality_assessment"]["acceptance_state"],
            "not_established",
        )

    def test_explicit_whole_symbol_match_ranks_ahead_of_prose_overlap(self) -> None:
        def candidate(node_id, file, symbol, terms, context, exact=()):
            line_range = {"start": 1, "end": 2}
            return {
                "node_id": node_id,
                "file": file,
                "symbol_name": symbol,
                "integrity": "pass",
                "source_currentness": "observed_current_at_consultation",
                "source_sha256": f"{node_id}-hash",
                "source_pointer": {
                    "file": file, "line_range": line_range,
                    "source_sha256": f"{node_id}-hash",
                },
                "line_range": line_range,
                "matched_query_terms": terms,
                "matched_context": context,
                "exact_symbol_matches": list(exact),
            }

        exact_symbol = candidate(
            "rail", "Qt/highlight_navigation.py", "HighlightNavigationRail",
            ["highlight", "navigation", "rail"],
            {"file": [], "class": [], "function": []},
            exact=["HighlightNavigationRail"],
        )
        generic_selection = candidate(
            "selection", "Qt/selection_service.py", "SelectionService.clear_selection",
            ["selection"],
            {"file": ["selection"], "class": ["selection"], "function": ["selection"]},
        )
        projection = {
            "canonical_query": {
                "issue": "HighlightNavigationRail appears in the wrong place after changing a selection"
            },
            "source_candidates": [generic_selection, exact_symbol],
            "runtime_targets": [],
            "locality_assessment": {"acceptance_state": "not_established"},
        }

        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)

        ranked = projection["source_candidates"]
        self.assertEqual(ranked[0]["node_id"], "rail")
        self.assertLess(
            ranked[0]["evidence_score"]["value"],
            ranked[1]["evidence_score"]["value"],
            "exact identity changes navigation priority, not the comparative score",
        )
        self.assertEqual(ranked[0]["evidence_rank"], 1)

    def test_chat_history_guides_locality_without_changing_numeric_score(self) -> None:
        def candidate(outcome=None):
            item = {
                "node_id": "notes",
                "file": "app/notes_module.py",
                "integrity": "pass",
                "source_sha256": "same-hash",
                "source_pointer": {
                    "file": "app/notes_module.py",
                    "line_range": {"start": 1, "end": 2},
                    "source_sha256": "same-hash",
                },
                "line_range": {"start": 1, "end": 2},
                "matched_query_terms": ["notes", "annotation"],
                "matched_context": {
                    "file": ["notes"], "class": [], "function": ["annotation"],
                },
                "candidate_bound_evidence": {
                    "evidence_coverage": {
                        "static_topology": {"state": "unknown"},
                        "runtime_evidence": {"state": "unknown"},
                    },
                    "historical_evidence": {"state": "unavailable", "records": []},
                },
            }
            if outcome:
                item["candidate_bound_evidence"]["historical_evidence"] = {
                    "state": "available",
                    "records": [{
                        "candidate_node_id": "notes",
                        "source_reported_outcome": outcome,
                        "independent_verification": "not_established",
                        "source_pointer": {
                            "thread_id": "thread-1", "turn_id": "turn-2",
                            "message_id": "message-3", "text_sha256": "history-hash",
                        },
                    }],
                }
            return item

        scores = []
        projected = []
        for outcome in (None, "user_reported_acceptance", "user_reported_rejection"):
            projection = {
                "canonical_query": {"issue": "notes annotation"},
                "source_candidates": [candidate(outcome)],
                "runtime_targets": [],
                "locality_assessment": {"acceptance_state": "not_established"},
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)
            item = projection["source_candidates"][0]
            scores.append(item["evidence_score"]["value"])
            projected.append(item)

        self.assertEqual(scores[0], scores[1])
        self.assertEqual(scores[0], scores[2])
        self.assertEqual(projected[1]["evidence_score"]["sources"]["engineering_history"]["state"],
                         "supported")
        self.assertEqual(projected[1]["evidence_score"]["sources"]["engineering_history"]["citations"][0]["message_id"],
                         "message-3")
        self.assertEqual(projected[2]["evidence_score"]["sources"]["engineering_history"]["state"],
                         "supported")
        self.assertEqual(projected[2]["evidence_score"]["sources"]["independent_outcome"]["state"],
                         "not_established")

    def test_opencv_is_one_library_concept_not_open_or_cv_fragments(self) -> None:
        source = self.root / "app" / "opencv_tools.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "class OpenCVGridExtractor:\n"
            "    def extract(self):\n"
            "        return True\n"
            "class OpenFileDialog:\n"
            "    def open(self):\n"
            "        return True\n"
            "class CvTuningPage:\n"
            "    def tune(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(source)

        candidates, _status = index.discover_query_terms(QueryParser.parse("OpenCV").terms)

        names = {item["symbol_name"] for item in candidates}
        self.assertIn("OpenCVGridExtractor", names)
        self.assertNotIn("OpenFileDialog", names)
        self.assertNotIn("CvTuningPage", names)
        extractor = next(item for item in candidates
                         if item["symbol_name"] == "OpenCVGridExtractor")
        self.assertEqual(extractor["matched_query_terms"], ["opencv"])
        self.assertEqual(extractor["matched_query_concepts"], ["opencv"])

    def test_acronym_compounds_stay_whole_in_correlation_but_not_source_discovery(self) -> None:
        parsed = QueryParser.parse("OpenCV table grid extraction")
        self.assertIn("open", parsed.terms)
        self.assertIn("cv", parsed.terms)
        self.assertEqual(
            QueryParser.search_terms("OpenCV table grid extraction"),
            ["opencv", "table", "grid", "extraction"],
        )
        self.assertEqual(
            QueryParser.search_terms("HighlightNavigationRail"),
            ["highlightnavigationrail", "highlight", "navigation", "rail"],
        )

    def test_open_cv_requirements_do_not_create_open_or_cv_alternatives(self) -> None:
        locality = {
            "opencv": {
                "file": "Qt/auto_toc_dialog_rewrite.py",
                "class": "AutoTOCDialog",
                "method": "_is_full_opencv_metadata",
                "symbols": [],
            },
            "open_dialog": {
                "file": "Qt/open_dialog.py",
                "class": "OpenFileDialog",
                "method": "open",
                "symbols": [],
            },
            "cv_tuning": {
                "file": "Qt/cv_tuning.py",
                "class": "CvTuningPage",
                "method": "tune",
                "symbols": [],
            },
        }

        requirements = query_requirements("OpenCV", locality)

        self.assertEqual(
            requirements.get("opencv"), ["Qt/auto_toc_dialog_rewrite.py"]
        )
        self.assertNotIn("open", requirements)
        self.assertNotIn("cv", requirements)

    def test_specific_opencv_symbol_outscores_generic_table_grid_match(self) -> None:
        def candidate(node_id, symbol, matched, context):
            path = f"app/{node_id}.py"
            line_range = {"start": 1, "end": 2}
            return {
                "node_id": node_id,
                "file": path,
                "symbol_name": symbol,
                "integrity": "pass",
                "source_sha256": f"{node_id}-hash",
                "source_pointer": {
                    "file": path, "line_range": line_range,
                    "source_sha256": f"{node_id}-hash",
                },
                "line_range": line_range,
                "matched_query_terms": matched,
                "matched_context": context,
                "candidate_bound_evidence": {
                    "evidence_coverage": {
                        "static_topology": {"state": "unknown"},
                        "runtime_evidence": {"state": "unknown"},
                    },
                },
            }

        projection = {
            "canonical_query": {"issue": "OpenCV table grid extraction"},
            "source_candidates": [
                candidate(
                    "notes_grid", "NoteTextEdit._set_table_gridline_visibility",
                    ["table", "grid"],
                    {"file": [], "class": [], "function": ["table", "grid"]},
                ),
                candidate(
                    "opencv", "AutoTOCDialog._is_full_opencv_metadata",
                    ["opencv", "open", "cv"],
                    {"file": [], "class": [], "function": ["opencv"]},
                ),
            ],
            "runtime_targets": [],
            "locality_assessment": {"acceptance_state": "not_established"},
        }

        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)

        opencv, notes = projection["source_candidates"]
        self.assertGreater(opencv["evidence_score"]["specific_concept_points"], 0)
        self.assertEqual(opencv["evidence_score"]["matched_specific_concepts"], ["opencv"])
        self.assertGreater(opencv["evidence_score"]["value"], notes["evidence_score"]["value"])
        self.assertEqual(opencv["evidence_score"]["sources"]["engineering_history"]["state"], "unknown")

    def test_hash_current_cv2_use_supports_opencv_grid_cell_concept(self) -> None:
        relative = "Qt/ocr_module_dialog.py"
        source_text = (
            "class OcrModuleDialog:\n"
            "    def _detect_table_cells(self, image):\n"
            "        grid = cv2.bitwise_or(image, image)\n"
            "        return cv2.findContours(grid, 0, 1)\n"
        )
        path = self.root / relative
        path.write_text(source_text, encoding="utf-8")
        source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        line_range = {"start": 2, "end": 4}
        node_id = "PECS_ID:Qt.ocr_module_dialog.OcrModuleDialog._detect_table_cells"
        target = {
            "node_id": node_id,
            "file": relative,
            "probable_class": "OcrModuleDialog",
            "probable_method": "_detect_table_cells",
            "line_range": line_range,
            "integrity": "pass",
            "source_sha256": source_hash,
            "source_pointer": {
                "file": relative,
                "line_range": line_range,
                "source_sha256": source_hash,
                "workspace_root": str(self.root),
            },
            "matched_query_terms": ["cell", "cells", "detection", "grid"],
            "matched_context": {
                "file": [], "class": [],
                "function": ["cell", "cells", "detection", "grid"],
            },
            "candidate_bound_evidence": {
                "matched_query_terms": ["cell", "cells", "detection", "grid"],
                "source_provenance": {
                    "source_objects": {
                        node_id: {
                            "source_currentness": "matches_indexed_source",
                            "source_range": line_range,
                            "current_source_sha256": source_hash,
                            "indexed_source_sha256": source_hash,
                        },
                    },
                },
            },
        }
        projection = {
            "workspace_root": str(self.root),
            "canonical_query": {
                "issue": "OpenCV grid cell detection",
            },
            "runtime_targets": [target],
            "source_candidates": [],
        }

        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)

        score = target["evidence_score"]
        self.assertIn("opencv", score["matched_terms"])
        self.assertIn("opencv", score["matched_specific_concepts"])
        self.assertEqual(score["specific_concept_points"], 2)
        self.assertEqual(target["matched_code_terms"], ["grid", "opencv"])
        self.assertEqual(target["matched_code_reference_terms"], ["opencv via cv2"])

    def test_unrelated_cv2_usage_does_not_claim_opencv_grid_detection_match(self) -> None:
        relative = "Qt/ocr_module_dialog.py"
        source_text = (
            "class OcrModuleDialog:\n"
            "    def _run_ocr_recovery_for_weak_pages(self, pages, image):\n"
            "        return cv2.imencode('.png', pages[0])\n"
        )
        path = self.root / relative
        path.write_text(source_text, encoding="utf-8")
        source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        line_range = {"start": 2, "end": 3}
        node_id = "PECS_ID:Qt.ocr_module_dialog.OcrModuleDialog._run_ocr_recovery_for_weak_pages"
        target = {
            "node_id": node_id,
            "file": relative,
            "probable_class": "OcrModuleDialog",
            "probable_method": "_run_ocr_recovery_for_weak_pages",
            "line_range": line_range,
            "integrity": "pass",
            "source_sha256": source_hash,
            "source_pointer": {
                "file": relative,
                "line_range": line_range,
                "source_sha256": source_hash,
                "workspace_root": str(self.root),
            },
            "matched_query_terms": ["cell", "detection", "grid"],
            "matched_context": {
                "file": [], "class": [], "function": ["weak", "pages", "recovery"],
            },
            "candidate_bound_evidence": {
                "matched_query_terms": ["cell", "detection", "grid"],
                "source_provenance": {
                    "source_objects": {
                        node_id: {
                            "source_currentness": "matches_indexed_source",
                            "source_range": line_range,
                            "current_source_sha256": source_hash,
                            "indexed_source_sha256": source_hash,
                        },
                    },
                },
            },
        }
        projection = {
            "workspace_root": str(self.root),
            "canonical_query": {
                "issue": "OpenCV grid cell detection weak pages recovery",
            },
            "runtime_targets": [target],
            "source_candidates": [],
        }

        PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(projection)

        self.assertNotIn("opencv", target["evidence_score"]["matched_specific_concepts"])
        self.assertNotIn("matched_code_reference_terms", target)
        json.dumps(projection)

    def test_source_discovery_does_not_count_camelcase_parts_twice(self) -> None:
        source = self.root / "Qt" / "opencv_grid_extractor.py"
        source.write_text(
            "class OpenCVGridExtractor:\n"
            "    def extract(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(source)
        terms = QueryParser.parse("OpenCV grid extract").terms
        candidates, _status = index.discover_query_terms(terms)
        candidate = next(item for item in candidates
                         if item["symbol_name"] == "OpenCVGridExtractor")
        self.assertEqual(candidate["matched_query_concepts"], ["grid", "opencv"])
        self.assertEqual(candidate["matched_term_count"], 2)

    def test_generic_path_term_requires_a_real_ast_identifier_match(self) -> None:
        selection_source = self.root / "selection_menu.py"
        selection_source.write_text(
            "class Helper:\n"
            "    def clear(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_file(selection_source)

        candidates, status = index.discover_query_terms(["selection"])

        self.assertEqual(candidates, [])
        self.assertEqual(status["state"], "no_query_term_match")

    def test_absent_symbol_is_not_promoted_from_adjacent_source(self) -> None:
        candidates, status = self.index.resolve_explicit_symbols(
            "Find MissingNavigationRail"
        )

        self.assertEqual(candidates, [])
        self.assertEqual(status["state"], "no_current_exact_match")

    def test_stale_index_rechecks_current_range_and_hash(self) -> None:
        self.source.write_text(
            "# shifted\n"
            "class HighlightNavigationRail:\n"
            "    def navigate(self):\n"
            "        return True\n",
            encoding="utf-8",
        )

        candidates, status = self.index.resolve_explicit_symbols(
            "HighlightNavigationRail"
        )

        self.assertEqual(status["state"], "matched")
        self.assertEqual(candidates[0]["line_range"], {"start": 2, "end": 4})
        self.assertEqual(
            candidates[0]["source_index_currentness"],
            "source_reverified_after_index_change",
        )
        self.assertNotEqual(
            candidates[0]["source_index_sha256"],
            candidates[0]["source_sha256"],
        )
        self.assertEqual(
            candidates[0]["historical_locality_hint"]["historical_range"],
            {"start": 1, "end": 3},
        )
        self.assertEqual(
            candidates[0]["historical_locality_hint"]["use"],
            "search_hint_only",
        )
        self.assertEqual(candidates[0]["line_range"], {"start": 2, "end": 4})
        self.assertTrue(
            candidates[0]["historical_locality_hint"]["current_source_reverified"]
        )

    def test_semantic_discovery_carries_unique_previous_range_as_non_scoring_hint(self) -> None:
        self.source.write_text(
            "# shifted\n"
            "class HighlightNavigationRail:\n"
            "    def navigate(self):\n"
            "        return True\n",
            encoding="utf-8",
        )

        candidates, status = self.index.discover_query_terms(["navigate"])

        self.assertEqual(status["historical_hint_candidate_count"], 1)
        candidate = next(item for item in candidates if item["symbol_name"] == "HighlightNavigationRail.navigate")
        self.assertEqual(candidate["line_range"], {"start": 3, "end": 4})
        self.assertEqual(
            candidate["historical_locality_hint"]["historical_range"],
            {"start": 2, "end": 3},
        )
        self.assertEqual(
            candidate["historical_locality_hint"]["identity_basis"],
            "unique_same_path_kind_and_qualified_symbol",
        )
        self.assertNotIn("score", candidate["historical_locality_hint"])

    def test_duplicate_or_renamed_symbols_do_not_receive_historical_hint(self) -> None:
        self.source.write_text(
            "# shifted\n"
            "class HighlightNavigationRail:\n"
            "    def navigate(self):\n"
            "        return True\n"
            "    def navigate(self, value=None):\n"
            "        return value\n",
            encoding="utf-8",
        )

        candidates, _status = self.index.discover_query_terms(["navigate"])
        current_methods = [
            item for item in candidates
            if item["symbol_name"] == "HighlightNavigationRail.navigate"
        ]
        self.assertEqual(len(current_methods), 2)
        self.assertTrue(all("historical_locality_hint" not in item for item in current_methods))

    def test_rename_delete_and_move_remove_stale_candidates(self) -> None:
        renamed = self.root / "Qt" / "NavigationRail.py"
        self.source.write_text(
            "class ReplacementNavigationRail:\n"
            "    pass\n",
            encoding="utf-8",
        )
        self.index.update_file(self.source)
        self.assertEqual(
            self.index.resolve_explicit_symbols("HighlightNavigationRail")[0],
            [],
        )
        self.assertEqual(
            len(self.index.resolve_explicit_symbols("ReplacementNavigationRail")[0]),
            1,
        )

        self.source.rename(renamed)
        self.index.update_files([self.source, renamed])
        moved, _ = self.index.resolve_explicit_symbols("ReplacementNavigationRail")
        self.assertEqual(moved[0]["file"], "Qt/NavigationRail.py")

        renamed.unlink()
        result = self.index.update_file(renamed)
        self.assertEqual(result["state"], "removed")
        self.assertEqual(
            self.index.resolve_explicit_symbols("ReplacementNavigationRail")[0],
            [],
        )

    def test_candidate_lookup_is_bounded_and_reports_omissions(self) -> None:
        for number in range(15):
            path = self.root / f"duplicate_{number}.py"
            path.write_text("class SharedSymbol:\n    pass\n", encoding="utf-8")
            self.index.update_file(path)

        candidates, status = self.index.resolve_explicit_symbols("SharedSymbol")

        self.assertEqual(len(candidates), 12)
        self.assertEqual(status["omitted_candidate_count"], 3)

    def test_removed_directory_prefix_drops_all_indexed_symbols(self) -> None:
        nested = self.root / "nested"
        nested.mkdir()
        for number in range(2):
            path = nested / f"part_{number}.py"
            path.write_text(
                f"class NestedSymbol{number}:\n    pass\n",
                encoding="utf-8",
            )
            self.index.update_file(path)

        self.assertEqual(self.index.remove_prefix("nested"), 2)
        self.assertEqual(
            self.index.resolve_explicit_symbols("NestedSymbol0")[0],
            [],
        )
        self.assertEqual(
            self.index.resolve_explicit_symbols("NestedSymbol1")[0],
            [],
        )

    def test_payload_is_root_bound_and_round_trips(self) -> None:
        payload = self.index.to_dict()
        restored = SourceSymbolIndex.from_payload(self.root, payload)

        self.assertEqual(
            restored.resolve_explicit_symbols("HighlightNavigationRail")[0],
            self.index.resolve_explicit_symbols("HighlightNavigationRail")[0],
        )
        with self.assertRaises(ValueError):
            SourceSymbolIndex.from_payload(self.root.parent, payload)

    def test_payload_reuses_validated_paths_for_canonical_symbol_records(self) -> None:
        payload = self.index.to_dict()
        with patch.object(
            source_symbol_index_module,
            "contained_relative_path",
            wraps=source_symbol_index_module.contained_relative_path,
        ) as path_check:
            restored = SourceSymbolIndex.from_payload(self.root, payload)

        self.assertEqual(path_check.call_count, len(payload["files"]))
        self.assertEqual(
            restored.resolve_explicit_symbols("HighlightNavigationRail")[0],
            self.index.resolve_explicit_symbols("HighlightNavigationRail")[0],
        )

    def test_payload_rejects_symbol_lookup_path_outside_workspace(self) -> None:
        payload = self.index.to_dict()
        alias = next(iter(payload["symbol_lookup"]))
        payload["symbol_lookup"][alias][0]["file"] = "../outside.py"

        with self.assertRaisesRegex(ValueError, "lookup escapes its workspace"):
            SourceSymbolIndex.from_payload(self.root, payload)

    def test_query_pipeline_keeps_unwired_source_candidate_diagnostic_only(self) -> None:
        pecs = self.root / ".pecs"
        pecs.mkdir()
        other = self.root / "other.py"
        other.write_text("class OtherWidget:\n    pass\n", encoding="utf-8")
        locality = {
            "PECS_ID:other": {
                "file": "other.py",
                "class": "OtherWidget",
                "method": "",
                "symbols": [{"name": "OtherWidget", "kind": "class"}],
            }
        }
        (pecs / "locality_index.json").write_text(
            json.dumps(locality), encoding="utf-8"
        )
        (pecs / "topology_compact.json").write_text(
            json.dumps({
                "entrypoints": ["PECS_ID:other"],
                "edges": [],
                "edge_count": 0,
            }),
            encoding="utf-8",
        )
        (pecs / "source_symbol_index.json").write_text(
            json.dumps(self.index.to_dict()), encoding="utf-8"
        )

        result = PECSQueryPipeline(self.root).query(
            ["HighlightNavigationRail"],
            query_text="Find HighlightNavigationRail",
        )

        self.assertEqual(len(result["source_candidates"]), 1)
        self.assertEqual(
            result["source_candidates"][0]["file"],
            "Qt/highlight_navigation_overlay.py",
        )
        initial_range = dict(result["source_candidates"][0]["line_range"])
        self.assertEqual(initial_range, {"start": 1, "end": 3})
        self.assertEqual(result["source_index"]["state"], "matched")
        self.assertEqual(result["source_index"]["exact_symbol_match_count"], 1)
        self.assertFalse(result.get("navigation_graph"))

        source_projection = {
            "runtime_targets": [],
            "source_candidates": result["source_candidates"],
            "projection_provenance": result["artifact_provenance"],
        }
        checker = ContextValidityChecker(self.root, query="HighlightNavigationRail")
        self.assertTrue(checker.validated(source_projection)[0])
        stale_projection = dict(source_projection)
        stale_projection["projection_provenance"] = dict(
            result["artifact_provenance"]
        )
        stale_projection["projection_provenance"][
            "source_symbol_index.json"
        ] = {"sha256": "stale"}
        self.assertFalse(checker.validated(stale_projection)[0])

        projection = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.root),
            query="Find HighlightNavigationRail",
            model_name="test",
            model_source="test",
            provider="test",
            profile_class="medium",
            local_vs_frontier="local",
            reasoning_capability_class="medium",
            query_source="test",
            no_write=True,
        )
        self.assertEqual(projection["status"], "failed")
        self.assertEqual(
            projection["locality_assessment"]["state"], "candidate",
        )
        self.assertEqual(projection["runtime_targets"], [])
        self.assertEqual(len(projection["source_candidates"]), 1)
        self.assertEqual(projection["source_candidates"][0]["integrity"], "pass")
        self.assertEqual(projection["source_candidates"][0]["evidence_score"]["value"], 5)
        self.assertEqual(
            projection["source_candidates"][0]["evidence_score"]["matched_context_dimensions"],
            ["file", "class"],
        )

        # Exercise the same source-only pipeline after an out-of-band edit, with
        # the persisted index intentionally unchanged. The consumer must see a
        # fresh range/hash, not its indexed pre-edit range.
        source_path = self.root / "Qt/highlight_navigation_overlay.py"
        source_path.write_text(
            "# manual edit before class\n" + source_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        refreshed = PECSQueryPipeline(self.root).query(
            ["HighlightNavigationRail"],
            query_text="Find HighlightNavigationRail",
        )
        current = refreshed["source_candidates"][0]
        self.assertEqual(current["line_range"], {"start": 2, "end": 4})
        self.assertEqual(current["source_index_currentness"],
                         "source_reverified_after_index_change")
        self.assertEqual(current["source_sha256"], hashlib.sha256(source_path.read_bytes()).hexdigest())
        self.assertEqual(
            projection["source_candidates"][0]["evidence_score"]["source_point_contributions"]["recent_edit"],
            1,
        )
        self.assertEqual(
            projection["source_candidates"][0]["evidence_score"]["sources"]["recent_edit"]["scope"],
            "file_only",
        )
        self.assertEqual(projection["locality_assessment"]["acceptance_state"], "not_established")
        self.assertIn("score 5 (comparative)", projection["human_readable_projection"])
        self.assertLessEqual(
            projection["pecs_context_validation"]["recovery_count"],
            projection["pecs_context_validation"]["max_recovery_runs"],
        )

    def test_unresolved_camelcase_technology_still_discovers_source_candidates(self) -> None:
        pecs = self.root / ".pecs"
        pecs.mkdir()
        extractor = self.root / "app" / "auto_toc_camlt.py"
        extractor.parent.mkdir(parents=True)
        extractor.write_text(
            "def _extract_with_opencv_grid(pdf_path):\n"
            "    return []\n",
            encoding="utf-8",
        )
        notes = self.root / "app" / "notes.py"
        notes.write_text(
            "def _set_table_gridline_visibility(enabled):\n"
            "    return enabled\n",
            encoding="utf-8",
        )
        self.index.update_files([extractor, notes])
        (pecs / "locality_index.json").write_text(
            json.dumps({"PECS_ID:other": {
                "file": "other.py", "class": "OtherWidget", "method": "",
            }}),
            encoding="utf-8",
        )
        (pecs / "topology_compact.json").write_text(
            json.dumps({"entrypoints": [], "edges": [], "edge_count": 0}),
            encoding="utf-8",
        )
        (pecs / "source_symbol_index.json").write_text(
            json.dumps(self.index.to_dict()), encoding="utf-8"
        )

        query = (
            "The OpenCV table extraction works for plain tables but fails "
            "with broken grid lines"
        )
        result = PECSQueryPipeline(self.root).query(
            QueryParser.parse(query).terms, query_text=query
        )

        candidates = result["source_candidates"]
        opencv = next(
            item for item in candidates
            if item.get("probable_method") == "_extract_with_opencv_grid"
        )
        self.assertIn("opencv", opencv["matched_query_terms"])
        self.assertIn("grid", opencv["matched_query_terms"])
        self.assertEqual(opencv["candidate_kind"], "current_source")
        self.assertTrue(opencv["advisory"])
        self.assertFalse(opencv["recommendation"])
        self.assertEqual(result["source_index"]["state"], "matched")
        self.assertEqual(result["source_index"]["exact_symbol_match_count"], 0)
        self.assertEqual(
            result["source_index"]["unresolved_explicit_symbol_state"],
            "no_current_exact_match",
        )
        self.assertEqual(
            result["source_index"]["requested_symbol_count"], 1
        )

    def test_parent_pipeline_keeps_late_lexical_match_for_evidence_ranking(self) -> None:
        pecs = self.root / ".pecs"
        pecs.mkdir()
        for number in range(14):
            source = self.root / f"a_pdf_viewer_copy_{number:02}.py"
            source.write_text(
                "class PDFViewer:\n"
                "    def open_viewer(self, payload):\n"
                "        return payload\n",
                encoding="utf-8",
            )
        late_source = self.root / "z_pdf_viewer_transfer.py"
        late_source.write_text(
            "class PDFViewer:\n"
            "    def open_viewer(self, payload):\n"
            "        return payload\n",
            encoding="utf-8",
        )
        index = SourceSymbolIndex.empty(self.root)
        index.update_files(sorted(self.root.glob("*.py")))
        (pecs / "locality_index.json").write_text("{}", encoding="utf-8")
        (pecs / "topology_compact.json").write_text(
            json.dumps({"entrypoints": [], "edges": [], "edge_count": 0}),
            encoding="utf-8",
        )
        (pecs / "source_symbol_index.json").write_text(
            json.dumps(index.to_dict()), encoding="utf-8"
        )

        query = "PDF viewer"
        result = PECSQueryPipeline(self.root).query(
            QueryParser.parse(query).terms, query_text=query,
        )

        late = next(
            item for item in result["source_candidates"]
            if item["file"] == late_source.name
        )
        self.assertGreater(
            next(i for i, item in enumerate(result["source_candidates"], 1)
                 if item["candidate_id"] == late["candidate_id"]),
            12,
        )
        self.assertEqual(result["source_index"]["omitted_candidate_count"], 0)
        self.assertEqual(late["source_pointer"]["file"], late_source.name)
        self.assertEqual(late["source_pointer"]["line_range"], late["line_range"])
        self.assertEqual(late["source_sha256"], hashlib.sha256(late_source.read_bytes()).hexdigest())
        self.assertEqual(late["recommendation"], False)

    def test_pipeline_keeps_late_same_symbol_copies_for_evidence_ranking(self) -> None:
        pecs = self.root / ".pecs"
        pecs.mkdir()
        modules = [f"a_copy_{number:02}.py" for number in range(12)]
        compared = ["standard.py", "v5.py"]
        for name in [*modules, *compared]:
            (self.root / name).write_text(
                "def _detect_table_bounds():\n    return None\n", encoding="utf-8",
            )
        index = SourceSymbolIndex.empty(self.root)
        index.update_files(sorted(self.root.glob("*.py")))
        (pecs / "source_symbol_index.json").write_text(
            json.dumps(index.to_dict()), encoding="utf-8",
        )

        query = "Compare standard and V5 _detect_table_bounds definitions"
        result = PECSQueryPipeline(self.root).query(
            QueryParser.parse(query).terms, query_text=query,
        )

        self.assertEqual(
            [row["file"] for row in result["source_candidates"]],
            [*modules, *compared],
        )
        self.assertEqual(result["source_index"]["omitted_candidate_count"], 0)

    def test_contextual_source_match_without_static_route_is_not_projected(self) -> None:
        pecs = self.root / ".pecs"
        pecs.mkdir()
        notes = self.root / "app" / "notes_module.py"
        notes.parent.mkdir(parents=True)
        notes.write_text(
            "class NotesPanel:\n"
            "    def add_annotation(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        pdf = self.root / "app" / "pdf_reader.py"
        pdf.write_text(
            "class PdfReader:\n"
            "    def add_annotation(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        self.index.update_files([notes, pdf])
        (pecs / "locality_index.json").write_text(
            json.dumps({
                "PECS_ID:other": {
                    "file": "other.py", "class": "OtherWidget", "method": "",
                    "symbols": [{"name": "OtherWidget", "kind": "class"}],
                }
            }),
            encoding="utf-8",
        )
        (pecs / "topology_compact.json").write_text(
            json.dumps({"entrypoints": [], "edges": [], "edge_count": 0}),
            encoding="utf-8",
        )
        (pecs / "source_symbol_index.json").write_text(
            json.dumps(self.index.to_dict()), encoding="utf-8"
        )

        query = "In the notes module, annotation is misplaced"
        result = PECSQueryPipeline(self.root).query(
            QueryParser.parse(query).terms, query_text=query
        )

        candidates = result["source_candidates"]
        self.assertGreaterEqual(len(candidates), 2)
        self.assertEqual(candidates[0]["file"], "app/notes_module.py")
        self.assertEqual(candidates[0]["symbol_name"], "NotesPanel.add_annotation")
        self.assertEqual(candidates[0]["candidate_kind"], "current_source")
        self.assertTrue(candidates[0]["advisory"])
        self.assertFalse(candidates[0]["recommendation"])
        self.assertNotIn("relevance_score", candidates[0])
        self.assertEqual(candidates[0]["matched_query_terms"], ["annotation", "notes"])
        self.assertEqual(candidates[0]["matched_file_terms"], ["notes"])
        self.assertEqual(candidates[0]["matched_function_terms"], ["annotation"])
        self.assertEqual(candidates[0]["matched_context_dimensions"], ["file", "class", "function"])
        self.assertEqual(result["source_index"]["state"], "matched")
        self.assertEqual(result["source_index"]["exact_symbol_match_count"], 0)
        self.assertGreaterEqual(result["source_index"]["query_term_match_count"], 2)

        projection = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.root),
            query=query,
            model_name="test",
            model_source="test",
            provider="test",
            profile_class="medium",
            local_vs_frontier="local",
            reasoning_capability_class="medium",
            query_source="test",
            no_write=True,
        )
        current = projection["source_candidates"][0]
        bound = current["candidate_bound_evidence"]
        coverage = bound["evidence_coverage"]
        self.assertEqual(projection["status"], "failed")
        self.assertEqual(
            projection["locality_assessment"]["state"], "candidate",
        )
        self.assertEqual(current["symbol_name"], "NotesPanel.add_annotation")
        self.assertEqual(coverage["physical_identity"]["state"], "available")
        self.assertEqual(coverage["static_topology"]["state"], "unknown")
        self.assertEqual(bound["runtime_evidence"]["state"], "unknown")
        self.assertEqual(bound["historical_evidence"]["state"], "unavailable")
        self.assertEqual(current["evidence_score"]["query_match_points"], 2)
        self.assertEqual(current["evidence_score"]["context_match_points"], 3)
        self.assertEqual(current["evidence_score"]["matched_context_dimensions"],
                         ["file", "class", "function"])
        card = PECSServiceFacade.compact_locality_card_v1(
            projection, "contextual-notes-test"
        )
        self.assertIn("evidence=7", card["human_readable_projection"])
        self.assertIn("fields=file,class,function", card["human_readable_projection"])
        self.assertIn("matched=annotation,notes", card["human_readable_projection"])
        ordinary = PECSServiceFacade.compact_ordinary_response_v2(
            projection, "contextual-notes-test"
        )
        self.assertEqual(ordinary["candidates"][0]["evidence_score"]["value"], 7)
        self.assertEqual(
            bound["detail_ref"]["collection"],
            "source_candidates",
        )

    def test_generic_function_query_excludes_class_only_overlap_but_keeps_methods(self) -> None:
        pecs = self.root / ".pecs"
        pecs.mkdir()
        notes = self.root / "app" / "notes_module.py"
        notes.parent.mkdir(parents=True)
        notes.write_text(
            "class AnnotationTableDragFilter:\n"
            "    pass\n"
            "class NotesPanel:\n"
            "    def add_annotation(self):\n"
            "        return True\n",
            encoding="utf-8",
        )
        annotation = self.root / "app" / "annotation.py"
        annotation.write_text("class Annotation:\n    pass\n", encoding="utf-8")
        self.index.update_files([notes, annotation])
        (pecs / "locality_index.json").write_text(
            json.dumps({"PECS_ID:other": {
                "file": "other.py", "class": "OtherWidget", "method": "",
            }}),
            encoding="utf-8",
        )
        (pecs / "topology_compact.json").write_text(
            json.dumps({"entrypoints": [], "edges": [], "edge_count": 0}),
            encoding="utf-8",
        )
        (pecs / "source_symbol_index.json").write_text(
            json.dumps(self.index.to_dict()), encoding="utf-8"
        )

        query = "In the Notes module, find the function that adds an annotation."
        result = PECSQueryPipeline(self.root).query(
            QueryParser.parse(query).terms, query_text=query
        )
        candidates = result["source_candidates"]
        self.assertEqual(
            [(item["node_type"], item["symbol_name"]) for item in candidates],
            [("method", "NotesPanel.add_annotation")],
        )

        # A generic noun must not promote a one-word class to a candidate, but
        # a class-qualified request remains an exact class lookup.
        class_query = "Find class Annotation"
        class_result = PECSQueryPipeline(self.root).query(
            QueryParser.parse(class_query).terms, query_text=class_query
        )
        self.assertEqual(len(class_result["source_candidates"]), 1)
        self.assertEqual(class_result["source_candidates"][0]["node_type"], "class")
        self.assertEqual(class_result["source_candidates"][0]["symbol_name"], "Annotation")

    def test_child_query_never_falls_back_to_parent_source_index(self) -> None:
        parent_pecs = self.root / ".pecs"
        parent_pecs.mkdir()
        (parent_pecs / "source_symbol_index.json").write_text(
            json.dumps(self.index.to_dict()), encoding="utf-8"
        )

        child = self.root / "Beta 2"
        child.mkdir()
        child_pecs = child / ".pecs"
        child_pecs.mkdir()
        (child / "child.py").write_text(
            "class ChildWorkspaceCode:\n    pass\n",
            encoding="utf-8",
        )
        (child_pecs / "locality_index.json").write_text(
            json.dumps({
                "PECS_ID:child": {
                    "file": "child.py",
                    "class": "ChildWorkspaceCode",
                    "method": "",
                }
            }),
            encoding="utf-8",
        )
        (child_pecs / "topology_compact.json").write_text(
            json.dumps({
                "entrypoints": ["PECS_ID:child"],
                "edges": [],
                "edge_count": 0,
            }),
            encoding="utf-8",
        )

        result = PECSQueryPipeline(child).query(
            ["HighlightNavigationRail"],
            query_text="Find HighlightNavigationRail",
        )

        self.assertEqual(result["source_candidates"], [])
        self.assertEqual(result["source_index"]["state"], "missing")

    def test_unwired_source_candidate_stays_diagnostic_in_validation_and_compaction(self) -> None:
        candidates, _ = self.index.resolve_explicit_symbols(
            "Find HighlightNavigationRail"
        )
        raw_projection = {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "runtime_targets": [],
            "advisory_localities": [],
            "source_candidates": candidates,
            "source_index": {"state": "matched"},
            "locality_assessment": {
                "state": "insufficient_locality",
                "best_relevance_score": 0.0,
                "threshold": 0.2,
                "confidence_semantics": "structural_query_relevance_not_probability",
            },
            "pecs_lite_status": {"authority_confidence": 0.0},
        }
        checker = ContextValidityChecker(
            self.root, query="Find HighlightNavigationRail"
        )
        valid, checks = checker.validated(raw_projection)
        self.assertTrue(valid)
        self.assertEqual(
            checker.classify_source_candidates(raw_projection)[0]["integrity"],
            "pass",
        )
        self.assertTrue(any(
            item.code == checker.SOURCE_CHECK_CODE
            and item.outcome.value == "pass"
            for item in checks
        ))

        controller = ProjectionRecoveryController(
            lambda **_kwargs: dict(raw_projection),
            self.root,
            query="Find HighlightNavigationRail",
        )
        projection = controller.execute()
        self.assertEqual(projection["status"], "failed")
        self.assertEqual(
            projection["locality_assessment"]["state"], "insufficient_locality",
        )
        self.assertEqual(projection["runtime_targets"], [])
        self.assertEqual(projection["source_candidates"][0]["integrity"], "pass")
        self.assertEqual(
            len(projection["pecs_context_validation"]["runs"]),
            projection["pecs_context_validation"]["recovery_count"] + 1,
        )

        card = ProjectionHardener.render_locality_card(projection)
        self.assertIn("HighlightNavigationRail", card)
        self.assertIn("score unavailable (comparative)", card)
        self.assertIn("topology unknown", card)
        self.assertIn("runtime unknown", card)
        self.assertIn("history unknown", card)

        projection_id = "source-only-projection"
        facade = PECSServiceFacade(str(self.root))
        encoded = json.dumps(projection, ensure_ascii=True)
        facade._projections[projection_id] = (
            encoded,
            len(encoded.encode("utf-8")),
        )
        compact = facade.compact_ordinary_response_v2(projection, projection_id)
        self.assertEqual(compact["source_candidate_count"], 1)
        self.assertEqual(compact["candidates"][0]["candidate_kind"], "current_source")
        self.assertTrue(compact["candidates"][0]["advisory_only"])
        self.assertIn("detail_ref", compact["candidates"][0])
        self.assertLess(len(json.dumps(compact).encode("utf-8")), 3000)

        details = facade.projection(
            projection_id,
            candidate_id=candidates[0]["candidate_id"],
        )
        self.assertEqual(
            details["candidate"]["candidate_kind"],
            "current_source",
        )

    def test_exact_source_candidates_survive_compact_ranking_and_paging(self) -> None:
        for number in range(4):
            path = self.root / f"shared_{number}.py"
            path.write_text("class SharedSymbol:\n    pass\n", encoding="utf-8")
            self.index.update_file(path)
        candidates, _ = self.index.resolve_explicit_symbols("SharedSymbol")
        projection = {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "runtime_targets": [{
                "node_id": "PECS_ID:high_score",
                "file": "high_score.py",
                "probable_class": "HighScore",
                "line_range": {"start": 1, "end": 2},
                "relevance_score": 0.99,
                "candidate_bound_evidence": {},
            }],
            "advisory_localities": [],
            "source_candidates": candidates,
            "source_index": {"state": "matched"},
            "locality_assessment": {
                "state": "insufficient_locality",
                "best_relevance_score": 0.0,
                "threshold": 0.2,
            },
        }
        projection_id = "paged-source-projection"
        facade = PECSServiceFacade(str(self.root))
        encoded = json.dumps(projection, ensure_ascii=True)
        facade._projections[projection_id] = (
            encoded,
            len(encoded.encode("utf-8")),
        )

        compact = facade.compact_ordinary_response_v2(projection, projection_id)
        self.assertEqual(compact["candidate_coverage"], {
            "total": 5,
            "returned": 3,
            "omitted": 2,
            "next_offset": 3,
        })
        self.assertEqual(
            compact["candidates"][0]["candidate_kind"],
            "current_source",
        )
        self.assertTrue(compact["candidates"][0]["advisory_only"])
        self.assertNotIn("relevance_score", compact["candidates"][0])

        page = facade.projection(
            projection_id,
            candidate_offset=3,
            candidate_limit=3,
        )
        self.assertEqual(page["total_candidates"], 5)
        self.assertEqual(len(page["candidates"]), 2)
        self.assertIsNone(page["next_offset"])


if __name__ == "__main__":
    unittest.main()
