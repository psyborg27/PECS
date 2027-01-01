import hashlib
import tempfile
import unittest
from pathlib import Path

from integrations.consumer_candidate_identity import exact_candidate_selectors


class ExactCandidateSelectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "module.py"
        self.source.write_text("class Box:\n    def open(self):\n        return 1\n")
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.display = {
            "candidate_id": "PECS_ID:runtime.Box.open",
            "symbol": "Box.open",
            "source": {
                "absolute_path": str(self.source),
                "range": {"start": 2, "end": 3},
                "sha256": self.digest,
            },
        }
        self.manifest_row = {
            "candidate_id": "PECS_SOURCE_ID:module.py:2-3",
            "workspace_root": str(self.root),
            "file": "module.py",
            "source_sha256": self.digest,
            "line_range": {"start": 2, "end": 3},
            "probable_class": "Box",
            "probable_method": "open",
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_exact_alias_maps_visible_runtime_id_to_retained_source_selector(self):
        result = exact_candidate_selectors(self.display, [self.manifest_row], self.root)
        self.assertEqual(result, {
            "state": "available_exact",
            "selector_id": "PECS_SOURCE_ID:module.py:2-3",
            "aliases": ["PECS_SOURCE_ID:module.py:2-3"],
        })

    def test_duplicate_exact_manifest_aliases_are_reported_without_authority_claim(self):
        duplicate = dict(self.manifest_row, candidate_id="PECS_ID:runtime.Box.open")
        result = exact_candidate_selectors(self.display, [self.manifest_row, duplicate], self.root)
        self.assertEqual(result["aliases"], sorted([
            "PECS_SOURCE_ID:module.py:2-3", "PECS_ID:runtime.Box.open",
        ]))
        self.assertEqual(result["selector_id"], self.display["candidate_id"])

    def test_graph_alias_uses_exact_physical_identity_when_qualified_name_differs(self):
        row = dict(
            self.manifest_row,
            probable_class="AutoTOC",
            candidate_aliases=[self.display["candidate_id"]],
        )
        result = exact_candidate_selectors(self.display, [row], self.root)
        self.assertEqual(result, {
            "state": "available_exact",
            "selector_id": "PECS_SOURCE_ID:module.py:2-3",
            "aliases": ["PECS_SOURCE_ID:module.py:2-3"],
        })

    def test_hash_range_symbol_workspace_or_current_path_mismatch_is_unavailable(self):
        mismatches = [
            dict(self.manifest_row, source_sha256="0" * 64),
            dict(self.manifest_row, line_range={"start": 2, "end": 4}),
            dict(self.manifest_row, probable_method="close"),
            dict(self.manifest_row, probable_class="Other"),
            dict(self.manifest_row, workspace_root=str(self.root.parent)),
            dict(self.manifest_row, file="missing.py"),
        ]
        for row in mismatches:
            with self.subTest(row=row):
                self.assertEqual(
                    exact_candidate_selectors(self.display, [row], self.root)["state"],
                    "unavailable",
                )

    def test_incomplete_and_stale_selectors_are_unavailable(self):
        self.assertEqual(exact_candidate_selectors(self.display, [], self.root)["state"], "unavailable")
        incomplete = dict(self.manifest_row, source_sha256="")
        self.assertEqual(exact_candidate_selectors(self.display, [incomplete], self.root)["state"], "unavailable")
        bad_display = dict(self.display, source=dict(self.display["source"], sha256="bad"))
        self.assertEqual(exact_candidate_selectors(bad_display, [self.manifest_row], self.root)["state"], "unavailable")

    def test_outside_workspace_path_is_unavailable(self):
        outside = dict(self.display, source=dict(self.display["source"], absolute_path=str(self.root.parent / "outside.py")))
        self.assertEqual(exact_candidate_selectors(outside, [self.manifest_row], self.root)["state"], "unavailable")


if __name__ == "__main__":
    unittest.main()
