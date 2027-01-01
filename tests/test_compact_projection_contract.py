"""Pin the compact-projection size contract and the expansion diagnosis.

The ordinary locality projection is a short card.  Full evidence lives in the
structured projection, so the card's size must not track the size of the
evidence payload.  These tests assert both the size target and the fact that
detail remains reachable through the named drill-down.
"""
from __future__ import annotations

import json
import unittest

from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


def _target(index: int, *, history=None, contradictions=None):
    return {
        "file": f"pkg/mod_{index}.py",
        "node_id": f"PECS_ID:pkg.mod_{index}.Cls.run_{index}",
        "node_type": "method",
        "probable_class": "Cls",
        "probable_method": f"run_{index}",
        "resolved_symbol": f"Cls.run_{index}",
        # Source ranges are one-based; index zero still needs a navigable span.
        "line_range": {"start": max(1, 10 * index), "end": max(1, 10 * index) + 8},
        "relevance_score": round(0.9 - index * 0.05, 6),
        "evidence_score": {
            "value": index + 1,
            "matched_terms": [f"term{index}", "shared"],
            "supporting_sources": ["physical identity", "static topology"],
            "sources": {
                "physical_identity": {"state": "available"},
                "static_topology": {"state": "available"},
            },
        },
        "evidence_type": "structural_correlation",
        "integrity": "pass",
        "candidate_bound_evidence": {
            "candidate_node_id": f"PECS_ID:pkg.mod_{index}.Cls.run_{index}",
            "matched_query_terms": [f"term{index}", "shared"],
            "unmatched_query_terms": ["missing"],
            "clusters": [{
                "cluster_id": f"ec-{index}",
                "contributions": [
                    {"evidence_source": "function_method_name",
                     "matched_query_terms": [f"term{index}"]},
                    {"evidence_source": "folder_hierarchy",
                     "matched_query_terms": ["shared"]},
                ],
                "incident_edges": [
                    {"edge_type": "method_call",
                     "source_node_id": f"PECS_ID:pkg.mod_{index}.caller",
                     "target_node_id": f"PECS_ID:pkg.mod_{index}.Cls.run_{index}"},
                ],
            }],
            "source_provenance": {
                "graph_hash": "f" * 64,
                "artifacts": [
                    {"artifact": ".pecs/locality_index.json",
                     "state": "available", "artifact_sha256": "a" * 64},
                ],
                "source_objects": {
                    f"PECS_ID:pkg.mod_{index}.Cls.run_{index}": {
                        "source_file": f"pkg/mod_{index}.py",
                        "source_currentness": "matches_indexed_source",
                        "source_range": {"start": 10 * index, "end": 10 * index + 8},
                    },
                },
            },
            "historical_evidence": history or {
                "state": "unknown", "records": [], "episodes": [],
                "total_record_count": 0, "truncated": False,
            },
            "contradictions": contradictions or {"state": "none_observed",
                                                 "observed": []},
            "runtime_evidence": {"state": "unknown", "records": []},
            "runtime_activation_context": {"state": "unavailable", "records": []},
            "evidence_coverage": {
                "physical_identity": {"state": "available"},
                "static_topology": {"state": "available"},
                "runtime_observation": {"state": "unknown"},
                "runtime_activation": {"state": "unavailable"},
                "chat_history": {"state": "unknown"},
                "conversation_episodes": {"state": "unknown"},
            },
        },
    }


def _projection(count: int, **kwargs):
    return {
        "status": "success",
        "runtime_targets": [_target(i, **kwargs) for i in range(count)],
        "secondary_neighbors": [],
        "projection_provenance": {
            "locality_index.json": {"sha256": "a" * 64},
            "topology_compact.json": {"sha256": "b" * 64},
        },
        "pecs_lite_status": {
            "confidence_semantics": "structural_query_relevance_not_probability",
        },
    }


