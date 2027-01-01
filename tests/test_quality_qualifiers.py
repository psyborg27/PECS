"""Regression tests for adjective-aware quality qualifiers in episodes.

Qualifiers are source-reported wording signals.  These tests assert both the
classification and the hard negative guarantees: no causality, no acceptance,
no runtime fact, no locality, and no candidate binding by semantics.
"""
from __future__ import annotations

import json
import unittest

from integrations.conversation_episodes import (
    _episode_quality_summary,
    _quality_qualifiers,
    _reaction_signals,
    build_conversation_episodes,
)
from integrations.conversation_history import build_index
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


def _user(text):
    return _quality_qualifiers({"role": "user", "text": text})


def _qualifiers(text):
    return _user(text)["qualifiers"]


def _by_quality(text):
    return {item["quality"]: item for item in _qualifiers(text)}


def _index(messages, complete=True):
    entries = []
    for i, item in enumerate(messages):
        entries.append({
            "event_type": "conversation_turn",
            "event_id": f"event-{i}",
            "source": "codex_thread_reader",
            "thread_id": "thread-1",
            "title": "Auto-TOC notes and OCR work",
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


class PositiveQualityTests(unittest.TestCase):
    def test_positive_adjectives_are_detected_with_scope(self):
        parsed = _by_quality("The Notes panel is clean and stable now.")
        self.assertEqual(parsed["clean"]["polarity"], "positive")
        self.assertEqual(parsed["stable"]["polarity"], "positive")
        self.assertEqual(parsed["clean"]["subject_scope"], "the notes panel")
        self.assertFalse(parsed["clean"]["negated"])

    def test_inflected_and_synonym_forms_are_recognized(self):
        parsed = _by_quality("It is cleaner and more polished than the older build.")
        self.assertIn("clean", parsed)
        self.assertIn("polished", parsed)
        self.assertEqual(parsed["clean"]["surface_form"], "cleaner")

    def test_robust_and_thorough_are_positive(self):
        parsed = _by_quality("The export path is robust and thoroughly tested.")
        self.assertEqual(parsed["robust"]["polarity"], "positive")
        self.assertEqual(parsed["thorough"]["polarity"], "positive")


class NegativeQualityTests(unittest.TestCase):
    def test_negative_adjectives_are_detected(self):
        parsed = _by_quality("The OCR table extraction is rough and fragile.")
        self.assertEqual(parsed["rough"]["polarity"], "negative")
        self.assertEqual(parsed["fragile"]["polarity"], "negative")

    def test_flaky_and_brittle_synonyms_are_negative(self):
        parsed = _by_quality("The delivery route feels flaky and brittle.")
        self.assertEqual(parsed["flaky"]["polarity"], "negative")
        self.assertEqual(parsed["brittle"]["polarity"], "negative")

    def test_incomplete_and_unreliable_are_negative(self):
        parsed = _by_quality("The annotation manager is incomplete and unreliable.")
        self.assertEqual(parsed["incomplete"]["polarity"], "negative")
        self.assertEqual(parsed["unreliable"]["polarity"], "negative")


class NegationTests(unittest.TestCase):
    def test_simple_negation_flips_polarity(self):
        parsed = _by_quality("The send path is not clean yet.")
        self.assertTrue(parsed["clean"]["negated"])
        self.assertEqual(parsed["clean"]["negation_marker"], "not")
        self.assertEqual(parsed["clean"]["polarity"], "negative")

    def test_contraction_negation_flips_polarity(self):
        parsed = _by_quality("The export isn't stable.")
        self.assertTrue(parsed["stable"]["negated"])
        self.assertEqual(parsed["stable"]["polarity"], "negative")

    def test_negated_negative_becomes_positive(self):
        parsed = _by_quality("It is not unstable anymore.")
        self.assertTrue(parsed["unstable"]["negated"])
        self.assertEqual(parsed["unstable"]["polarity"], "positive")

    def test_negation_phrase_scope(self):
        parsed = _by_quality("The result is far from clean.")
        self.assertTrue(parsed["clean"]["negated"])
        self.assertEqual(parsed["clean"]["negation_marker"], "far from")

    def test_negation_does_not_leak_to_a_later_subject(self):
        parsed = _by_quality("The notes panel is not clean but the export is stable.")
        self.assertEqual(parsed["clean"]["polarity"], "negative")
        self.assertEqual(parsed["stable"]["polarity"], "positive")


class MixedFeedbackTests(unittest.TestCase):
    def test_mixed_clauses_are_both_reported_and_flagged_mixed(self):
        block = _user("The OCR is clean now; the annotation sidebar is still fragile.")
        self.assertTrue(block["mixed_feedback"])
        parsed = {item["quality"]: item for item in block["qualifiers"]}
        self.assertEqual(parsed["clean"]["polarity"], "positive")
        self.assertEqual(parsed["fragile"]["polarity"], "negative")
        self.assertEqual(parsed["clean"]["clause_index"], 0)
        self.assertNotEqual(parsed["fragile"]["clause_index"], 0)

    def test_single_clause_contrast_is_split_on_conjunction(self):
        block = _user("The notes panel is clean but the send path is broken.")
        self.assertTrue(block["mixed_feedback"])
        parsed = {item["quality"]: item for item in block["qualifiers"]}
        self.assertEqual(parsed["clean"]["subject_scope"], "the notes panel")
        self.assertEqual(parsed["broken"]["subject_scope"], "the send path")


class UnrelatedSubjectTests(unittest.TestCase):
    def test_verb_use_of_adjective_word_is_not_a_quality_claim(self):
        # "cleaned up" is an action, not a quality description of the work.
        block = _user("I cleaned up my desk while the tests ran.")
        self.assertEqual(block["state"], "none_observed")
        self.assertEqual(block["qualifiers"], [])

    def test_no_quality_adjective_yields_none_observed(self):
        block = _user("Please look at the OCR pipeline next.")
        self.assertEqual(block["state"], "none_observed")

    def test_assistant_text_is_not_a_user_quality_report(self):
        block = _quality_qualifiers(
            {"role": "assistant", "text": "Everything is clean and stable."}
        )
        self.assertEqual(block["state"], "not_applicable")
        self.assertEqual(block["qualifiers"], [])


class HypotheticalAndQuotedTests(unittest.TestCase):
    def test_hypothetical_is_preserved_but_not_classified(self):
        parsed = _by_quality("If the extraction were clean, we could ship.")
        self.assertEqual(parsed["clean"]["context"], "hypothetical_or_uncertain")
        self.assertEqual(parsed["clean"]["polarity"], "unclassified")

    def test_forward_looking_is_not_classified_as_present(self):
        parsed = _by_quality("This will be stable once the patches land.")
        self.assertEqual(parsed["stable"]["context"], "forward_looking")
        self.assertEqual(parsed["stable"]["polarity"], "unclassified")

    def test_question_is_not_an_assertion(self):
        parsed = _by_quality("Is the new export path stable?")
        self.assertEqual(parsed["stable"]["polarity"], "unclassified")

    def test_quoted_wording_is_not_classified_and_scope_stops_at_reporting_verb(self):
        parsed = _by_quality('The user said "the export is fragile" in the ticket.')
        self.assertEqual(parsed["fragile"]["context"], "quoted_text")
        self.assertEqual(parsed["fragile"]["polarity"], "unclassified")
        # Subject must not span the reporting verb into a fabricated owner.
        self.assertEqual(parsed["fragile"]["subject_scope"], "the export")

    def test_past_state_is_reported_not_current(self):
        parsed = _by_quality("The earlier build was clean.")
        self.assertEqual(parsed["clean"]["context"], "reported_past_state")
        self.assertEqual(parsed["clean"]["polarity"], "positive")


class SubjectScopeConfidenceTests(unittest.TestCase):
    """A guessed subject fragment must be omitted, not retained as a hint."""

    def test_object_pronoun_fragment_is_omitted(self):
        # Real Auto-TOC text produced "them darker".  That is an object
        # fragment, not a subject, so no scope may be emitted.
        for text in (
            "Making them darker is broken.",
            "I tried make them darker but it is broken.",
            "It is broken when you make them darker.",
        ):
            with self.subTest(text=text):
                parsed = _by_quality(text)
                self.assertIn("broken", parsed)
                item = parsed["broken"]
                self.assertNotIn("subject_scope", item)
                self.assertEqual(
                    item["subject_scope_omitted"], "pronoun_or_object_fragment"
                )
                # The source-backed adjective span is still preserved.
                self.assertEqual(item["surface_form"].casefold(), "broken")
                self.assertIn("text_span", item)

    def test_no_known_bad_fragment_survives_anywhere_in_the_record(self):
        block = _user("Making them darker is broken.")
        serialized = json.dumps(block)
        self.assertNotIn("them darker", serialized)

    def test_confident_noun_phrase_is_retained(self):
        parsed = _by_quality("The notes panel is rough.")
        self.assertEqual(parsed["rough"]["subject_scope"], "the notes panel")
        self.assertNotIn("subject_scope_omitted", parsed["rough"])

    def test_determiner_boundary_does_not_merge_two_phrases(self):
        parsed = _by_quality("The workspace mode the selection is broken.")
        scope = parsed["broken"].get("subject_scope")
        if scope is not None:
            # If a scope is emitted it must not span two noun phrases.
            self.assertNotIn("workspace mode the selection", scope)

    def test_determiner_is_kept_when_it_introduces_the_phrase(self):
        parsed = _by_quality("The annotation sidebar is fragile.")
        self.assertEqual(parsed["fragile"]["subject_scope"], "the annotation sidebar")

    def test_modifier_only_scope_is_omitted(self):
        parsed = _by_quality("It is darker.")
        self.assertNotIn("subject_scope", parsed["darker"] if "darker" in parsed else {})

    def test_unattached_adjective_reports_copula_omission(self):
        parsed = _by_quality("The send path is not clean yet.")
        # "not clean" has no copula-adjacent adjective before negation.
        self.assertNotIn("subject_scope", parsed["clean"])
        self.assertEqual(
            parsed["clean"]["subject_scope_omitted"], "no_copula_attachment"
        )

    def test_boundary_intervention_is_reported_distinctly(self):
        parsed = _by_quality("This will be stable once the patches land.")
        self.assertNotIn("subject_scope", parsed["stable"])
        self.assertEqual(
            parsed["stable"]["subject_scope_omitted"],
            "subject_phrase_boundary_intervened",
        )

    def test_omission_never_becomes_candidate_binding_or_causality(self):
        item = _by_quality("Making them darker is broken.")["broken"]
        self.assertFalse(item["establishes_causality"])
        self.assertFalse(item["establishes_locality"])
        self.assertTrue(item["source_reported"])
        self.assertEqual(item["independent_verification"], "not_established")


class NoFalseAuthorityTests(unittest.TestCase):
    def test_qualifiers_never_assert_causality_or_acceptance(self):
        for item in _qualifiers("The notes panel is clean but the export is broken."):
            self.assertFalse(item["establishes_causality"])
            self.assertFalse(item["establishes_acceptance"])
            self.assertFalse(item["establishes_runtime_fact"])
            self.assertFalse(item["establishes_locality"])
            self.assertEqual(item["independent_verification"], "not_established")
            self.assertTrue(item["source_reported"])

    def test_quality_wording_does_not_change_reaction_classification(self):
        # Regression baseline: reaction classification is untouched by the new
        # quality layer, so a plain quality sentence yields no reaction.
        self.assertEqual(_reaction_signals({"role": "user", "text": "The panel is clean."}), [])
        self.assertEqual(
            [s["type"] for s in _reaction_signals(
                {"role": "user", "text": "This broke the table extraction."})],
            ["regression_report"],
        )

    def test_short_technical_candidate_rejection_is_not_user_reaction(self):
        from integrations.conversation_episodes import _reaction_attribution

        technical_report = (
            "The extraction handles Arabic page tokens. Candidate page values may "
            "be rejected or deferred when sequence evidence is incomplete."
        )
        event = {"role": "user", "text": technical_report}
        self.assertEqual(_reaction_signals(event), [])
        self.assertEqual(_reaction_attribution(event)["state"], "technical_description")

        user_reaction = {
            "role": "user",
            "text": "I reject this extraction change; the grid detector is still wrong.",
        }
        self.assertIn("rejection", [signal["type"] for signal in _reaction_signals(user_reaction)])

    def test_technical_report_rejection_words_are_not_user_reaction(self):
        report = """I have the actual CAMLT pipeline call graph in place. I’ll summarize the findings.

## Findings

The detector validates rows, serials, descriptions, and page tokens. Candidate page values may be rejected or deferred when the sequence is invalid. The implementation currently rejects candidate page values that do not meet the validation rules. This describes algorithm behavior, not a user response to an implementation.

### 7. Final conclusions

The graphical-table path accepts candidates only when its page-token evidence is sufficient. The earlier implementation accepted some candidates and rejected others according to the page sequence. These are technical descriptions of the detector's behavior, not acceptance or rejection of an agent's code change.
"""
        report += (
            "\n\nThe detector applies separate rules to serial columns, descriptions, and page-token "
            "columns. Rows that fail those algorithmic requirements are rejected or deferred as "
            "candidate data. " * 4
        )
        self.assertEqual(
            [signal["type"] for signal in _reaction_signals(
                {"role": "user", "text": report},
            )],
            [],
        )

        from integrations.conversation_episodes import _user_feedback_text
        feedback, state = _user_feedback_text({"role": "user", "text": report})
        self.assertEqual(state, "user_preface_before_embedded_material")
        self.assertEqual(feedback, "I have the actual CAMLT pipeline call graph in place. I’ll summarize the findings.")

    def test_compacted_worker_report_is_not_user_reaction(self):
        from integrations.conversation_episodes import _user_feedback_text

        transcript = """Next step is a direct semantic diff of the current and historical extraction blocks.

Reading the source blocks and comparing the row assembly rules.

Compacted conversation

Forensic Comparison: auto_toc_camlt.py current vs historical

## Summary

The main regression is in row-level assembly and page extraction fallback. Historical code rejected a row when its page-token evidence was insufficient. This is a worker's forensic finding, not a user reaction to an implementation.
"""
        feedback, state = _user_feedback_text({"role": "user", "text": transcript})
        self.assertEqual(state, "user_preface_before_embedded_material")
        self.assertEqual(
            feedback,
            "Next step is a direct semantic diff of the current and historical extraction blocks.\n\n"
            "Reading the source blocks and comparing the row assembly rules.",
        )
        self.assertEqual(
            _reaction_signals({"role": "user", "text": transcript}),
            [],
        )

    def test_positive_quality_does_not_become_acceptance(self):
        index = _index([
            {"role": "assistant", "text": "I changed the notes delivery path."},
            {"role": "user", "text": "The notes panel is clean and stable now."},
        ])
        result = build_conversation_episodes(index, query="notes delivery")
        # No reaction cue -> no reaction episode is fabricated for this text.
        for episode in result["episodes"]:
            self.assertNotEqual(episode["causality_assessment"]["state"],
                                "user_reported_acceptance")

    def test_quality_does_not_bind_candidate_locality(self):
        index = _index([
            {"role": "assistant", "text": "I changed the OCR extraction path."},
            {"role": "user", "text": "The OCR extraction is fragile and rough."},
        ])
        result = build_conversation_episodes(index, query="OCR extraction")
        for episode in result["episodes"]:
            self.assertEqual(episode["candidate_binding"]["state"], "unbound")
            self.assertEqual(episode["candidate_binding"]["object_ids"], [])


class EpisodeAndConsumerTests(unittest.TestCase):
    def test_episode_rollup_reports_counts_and_pointers(self):
        index = _index([
            {"role": "assistant", "text": "I adjusted the notes delivery path."},
            {"role": "user", "text": "The notes path is clean but the send is fragile; it broke."},
        ])
        result = build_conversation_episodes(index, query="notes delivery")
        self.assertTrue(result["episodes"])
        summary = result["episodes"][0]["quality_qualifiers"]
        self.assertEqual(summary["state"], "available")
        self.assertTrue(summary["mixed_feedback"])
        self.assertEqual(summary["polarity_counts"]["positive"], 1)
        self.assertEqual(summary["polarity_counts"]["negative"], 1)
        for qualifier in summary["qualifiers"]:
            self.assertEqual(
                qualifier["source_pointer"]["artifact"],
                ".pecs/continuity/conversation_history_index.json",
            )

    def test_summary_of_empty_events_is_none_observed(self):
        summary = _episode_quality_summary([])
        self.assertEqual(summary["state"], "none_observed")
        self.assertEqual(summary["qualifiers"], [])

    def _card(self, summary):
        projection = {
            "runtime_targets": [{
                "file": "Qt/notes_module_v2.py",
                "node_id": "PECS_ID:Qt.notes_module_v2.send",
                "relevance_score": 0.5,
                "candidate_bound_evidence": {"candidate_node_id": "PECS_ID:Qt.notes_module_v2.send"},
            }]
        }
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection,
            _StubReader(),
            {"PECS_ID:Qt.notes_module_v2.send": {"state": "unknown", "records": [],
                                                 "total_record_count": 0}},
            {"PECS_ID:Qt.notes_module_v2.send": [{
                "episode_id": "conv-q",
                "causality_assessment": {"state": "association_only"},
                "quality_qualifiers": summary,
                "events": [],
            }]},
        )
        return projection["runtime_targets"][0]["candidate_bound_evidence"]

    def test_consumer_card_is_compact_but_keeps_provenance(self):
        summary = _episode_quality_summary([
            {
                "source_pointer": {"artifact": "a", "message_id": "m1"},
                "quality_qualifiers": {
                    "qualifiers": [
                        {"quality": f"q{index}", "polarity": "negative",
                         "establishes_causality": False,
                         "independent_verification": "not_established"}
                        for index in range(10)
                    ],
                },
            }
        ])
        card = self._card(summary)
        block = card["historical_evidence"]["episodes"][0]["quality_qualifiers"]
        self.assertLessEqual(len(block["qualifiers"]), 4)
        self.assertTrue(block["truncated"])
        self.assertIn("not a verified functional outcome", block["uncertainty"])
        # Fixed per-qualifier booleans are dropped to stay compact.
        self.assertNotIn("establishes_causality", block["qualifiers"][0])
        self.assertLess(len(json.dumps(block)), 2_000)

    def test_consumer_card_handles_missing_block(self):
        card = self._card(None)
        block = card["historical_evidence"]["episodes"][0]["quality_qualifiers"]
        self.assertEqual(block["state"], "unavailable")
        self.assertEqual(block["qualifiers"], [])


class _StubReader:
    def runtime_evidence_for_target(self, target, source_hash):
        return {"state": "unknown", "record_count": 0, "records": []}

    def runtime_activation_context_for_target(self, target):
        return {"state": "unavailable", "record_count": 0, "records": []}


if __name__ == "__main__":
    unittest.main()
