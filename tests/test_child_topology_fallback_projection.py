"""Keep child source-scan fallback separate from incomplete-index candidates."""
from __future__ import annotations

import copy
import unittest

from integrations.pecs_service_facade import (
    PECSServiceFacade, _ranked_locality_candidates,
)


def _candidate(candidate_id: str, *, kind: str, score: int, static_state: str):
    file_path = "qt_large_pdf_viewer_new_20251201.py"
    source_pointer = {
        "file": file_path,
        "line_range": {"start": 52, "end": 54},
        "source_sha256": "a" * 64,
        "workspace_root": "/synthetic/Beta 2",
    }
    candidate = {
        "candidate_id": candidate_id,
        "node_id": candidate_id,
        "file": file_path,
        "probable_class": "QtLargePDFViewer_new_20251201",
        "probable_method": "load_pdf",
        "symbol_name": "QtLargePDFViewer_new_20251201.load_pdf",
        "node_type": "method",
        "line_range": {"start": 52, "end": 54},
        "source_sha256": "a" * 64,
        "source_pointer": source_pointer,
        "candidate_kind": kind,
        "authority_type": "advisory",
        "advisory": True,
        "matched_query_terms": ["pdf", "viewer"],
        "matched_term_count": 2,
        "evidence_score": {
            "value": score,
            "matched_terms": ["pdf", "viewer"],
            "supporting_sources": ["physical identity"],
            "sources": {
                "static_topology": {
                    "state": "supported" if static_state == "available" else "unknown",
                    "citations": [{
                        "cluster_id": "ec-qt_large_pdf_viewer_new_20251201-d1805ad5a8e2c401",
                        "artifact": ".pecs/locality_index.json",
                    }] if static_state == "available" else [],
                },
            },
        },
        "candidate_bound_evidence": {
            "candidate_node_id": candidate_id,
            "clusters": ([{
                "cluster_id": "ec-qt_large_pdf_viewer_new_20251201-d1805ad5a8e2c401",
                "evidence_artifact_refs": [".pecs/locality_index.json"],
            }] if static_state == "available" else []),
            "evidence_coverage": {
                "physical_identity": {"state": "available"},
                "static_topology": {
                    "state": static_state,
                    "contribution_count": 1 if static_state == "available" else 0,
                },
                "runtime_observation": {"state": "unknown"},
                "chat_history": {"state": "unknown"},
                "conversation_episodes": {"state": "unknown"},
            },
            "historical_evidence": {"state": "unknown", "records": [], "episodes": []},
            "contradictions": {"state": "none_observed", "observed": []},
            "runtime_evidence": {"state": "unknown", "records": []},
        },
    }
    if kind == "nested_source_discovery":
        candidate.update({
            "match_basis": "current_source_query_terms",
            "source_currentness": "observed_current_at_consultation",
            "candidate_bound_evidence": {
                **candidate["candidate_bound_evidence"],
                "evidence_coverage": {
                    **candidate["candidate_bound_evidence"]["evidence_coverage"],
                    "static_topology": {
                        "state": "unknown",
                        "reason": "the nested child workspace index is missing",
                    },
                },
            },
        })
    return candidate


class ChildTopologyFallbackProjectionTests(unittest.TestCase):
    def test_missing_child_index_ranks_and_projects_only_source_scan_candidates(self):
        candidate_id = (
            "PECS_ID:qt_large_pdf_viewer_new_20251201."
            "QtLargePDFViewer_new_20251201.load_pdf"
        )
        indexed = _candidate(
            candidate_id, kind="graph_candidate", score=9, static_state="available"
        )
        fallback = _candidate(
            candidate_id, kind="nested_source_discovery", score=6, static_state="unknown"
        )
        structural_only = _candidate(
            "PECS_ID:qt_large_pdf_viewer_new_20251201.QtLargePDFViewer_new_20251201.pdf_path",
            kind="graph_candidate", score=9, static_state="available",
        )
        projection = {
            "canonical_query": {"issue": "PDF viewer"},
            "status": "partial",
            "locality_assessment": {"state": "insufficient_locality"},
            "workspace_root": "/synthetic/Auto-TOC",
            "workspace_evidence_scope": {
                "source_workspace": "/synthetic/Beta 2",
                "source_role": "unspecified",
                "child_code": {"index": {"state": "missing"}},
                "parent_history": {
                    "workspace": "/synthetic/Auto-TOC",
                    "source_state": "ingested",
                    "indexed_thread_count": 1,
                    "indexed_message_count": 1,
                },
            },
            "source_candidates": [indexed],
            "runtime_targets": [indexed, structural_only],
            "advisory_localities": [fallback],
            "nested_source_candidates": [fallback],
            "candidate_coverage": {"total": 1, "returned": 1, "next_offset": None},
            "conversation_evidence": {},
        }
        original_indexed = copy.deepcopy(indexed)

        ranked = _ranked_locality_candidates(projection)
        self.assertEqual([(node_id, collection) for _target, node_id, collection in ranked], [
            (candidate_id, "nested_source_candidates"),
        ])

        card = PECSServiceFacade.compact_locality_card_v2(projection, "fixture")
        self.assertEqual(
            [item["candidate_id"] for item in card["candidates"]], [candidate_id]
        )
        rendered = card["human_readable_projection"]
        self.assertIn("load_pdf", rendered)
        self.assertNotIn("ec-qt_large_pdf_viewer_new_20251201", rendered)
        self.assertNotIn(".pecs/locality_index.json", rendered)
        self.assertIn("topology unknown", rendered)
        self.assertEqual(indexed, original_indexed)
        self.assertEqual(
            projection["runtime_targets"][1]["candidate_id"],
            structural_only["candidate_id"],
        )


if __name__ == "__main__":
    unittest.main()