class OrdinarySizeTests(unittest.TestCase):
    def test_single_candidate_card_is_compact_and_source_complete(self):
        text = ProjectionHardener.generate_operational_guidance(_projection(1))
        self.assertLessEqual(len(text), 700, f"{len(text)} chars: {text!r}")
        self.assertLessEqual(text.count("\n") + 1, 5)

    def test_five_candidates_stay_under_the_bound_without_truncation(self):
        text = ProjectionHardener.generate_operational_guidance(_projection(5))
        bounded = PECSLiteRuntimeAdapter._bound_human_projection(text)
        self.assertFalse(bounded["truncated"], f"{len(text)} chars")
        self.assertLessEqual(len(bounded["text"]), 3000)

    def test_size_grows_linearly_not_with_payload_weight(self):
        one = len(ProjectionHardener.generate_operational_guidance(_projection(1)))
        five = len(ProjectionHardener.generate_operational_guidance(_projection(5)))
        self.assertLessEqual(five, one * 5 + 120)


class ExpansionIsNotSizeDrivenTests(unittest.TestCase):
    """The card must not grow with the evidence payload it summarizes."""

    def test_heavy_evidence_does_not_inflate_the_card(self):
        plain = ProjectionHardener.generate_operational_guidance(_projection(1))

        heavy = _projection(1)
        evidence = heavy["runtime_targets"][0]["candidate_bound_evidence"]
        evidence["clusters"][0]["contributions"] = [
            {"evidence_source": f"src_{i}", "matched_query_terms": [f"t{i}"]}
            for i in range(40)
        ]
        evidence["clusters"][0]["incident_edges"] = [
            {"edge_type": "method_call",
             "source_node_id": f"PECS_ID:a.b.c{i}",
             "target_node_id": f"PECS_ID:d.e.f{i}"}
            for i in range(40)
        ]
        heavy_text = ProjectionHardener.generate_operational_guidance(heavy)

        self.assertLessEqual(
            len(heavy_text), len(plain) + 120,
            "card grew with evidence payload weight",
        )
        # The payload really did grow (guards against a vacuous test).
        self.assertGreater(
            len(json.dumps(heavy["runtime_targets"][0])),
            len(json.dumps(_projection(1)["runtime_targets"][0])) * 2,
        )

    def test_drilldown_still_carries_the_payload(self):
        heavy = _projection(1)
        heavy["runtime_targets"][0]["candidate_bound_evidence"]["clusters"][0][
            "contributions"
        ] = [{"evidence_source": f"src_{i}"} for i in range(40)]
        detail = ProjectionHardener.render_detailed_projection(heavy)
        self.assertTrue(detail.strip())
        # Structured projection is untouched regardless of prose.
        self.assertEqual(len(heavy["runtime_targets"]), 1)
        self.assertEqual(
            len(heavy["runtime_targets"][0]["candidate_bound_evidence"]["clusters"][0][
                "contributions"
            ]),
            40,
        )


