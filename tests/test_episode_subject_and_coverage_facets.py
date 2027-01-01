"""Regression tests for episode subject continuity, progress cues, and the
candidate contradiction / coverage facets.

All tests use in-memory indexes and plain dicts.  Nothing here starts a daemon,
writes into ``.pecs``, or touches another workspace.
"""
from __future__ import annotations

import unittest

from integrations.conversation_episodes import (
    _reaction_signals,
    _subject_transition,
    SemanticSimilarityEngine,
    build_conversation_episodes,
)
from integrations.conversation_history import build_index
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


def _index(messages, complete=True, title="Auto-TOC table regression investigation"):
    entries = []
    for i, item in enumerate(messages):
        entries.append({
            "event_type": "conversation_turn",
            "event_id": f"event-{i}",
            "source": "codex_thread_reader",
            "thread_id": "thread-1",
            "title": title,
            "turn_id": f"turn-{i}",
            "message_id": f"message-{i}",
            "reply_to_message_id": item.get("reply_to_message_id", ""),
            "role": item["role"],
            "message": item["text"],
            "ts": float(i),
            "source_complete": complete,
            "source_turn_count": len(messages),
            "correlation": item.get("correlation", {}),
        })
    return build_index(entries)


class _EvidenceReader:
    def __init__(self, runtime_state="unknown", activation_state="unavailable"):
        self._runtime_state = runtime_state
        self._activation_state = activation_state

    def runtime_evidence_for_target(self, target, source_hash):
        return {
            "state": self._runtime_state,
            "candidate_node_id": target.get("node_id"),
            "record_count": 0,
            "records": [],
        }

    def runtime_activation_context_for_target(self, target):
        return {
            "state": self._activation_state,
            "candidate_node_id": target.get("node_id"),
            "record_count": 0,
            "records": [],
        }


def _target(node_id="PECS_ID:pkg.mod.Cls.m", **evidence):
    envelope = {
        "candidate_node_id": node_id,
        "clusters": [{
            "cluster_id": "c1",
            "contributions": [{"evidence_source": "function_method_name"}],
            "incident_edges": [],
        }],
        "matched_query_terms": ["needle"],
        "unmatched_query_terms": ["other"],
        "optional_evidence": {"runtime": "unknown", "history": "unknown"},
        "source_provenance": {"artifacts": []},
    }
    envelope.update(evidence)
    return {
        "file": "pkg/mod.py",
        "node_id": node_id,
        "relevance_score": 0.75,
        "candidate_bound_evidence": envelope,
    }


class SubjectTransitionTests(unittest.TestCase):
    def test_first_user_turn_has_no_fabricated_prior_subject(self):
        label, similarity = _subject_transition(
            SemanticSimilarityEngine(), "OCR page extraction is broken.", None,
        )
        self.assertEqual(label, "thread_start_no_prior_subject")
        self.assertIsNone(similarity)

    def test_genuine_subject_shift_is_detected(self):
        label, similarity = _subject_transition(
            SemanticSimilarityEngine(),
            "The OCR page text extraction is broken, it worked earlier.",
            "Separately, the annotation manager sidebar colors are wrong now.",
        )
        self.assertEqual(label, "subject_shift_within_thread")
        self.assertLess(similarity, 0.34)

    def test_continuation_of_same_subject_is_not_a_shift(self):
        label, _ = _subject_transition(
            SemanticSimilarityEngine(),
            "OCR page text extraction is broken.",
            "OCR page text extraction is still broken after your change.",
        )
        self.assertEqual(label, "same_subject_continuation")

    def test_status_words_alone_do_not_imply_same_subject(self):
        # Both turns say "broken"; the subjects are unrelated.  A status word
        # must not manufacture subject continuity.
        label, _ = _subject_transition(
            SemanticSimilarityEngine(),
            "PDF workspace architecture plan is broken.",
            "Annotation manager sidebar colors are broken.",
        )
        self.assertEqual(label, "subject_shift_within_thread")

    def test_episode_records_transition_and_similarity(self):
        index = _index([
            {"role": "user", "text": "OCR page text extraction is broken."},
            {"role": "assistant", "text": "Restoring OCR page extraction."},
            {"role": "user",
             "text": "The annotation manager sidebar colors are wrong; this broke."},
        ])
        result = build_conversation_episodes(index, query="OCR annotation")
        transitions = [e["pairing"]["subject_transition"] for e in result["episodes"]]
        self.assertIn("subject_shift_within_thread", transitions)
        shifted = next(e for e in result["episodes"]
                       if e["pairing"]["subject_transition"] == "subject_shift_within_thread")
        self.assertIsNotNone(shifted["pairing"]["subject_similarity_to_prior_user_turn"])
        # A retrieval signal must never become locality attribution.
        self.assertEqual(
            shifted["causality_assessment"]["implementation_causality"],
            "not_established",
        )
        self.assertEqual(shifted["candidate_binding"]["state"], "unbound")


