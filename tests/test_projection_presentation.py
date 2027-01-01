from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from integrations.conversation_history import (
    build_index,
    has_unconflicted_accepted_action_followup,
)
from integrations.pecs_service_facade import _compact_candidate_evidence
from integrations.pecs_lite_projection_hardener import ProjectionHardener
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


def _projection() -> dict:
    target = {
        "file": "src/panel.py",
        "probable_file": "src/panel.py",
        "probable_class": "",
        "probable_method": "",
        "related_objects": ["PECS_ID:src.panel.Panel.refresh"],
        "confidence": 0.12,
        "relevance_score": 0.123456,
        "line_range": {"start": 4, "end": 18},
        "node_type": "file",
        "node_id": "PECS_ID:src.panel",
        "authority_type": "primary",
        "evidence_type": "structural_correlation",
        "integrity": "fail",
        "projection_source_sha256": "abc123",
        "optional_authority": {
            "runtime": "unavailable",
            "historical": "advisory",
        },
        "candidate_bound_evidence": {
            "candidate_bound_path": "unavailable",
            "matched_query_terms": ["panel"],
            "unmatched_query_terms": ["refresh"],
            "clusters": [
                {
                    "cluster_id": "panel-cluster",
                    "cluster_correlation_score": 0.2,
                    "contributions": [
                        {
                            "source": "static-symbol-index",
                            "matched_query_terms": ["panel"],
                            "matched_values": ["Panel"],
                            "producer_provenance": {"stage": "navigation"},
                        }
                    ],
                    "incident_edges": [
                        {
                            "edge_type": "contains",
                            "source": "src.panel",
                            "target": "Panel",
                        }
                    ],
                }
            ],
            "unavailable_evidence": {
                "runtime": "unavailable",
                "episodic": "unavailable",
            },
        },
    }
    return {
        "schema": "pecs_lite.runtime_projection.v1",
        "pecs_lite_status": {
            "confidence_semantics": "structural_query_relevance_not_probability",
            "runtime_observability_used": False,
        },
        "runtime_targets": [target],
        "secondary_neighbors": [],
        "pecs_context_validation": {
            "status": "failed",
            "validation_state": "read_only",
        },
        "conversation_history_coverage": {
            "source_state": "stale",
            "indexed_thread_count": 1,
            "indexed_message_count": 2,
        },
        "canonical_response_snapshot": {
            "schema": "pecs_lite.runtime_projection.v1",
            "runtime_targets": [deepcopy(target)],
            "secondary_neighbors": [],
        },
    }


def _current_source_target(file_path: str, node_id: str, digest: str) -> dict:
    line_range = {"start": 2, "end": 5}
    target = deepcopy(_projection()["runtime_targets"][0])
    target.update({
        "file": file_path,
        "probable_file": file_path,
        "probable_method": "extract_table",
        "node_type": "method",
        "node_id": node_id,
        "line_range": line_range,
        "integrity": "pass",
        "source_sha256": digest,
        "projection_source_sha256": digest,
        "relevance_score": 0.02,
        "validation_checks": {
            "code_file_correspondence": "pass",
            "symbol_correspondence": "pass",
            "topology_correspondence": "pass",
        },
        "candidate_bound_evidence": {
            "contradictions": {"observed": []},
            "evidence_coverage": {
                "physical_identity": {"state": "available"},
                "static_topology": {"state": "available"},
                "runtime_observation": {"state": "unknown"},
            },
            "source_provenance": {
                "source_objects": {
                    node_id: {
                        "state": "available",
                        "node_id": node_id,
                        "source_file": file_path,
                        "source_range": line_range,
                        "source_currentness": "matches_indexed_source",
                        "current_source_sha256": digest,
                        "indexed_source_sha256": digest,
                    },
                },
            },
        },
    })
    return target