class CoverageTests(unittest.TestCase):
    def test_card_keeps_every_candidate_identity_path_and_range(self):
        projection = _projection(7)
        text = ProjectionHardener.generate_operational_guidance(projection)
        ranked = sorted(
            projection["runtime_targets"],
            key=lambda target: target["evidence_score"]["value"],
            reverse=True,
        )
        for target in ranked[:5]:
            self.assertIn(target["probable_method"], text)
            self.assertIn(target["file"], text)
            rng = target["line_range"]
            self.assertIn(f":{rng['start']}-{rng['end']}", text)
        for target in ranked[5:]:
            self.assertNotIn(target["probable_method"], text)
        self.assertEqual(text.count("physical available;"), 5)
        self.assertEqual(text.count("Evidence:"), 5)
        self.assertIn("2 additional candidate(s) available through paging", text)

    def test_all_four_statuses_even_when_absent_or_unknown(self):
        projection = _projection(2)
        projection["runtime_targets"][0]["candidate_bound_evidence"][
            "evidence_coverage"
        ]["physical_identity"]["state"] = "unknown"
        text = ProjectionHardener.generate_operational_guidance(projection)
        self.assertEqual(text.count("physical unknown"), 1)
        self.assertEqual(text.count("physical available"), 1)
        self.assertEqual(text.count("topology available"), 2)
        self.assertEqual(text.count("history unknown"), 2)
        self.assertEqual(text.count("runtime unknown"), 2)

    def test_history_qualifier_is_conservative(self):
        history = {
            "state": "available",
            "total_record_count": 1,
            "records": [{
                "role": "user",
                "source_reported_outcome": "regression",
                "source_pointer": {"message_id": "m1", "thread_id": "t1"},
            }],
            "episodes": [],
        }
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, history=history)
        )
        self.assertIn("user reported regression", text)
        self.assertIn("causality unproven", text)
        self.assertIn("citation: thread t1, message m1", text)
        for banned in ("caused", "because", "verified success", "confirmed correct"):
            self.assertNotIn(banned, text.lower())

    def test_contradiction_is_shown_without_precedence(self):
        contradictions = {
            "state": "available",
            "observed": [{"kind": "conflicting_user_reactions",
                          "precedence": "none_inferred",
                          "source_class": "source_reported"}],
        }
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, contradictions=contradictions)
        )
        self.assertIn("Contradiction: conflicting user reactions", text)
        self.assertIn("no precedence established", text)

    def test_score_is_cited_and_drilldown_named(self):
        text = ProjectionHardener.generate_operational_guidance(_projection(1))
        self.assertIn("score 1 (comparative)", text)
        self.assertNotIn("0.9", text)
        self.assertIn("locality_index.json", text)
        self.assertIn("topology_compact.json", text)
        self.assertIn("detail handle candidate 1", text)

    def test_currentness_is_reported(self):
        text = ProjectionHardener.generate_operational_guidance(_projection(1))
        self.assertIn("current", text)

    def test_currentness_is_unknown_when_the_source_record_is_absent(self):
        # Absent provenance must not be rendered as a "not-current" claim:
        # that would turn missing evidence into a negative source assertion.
        projection = _projection(1)
        evidence = projection["runtime_targets"][0]["candidate_bound_evidence"]
        evidence.pop("source_provenance")
        text = ProjectionHardener.generate_operational_guidance(projection)
        self.assertIn("currentness: unknown", text)
        self.assertNotIn("not-current", text)

    def test_currentness_is_not_current_when_the_record_differs(self):
        projection = _projection(1)
        provenance = projection["runtime_targets"][0]["candidate_bound_evidence"][
            "source_provenance"]
        record = provenance["source_objects"]["PECS_ID:pkg.mod_0.Cls.run_0"]
        record["source_currentness"] = "differs_from_indexed_source"
        text = ProjectionHardener.generate_operational_guidance(projection)
        self.assertIn("source does not match indexed content", text)
        self.assertNotIn("currentness: unknown", text)

    def test_empty_projection_states_absence_not_a_scored_result(self):
        """Zero candidates must say so; a bare citation line is misleading."""
        text = ProjectionHardener.generate_operational_guidance(
            {"runtime_targets": [], "status": "success",
             "projection_provenance": {"locality_index.json": {}}}
        )
        self.assertIn("no candidate locality resolved", text)
        # No fabricated candidate block and no scored-result framing.
        self.assertNotIn("id=", text)
        self.assertNotIn("score=cited relevance", text)
        # The score basis is still disclosed.
        self.assertIn("locality_index", text)

    def test_empty_projection_is_small(self):
        text = ProjectionHardener.generate_operational_guidance(
            {"runtime_targets": [], "status": "failed"}
        )
        self.assertLessEqual(len(text), 140)
        self.assertLessEqual(text.count("\n"), 1)


