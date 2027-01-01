from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from integrations.pecs_service_facade import (
    PECSServiceFacade,
    _MAX_RETAINED_PROJECTION_BYTES,
    _MAX_RETAINED_PROJECTIONS,
    _MAX_UNCOMPRESSED_PROJECTION_BYTES,
)


class ProjectionRetainedCacheTests(unittest.TestCase):
    def test_exact_graph_alias_detail_retains_the_displayed_score_and_route_evidence(self):
        with tempfile.TemporaryDirectory() as root_dir:
            root = Path(root_dir).resolve()
            source_path = root / "src" / "viewer.py"
            source_path.parent.mkdir()
            source_bytes = b"class Viewer:\n    def render(self):\n        return 1\n"
            source_path.write_bytes(source_bytes)
            digest = hashlib.sha256(source_bytes).hexdigest()
            source_id = "PECS_SOURCE_ID:viewer-render"
            graph_id = "PECS_ID:src.viewer.Viewer.render"
            line_range = {"start": 2, "end": 3}
            source_row = {
                "candidate_id": source_id,
                "candidate_aliases": [graph_id],
                "workspace_root": str(root), "file": "src/viewer.py",
                "source_sha256": digest, "line_range": line_range,
                "probable_class": "Viewer", "probable_method": "render",
                "node_type": "method",
            }
            graph_row = {
                "node_id": graph_id, "file": "src/viewer.py",
                "source_sha256": digest, "line_range": line_range,
                "probable_class": "Viewer", "probable_method": "render",
                "node_type": "method", "integrity": "pass",
                "source_pointer": {
                    "workspace_root": str(root), "file": "src/viewer.py",
                    "line_range": line_range, "source_sha256": digest,
                },
                "evidence_score": {
                    "value": 8,
                    "supporting_sources": ["physical_identity", "static_topology"],
                    "sources": {"static_topology": {"state": "supported"}},
                },
                "candidate_bound_evidence": {
                    "candidate_wiring": {"state": "available", "callsite": 9},
                    "candidate_wiring_summary": {"static_route_count": 1},
                    "static_graph_evidence": {"state": "available_static_possible_wiring"},
                    "evidence_coverage": {
                        "static_topology": {"state": "available", "contribution_count": 1},
                    },
                },
            }
            fresh_row = {
                **source_row, "node_id": source_id, "integrity": "pass",
                "source_currentness": "verified_current_source",
                "candidate_kind": "current_source",
                "source_pointer": {
                    "workspace_root": str(root), "file": "src/viewer.py",
                    "line_range": line_range, "source_sha256": digest,
                },
                "evidence_score": {"value": 10, "supporting_sources": ["physical_identity"]},
                "candidate_bound_evidence": {
                    "evidence_coverage": {"static_topology": {"state": "unknown"}},
                },
            }
            projection = {
                "workspace_root": str(root),
                "canonical_query": {"issue": "render PDF viewer"},
                "runtime_targets": [graph_row],
                "source_candidates": [],
                "source_candidate_manifest": [source_row],
            }
            encoded = json.dumps(projection)
            facade = PECSServiceFacade(str(root))
            facade._projections["projection-1"] = (encoded, len(encoded.encode()))
            adapter = Mock()
            adapter.build_projection_safe.return_value = {
                "source_candidates": [fresh_row],
                "source_candidate_manifest_summary": {},
            }
            with patch.object(facade, "_resolve_adapter", return_value=adapter):
                detail = facade.projection("projection-1", candidate_id=graph_id)

            candidate = detail["candidate"]
            self.assertEqual(candidate["evidence_score"]["value"], 8)
            self.assertEqual(
                candidate["candidate_bound_evidence"]["static_graph_evidence"]["state"],
                "available_static_possible_wiring",
            )
            self.assertEqual(
                candidate["candidate_bound_evidence"]["evidence_coverage"]["static_topology"],
                {"state": "available", "contribution_count": 1},
            )
            self.assertEqual(candidate["topology_state"], "supported")
            self.assertEqual(
                candidate["projection_evidence_join"]["state"],
                "exact_same_physical_locality",
            )
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "verified_unchanged_since_consultation",
            )

    def test_large_manifest_is_losslessly_retained_and_exact_id_is_freshly_retrieved(self):
        with tempfile.TemporaryDirectory() as root_dir:
            root = Path(root_dir).resolve()
            relative = "src/viewer.py"
            digest = hashlib.sha256(b"current viewer source").hexdigest()
            candidate_id = "PECS_SOURCE_ID:retained-large-manifest"
            rows = [
                {
                    "candidate_id": f"PECS_SOURCE_ID:deferred-{index:05}",
                    "workspace_root": str(root),
                    "file": f"src/deferred_{index:05}.py",
                    "source_sha256": digest,
                    "line_range": {"start": 1, "end": 3},
                    "probable_class": "Viewer",
                    "probable_method": "open_viewer",
                    "node_type": "method",
                    "materialization_state": "unvalidated_deferred",
                    "_retention_test_padding": "manifest-row-" * 60,
                }
                for index in range(20_287)
            ]
            selected_row = {
                "candidate_id": candidate_id,
                "workspace_root": str(root),
                "file": relative,
                "source_sha256": digest,
                "line_range": {"start": 2, "end": 3},
                "probable_class": "Viewer",
                "probable_method": "open_viewer",
                "node_type": "method",
                "materialization_state": "unvalidated_deferred",
                "_retention_test_padding": "late-exact-row-" * 60,
            }
            rows.append(selected_row)
            projection = {
                "projection_id": "large-manifest",
                "workspace_root": str(root),
                "profile_class": "small",
                "canonical_query": {"issue": "Open PDF viewer"},
                "workspace_evidence_scope": {
                    "source_workspace": str(root),
                    "relationship": "same_workspace",
                    "source_role": "parent_workspace",
                },
                "source_candidate_manifest": rows,
                "source_candidates": [],
            }
            encoded = json.dumps(projection, ensure_ascii=True, separators=(",", ":"))
            self.assertGreater(len(encoded.encode("utf-8")), 16 * 1024 * 1024)
            self.assertLessEqual(len(encoded.encode("utf-8")), _MAX_UNCOMPRESSED_PROJECTION_BYTES)

            facade = PECSServiceFacade(str(root))
            self.assertTrue(facade._retain_projection("large-manifest", encoded))
            self.assertLessEqual(facade._projection_bytes, _MAX_RETAINED_PROJECTION_BYTES)
            cached_payload, cached_size = facade._projections["large-manifest"]
            self.assertIsInstance(cached_payload, bytes)
            self.assertEqual(cached_size, len(cached_payload))
            self.assertLess(cached_size, len(encoded.encode("utf-8")))
            self.assertEqual(
                facade._decode_retained_projection(facade._projections["large-manifest"]),
                encoded,
            )

            fresh = {
                **selected_row,
                "node_id": candidate_id,
                "integrity": "pass",
                "source_currentness": "verified_current_source",
                "source_pointer": {
                    "workspace_root": str(root),
                    "file": relative,
                    "line_range": selected_row["line_range"],
                    "node_id": candidate_id,
                    "source_sha256": digest,
                },
            }
            adapter = Mock()
            adapter.build_projection_safe.return_value = {
                "source_candidates": [fresh],
                "source_candidate_manifest_summary": {
                    "requested_candidate_ids": [candidate_id],
                    "materialized_candidate_ids": [candidate_id],
                },
            }
            with patch.object(facade, "_resolve_adapter", return_value=adapter):
                detail = facade.projection("large-manifest", candidate_id=candidate_id)

            self.assertEqual(detail["candidate"]["candidate_id"], candidate_id)
            self.assertTrue(detail["selection"]["fresh_materialization"])
            self.assertEqual(
                adapter.build_projection_safe.call_args.kwargs["candidate_ids"],
                [candidate_id],
            )
            self.assertTrue(adapter.build_projection_safe.call_args.kwargs["no_write"])

    def test_selective_candidate_and_page_retrieval_exclude_unrelated_large_payloads(self):
        with tempfile.TemporaryDirectory() as root_dir:
            root = Path(root_dir).resolve()
            candidates = [
                {
                    "node_id": f"candidate-{index}",
                    "file": f"src/module_{index}.py",
                    "probable_method": f"run_{index}",
                    "line_range": {"start": index + 1, "end": index + 3},
                    "candidate_bound_evidence": {"marker": f"selected-{index}"},
                }
                for index in range(4)
            ]
            projection = {
                "workspace_root": str(root),
                "canonical_query": {"issue": "inspect the selected locality"},
                "locality_assessment": {"state": "insufficient_locality"},
                "runtime_targets": candidates,
                "history_diagnostics": "HISTORY_PRIVATE_" * 80_000,
                "runtime_diagnostics": "RUNTIME_PRIVATE_" * 80_000,
                "manifest_diagnostics": [
                    {"payload": f"MANIFEST_PRIVATE_{index}_" * 200}
                    for index in range(500)
                ],
            }
            facade = PECSServiceFacade(str(root))
            encoded = json.dumps(projection, separators=(",", ":"))
            self.assertTrue(facade._retain_projection("large-consult", encoded))

            page = facade.projection(
                "large-consult", candidate_offset=1, candidate_limit=1,
            )
            self.assertEqual(len(page["candidates"]), 1)
            selected_id = page["candidates"][0]["node_id"]
            self.assertNotIn("history_diagnostics", page)
            self.assertNotIn("runtime_diagnostics", page)
            self.assertNotIn("manifest_diagnostics", page)
            page_text = json.dumps(page)
            for marker in ("HISTORY_PRIVATE", "RUNTIME_PRIVATE", "MANIFEST_PRIVATE"):
                self.assertNotIn(marker, page_text)
            self.assertLess(len(page_text.encode("utf-8")), 20_000)

            detail = facade.projection("large-consult", candidate_id=selected_id)
            self.assertEqual(detail["candidate"]["node_id"], selected_id)
            self.assertEqual(
                detail["candidate"]["candidate_bound_evidence"],
                {"marker": f"selected-{int(selected_id.rsplit('-', 1)[1])}"},
            )
            detail_text = json.dumps(detail)
            for marker in ("HISTORY_PRIVATE", "RUNTIME_PRIVATE", "MANIFEST_PRIVATE"):
                self.assertNotIn(marker, detail_text)
            self.assertLess(len(detail_text.encode("utf-8")), 20_000)

    def test_expired_and_wrong_workspace_selectors_are_denied_without_disclosure(self):
        with tempfile.TemporaryDirectory() as root_dir:
            root = Path(root_dir).resolve()
            child = root / "child"
            child.mkdir()
            facade = PECSServiceFacade(str(root))
            projection = {
                "workspace_root": str(root),
                "workspace_evidence_scope": {"source_workspace": str(child)},
                "runtime_targets": [{"node_id": "private-candidate"}],
                "history_diagnostics": "HISTORY_PRIVATE_" * 20_000,
            }
            encoded = json.dumps(projection, separators=(",", ":"))
            self.assertTrue(facade._retain_projection("scoped-consult", encoded))

            with self.assertRaisesRegex(LookupError, "missing, expired or evicted") as expired:
                facade.projection("expired-consult", candidate_id="private-candidate")
            self.assertNotIn("HISTORY_PRIVATE", str(expired.exception))

            with self.assertRaisesRegex(LookupError, "does not match the cached projection scope") as wrong_scope:
                facade.projection(
                    "scoped-consult", candidate_id="private-candidate",
                    source_workspace_root=str(root),
                )
            self.assertNotIn("HISTORY_PRIVATE", str(wrong_scope.exception))
            self.assertNotIn("private-candidate", str(wrong_scope.exception))

    def test_retained_cache_keeps_count_and_compressed_byte_bounds(self):
        with tempfile.TemporaryDirectory() as root_dir:
            facade = PECSServiceFacade(root_dir)
            for index in range(_MAX_RETAINED_PROJECTIONS + 1):
                projection = json.dumps({"payload": "x" * 4096, "index": index})
                self.assertTrue(facade._retain_projection(f"projection-{index}", projection))
            self.assertEqual(len(facade._projections), _MAX_RETAINED_PROJECTIONS)
            self.assertNotIn("projection-0", facade._projections)
            self.assertIn(f"projection-{_MAX_RETAINED_PROJECTIONS}", facade._projections)
            self.assertLessEqual(facade._projection_bytes, _MAX_RETAINED_PROJECTION_BYTES)

    def test_legacy_in_process_json_cache_entry_remains_readable(self):
        with tempfile.TemporaryDirectory() as root_dir:
            facade = PECSServiceFacade(root_dir)
            legacy = json.dumps({"status": "source_only", "runtime_targets": []})
            self.assertEqual(facade._decode_retained_projection((legacy, len(legacy))), legacy)


if __name__ == "__main__":
    unittest.main()