class ProgressCueTests(unittest.TestCase):
    def test_partial_progress_is_preserved_but_not_acceptance(self):
        signals = _reaction_signals({"role": "user", "text": "It is partially working now."})
        types = [s["type"] for s in signals]
        self.assertNotIn("acceptance_report", types)
        self.assertTrue(all(s["source_reported"] for s in signals))

    def test_progress_cue_alone_creates_only_an_association_episode(self):
        index = _index([
            {"role": "assistant", "text": "I adjusted the OCR table detection thresholds."},
            {"role": "user", "text": "OCR table detection is partially working now, getting closer."},
        ])
        result = build_conversation_episodes(index, query="OCR table detection")
        self.assertEqual(len(result["episodes"]), 1)
        episode = result["episodes"][0]
        self.assertEqual(episode["causality_assessment"]["state"], "association_only")
        self.assertEqual(episode["causality_assessment"]["reported_outcome"],
                         "none_classified")
        self.assertEqual([c["type"] for c in episode["progress_cues"]], ["progress_report"])
        self.assertEqual(episode["causality_assessment"]["independent_verification"],
                         "not_established")

    def test_progress_never_asserts_a_verified_fix(self):
        index = _index([
            {"role": "assistant", "text": "I changed the annotation delivery path."},
            {"role": "user", "text": "Send to note is almost working, better than before."},
        ])
        result = build_conversation_episodes(index, query="send to note")
        for episode in result["episodes"]:
            self.assertNotEqual(episode["causality_assessment"]["state"],
                                "user_reported_acceptance")
            self.assertEqual(
                episode["causality_assessment"]["independent_verification"],
                "not_established",
            )


