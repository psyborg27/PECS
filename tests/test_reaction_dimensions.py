"""Reaction dimensions: quality/polarity/target as orthogonal semantics.

Dimensions are a view of user wording.  They never claim causal attribution
without exact pairing, and quoted/hypothetical wording stays unclassified.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import integrations.conversation_episodes as conversation_episodes
from integrations.conversation_episodes import (
    _reaction_dimensions,
    _reaction_signals,
    build_conversation_episodes,
)
from integrations.conversation_history import build_index


def _dims(text, role="user"):
    event = {"role": role, "text": text}
    return _reaction_dimensions(event, _reaction_signals(event))


def _qualities(block):
    return {d["quality"]: d for d in block["dimensions"]}


class DimensionSemanticsTests(unittest.TestCase):
    def test_precomputed_quality_context_is_reused_without_rescanning(self):
        event = {"role": "user", "text": "The notes panel is rough."}
        signals = _reaction_signals(event)
        quality = conversation_episodes._quality_qualifiers(event)
        expected = _reaction_dimensions(event, signals)
        with patch.object(
            conversation_episodes,
            "_quality_qualifiers",
            side_effect=AssertionError("quality context should be reused"),
        ):
            actual = _reaction_dimensions(event, signals, quality=quality)
        self.assertEqual(actual, expected)

    def test_broken_wording_is_negative_broken_dimension(self):
        block = _dims("The notes panel broke again; it regressed.")
        self.assertEqual(block["state"], "available")
        dim = _qualities(block)["broken_or_regressed"]
        self.assertEqual(dim["polarity"], "negative")
        self.assertEqual(dim["target"], "notes")
        self.assertEqual(dim["causal_attribution"], "not_established")

    def test_incomplete_wording_is_distinct_from_broken(self):
        block = _dims("The OCR extraction is incomplete, half done.")
        qualities = _qualities(block)
        self.assertIn("incomplete", qualities)
        self.assertNotIn("broken_or_regressed", qualities)
        self.assertEqual(qualities["incomplete"]["polarity"], "negative")

    def test_raw_or_poor_wording_is_its_own_dimension(self):
        block = _dims("The export is rough and quite sloppy.")
        qualities = _qualities(block)
        self.assertIn("raw_or_poor", qualities)
        self.assertEqual(qualities["raw_or_poor"]["polarity"], "negative")

    def test_working_wording_is_positive(self):
        block = _dims("The notes panel works now, confirmed working.")
        qualities = _qualities(block)
        self.assertIn("working_or_accepted", qualities)
        self.assertEqual(qualities["working_or_accepted"]["polarity"], "positive")

    def test_mixed_wording_reports_mixed_state(self):
        block = _dims("The notes panel works now but the export is broken.")
        self.assertEqual(block["state"], "mixed")
        self.assertTrue(block["mixed_feedback"])

    def test_quoted_wording_stays_unclassified(self):
        block = _dims('The user said "the export is fragile" in the ticket.')
        adjectives = [
            d for d in block["dimensions"] if d["quality"].startswith("adjective:")
        ]
        self.assertTrue(adjectives)
        for dim in adjectives:
            self.assertEqual(dim["polarity"], "unclassified")
            self.assertEqual(dim["context"], "quoted_text")

    def test_hypothetical_wording_stays_unclassified(self):
        block = _dims("If the extraction were broken we would see it.")
        # Hypothetical adjectives remain unclassified and never assert state.
        adjectives = [
            d for d in block["dimensions"]
            if d["quality"].startswith("adjective:") and d["context"] == "hypothetical_or_uncertain"
        ]
        for dim in adjectives:
            self.assertEqual(dim["polarity"], "unclassified")

    def test_negated_adjective_flips_polarity(self):
        block = _dims("The notes panel is not rough.")
        adjectives = [d for d in block["dimensions"] if d["quality"] == "adjective:rough"]
        self.assertTrue(adjectives)
        self.assertTrue(adjectives[0]["negated"])
        self.assertEqual(adjectives[0]["polarity"], "positive")

    def test_target_is_unspecified_when_user_names_none(self):
        block = _dims("It broke again.")
        dim = _qualities(block)["broken_or_regressed"]
        self.assertEqual(dim["target"], "unspecified")

    def test_dimensions_never_claim_causality(self):
        block = _dims("The OCR table extraction is broken.")
        for dim in block["dimensions"]:
            self.assertEqual(dim["causal_attribution"], "not_established")
            self.assertTrue(dim["source_reported"])
        self.assertIn("no causal attribution", block["uncertainty"])

    def test_assistant_text_has_no_dimensions(self):
        block = _dims("Everything is broken and rough.", role="assistant")
        self.assertEqual(block["state"], "not_applicable")
        self.assertEqual(block["dimensions"], [])

    def test_dimensions_are_bounded(self):
        block = _dims(
            "The notes OCR table extraction is broken, incomplete, rough, "
            "sloppy, messy and the export is fragile too."
        )
        self.assertLessEqual(len(block["dimensions"]), 8)
        self.assertTrue(block["truncated"] or block["dimension_count"] <= 8)


class DimensionProjectionTests(unittest.TestCase):
    def _index(self, messages):
        entries = []
        for i, item in enumerate(messages):
            entries.append({
                "event_type": "conversation_turn", "event_id": f"e-{i}",
                "source": "codex_thread_reader", "thread_id": "thread-1",
                "title": "Notes work", "turn_id": f"turn-{i}",
                "message_id": f"msg-{i}", "role": item["role"],
                "message": item["text"], "ts": float(i),
                "source_complete": True, "source_turn_count": len(messages),
            })
        return build_index(entries)

    def test_episode_carries_reaction_dimensions(self):
        index = self._index([
            {"role": "assistant", "text": "I changed the notes delivery path."},
            {"role": "user", "text": "The notes panel is broken and incomplete."},
        ])
        result = build_conversation_episodes(index, query="notes delivery")
        self.assertTrue(result["episodes"])
        episode = result["episodes"][0]
        self.assertIn("reaction_dimensions", episode)
        dims = episode["reaction_dimensions"]
        self.assertIn(dims["state"], {"available", "mixed"})
        self.assertTrue(dims["dimensions"])
        for dim in dims["dimensions"]:
            self.assertEqual(dim["causal_attribution"], "not_established")
        # Existing reaction labels are untouched by the new dimension view.
        self.assertIn("reaction_signals", episode)


if __name__ == "__main__":
    unittest.main()
