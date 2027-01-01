from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_service_facade import PECSServiceFacade, _ranked_locality_candidates
from pecs_query.evidence_contract import explicit_symbols
from pecs_query.query_parser import QueryParser
from runtime.workspace.source_symbol_index import SourceSymbolIndex


class ExactSymbolRankingRegressionTests(unittest.TestCase):
    def test_generic_pdf_viewer_terms_are_not_exact_private_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "viewer.py"
            source.write_text(
                "def _pdf():\n    return None\n"
                "def _viewer():\n    return None\n"
                "class PdfViewer:\n    def open(self):\n        return None\n",
                encoding="utf-8",
            )
            index = SourceSymbolIndex.empty(root)
            index.update_file(source)

            candidates, _ = index.discover_query_terms(
                QueryParser.parse("PDF viewer").terms,
                explicit_symbol_names=explicit_symbols("PDF viewer"),
            )

            self.assertTrue(candidates)
            self.assertFalse(any(item["exact_symbol_match"] for item in candidates))

            exact_candidates, _ = index.discover_query_terms(
                QueryParser.parse("PdfViewer").terms,
                explicit_symbol_names=explicit_symbols("PdfViewer"),
            )
            self.assertTrue(any(item["exact_symbol_match"] for item in exact_candidates))

    def test_behavioral_test_source_is_retained_after_primary_source_before_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            implementation = root / "src" / "pdf_viewer.py"
            implementation.parent.mkdir(parents=True)
            implementation.write_text(
                "class PdfViewer:\n    def open(self):\n        return None\n",
                encoding="utf-8",
            )
            test_file = root / "tests" / "test_pdf_viewer.py"
            test_file.parent.mkdir(parents=True)
            test_file.write_text(
                "def test_pdf_viewer_display():\n    return None\n",
                encoding="utf-8",
            )
            index = SourceSymbolIndex.empty(root)
            index.update_files([test_file, implementation])

            bounded, _ = index.discover_query_terms(
                ["pdf", "viewer"], max_candidates=1,
            )
            all_candidates, _ = index.discover_query_terms(
                ["pdf", "viewer"], max_candidates=10,
            )

            self.assertEqual(bounded[0]["file"], "src/pdf_viewer.py")
            test_candidate = next(item for item in all_candidates if item["file"].startswith("tests/"))
            self.assertEqual(test_candidate["candidate_role"], "test_evidence")

    def test_behavioral_test_score_does_not_outrank_primary_source(self) -> None:
        def candidate(node_id: str, file: str, score: int) -> dict:
            return {
                "node_id": node_id,
                "file": file,
                "symbol_name": "open_pdf_viewer",
                "node_type": "function",
                "line_range": {"start": 1, "end": 2},
                "source_pointer": {
                    "file": file,
                    "line_range": {"start": 1, "end": 2},
                },
                "matched_query_terms": ["pdf", "viewer"],
                "evidence_score": {"value": score},
            }

        projection = {
            "canonical_query": {"issue": "PDF viewer"},
            "source_candidates": [
                candidate("test", "tests/test_pdf_viewer.py", 9),
                candidate("implementation", "src/pdf_viewer.py", 5),
            ],
        }

        ranked = _ranked_locality_candidates(projection)

        self.assertEqual(ranked[0][0]["node_id"], "implementation")
        self.assertEqual(ranked[1][0]["node_id"], "test")

    def test_default_card_separates_test_evidence_from_primary_candidates(self) -> None:
        def candidate(node_id: str, file: str, score: int) -> dict:
            return {
                "node_id": node_id,
                "candidate_kind": "nested_source_discovery",
                "file": file,
                "symbol_name": "open_pdf_viewer",
                "node_type": "function",
                "line_range": {"start": 10, "end": 14},
                "source_pointer": {
                    "file": file,
                    "line_range": {"start": 10, "end": 14},
                    "source_sha256": node_id.ljust(64, "0")[:64],
                },
                "matched_query_terms": ["pdf", "viewer"],
                "evidence_score": {"value": score, "matched_terms": ["pdf", "viewer"]},
            }

        projection = {
            "canonical_query": {"issue": "PDF viewer"},
            "status": "partial",
            "locality_assessment": {"state": "insufficient_locality"},
            "source_candidates": [
                candidate("test", "tests/test_pdf_viewer.py", 9),
                candidate("implementation", "src/pdf_viewer.py", 5),
            ],
        }

        card = PECSServiceFacade.compact_locality_card_v2(projection, "test-card")

        self.assertEqual(card["candidates"][0]["candidate_id"], "implementation")
        self.assertEqual(card["behavioral_evidence"][0]["candidate_id"], "test")
        self.assertIn("src/pdf_viewer.py:10-14", card["human_readable_projection"])
        self.assertIn("tests/test_pdf_viewer.py:10-14", card["human_readable_projection"])
        self.assertEqual(card["implementation_candidate_state"], "available")

    def test_hardener_separates_test_only_sources_from_implementation_candidates(self) -> None:
        projection = {
            "canonical_query": {"issue": "PDF viewer"},
            "locality_assessment": {"state": "insufficient_locality"},
            "source_candidates": [{
                "node_id": "test-candidate",
                "candidate_kind": "current_source",
                "file": "tests/test_pdf_viewer.py",
                "symbol_name": "test_pdf_viewer",
                "probable_method": "test_pdf_viewer",
                "node_type": "function",
                "line_range": {"start": 3, "end": 8},
                "source_pointer": {
                    "file": "tests/test_pdf_viewer.py",
                    "line_range": {"start": 3, "end": 8},
                    "source_sha256": "a" * 64,
                },
                "matched_query_terms": ["pdf", "viewer"],
                "evidence_score": {"value": 9, "matched_terms": ["pdf", "viewer"]},
            }],
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertIn("No supported implementation candidate identified", card)
        self.assertIn("tests/test_pdf_viewer.py:3-8", card)
        self.assertIn("Behavioral evidence (not implementation candidates)", card)

    def test_evidence_score_precedes_exact_symbol_hint(self) -> None:
        def candidate(node_id: str, score: int, exact: bool) -> dict:
            return {
                "node_id": node_id,
                "file": f"src/{node_id}.py",
                "symbol_name": f"open_{node_id}",
                "node_type": "function",
                "line_range": {"start": 1, "end": 2},
                "source_pointer": {
                    "file": f"src/{node_id}.py",
                    "line_range": {"start": 1, "end": 2},
                },
                "evidence_score": {"value": score},
                "exact_symbol_match": exact,
            }

        projection = {
            "canonical_query": {"issue": "open PDF viewer"},
            "source_candidates": [candidate("helper", 5, True), candidate("implementation", 9, False)],
        }

        ranked = _ranked_locality_candidates(projection)

        self.assertEqual(ranked[0][0]["node_id"], "implementation")


if __name__ == "__main__":
    unittest.main()