class ContradictionFacetTests(unittest.TestCase):
    def _attach(self, history, runtime_state="unknown", episodes=None):
        projection = {"runtime_targets": [_target()]}
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection,
            _EvidenceReader(runtime_state=runtime_state),
            {"PECS_ID:pkg.mod.Cls.m": history},
            {"PECS_ID:pkg.mod.Cls.m": episodes or []},
        )
        return projection["runtime_targets"][0]["candidate_bound_evidence"]

    def test_no_conflict_reports_none_observed(self):
        evidence = self._attach({"state": "available", "records": [], "total_record_count": 0})
        contradictions = evidence["contradictions"]
        self.assertEqual(contradictions["state"], "none_observed")
        self.assertEqual(contradictions["observed"], [])
        self.assertEqual(contradictions["independent_verification"], "not_established")

    def test_conflicting_source_reported_outcomes_are_kept_visible(self):
        evidence = self._attach({
            "state": "available",
            "total_record_count": 2,
            "records": [
                {"source_reported_outcome": "accepted", "code_revision_state": "current"},
                {"source_reported_outcome": "regression", "code_revision_state": "stale"},
            ],
        })
        kinds = {item["kind"] for item in evidence["contradictions"]["observed"]}
        self.assertIn("conflicting_source_reported_outcomes", kinds)
        self.assertIn("mixed_history_revision_states", kinds)
        conflict = next(
            item for item in evidence["contradictions"]["observed"]
            if item["kind"] == "conflicting_source_reported_outcomes"
        )
        # No winner is chosen and no score/rank changes.
        self.assertEqual(conflict["precedence"], "none_inferred")
        self.assertEqual(conflict["source_class"], "source_reported")

    def test_conflicting_user_reactions_are_reported(self):
        episodes = [
            {"causality_assessment": {"state": "user_reported_regression"}},
            {"causality_assessment": {"state": "user_reported_acceptance"}},
        ]
        evidence = self._attach(
            {"state": "unknown", "records": [], "total_record_count": 0},
            episodes=episodes,
        )
        kinds = {item["kind"] for item in evidence["contradictions"]["observed"]}
        self.assertIn("conflicting_user_reactions", kinds)

    def test_stale_runtime_observation_is_a_contradiction(self):
        evidence = self._attach(
            {"state": "unknown", "records": [], "total_record_count": 0},
            runtime_state="stale",
        )
        kinds = {item["kind"] for item in evidence["contradictions"]["observed"]}
        self.assertIn("runtime_observation_not_current", kinds)
        record = next(
            item for item in evidence["contradictions"]["observed"]
            if item["kind"] == "runtime_observation_not_current"
        )
        self.assertEqual(record["precedence"], "observation_not_current")

    def test_mixed_reaction_within_one_episode_is_surfaced(self):
        # A single user turn reporting both a regression and an acceptance must
        # not be presentable as a settled outcome.
        evidence = self._attach(
            {"state": "unknown", "records": [], "total_record_count": 0},
            episodes=[{
                "episode_id": "conv-mixed",
                "causality_assessment": {"state": "user_reported_regression"},
                "reaction_signals": [
                    {"type": "regression_report"},
                    {"type": "acceptance_report"},
                ],
            }],
        )
        mixed = [
            item for item in evidence["contradictions"]["observed"]
            if item["kind"] == "mixed_reaction_within_one_episode"
        ]
        self.assertTrue(mixed)
        self.assertEqual(mixed[0]["episode_id"], "conv-mixed")
        self.assertEqual(mixed[0]["precedence"], "none_inferred")
        self.assertEqual(mixed[0]["values"],
                         ["acceptance_report", "regression_report"])

    def test_contradiction_facet_does_not_change_ranking(self):
        projection = {"runtime_targets": [_target()]}
        before = projection["runtime_targets"][0]["relevance_score"]
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection,
            _EvidenceReader(),
            {"PECS_ID:pkg.mod.Cls.m": {
                "state": "available",
                "total_record_count": 2,
                "records": [
                    {"source_reported_outcome": "accepted"},
                    {"source_reported_outcome": "regression"},
                ],
            }},
        )
        self.assertEqual(projection["runtime_targets"][0]["relevance_score"], before)