class ExporterIdentityDecisionTests(unittest.TestCase):
    """Owner decision: history links require exporter-provided object IDs.

    No identity link may be inferred from text, similarity, or proximity.  A
    reaction is preserved only when an exact exported ID binds it, and a
    user-reported reaction is never rendered as independently verified.
    """

    def _record(self, outcome, *, verified="not_established", msg="m1"):
        return {
            "role": "user",
            "source_reported_outcome": outcome,
            "code_revision_state": "current",
            "independent_verification": verified,
            "source_pointer": {"message_id": msg, "thread_id": "t1"},
        }

    def _bound(self, records):
        return {
            "state": "available" if records else "unknown",
            "total_record_count": len(records),
            "records": records,
            "episodes": [],
            "truncated": False,
        }

    def test_exporter_ids_present_binds_history(self):
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, history=self._bound([self._record("regression")]))
        )
        self.assertIn("history available", text)

    def test_absent_exporter_ids_leave_history_unknown(self):
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, history=self._bound([]))
        )
        self.assertIn("history unknown", text)
        self.assertNotIn("History:", text)

    def test_reported_acceptance_is_labeled_reported_not_verified(self):
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, history=self._bound([self._record("accepted")]))
        )
        self.assertIn("user reported accepted", text)
        self.assertIn("causality unproven", text)
        self.assertIn("citation: thread t1, message m1", text)
        # "unproven" is the required disclaimer, so assert on the affirmative
        # claims that must be absent rather than on the substring "proven".
        for banned in ("verified success", "confirmed correct",
                       "causality established", "independently verified success",
                       "functionality confirmed"):
            self.assertNotIn(banned, text.lower())

    def test_reported_regression_stays_a_reported_claim(self):
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, history=self._bound([self._record("regression")]))
        )
        self.assertIn("user reported regression", text)
        self.assertIn("causality unproven", text)
        # No causal phrasing is introduced by rendering.
        self.assertNotIn("caused", text.lower())
        self.assertNotIn("because", text.lower())

    def test_no_reaction_line_without_a_bound_record(self):
        text = ProjectionHardener.generate_operational_guidance(_projection(1))
        self.assertNotIn("History:", text)

    def test_card_with_history_stays_small(self):
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, history=self._bound([self._record("accepted")]))
        )
        self.assertLessEqual(len(text), 850)
        self.assertLessEqual(text.count("\n") + 1, 6)


