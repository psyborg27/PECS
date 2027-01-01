import unittest
from unittest.mock import patch

from integrations.conversation_episodes import SemanticSimilarityEngine
from integrations.conversation_event_chain import (
    MAX_SEMANTIC_NEIGHBORS_PER_EPISODE,
    SEMANTIC_ASSOCIATION_THRESHOLD,
    attach_edit_events,
    build_episode_chain,
)


class ConversationEventChainTests(unittest.TestCase):
    def test_exact_candidate_symbol_transition_links_revisions_without_claiming_causality(self):
        def episode(episode_id, message_id, timestamp, source_hash=None):
            event = {
                "role": "user",
                "timestamp": timestamp,
                "source_pointer": {"thread_id": "thread-1", "message_id": message_id},
                "source_object_ids": ["node-1"],
                "source_hashes": {},
            }
            revisions = []
            if source_hash:
                event["source_hashes"]["node-1"] = source_hash
                revisions.append(("node-1", source_hash))
            return {
                "episode_id": episode_id,
                "subject": "refresh notes panel",
                "candidate_binding": {"object_ids": ["node-1"], "object_revisions": revisions},
                "events": [event],
            }

        edit = {
            "event_id": "edit-1",
            "timestamp": 15,
            "path": "app/notes_panel.py",
            "before_sha256": "before-hash",
            "after_sha256": "after-hash",
            "range_transitions": [{
                "qualname": "NotesPanel.refresh_notes",
                "historical_source_sha256": "before-hash",
                "current_source_sha256": "after-hash",
                "historical_range": {"start_line": 10, "end_line": 15},
                "current_range": {"start_line": 12, "end_line": 17},
                "resolution": "exact_ast_source_segment_match",
            }],
            "source_pointer": {"journal": ".pecs/continuity/edit_journal.jsonl"},
        }
        chain = build_episode_chain(
            [episode("earlier", "user-1", 10, "before-hash"),
             episode("later", "user-2", 20, "after-hash")],
            edit_events=[edit],
            candidate_objects={"node-1": {"file": "app/notes_panel.py", "qualname": "NotesPanel.refresh_notes"}},
        )

        transition = next(
            edge for edge in chain["edges"]
            if edge["edge_type"] == "candidate_revision_transition_association"
        )
        self.assertEqual((transition["from_episode_id"], transition["to_episode_id"]), ("earlier", "later"))
        self.assertEqual(transition["revision_binding"], "both_episode_revisions_match_edit")
        self.assertEqual(transition["historical_range"], {"start_line": 10, "end_line": 15})
        self.assertEqual(transition["current_range"], {"start_line": 12, "end_line": 17})
        self.assertEqual(transition["source_pointers"]["from_episode"]["message_id"], "user-1")
        self.assertEqual(transition["source_pointers"]["to_episode"]["message_id"], "user-2")
        self.assertEqual(transition["source_pointers"]["edit"]["event_id"], "edit-1")
        self.assertEqual(transition["identity"], "same_candidate_symbol_across_file_revisions")
        self.assertEqual(transition["causality"], "not_established")
        self.assertEqual(transition["acceptance"], "not_established")
        self.assertEqual(transition["outcome"], "not_established")

    def test_revision_transition_requires_exact_candidate_file_and_symbol(self):
        episodes = [{
            "episode_id": episode_id,
            "candidate_binding": {"object_ids": ["node-1"]},
            "events": [{
                "role": "user",
                "timestamp": timestamp,
                "source_pointer": {"message_id": message_id},
            }],
        } for episode_id, timestamp, message_id in (("one", 10, "u1"), ("two", 20, "u2"))]
        edit = {
            "event_id": "edit-1", "timestamp": 15, "path": "app/other.py",
            "before_sha256": "before", "after_sha256": "after",
            "range_transitions": [{
                "qualname": "NotesPanel.refresh_notes",
                "historical_source_sha256": "before", "current_source_sha256": "after",
                "historical_range": {"start_line": 1, "end_line": 2},
                "current_range": {"start_line": 3, "end_line": 4},
            }],
            "source_pointer": {"journal": ".pecs/continuity/edit_journal.jsonl"},
        }
        chain = build_episode_chain(
            episodes,
            edit_events=[edit],
            candidate_objects={"node-1": {"file": "app/notes_panel.py", "qualname": "NotesPanel.refresh_notes"}},
        )
        self.assertFalse(any(
            edge["edge_type"] == "candidate_revision_transition_association"
            for edge in chain["edges"]
        ))

    def test_edit_is_linked_only_when_inside_episode_time_window(self):
        evidence = {
            "episodes": [{
                "episode_id": "episode-1",
                "events": [
                    {"timestamp": 10, "source_pointer": {"message_id": "u1"}},
                    {"timestamp": 20, "source_pointer": {"message_id": "u2"}},
                ],
            }]
        }
        edits = [
            {"event_id": "inside", "timestamp": 15, "path": "a.py",
             "changed_symbols": [{"qualname": "Notes.add", "start_line": 2,
                                  "end_line": 4}],
             "range_transitions": [{"qualname": "Notes.add"}]},
            {"event_id": "outside", "timestamp": 21, "path": "b.py"},
        ]
        attach_edit_events(evidence, edits)
        episode = evidence["episodes"][0]
        self.assertEqual(episode["temporally_associated_edit_count"], 1)
        self.assertEqual(episode["temporally_associated_edits"][0]["edit_event_id"], "inside")
        self.assertEqual(
            episode["temporally_associated_edits"][0]["changed_symbols"][0]["qualname"],
            "Notes.add",
        )
        self.assertEqual(
            episode["temporally_associated_edits"][0]["range_transitions"][0]["qualname"],
            "Notes.add",
        )
        self.assertEqual(episode["temporally_associated_edits"][0]["causality"], "not_established")

    def test_exact_hash_paired_feedback_extends_temporal_window_without_causal_claim(self):
        evidence = {
            "episodes": [{
                "episode_id": "episode-typed",
                "events": [
                    {"timestamp": 10, "source_pointer": {"message_id": "u1"}},
                    {"timestamp": 10, "source_pointer": {"message_id": "a1"}},
                ],
                "typed_evidence_events": [{
                    "event_type": "conversation_feedback",
                    "timestamp": 30,
                    "exact_pairing": {
                        "state": "exact_content_match",
                        "basis": "exact_prompt_completion_content_hash",
                    },
                }],
            }]
        }
        edits = [
            {"event_id": "between", "timestamp": 20, "path": "view.py"},
            {"event_id": "at-feedback", "timestamp": 30, "path": "view.py"},
            {"event_id": "after", "timestamp": 31, "path": "view.py"},
        ]
        attach_edit_events(evidence, edits)
        episode = evidence["episodes"][0]
        self.assertEqual(
            [row["edit_event_id"] for row in episode["temporally_associated_edits"]],
            ["between", "at-feedback"],
        )
        for row in episode["temporally_associated_edits"]:
            self.assertEqual(row["association"], "temporal_only")
            self.assertEqual(row["causality"], "not_established")
            self.assertEqual(row["acceptance"], "not_established")
            self.assertEqual(
                row["window_basis"],
                "conversation_turn_and_exact_hash_paired_evidence_timestamps",
            )

    def test_ambiguous_feedback_timestamp_does_not_extend_edit_window(self):
        evidence = {"episodes": [{
            "episode_id": "episode-ambiguous",
            "events": [{"timestamp": 10}],
            "typed_evidence_events": [{
                "event_type": "conversation_feedback",
                "timestamp": 30,
                "exact_pairing": {
                    "state": "ambiguous_multiple_exact_matches",
                    "basis": "no_unique_exact_pair",
                },
            }],
        }]}
        attach_edit_events(evidence, [{"event_id": "late", "timestamp": 20}])
        self.assertEqual(evidence["episodes"][0]["temporally_associated_edit_count"], 0)

    def test_iso_timestamp_association_has_drill_down_pointer(self):
        evidence = {
            "episodes": [{
                "episode_id": "episode-1",
                "events": [{"timestamp": "2026-01-02T03:04:00Z"}],
            }]
        }
        edit = {
            "event_id": "edit-1",
            "timestamp": "2026-01-02T03:04:00+00:00",
            "source_pointer": {"revision_sha256": "abc"},
        }
        attach_edit_events(evidence, [edit])
        associated = evidence["episodes"][0]["temporally_associated_edits"][0]
        self.assertEqual(associated["drill_down"]["edit_event_id"], "edit-1")

    def test_chain_labels_semantic_links_and_preserves_exact_object_links(self):
        def source_event(message_id, object_id=None, source_hash=None):
            event = {
                "role": "user",
                "source_pointer": {"thread_id": "thread-1", "message_id": message_id},
                "source_object_ids": [],
                "source_hashes": {},
            }
            if object_id and source_hash:
                event["source_object_ids"] = [object_id]
                event["source_hashes"] = {object_id: source_hash}
            return event

        episodes = [
            {"episode_id": "one", "subject": "image table", "candidate_binding": {
                "object_ids": ["A"], "object_revisions": [("A", "sha-a")],
            }, "events": [source_event("one-user", "A", "sha-a")]},
            {"episode_id": "two", "subject": "image table", "candidate_binding": {
                "object_ids": ["B"],
            }, "events": [source_event("two-user")]},
            {"episode_id": "three", "subject": "unrelated", "candidate_binding": {
                "object_ids": ["A"], "object_revisions": [("A", "sha-a")],
            }, "events": [source_event("three-user", "A", "sha-a")]},
            {"episode_id": "four", "subject": "unrelated", "candidate_binding": {
                "object_ids": ["A"], "object_revisions": [("A", "sha-b")],
            }, "events": [source_event("four-user", "A", "sha-b")]},
        ]
        chain = build_episode_chain(episodes)
        self.assertEqual(len(chain["edges"]), 3)
        types = {edge["edge_type"] for edge in chain["edges"]}
        self.assertEqual(
            types,
            {"semantic_episode_association", "exact_object_association"},
        )
        exact = next(edge for edge in chain["edges"] if edge["edge_type"] == "exact_object_association")
        self.assertEqual(exact["identity"], "exact_object_and_revision")
        self.assertTrue(exact["source_events"][0]["from"][0]["source_pointer"]["message_id"])
        self.assertTrue(exact["source_events"][0]["to"][0]["source_pointer"]["message_id"])
        semantic = next(edge for edge in chain["edges"] if edge["edge_type"] == "semantic_episode_association")
        self.assertEqual(semantic["relationship"], "semantic_relatedness_only")
        self.assertEqual(semantic["identity"], "not_established")
        self.assertEqual(semantic["causality"], "not_established")
        self.assertEqual(semantic["outcome"], "not_established")
        self.assertEqual(semantic["association_method"], "tfidf_synonym_fallback")
        self.assertGreater(semantic["association_score"], 0)
        self.assertTrue(semantic["source_pointers"]["from"]["message_id"])
        self.assertTrue(semantic["source_pointers"]["to"]["message_id"])
        self.assertEqual(len(chain["unresolved_links"]), 2)
        self.assertTrue(all(
            item["reason"] == "exact_source_revision_hash_missing_or_mismatched"
            for item in chain["unresolved_links"]
        ))
        self.assertTrue(all(edge.get("causality") == "not_established" for edge in chain["edges"]))
        self.assertEqual(chain["traversal"]["episode_count"], 4)
        self.assertEqual(chain["traversal"]["episode_pair_count"], 6)
        self.assertEqual(chain["traversal"]["edge_count"], 3)
        self.assertTrue(chain["traversal"]["completed"])

    def test_temporal_edit_edge_cites_both_source_events(self):
        chain = build_episode_chain([{
            "episode_id": "episode-1",
            "subject": "refresh graph",
            "events": [{
                "role": "user",
                "source_pointer": {"thread_id": "thread-1", "message_id": "message-1"},
            }],
            "temporally_associated_edits": [{
                "edit_event_id": "edit-1",
                "source_pointer": {
                    "artifact": ".pecs/continuity/edit_journal.jsonl",
                    "event_id": "edit-1",
                },
            }],
        }])

        edge = chain["edges"][0]
        self.assertEqual(edge["edge_type"], "temporal_edit_association")
        self.assertEqual(edge["source_pointers"]["episode"]["message_id"], "message-1")
        self.assertEqual(edge["source_pointers"]["edit"]["event_id"], "edit-1")
        self.assertEqual(edge["causality"], "not_established")
        self.assertEqual(edge["acceptance"], "not_established")
        self.assertEqual(chain["traversal"]["episode_pair_count"], 0)

    def test_semantic_link_without_endpoint_pointers_stays_unresolved(self):
        chain = build_episode_chain([
            {"episode_id": "episode-1", "subject": "shared locality"},
            {"episode_id": "episode-2", "subject": "shared locality"},
        ])

        self.assertEqual(chain["edges"], [])
        self.assertEqual(chain["unresolved_links"][0]["reason"],
                         "semantic_episode_source_pointer_missing")
        self.assertEqual(chain["traversal"]["episode_pair_count"], 1)

    def test_semantic_edges_require_high_similarity_and_cite_both_episodes(self):
        def episode(episode_id, subject):
            return {
                "episode_id": episode_id,
                "subject": subject,
                "events": [{
                    "role": "user",
                    "source_pointer": {
                        "thread_id": "thread-1",
                        "message_id": f"{episode_id}-message",
                    },
                }],
            }

        chain = build_episode_chain([
            episode("similar-1", "incremental graph refresh"),
            episode("similar-2", "incremental graph refresh"),
            episode("unrelated", "configure keyboard shortcut"),
        ])

        self.assertEqual(SEMANTIC_ASSOCIATION_THRESHOLD, 0.9)
        semantic_edges = [
            edge for edge in chain["edges"]
            if edge["edge_type"] == "semantic_episode_association"
        ]
        self.assertEqual(len(semantic_edges), 1)
        edge = semantic_edges[0]
        self.assertGreaterEqual(edge["association_score"], SEMANTIC_ASSOCIATION_THRESHOLD)
        self.assertEqual(edge["source_pointers"]["from"]["message_id"], "similar-1-message")
        self.assertEqual(edge["source_pointers"]["to"]["message_id"], "similar-2-message")
        self.assertEqual(edge["relationship"], "semantic_relatedness_only")
        self.assertEqual(chain["semantic_selection"]["candidate_edge_count"], 1)
        self.assertEqual(chain["semantic_selection"]["selected_edge_count"], 1)

    def test_semantic_edges_are_degree_bounded_after_full_pair_scoring(self):
        episodes = [{
            "episode_id": f"episode-{index}",
            "subject": "incremental graph refresh",
            "events": [{
                "role": "user",
                "source_pointer": {
                    "thread_id": "thread-1",
                    "message_id": f"message-{index}",
                },
            }],
        } for index in range(8)]

        chain = build_episode_chain(episodes)
        semantic_edges = [
            edge for edge in chain["edges"]
            if edge["edge_type"] == "semantic_episode_association"
        ]
        degree = {episode["episode_id"]: 0 for episode in episodes}
        for edge in semantic_edges:
            degree[edge["from_episode_id"]] += 1
            degree[edge["to_episode_id"]] += 1

        self.assertEqual(chain["traversal"]["episode_pair_count"], 28)
        self.assertTrue(chain["traversal"]["completed"])
        self.assertEqual(chain["semantic_selection"]["candidate_edge_count"], 28)
        self.assertEqual(
            chain["semantic_selection"]["max_neighbors_per_episode"],
            MAX_SEMANTIC_NEIGHBORS_PER_EPISODE,
        )
        self.assertTrue(all(value <= MAX_SEMANTIC_NEIGHBORS_PER_EPISODE for value in degree.values()))
        self.assertGreater(chain["semantic_selection"]["pruned_by_degree_bound"], 0)

    def test_semantic_edge_selection_is_deterministic(self):
        episodes = [{
            "episode_id": f"episode-{index}",
            "subject": "incremental graph source range",
            "events": [{
                "role": "user",
                "source_pointer": {
                    "thread_id": "thread-1",
                    "message_id": f"message-{index}",
                },
            }],
        } for index in range(10)]

        first = build_episode_chain(episodes)
        second = build_episode_chain(episodes)
        edge_projection = lambda chain: [
            (
                edge["from_episode_id"],
                edge["to_episode_id"],
                edge["association_score"],
                edge["association_method"],
            )
            for edge in chain["edges"]
            if edge["edge_type"] == "semantic_episode_association"
        ]

        self.assertEqual(edge_projection(first), edge_projection(second))
        self.assertEqual(first["semantic_selection"], second["semantic_selection"])
        self.assertEqual(first["traversal"], second["traversal"])

    def test_repeated_episode_text_reuses_ordered_similarity_result(self):
        episodes = [{
            "episode_id": f"episode-{index}",
            "subject": "same repeated engineering subject",
            "events": [{
                "role": "user",
                "source_pointer": {
                    "thread_id": "thread-1",
                    "message_id": f"message-{index}",
                },
            }],
        } for index in range(3)]
        original = SemanticSimilarityEngine.similarity
        calls = []

        def counted(engine, left, right):
            calls.append((left, right))
            return original(engine, left, right)

        with patch.object(SemanticSimilarityEngine, "similarity", counted):
            chain = build_episode_chain(episodes)

        semantic_edges = [
            edge for edge in chain["edges"]
            if edge["edge_type"] == "semantic_episode_association"
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(semantic_edges), 3)
        self.assertEqual(chain["traversal"]["episode_pair_count"], 3)

    def test_sparse_pair_plan_matches_exhaustive_chain_output(self):
        episodes = [
            {
                "episode_id": "notes-a",
                "subject": "notes hyperlink rendering",
                "candidate_binding": {
                    "object_ids": ["notes-node"],
                    "object_revisions": [("notes-node", "sha-notes")],
                },
                "events": [{
                    "role": "user",
                    "source_pointer": {"message_id": "notes-a-user"},
                    "source_object_ids": ["notes-node"],
                    "source_hashes": {"notes-node": "sha-notes"},
                }],
            },
            {
                "episode_id": "notes-b",
                "subject": "notes hyperlink rendering",
                "candidate_binding": {
                    "object_ids": ["notes-node"],
                    "object_revisions": [("notes-node", "sha-notes")],
                },
                "events": [{
                    "role": "user",
                    "source_pointer": {"message_id": "notes-b-user"},
                    "source_object_ids": ["notes-node"],
                    "source_hashes": {"notes-node": "sha-notes"},
                }],
            },
            {
                "episode_id": "ocr",
                "subject": "OCR grid extraction",
                "candidate_binding": {
                    "object_ids": ["notes-node"],
                    "object_revisions": [("notes-node", "sha-new")],
                },
                "events": [{
                    "role": "user",
                    "source_pointer": {"message_id": "ocr-user"},
                }],
            },
            {"episode_id": "notes-no-pointer", "subject": "notes hyperlink rendering"},
            {"episode_id": "unrelated-a", "subject": "keyboard shortcut"},
            {"episode_id": "unrelated-b", "subject": "clipboard export"},
        ]

        with patch.dict("os.environ", {"PECS_CONVERSATION_EMBEDDING_MODEL": ""}):
            with patch(
                "integrations.conversation_event_chain._potential_episode_pairs",
                wraps=__import__(
                    "integrations.conversation_event_chain",
                    fromlist=["_potential_episode_pairs"],
                )._potential_episode_pairs,
            ) as pair_plan:
                optimized = build_episode_chain(episodes)
            self.assertIsNotNone(pair_plan.return_value)
            with patch(
                "integrations.conversation_event_chain._potential_episode_pairs",
                return_value=None,
            ):
                exhaustive = build_episode_chain(episodes)

        self.assertEqual(optimized, exhaustive)
        self.assertEqual(optimized["traversal"]["episode_pair_count"], 15)
        self.assertTrue(any(
            link.get("reason") == "exact_source_revision_hash_missing_or_mismatched"
            for link in optimized["unresolved_links"]
        ))
        self.assertTrue(any(
            link.get("reason") == "semantic_episode_source_pointer_missing"
            for link in optimized["unresolved_links"]
        ))

    def test_sparse_pair_plan_falls_back_for_dense_or_unknown_backends(self):
        bindings = [(set(), set()) for _ in range(3)]
        texts = ["same subject", "same subject", "different subject"]
        engine = SemanticSimilarityEngine()
        engine.fit(texts)
        engine.backend = "local_sentence_transformer"

        from integrations.conversation_event_chain import _potential_episode_pairs
        self.assertIsNone(_potential_episode_pairs(bindings, texts, engine))


if __name__ == "__main__":
    unittest.main()