class CoverageFacetTests(unittest.TestCase):
    def _attach(self, history, runtime_state="unknown", activation_state="unavailable",
                episodes=None):
        projection = {"runtime_targets": [_target()]}
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection,
            _EvidenceReader(runtime_state, activation_state),
            {"PECS_ID:pkg.mod.Cls.m": history},
            {"PECS_ID:pkg.mod.Cls.m": episodes or []},
        )
        return projection["runtime_targets"][0]["candidate_bound_evidence"]

    def test_coverage_enumerates_every_required_source(self):
        evidence = self._attach(
            {"state": "unknown", "records": [], "total_record_count": 0}
        )
        coverage = evidence["evidence_coverage"]
        self.assertEqual(coverage["schema"], "pecs.candidate_evidence_coverage.v1")
        for source in (
            "physical_identity", "static_topology", "runtime_observation",
            "runtime_activation", "chat_history", "conversation_episodes",
            "query_concept_coverage",
        ):
            self.assertIn(source, coverage)
        self.assertTrue(coverage["absent_sources_are_not_negative"])

    def test_missing_optional_sources_are_unknown_not_negative(self):
        evidence = self._attach(
            {"state": "unknown", "records": [], "total_record_count": 0}
        )
        coverage = evidence["evidence_coverage"]
        self.assertEqual(coverage["runtime_observation"]["state"], "unknown")
        self.assertEqual(coverage["chat_history"]["state"], "unknown")
        self.assertEqual(coverage["conversation_episodes"]["state"], "unknown")
        self.assertNotIn("absent", coverage["runtime_observation"]["state"])

    def test_available_sources_report_record_counts(self):
        evidence = self._attach(
            {
                "state": "available",
                "total_record_count": 3,
                "truncated": True,
                "records": [{"source_reported_outcome": "accepted"}],
            },
            episodes=[
                {"episode_id": "conv-a", "causality_assessment": {"state": "association_only"}},
                {"episode_id": "conv-b", "causality_assessment": {"state": "association_only"}},
            ],
        )
        coverage = evidence["evidence_coverage"]
        self.assertEqual(coverage["chat_history"]["state"], "available")
        self.assertEqual(coverage["chat_history"]["record_count"], 3)
        self.assertTrue(coverage["chat_history"]["truncated"])
        self.assertEqual(coverage["conversation_episodes"]["episode_count"], 2)
        self.assertEqual(coverage["conversation_episodes"]["state"], "available")

    def test_query_concept_coverage_is_candidate_local(self):
        evidence = self._attach(
            {"state": "unknown", "records": [], "total_record_count": 0}
        )
        concept = evidence["evidence_coverage"]["query_concept_coverage"]
        self.assertEqual(concept["matched_count"], 1)
        self.assertEqual(concept["not_found_count"], 1)
        self.assertIn("candidate-local", concept["note"])

    def test_present_candidate_source_record_reports_identity_available(self):
        # ``source_provenance`` has no top-level ``state``; physical identity
        # must come from the candidate's own ``source_objects`` record.
        projection = {"runtime_targets": [_target()]}
        provenance = projection["runtime_targets"][0]["candidate_bound_evidence"][
            "source_provenance"]
        provenance["source_objects"] = {
            "PECS_ID:pkg.mod.Cls.m": {"state": "available"}
        }
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection, _EvidenceReader(), {}, {})
        coverage = projection["runtime_targets"][0]["candidate_bound_evidence"][
            "evidence_coverage"]
        self.assertEqual(coverage["physical_identity"]["state"], "available")

    def test_missing_candidate_source_record_stays_unknown(self):
        projection = {"runtime_targets": [_target()]}
        projection["runtime_targets"][0]["candidate_bound_evidence"].pop(
            "source_provenance")
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection, _EvidenceReader(), {}, {})
        coverage = projection["runtime_targets"][0]["candidate_bound_evidence"][
            "evidence_coverage"]
        self.assertEqual(coverage["physical_identity"]["state"], "unknown")
        self.assertNotIn("absent", coverage["physical_identity"]["state"])

    def test_other_candidates_record_does_not_lend_identity(self):
        projection = {"runtime_targets": [_target()]}
        provenance = projection["runtime_targets"][0]["candidate_bound_evidence"][
            "source_provenance"]
        provenance["source_objects"] = {
            "PECS_ID:pkg.mod.Other.other": {"state": "available"}
        }
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection, _EvidenceReader(), {}, {})
        coverage = projection["runtime_targets"][0]["candidate_bound_evidence"][
            "evidence_coverage"]
        self.assertEqual(coverage["physical_identity"]["state"], "unknown")


class RenderingTests(unittest.TestCase):
    def test_new_facets_are_rendered_with_uncertainty_language(self):
        from integrations.pecs_lite_projection_hardener import ProjectionHardener

        projection = {"runtime_targets": [_target()]}
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection,
            _EvidenceReader(),
            {"PECS_ID:pkg.mod.Cls.m": {
                "state": "available",
                "total_record_count": 2,
                "records": [
                    {"source_reported_outcome": "accepted"},
                    {"source_reported_outcome": "regression"},
                ],
            }},
            {"PECS_ID:pkg.mod.Cls.m": [{
                "episode_id": "conv-x",
                "causality_assessment": {"state": "user_reported_regression"},
                "reaction_signals": [{"type": "regression_report"}],
                "progress_cues": [{"type": "progress_report"}],
                "pairing": {"subject_transition": "subject_shift_within_thread"},
                "events": [{"source_pointer": {"message_id": "m2"}}],
            }]},
        )
        text = ProjectionHardener.render_detailed_projection(projection)
        self.assertIn("Evidence coverage by source", text)
        self.assertIn("not negative evidence", text)
        self.assertIn("precedence=none_inferred", text)
        self.assertIn("Episode subject continuity", text)
        self.assertIn("not candidate attribution", text)
        self.assertIn("not a verified fix or acceptance", text)


if __name__ == "__main__":
    unittest.main()
