from __future__ import annotations

import math
import os
import unittest
from unittest.mock import patch

from integrations import conversation_episodes
from integrations.conversation_episodes import SemanticSimilarityEngine
from integrations.conversation_event_chain import build_episode_chain


class ReferenceSemanticSimilarityEngine(SemanticSimilarityEngine):
    """Pre-cache TF-IDF calculation used to prove score parity."""

    def similarity(self, left: str, right: str) -> float:
        if self._model is not None:
            return super().similarity(left, right)
        a = self._vectors.get(left, {})
        b = self._vectors.get(right, {})
        if not a or not b:
            return 0.0
        dot = sum(value * b.get(term, 0.0) for term, value in a.items())
        norm_a = math.sqrt(sum(value * value for value in a.values()))
        norm_b = math.sqrt(sum(value * value for value in b.values()))
        return max(0.0, min(1.0, dot / (norm_a * norm_b))) if norm_a and norm_b else 0.0


class SemanticSimilarityNormTests(unittest.TestCase):
    def _engine(self) -> SemanticSimilarityEngine:
        with patch.dict(os.environ, {"PECS_CONVERSATION_EMBEDDING_MODEL": ""}):
            return SemanticSimilarityEngine()

    def test_cached_norms_and_scores_match_pre_cache_calculation_exactly(self):
        engine = self._engine()
        texts = [
            "Arabic page number sequence validation",
            "validate the Arabic page sequence",
            "sanitize page token",
            "",
        ]
        engine.fit(texts)

        expected_norms = {
            text: math.sqrt(sum(value * value for value in vector.values()))
            for text, vector in engine._vectors.items()
        }
        self.assertEqual(engine._norms, expected_norms)
        for left, right in (
            (texts[0], texts[1]),
            (texts[0], texts[2]),
            (texts[2], texts[2]),
            (texts[3], texts[0]),
            ("not fitted", texts[0]),
        ):
            self.assertEqual(engine.similarity(left, right), ReferenceSemanticSimilarityEngine.similarity(engine, left, right))

        del engine._norms[texts[2]]
        self.assertEqual(
            engine.similarity(texts[0], texts[2]),
            ReferenceSemanticSimilarityEngine.similarity(engine, texts[0], texts[2]),
        )

    def test_repeated_fit_rebuilds_norms_for_the_new_corpus(self):
        engine = self._engine()
        engine.fit(["old page token", "old page number"])
        old_norms = dict(engine._norms)

        new_texts = ["notes annotation", "notes flags", "page reorder"]
        engine.fit(new_texts)

        self.assertTrue(old_norms)
        self.assertNotIn("old page token", engine._norms)
        self.assertEqual(
            engine._norms,
            {
                text: math.sqrt(sum(value * value for value in vector.values()))
                for text, vector in engine._vectors.items()
            },
        )
        reference = ReferenceSemanticSimilarityEngine.__new__(ReferenceSemanticSimilarityEngine)
        reference.__dict__.update(engine.__dict__)
        for left, right in ((new_texts[0], new_texts[1]), (new_texts[1], new_texts[2])):
            self.assertEqual(engine.similarity(left, right), reference.similarity(left, right))
        self.assertEqual(engine.similarity("old page token", new_texts[0]), 0.0)

    def test_semantic_edge_selection_matches_pre_cache_reference_and_tie_order(self):
        episodes = [
            {
                "episode_id": episode_id,
                "subject": "Arabic page sequence validation",
                "events": [{
                    "role": "user",
                    "timestamp": index,
                    "source_pointer": {
                        "thread_id": "thread-1",
                        "message_id": f"message-{episode_id}",
                    },
                }],
                "candidate_binding": {"object_ids": [], "object_revisions": []},
            }
            for index, episode_id in enumerate(("episode-d", "episode-b", "episode-a", "episode-c", "episode-e"))
        ]

        optimized = build_episode_chain(episodes)
        with patch.object(conversation_episodes, "SemanticSimilarityEngine", ReferenceSemanticSimilarityEngine):
            reference = build_episode_chain(episodes)

        self.assertEqual(optimized["edges"], reference["edges"])
        self.assertEqual(optimized["semantic_selection"], reference["semantic_selection"])
        self.assertEqual(optimized, build_episode_chain(episodes))
        self.assertGreater(optimized["semantic_selection"]["candidate_edge_count"], 0)
        self.assertEqual(
            optimized["semantic_selection"]["selected_edge_count"],
            len(optimized["edges"]),
        )


if __name__ == "__main__":
    unittest.main()
