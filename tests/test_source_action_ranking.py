"""Static source action matches may order wired candidates without score changes."""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path
import tempfile
import unittest

from integrations.pecs_service_facade import _ranked_locality_candidates


class SourceActionRankingTests(unittest.TestCase):
    def test_current_direct_action_call_breaks_a_subject_only_tie_on_wired_candidates(self):
        source = (
            "def dispatch(queue, pages):\n"
            "    filtered = filter_pages(pages)\n"
            "    enqueue_job(queue)\n"
            "    return filtered\n"
            "\n"
            "def filter_pages(pages):\n"
            "    return pages\n"
            "\n"
            "def enqueue_job(queue):\n"
            "    return queue.enqueue('ocr')\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            relative = "ocr.py"
            path = root / relative
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            tree = ast.parse(source)
            definitions = {
                node.name: node for node in tree.body
                if isinstance(node, ast.FunctionDef)
            }
            callsites = {
                node.func.id: node.lineno
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }

            def row(node_id: str, method: str) -> dict:
                node = definitions[method]
                caller_id = "dispatch-node"
                target_id = node_id
                return {
                    "node_id": node_id,
                    "candidate_id": node_id,
                    "candidate_kind": "current_source",
                    "file": relative,
                    "probable_file": relative,
                    "probable_method": method,
                    "node_type": "function",
                    "line_range": {"start": node.lineno, "end": node.end_lineno},
                    "source_sha256": digest,
                    "source_pointer": {
                        "workspace_root": str(root),
                        "file": relative,
                        "line_range": {"start": node.lineno, "end": node.end_lineno},
                        "source_sha256": digest,
                    },
                    "evidence_score": {"value": 9, "matched_terms": ["ocr", "job"]},
                    "matched_query_terms": ["ocr", "job"],
                    "candidate_bound_evidence": {
                        "matched_query_terms": ["ocr", "job"],
                        "candidate_wiring": {
                            "incoming_edge_fallback": {
                                "paths": [{
                                    "state": "available_static_possible_wiring",
                                    "route_direction": "source_to_candidate",
                                    "path_source_node_id": caller_id,
                                    "path_target_node_id": target_id,
                                    "nodes": [{"node_id": caller_id}, {"node_id": target_id}],
                                    "edges": [{
                                        "edge_type": "method_call",
                                        "direction": "source_to_target",
                                        "callsite_line": callsites[method],
                                    }],
                                }],
                            },
                        },
                    },
                }

            filtered = row("a-filter", "filter_pages")
            enqueue = row("z-enqueue", "enqueue_job")
            projection = {
                "canonical_query": {"issue": "enqueue OCR job"},
                "source_candidates": [filtered, enqueue],
            }
            ranked = _ranked_locality_candidates(projection)
            self.assertEqual([item[1] for item in ranked], ["z-enqueue", "a-filter"])
            self.assertEqual(
                [item[0]["evidence_score"]["value"] for item in ranked], [9, 9]
            )

            # A stale source hash cannot supply the action match; the baseline
            # lexical order is retained rather than upgrading stale evidence.
            enqueue["source_pointer"]["source_sha256"] = "0" * 64
            ranked_stale = _ranked_locality_candidates(projection)
            self.assertEqual([item[1] for item in ranked_stale], ["a-filter", "z-enqueue"])

            # A source call without a candidate-bound, directed static route
            # cannot affect ordering, even when the current source hash matches.
            enqueue["source_pointer"]["source_sha256"] = digest
            enqueue["candidate_bound_evidence"]["candidate_wiring"]["incoming_edge_fallback"]["paths"] = []
            ranked_unwired = _ranked_locality_candidates(projection)
            self.assertEqual([item[1] for item in ranked_unwired], ["a-filter", "z-enqueue"])


if __name__ == "__main__":
    unittest.main()
