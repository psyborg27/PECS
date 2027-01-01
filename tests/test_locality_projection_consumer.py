"""Consumer-facing locality projection contract tests.

Pins the agreed rendering design: compact structured sections, per-candidate
identity + why, only material relationships, attributed history with resolvable
pointers, verified-only runtime observations, explicit uncertainty, and exact
inspection pointers.  Asserts machine schemas are untouched.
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
SEND = "PECS_ID:app.notes_panel.NotesPanel.send_to_note"
OCR_NODE = "PECS_ID:app.ocr_engine.OcrEngine.extract_table"

SECTIONS = (
    "PRIMARY CANDIDATES", "UNCERTAINTY", "RELATED IMPLEMENTATION",
    "HISTORICAL EVIDENCE", "RUNTIME EVIDENCE", "INSPECTION POINTERS",
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class _Fixture:
    def __init__(self, turns=(), extra_files=False):
        self._tmp = tempfile.TemporaryDirectory(prefix="pecs-locproj-")
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        spec = {"app/notes_panel.py": (NOTES, [("NotesPanel", "refresh_notes"),
                                               ("NotesPanel", "send_to_note")])}
        if extra_files:
            spec["app/ocr_engine.py"] = (OCR, [("OcrEngine", "extract_table")])
        pecs = self.ws / ".pecs"
        (pecs / "continuity").mkdir(parents=True)
        loc = {}
        for rel, (src, members) in spec.items():
            path = self.ws / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(src, encoding="utf-8")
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
                                   "workspace_id": "locproj"}}))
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
            "source": "codex_thread_reader", "thread_id": "thread-1",
            "title": "Notes work", "complete": True,
            "turn_count": len(events), "events": events}]}
        path = root / "bundle.json"
        path.write_text(json.dumps(bundle))
        import_conversation_bundle(self.ws, path)
        export_workspace_continuity(self.ws)

    def project(self, query="notes panel refresh"):
        return PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.ws), query=query, model_size="small",
            profile_class="small", query_source="test", request_id="locproj",
        )

    def cleanup(self):
        self._tmp.cleanup()


def _prose(projection):
    return projection["human_readable_projection"]


class StructureTests(unittest.TestCase):
    """The default prose is a structured locality report, not a flat dump."""

    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture()
        cls.proj = cls.fx.project()
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_card_line_shape_per_candidate(self):
        """Every candidate gets a readable locality line and source states."""
        text = self.text
        count = len(self.proj["runtime_targets"])
        candidate_lines = [line for line in text.splitlines() if "Evidence:" in line]
        self.assertEqual(len(candidate_lines), count)
        for phrase in ("physical ", "topology ", "runtime ", "history "):
            self.assertEqual(sum(phrase in line for line in candidate_lines), count, phrase)
        self.assertTrue(all("score " in line for line in candidate_lines))
        for index in range(1, count + 1):
            self.assertIn(f"detail handle candidate {index}", text)

    def test_card_omits_internal_stage_dumps(self):
        for banned in ("forensic", "query_pipeline", "authority_inputs",
                       "evidence_fusion", "canonical_response_snapshot",
                       "diagnostics", "Evidence group:"):
            self.assertNotIn(banned, self.text)

    def test_ordinary_card_is_compact(self):
        """The ordinary single-candidate card is a few short lines."""
        single = ProjectionHardener.generate_operational_guidance(
            self._single_candidate()
        )
        self.assertLessEqual(
            len(single.encode("utf-8")), 1_200,
            f"single-candidate card is {len(single.encode('utf-8'))} bytes: {single!r}",
        )
        self.assertLessEqual(single.count("\n") + 1, 6)
        # A two-candidate card stays below the 700-token estimate and does not
        # duplicate the shared evidence or uncertainty sections.
        self.assertLessEqual(len(self.text.encode("utf-8")), 2_800)
        self.assertFalse(self.proj.get("human_readable_projection_truncated"))

    def test_detailed_renderer_keeps_full_evidence(self):
        """Drill-down retains everything the card compressed away."""
        detail = ProjectionHardener.render_detailed_projection(self.proj)
        self.assertIn("Evidence summary:", detail)
        self.assertIn("Evidence coverage by source", detail)
        self.assertIn("INSPECTION POINTERS", detail)

    def _single_candidate(self):
        projection = json.loads(json.dumps(self.proj))
        projection.pop("human_readable_projection", None)
        projection.pop("human_readable_projection_truncated", None)
        projection.pop("human_readable_projection_omitted_characters", None)
        projection["runtime_targets"] = projection["runtime_targets"][:1]
        return projection

    def test_no_internal_stage_dumps_in_prose(self):
        for banned in ("forensic", "query_pipeline", "authority_inputs",
                       "evidence_fusion", "canonical_response_snapshot",
                       "diagnostics"):
            self.assertNotIn(banned, self.text)

    def test_machine_schema_is_unchanged(self):
        self.assertEqual(self.proj["schema"],
                         "pecs_lite.runtime_projection.locality_authority.v3")
        self.assertIn("pecs_context_validation", self.proj)
        self.assertIn("canonical_response_snapshot", self.proj)
        self.assertIn("pecs_lite_telemetry", self.proj)


class CandidateIdentityTests(unittest.TestCase):
    """Each candidate line carries function, path, current range and score."""

    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture()
        cls.proj = cls.fx.project()
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_each_candidate_line_names_function_path_range_and_score(self):
        for target in self.proj["runtime_targets"]:
            label = (target.get("probable_method") or target.get("resolved_symbol")
                     or target.get("probable_class") or target.get("file"))
            self.assertIn(label, self.text)
            self.assertIn(target["file"], self.text)
            rng = target.get("line_range") or {}
            if rng.get("start") is not None:
                self.assertIn(f":{rng['start']}-{rng['end']}", self.text)
            score = target.get("evidence_score", {}).get("value")
            if isinstance(score, int):
                self.assertIn(f"score {score} (comparative)", self.text)
            else:
                self.assertIn("candidate evidence score unavailable", self.text)

    def test_every_candidate_appears_exactly_once_in_order(self):
        n = len(self.proj["runtime_targets"])
        for index in range(1, n + 1):
            self.assertIn(f"\n{index}. ", "\n" + self.text)
        for target in self.proj["runtime_targets"]:
            self.assertIn(target["node_id"], json.dumps(self.proj))

    def test_identities_and_pointers_resolve_via_drilldown(self):
        detail = ProjectionHardener.render_detailed_projection(self.proj)
        for target in self.proj["runtime_targets"]:
            self.assertIn(target["node_id"], detail)
            self.assertIn(f"File: {target['file']}", detail)


class EvidenceCategoryTests(unittest.TestCase):
    """All four evidence-source states appear, including absent/unknown."""

    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture()
        cls.proj = cls.fx.project()
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_four_statuses_present_per_candidate(self):
        n = len(self.proj["runtime_targets"])
        candidate_lines = [
            line for line in self.text.splitlines() if "Evidence:" in line
        ]
        self.assertEqual(len(candidate_lines), n)
        for lane in ("physical ", "topology ", "runtime ", "history "):
            self.assertEqual(sum(lane in line for line in candidate_lines), n, lane)

    def test_available_unknown_and_unavailable_states_remain_distinct(self):
        self.assertIn("available", self.text)
        self.assertIn("unknown", self.text)
        self.assertIn("unavailable", self.text)
        self.assertIn("not established", self.text)

    def test_currentness_is_stated(self):
        self.assertTrue("current" in self.text or "not-current" in self.text)

    def test_explanatory_absence_wording_stays_in_drilldown(self):
        detail = ProjectionHardener.render_detailed_projection(self.proj)
        self.assertIn("unknown means no qualifying evidence", detail)
        self.assertIn("absence is not confirmation", detail)


class RejectionCorrectionTests(unittest.TestCase):
    """Regression -> rejection -> acceptance stays attributed and unresolved."""

    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture([
            ("user", "The notes send is broken, it regressed.", {"object_ids": [SEND]}),
            ("assistant", "Reverting that change.", {}),
            ("user", "Reject that approach. Do not touch the grid detector.",
             {"object_ids": [SEND]}),
            ("user", "The notes send works now, confirmed working.",
             {"object_ids": [SEND]}),
        ])
        cls.proj = cls.fx.project("notes send broken regression")
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_history_qualifier_is_brief_and_conservative(self):
        self.assertIn("History:", self.text)
        self.assertIn("unverified", self.text)
        # Never an assertion of causal fact or functional success.
        lowered = self.text.lower()
        for banned in ("caused the regression", "this fix worked",
                       "confirmed correct", "verified success"):
            self.assertNotIn(banned, lowered)

    def test_contradiction_visible_without_precedence(self):
        self.assertIn("conflicting user reactions", self.text)
        self.assertIn("no precedence", self.text)

    def test_full_attribution_lives_in_drilldown(self):
        detail = ProjectionHardener.render_detailed_projection(self.proj)
        self.assertIn("Source-reported candidate history", detail)
        self.assertIn("not independent validation", detail)
        self.assertIn(".pecs/continuity/conversation_history_index.json", detail)
        records = [
            r for t in self.proj["runtime_targets"]
            for r in (t.get("candidate_bound_evidence") or {})
            .get("historical_evidence", {}).get("records", [])
        ]
        self.assertTrue(records)
        for record in records:
            msg = (record.get("source_pointer") or {}).get("message_id")
            if msg:
                self.assertIn(f"message_id={msg}", detail)


class MultipleCandidateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture(extra_files=True)
        cls.proj = cls.fx.project("notes refresh OCR table extract")
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_every_candidate_present_with_its_path(self):
        files = {t["file"] for t in self.proj["runtime_targets"]}
        self.assertGreaterEqual(len(files), 2)
        for file_path in files:
            self.assertIn(file_path, self.text)
        candidate_lines = [
            line for line in self.text.splitlines() if "Evidence:" in line
        ]
        self.assertEqual(len(candidate_lines), len(self.proj["runtime_targets"]))
        self.assertTrue(all("score " in line for line in candidate_lines))

    def test_scale_stays_linear_not_quadratic(self):
        n = len(self.proj["runtime_targets"])
        self.assertEqual(self.text.count("Evidence:"), n)
        self.assertLessEqual(n, 3)
        self.assertLessEqual(len(self.text.encode("utf-8")), 2_800)


class LowRelevanceSourceCandidateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture(
            turns=[
                ("user", "The OCR table extraction is broken, it regressed.",
                 {"object_ids": [OCR_NODE]}),
                ("assistant", "I will revert that change.", {}),
                ("user", "Reject that approach. Do not touch the OCR parser.",
                 {"object_ids": [OCR_NODE]}),
                ("user", "The OCR table extraction works now, confirmed working.",
                 {"object_ids": [OCR_NODE]}),
            ],
            extra_files=True,
        )
        cls.proj = cls.fx.project("OCR extract table")
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_current_source_candidate_remains_advisory_visible(self):
        target = next(
            item for item in self.proj["runtime_targets"]
            if item.get("node_id") == OCR_NODE
        )
        self.assertEqual(self.proj["locality_assessment"]["state"], "candidate")
        self.assertEqual(self.proj["locality_assessment"]["acceptance_state"], "not_established")
        self.assertEqual(target["integrity"], "pass")
        self.assertIn("advisory candidate", self.text)
        self.assertIn("OcrEngine.extract_table", self.text)
        self.assertIn("app/ocr_engine.py:1-3", self.text)
        self.assertIn("score ", self.text)
        self.assertNotIn("confidence=0.268817", self.text)
        self.assertIn("Artifacts:", self.text)
        self.assertIn("history available", self.text)
        self.assertIn("user reported regression", self.text)
        self.assertIn("unverified", self.text)
        self.assertIn("detail handle candidate 1", self.text)
        self.assertNotIn("LOW-CONFIDENCE", self.text)
        self.assertEqual(self.proj["suppressed_candidate_count"], 0)
        source = (
            target["candidate_bound_evidence"]["source_provenance"]
            ["source_objects"][OCR_NODE]
        )
        self.assertEqual(source["current_source_sha256"], target["source_sha256"])
        self.assertEqual(source["indexed_source_sha256"], target["source_sha256"])

    def test_ordinary_card_keeps_history_uncertainty_without_serialized_metadata(self):
        lines = self.text.splitlines()

        self.assertLessEqual(len(lines), 6)
        # The ordinary card keeps the user report, uncertainty, and citation
        # readable while remaining within the approximate consumer token budget.
        self.assertLessEqual(len(self.text.encode("utf-8")), 1_500)
        self.assertIn("user reported regression", self.text)
        self.assertIn("unverified", self.text)
        self.assertNotIn("history=history=", self.text)
        self.assertNotIn("causality=", self.text)
        self.assertIn("acceptance: not established", self.text.lower())
        for verbose_field in (
            "H=",
            "journal_missing",
            "timing=correlation_only",
            "cause/acceptance_not_inferred",
            "citations: episodes",
        ):
            self.assertNotIn(verbose_field, self.text)


class AmbiguousFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture([
            ("user", "The notes refresh is partially working, roughly better.",
             {"object_ids": [REFRESH]}),
            ("user", "Hard to say whether it is better or worse.",
             {"object_ids": [REFRESH]}),
        ])
        cls.proj = cls.fx.project("notes refresh better worse")
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_ambiguity_does_not_become_acceptance(self):
        lowered = self.text.lower()
        self.assertNotIn("verified success", lowered)
        self.assertNotIn("confirmed correct", lowered)

    def test_still_carries_status_and_citation(self):
        self.assertIn("outcome unclassified", self.text)
        self.assertIn("thread thread-1", self.text)
        self.assertIn("message m0", self.text)
        self.assertIn("score ", self.text)


class MissingRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture()
        cls.proj = cls.fx.project()
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_missing_runtime_reads_unknown_not_negative(self):
        self.assertIn("runtime unknown", self.text)
        self.assertNotIn("runtime disproved", self.text.lower())
        self.assertNotIn("runtime absent means", self.text.lower())

    def test_no_typed_producer_means_unknown(self):
        states = {
            (t.get("candidate_bound_evidence") or {})
            .get("runtime_evidence", {}).get("state")
            for t in self.proj["runtime_targets"]
        }
        self.assertTrue(states <= {"unknown", "unavailable"}, states)


class PointerResolvabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = _Fixture([
            ("user", "The notes refresh is broken.", {"object_ids": [REFRESH]}),
            ("user", "The notes refresh works now.", {"object_ids": [REFRESH]}),
        ])
        cls.proj = cls.fx.project()
        cls.text = _prose(cls.proj)

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def test_card_cites_score_provenance(self):
        self.assertIn("Artifacts:", self.text)
        self.assertIn("score ", self.text)
        provenance = self.proj.get("projection_provenance") or {}
        for name in provenance:
            self.assertIn(str(name).removesuffix(".json"), self.text)

    def test_card_names_the_drilldown_handle(self):
        self.assertIn("detail handle candidate 1", self.text)
        self.assertIn("candidate_bound_evidence", self.proj["runtime_targets"][0])

    def test_cited_identities_exist_in_structured_projection(self):
        known = {t["node_id"] for t in self.proj["runtime_targets"]}
        detail = ProjectionHardener.render_detailed_projection(self.proj)
        for node_id in known:
            self.assertIn(node_id, detail)


class BoundingFairnessTests(unittest.TestCase):
    """Bounding must not starve later candidates.

    Regression: a naive in-order tier-1 pass let candidate 1's lines consume the
    whole budget, leaving a later candidate with no evidence.
    """

    def test_eight_candidates_keep_top_five_and_announce_drilldown(self):
        targets = []
        for index in range(8):
            targets.append({
                "file": f"app/module_{index}.py",
                "node_id": f"PECS_ID:app.module_{index}.Cls.run_{index}",
                "node_type": "method",
                "probable_class": "Cls",
                "probable_method": f"run_{index}",
                "resolved_symbol": f"Cls.run_{index}",
                "line_range": {"start": 10 + index, "end": 20 + index},
                "relevance_score": 0.9 - index * 0.05,
                "evidence_type": "structural_correlation",
                "integrity": "pass",
                "candidate_bound_evidence": {
                    "candidate_node_id": f"PECS_ID:app.module_{index}.Cls.run_{index}",
                    "matched_query_terms": [f"term{index}"],
                    "clusters": [{
                        "cluster_id": f"ec-{index}",
                        "contributions": [{
                            "evidence_source": "function_method_name",
                            "matched_query_terms": [f"term{index}"],
                        }],
                        "incident_edges": [],
                    }],
                    "historical_evidence": {
                        "state": "unknown", "reason": "none",
                        "records": [], "episodes": [],
                        "total_record_count": 0, "truncated": False,
                    },
                    "contradictions": {"state": "none_observed", "observed": []},
                    "runtime_evidence": {"state": "unknown", "records": []},
                    "runtime_activation_context": {"state": "unavailable",
                                                   "records": []},
                },
            })
        projection = {
            "status": "success",
            "runtime_targets": targets,
            "secondary_neighbors": [],
            "pecs_lite_status": {
                "confidence_semantics": "structural_query_relevance_not_probability",
            },
        }
        full = ProjectionHardener.generate_operational_guidance(projection)
        bounded = PECSLiteRuntimeAdapter._bound_human_projection(full)["text"]
        # The consumer card is bounded to five candidate rows. Remaining
        # candidates are explicitly available through the paging handle.
        for index in range(5):
            self.assertIn(f"app/module_{index}.py", bounded)
        self.assertNotIn("app/module_5.py", bounded)
        self.assertEqual(bounded.count("Evidence:"), 5)
        self.assertIn("3 additional candidate(s) available through paging", bounded)


class SharedSectionSurvivalTests(unittest.TestCase):
    """The card's trailing citation/drilldown line must survive bounding."""

    @staticmethod
    def _dense(count: int = 40) -> dict:
        targets = []
        for index in range(count):
            targets.append({
                "file": f"app/module_{index}.py",
                "node_id": f"PECS_ID:app.module_{index}.Cls.run_{index}",
                "probable_class": "Cls",
                "probable_method": f"run_{index}",
                "line_range": {"start": index, "end": index + 5},
                "relevance_score": 0.9 - index * 0.01,
                "integrity": "pass",
                "candidate_bound_evidence": {
                    "candidate_node_id": f"PECS_ID:app.module_{index}.Cls.run_{index}",
                    "matched_query_terms": [f"t{index}"],
                    "clusters": [],
                    "historical_evidence": {"state": "unknown", "records": [],
                                            "episodes": [], "total_record_count": 0},
                    "contradictions": {"state": "none_observed", "observed": []},
                    "runtime_evidence": {"state": "unknown", "records": []},
                    "evidence_coverage": {
                        "physical_identity": {"state": "unknown"},
                        "static_topology": {"state": "available"},
                        "runtime_observation": {"state": "unknown"},
                    },
                },
            })
        return {"status": "success", "runtime_targets": targets}

    def test_citation_line_survives_extreme_density(self):
        full = ProjectionHardener.generate_operational_guidance(self._dense())
        bounded = PECSLiteRuntimeAdapter._bound_human_projection(full)["text"]
        self.assertIn("detail handle candidate 1", bounded)
        self.assertLessEqual(len(bounded), 4_000)

    def test_omission_is_announced_at_most_once(self):
        full = ProjectionHardener.generate_operational_guidance(self._dense())
        bounded = PECSLiteRuntimeAdapter._bound_human_projection(full)["text"]
        # If bounding cuts candidate detail, the card announces paging once and
        # points to explicit detail selectors instead of embedding internals.
        self.assertLessEqual(bounded.count("Additional detail:"), 1)
        self.assertLessEqual(bounded.count("available through paging"), 1)
        self.assertIn("detail handle candidate 1", bounded)


if __name__ == "__main__":
    unittest.main()