class SupersessionConsumptionTests(unittest.TestCase):
    """Surface ``superseded_by`` only when a record already carries it.

    The canonical currentness rule says current workspace state prevails over a
    stale historical locality.  This is a consumer-side projection of an exact
    field provided by the evidence; it creates no producer, contract, backfill,
    or inference.  A record without the field contributes nothing.
    """

    NODE = "PECS_ID:pkg.mod_0.Cls.run_0"
    POINTER = {
        "artifact": ".pecs/continuity/conversation_history_index.json",
        "event_id": "e1", "thread_id": "t1", "turn_id": "u1",
        "message_id": "m1", "text_sha256": "deadbeef",
    }

    def _record(self, **overrides):
        record = {
            "role": "user",
            "source_reported_outcome": "accepted",
            "code_revision_state": "current",
            "source_code_sha256": "aaa",
            "current_source_sha256": "bbb",
            "timestamp": 1.0,
            "independent_verification": "not_established",
            "source_pointer": dict(self.POINTER),
        }
        record.update(overrides)
        return record

    def _contradictions(self, records):
        return PECSLiteRuntimeAdapter._candidate_contradictions(
            {
                "state": "available" if records else "unknown",
                "total_record_count": len(records),
                "records": records,
                "truncated": False,
                "episodes": [],
            },
            {"state": "unknown"},
        )

    def _projection(self, records):
        # Derive contradictions through the real adapter path so this test
        # exercises the actual supersession consumer, not a hand-built object.
        derived = self._contradictions(records)
        return _projection(
            1,
            history={
                "state": "available" if records else "unknown",
                "total_record_count": len(records),
                "records": records,
                "episodes": [],
                "truncated": False,
            },
            contradictions=derived,
        )

    def test_explicit_supersession_is_surfaced_once(self):
        result = self._contradictions([self._record(
            superseded_by="PECS_ID:pkg.mod_9.Cls.run_9")])
        kinds = [item["kind"] for item in result["observed"]]
        self.assertEqual(kinds, ["superseded_locality"])

    def test_supersession_carries_full_source_pointer_and_currentness(self):
        result = self._contradictions([self._record(
            superseded_by="PECS_ID:pkg.mod_9.Cls.run_9")])
        item = next(i for i in result["observed"]
                    if i["kind"] == "superseded_locality")
        self.assertEqual(item["values"], ["PECS_ID:pkg.mod_9.Cls.run_9"])
        self.assertEqual(item["precedence"],
                         "current_source_prevails_for_currentness")
        self.assertEqual(item["source_class"], "source_reported")
        source = item["sources"][0]
        # Exact pointer fields are preserved, not summarised away.
        for key, value in self.POINTER.items():
            self.assertEqual(source["source_pointer"][key], value, key)
        self.assertEqual(source["code_revision_state"], "current")
        self.assertEqual(source["source_code_sha256"], "aaa")
        self.assertEqual(source["current_source_sha256"], "bbb")
        self.assertEqual(source["timestamp"], 1.0)

    def test_list_form_supersession_keeps_every_value(self):
        result = self._contradictions([self._record(
            superseded_by=["PECS_ID:a.A.one", "PECS_ID:b.B.two"])])
        item = next(i for i in result["observed"]
                    if i["kind"] == "superseded_locality")
        self.assertEqual(item["values"],
                         ["PECS_ID:a.A.one", "PECS_ID:b.B.two"])

    def test_absent_supersession_emits_nothing(self):
        result = self._contradictions([self._record()])
        self.assertEqual([i["kind"] for i in result["observed"]], [])
        self.assertEqual(result["state"], "none_observed")

    def test_empty_supersession_values_emit_nothing(self):
        for value in ("", "   ", [], None):
            with self.subTest(value=value):
                result = self._contradictions([self._record(superseded_by=value)])
                self.assertEqual([i["kind"] for i in result["observed"]], [])

    def test_card_renders_source_provided_precedence_verbatim(self):
        text = ProjectionHardener.generate_operational_guidance(
            self._projection([self._record(
                superseded_by="PECS_ID:pkg.mod_9.Cls.run_9")])
        )
        self.assertIn("Contradiction: superseded locality", text)
        self.assertIn("current source prevails for currentness", text)
        # The pointer is reachable through the existing drill-down handle.
        self.assertIn("detail handle candidate 1", text)
        # Compact: no pointer text is inlined into the card.
        self.assertNotIn("conversation_history_index.json", text)
        self.assertLessEqual(text.count("\n") + 1, 7)

    def test_none_inferred_precedence_keeps_established_wording(self):
        """Ordinary output stays byte-stable for no-precedence records."""
        contradictions = {"state": "available", "observed": [{
            "kind": "conflicting_user_reactions",
            "values": ["accepted", "regression"],
            "precedence": "none_inferred",
            "source_class": "source_reported",
        }]}
        text = ProjectionHardener.generate_operational_guidance(
            _projection(1, contradictions=contradictions)
        )
        self.assertIn("Contradiction: conflicting user reactions; no precedence established.", text)
        self.assertNotIn("precedence=none_inferred", text)

    def test_card_stays_within_bound_with_supersession(self):
        text = ProjectionHardener.generate_operational_guidance(
            self._projection([self._record(
                superseded_by="PECS_ID:pkg.mod_9.Cls.run_9")])
        )
        self.assertLessEqual(len(text), 900)


if __name__ == "__main__":
    unittest.main()
