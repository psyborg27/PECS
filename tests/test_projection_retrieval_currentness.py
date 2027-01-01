"""Retrieval-time currentness for cached source candidate ranges."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from integrations.pecs_service_facade import PECSServiceFacade


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _projection(root: Path, file: str, content: bytes, *, cached_hash=True):
    source_hash = _digest(content)
    candidate_id = "candidate-1"
    target = {
        "node_id": candidate_id,
        "file": file,
        "line_range": {"start": 2, "end": 4},
        "source_pointer": {
            "file": file,
            "line_range": {"start": 2, "end": 4},
            "source_sha256": source_hash if cached_hash else None,
            "workspace_root": str(root),
        },
        "source_sha256": source_hash if cached_hash else None,
        "candidate_bound_evidence": {
            "source_provenance": {
                "source_objects": {
                    candidate_id: {
                        "source_file": file,
                        "source_range": {"start": 2, "end": 4},
                        "current_source_sha256": source_hash if cached_hash else None,
                        "indexed_source_sha256": source_hash if cached_hash else None,
                        "source_currentness": "matches_indexed_source",
                    }
                }
            }
        },
    }
    return {
        "schema": "pecs.query.v1",
        "runtime_targets": [target],
        "human_readable_projection": "Candidate at lines 2-4",
    }


class TestProjectionRetrievalCurrentness(unittest.TestCase):
    def _cache(self, facade, projection):
        encoded = json.dumps(projection)
        facade._projections["projection-1"] = (encoded, len(encoded.encode("utf-8")))

    def test_changed_file_keeps_cached_range_as_historical_and_clears_current_range(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "feature.py"
            original = b"def old():\n    pass\n\n\n"
            source.write_bytes(original)
            facade = PECSServiceFacade(str(root))
            cached = _projection(root, "feature.py", original)
            self._cache(facade, cached)
            source.write_bytes(b"\n\ndef old():\n    pass\n\n\n")

            result = facade.projection("projection-1", candidate_id="candidate-1")
            candidate = result["candidate"]
            self.assertEqual(candidate["line_range"], {"start": 2, "end": 4})
            self.assertEqual(candidate["cached_line_range"], {"start": 2, "end": 4})
            self.assertIsNone(candidate["current_line_range"])
            self.assertTrue(candidate["fresh_selective_consultation_required"])
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "stale_source_changed_since_consultation",
            )
            self.assertEqual(candidate["source_pointer"], cached["runtime_targets"][0]["source_pointer"])
            self.assertNotEqual(
                candidate["current_source_sha256_at_retrieval"],
                candidate["cached_source_sha256"],
            )

    def test_unchanged_file_exposes_current_line_range(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "feature.py"
            content = b"def feature():\n    return 1\n\n"
            source.write_bytes(content)
            facade = PECSServiceFacade(str(root))
            self._cache(facade, _projection(root, "feature.py", content))

            candidate = facade.projection(
                "projection-1", candidate_id="candidate-1"
            )["candidate"]
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "verified_unchanged_since_consultation",
            )
            self.assertEqual(candidate["current_line_range"], {"start": 2, "end": 4})
            self.assertFalse(candidate["fresh_selective_consultation_required"])
            self.assertEqual(
                candidate["current_source_sha256_at_retrieval"],
                candidate["cached_source_sha256"],
            )

    def test_missing_cached_hash_is_unknown_not_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "feature.py"
            content = b"def feature():\n    return 1\n"
            source.write_bytes(content)
            facade = PECSServiceFacade(str(root))
            self._cache(
                facade, _projection(root, "feature.py", content, cached_hash=False)
            )

            candidate = facade.projection(
                "projection-1", candidate_id="candidate-1"
            )["candidate"]
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "unknown_missing_cached_hash",
            )
            self.assertIsNone(candidate["current_line_range"])
            self.assertEqual(candidate["cached_line_range"], {"start": 2, "end": 4})

    def test_missing_source_file_is_unavailable_and_not_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            facade = PECSServiceFacade(str(root))
            projection = _projection(root, "missing.py", b"def feature():\\n    pass\\n")
            self._cache(facade, projection)

            candidate = facade.projection(
                "projection-1", candidate_id="candidate-1"
            )["candidate"]
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "unavailable_source_file",
            )
            self.assertIsNone(candidate["current_line_range"])
            self.assertEqual(candidate["cached_line_range"], {"start": 2, "end": 4})

    def test_nested_child_source_uses_child_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "child"
            child.mkdir()
            source = child / "feature.py"
            content = b"def feature():\n    return 1\n"
            source.write_bytes(content)
            facade = PECSServiceFacade(str(root))
            projection = _projection(child, "feature.py", content)
            projection["workspace_evidence_scope"] = {
                "service_workspace": str(root),
                "source_workspace": str(child),
                "relationship": "nested_child",
            }
            self._cache(facade, projection)

            candidate = facade.projection(
                "projection-1", candidate_id="candidate-1"
            )["candidate"]
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "verified_unchanged_since_consultation",
            )

    def test_symlink_escape_is_not_read_as_current_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "parent"
            outside = Path(directory) / "outside.py"
            root.mkdir()
            outside.write_bytes(b"def outside():\n    pass\n")
            (root / "escape.py").symlink_to(outside)
            facade = PECSServiceFacade(str(root))
            projection = _projection(root, "escape.py", outside.read_bytes())
            self._cache(facade, projection)

            candidate = facade.projection(
                "projection-1", candidate_id="candidate-1"
            )["candidate"]
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "unavailable_source_path_outside_scope",
            )
            self.assertIsNone(candidate["current_line_range"])

    def test_full_cached_projection_qualifies_candidates_without_mutating_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "feature.py"
            original = b"def feature():\n    return 1\n"
            source.write_bytes(original)
            facade = PECSServiceFacade(str(root))
            projection = _projection(root, "feature.py", original)
            self._cache(facade, projection)
            source.write_bytes(b"\n" + original)

            result = facade.projection("projection-1")
            candidate = result["runtime_targets"][0]
            self.assertEqual(
                result["source_currentness_at_retrieval"],
                "stale_cached_source_ranges",
            )
            self.assertEqual(
                candidate["line_range_currentness_at_retrieval"],
                "stale_source_changed_since_consultation",
            )
            self.assertIsNone(candidate["current_line_range"])
            self.assertEqual(
                result["human_readable_projection"],
                projection["human_readable_projection"],
            )
            cached = json.loads(facade._projections["projection-1"][0])
            self.assertNotIn(
                "line_range_currentness_at_retrieval",
                cached["runtime_targets"][0],
            )


if __name__ == "__main__":
    unittest.main()
