import json
import hashlib
import tempfile
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

from append_ai_chat_history import (
    _explicit_consumer_object_ids,
    append_history_event,
    import_conversation_bundle,
)
from integrations.conversation_history import (
    build_index,
    candidate_episode_associations_by_node,
    candidate_history_evidence_by_node,
    lookup_history,
)
from integrations.conversation_episodes import build_conversation_episodes
from integrations.conversation_event_chain import build_episode_chain
from scripts.export_workspace_continuity import export_workspace_continuity
from integrations.pecs_service_facade import PECSServiceFacade
from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


class ConversationHistoryAuditTests(unittest.TestCase):
    def test_nested_scope_history_context_is_request_scoped_and_snapshot_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "Auto-Toc"
            child = parent / "Beta 2"
            history_dir = parent / ".pecs" / "continuity"
            history_dir.mkdir(parents=True)
            (parent / ".pecs" / "ai_chat_history.json").write_text("[]", encoding="utf-8")
            (history_dir / "conversation_history_index.json").write_text(
                json.dumps(build_index([])), encoding="utf-8",
            )
            (child / ".pecs").mkdir(parents=True)
            query = "graphical table detection OpenCV grid extraction"
            context = {}
            facade = PECSServiceFacade(str(parent))
            before = {
                path: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (
                    parent / ".pecs" / "ai_chat_history.json",
                    history_dir / "conversation_history_index.json",
                )
            }
            scope = facade._workspace_evidence_scope(
                query, child, "nested_child", history_context_out=context,
            )
            self.assertEqual(
                scope["parent_history"]["source_state"], "no_conversations_ingested",
            )
            self.assertIsNotNone(
                PECSLiteRuntimeAdapter._validated_parent_history_context(
                    context, str(parent), query,
                )
            )
            self.assertEqual(context["episode_evidence"]["episodes"], [])
            self.assertEqual(
                context["artifact_read_status"][
                    ".pecs/continuity/conversation_history_index.json"
                ]["state"],
                "loaded",
            )
            for path, digest in before.items():
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
            self.assertIsNone(
                PECSLiteRuntimeAdapter._validated_parent_history_context(
                    context, str(parent), query + " changed",
                )
            )
            self.assertIsNone(
                PECSLiteRuntimeAdapter._validated_parent_history_context(
                    context, str(child), query,
                )
            )
            (parent / ".pecs" / "ai_chat_history.json").write_text(
                '[{"event_type":"chat_event","event_id":"new"}]',
                encoding="utf-8",
            )
            self.assertIsNone(
                PECSLiteRuntimeAdapter._validated_parent_history_context(
                    context, str(parent), query,
                )
            )
            self.assertEqual(
                hashlib.sha256(
                    (history_dir / "conversation_history_index.json").read_bytes()
                ).hexdigest(),
                before[history_dir / "conversation_history_index.json"],
            )

    def test_chat_progress_summaries_are_queryable_without_becoming_episodes_or_feedback(self):
        summary = "Repaired OpenCV table grid extraction by preserving row anchors during extraction."
        index = build_index([{
            "event_type": "chat_event", "event_id": "artifact-event-1",
            "source": "copilot", "workspace_root": "/workspace/Auto-Toc",
            "message": summary, "ts": 100.0,
            "correlation": {"object_ids": ["PECS_ID:unverified-summary-correlation"]},
        }])

        self.assertEqual(index["thread_count"], 0)
        self.assertEqual(index["message_count"], 0)
        self.assertEqual(index["progress_event_count"], 1)
        result = lookup_history(
            index, query="graphical table detection OpenCV grid extraction for table of contents pages",
        )
        self.assertEqual(len(result["progress_notes"]), 1)
        note = result["progress_notes"][0]
        self.assertEqual(note["event_id"], "artifact-event-1")
        self.assertEqual(note["candidate_binding"], "unbound")
        self.assertEqual(note["candidate_ids"], [])
        self.assertEqual(note["outcome"], "not_classified")
        self.assertEqual(note["implementation_causality"], "not_established")
        self.assertEqual(note["independent_verification"], "not_established")
        self.assertEqual(note["source_pointer"]["artifact"], ".pecs/ai_chat_history.json")
        self.assertEqual(
            note["source_pointer"]["pointer_basis"],
            "history_artifact_event_id_not_native_chat_message_id",
        )
        self.assertEqual(lookup_history(index, query="unrelated calendar billing")["progress_notes"], [])

    def test_adapter_merges_recent_progress_events_read_only_when_exported_index_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            continuity = root / ".pecs" / "continuity"
            continuity.mkdir(parents=True)
            (continuity / "conversation_history_index.json").write_text(json.dumps({
                "schema": "pecs.conversation_history.v1", "threads": {},
                "thread_count": 0, "message_count": 0,
            }))
            (root / ".pecs" / "ai_chat_history.json").write_text(json.dumps([{
                "event_type": "chat_event", "event_id": "recent-copilot-summary",
                "source": "copilot", "workspace_root": str(root),
                "message": "Updated PDF viewer navigation and scroll routing.",
                "ts": 200.0, "correlation": {"object_ids": []},
            }]))

            adapter = PECSProQueryAdapter(root)
            result = adapter.conversation_history_lookup(query="PDF viewer navigation scroll routing")

        self.assertEqual(result["progress_event_source_state"], "source_artifact_merged_read_only")
        self.assertEqual(result["progress_event_count"], 1)
        self.assertEqual(result["progress_notes"][0]["event_id"], "recent-copilot-summary")
        self.assertEqual(result["progress_notes"][0]["candidate_binding"], "unbound")
        self.assertEqual(result["progress_notes"][0]["outcome"], "not_classified")

    def test_history_audit_full_text_drilldown_keeps_progress_event_pointer(self):
        summary = (
            "STAGING-ALPHA records the workspace OCR missing-page queue update, "
            "including the exact implementation review and verification notes. "
        ).strip()
        summary = (summary * 8).strip()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pecs = root / ".pecs"
            pecs.mkdir()
            (pecs / "ai_chat_history.json").write_text(json.dumps([{
                "event_type": "chat_event",
                "event_id": "synthetic-progress-event-7",
                "source": "copilot",
                "workspace_root": str(root),
                "message": summary,
                "ts": 1.0,
            }]), encoding="utf-8")

            result = PECSServiceFacade(str(root)).history_audit(
                query="STAGING-ALPHA workspace OCR missing-page queue update",
                limit=2, full_text=True,
            )

        self.assertEqual(result["progress_event_count"], 1)
        self.assertEqual(result["progress_event_source_state"], "source_artifact_merged_read_only")
        self.assertEqual(len(result["progress_notes"]), 1)
        note = result["progress_notes"][0]
        self.assertEqual(note["summary"], summary)
        self.assertFalse(note["summary_truncated"])
        self.assertEqual(note["event_id"], "synthetic-progress-event-7")
        self.assertEqual(note["candidate_binding"], "unbound")
        self.assertEqual(note["outcome"], "not_classified")
        self.assertEqual(note["implementation_causality"], "not_established")
        self.assertEqual(note["independent_verification"], "not_established")
        self.assertEqual(note["source_pointer"]["event_id"], note["event_id"])
        self.assertEqual(
            note["source_pointer"]["text_sha256"],
            hashlib.sha256(summary.encode("utf-8")).hexdigest(),
        )

    def test_parent_history_recommendations_retain_acceptance_and_regression_reports(self):
        episodes = []
        events = []
        for episode_id, outcome, relevance, text in (
            ("accepted", "acceptance_report", 0.91, "The panel refresh works now."),
            ("regressed", "regression_report", 0.82, "The panel refresh broke again."),
        ):
            digest = hashlib.sha256(text.encode()).hexdigest()
            events.append({
                "role": "user", "turn_id": "turn-2", "message_id": f"message-{episode_id}",
                "text": text, "sha256": digest,
            })
            episodes.append({
                "episode_id": episode_id,
                "causality_assessment": {
                    "reported_outcome": outcome,
                    "independent_verification": "not_established",
                },
                "reaction_signals": [{"type": outcome, "source_reported": True}],
                "pairing": {"query_similarity": relevance, "basis": "explicit_reply_or_same_turn"},
                "candidate_binding": {"state": "unbound"},
                "events": [{"role": "user", "source_pointer": {
                    "thread_id": "thread-1", "turn_id": "turn-2",
                    "message_id": f"message-{episode_id}", "text_sha256": digest,
                }}],
            })
        with tempfile.TemporaryDirectory() as tmp:
            facade = PECSServiceFacade(tmp)
            with patch("integrations.pecs_pro_query_adapter.PECSProQueryAdapter") as adapter, patch(
                "integrations.conversation_episodes.build_conversation_episodes",
                return_value={"episodes": episodes},
            ):
                adapter.return_value.conversation_history_index = {"threads": {
                    "thread-1": {"events": events},
                }}
                result = facade._parent_history_decision_reports("Panel refresh")
        self.assertEqual({row["reported_outcome"] for row in result["reports"]}, {
            "acceptance_report", "regression_report",
        })
        self.assertTrue(all(row["independent_verification"] == "not_established" for row in result["reports"]))
        self.assertEqual({row["source_pointers"][0]["message_id"] for row in result["reports"]}, {
            "message-accepted", "message-regressed",
        })

    def test_episode_candidate_links_are_cited_inferences_not_exact_bindings(self):
        entries = [{
            "event_type": "conversation_turn", "event_id": f"event-{index}",
            "thread_id": "thread-annotation", "turn_id": "turn-1",
            "message_id": f"message-{index}", "role": role, "source": "copilot",
            "title": "PDF annotation to Notes", "message": text, "ts": float(index),
            "source_complete": True, "source_turn_count": 1, "correlation": {},
        } for index, (role, text) in enumerate((
            ("assistant", "I updated the PDF annotation drag-to-Notes path."),
            ("user", "I think the PDF annotation drag to Notes is probably working."),
        ))]
        index = build_index(entries)
        episodes = build_conversation_episodes(
            index, query="PDF annotation adds to Notes", limit=None,
        )["episodes"]
        candidate = {
            "node_id": "node-pdf-annotation", "file": "Qt/pdf_canvas_viewer.py",
            "probable_class": "PDFCanvasViewer",
            "probable_method": "add_selected_annotation_to_notes",
        }
        generic_candidate = {
            "node_id": "node-note-connection", "file": "Qt/notes/manager.py",
            "probable_class": "NotesFrameManager",
            "probable_method": "add_items_to_connection",
        }
        associations = candidate_episode_associations_by_node(
            index, [candidate, generic_candidate], episodes,
            query="PDF annotation adds to Notes",
        )
        result = associations[candidate["node_id"]]
        self.assertEqual(result["state"], "inferred_available")
        self.assertEqual(len(result["episodes"]), 1)
        association = result["episodes"][0]
        self.assertEqual(association["association_type"], "inferred_language_match")
        self.assertEqual(association["identity"], "not_established")
        self.assertEqual(association["implementation_causality"], "not_established")
        self.assertEqual(association["independent_verification"], "not_established")
        self.assertIn("annotation", association["matched_query_anchors"])
        self.assertTrue(association["source_pointers"])
        self.assertTrue(all(pointer.get("text_sha256") for pointer in association["source_pointers"]))
        self.assertEqual(association["reported_outcome"], "association_only")
        self.assertEqual(associations[generic_candidate["node_id"]]["episodes"], [])
        self.assertEqual(episodes[0]["candidate_binding"]["state"], "unbound")

    def test_explicit_chat_symbol_reference_is_reported_not_exact_edit_identity(self):
        entries = [{
            "event_type": "conversation_turn", "event_id": "event-1",
            "thread_id": "thread-1", "turn_id": "turn-1", "message_id": "message-0",
            "role": "user", "source": "codex", "title": "Annotation manager",
            "message": "Please add an annotation to Notes.",
            "ts": 1, "source_complete": True, "source_turn_count": 1,
            "correlation": {},
        }, {
            "event_type": "conversation_turn", "event_id": "event-2",
            "thread_id": "thread-1", "turn_id": "turn-1", "message_id": "message-1",
            "role": "assistant", "source": "codex", "title": "Annotation manager",
            "message": "I inspected AnnotationManager.add_annotation for the request.",
            "ts": 2, "source_complete": True, "source_turn_count": 1,
            "correlation": {},
        }]
        index = build_index(entries)
        episodes = build_conversation_episodes(index, query="annotation add", limit=None)["episodes"]
        candidate = {
            "node_id": "node-annotation", "file": "annotation_manager.py",
            "probable_class": "AnnotationManager", "probable_method": "add_annotation",
        }
        result = candidate_episode_associations_by_node(
            index, [candidate], episodes, query="annotation add",
        )[candidate["node_id"]]
        association = result["episodes"][0]
        self.assertEqual(association["association_type"], "reported_code_reference")
        self.assertIn("symbol", association["direct_reference_kinds"])
        self.assertEqual(association["identity"], "not_established")
        self.assertEqual(association["implementation_causality"], "not_established")

    def test_exact_daemon_edit_and_same_subject_user_followup_form_cited_chain(self):
        entries = [{
            "event_type": "conversation_turn", "event_id": f"event-{index}",
            "thread_id": "thread-annotation", "turn_id": f"turn-{index}",
            "message_id": f"message-{index}", "role": role, "source": "copilot",
            "title": "Annotation manager", "message": text, "ts": timestamp,
            "source_complete": True, "source_turn_count": 1, "correlation": {},
        } for index, (role, text, timestamp) in enumerate((
            ("user", "Please add an annotation to Notes.", 10),
            ("assistant", "I changed AnnotationManager.add_annotation.", 12),
            ("user", "The annotation still fails after that change.", 20),
            ("assistant", "I will inspect the regression.", 22),
        ))]
        index = build_index(entries)
        pointers = [
            {
                "artifact": ".pecs/continuity/conversation_history_index.json",
                "thread_id": "thread-annotation", "turn_id": f"turn-{i}",
                "message_id": f"message-{i}", "text_sha256": hashlib.sha256(
                    text.encode("utf-8")
                ).hexdigest(), "role": role,
            }
            for i, (role, text) in enumerate((
                ("user", "Please add an annotation to Notes."),
                ("assistant", "I changed AnnotationManager.add_annotation."),
                ("user", "The annotation still fails after that change."),
                ("assistant", "I will inspect the regression."),
            ))
        ]
        attempt = {
            "episode_id": "attempt", "thread_id": "thread-annotation",
            "events": [
                {"role": "user", "timestamp": 10, "source_pointer": pointers[0]},
                {"role": "assistant", "timestamp": 12, "source_pointer": pointers[1]},
            ],
            "temporally_associated_edits": [{
                "edit_event_id": "edit-annotation-1", "timestamp": 11,
                "path": "src/annotation_manager.py", "before_sha256": "before",
                "after_sha256": "after", "changed_symbols": [{
                    "qualname": "AnnotationManager.add_annotation",
                    "start_line": 5, "end_line": 12,
                }],
                "source_pointer": {
                    "journal": ".pecs/continuity/edit_journal.jsonl",
                    "revision_sha256": "after",
                },
                "drill_down": {"edit_event_id": "edit-annotation-1"},
            }],
        }
        feedback = {
            "episode_id": "feedback", "thread_id": "thread-annotation",
            "pairing": {
                "subject_transition": "same_subject_continuation",
                "subject_similarity_to_prior_user_turn": 0.82,
                "query_similarity": 0.71,
            },
            "reaction_attribution": {"state": "source_role_user"},
            "causality_assessment": {
                "state": "user_reported_regression",
                "implementation_causality": "not_established",
                "independent_verification": "not_established",
            },
            "events": [
                {"role": "user", "timestamp": 20, "source_pointer": pointers[2]},
                {"role": "assistant", "timestamp": 22, "source_pointer": pointers[3]},
            ],
        }
        candidate = {
            "node_id": "node-annotation", "file": "src/annotation_manager.py",
            "probable_class": "AnnotationManager",
            "probable_method": "add_annotation", "source_sha256": "after",
        }
        result = candidate_episode_associations_by_node(
            index, [candidate], [attempt, feedback], query="add annotation to Notes",
        )[candidate["node_id"]]
        linked = next(
            item for item in result["episodes"]
            if item["association_type"] == "temporal_edit_followup_same_subject"
        )
        self.assertEqual(linked["attempt_episode_id"], "attempt")
        self.assertEqual(linked["edit_event_id"], "edit-annotation-1")
        self.assertEqual(linked["edit_symbol"], "AnnotationManager.add_annotation")
        self.assertEqual(linked["episode_id"], "feedback")
        self.assertEqual(linked["reported_outcome"], "user_reported_regression")
        self.assertEqual(linked["outcome_scope"],
                         "user_feedback_after_exact_candidate_edit_with_same_subject_transition")
        self.assertEqual(linked["implementation_causality"], "not_established")
        self.assertEqual(linked["source_pointers"][0]["message_id"], "message-2")

    def test_inferred_text_link_does_not_attribute_episode_outcome_to_candidate(self):
        entries = [{
            "event_type": "conversation_turn", "event_id": f"event-{index}",
            "thread_id": "thread-1", "turn_id": "turn-1",
            "message_id": f"message-{index}", "role": role, "source": "copilot",
            "title": "PDF annotation Notes", "message": text, "ts": index,
            "source_complete": True, "source_turn_count": 1, "correlation": {},
        } for index, (role, text) in enumerate((
            ("assistant", "I described PDF annotation and Notes changes."),
            ("user", "The annotation color in the Notes card is wrong."),
        ))]
        index = build_index(entries)
        episodes = build_conversation_episodes(
            index, query="add annotation to Notes", limit=None,
        )["episodes"]
        candidate = {
            "node_id": "node-pdf", "file": "pdf_canvas_viewer.py",
            "probable_class": "PDFCanvasViewer",
            "probable_method": "add_selected_annotation_to_notes",
        }
        result = candidate_episode_associations_by_node(
            index, [candidate], episodes, query="add annotation to Notes",
        )[candidate["node_id"]]
        if result["episodes"]:
            self.assertEqual(result["episodes"][0]["outcome_scope"],
                             "episode_level_unattributed")
            self.assertNotEqual(result["episodes"][0]["association_type"],
                                "temporal_edit_followup_same_subject")

    def test_locality_access_event_is_deduplicated_and_candidate_bound_by_hash_range(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root).resolve()
            source_path = workspace / "src" / "notes.py"
            source_path.parent.mkdir()
            source_path.write_text(
                "class Notes:\n    def refresh(self):\n        return True\n",
                encoding="utf-8",
            )
            source_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
            access = {
                "schema": "pecs.locality_access.v1",
                "signal": "consumer_inspected_range",
                "path": "src/notes.py",
                "line_range": {"start": 2, "end": 3},
                "source_sha256": source_hash,
                "source_event_id": "editor-event-1",
            }
            payload = {
                "source": "codex",
                "event_type": "locality_access",
                "message": "Explicit file-access observation",
                "locality_access": access,
            }
            first = append_history_event(workspace, payload)
            second = append_history_event(workspace, payload)
            self.assertTrue(first["appended"])
            self.assertTrue(second["duplicate"])
            stored = json.loads(
                (workspace / ".pecs" / "ai_chat_history.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]["locality_access"]["attribution"], "caller_reported")
            self.assertEqual(
                stored[0]["locality_access"]["file_mtime_ns"],
                source_path.stat().st_mtime_ns,
            )

            adapter = PECSProQueryAdapter(workspace)
            candidate = {
                "node_id": "PECS_ID:src.notes.Notes.refresh",
                "file": "src/notes.py",
                "source_sha256": source_hash,
                "line_range": {"start": 2, "end": 3},
                "probable_class": "Notes",
                "probable_method": "refresh",
            }
            exact = adapter.locality_access_evidence_by_node(
                [candidate], now=time.time()
            )[candidate["node_id"]]
            self.assertEqual(exact["state"], "candidate_range_supported")
            self.assertEqual(exact["records"][0]["event_id"], first["event_id"])

    def test_vscode_adapter_events_keep_adapter_attribution(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root).resolve()
            source_path = workspace / "screen.py"
            source_path.write_text("def draw():\n    return None\n", encoding="utf-8")
            payload = {
                "source": "vscode",
                "event_type": "locality_access",
                "message": "VS Code extension observed workspace file access",
                "locality_access": {
                    "schema": "pecs.locality_access.v1",
                    "producer": "vscode_extension",
                    "signal": "ide_active_range",
                    "path": "screen.py",
                    "line_range": {"start": 1, "end": 2},
                    "source_sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
                    "source_event_id": "vscode-event-9",
                },
            }
            append_history_event(workspace, payload)
            stored = json.loads(
                (workspace / ".pecs" / "ai_chat_history.json").read_text(encoding="utf-8")
            )[0]
            self.assertEqual(stored["locality_access"]["producer"], "vscode_extension")
            self.assertEqual(stored["locality_access"]["attribution"], "ide_adapter_reported")

            source_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
            candidate = {
                "node_id": "PECS_ID:screen.draw",
                "file": "screen.py",
                "source_sha256": source_hash,
                "line_range": {"start": 1, "end": 2},
                "probable_method": "draw",
            }
            adapter = PECSProQueryAdapter(workspace)
            stale = dict(candidate, source_sha256="0" * 64)
            stale_result = adapter.locality_access_evidence_by_node(
                [stale], now=time.time()
            )[candidate["node_id"]]
            self.assertEqual(stale_result["state"], "unknown")

    def test_file_only_access_is_never_promoted_to_symbol_access(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root).resolve()
            source_path = workspace / "notes.py"
            source_path.write_text("def refresh():\n    return True\n", encoding="utf-8")
            source_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
            append_history_event(workspace, {
                "source": "vscode",
                "event_type": "locality_access",
                "message": "Explicit file-access observation",
                "locality_access": {
                    "schema": "pecs.locality_access.v1",
                    "signal": "ide_document_open",
                    "path": "notes.py",
                },
            })
            candidate = {
                "node_id": "PECS_ID:notes.refresh",
                "file": "notes.py",
                "source_sha256": source_hash,
                "line_range": {"start": 1, "end": 2},
            }
            result = PECSProQueryAdapter(workspace).locality_access_evidence_by_node(
                [candidate], now=time.time()
            )[candidate["node_id"]]
            self.assertEqual(result["state"], "file_level_only")
            self.assertEqual(result["records"], [])
            self.assertEqual(len(result["file_level_records"]), 1)

    def test_recent_edit_journal_beats_file_mtime_and_requires_exact_current_symbol(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root).resolve()
            source_path = workspace / "src" / "notes.py"
            source_path.parent.mkdir()
            source_path.write_text(
                "class Notes:\n    def refresh(self):\n        return True\n",
                encoding="utf-8",
            )
            source_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
            now = time.time()
            timestamp = datetime.fromtimestamp(
                now - 60, timezone.utc
            ).isoformat()
            candidate = {
                "node_id": "PECS_ID:src.notes.Notes.refresh",
                "file": "src/notes.py",
                "source_sha256": source_hash,
                "line_range": {"start": 2, "end": 3},
                "probable_class": "Notes",
                "probable_method": "refresh",
            }
            event = {
                "event_id": "edit-notes-refresh",
                "path": "src/notes.py",
                "timestamp": timestamp,
                "before_sha256": "a" * 64,
                "after_sha256": source_hash,
                "changed_symbols": [{
                    "qualname": "Notes.refresh",
                    "start_line": 2,
                    "end_line": 3,
                }],
            }
            adapter = PECSProQueryAdapter(workspace)
            exact = adapter.candidate_edit_recency_by_node(
                [candidate], [event], now=now
            )[candidate["node_id"]]
            self.assertEqual(exact["state"], "candidate_symbol_edit_supported")
            self.assertEqual(exact["records"][0]["event_id"], "edit-notes-refresh")
            self.assertEqual(exact["records"][0]["scope"], "candidate_symbol")

            file_only = adapter.candidate_edit_recency_by_node(
                [candidate], [], now=now
            )[candidate["node_id"]]
            self.assertEqual(file_only["state"], "file_level_recent")
            self.assertEqual(file_only["records"], [])
            self.assertEqual(file_only["file_mtime"]["scope"], "file_only")

    def test_consumer_marker_is_exact_assistant_metadata_only(self):
        marker = "<!-- PECS_OBJECT_IDS: PECS_ID:panel.Panel.refresh,PECS_ID:panel.Panel.save -->"
        self.assertEqual(
            _explicit_consumer_object_ids("Updated the projected candidate.\n" + marker, "assistant"),
            ["PECS_ID:panel.Panel.refresh", "PECS_ID:panel.Panel.save"],
        )
        self.assertEqual(_explicit_consumer_object_ids(marker, "user"), [])
        self.assertEqual(
            _explicit_consumer_object_ids("```html\n" + marker + "\n```", "assistant"),
            [],
        )
        self.assertEqual(_explicit_consumer_object_ids("Text " + marker, "assistant"), [])

    def test_imported_consumer_marker_binds_only_its_exact_candidate(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            node_id = "PECS_ID:panel.Panel.refresh"
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "commandcode", "thread_id": "thread-marker",
                    "title": "Panel refresh", "complete": True, "turn_count": 2,
                    "events": [
                        {"turn_id": "turn-1", "message_id": "assistant-1",
                         "role": "assistant", "text": "Updated refresh behavior.\n"
                         "<!-- PECS_OBJECT_IDS: " + node_id + " -->", "ts": 1.0},
                        {"turn_id": "turn-2", "message_id": "user-2",
                         "role": "user", "text": "That still regresses the old behavior.", "ts": 2.0},
                    ],
                }],
            }), encoding="utf-8")

            self.assertEqual(import_conversation_bundle(workspace, bundle_path)["imported"], 2)
            before_repeat = (workspace / ".pecs" / "ai_chat_history.json").read_bytes()
            self.assertEqual(import_conversation_bundle(workspace, bundle_path)["imported"], 0)
            self.assertEqual(
                (workspace / ".pecs" / "ai_chat_history.json").read_bytes(), before_repeat
            )
            export_workspace_continuity(workspace)
            adapter = PECSProQueryAdapter(workspace)
            evidence = adapter.candidate_history_evidence_by_node(
                [{"node_id": node_id, "file": "panel.py"}], query="refresh"
            )[node_id]
            record = next(
                item for item in evidence["records"]
                if item["source_pointer"].get("message_id") == "assistant-1"
            )
            self.assertEqual(record["role"], "assistant")
            self.assertEqual(record["source_pointer"]["thread_id"], "thread-marker")
            self.assertEqual(record["source_pointer"]["message_id"], "assistant-1")
            self.assertEqual(evidence["state"], "available")

    def test_truncated_export_text_keeps_excerpt_hash_scope_and_partial_coverage(self):
        excerpt = "The retrieved source message ends at this explicit excerpt boundary."
        excerpt_hash = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "chatgpt_thread_reader", "thread_id": "thread-capped",
                    "title": "Capped source message", "complete": True, "turn_count": 1,
                    "events": [{
                        "turn_id": "turn-capped", "message_id": "message-capped",
                        "role": "user", "text": excerpt, "ts": 1.0,
                        "text_truncated": True, "text_hash_scope": "retrieved_text",
                        "retrieved_text_sha256": excerpt_hash,
                    }, {
                        "turn_id": "turn-capped", "message_id": "assistant-capped",
                        "role": "assistant", "text": "Received the reported excerpt.",
                        "ts": 2.0,
                    }],
                }],
            }), encoding="utf-8")

            self.assertEqual(import_conversation_bundle(workspace, bundle_path)["imported"], 2)
            stored = json.loads(
                (workspace / ".pecs" / "ai_chat_history.json").read_text(encoding="utf-8")
            )[0]
            self.assertTrue(stored["text_truncated"])
            self.assertEqual(stored["text_hash_scope"], "retrieved_text")
            self.assertNotIn("source_text_sha256", stored)

            export_workspace_continuity(workspace)
            adapter = PECSProQueryAdapter(workspace)
            history = adapter.conversation_history_index
            thread = history["threads"]["thread-capped"]
            self.assertFalse(thread["complete"])
            indexed = thread["events"][0]
            self.assertTrue(indexed["text_truncated"])
            self.assertEqual(indexed["text_hash_scope"], "retrieved_text")
            self.assertEqual(indexed["sha256"], excerpt_hash)
            self.assertNotIn("source_text_sha256", indexed)

            audit = PECSServiceFacade(str(workspace)).history_audit(
                query="", thread_ids=["thread-capped"], limit=10, full_text=True,
            )
            self.assertEqual(audit["requested_thread_coverage"]["thread-capped"], "partial")
            event = audit["events"][0]
            self.assertTrue(event["text_truncated"])
            self.assertEqual(event["text_hash_scope"], "retrieved_text")
            self.assertEqual(event["sha256"], excerpt_hash)

            episodes = build_conversation_episodes(
                history, query="Capped source message", limit=None,
            )["episodes"]
            episode = next(
                episode for episode in episodes
                if any(item.get("source_pointer", {}).get("message_id") == "message-capped"
                       for item in episode.get("events", []))
            )
            pointer = next(item["source_pointer"] for item in episode["events"]
                           if item["source_pointer"].get("message_id") == "message-capped")
            self.assertEqual(pointer["thread_coverage"], "partial")
            self.assertTrue(pointer["text_truncated"])
            self.assertEqual(pointer["text_hash_scope"], "retrieved_text")
            self.assertEqual(pointer["text_sha256"], excerpt_hash)

    def test_import_and_audit_preserve_true_false_and_absent_source_truncation(self):
        texts = {
            "true": "Capped source excerpt.",
            "false": "Complete source message.",
            "absent": "Legacy message without truncation metadata.",
        }
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            events = []
            for label, text in texts.items():
                event = {
                    "turn_id": label, "message_id": f"message-{label}",
                    "role": "user", "text": text, "ts": float(len(events)),
                }
                if label != "absent":
                    event["text_truncated"] = label == "true"
                if label == "true":
                    event["text_hash_scope"] = "retrieved_text"
                    event["retrieved_text_sha256"] = hashlib.sha256(text.encode()).hexdigest()
                events.append(event)
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "reader", "thread_id": "thread-truncation-states",
                    "title": "Truncation states", "complete": False, "turn_count": 3,
                    "events": events,
                }],
            }), encoding="utf-8")
            import_conversation_bundle(workspace, bundle_path)
            imported = json.loads((workspace / ".pecs/ai_chat_history.json").read_text())
            stored_by_id = {event["message_id"]: event for event in imported}
            self.assertTrue(stored_by_id["message-true"]["text_truncated"])
            self.assertEqual(stored_by_id["message-true"]["text_hash_scope"], "retrieved_text")
            self.assertFalse(stored_by_id["message-false"]["text_truncated"])
            self.assertNotIn("text_truncated", stored_by_id["message-absent"])

            export_workspace_continuity(workspace)
            audit = PECSServiceFacade(str(workspace)).history_audit(
                thread_ids=["thread-truncation-states"], limit=10, full_text=True,
            )
            audited = {event["message_id"]: event for event in audit["events"]}
            self.assertTrue(audited["message-true"]["text_truncated"])
            self.assertEqual(audited["message-true"]["text_hash_scope"], "retrieved_text")
            self.assertFalse(audited["message-false"]["text_truncated"])
            self.assertNotIn("text_truncated", audited["message-absent"])

    def test_audit_response_excerpt_does_not_rewrite_source_truncation_provenance(self):
        text = "retrieved complete source " * 100
        with tempfile.TemporaryDirectory() as root:
            index = build_index([{
                "event_type": "conversation_turn", "event_id": "long-message",
                "thread_id": "thread-long", "turn_id": "turn-long",
                "message_id": "message-long", "role": "user", "source": "reader",
                "title": "Long message", "message": text, "ts": 1.0,
                "source_complete": True, "source_turn_count": 1,
            }])
            facade = PECSServiceFacade(root)
            adapter = unittest.mock.Mock()
            adapter.conversation_history_lookup.return_value = lookup_history(
                index, query="", thread_ids=["thread-long"],
                limit=10, offset=0, full_text=False,
            )
            with patch(
                "integrations.pecs_pro_query_adapter.PECSProQueryAdapter",
                return_value=adapter,
            ):
                event = facade.history_audit(
                    query="", thread_ids=["thread-long"],
                    limit=10, offset=0, full_text=False,
                )["events"][0]
        self.assertNotIn("text_truncated", event)
        self.assertTrue(event["audit_text_truncated"])
        self.assertEqual(event["audit_text_hash_scope"], "audit_response_excerpt")
        self.assertEqual(len(event["text"]), 2000)

    def test_truncated_export_cannot_claim_a_source_full_hash(self):
        excerpt = "Stored excerpt"
        digest = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "chatgpt_thread_reader", "thread_id": "thread-bad-hash",
                    "title": "Capped source", "complete": True, "turn_count": 1,
                    "events": [{
                        "turn_id": "turn-1", "message_id": "message-1", "role": "user",
                        "text": excerpt, "ts": 1.0, "text_truncated": True,
                        "text_hash_scope": "retrieved_text",
                        "retrieved_text_sha256": digest,
                        "source_text_sha256": digest,
                    }],
                }],
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cannot claim a source-full hash"):
                import_conversation_bundle(workspace, bundle_path)
            self.assertFalse((workspace / ".pecs" / "ai_chat_history.json").exists())

    def test_import_marker_to_episode_chain_preserves_reaction_and_edit_provenance(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            node_id = "PECS_ID:app.notes_panel.NotesPanel.refresh_notes"
            marker = "<!-- PECS_OBJECT_IDS: " + node_id + " -->"
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "commandcode", "thread_id": "thread-chain",
                    "title": "Notes refresh regression", "complete": True, "turn_count": 3,
                    "events": [
                        {"turn_id": "turn-1", "message_id": "user-1", "role": "user",
                         "text": "Fix the notes panel refresh behavior.", "ts": 1.0},
                        {"turn_id": "turn-1", "message_id": "assistant-1", "role": "assistant",
                         "text": "I changed NotesPanel.refresh_notes.\n" + marker, "ts": 1.1},
                        {"turn_id": "turn-2", "message_id": "user-2", "role": "user",
                         "reply_to_message_id": "assistant-1",
                         "text": "That broke the previous notes refresh behavior.", "ts": 2.0},
                        {"turn_id": "turn-2", "message_id": "assistant-2", "role": "assistant",
                         "text": "I restored NotesPanel.refresh_notes.\n" + marker, "ts": 2.1},
                        {"turn_id": "turn-3", "message_id": "user-3", "role": "user",
                         "reply_to_message_id": "assistant-2",
                         "text": "The notes refresh works now, thanks.", "ts": 3.0},
                        {"turn_id": "turn-3", "message_id": "assistant-3", "role": "assistant",
                         "text": "I recorded the resulting implementation.\n" + marker, "ts": 3.1},
                    ],
                }],
            }), encoding="utf-8")

            import_conversation_bundle(workspace, bundle_path)
            export_workspace_continuity(workspace)
            history = PECSProQueryAdapter(workspace).conversation_history_index
            episodes = build_conversation_episodes(
                history, query="notes refresh behavior", limit=None,
            )
            candidate_episodes = [
                episode for episode in episodes["episodes"]
                if node_id in episode["candidate_binding"]["object_ids"]
            ]
            self.assertGreaterEqual(len(candidate_episodes), 2)
            self.assertTrue(any(
                episode["causality_assessment"]["state"] == "user_reported_regression"
                for episode in candidate_episodes
            ))
            self.assertTrue(any(
                episode["causality_assessment"]["state"] == "user_reported_acceptance"
                for episode in candidate_episodes
            ))

            chain = build_episode_chain(
                episodes["episodes"],
                edit_events=[{
                    "event_id": "edit-1", "timestamp": 1.5,
                    "path": "app/notes_panel.py",
                    "before_sha256": "before-hash", "after_sha256": "after-hash",
                    "range_transitions": [{
                        "qualname": "NotesPanel.refresh_notes",
                        "historical_source_sha256": "before-hash",
                        "current_source_sha256": "after-hash",
                        "historical_range": {"start_line": 10, "end_line": 14},
                        "current_range": {"start_line": 12, "end_line": 17},
                    }],
                    "source_pointer": {"journal": ".pecs/continuity/edit_journal.jsonl"},
                }],
                candidate_objects={node_id: {
                    "file": "app/notes_panel.py",
                    "qualname": "NotesPanel.refresh_notes",
                }},
            )
            transition = next(
                edge for edge in chain["edges"]
                if edge["edge_type"] == "candidate_revision_transition_association"
            )
            self.assertEqual(transition["edit_event_id"], "edit-1")
            self.assertEqual(transition["source_pointers"]["edit"]["journal"],
                             ".pecs/continuity/edit_journal.jsonl")
            self.assertEqual(transition["causality"], "not_established")
            self.assertEqual(transition["outcome"], "not_established")

    def test_import_export_coverage_and_authority_separation(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "codex_thread_reader", "thread_id": "thread-1",
                    "title": "OCR investigation", "complete": True, "turn_count": 2,
                    "events": [
                        {"turn_id": "turn-1", "message_id": "msg-1", "role": "user",
                         "text": "OCR issue reported", "ts": 1.0,
                         "correlation": {
                             "object_ids": ["PECS_ID:src.panel.Panel.refresh"],
                             "source_hashes": {"src/panel.py": "source-hash"},
                             "query": "OCR issue",
                             "validation_outcome": "accepted",
                         }},
                        {"turn_id": "turn-2", "message_id": "msg-2", "role": "assistant",
                         "reply_to_message_id": "msg-1",
                         "text": "Investigation pending", "ts": 2.0},
                    ],
                }],
            }), encoding="utf-8")
            self.assertEqual(import_conversation_bundle(workspace, bundle_path)["imported"], 2)
            self.assertEqual(import_conversation_bundle(workspace, bundle_path)["imported"], 0)
            export_workspace_continuity(workspace)
            history = PECSServiceFacade(str(workspace)).history_audit(
                thread_ids=["thread-1", "missing"], limit=1, full_text=True)
            self.assertEqual(history["requested_thread_coverage"],
                             {"thread-1": "complete", "missing": "not_ingested"})
            self.assertEqual(history["matched_message_count"], 2)
            self.assertEqual(history["next_offset"], 1)
            self.assertEqual(history["events"][0]["text"], "OCR issue reported")
            query_adapter = PECSProQueryAdapter(workspace)
            candidate_history = query_adapter.candidate_history_evidence_by_node(
                [
                    {
                        "node_id": "PECS_ID:src.panel.Panel.refresh",
                        "file": "src/panel.py",
                        "source_sha256": "source-hash",
                    },
                    {
                        "node_id": "PECS_ID:src.other.Other.refresh",
                        "file": "src/other.py",
                        "source_sha256": "other-hash",
                    },
                ],
                query="OCR reported",
            )
            record = candidate_history["PECS_ID:src.panel.Panel.refresh"]["records"][0]
            self.assertEqual(candidate_history["PECS_ID:src.panel.Panel.refresh"]["state"], "available")
            self.assertEqual(record["role"], "user")
            self.assertEqual(record["source_reported_outcome"], "accepted")
            self.assertEqual(record["code_revision_state"], "current")
            self.assertEqual(record["independent_verification"], "not_established")
            self.assertNotIn("text", record)
            linked_context = record["nearby_chat_context"][0]
            self.assertEqual(linked_context["source_pointer"]["message_id"], "msg-2")
            self.assertEqual(linked_context["association_basis"], "explicit_reply_to_message_id")
            self.assertEqual(candidate_history["PECS_ID:src.other.Other.refresh"]["state"], "unknown")
            self.assertEqual(candidate_history["PECS_ID:src.other.Other.refresh"]["records"], [])
            self.assertEqual(PECSServiceFacade(str(workspace)).history_audit(
                query="photosynthesis haiku unrelated")["matched_message_count"], 0)
            self.assertEqual(PECSServiceFacade(str(workspace)).history_audit(
                query="OCR reported")["matched_message_count"], 1)
            engineering = json.loads((workspace / ".pecs/continuity/engineering_continuity_state.json").read_text())
            self.assertEqual(engineering["active_engineering_chains"], [])

    def test_history_correlation_requires_exact_object_id_and_preserves_provenance(self):
        index = build_index([{
            "event_type": "conversation_turn",
            "event_id": "event-1",
            "thread_id": "thread-1",
            "turn_id": "turn-1",
            "message_id": "message-1",
            "role": "assistant",
            "source": "copilot",
            "title": "Panel refresh investigation",
            "message": "Panel refresh was reported",
            "ts": 1.0,
            "correlation": {
                "object_ids": ["PECS_ID:panel.Panel.refresh"],
                "source_hashes": {"panel.py": "sha-current"},
                "query": "Panel refresh",
                "validation_outcome": "rejected",
            },
        }, {
            "event_type": "conversation_turn",
            "event_id": "event-2",
            "thread_id": "thread-1",
            "turn_id": "turn-2",
            "message_id": "message-2",
            "role": "assistant",
            "source": "copilot",
            "title": "Panel refresh investigation",
            "message": "Panel refresh was previously accepted",
            "ts": 2.0,
            "correlation": {
                "object_ids": ["PECS_ID:panel.Panel.refresh"],
                "source_hashes": {"panel.py": "sha-old"},
                "query": "Panel refresh",
                "validation_outcome": "accepted",
            },
        }, {
            "event_type": "conversation_turn",
            "event_id": "event-3-user-feedback",
            "thread_id": "thread-1",
            "turn_id": "turn-3",
            "message_id": "message-3-user",
            "role": "user",
            "source": "copilot",
            "title": "Panel refresh investigation",
            "message": "Panel refresh was rejected by the user",
            "ts": 2.5,
            "correlation": {
                "object_ids": ["PECS_ID:panel.Panel.refresh"],
                "source_hashes": {"panel.py": "sha-current"},
                "query": "Panel refresh",
                "validation_outcome": "rejected",
            },
        }, {
            "event_type": "conversation_turn",
            "event_id": "event-4",
            "thread_id": "thread-2",
            "turn_id": "turn-1",
            "message_id": "message-3",
            "role": "assistant",
            "source": "legacy_continuity",
            "title": "Panel refresh",
            "message": "Panel refresh was accepted",
            "ts": 3.0,
            "correlation": {},
        }])
        evidence = candidate_history_evidence_by_node(
            index,
            [
                {
                    "node_id": "PECS_ID:panel.Panel.refresh",
                    "file": "panel.py",
                    "source_sha256": "sha-current",
                },
                {
                    "node_id": "PECS_ID:panel.Panel.save",
                    "file": "panel.py",
                    "source_sha256": "sha-current",
                },
            ],
            query="Panel refresh",
        )
        records = evidence["PECS_ID:panel.Panel.refresh"]["records"]
        self.assertEqual(len(records), 3)
        record = records[0]
        self.assertEqual(record["code_revision_state"], "current")
        self.assertIsNone(record["source_reported_outcome"])
        self.assertEqual(record["assistant_reported_outcome"], "rejected")
        self.assertEqual(record["source_pointer"]["message_id"], "message-1")
        self.assertEqual(records[1]["code_revision_state"], "stale")
        self.assertIsNone(records[1]["source_reported_outcome"])
        self.assertEqual(records[1]["assistant_reported_outcome"], "accepted")
        self.assertEqual(records[2]["role"], "user")
        self.assertEqual(records[2]["source_reported_outcome"], "rejected")
        self.assertIsNone(records[2]["assistant_reported_outcome"])
        self.assertEqual(evidence["PECS_ID:panel.Panel.save"]["records"], [])

    def test_candidate_history_exposes_bounded_adjacent_context_without_claiming_causality(self):
        index = build_index([
            {"event_type": "conversation_turn", "event_id": "attempt",
             "thread_id": "t", "turn_id": "1", "message_id": "m1",
             "role": "assistant", "source": "reader", "title": "Refresh",
             "message": "I changed the refresh handler", "ts": 1.0,
             "correlation": {"object_ids": ["PECS_ID:panel.Panel.refresh"]}},
            {"event_type": "conversation_turn", "event_id": "reaction",
             "thread_id": "t", "turn_id": "2", "message_id": "m2",
             "reply_to_message_id": "m1", "role": "user", "source": "reader",
             "title": "Refresh", "message": "That broke the previous behavior",
             "ts": 2.0, "correlation": {}},
            {"event_type": "conversation_turn", "event_id": "later",
             "thread_id": "t", "turn_id": "3", "message_id": "m3",
             "role": "assistant", "source": "reader", "title": "Refresh",
             "message": "I restored the old path", "ts": 3.0,
             "correlation": {}},
        ])
        evidence = candidate_history_evidence_by_node(
            index,
            [{"node_id": "PECS_ID:panel.Panel.refresh", "file": "panel.py",
              "source_sha256": "current"}],
            query="refresh handler",
        )["PECS_ID:panel.Panel.refresh"]
        record = evidence["records"][0]
        context = record["nearby_chat_context"]
        self.assertEqual(len(context), 1)
        self.assertEqual(context[0]["role"], "user")
        self.assertEqual(context[0]["association_basis"], "explicit_reply_to_message_id")
        self.assertIn("causal_relationship_not_established",
                      context[0]["association_uncertainty"])
        self.assertIn("possible user reaction", context[0]["consumer_action"])
        self.assertEqual(context[0]["source_pointer"]["message_id"], "m2")
        self.assertNotIn("text", context[0])

    def test_rejects_incomplete_claim_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            bundle_path.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{"source": "reader", "thread_id": "one", "title": "Test",
                             "complete": True, "turn_count": 2,
                             "events": [{"turn_id": "turn-1", "message_id": "msg-1",
                                         "role": "user", "text": "report", "ts": 1.0}]}],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_conversation_bundle(workspace, bundle_path)
            self.assertFalse((workspace / ".pecs/ai_chat_history.json").exists())

    def test_partial_export_can_be_completed_without_erasing_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            bundle_path = workspace / "bundle.json"
            thread = {"source": "reader", "thread_id": "one", "title": "Test",
                      "complete": False, "turn_count": 1,
                      "events": [{"turn_id": "turn-1", "message_id": "msg-1",
                                  "role": "user", "text": "partial", "ts": 1.0}]}
            bundle_path.write_text(json.dumps({"schema": "pecs.conversation_export.v1",
                                               "threads": [thread]}))
            self.assertEqual(import_conversation_bundle(workspace, bundle_path)["imported"], 1)
            thread["complete"] = True
            thread["turn_count"] = 2
            thread["events"][0]["text"] = "partial text completed"
            thread["events"].append({"turn_id": "turn-2", "message_id": "msg-2",
                                     "role": "assistant", "text": "verified", "ts": 2.0})
            bundle_path.write_text(json.dumps({"schema": "pecs.conversation_export.v1",
                                               "threads": [thread]}))
            result = import_conversation_bundle(workspace, bundle_path)
            self.assertEqual((result["imported"], result["updated"]), (1, 1))
            self.assertEqual(len(list((workspace / ".pecs/backups").glob("*.json"))), 1)
            export_workspace_continuity(workspace)
            history = PECSServiceFacade(str(workspace)).history_audit(thread_ids=["one"])
            self.assertEqual(history["requested_thread_coverage"]["one"], "complete")


if __name__ == "__main__":
    unittest.main()
