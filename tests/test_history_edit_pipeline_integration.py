"""Synthetic end-to-end coverage for sourced history/edit continuity."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from append_ai_chat_history import import_conversation_bundle
from integrations.conversation_episodes import build_conversation_episodes
from integrations.conversation_event_chain import attach_edit_events, build_episode_chain
from integrations.consumer_output_v3 import (
    compact_locality_card_v3_for_mcp,
    locality_card_v3_text,
)
from integrations.edit_journal import (
    append_edit_event,
    build_edit_event,
    historical_locality_hints_by_candidate,
)
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
from scripts.export_workspace_continuity import export_workspace_continuity


class HistoryEditPipelineIntegrationTests(unittest.TestCase):
    candidate_id = "PECS_ID:app.notes_panel.NotesPanel.refresh_notes"
    source_path = "app/notes_panel.py"
    qualname = "NotesPanel.refresh_notes"

    before = (
        "class NotesPanel:\n"
        "    def refresh_notes(self):\n"
        "        return []\n"
    )
    after = (
        "class NotesPanel:\n"
        "    # retain outline while refreshing\n"
        "    def refresh_notes(self):\n"
        "        return []\n"
    )

    def _bundle(self, old_hash: str, new_hash: str, *, marker: bool = True,
                complete: bool = True) -> dict:
        marker_text = f"\n<!-- PECS_OBJECT_IDS: {self.candidate_id} -->" if marker else ""
        return {
            "schema": "pecs.conversation_export.v1",
            "threads": [{
                "source": "synthetic_exporter",
                "thread_id": "thread-notes-refresh",
                "title": "Notes refresh",
                "complete": complete,
                "turn_count": 2,
                "events": [
                    {
                        "turn_id": "turn-1", "message_id": "user-change",
                        "role": "user",
                        "text": "Please update NotesPanel.refresh_notes to retain the outline.",
                        "ts": 10,
                    },
                    {
                        "turn_id": "turn-1", "message_id": "assistant-edit",
                        "role": "assistant",
                        "text": "Updated the Notes refresh implementation." + marker_text,
                        "ts": 11,
                        "correlation": {
                            "source_hashes": {self.candidate_id: old_hash}
                            if marker else {},
                        },
                    },
                    {
                        "turn_id": "turn-2", "message_id": "user-reaction",
                        "role": "user",
                        "text": "It works now; the Notes refresh change fixed it.",
                        "ts": 20,
                    },
                    {
                        "turn_id": "turn-2", "message_id": "assistant-followup",
                        "role": "assistant",
                        "text": "The current implementation is present." + marker_text,
                        "ts": 21,
                        "correlation": {
                            "source_hashes": {self.candidate_id: new_hash}
                            if marker else {},
                        },
                    },
                ],
            }],
        }

    def _import_and_index(self, root: Path, bundle: dict) -> PECSProQueryAdapter:
        bundle_path = root / "conversation-export.json"
        bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
        imported = import_conversation_bundle(root, bundle_path)
        self.assertEqual(imported["imported"], 4)
        export_workspace_continuity(root)
        return PECSProQueryAdapter(root)

    def _wired_candidate(self, root: Path, source_hash: str) -> dict:
        caller_hash = hashlib.sha256(b"NotesPanel.refresh_notes caller").hexdigest()
        route = {
            "state": "available_static_possible_wiring",
            "route_direction": "source_to_candidate",
            "path_source_node_id": "notes-refresh-caller",
            "path_target_node_id": self.candidate_id,
            "node_ids": ["notes-refresh-caller", self.candidate_id],
            "nodes": [
                {
                    "node_id": "notes-refresh-caller",
                    "workspace_root": str(root),
                    "source_relative_path": self.source_path,
                    "source_range": {"start": 1, "end": 2},
                    "current_source_sha256": caller_hash,
                    "graph_source_sha256": caller_hash,
                    "source_currentness": "verified_current_graph_source",
                    "qualified_name": "NotesPanel.refresh_notes_entry",
                    "source_binding": {"state": "single_definition"},
                },
                {
                    "node_id": self.candidate_id,
                    "workspace_root": str(root),
                    "source_relative_path": self.source_path,
                    "source_range": {"start": 3, "end": 4},
                    "current_source_sha256": source_hash,
                    "graph_source_sha256": source_hash,
                    "source_currentness": "verified_current_graph_source",
                    "qualified_name": self.qualname,
                    "source_binding": {"state": "single_definition"},
                },
            ],
            "edges": [{
                "edge_id": "notes-refresh-call",
                "source_node_id": "notes-refresh-caller",
                "target_node_id": self.candidate_id,
                "edge_type": "method_call",
                "direction": "source_to_target",
                "callsite_line": 2,
                "metadata": {
                    "callsite_file": self.source_path,
                    "callsite_line": 2,
                },
            }],
        }
        source_object = {
            "workspace_root": str(root),
            "source_relative_path": self.source_path,
            "source_range": {"start": 3, "end": 4},
            "current_source_sha256": source_hash,
            "indexed_source_sha256": source_hash,
            "source_currentness": "matches_indexed_source",
            "source_binding": {
                "state": "same_scope_ast", "group_id": "notes-refresh",
                "definition_index": 1, "definition_count": 1,
                "evidence_basis": "same_scope_ast",
            },
        }
        return {
            "node_id": self.candidate_id,
            "candidate_id": self.candidate_id,
            "candidate_kind": "current_source",
            "file": self.source_path,
            "probable_file": self.source_path,
            "probable_class": "NotesPanel",
            "probable_method": "refresh_notes",
            "node_type": "method",
            "line_range": {"start": 3, "end": 4},
            "source_pointer": {
                "workspace_root": str(root), "file": self.source_path,
                "line_range": {"start": 3, "end": 4},
                "source_sha256": source_hash,
            },
            "integrity": "pass",
            "validation_checks": {"current_source_identity": "pass"},
            "evidence_score": {"value": 6, "matched_terms": ["notes", "refresh"]},
            "matched_query_terms": ["notes", "refresh"],
            "candidate_bound_evidence": {
                "matched_query_terms": ["notes", "refresh"],
                "source_provenance": {"source_objects": {self.candidate_id: source_object}},
                "candidate_wiring": {
                    "incoming_edge_fallback": {
                        "state": "available", "candidate_node_id": self.candidate_id,
                        "paths": [route],
                    },
                },
            },
        }

    def _find_episode(self, episodes: list[dict], message_id: str) -> dict:
        return next(
            episode for episode in episodes
            if any(
                event.get("source_pointer", {}).get("message_id") == message_id
                for event in episode.get("events", [])
            )
        )

    def test_import_edit_reaction_chain_and_v3_summary_keep_evidence_bounded(self):
        with tempfile.TemporaryDirectory(prefix="pecs-history-edit-e2e-") as tmp:
            root = Path(tmp).resolve()
            source = root / self.source_path
            source.parent.mkdir(parents=True)
            source.write_text(self.after, encoding="utf-8")
            edit = build_edit_event(
                self.source_path, self.before, self.after,
                observed_at="1970-01-01T00:00:15Z",
            )
            bundle = self._bundle(edit["before_sha256"], edit["after_sha256"])
            adapter = self._import_and_index(root, bundle)

            history = adapter.conversation_history_lookup(
                query="It works now Notes refresh change fixed it",
                limit=25, full_text=True,
            )
            self.assertEqual(history["source_state"], "ingested")
            indexed = adapter.conversation_history_index["threads"]["thread-notes-refresh"]
            self.assertTrue(indexed["complete"])
            self.assertEqual(indexed["message_count"], 4)
            user_message = next(
                row for row in history["events"]
                if row.get("message_id") == "user-reaction"
            )
            self.assertEqual(user_message["text"], "It works now; the Notes refresh change fixed it.")
            self.assertTrue(user_message.get("text_sha256") or user_message.get("sha256"))

            episode_evidence = build_conversation_episodes(
                adapter.conversation_history_index,
                query="NotesPanel refresh", limit=None,
            )
            before_episode = self._find_episode(episode_evidence["episodes"], "user-change")
            after_episode = self._find_episode(episode_evidence["episodes"], "user-reaction")
            self.assertEqual(before_episode["thread_coverage"], "complete")
            self.assertEqual(after_episode["thread_coverage"], "complete")
            self.assertIn(self.candidate_id, before_episode["candidate_binding"]["object_ids"])
            self.assertIn(self.candidate_id, after_episode["candidate_binding"]["object_ids"])
            self.assertEqual(
                after_episode["causality_assessment"]["state"],
                "user_reported_acceptance",
            )
            self.assertEqual(
                after_episode["causality_assessment"]["independent_verification"],
                "not_established",
            )

            journal_path = root / ".pecs" / "continuity" / "edit_journal.jsonl"
            append_edit_event(journal_path, edit)
            journal = adapter.edit_journal_lookup()
            self.assertEqual(journal["source_state"], "available")
            self.assertEqual(journal["events"][0]["before_sha256"], edit["before_sha256"])
            self.assertEqual(journal["events"][0]["after_sha256"], edit["after_sha256"])
            self.assertEqual(
                journal["events"][0]["range_transitions"][0]["qualname"],
                self.qualname,
            )
            attach_edit_events(episode_evidence, journal["events"])
            chain = build_episode_chain(
                episode_evidence["episodes"],
                edit_events=journal["events"],
                candidate_objects={self.candidate_id: {
                    "file": self.source_path, "qualname": self.qualname,
                }},
            )
            revision = next(
                edge for edge in chain["edges"]
                if edge["edge_type"] == "candidate_revision_transition_association"
            )
            self.assertEqual(revision["candidate_node_id"], self.candidate_id)
            self.assertEqual(revision["file"], self.source_path)
            self.assertEqual(revision["symbol"], self.qualname)
            self.assertEqual(revision["before_sha256"], edit["before_sha256"])
            self.assertEqual(revision["after_sha256"], edit["after_sha256"])
            self.assertEqual(revision["historical_range"], {"start_line": 2, "end_line": 3})
            self.assertEqual(revision["current_range"], {"start_line": 3, "end_line": 4})
            self.assertEqual(
                revision["revision_binding"], "both_episode_revisions_match_edit",
            )
            self.assertEqual(
                revision["association_method"],
                "exact_candidate_id_path_ast_qualname_and_edit_time",
            )
            self.assertEqual(revision["source_pointers"]["from_episode"]["message_id"], "user-change")
            self.assertEqual(revision["source_pointers"]["to_episode"]["message_id"], "user-reaction")
            self.assertEqual(
                revision["source_pointers"]["from_episode"]["text_sha256"],
                hashlib.sha256(
                    b"Please update NotesPanel.refresh_notes to retain the outline."
                ).hexdigest(),
            )
            self.assertEqual(
                revision["source_pointers"]["to_episode"]["text_sha256"],
                hashlib.sha256(
                    b"It works now; the Notes refresh change fixed it."
                ).hexdigest(),
            )
            self.assertEqual(revision["source_pointers"]["edit"]["event_id"], edit["event_id"])
            self.assertEqual(
                revision["source_pointers"]["edit"]["path"], self.source_path,
            )
            self.assertEqual(revision["causality"], "not_established")
            self.assertEqual(revision["acceptance"], "not_established")
            self.assertEqual(revision["outcome"], "not_established")

            candidate = self._wired_candidate(root, edit["after_sha256"])
            candidate.update({
                "symbol_name": self.qualname,
                "source_sha256": edit["after_sha256"],
            })
            range_hints = historical_locality_hints_by_candidate(
                root, [candidate], journal["events"],
            )
            candidate["historical_locality_hint"] = range_hints[self.candidate_id]
            projected_episodes = PECSLiteRuntimeAdapter._compact_conversation_episode_evidence(
                episode_evidence, [candidate], limit=8,
            )
            projected_episodes["episodes"] = [
                row for row in projected_episodes["episodes"]
                if row.get("episode_id") == after_episode["episode_id"]
            ]
            projected_episodes["returned_episode_count"] = len(
                projected_episodes["episodes"]
            )
            projected_episodes["full_episode_candidate_count"] = len(
                projected_episodes["episodes"]
            )
            # Match the response envelope fields produced by the runtime adapter;
            # keep the full event bodies available only through history lookup.
            projected_episodes["source_state"] = "ingested"
            projected_episodes["candidate_linkage"] = "explicit_marker"
            ordinary = {
                "canonical_query": {"issue": "NotesPanel refresh"},
                "workspace_root": str(root),
                "workspace_evidence_scope": {
                    "source_workspace": str(root), "source_role": "parent_workspace",
                },
                "locality_assessment": {
                    "state": "candidate", "acceptance_state": "not_established",
                    "authority": "advisory", "threshold": 0.7,
                },
                "source_candidates": [candidate],
                "conversation_episode_evidence": projected_episodes,
                "conversation_event_chain": chain,
                "conversation_history_coverage": {
                    "source_state": "ingested", "indexed_thread_count": 1,
                    "indexed_message_count": 4,
                    "thread_coverage_summary": {
                        "complete_threads": 1, "partial_threads": 0,
                    },
                },
            }
            wire = compact_locality_card_v3_for_mcp(
                ordinary, projection_id="synthetic-projection", workspace_root=str(root)
            )
            text = locality_card_v3_text(wire)
            # This synthetic card has no retained MCP session, so the exact
            # candidate ID must not be advertised as a usable selector.
            self.assertNotIn(self.candidate_id, text)
            self.assertIn("detail unavailable", text)
            self.assertIn(str(source), text)
            self.assertIn("3-4", text)
            self.assertIn("Prior range hint: 2-3", text)
            self.assertIn(edit["event_id"], text)
            self.assertIn("current range above is live-verified", text)
            self.assertIn("user-reaction", text)
            self.assertIn("acceptance_report", text)
            self.assertIn("coverage=complete", text)
            self.assertIn("cause unverified", text)
            self.assertIn("pecs_projection", text)
            self.assertIn(
                hashlib.sha256(
                    b"It works now; the Notes refresh change fixed it."
                ).hexdigest(),
                text,
            )

    def test_unmarked_partial_history_and_temporal_only_edits_do_not_gain_candidate_links(self):
        with tempfile.TemporaryDirectory(prefix="pecs-history-edit-negative-") as tmp:
            root = Path(tmp).resolve()
            edit = build_edit_event(
                self.source_path, self.before, self.after,
                observed_at="1970-01-01T00:00:15Z",
            )
            adapter = self._import_and_index(
                root,
                self._bundle(edit["before_sha256"], edit["after_sha256"],
                             marker=False, complete=False),
            )
            partial = adapter.conversation_history_index["threads"]["thread-notes-refresh"]
            self.assertFalse(partial["complete"])
            episodes = build_conversation_episodes(
                adapter.conversation_history_index, query="NotesPanel refresh", limit=None,
            )
            reaction = self._find_episode(episodes["episodes"], "user-reaction")
            self.assertEqual(reaction["thread_coverage"], "partial")
            self.assertEqual(reaction["candidate_binding"]["state"], "unbound")

            journal_path = root / ".pecs" / "continuity" / "edit_journal.jsonl"
            append_edit_event(journal_path, edit)
            journal = adapter.edit_journal_lookup()["events"]
            attach_edit_events(episodes, journal)
            chain = build_episode_chain(
                episodes["episodes"], edit_events=journal,
                candidate_objects={self.candidate_id: {
                    "file": self.source_path, "qualname": self.qualname,
                }},
            )
            self.assertFalse(any(
                edge.get("edge_type") == "candidate_revision_transition_association"
                for edge in chain["edges"]
            ))
            self.assertTrue(any(
                edge.get("edge_type") == "temporal_edit_association"
                and edge.get("identity") == "not_established"
                and edge.get("causality") == "not_established"
                for edge in chain["edges"]
            ))

    def test_unmarked_complete_history_remains_unbound(self):
        with tempfile.TemporaryDirectory(prefix="pecs-history-marker-absent-") as tmp:
            root = Path(tmp).resolve()
            edit = build_edit_event(
                self.source_path, self.before, self.after,
                observed_at="1970-01-01T00:00:15Z",
            )
            adapter = self._import_and_index(
                root,
                self._bundle(edit["before_sha256"], edit["after_sha256"], marker=False),
            )
            episodes = build_conversation_episodes(
                adapter.conversation_history_index, query="NotesPanel refresh", limit=None,
            )
            self.assertTrue(
                adapter.conversation_history_index["threads"]["thread-notes-refresh"]["complete"]
            )
            self.assertEqual(
                self._find_episode(episodes["episodes"], "user-reaction")
                ["candidate_binding"]["state"],
                "unbound",
            )
            chain = build_episode_chain(
                episodes["episodes"], edit_events=[edit],
                candidate_objects={self.candidate_id: {
                    "file": self.source_path, "qualname": self.qualname,
                }},
            )
            self.assertFalse(any(
                edge.get("edge_type") == "candidate_revision_transition_association"
                for edge in chain["edges"]
            ))

    def test_revision_link_rejects_first_seen_hash_mismatch_and_ambiguous_symbol(self):
        old_hash = hashlib.sha256(self.before.encode()).hexdigest()
        new_hash = hashlib.sha256(self.after.encode()).hexdigest()
        events = []
        for message_id, timestamp, source_hash in (
            ("earlier", 10, old_hash), ("later", 20, new_hash),
        ):
            events.append({
                "episode_id": message_id,
                "subject": "NotesPanel refresh",
                "candidate_binding": {
                    "object_ids": [self.candidate_id],
                    "object_revisions": [(self.candidate_id, source_hash)],
                },
                "events": [{
                    "role": "user", "timestamp": timestamp,
                    "source_pointer": {
                        "thread_id": "synthetic", "message_id": message_id,
                    },
                    "source_object_ids": [self.candidate_id],
                    "source_hashes": {self.candidate_id: source_hash},
                }],
            })

        def has_revision_link(edit: dict) -> bool:
            chain = build_episode_chain(
                events, edit_events=[edit],
                candidate_objects={self.candidate_id: {
                    "file": self.source_path, "qualname": self.qualname,
                }},
            )
            return any(
                edge.get("edge_type") == "candidate_revision_transition_association"
                for edge in chain["edges"]
            )

        first_seen = build_edit_event(
            self.source_path, None, self.after,
            observed_at="1970-01-01T00:00:15Z",
        )
        self.assertIsNone(first_seen["before_sha256"])
        self.assertFalse(has_revision_link(first_seen))

        mismatched = build_edit_event(
            self.source_path, self.before, self.after,
            observed_at="1970-01-01T00:00:15Z",
        )
        events[0]["candidate_binding"]["object_revisions"] = [
            (self.candidate_id, "0" * 64),
        ]
        events[0]["events"][0]["source_hashes"] = {
            self.candidate_id: "0" * 64,
        }
        self.assertFalse(has_revision_link(mismatched))
        events[0]["candidate_binding"]["object_revisions"] = [
            (self.candidate_id, old_hash),
        ]
        events[0]["events"][0]["source_hashes"] = {self.candidate_id: old_hash}

        ambiguous_after = (
            "class NotesPanel:\n"
            "    def refresh_notes(self):\n"
            "        return []\n"
            "    def refresh_notes(self):\n"
            "        return ['second']\n"
        )
        ambiguous = build_edit_event(
            self.source_path, self.before, ambiguous_after,
            observed_at="1970-01-01T00:00:15Z",
        )
        ambiguous["after_sha256"] = new_hash
        ambiguous["range_transitions"] = []
        self.assertFalse(has_revision_link(ambiguous))


if __name__ == "__main__":
    unittest.main()