class ProjectionPresentationTests(unittest.TestCase):
    def test_nested_workspace_copy_role_requires_descendant_workspace_marker(self):
        from integrations.pecs_service_facade import _is_nested_workspace_copy

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "source.py").write_text("def selected(): pass\n", encoding="utf-8")
            child = root / "nested"
            (child / ".pecs").mkdir(parents=True)
            child_file = child / "source.py"
            child_file.write_text("def selected(): pass\n", encoding="utf-8")
            self.assertFalse(_is_nested_workspace_copy(root, root / "source.py"))
            self.assertTrue(_is_nested_workspace_copy(root, child_file))
            self.assertFalse(_is_nested_workspace_copy(child, child_file))
            self.assertFalse(_is_nested_workspace_copy(root, root.parent / "outside.py"))


    def render(self, projection: dict) -> str:
        return ProjectionHardener.render_detailed_projection(projection)

    def test_integrity_pass_marks_hash_cited_runtime_target_current(self) -> None:
        target = {
            "integrity": "pass",
            "source_sha256": "a" * 64,
            "source_pointer": {"source_sha256": "a" * 64},
        }
        evidence = _compact_candidate_evidence(target, "runtime_targets")
        self.assertEqual(evidence["physical_identity"], "verified_current")

    def test_failed_or_missing_integrity_does_not_claim_runtime_target_current(self) -> None:
        target = {
            "integrity": "fail",
            "source_sha256": "a" * 64,
            "source_pointer": {"source_sha256": "a" * 64},
        }
        self.assertEqual(
            _compact_candidate_evidence(target, "runtime_targets")["physical_identity"],
            "available",
        )
        target.pop("source_sha256")
        target["source_pointer"] = {}
        self.assertEqual(
            _compact_candidate_evidence(target, "runtime_targets")["physical_identity"],
            "unknown",
        )

    def test_file_only_candidate_does_not_claim_a_resolved_method(self) -> None:
        text = self.render(_projection())
        self.assertIn("file-level only", text)
        self.assertIn("method/function is not resolved", text)
        self.assertIn("PECS does not decide which locality is correct", text)
        self.assertNotIn("likely active locality", text)
        self.assertNotIn("Confidence: High", text)

    def test_competing_candidates_keep_independent_evidence_and_input_order(self) -> None:
        projection = _projection()
        second = deepcopy(projection["runtime_targets"][0])
        second.update(
            {
                "file": "src/other.py",
                "probable_file": "src/other.py",
                "probable_class": "Other",
                "probable_method": "refresh",
                "node_id": "PECS_ID:src.other.Other.refresh",
                "authority_type": "neighbor",
                "relevance_score": 0.91,
            }
        )
        second["candidate_bound_evidence"] = {
            "matched_query_terms": ["refresh"],
            "clusters": [
                {
                    "cluster_id": "refresh-cluster",
                    "contributions": [
                        {
                            "source": "call-graph",
                            "matched_query_terms": ["refresh"],
                        }
                    ],
                }
            ],
        }
        projection["runtime_targets"].append(second)

        text = self.render(projection)
        self.assertLess(text.index("File: src/panel.py"), text.index("File: src/other.py"))
        self.assertIn("Structural query relevance (not probability): 0.123456", text)
        self.assertIn("Structural query relevance (not probability): 0.91", text)
        self.assertIn("source=static-symbol-index", text)
        self.assertIn("Code object: Other.refresh", text)
        self.assertIn("source=call-graph; matched_query_terms=refresh", text)
        self.assertIn("Static relationship (contains): src.panel -> Panel", text)

    def test_scores_are_not_thresholded_and_support_directions_are_explicit(self) -> None:
        text = self.render(_projection())
        self.assertIn("lower support calls for corroboration, not automatic rejection", text)
        self.assertIn("higher support still requires source verification", text)
        self.assertNotIn("high confidence", text.lower())
        self.assertNotIn("low confidence", text.lower())

    def test_action_relevance_requires_exact_edit_and_user_acceptance(self) -> None:
        def source_candidate(node_id: str, method: str, score: int, *, accepted: bool) -> dict:
            followups = ([{
                "association_type": "temporal_edit_followup_same_subject",
                "identity": "exact_candidate_path_symbol_and_current_source_revision",
                "reported_outcome": "user_reported_acceptance",
                "matched_action_concepts": ["add"],
                "edit_event_id": "edit-7",
                "episode_id": "episode-8",
                "implementation_causality": "not_established",
            }] if accepted else [])
            return {
                "candidate_id": node_id,
                "node_id": node_id,
                "file": "src/notes.py",
                "probable_file": "src/notes.py",
                "probable_class": "Notes",
                "probable_method": method,
                "symbol_name": method,
                "node_type": "function",
                "line_range": {"start": 10, "end": 20},
                "source_pointer": {
                    "file": "src/notes.py",
                    "line_range": {"start": 10, "end": 20},
                    "source_sha256": "a" * 64,
                },
                "evidence_score": {"value": score, "sources": {}},
                "matched_query_terms": ["annotation", "add"],
                "candidate_bound_evidence": {
                    "matched_query_terms": ["annotation", "add"],
                    "historical_evidence": {
                        "state": "inferred_available",
                        "inferred_episode_associations": followups,
                    },
                },
            }

        projection = {
            "canonical_query": {
                "issue": "In the Notes module, find the function that adds an annotation."
            },
            "source_candidates": [
                source_candidate("PECS_SOURCE_ID:plain", "add_note", 9, accepted=False),
                source_candidate("PECS_SOURCE_ID:accepted", "add_annotation", 2, accepted=True),
            ],
            "locality_assessment": {"acceptance_state": "not_established"},
        }
        text = ProjectionHardener.render_locality_card(projection)
        self.assertLess(text.index("add_annotation"), text.index("add_note"))
        self.assertIn("score 2 (comparative)", text)
        self.assertIn("score 9 (comparative)", text)
        self.assertIn("user-reported acceptance", text)
        self.assertIn("causality unproven", text)

    def test_language_only_action_link_does_not_upgrade_candidate_order(self) -> None:
        def candidate(node_id: str, method: str, score: int, association_type: str) -> dict:
            association = {
                "association_type": association_type,
                "identity": "not_established",
                "reported_outcome": "user_reported_acceptance",
                "matched_action_concepts": ["add"],
                "episode_id": "episode-1",
                "source_pointers": [{"thread_id": "thread-1", "message_id": "message-1"}],
            }
            return {
                "candidate_id": node_id,
                "node_id": node_id,
                "file": "src/notes.py",
                "probable_file": "src/notes.py",
                "probable_class": "Notes",
                "probable_method": method,
                "symbol_name": method,
                "node_type": "function",
                "line_range": {"start": 10, "end": 20},
                "source_pointer": {"file": "src/notes.py", "line_range": {"start": 10, "end": 20}, "source_sha256": "a" * 64},
                "evidence_score": {"value": score, "sources": {}},
                "matched_query_terms": ["annotation", "add"],
                "candidate_bound_evidence": {
                    "matched_query_terms": ["annotation", "add"],
                    "historical_evidence": {
                        "inferred_episode_associations": [association]
                    },
                },
            }

        projection = {
            "canonical_query": {"issue": "In the Notes module, find the function that adds an annotation."},
            "source_candidates": [
                candidate("PECS_SOURCE_ID:language", "language_match", 2, "inferred_language_match"),
                candidate("PECS_SOURCE_ID:score", "score_match", 9, "reported_code_reference"),
            ],
        }
        text = ProjectionHardener.render_locality_card(projection)
        self.assertLess(text.index("score_match"), text.index("language_match"))
        self.assertIn("outcome episode-level and unattributed", text)

    def test_rejected_exact_action_followup_is_history_not_positive_rank_support(self) -> None:
        def candidate(node_id: str, method: str, score: int, outcome: str | None) -> dict:
            associations = []
            if outcome:
                associations.append({
                    "association_type": "temporal_edit_followup_same_subject",
                    "identity": "exact_candidate_path_symbol_and_current_source_revision",
                    "reported_outcome": outcome,
                    "matched_action_concepts": ["add"],
                    "edit_event_id": "edit-9",
                    "episode_id": "episode-10",
                })
            return {
                "candidate_id": node_id,
                "node_id": node_id,
                "file": "src/notes.py",
                "probable_file": "src/notes.py",
                "probable_class": "Notes",
                "probable_method": method,
                "symbol_name": method,
                "node_type": "function",
                "line_range": {"start": 10, "end": 20},
                "source_pointer": {"file": "src/notes.py", "line_range": {"start": 10, "end": 20}, "source_sha256": "a" * 64},
                "evidence_score": {"value": score, "sources": {}},
                "matched_query_terms": ["annotation", "add"],
                "candidate_bound_evidence": {
                    "matched_query_terms": ["annotation", "add"],
                    "historical_evidence": {"inferred_episode_associations": associations},
                },
            }

        projection = {
            "canonical_query": {"issue": "In the Notes module, find the function that adds an annotation."},
            "source_candidates": [
                candidate("accepted", "accepted_action", 2, "user_reported_acceptance"),
                candidate("rejected", "rejected_action", 8, "user_reported_regression"),
                candidate("score", "score_only", 9, None),
            ],
        }
        text = ProjectionHardener.render_locality_card(projection)
        self.assertLess(text.index("accepted_action"), text.index("score_only"))
        self.assertLess(text.index("score_only"), text.index("rejected_action"))
        self.assertIn("user-reported regression", text)

    def test_conflicting_action_followup_requires_same_revision_action_and_cited_user(self) -> None:
        def association(outcome: str, revision: str, action: str = "add", *, cited: bool = True) -> dict:
            item = {
                "association_type": "temporal_edit_followup_same_subject",
                "identity": "exact_candidate_path_symbol_and_current_source_revision",
                "reported_outcome": outcome,
                "matched_action_concepts": [action],
                "after_sha256": revision,
            }
            if cited:
                item["source_pointers"] = [{"role": "user", "message_id": "message-1"}]
            return item

        accepted = association("user_reported_acceptance", "a" * 64)
        same_action_regression = association("user_reported_regression", "a" * 64)
        self.assertFalse(has_unconflicted_accepted_action_followup(
            [accepted, same_action_regression], {"add"}
        ))
        self.assertTrue(has_unconflicted_accepted_action_followup(
            [accepted, association("user_reported_regression", "b" * 64)], {"add"}
        ))
        self.assertTrue(has_unconflicted_accepted_action_followup(
            [accepted, association("user_reported_rejection", "a" * 64, "remove")], {"add"}
        ))
        self.assertTrue(has_unconflicted_accepted_action_followup(
            [accepted, association("user_reported_regression", "a" * 64, cited=False)], {"add"}
        ))
        self.assertFalse(has_unconflicted_accepted_action_followup(
            [same_action_regression], {"add"}
        ))

    def test_exact_symbol_precedes_broader_query_overlap_without_score_change(self) -> None:
        def candidate(node_id: str, method: str, score: int, exact: bool) -> dict:
            return {
                "candidate_id": node_id,
                "node_id": node_id,
                "file": "src/navigation.py",
                "probable_file": "src/navigation.py",
                "probable_class": "Navigation",
                "probable_method": method,
                "symbol_name": method,
                "node_type": "function",
                "exact_symbol_match": exact,
                "line_range": {"start": 10, "end": 20},
                "source_pointer": {"file": "src/navigation.py", "line_range": {"start": 10, "end": 20}, "source_sha256": "a" * 64},
                "evidence_score": {"value": score, "sources": {}},
                "matched_query_terms": ["HighlightNavigationRail"],
            }

        projection = {
            "canonical_query": {"issue": "HighlightNavigationRail"},
            "source_candidates": [
                candidate("broad", "render_navigation", 9, False),
                candidate("exact", "HighlightNavigationRail", 2, True),
            ],
        }
        text = ProjectionHardener.render_locality_card(projection)
        self.assertLess(
            text.index("1. advisory candidate: src/navigation.py -> Navigation.HighlightNavigationRail"),
            text.index("2. advisory candidate: src/navigation.py -> Navigation.render_navigation"),
        )
        self.assertIn("score 2 (comparative)", text)
        self.assertIn("score 9 (comparative)", text)

    def test_missing_optional_evidence_is_reported_as_missing(self) -> None:
        projection = _projection()
        projection["runtime_targets"][0].pop("optional_authority")
        projection["runtime_targets"][0]["candidate_bound_evidence"].pop(
            "unavailable_evidence"
        )
        projection.pop("conversation_history_coverage")

        text = self.render(projection)
        self.assertIn("Runtime evidence status: not supplied", text)
        self.assertIn("Candidate-bound historical evidence status: not supplied", text)
        self.assertIn("No workspace conversation-history evidence was supplied", text)

    def test_stale_history_is_separate_from_candidate_confirmation(self) -> None:
        text = self.render(_projection())
        self.assertIn("source state: stale", text)
        self.assertIn("separate from candidate-bound evidence", text)
        self.assertNotIn("current code location is confirmed", text)

    def test_candidate_evidence_is_rendered_with_provenance_and_no_outcome_precedence(self) -> None:
        projection = _projection()
        evidence = projection["runtime_targets"][0]["candidate_bound_evidence"]
        evidence["runtime_evidence"] = {
            "state": "confirmed",
            "records": [{
                "state": "confirmed",
                "candidate_node_id": "PECS_ID:src.panel",
                "domain": "application_runtime",
                "observation_source": "application_observer",
                "observation_id": "runtime-1",
                "workspace_root": "/workspace",
                "observed_at": "2026-01-01T00:00:00+00:00",
                "valid_until": "2026-01-01T00:10:00+00:00",
                "source_sha256": "current-sha",
                "source_pointer": {
                    "artifact": ".pecs/continuity/active_topology.json",
                    "artifact_sha256": "artifact-sha",
                },
            }],
        }
        evidence["runtime_activation_context"] = {
            "state": "available",
            "application_runtime_confirmation": "not_established",
            "records": [{
                "event": "signal_slot_activation",
                "source": "PECS_ID:src.panel",
                "target": "PECS_ID:src.viewer",
                "runtime_zone": "viewer_pipeline",
                "timestamp": 100,
                "application_runtime_confirmation": "not_established",
                "source_pointer": {
                    "artifact": ".pecs/runtime_activation.jsonl",
                    "artifact_sha256": "activation-sha",
                    "line": 4,
                },
            }],
        }
        evidence["historical_evidence"] = {
            "state": "available",
            "records": [
                {
                    "role": "user",
                    "source": "codex",
                    "thread_id": "thread-1",
                    "message_id": "message-1",
                    "source_reported_outcome": "accepted",
                    "code_revision_state": "current",
                    "source_code_sha256": "source-sha",
                    "current_source_sha256": "source-sha",
                    "independent_verification": "not_established",
                    "source_pointer": {
                        "artifact": ".pecs/continuity/conversation_history_index.json",
                        "text_sha256": "text-sha-1",
                    },
                },
                {
                    "role": "assistant",
                    "source": "copilot",
                    "thread_id": "thread-2",
                    "message_id": "message-2",
                    "source_reported_outcome": "rejected",
                    "code_revision_state": "stale",
                    "independent_verification": "not_established",
                    "source_pointer": {
                        "artifact": ".pecs/continuity/conversation_history_index.json",
                        "text_sha256": "text-sha-2",
                    },
                },
            ],
        }
        text = self.render(projection)
        self.assertIn("Candidate-bound runtime observation", text)
        self.assertIn("artifact_sha256=artifact-sha", text)
        self.assertIn("workspace_root=/workspace", text)
        self.assertIn("not application-runtime confirmation", text)
        self.assertIn("event=signal_slot_activation", text)
        self.assertIn("artifact_sha256=activation-sha", text)
        self.assertIn("Source-reported candidate history (not independent validation)", text)
        self.assertIn("source_code_sha256=source-sha", text)
        self.assertIn("text_sha256=text-sha-1", text)
        self.assertIn("Contradictory source-reported outcomes: accepted, rejected", text)
        self.assertIn("no precedence is inferred", text)
        self.assertNotIn("accepted locality", text.lower())

    def test_integrity_failure_is_not_rendered_as_acceptance_or_rejection(self) -> None:
        text = self.render(_projection())
        self.assertIn("Source correspondence integrity: fail", text)
        self.assertIn("integrity result, not an engineering decision", text)
        self.assertIn("does not accept or reject an engineering change", text)

    def test_episode_and_chain_payloads_are_bounded_after_full_chain_traversal(self) -> None:
        episodes = [
            {
                "episode_id": f"episode-{index}",
                "thread_id": "thread-1",
                "subject": "shared revision attempt",
                "reaction_attribution": {
                    "state": "embedded_material_unattributed",
                    "basis": "leading_markdown_or_report_boundary",
                },
                "candidate_binding": {
                    "object_ids": ["PECS_ID:src.panel"],
                    "object_revisions": [("PECS_ID:src.panel", "sha256:abc")],
                },
                "events": [{
                    "role": "user",
                    "message_id": f"message-{index}",
                    "event_id": f"event-{index}",
                    "source_pointer": {"thread_id": "thread-1", "message_id": f"message-{index}"},
                    "source_object_ids": ["PECS_ID:src.panel"],
                    "source_hashes": {"PECS_ID:src.panel": "sha256:abc"},
                    "text": "raw conversation body" * 100,
                }],
            }
            for index in range(10)
        ]
        from integrations.conversation_event_chain import build_episode_chain

        full_chain = build_episode_chain(episodes)
        compact_chain = PECSLiteRuntimeAdapter._compact_episode_chain(full_chain)
        compact_episodes = PECSLiteRuntimeAdapter._compact_conversation_episode_evidence(
            {"episodes": episodes, "episode_candidate_count": len(episodes)}, []
        )

        self.assertEqual(full_chain["episode_ids"], [item["episode_id"] for item in episodes])
        self.assertEqual(compact_chain["full_episode_count"], 10)
        self.assertEqual(compact_chain["full_edge_count"], 45)
        self.assertEqual(compact_chain["total_relevant_episodes_traversed"], 10)
        self.assertEqual(compact_chain["total_episode_pairs_traversed"], 45)
        self.assertEqual(compact_chain["total_edges_traversed"], 45)
        self.assertEqual(compact_chain["returned_episode_count"], 8)
        self.assertEqual(compact_chain["returned_edge_count"], 16)
        self.assertTrue(compact_chain["traversal_completed_before_bounded_rendering"])
        self.assertTrue(compact_chain["truncated"])
        self.assertEqual(len(compact_chain["episode_ids"]), 8)
        self.assertTrue(compact_chain["edges"][0]["source_events"][0]["from"][0]["source_pointer"]["message_id"])
        self.assertTrue(compact_chain["edges"][0]["source_events"][0]["to"][0]["source_pointer"]["message_id"])
        self.assertEqual(compact_episodes["full_episode_candidate_count"], 10)
        self.assertTrue(compact_episodes["episodes_truncated"])
        self.assertNotIn("text", compact_episodes["episodes"][0])
        self.assertEqual(
            compact_episodes["episodes"][0]["reaction_attribution"]["state"],
            "embedded_material_unattributed",
        )

    def test_history_and_candidate_evidence_keep_citations_without_bodies(self) -> None:
        history = {
            "events": [{
                "thread_id": "thread-1",
                "turn_id": "turn-1",
                "message_id": "message-1",
                "event_id": "event-1",
                "text": "private full transcript" * 100,
            }]
        }
        compact_history = PECSLiteRuntimeAdapter._compact_history_lookup(history)
        candidate = {
            "candidate_bound_path": "source-backed",
            "matched_query_terms": ["refresh"],
            "clusters": [{"cluster_id": "cluster-1", "cluster_correlation_score": 0.02,
                          "contributions": [{"description": "verbose"}]}],
            "historical_evidence": {
                "state": "available",
                "inferred_episode_association_state": "inferred_available",
                "inferred_episode_association_count": 1,
                "inferred_episode_associations_truncated": False,
                "association_note": "Language-based link; causality not established.",
                "records": [{"thread_id": "thread-1", "message_id": "message-1",
                             "text": "not present in ordinary response"}],
                "episodes": [{
                    "episode_id": "episode-1",
                    "source_pointers": [{"message_id": "message-1", "role": "user"}],
                    "reaction_attribution": {
                        "state": "embedded_material_unattributed",
                        "basis": "leading_markdown_or_report_boundary",
                    },
                    "causality_assessment": {
                        "reported_outcome": "rejection",
                        "claim_status": "source_reported_not_independently_verified",
                        "independent_verification": "not_established",
                    },
                    "reaction_signals": [{
                        "type": "rejection",
                        "basis": "explicit_user_text_pattern",
                        "source_reported": True,
                        "independent_verification": "not_established",
                        "raw_text": "keep this out",
                    }],
                }],
                "inferred_episode_associations": [{
                    "episode_id": "episode-inferred",
                    "association_type": "inferred_language_match",
                    "association_state": "inferred_uncertain",
                    "matched_candidate_anchors": ["annotation", "pdf"],
                    "matched_query_anchors": ["annotation", "pdf"],
                    "source_pointers": [{
                        "thread_id": "thread-1", "turn_id": "turn-1",
                        "message_id": "message-2", "text_sha256": "c" * 64,
                    }],
                    "identity": "not_established",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                    "uncertainty": "Language inference only.",
                    "raw_text": "omit this",
                }],
            },
            "runtime_evidence": {"state": "unknown", "verbose_payload": "x" * 10000},
        }
        compact_candidate = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(
            candidate, "PECS_ID:src.panel"
        )

        self.assertNotIn("text", compact_history["events"][0])
        self.assertEqual(compact_history["events"][0]["detail_ref"]["message_id"], "message-1")
        self.assertNotIn("text", compact_candidate["historical_evidence"]["records"][0])
        self.assertNotIn("verbose_payload", compact_candidate["runtime_evidence"])
        self.assertEqual(
            compact_candidate["historical_evidence"]["episodes"][0]["reaction_signals"][0]["type"],
            "rejection",
        )
        self.assertEqual(
            compact_candidate["historical_evidence"]["episodes"][0]["reaction_attribution"]["state"],
            "embedded_material_unattributed",
        )
        self.assertNotIn(
            "raw_text",
            compact_candidate["historical_evidence"]["episodes"][0]["reaction_signals"][0],
        )
        self.assertEqual(
            compact_candidate["historical_evidence"]["episodes"][0]
            ["causality_assessment"]["independent_verification"],
            "not_established",
        )
        inferred = compact_candidate["historical_evidence"]["inferred_episode_associations"]
        self.assertEqual(inferred[0]["association_type"], "inferred_language_match")
        self.assertEqual(inferred[0]["source_pointers"][0]["message_id"], "message-2")
        self.assertEqual(inferred[0]["implementation_causality"], "not_established")
        self.assertNotIn("raw_text", inferred[0])
        self.assertEqual(
            compact_candidate["historical_evidence"]["inferred_episode_association_count"], 1
        )
        self.assertLess(len(json.dumps(compact_candidate)), len(json.dumps(candidate)) // 2)

    def test_episode_summary_exposes_inferred_candidate_link_as_uncertain(self) -> None:
        target = {
            "node_id": "node-pdf-annotation",
            "candidate_bound_evidence": {
                "historical_evidence": {
                    "episodes": [],
                    "inferred_episode_associations": [{
                        "episode_id": "episode-inferred",
                        "association_type": "inferred_language_match",
                        "association_state": "inferred_uncertain",
                        "matched_candidate_anchors": ["pdf", "annotation"],
                        "matched_query_anchors": ["annotation"],
                        "source_pointers": [{
                            "thread_id": "thread-1", "turn_id": "turn-1",
                            "message_id": "message-1", "text_sha256": "d" * 64,
                        }],
                        "uncertainty": "Language inference only.",
                    }],
                },
            },
        }
        compact = PECSLiteRuntimeAdapter._compact_conversation_episode_evidence(
            {"episodes": [{
                "episode_id": "episode-inferred",
                "thread_id": "thread-1",
                "events": [{
                    "role": "user",
                    "source_pointer": {
                        "thread_id": "thread-1", "turn_id": "turn-1",
                        "message_id": "message-1", "text_sha256": "d" * 64,
                    },
                }],
                "candidate_binding": {"state": "unbound", "object_ids": []},
                "causality_assessment": {
                    "state": "user_reported_acceptance",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                },
            }]}, [target],
        )
        episode = compact["episodes"][0]
        self.assertEqual(episode["candidate_binding"]["state"], "unbound")
        self.assertEqual(episode["candidate_associations"][0]["candidate_node_id"],
                         "node-pdf-annotation")
        self.assertEqual(episode["candidate_associations"][0]["association_type"],
                         "inferred_language_match")
        self.assertNotIn("source_pointers", episode["candidate_associations"][0])
        self.assertEqual(
            episode["causality_assessment"]["implementation_causality"],
            "not_established",
        )

    def test_insufficient_locality_preserves_candidates_with_explicit_uncertainty(self) -> None:
        projection = _projection()
        projection["locality_assessment"] = {
            "state": "insufficient_locality",
            "best_relevance_score": 0.024,
            "threshold": 0.70,
        }

        PECSLiteRuntimeAdapter._suppress_insufficient_locality(projection)

        self.assertEqual(len(projection["runtime_targets"]), 1)
        self.assertEqual(projection["secondary_neighbors"], [])
        self.assertEqual(projection["suppressed_candidate_count"], 1)
        self.assertIn("no current-source-backed candidate", projection["human_readable_projection"])
        self.assertIn("remain available in structured evidence", projection["human_readable_projection"])
        self.assertEqual(len(projection["canonical_response_snapshot"]["runtime_targets"]), 1)

    def test_low_relevance_current_source_target_is_advisory_with_drilldown(self) -> None:
        target = _current_source_target(
            "app/ocr_engine.py",
            "PECS_ID:app.ocr_engine.OcrEngine.extract_table",
            "a" * 64,
        )
        projection = {
            "runtime_targets": [target],
            "advisory_localities": [],
            "locality_assessment": {
                "state": "insufficient_locality",
                "best_relevance_score": 0.02,
                "threshold": 0.70,
            },
            "projection_provenance": {
                "locality_index.json": {},
                "topology_compact.json": {},
            },
        }

        PECSLiteRuntimeAdapter._suppress_insufficient_locality(projection)
        card = ProjectionHardener.render_locality_card(projection)

        self.assertEqual(projection["suppressed_candidate_count"], 0)
        self.assertIn("advisory candidate:", card)
        self.assertIn(
            "app/ocr_engine.py:2-5 -> OcrEngine.extract_table",
            card,
        )
        self.assertIn("detail handle candidate 1", card)
        self.assertIn("score unavailable (comparative)", card)
        self.assertNotIn("0.02", card)
        self.assertNotIn("LOW-CONFIDENCE", card)
        self.assertNotIn("No locality or edit target is recommended", card)

        detail = ProjectionHardener.render_detailed_projection(projection)
        self.assertIn(target["node_id"], detail)

    def test_card_compacts_evidence_lanes_and_surfaces_unbound_history(self) -> None:
        target = _current_source_target(
            "app/ocr_engine.py",
            "PECS_ID:app.ocr_engine.OcrEngine.extract_table",
            "c" * 64,
        )
        target["evidence_score"] = {
            "value": 8,
            "matched_terms": ["opencv", "grid", "extraction"],
            "sources": {
                "physical_identity": {"state": "supported"},
                "static_topology": {
                    "state": "supported",
                    "citations": [{"artifact": ".pecs/locality_index.json"}],
                },
                "runtime_observation": {"state": "unknown"},
                "recent_locality_access": {
                    "state": "supported",
                    "citations": [{"signal": "ide_active_range"}],
                },
                "recent_edit": {
                    "state": "supported",
                    "citations": [{
                        "artifact": "filesystem_mtime",
                        "age_days": 2,
                    }],
                },
                "engineering_history": {"state": "unknown"},
                "independent_outcome": {"state": "not_established"},
            },
        }
        projection = {
            "runtime_targets": [target],
            "advisory_localities": [],
            "locality_assessment": {
                "state": "candidate",
                "acceptance_state": "not_established",
            },
            "projection_provenance": {"locality_index.json": {}},
            "conversation_episode_evidence": {
                "episodes_truncated": True,
                "episodes": [{
                    "episode_id": "conv-unbound-1",
                    "candidate_binding": {"state": "unbound", "object_ids": []},
                    "causality_assessment": {
                        "state": "user_reported_regression",
                        "implementation_causality": "not_established",
                    },
                }],
            },
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertIn("topology locality_index.json", card)
        self.assertIn("runtime unknown", card)
        self.assertIn("access ide_active_range access", card)
        self.assertIn("edit mtime 2d file-only", card)
        self.assertIn("history unknown", card)
        self.assertIn("outcome unverified", card)
        self.assertIn("Related history: 1 retrieved episode(s)", card)
        self.assertIn("conv-unbound-1", card)
        self.assertIn("causality not established", card)
        self.assertNotIn("user reported regression", card)

        target["evidence_score"]["sources"]["recent_edit"] = {
            "state": "supported",
            "citations": [{
                "artifact": ".pecs/continuity/edit_journal.jsonl",
                "event_id": "edit-1234567890",
                "age_days": 8.14,
                "scope": "candidate_symbol",
                "before_sha256": None,
            }],
        }
        event_card = ProjectionHardener.render_locality_card(projection)
        self.assertIn(
            "edit symbol event edit-123 8.14d (baseline unavailable)",
            event_card,
        )

    def test_five_candidate_card_stays_within_readable_projection_budget(self) -> None:
        paths = [
            "auto_toc_camlt.py",
            "Beta 2 backup 20261113/Aurg.py",
            "Beta 2 backup 20261113/3VoR.py",
            "Beta 2 backup 20261113/SBVP.py",
            "Aurg.py",
        ]
        targets = []
        source_candidates = []
        for index, path in enumerate(paths):
            digest = f"{index + 1:x}" * 64
            node_id = f"PECS_ID:{index}.extract_grid"
            score = {
                "value": 8,
                "matched_terms": ["opencv", "grid", "extraction"],
                "sources": {
                    "physical_identity": {"state": "supported"},
                    "static_topology": {
                        "state": "supported" if index == 0 else "unknown",
                        "citations": ([{"artifact": ".pecs/locality_index.json"}]
                                      if index == 0 else []),
                    },
                    "runtime_observation": {"state": "unknown"},
                    "recent_locality_access": {"state": "unknown"},
                    "recent_edit": {
                        "state": "supported" if index == 0 else "unknown",
                        "citations": ([{
                            "artifact": "filesystem_mtime",
                            "age_days": 28.11,
                        }] if index == 0 else []),
                    },
                    "engineering_history": {"state": "unknown"},
                    "independent_outcome": {"state": "not_established"},
                },
            }
            source_pointer = {
                "file": path,
                "line_range": {"start": 100 + index, "end": 130 + index},
                "source_sha256": digest,
                "node_id": node_id,
            }
            if index == 0:
                target = _current_source_target(path, node_id, digest)
                target["evidence_score"] = score
                target["source_pointer"] = source_pointer
                targets.append(target)
            else:
                source_candidates.append({
                    "candidate_id": node_id,
                    "node_id": node_id,
                    "candidate_kind": "current_source",
                    "file": path,
                    "probable_class": "GraphicalTableDetector",
                    "probable_method": "extract_grid",
                    "symbol_name": "GraphicalTableDetector.extract_grid",
                    "line_range": source_pointer["line_range"],
                    "source_sha256": digest,
                    "source_pointer": source_pointer,
                    "matched_query_terms": ["opencv", "grid", "extraction"],
                    "evidence_score": score,
                    "integrity": "pass",
                    "candidate_bound_evidence": {
                        "evidence_coverage": {
                            "physical_identity": {"state": "available"},
                        },
                    },
                })

        card = ProjectionHardener.render_locality_card({
            "canonical_query": {"issue": "OpenCV grid extraction"},
            "runtime_targets": targets,
            "source_candidates": source_candidates,
            "advisory_localities": [],
            "locality_assessment": {
                "state": "candidate",
                "acceptance_state": "not_established",
            },
            "projection_provenance": {"locality_index.json": {}},
        })

        self.assertLessEqual(len(card.encode("utf-8")), 2800)
        for path in paths:
            self.assertIn(path, card)
        self.assertIn("mtime 28.11d file-only", card)
        self.assertIn("runtime unknown", card)
        self.assertIn("Unknown is not negative", card)

    def test_unverified_low_relevance_candidates_are_withheld_from_card(self) -> None:
        digest = "b" * 64
        valid = _current_source_target(
            "app/current.py", "PECS_ID:app.current.Current.run", digest
        )
        missing = _current_source_target(
            "app/missing.py", "PECS_ID:app.missing.Missing.run", digest
        )
        missing["candidate_bound_evidence"].pop("source_provenance")
        stale = _current_source_target(
            "app/stale.py", "PECS_ID:app.stale.Stale.run", digest
        )
        stale["candidate_bound_evidence"]["source_provenance"]["source_objects"][
            stale["node_id"]
        ]["current_source_sha256"] = "c" * 64
        contradictory = _current_source_target(
            "app/contradictory.py",
            "PECS_ID:app.contradictory.Contradictory.run",
            digest,
        )
        contradictory["validation_checks"]["topology_correspondence"] = "fail"
        contradictory["candidate_bound_evidence"]["contradictions"]["observed"] = [
            {"kind": "topology_workspace_mismatch"}
        ]
        invalid = _current_source_target(
            "app/invalid.py", "PECS_ID:app.invalid.Invalid.run", digest
        )
        invalid["integrity"] = "fail"
        projection = {
            "runtime_targets": [valid, missing, stale, contradictory, invalid],
            "locality_assessment": {"state": "insufficient_locality"},
        }

        PECSLiteRuntimeAdapter._suppress_insufficient_locality(projection)
        card = ProjectionHardener.render_locality_card(projection)

        self.assertEqual(projection["suppressed_candidate_count"], 4)
        self.assertIn("app/current.py", card)
        for file_path in (
            "app/missing.py",
            "app/stale.py",
            "app/contradictory.py",
            "app/invalid.py",
        ):
            self.assertNotIn(file_path, card)
        self.assertIn("4 candidate(s) withheld", card)
        self.assertEqual(len(projection["runtime_targets"]), 5)
        detail = ProjectionHardener.render_detailed_projection(projection)
        for file_path in (
            "app/missing.py",
            "app/stale.py",
            "app/contradictory.py",
            "app/invalid.py",
        ):
            self.assertIn(file_path, detail)

    def test_compact_source_only_card_does_not_repeat_locality_warning(self) -> None:
        card = "Rank=0.0/0.7 insufficient_locality"
        projection = {
            "locality_assessment": {"state": "insufficient_locality"},
            "runtime_targets": [],
            "source_candidates": [{}, {}, {}],
            "human_readable_projection": card,
        }

        PECSLiteRuntimeAdapter._suppress_insufficient_locality(projection)

        self.assertEqual(projection["human_readable_projection"], card)
        self.assertEqual(projection["suppressed_candidate_count"], 0)

    def test_card_cites_and_labels_advisory_locality(self) -> None:
        projection = {
            "runtime_targets": [],
            "advisory_localities": [{
                "file": "app/highlight_rail.py",
                "probable_class": "HighlightRail",
                "probable_method": "reposition",
                "line_range": {"start": 2, "end": 3},
                "relevance_score": 0.123,
                "authority_type": "advisory",
                "source_pointer": {
                    "file": "app/highlight_rail.py",
                    "line_range": {"start": 2, "end": 3},
                    "source_sha256": "deadbeef",
                },
            }],
            "locality_assessment": {"state": "insufficient_locality"},
        }

        card = ProjectionHardener.render_locality_card(projection)

        self.assertIn("advisory candidate:", card)
        self.assertIn(
            "app/highlight_rail.py:2-3 -> HighlightRail.reposition", card
        )

    def test_query_pipeline_diagnostics_use_persisted_drill_down_reference(self) -> None:
        detail_ref = {
            "source": "forensic_diagnostic",
            "path": ".pecs/logs/forensic_query_consultations.jsonl",
            "request_id": "request-1",
            "field": "query_pipeline",
        }
        source = {
            "query_terms": ["refresh"],
            "selected_edges": {"edge-1": {"source_id": "a", "target_id": "b"}},
            "selection_metadata": {
                "selection_mode": "correlation_result_clusters",
                "debug_blob": "x" * 5000,
                "clusters": [{"cluster_id": str(index)} for index in range(20)],
            },
        }

        compact = PECSLiteRuntimeAdapter._compact_query_pipeline(source, detail_ref)

        self.assertEqual(compact["selected_edges"]["edge-1"]["source_id"], "a")
        self.assertEqual(
            compact["selection_metadata"]["selection_mode"],
            "correlation_result_clusters",
        )
        self.assertEqual(
            compact["selection_metadata"]["debug_blob"],
            {"character_count": 5000, "truncated": True},
        )
        self.assertEqual(compact["selection_metadata"]["clusters"]["item_count"], 20)
        self.assertEqual(compact["selection_metadata"]["detail_ref"], detail_ref)
        self.assertEqual(source["selection_metadata"]["debug_blob"], "x" * 5000)
        no_write_projection = PECSLiteRuntimeAdapter._compact_query_pipeline(source)
        self.assertEqual(
            no_write_projection["selection_metadata"],
            source["selection_metadata"],
        )

    def test_validation_diagnostics_keep_bounded_failures_and_drill_down(self) -> None:
        detail_ref = {
            "source": "forensic_diagnostic",
            "path": ".pecs/logs/forensic_query_consultations.jsonl",
            "request_id": "request-1",
            "field": "validation",
        }
        source = {
            "status": "failed",
            "integrity_failures": [
                {"file": f"src/{index}.py", "node_id": f"node-{index}",
                 "integrity": "fail", "reason": "source mismatch" * 20}
                for index in range(12)
            ],
        }

        compact = PECSLiteRuntimeAdapter._compact_consumer_validation(
            source, detail_ref,
        )

        self.assertEqual(compact["status"], "failed")
        self.assertEqual(compact["integrity_failure_count"], 12)
        self.assertTrue(compact["integrity_failures_truncated"])
        self.assertEqual(len(compact["integrity_failures"]), 8)
        self.assertEqual(compact["integrity_failures_detail_ref"], detail_ref)
        self.assertEqual(len(source["integrity_failures"]), 12)
        no_write_validation = PECSLiteRuntimeAdapter._compact_consumer_validation(source)
        self.assertEqual(len(no_write_validation["integrity_failures"]), 12)

    def test_safe_adapter_adds_presentation_without_changing_structured_snapshot(self) -> None:
        projection = _projection()
        expected_snapshot = deepcopy(projection["canonical_response_snapshot"])
        for index, item in enumerate(expected_snapshot["runtime_targets"]):
            if isinstance(item.pop("candidate_bound_evidence", None), dict):
                item["candidate_bound_evidence_ref"] = {
                    "collection": "runtime_targets",
                    "target_node_id": item.get("node_id", ""),
                    "field": "candidate_bound_evidence",
                    "target_index": index,
                }
        base_projection = deepcopy(projection)
        controller = SimpleNamespace(execute=lambda **_: projection)
        history_adapter = SimpleNamespace(
            conversation_history_index=build_index([
                {"event_type": "conversation_turn", "event_id": "attempt",
                 "thread_id": "thread-1", "turn_id": "turn-1", "message_id": "ai-1",
                 "role": "assistant", "source": "test-reader",
                 "title": "Panel refresh investigation",
                 "message": "I changed the panel refresh behavior.", "ts": 1.0,
                 "source_complete": True, "source_turn_count": 2},
                {"event_type": "conversation_turn", "event_id": "reaction",
                 "thread_id": "thread-1", "turn_id": "turn-2", "message_id": "user-1",
                 "reply_to_message_id": "ai-1", "role": "user", "source": "test-reader",
                 "title": "Panel refresh investigation",
                 "message": "The panel refresh is broken again; it worked earlier.", "ts": 2.0,
                 "source_complete": True, "source_turn_count": 2,
                 "correlation": {"object_ids": ["PECS_ID:src.panel"]}},
            ]),
            conversation_history_lookup=lambda **_: {
                "source_state": "absent",
                "indexed_thread_count": 0,
                "indexed_message_count": 0,
            },
            edit_journal_lookup=lambda: {
                "schema": "pecs.edit_journal_lookup.v1",
                "source_state": "available",
                "events": [{
                    "event_id": "edit-1",
                    "timestamp": 1.5,
                    "path": "src/panel.py",
                    "source_pointer": {
                        "journal": ".pecs/continuity/edit_journal.jsonl",
                        "event_id": "edit-1",
                    },
                }],
                "event_count": 1,
                "total_event_count": 1,
            },
            candidate_history_evidence_by_node=lambda candidates, query, limit: {
                "PECS_ID:src.panel": {
                    "state": "available",
                    "reason": "explicit candidate object correlation found",
                    "total_record_count": 1,
                    "truncated": False,
                    "records": [{
                        "role": "user",
                        "source": "copilot",
                        "thread_id": "thread-1",
                        "message_id": "message-1",
                        "text_sha256": "text-sha",
                        "source_reported_outcome": "observed",
                        "code_revision_state": "current",
                        "independent_verification": "not_established",
                        "source_pointer": {"artifact": ".pecs/continuity/conversation_history_index.json"},
                    }],
                }
            },
            locality_access_evidence_by_node=lambda candidates: {},
            candidate_edit_recency_by_node=lambda candidates, events: {},
        )

        with patch(
            "integrations.pecs_context_validation.ProjectionRecoveryController",
            return_value=controller,
        ):
            with patch(
                "integrations.pecs_pro_query_adapter.PECSProQueryAdapter",
                return_value=history_adapter,
            ):
                with patch(
                    "integrations.pecs_context_validation.ProjectionEvidence",
                    return_value=SimpleNamespace(
                        runtime_evidence_for_target=lambda target, source_hash: {
                            "state": "unknown",
                            "reason": "no candidate-bound runtime observation is available",
                            "records": [],
                        },
                        runtime_activation_context_for_target=lambda target: {
                            "state": "unknown",
                            "reason": "no exact candidate anchor appears in the bounded log",
                            "records": [],
                        },
                    ),
                ):
                    with patch(
                        "integrations.pecs_lite_runtime_adapter.append_consultation_record"
                    ):
                        result = PECSLiteRuntimeAdapter.build_projection_safe(
                            workspace_root=".",
                            query="panel refresh",
                            request_id="presentation-test",
                        )
                        controller.execute = lambda **_: deepcopy(base_projection)
                        history_adapter.edit_journal_lookup = lambda: {
                            "schema": "pecs.edit_journal_lookup.v1",
                            "source_state": "journal_missing",
                            "events": [],
                            "event_count": 0,
                        }
                        missing_journal_result = (
                            PECSLiteRuntimeAdapter.build_projection_safe(
                                workspace_root=".",
                                query="panel refresh",
                                request_id="presentation-missing-journal-test",
                            )
                        )

        self.assertIsInstance(result["human_readable_projection"], str)
        snapshot_target = result["canonical_response_snapshot"]["runtime_targets"][0]
        target_evidence = result["runtime_targets"][0]["candidate_bound_evidence"]
        self.assertNotIn("candidate_bound_evidence", snapshot_target)
        self.assertEqual(snapshot_target["candidate_bound_evidence_ref"], {
            "collection": "runtime_targets",
            "target_node_id": "PECS_ID:src.panel",
            "field": "candidate_bound_evidence",
            "target_index": 0,
        })
        self.assertEqual(target_evidence["runtime_evidence"]["state"], "unknown")
        self.assertEqual(target_evidence["historical_evidence"]["state"], "available")
        linked_episodes = target_evidence["historical_evidence"]["episodes"]
        self.assertEqual(len(linked_episodes), 1)
        self.assertEqual(linked_episodes[0]["causality_assessment"]["state"],
                         "user_reported_regression")
        self.assertEqual(linked_episodes[0]["causality_assessment"]["implementation_causality"],
                         "not_established")
        self.assertEqual(linked_episodes[0]["source_pointers"][0]["message_id"], "ai-1")
        self.assertIn("user reported regression", result["human_readable_projection"])
        self.assertIn("unverified", result["human_readable_projection"])
        self.assertIn("details remain in structured evidence", result["human_readable_projection"])
        self.assertNotIn("edits=1 temporal", result["human_readable_projection"])
        self.assertNotIn("citations: episodes ", result["human_readable_projection"])
        self.assertNotIn("timing=correlation_only", result["human_readable_projection"])
        self.assertIn(
            "details remain in structured evidence",
            missing_journal_result["human_readable_projection"],
        )
        self.assertNotIn(
            "journal_missing",
            missing_journal_result["human_readable_projection"],
        )
        canonical_without_additions = deepcopy(result["canonical_response_snapshot"])
        self.assertEqual(canonical_without_additions, expected_snapshot)
        self.assertEqual(result["runtime_targets"], projection["runtime_targets"])
        self.assertEqual(result["runtime_targets"][0]["relevance_score"], 0.123456)


    def test_exact_source_and_runtime_locality_render_once(self):
        from integrations.pecs_lite_projection_hardener import ProjectionHardener

        pointer = {
            "file": "app/notes_panel.py",
            "line_range": {"start": 10, "end": 14},
            "source_sha256": "a" * 64,
            "node_id": "source-id",
        }
        source_candidate = {
            "candidate_id": "source-id", "node_id": "source-id",
            "candidate_kind": "current_source", "source_match_type": "query_term_overlap",
            "file": "app/notes_panel.py", "probable_class": "NotesPanel",
            "probable_method": "add_annotation", "symbol_name": "NotesPanel.add_annotation",
            "line_range": {"start": 10, "end": 14}, "source_sha256": "a" * 64,
            "source_pointer": pointer, "matched_query_terms": ["notes", "annotation"],
            "evidence_score": {"value": 3, "matched_terms": ["notes", "annotation"],
                                "supporting_sources": ["physical_identity"]},
        }
        runtime_target = {
            "node_id": "PECS_ID:app.notes_panel.NotesPanel.add_annotation",
            "file": "app/notes_panel.py", "probable_file": "app/notes_panel.py",
            "probable_class": "NotesPanel", "probable_method": "add_annotation",
            "line_range": {"start": 10, "end": 14}, "source_sha256": "a" * 64,
            "projection_source_sha256": "a" * 64, "integrity": "pass",
            "authority_type": "advisory", "acceptance_state": "not_established",
            "relevance_score": 0.02, "evidence_score": {
                "value": 4, "matched_terms": ["notes", "annotation"],
                "supporting_sources": ["physical_identity", "static_topology"],
            },
            "candidate_bound_evidence": {
                "candidate_node_id": "PECS_ID:app.notes_panel.NotesPanel.add_annotation",
                "evidence_coverage": {
                    "physical_identity": {"state": "available"},
                    "static_topology": {"state": "available"},
                    "runtime_observation": {"state": "unknown"},
                    "historical_evidence": {"state": "unknown"},
                },
                "source_provenance": {"source_objects": {
                    "PECS_ID:app.notes_panel.NotesPanel.add_annotation": {
                        "current_source_sha256": "a" * 64,
                        "source_range": {"start": 10, "end": 14},
                        "source_currentness": "matches_indexed_source",
                    },
                }},
            },
        }
        card = ProjectionHardener.generate_operational_guidance({
            "canonical_query": {"issue": "notes annotation"},
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            "source_candidates": [source_candidate],
            "runtime_targets": [runtime_target],
            "projection_provenance": {"locality_index.json": {"sha256": "x"}},
        })
        self.assertEqual(card.count("NotesPanel.add_annotation"), 1)
        self.assertIn("1. advisory candidate:", card)
        self.assertNotIn("2.", card)
        self.assertIn("score 4 (comparative)", card)

    def test_callable_action_card_omits_class_only_match(self):
        class_target = {
            "node_id": "PECS_ID:Qt.notes_drag_bridge.AnnotationTableDragFilter",
            "file": "Qt/notes_drag_bridge.py", "probable_file": "Qt/notes_drag_bridge.py",
            "probable_class": "AnnotationTableDragFilter", "probable_method": "",
            "node_type": "class", "line_range": {"start": 252, "end": 309},
            "relevance_score": 0.3,
            "evidence_score": {"value": 4, "matched_terms": ["annotation", "notes"]},
        }
        method_target = {
            "node_id": "PECS_ID:Qt.notes.NotesPanel.add_annotation",
            "file": "Qt/notes.py", "probable_file": "Qt/notes.py",
            "probable_class": "NotesPanel", "probable_method": "add_annotation",
            "node_type": "method", "line_range": {"start": 30, "end": 36},
            "relevance_score": 0.3,
            "evidence_score": {"value": 4, "matched_terms": ["annotation", "notes"]},
        }
        card = ProjectionHardener.generate_operational_guidance({
            "canonical_query": {"issue": "find the function that adds an annotation"},
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            "runtime_targets": [class_target, method_target],
        })
        self.assertIn("NotesPanel.add_annotation", card)
        self.assertNotIn("AnnotationTableDragFilter", card)

    def test_adapter_error_is_presented_as_no_recommendation(self) -> None:
        def fail(**_: object) -> dict:
            raise RuntimeError("validation unavailable")

        controller = SimpleNamespace(execute=fail)
        with patch(
            "integrations.pecs_context_validation.ProjectionRecoveryController",
            return_value=controller,
        ):
            with patch(
                "integrations.pecs_lite_runtime_adapter.append_consultation_record"
            ):
                result = PECSLiteRuntimeAdapter.build_projection_safe(
                    workspace_root=".",
                    query="panel refresh",
                    request_id="presentation-error-test",
                )

        self.assertIn("validation unavailable", result["error"])
        self.assertIn("No locality or edit target is recommended", result["human_readable_projection"])

    def test_cli_and_mcp_keep_the_same_additive_presentation(self) -> None:
        import workspace_bridge_cli
        from integrations.pecs_service_facade import PECSServiceFacade

        response = _projection()
        candidate_evidence = response["runtime_targets"][0]["candidate_bound_evidence"]
        candidate_evidence["registry_context"] = {
            "state": "available",
            "membership_state": "matched",
            "registry_provenance": {"registry_hash": "registry-hash"},
            "entries": [{
                "entry_id": "feature:PECS_ID:src.panel",
                "entry_type": "feature",
                "classification": "user_facing",
                "root_node_id": "PECS_ID:src.panel",
                "entry_summary": {"public_ui_registration": True},
            }],
        }
        candidate_evidence["source_provenance"] = {
            "graph_build_id": "graph-build",
            "graph_hash": "graph-hash",
            "source_objects": {
                "PECS_ID:src.panel": {
                    "node_id": "PECS_ID:src.panel",
                    "source_file": "src/panel.py",
                    "source_range": {"start": 4, "end": 18},
                    "source_currentness": "matches_indexed_source",
                    "current_source_sha256": "code-hash",
                },
            },
            "artifacts": [{
                "artifact": ".pecs/locality_index.json",
                "state": "available",
                "artifact_sha256": "artifact-hash",
            }],
        }
        contribution = candidate_evidence["clusters"][0]["contributions"][0]
        contribution["node_id"] = "PECS_ID:src.panel"
        contribution["candidate_source_ref"] = "PECS_ID:src.panel"
        contribution["evidence_artifacts"] = [{
            "artifact": ".pecs/locality_index.json",
            "artifact_sha256": "artifact-hash",
        }]
        candidate_evidence["runtime_evidence"] = {
            "state": "other_candidate",
            "candidate_node_id": "PECS_ID:src.panel",
            "records": [],
        }
        candidate_evidence["runtime_activation_context"] = {
            "state": "available",
            "application_runtime_confirmation": "not_established",
            "records": [],
        }
        candidate_evidence["historical_evidence"] = {
            "state": "available",
            "records": [{
                "candidate_node_id": "PECS_ID:src.panel",
                "role": "user",
                "source": "copilot",
                "thread_id": "thread-1",
                "turn_id": "turn-1",
                "message_id": "message-1",
                "text_sha256": "history-sha",
                "matched_query_terms": ["panel", "refresh"],
                "query_match": True,
                "source_reported_outcome": "observed",
                "code_revision_state": "current",
                "source_code_sha256": "source-sha",
                "independent_verification": "not_established",
                "source_pointer": {
                    "artifact": ".pecs/continuity/conversation_history_index.json",
                    "thread_id": "thread-1",
                    "message_id": "message-1",
                    "text_sha256": "history-sha",
                },
            }],
        }
        response["human_readable_projection"] = self.render(response)
        with tempfile.TemporaryDirectory() as workspace:
            args = SimpleNamespace(
                workspace_root=workspace,
                query="panel refresh",
                source="test",
                profile="medium",
                model_name="",
                model_source="",
                context_window=0,
                model_size="medium",
                provider="",
                local_vs_frontier="unknown",
                reasoning_capability_class="unknown",
                output="",
                full_response=True,
            )
            stdout = StringIO()
            with patch(
                "integrations.consumer_integration_core.run_external_consultations",
                return_value=deepcopy(response),
            ):
                with redirect_stdout(stdout):
                    workspace_bridge_cli._cmd_consult(args)
                cli_response = json.loads(stdout.getvalue())

            class FakeAdapter:
                @staticmethod
                def build_projection_safe(**_: object) -> dict:
                    return deepcopy(response)

            facade = PECSServiceFacade(workspace)
            with patch.object(facade, "_resolve_adapter", return_value=FakeAdapter):
                mcp_response = facade.consult("panel refresh")

        self.assertEqual(
            cli_response["human_readable_projection"],
            mcp_response["human_readable_projection"],
        )
        self.assertEqual(cli_response["runtime_targets"], mcp_response["runtime_targets"])
        self.assertEqual(
            cli_response["runtime_targets"][0]["candidate_bound_evidence"]["historical_evidence"],
            mcp_response["runtime_targets"][0]["candidate_bound_evidence"]["historical_evidence"],
        )
        self.assertEqual(
            cli_response["runtime_targets"][0]["candidate_bound_evidence"]["registry_context"],
            mcp_response["runtime_targets"][0]["candidate_bound_evidence"]["registry_context"],
        )
        self.assertIn("Registry context (non-ranking", cli_response["human_readable_projection"])
        self.assertIn("Candidate source: src/panel.py", cli_response["human_readable_projection"])
        self.assertIn("artifact hashes, not source hashes", cli_response["human_readable_projection"])
        self.assertEqual(
            cli_response["runtime_targets"][0]["candidate_bound_evidence"]["runtime_evidence"]["state"],
            "other_candidate",
        )
        self.assertEqual(
            cli_response["runtime_targets"][0]["candidate_bound_evidence"]["runtime_activation_context"]["state"],
            "available",
        )
        self.assertIn("projection_id", mcp_response)


class OverflowRoutePresentationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.card = {
            "query": "Locate static callers.",
            "human_readable_projection": "x" * 2801,
            "candidates": [
                {
                    "candidate_id": candidate_id,
                    "symbol": symbol,
                    "score": score,
                    "source": {
                        "absolute_path": "/workspace/reader.py",
                        "range": {"start": start, "end": start + 9},
                    },
                }
                for candidate_id, symbol, score, start in (
                    ("first", "read_grid", 9.0, 10),
                    ("second", "scan_grid", 8.0, 30),
                )
            ],
            "candidate_coverage": {"omitted": 0},
            "candidate_routes": {
                candidate_id: [
                    {
                        "nodes": [{"symbol": "open_page"}, {"symbol": "target"}],
                        "edges": [{"callsite": f"/workspace/dialog.py:{line}"}],
                    }
                    for line in callsites
                ]
                for candidate_id, callsites in (
                    ("first", (101, 102, 103)),
                    ("second", (201,)),
                    ("unbound", (301,)),
                )
            },
        }

    def render(self, limit: int) -> str:
        from integrations.consumer_output_v3 import locality_card_v3_text

        with patch("integrations.consumer_output_v3.MAX_LOCALITY_CARD_V3_BYTES", limit):
            text = locality_card_v3_text(self.card)
        self.assertLessEqual(len(text.encode("utf-8")), limit)
        self.assertIn("wired shown=2", text)
        self.assertLess(text.index("read_grid; score=9.0"), text.index("scan_grid; score=8.0"))
        self.assertNotIn("dialog.py:301", text)
        return text

    def test_overflow_gives_both_displayed_candidates_a_route_before_extras(self) -> None:
        text = self.render(1140)

        self.assertEqual(text.count("-->|static callsite "), 2)
        self.assertIn("dialog.py:101", text)
        self.assertIn("dialog.py:201", text)
        self.assertNotIn("dialog.py:102", text)
        self.assertNotIn("dialog.py:103", text)
        self.assertIn("Static callsite routes omitted=2; no retained handle for paging.", text)
        self.assertEqual(text.count("```"), 2)

    def test_tight_overflow_budget_discloses_all_omitted_routes(self) -> None:
        text = self.render(970)

        self.assertIn("Static callsite routes omitted=4; no retained handle for paging.", text)
        self.assertNotIn("retrieve by projection_id", text)
        self.assertNotIn("dialog.py:", text)
        self.assertNotIn("```mermaid", text)


if __name__ == "__main__":
    unittest.main()
