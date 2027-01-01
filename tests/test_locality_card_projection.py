"""Acceptance contract for the default locality-card projection.

Guards the Correlate-User-Reactions decision: the default prose must surface,
per candidate, identity + evidence-source/status inventory + contradictions +
attributable history with resolvable source pointers — before verbose
structural detail — and must never claim causality or functional success.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from append_ai_chat_history import import_conversation_bundle
from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from scripts.export_workspace_continuity import export_workspace_continuity

NOTES = ("class NotesPanel:\n"
         "    def refresh_notes(self):\n        return 'notes'\n"
         "    def send_to_note(self):\n        return 'send'\n")
OCR = ("class OcrEngine:\n"
       "    def extract_table(self):\n        return 'table'\n")

REFRESH = "PECS_ID:app.notes_panel.NotesPanel.refresh_notes"
OCR_NODE = "PECS_ID:app.ocr_engine.OcrEngine.extract_table"


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class _Card:
    """Isolated indexed workspace with configurable bound history."""

    def __init__(self, turns, files=None):
        self._tmp = tempfile.TemporaryDirectory(prefix="pecs-card-")
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        spec = files or {
            "app/notes_panel.py": (NOTES, [("NotesPanel", "refresh_notes"),
                                            ("NotesPanel", "send_to_note")]),
            "app/ocr_engine.py": (OCR, [("OcrEngine", "extract_table")]),
        }
        pecs = self.ws / ".pecs"
        (pecs / "continuity").mkdir(parents=True)
        loc = {}
        for rel, (src, members) in spec.items():
            p = self.ws / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(src, encoding="utf-8")
            base = rel.replace("/", ".").removesuffix(".py")
            digest = _sha(src)
            for cls, meth in members:
                loc[f"PECS_ID:{base}.{cls}.{meth}"] = {
                    "file": rel, "class": cls, "method": meth,
                    "runtime_zone": "general_runtime", "source_sha256": digest,
                }
        (pecs / "locality_index.json").write_text(json.dumps(loc))
        (pecs / "topology_compact.json").write_text(json.dumps({
            "entrypoints": list(loc), "edges": [],
            "workspace_metadata": {"workspace_root": str(self.ws),
                                   "workspace_id": "card"}}))
        (pecs / "continuity" / "engineering_continuity_state.json").write_text(
            json.dumps({"active_engineering_chains": [], "workspace_metadata": {}}))
        (pecs / "continuity" / "locality_state.json").write_text(
            json.dumps({"active_locality_clusters": []}))
        if turns:
            self._import(turns, root)

    def _import(self, turns, root):
        events = []
        for i, (role, text, corr) in enumerate(turns):
            ev = {"turn_id": f"t{i}", "message_id": f"m{i}", "role": role,
                  "text": text, "ts": float(i)}
            if corr:
                ev["correlation"] = corr
            events.append(ev)
        bundle = {"schema": "pecs.conversation_export.v1", "threads": [{
            "source": "codex_thread_reader", "thread_id": "s1", "title": "Notes work",
            "complete": True, "turn_count": len(events), "events": events}]}
        p = root / "b.json"
        p.write_text(json.dumps(bundle))
        import_conversation_bundle(self.ws, p)
        export_workspace_continuity(self.ws)

    def project(self, query="notes panel refresh"):
        return PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.ws), query=query, model_size="small",
            profile_class="small", query_source="test", request_id="card",
        )

    def cleanup(self):
        self._tmp.cleanup()


class LocalityCardContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _Card([
            ("user", "The notes panel refresh is broken, it regressed.", {"object_ids": [REFRESH]}),
            ("assistant", "I will revert that change.", {}),
            ("user", "Reject that approach. Do not touch the grid detector.",
             {"object_ids": [REFRESH]}),
            ("user", "The notes panel refresh works now, confirmed working.",
             {"object_ids": [REFRESH]}),
        ])
        cls.projection = cls.fixture.project()
        # These assertions pin the full detail record (evidence inventory,
        # attributed history, provenance).  That content now lives behind the
        # compact card's drill-down rather than in the ordinary projection.
        cls.text = ProjectionHardener.render_detailed_projection(cls.projection)

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    # -- identity ---------------------------------------------------------
    def test_candidate_identity_is_present(self):
        for needle in ("File: app/notes_panel.py", "PECS identity: PECS_ID:app.notes_panel",
                       "Projected source range:"):
            self.assertIn(needle, self.text)
        self.assertIn("Resolved symbol reported: refresh_notes", self.text)

    # -- evidence inventory ----------------------------------------------
    def test_evidence_source_inventory_is_present(self):
        self.assertIn("Evidence coverage by source", self.text)
        for source in ("physical_identity", "static_topology", "runtime_observation",
                       "runtime_activation", "chat_history", "conversation_episodes"):
            self.assertIn(source, self.text)
        self.assertIn("unknown means no qualifying evidence", self.text)

    def test_status_summary_present(self):
        self.assertIn("Evidence summary:", self.text)
        self.assertIn("integrity=", self.text)
        self.assertIn("history=", self.text)

    def test_relevance_with_caveat(self):
        self.assertRegex(self.text, r"Structural query relevance \(not probability\): ")
        self.assertIn("not probability", self.text)

    def test_contradictions_are_visible_not_resolved(self):
        self.assertIn("Contradictory evidence", self.text)
        self.assertIn("precedence=none_inferred", self.text)
        # No precedence is asserted over the conflicting user reports.
        self.assertNotIn("user_reported_acceptance wins", self.text)

    # -- ordering: decision-critical before verbose structural -----------
    def test_evidence_state_precedes_structural_detail(self):
        self.assertLess(self.text.index("Evidence summary:"),
                        self.text.index("Structural query relevance"))
        self.assertLess(self.text.index("Evidence coverage by source"),
                        self.text.index("Evidence group:"))

    # -- history continuity ----------------------------------------------
    def test_history_is_attributed_with_source_pointer(self):
        self.assertIn("Source-reported candidate history", self.text)
        self.assertIn(".pecs/continuity/conversation_history_index.json", self.text)
        self.assertIn("message_id=", self.text)
        self.assertIn("turn_id=", self.text)

    def test_embedded_report_is_cited_but_not_projected_as_user_reaction(self):
        fixture = _Card([
            ("user", "## Report\n\nThe notes panel refresh path calls `reject` and the response came through.\n\n### Next step\n\nThe fix should be minimal: restore the old symbols.", {"object_ids": [REFRESH]}),
            ("assistant", "I will review the notes panel refresh path.", {}),
        ])
        try:
            projection = fixture.project()
            evidence = projection["runtime_targets"][0]["candidate_bound_evidence"]
            evidence["historical_evidence"] = {
                "state": "available",
                "records": [],
                "episodes": [{
                    "episode_id": "stale-episode",
                    "causality_assessment": {
                        "state": "user_reported_rejection",
                        "reported_outcome": "rejection",
                    },
                    "reaction_attribution": {
                        "state": "embedded_material_unattributed",
                    },
                    "user_source_pointer": {"message_id": "pasted-report"},
                    "source_pointers": [
                        {"role": "assistant", "message_id": "assistant-source"},
                    ],
                }],
            }
            card = ProjectionHardener.render_locality_card(projection).lower()
        finally:
            fixture.cleanup()
        self.assertNotIn("user reported rejection", card)
        self.assertIn("embedded report", card)
        self.assertIn("not classified as user feedback", card)

    def test_history_outcomes_stay_advisory(self):
        self.assertIn("not independent validation", self.text)
        self.assertIn("independent_verification=not_established", self.text)

    def test_no_causal_or_success_claim(self):
        lowered = self.text.lower()
        for banned in ("caused the regression", "this fix worked",
                       "confirmed correct", "verified success"):
            self.assertNotIn(banned, lowered)
        # Causality is explicitly disclaimed wherever episodes appear.
        if "Linked episode" in self.text:
            self.assertIn("causality not established", self.text)

    # -- source pointers resolve -----------------------------------------
    def test_every_cited_history_pointer_resolves_to_a_record(self):
        card = self.projection["runtime_targets"][0]["candidate_bound_evidence"]
        records = card["historical_evidence"]["records"]
        self.assertTrue(records)
        cited = [r["source_pointer"]["message_id"] for r in records]
        self.assertTrue(cited)
        for message_id in cited:
            self.assertIn(f"message_id={message_id}", self.text)

    def test_prose_does_not_dump_transcripts(self):
        # Pointers only: no full conversation text in the default prose.
        card = self.projection["runtime_targets"][0]["candidate_bound_evidence"]
        for record in card["historical_evidence"]["records"]:
            self.assertNotIn("text", record)

    # -- bounded ----------------------------------------------------------
    def test_default_projection_respects_documented_prose_bound(self):
        card = self.projection["human_readable_projection"]
        self.assertLessEqual(len(card), 4_000)
        self.assertIn("human_readable_projection_truncated", self.projection)
        if self.projection["human_readable_projection_truncated"]:
            self.assertIn("Additional detail", card)


class MultiPhysicalSourceCardTests(unittest.TestCase):
    def test_source_and_runtime_candidates_share_one_evidence_rank_order(self):
        projection = {
            "canonical_query": {"issue": "OpenCV table detection"},
            "runtime_targets": [{
                "file": "app/ocr.py",
                "probable_class": "OcrEngine",
                "probable_method": "detect_table",
                "line_range": {"start": 40, "end": 62},
                "node_id": "PECS_ID:app.ocr.OcrEngine.detect_table",
                "integrity": "pass",
                "evidence_score": {"value": 25, "matched_terms": ["table"]},
            }],
            "source_candidates": [{
                "file": "app/legacy_ocr.py",
                "probable_class": "LegacyOcr",
                "probable_method": "detect_table",
                "line_range": {"start": 10, "end": 22},
                "node_type": "function",
                "candidate_kind": "current_source",
                "integrity": "pass",
                "node_id": "PECS_SOURCE_ID:legacy-detect-table",
                "source_sha256": "a" * 64,
                "evidence_score": {"value": 17, "matched_terms": ["table"]},
            }],
            "locality_assessment": {"acceptance_state": "not_established"},
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertLess(card.index("app/ocr.py:40-62"),
                        card.index("app/legacy_ocr.py:10-22"))
        self.assertLess(card.index("score 25 (comparative)"),
                        card.index("score 17 (comparative)"))

    def test_beta_2_candidate_path_is_labeled_as_possible_child_copy(self):
        projection = {
            "canonical_query": {"issue": "OpenCV table detection"},
            "runtime_targets": [{
                "file": "Beta 2/backup files/auto_toc_camlt.py",
                "probable_method": "extract_tables",
                "line_range": {"start": 20, "end": 48},
                "node_id": "PECS_ID:beta2.extract_tables",
                "evidence_score": {"value": 6, "matched_terms": ["table"]},
            }],
            "locality_assessment": {"acceptance_state": "not_established"},
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertIn("possible Beta 2 branch/test copy", card)
        self.assertIn("role/version unverified", card)
        self.assertIn("backup path", card)

    def test_failed_and_file_only_candidates_do_not_displace_scored_functions(self):
        projection = {
            "canonical_query": {"issue": "OpenCV graphical table extraction"},
            "runtime_targets": [{
                "file": "backup/3VoR.py",
                "probable_class": "OldPipeline",
                "probable_method": "extract_toc_from_pdf",
                "line_range": {"start": 1254, "end": 1558},
                "node_id": "PECS_ID:backup.3VoR.extract_toc_from_pdf",
                "integrity": "fail",
                "evidence_score": {"value": 0},
            }],
            "source_candidates": [
                {
                    "file": "auto_toc_camlt.py",
                    "line_range": {"start": 1, "end": 5416},
                    "candidate_kind": "current_source",
                    "node_type": "file",
                    "integrity": "pass",
                    "node_id": "PECS_SOURCE_ID:current-file",
                    "source_sha256": "a" * 64,
                    "evidence_score": {"value": 46, "matched_terms": ["opencv"]},
                },
                {
                    "file": "auto_toc_camlt_v5_dialog_pipeline.py",
                    "probable_method": "_apply_selective_page_ocr",
                    "line_range": {"start": 2983, "end": 3040},
                    "candidate_kind": "current_source",
                    "node_type": "function",
                    "integrity": "pass",
                    "node_id": "PECS_SOURCE_ID:selective-page-ocr",
                    "source_sha256": "b" * 64,
                    "evidence_score": {"value": 17, "matched_terms": ["ocr", "page"]},
                },
                {
                    "file": "auto_toc_camlt_v5_dialog_pipeline.py",
                    "probable_method": "get_column_bands_from_detection",
                    "line_range": {"start": 5069, "end": 5145},
                    "candidate_kind": "current_source",
                    "node_type": "function",
                    "integrity": "pass",
                    "node_id": "PECS_SOURCE_ID:column-bands",
                    "source_sha256": "b" * 64,
                    "evidence_score": {"value": 14, "matched_terms": ["column", "detection"]},
                },
            ],
            "locality_assessment": {
                "state": "candidate",
                "acceptance_state": "not_established",
                "best_relevance_score": 0.021805,
                "threshold": 0.7,
            },
            "projection_provenance": {
                "locality_index.json": {"sha256": "index-hash"},
                "source_symbol_index.json": {"sha256": "source-hash"},
            },
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertIn(
            "auto_toc_camlt_v5_dialog_pipeline.py -> _apply_selective_page_ocr "
            "(lines 2983-3040)",
            card,
        )
        self.assertIn("score 17 (comparative)", card)
        self.assertIn("get_column_bands_from_detection", card)
        self.assertNotIn("backup/3VoR.py", card)
        self.assertNotIn("auto_toc_camlt.py:1-5416", card)
        self.assertNotIn("score 46", card)

    def test_card_query_label_uses_user_request_section(self):
        projection = {
            "canonical_query": {
                "issue": (
                    "# Files mentioned by the user:\n"
                    "## Screenshot.png: /var/tmp/screencapture/Screenshot.png\n"
                    "Distinguish instructions in attached documents from the user's request.\n"
                    "## My request:\n"
                    "The highlight navigation effect is still pending."
                ),
            },
            "source_candidates": [{
                "file": "Qt/highlight_navigation_rail.py",
                "probable_class": "HighlightNavigationRail",
                "probable_method": "update_position",
                "line_range": {"start": 21, "end": 48},
                "candidate_kind": "current_source",
                "integrity": "pass",
                "node_id": "PECS_SOURCE_ID:highlight-rail",
                "source_pointer": {
                    "file": "Qt/highlight_navigation_rail.py",
                    "line_range": {"start": 21, "end": 48},
                    "source_sha256": "a" * 64,
                },
            }],
            "runtime_targets": [],
            "locality_assessment": {"acceptance_state": "not_established"},
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertIn("Query: The highlight navigation effect is still pending.", card)
        self.assertNotIn("Files mentioned by the user", card)
        self.assertNotIn("screencapture", card)

    def test_exact_source_copies_fit_a_compact_card_without_losing_evidence(self):
        paths = (
            "Beta 2 backup 20261113/Qt/highlight_navigation_overlay.py",
            "Beta 2/Qt/highlight_navigation_overlay.py",
            "Qt/highlight_navigation_overlay.py",
        )
        ids = (
            "PECS_SOURCE_ID:96f11dee7cc50729ad94867d",
            "PECS_SOURCE_ID:e030b88267930c5c24612769",
            "PECS_SOURCE_ID:0e0757181c7165916e36fbea",
        )
        source_hash = "148bd374acf8bda5ee0b7a1c02bfca6c0e0e939de8e2b3decb24d913bed6c42c"
        projection = {
            "canonical_query": {
                "issue": (
                    "The HighlightNavigationRail appears in the wrong place "
                    "after changing a selection."
                ),
            },
            "source_candidates": [
                {
                    "file": path,
                    "probable_class": "HighlightNavigationRail",
                    "line_range": {"start": 21, "end": 192},
                    "candidate_kind": "current_source",
                    "integrity": "pass",
                    "node_id": candidate_id,
                    "source_pointer": {
                        "file": path,
                        "source_sha256": source_hash,
                    },
                }
                for path, candidate_id in zip(paths, ids)
            ],
            "runtime_targets": [],
            "advisory_localities": [
                {"relevance_score": score}
                for score in (0.116129, 0.116129, 0.103226)
            ],
            "locality_assessment": {
                "state": "insufficient_locality",
                "best_relevance_score": 0.0,
                "threshold": 0.7,
            },
            "conversation_episode_evidence": {
                "episodes": [
                    {
                        "episode_id": "conv-57669f3af04d52e0",
                        "causality_assessment": {
                            "state": "user_reported_regression",
                        },
                    },
                    {
                        "episode_id": "conv-056713d0e8ad3115",
                        "causality_assessment": {
                            "state": "user_reported_regression",
                        },
                    },
                ],
            },
        }

        lines = ProjectionHardener.render_locality_card(projection).splitlines()
        card = "\n".join(lines)
        self.assertIn("PECS LOCALITY PROJECTION", lines[0])
        self.assertIn("Query: The HighlightNavigationRail appears", lines[1])
        self.assertIn("Candidates are advisory", card)
        for candidate, path, candidate_id in zip(
            projection["source_candidates"], paths, ids
        ):
            self.assertEqual(candidate["source_pointer"]["file"], path)
            self.assertIn(path, card)
            self.assertIn("lines 21-192", card)
            self.assertIn(f"detail source_candidates/{candidate_id}", card)
        self.assertIn("physical supported", card)
        self.assertIn("topology unknown", card)
        self.assertIn("runtime unknown", card)
        self.assertIn("history unknown", card)
        self.assertIn("Related conversation evidence: 2 episode(s)", card)
        self.assertIn("not candidate-bound", card)
        self.assertIn("causality not established", card)
        self.assertIn("Overall structural relevance diagnostic: 0.0", card)
        self.assertIn("Locality acceptance: not established", card)
        self.assertNotIn("Rank=.116/.116/.103", card)
        self.assertNotIn("conv-57669f3af04d52e0", card)
        self.assertNotIn("conv-056713d0e8ad3115", card)


class NoHistoryCandidateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _Card([])
        self.addCleanup(self.fixture.cleanup)

    def test_absence_is_explicit_not_negative(self):
        projection = self.fixture.project("notes panel refresh")
        card = projection["human_readable_projection"]
        # The card must state absence per candidate rather than omit it.
        self.assertIn("history unavailable", card)
        self.assertIn("runtime unknown", card)
        # The long-form evidence narrative carries the explanatory wording.
        detail = ProjectionHardener.render_detailed_projection(projection)
        self.assertIn("Evidence summary:", detail)
        self.assertIn("unknown means no qualifying evidence", detail)
        self.assertIn("absence is not confirmation", detail)


class MultipleCandidateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _Card([
            ("user", "The notes panel refresh is fragile.", {"object_ids": [REFRESH]}),
            ("user", "The OCR table extraction is also broken.",
             {"object_ids": [OCR_NODE]}),
        ])
        self.addCleanup(self.fixture.cleanup)

    def test_each_candidate_gets_its_own_evidence_inventory(self):
        projection = self.fixture.project("notes panel refresh OCR table extraction")
        targets = projection["runtime_targets"]
        self.assertGreaterEqual(len(targets), 2)
        card = projection["human_readable_projection"]
        # The card states all four source statuses once per candidate.
        candidate_lines = [
            line for line in card.splitlines()
            if any(target.get("file") in line for target in targets)
        ]
        self.assertEqual(len(candidate_lines), len(targets))
        for line in candidate_lines:
            self.assertIn("Evidence:", line)
            self.assertIn("history ", line)
        detail = ProjectionHardener.render_detailed_projection(projection)
        self.assertGreaterEqual(detail.count("Evidence coverage by source"), 1)
        self.assertGreaterEqual(detail.count("Evidence summary:"), 1)
        # Detailed candidate identities follow the projection's evidence rank.
        ordered_files = [
            str(target.get("file") or target.get("probable_file") or "")
            for target in projection["runtime_targets"]
            if isinstance(target, dict)
        ]
        rendered_positions = [detail.index(f"File: {file_path}") for file_path in ordered_files]
        self.assertEqual(rendered_positions, sorted(rendered_positions))


if __name__ == "__main__":
    unittest.main()
