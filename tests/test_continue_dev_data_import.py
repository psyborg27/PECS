"""Continue dev-data import: source attribution, identity honesty, coverage.

These tests pin the bounded contract: chatInteraction becomes a sourced
user/assistant pair; feedback/outcome stay reported-but-unimported; every ID is
adapter-derived and labelled; malformed lines are retained; imports are
idempotent; and no code snapshot or inferred locality ever leaks.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from append_ai_chat_history import import_conversation_bundle
from integrations.continue_dev_data import (
    UnsupportedSchemaVersion,
    convert_dev_data,
)
from integrations.conversation_history import (
    build_index,
    candidate_episode_associations_by_node,
    lookup_history,
)
from integrations.conversation_episodes import build_conversation_episodes


def _interaction(ts, prompt, completion, session="s1", **extra):
    record = {
        "eventName": "chatInteraction",
        "timestamp": ts,
        "prompt": prompt,
        "completion": completion,
        "sessionId": session,
        "model": "gpt-4",
        "tools": ["readFile"],
        "rules": ["rule-a"],
    }
    record.update(extra)
    return record


class _DevData:
    """Creates an isolated dev-data directory; never touches real workspaces."""

    def __init__(self, version="0.2"):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dev = self.root / "dev_data" / version
        self.dev.mkdir(parents=True)

    def write(self, name, records, raw_suffix=""):
        lines = []
        for record in records:
            lines.append(record if isinstance(record, str) else json.dumps(record))
        text = "\n".join(lines)
        (self.dev / name).write_text(text + raw_suffix, encoding="utf-8")
        return self

    def convert(self, **kwargs):
        kwargs.setdefault("version", "0.2")
        return convert_dev_data(self.dev, **kwargs)

    def cleanup(self):
        self._tmp.cleanup()


class IdentityHonestyTests(unittest.TestCase):
    def test_ids_are_labelled_adapter_derived_not_continue_native(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        result = f.convert()

        self.assertEqual(result["report"]["identity_source"], "adapter_derived")
        self.assertEqual(result["bundle"]["adapter"]["identity_source"], "adapter_derived")
        self.assertIn("no stable per-message IDs", result["bundle"]["adapter"]["note"])

        thread = result["bundle"]["threads"][0]
        for event in thread["events"]:
            self.assertTrue(event["message_id"].startswith("adapter-msg-"))
            self.assertTrue(event["turn_id"].startswith("adapter-turn-"))
            pointer = event["adapter_source_pointer"]
            self.assertEqual(pointer["identity_source"], "adapter_derived")
            self.assertIn("identity_basis", pointer)
            self.assertEqual(pointer["file"], "chatInteraction.jsonl")
            self.assertIsInstance(pointer["line"], int)
            self.assertEqual(len(pointer["event_hash"]), 64)

    def test_imported_history_preserves_the_pointer(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        workspace = f.root / "ws"
        workspace.mkdir()
        bundle_path = f.root / "b.json"
        bundle_path.write_text(json.dumps(f.convert()["bundle"]))

        import_conversation_bundle(workspace, bundle_path)
        history = json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text())
        for event in history:
            self.assertEqual(
                event["adapter_source_pointer"]["identity_source"], "adapter_derived"
            )
            self.assertEqual(
                event["adapter_source_pointer"]["file"], "chatInteraction.jsonl"
            )

    def test_pointer_reaches_the_conversation_index(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        workspace = f.root / "ws"
        workspace.mkdir()
        bundle_path = f.root / "b.json"
        bundle_path.write_text(json.dumps(f.convert()["bundle"]))
        import_conversation_bundle(workspace, bundle_path)
        history = json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text())

        index = build_index(history)
        event = index["threads"]["s1"]["events"][0]
        self.assertEqual(event["adapter_source_pointer"]["identity_source"], "adapter_derived")
        self.assertEqual(event["adapter_source_pointer"]["file"], "chatInteraction.jsonl")


class TurnMappingTests(unittest.TestCase):
    def test_prompt_and_completion_become_a_sourced_pair(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [
            _interaction(10.0, "fix the notes panel", "I changed the delivery path"),
        ])
        result = f.convert()
        thread = result["bundle"]["threads"][0]

        self.assertEqual(thread["turn_count"], 1)
        roles = [event["role"] for event in thread["events"]]
        self.assertEqual(roles, ["user", "assistant"])
        self.assertEqual(thread["events"][0]["text"], "fix the notes panel")
        self.assertEqual(thread["events"][1]["text"], "I changed the delivery path")
        # Both sides of the pair share one turn identity.
        self.assertEqual(thread["events"][0]["turn_id"], thread["events"][1]["turn_id"])

    def test_no_correlation_object_ids_are_invented(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        bundle_text = json.dumps(f.convert()["bundle"])
        self.assertNotIn("object_ids", bundle_text)
        self.assertNotIn("PECS_ID:", bundle_text)

    def test_model_tools_and_rules_are_not_projected_into_text(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "prompt text", "completion text")])
        result = f.convert()
        serialized = json.dumps(result["bundle"])
        self.assertIn("prompt text", serialized)
        self.assertNotIn("rule-a", serialized)
        self.assertNotIn("readFile", serialized)
        self.assertGreaterEqual(result["report"]["excluded_fields"]["model"], 1)


class VersionTests(unittest.TestCase):
    def test_documented_version_is_accepted(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        self.assertEqual(f.convert()["report"]["schema_version"], "0.2")

    def test_unknown_version_is_rejected_not_coerced(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        with self.assertRaises(UnsupportedSchemaVersion):
            convert_dev_data(f.dev, version="9.9")

    def test_missing_version_raises(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        with self.assertRaises(UnsupportedSchemaVersion):
            convert_dev_data(f.dev, version="")


class CoverageTests(unittest.TestCase):
    def test_malformed_line_is_retained_not_dropped(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [
            _interaction(1.0, "first", "c1"),
            "{not json",
            _interaction(3.0, "third", "c3"),
        ])
        result = f.convert()
        self.assertEqual(result["report"]["malformed_line_count"], 1)
        self.assertEqual(result["report"]["coverage"], "partial")
        self.assertEqual(result["report"]["malformed_lines"][0]["line"], 2)
        self.assertIn("invalid_json", result["report"]["malformed_lines"][0]["reason"])
        # The two valid interactions still import.
        self.assertEqual(result["report"]["imported_turn_count"], 2)
        self.assertFalse(result["bundle"]["threads"][0]["complete"])

    def test_blank_lines_are_not_malformed(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")], raw_suffix="\n\n")
        result = f.convert()
        self.assertEqual(result["report"]["malformed_line_count"], 0)
        self.assertEqual(result["report"]["coverage"], "complete")

    def test_original_timestamps_and_source_order_are_preserved(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        # Deliberately not chronologically sorted in the file.
        f.write("chatInteraction.jsonl", [
            _interaction(300.0, "third", "c3"),
            _interaction(100.0, "first", "c1"),
            _interaction(200.0, "second", "c2"),
        ])
        result = f.convert()
        users = [e for e in result["bundle"]["threads"][0]["events"] if e["role"] == "user"]
        self.assertEqual([u["text"] for u in users], ["third", "first", "second"])
        self.assertEqual([u["ts"] for u in users], [300.0, 100.0, 200.0])

    def test_missing_session_gets_an_explicit_placeholder(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        record = _interaction(1.0, "p", "c")
        del record["sessionId"]
        f.write("chatInteraction.jsonl", [record])
        result = f.convert()
        self.assertEqual(result["bundle"]["threads"][0]["thread_id"],
                         "continue:unassigned-session")

    def test_missing_timestamp_is_reported(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        record = _interaction(1.0, "p", "c")
        del record["timestamp"]
        f.write("chatInteraction.jsonl", [record])
        result = f.convert()
        self.assertGreaterEqual(result["report"]["excluded_fields"]["interaction_without_timestamp"], 1)


class RepeatedInteractionTests(unittest.TestCase):
    def test_identical_interactions_keep_distinct_identities(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        same = _interaction(50.0, "same prompt", "same completion")
        f.write("chatInteraction.jsonl", [same, dict(same)])
        result = f.convert()
        thread = result["bundle"]["threads"][0]
        turn_ids = {e["turn_id"] for e in thread["events"]}
        self.assertEqual(len(turn_ids), 2)
        self.assertEqual(thread["turn_count"], 2)

    def test_repeated_import_is_idempotent(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [
            _interaction(1.0, "first", "c1"),
            _interaction(2.0, "second", "c2"),
        ])
        bundle = f.convert()["bundle"]
        workspace = f.root / "ws"
        workspace.mkdir()
        bundle_path = f.root / "b.json"
        bundle_path.write_text(json.dumps(bundle))

        first = import_conversation_bundle(workspace, bundle_path)
        second = import_conversation_bundle(workspace, bundle_path)
        self.assertEqual(first["imported"], 4)
        self.assertEqual(second["imported"], 0)
        history = json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text())
        self.assertEqual(len(history), 4)

    def test_deterministic_identity_across_conversions(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        first = f.convert()["bundle"]
        second = f.convert()["bundle"]
        self.assertEqual(
            [e["message_id"] for e in first["threads"][0]["events"]],
            [e["message_id"] for e in second["threads"][0]["events"]],
        )


class NonImportedEvidenceTests(unittest.TestCase):
    def _mixed(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [_interaction(1.0, "p", "c")])
        f.write("chatFeedback.jsonl", [{
            "eventName": "chatFeedback", "timestamp": 2.0,
            "prompt": "p", "completion": "c", "feedback": "thumbsUp",
            "sessionId": "s1",
        }])
        f.write("editOutcome.jsonl", [{
            "eventName": "editOutcome", "timestamp": 3.0,
            "prompt": "p", "completion": "c", "accepted": True,
            "filepath": "Qt/notes_module_v2.py",
            "code": "SENSITIVE-SNAPSHOT",
            "sessionId": "s1",
        }])
        return f

    def test_feedback_is_reported_with_source_label_not_imported_as_user_text(self):
        result = self._mixed().convert()
        feedback = result["report"]["reaction_events"]["chatFeedback"]
        self.assertEqual(len(feedback), 1)
        self.assertEqual(feedback[0]["source_reported_label"], "thumbsUp")
        self.assertEqual(feedback[0]["candidate_binding"], "unbound")
        self.assertIn("binding_reason", feedback[0])
        self.assertFalse(feedback[0]["establishes_functional_success"])
        # Not turned into a conversation turn.
        self.assertEqual(result["report"]["conversation_turns_imported"], ["chatInteraction"])
        self.assertEqual(result["report"]["event_counts"]["chatFeedback"], 1)

    def test_edit_outcome_is_distinct_and_accepted_is_not_success_proof(self):
        result = self._mixed().convert()
        outcome = result["report"]["reaction_events"]["editOutcome"][0]
        self.assertEqual(outcome["evidence_class"], "edit_outcome")
        self.assertEqual(outcome["source_reported_label"], "accepted")
        self.assertEqual(outcome["filepath"], "Qt/notes_module_v2.py")
        self.assertEqual(outcome["candidate_binding"], "unbound")
        self.assertFalse(outcome["establishes_functional_success"])
        # Filepath alone must not be resolved into a candidate identity.
        self.assertNotIn("candidate_node_id", outcome)

    def test_code_snapshots_never_enter_the_bundle(self):
        result = self._mixed().convert()
        serialized_bundle = json.dumps(result["bundle"])
        self.assertNotIn("SENSITIVE-SNAPSHOT", serialized_bundle)
        self.assertFalse(result["report"]["code_snapshots_exposed"])
        self.assertFalse(result["report"]["reaction_events"]["editOutcome"][0]["code_snapshot_retained"])
        self.assertGreaterEqual(
            result["report"]["excluded_fields"]["edit_outcome_code_snapshot"], 1
        )

    def test_no_causality_is_claimed_anywhere(self):
        result = self._mixed().convert()
        self.assertFalse(result["report"]["causality_inferred"])
        self.assertEqual(result["report"]["candidate_object_ids_inferred"], 0)


class RestartTests(unittest.TestCase):
    def test_partial_export_can_be_completed(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        workspace = f.root / "ws"
        workspace.mkdir()

        f.write("chatInteraction.jsonl", [_interaction(1.0, "first", "c1")])
        first_path = f.root / "b1.json"
        first_path.write_text(json.dumps(f.convert()["bundle"]))
        import_conversation_bundle(workspace, first_path)

        # Export grew; re-convert and re-import (simulated restart).
        f.write("chatInteraction.jsonl", [
            _interaction(1.0, "first", "c1"),
            _interaction(2.0, "second", "c2"),
            _interaction(3.0, "third", "c3"),
        ])
        second_path = f.root / "b2.json"
        second_path.write_text(json.dumps(f.convert()["bundle"]))
        result = import_conversation_bundle(workspace, second_path)

        history = json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text())
        self.assertEqual(len(history), 6)  # 3 turns x 2 roles
        users = [h for h in history if h["role"] == "user"]
        self.assertEqual(sorted(u["message"] for u in history if u["role"] == "user"),
                         ["first", "second", "third"])

    def test_no_transcript_loss_for_valid_lines(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        records = [_interaction(float(i), f"prompt-{i}", f"completion-{i}") for i in range(25)]
        f.write("chatInteraction.jsonl", records)
        result = f.convert()
        self.assertEqual(result["report"]["imported_turn_count"], 25)
        texts = {e["text"] for e in result["bundle"]["threads"][0]["events"]}
        for i in range(25):
            self.assertIn(f"prompt-{i}", texts)
            self.assertIn(f"completion-{i}", texts)

    def test_interrupted_write_produces_partial_not_crash(self):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", [
            _interaction(1.0, "complete one", "c1"),
            '{"eventName": "chatInteraction", "timestamp": 2.0, "prompt": "trunc',
        ])
        result = f.convert()
        self.assertEqual(result["report"]["imported_turn_count"], 1)
        self.assertEqual(result["report"]["malformed_line_count"], 1)
        self.assertEqual(result["report"]["coverage"], "partial")


class ReactionEventTypingTests(unittest.TestCase):
    """Feedback/outcome are typed events paired only by exact content hash."""

    def _fixture(self, interactions, feedback=(), outcomes=()):
        f = _DevData()
        self.addCleanup(f.cleanup)
        f.write("chatInteraction.jsonl", list(interactions))
        if feedback:
            f.write("chatFeedback.jsonl", list(feedback))
        if outcomes:
            f.write("editOutcome.jsonl", list(outcomes))
        return f

    def test_feedback_is_a_typed_event_with_source_pointer(self):
        f = self._fixture(
            [_interaction(1.0, "p", "c")],
            [{ "eventName": "chatFeedback", "timestamp": 2.0, "prompt": "p",
               "completion": "c", "feedback": "thumbsUp", "sessionId": "s1"}],
        )
        report = f.convert()["report"]
        self.assertEqual(report["reaction_event_types"]["chatFeedback"],
                         "conversation_feedback")
        event = report["reaction_events"]["chatFeedback"][0]
        self.assertEqual(event["event_type"], "conversation_feedback")
        self.assertEqual(event["source_pointer"]["file"], "chatFeedback.jsonl")
        self.assertIsInstance(event["source_pointer"]["line"], int)
        self.assertEqual(len(event["source_pointer"]["event_hash"]), 64)
        self.assertEqual(event["source_pointer"]["identity_source"], "adapter_derived")

    def test_feedback_pairs_by_exact_content_hash(self):
        f = self._fixture(
            [_interaction(1.0, "the prompt", "the completion")],
            [{"eventName": "chatFeedback", "timestamp": 99.0,
              "prompt": "the prompt", "completion": "the completion",
              "feedback": "thumbsUp", "sessionId": "s1"}],
        )
        event = f.convert()["report"]["reaction_events"]["chatFeedback"][0]
        self.assertEqual(event["exact_pairing"]["state"], "exact_content_match")
        self.assertTrue(event["exact_pairing"]["turn_id"].startswith("adapter-turn-"))

    def test_feedback_with_different_text_is_unpaired_not_proximity_paired(self):
        # Same session and adjacent timestamp, but different content: must NOT pair.
        f = self._fixture(
            [_interaction(1.0, "the prompt", "the completion")],
            [{"eventName": "chatFeedback", "timestamp": 1.5,
              "prompt": "something else", "completion": "different",
              "feedback": "thumbsUp", "sessionId": "s1"}],
        )
        event = f.convert()["report"]["reaction_events"]["chatFeedback"][0]
        self.assertEqual(event["exact_pairing"]["state"], "unpaired")
        self.assertNotIn("turn_id", event["exact_pairing"])

    def test_ambiguous_duplicate_content_reports_all_matches(self):
        same = _interaction(5.0, "dup prompt", "dup completion")
        f = self._fixture(
            [same, dict(same)],
            [{"eventName": "chatFeedback", "timestamp": 6.0,
              "prompt": "dup prompt", "completion": "dup completion",
              "feedback": "thumbsDown", "sessionId": "s1"}],
        )
        event = f.convert()["report"]["reaction_events"]["chatFeedback"][0]
        self.assertEqual(event["exact_pairing"]["state"],
                         "ambiguous_multiple_exact_matches")
        self.assertEqual(len(event["exact_pairing"]["turn_ids"]), 2)

    def test_outcome_filepath_does_not_pair_or_bind(self):
        f = self._fixture(
            [_interaction(1.0, "p", "c")],
            outcomes=[{"eventName": "editOutcome", "timestamp": 2.0,
                       "prompt": "unrelated", "completion": "unrelated",
                       "accepted": True, "filepath": "app/notes_panel.py",
                       "sessionId": "s1"}],
        )
        event = f.convert()["report"]["reaction_events"]["editOutcome"][0]
        self.assertEqual(event["event_type"], "edit_outcome")
        # Filepath present as evidence, but never a binding or pairing key.
        self.assertEqual(event["filepath"], "app/notes_panel.py")
        self.assertEqual(event["candidate_binding"], "unbound")
        self.assertEqual(event["exact_pairing"]["state"], "unpaired")

    def test_accepted_outcome_is_not_functional_success(self):
        f = self._fixture(
            [_interaction(1.0, "p", "c")],
            outcomes=[{"eventName": "editOutcome", "timestamp": 2.0,
                       "prompt": "p", "completion": "c", "accepted": True,
                       "filepath": "app/notes_panel.py", "code": "SNAP",
                       "sessionId": "s1"}],
        )
        result = f.convert()
        event = result["report"]["reaction_events"]["editOutcome"][0]
        self.assertEqual(event["source_reported_label"], "accepted")
        self.assertFalse(event["establishes_functional_success"])
        self.assertEqual(event["independent_verification"], "not_established")
        # Paired by content, yet still not a success claim.
        self.assertEqual(event["exact_pairing"]["state"], "exact_content_match")
        self.assertTrue(result["report"]["acceptance_is_not_functional_success"])
        # Code snapshot still excluded.
        self.assertNotIn("SNAP", json.dumps(result["bundle"]))
        self.assertFalse(event["code_snapshot_retained"])

    def test_typed_feedback_is_persisted_but_not_fabricated_as_user_text(self):
        f = self._fixture(
            [_interaction(1.0, "p", "c")],
            [{"eventName": "chatFeedback", "timestamp": 2.0, "prompt": "p",
              "completion": "c", "feedback": "thumbsUp", "sessionId": "s1"}],
        )
        bundle = f.convert()["bundle"]
        workspace = f.root / "ws"
        workspace.mkdir()
        path = f.root / "b.json"
        path.write_text(json.dumps(bundle))
        import_conversation_bundle(workspace, path)
        history = json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text())
        turns = [h for h in history if h["event_type"] == "conversation_turn"]
        evidence = [h for h in history if h["event_type"] == "conversation_feedback"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["source_reported_label"], "thumbsUp")
        self.assertFalse(evidence[0]["establishes_functional_success"])
        self.assertEqual(evidence[0]["candidate_binding"], "unbound")
        self.assertEqual(evidence[0]["timestamp_state"], "source_timestamp")
        index = build_index(history)
        self.assertEqual(len(index["threads"]["s1"]["events"]), 2)
        self.assertEqual(index["evidence_event_count"], 1)
        episode = build_conversation_episodes(index, limit=None)["episodes"][0]
        self.assertEqual(len(episode["typed_evidence_events"]), 1)
        reaction = episode["typed_evidence_events"][0]
        self.assertEqual(reaction["event_type"], "conversation_feedback")
        self.assertEqual(reaction["source_reported_label"], "thumbsUp")
        self.assertEqual(reaction["candidate_binding"], "unbound")
        self.assertEqual(reaction["implementation_causality"], "not_established")

    def test_ambiguous_typed_feedback_is_retained_but_not_attached_to_either_episode(self):
        duplicate = _interaction(1.0, "same", "answer", session="s1")
        f = self._fixture(
            [duplicate, dict(duplicate)],
            [{"eventName": "chatFeedback", "timestamp": 2.0,
              "prompt": "same", "completion": "answer",
              "feedback": "thumbsDown", "sessionId": "s1"}],
        )
        bundle = f.convert()["bundle"]
        self.assertEqual(bundle["evidence_events"][0]["exact_pairing"]["state"],
                         "ambiguous_multiple_exact_matches")
        workspace = f.root / "ws"
        workspace.mkdir()
        path = f.root / "ambiguous.json"
        path.write_text(json.dumps(bundle))
        import_conversation_bundle(workspace, path)
        index = build_index(json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text()))
        episodes = build_conversation_episodes(index, limit=None)["episodes"]
        self.assertEqual(len(index["evidence_events"]), 1)
        self.assertEqual(sum(bool(row["typed_evidence_events"]) for row in episodes), 0)

    def test_typed_feedback_and_edit_outcome_follow_exact_candidate_episode(self):
        candidate_id = "PECS_ID:app.PDFViewer.render"
        completion = (
            "Updated the render behavior.\n"
            f"<!-- PECS_OBJECT_IDS: {candidate_id} -->"
        )
        f = self._fixture(
            [_interaction(10.0, "Improve PDF viewer rendering", completion)],
            [{"eventName": "chatFeedback", "timestamp": 12.0,
              "prompt": "Improve PDF viewer rendering", "completion": completion,
              "feedback": "thumbsUp", "sessionId": "s1"}],
            outcomes=[{"eventName": "editOutcome", "timestamp": 13.0,
                       "prompt": "Improve PDF viewer rendering", "completion": completion,
                       "accepted": True, "filepath": "pdf_viewer.py", "sessionId": "s1"}],
        )
        bundle = f.convert()["bundle"]
        workspace = f.root / "ws"
        workspace.mkdir()
        path = f.root / "typed.json"
        path.write_text(json.dumps(bundle))
        first = import_conversation_bundle(workspace, path)
        second = import_conversation_bundle(workspace, path)
        self.assertEqual(first["evidence_events_imported"], 2)
        self.assertEqual(second["evidence_events_imported"], 0)

        history = json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text())
        index = build_index(history)
        self.assertEqual(index["message_count"], 2)
        self.assertEqual(index["evidence_event_count"], 2)
        episode = build_conversation_episodes(index, query="PDF viewer rendering", limit=None)["episodes"][0]
        self.assertEqual(episode["candidate_binding"]["object_ids"], [candidate_id])
        typed = episode["typed_evidence_events"]
        self.assertEqual({row["event_type"] for row in typed},
                         {"conversation_feedback", "edit_outcome"})
        feedback = next(row for row in typed if row["event_type"] == "conversation_feedback")
        outcome = next(row for row in typed if row["event_type"] == "edit_outcome")
        self.assertEqual(feedback["source_reported_label"], "thumbsUp")
        self.assertEqual(outcome["source_reported_label"], "accepted")
        self.assertEqual(outcome["reported_path"], "pdf_viewer.py")
        self.assertEqual(outcome["candidate_binding"], "unbound")
        self.assertFalse(outcome["establishes_functional_success"])
        self.assertEqual(outcome["implementation_causality"], "not_established")
        self.assertEqual(outcome["independent_verification"], "not_established")
        self.assertEqual(outcome["exact_pairing"]["basis"],
                         "exact_prompt_completion_content_hash")

    def test_feedback_without_interaction_is_preserved_as_unpaired_sidecar(self):
        f = self._fixture(
            [],
            [{"eventName": "chatFeedback", "timestamp": 12.0,
              "prompt": "missing prompt", "completion": "missing completion",
              "feedback": "thumbsDown", "sessionId": "s1"}],
        )
        bundle = f.convert()["bundle"]
        self.assertEqual(bundle["threads"], [])
        self.assertEqual(bundle["evidence_events"][0]["exact_pairing"]["state"], "unpaired")
        workspace = f.root / "ws"
        workspace.mkdir()
        path = f.root / "sidecar.json"
        path.write_text(json.dumps(bundle))
        self.assertEqual(import_conversation_bundle(workspace, path)["evidence_events_imported"], 1)
        index = build_index(json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text()))
        self.assertEqual(index["thread_count"], 0)
        self.assertEqual(index["evidence_event_count"], 1)
        self.assertEqual(index["evidence_events"][0]["exact_pairing"]["state"], "unpaired")

    def test_candidate_reference_can_retrieve_typed_sidecar_without_code_binding(self):
        completion = "I updated the renderer."
        f = self._fixture(
            [_interaction(10.0, "Improve PDF viewer rendering", completion)],
            [{"eventName": "chatFeedback", "timestamp": 12.0,
              "prompt": "Improve PDF viewer rendering", "completion": completion,
              "feedback": "thumbsDown", "sessionId": "s1"}],
        )
        bundle = f.convert()["bundle"]
        workspace = f.root / "ws"
        workspace.mkdir()
        path = f.root / "inferred.json"
        path.write_text(json.dumps(bundle))
        import_conversation_bundle(workspace, path)
        index = build_index(json.loads((workspace / ".pecs" / "ai_chat_history.json").read_text()))
        episodes = build_conversation_episodes(index, query="PDF viewer rendering", limit=None)["episodes"]
        result = candidate_episode_associations_by_node(
            index,
            [{"node_id": "PECS_ID:pdf_viewer.PDFViewer.render",
              "file": "pdf_viewer.py", "probable_method": "render"}],
            episodes,
            query="PDF viewer rendering",
        )
        association = result["PECS_ID:pdf_viewer.PDFViewer.render"]["episodes"][0]
        self.assertEqual(association["identity"], "not_established")
        self.assertEqual(association["implementation_causality"], "not_established")
        typed = association["typed_evidence_events"][0]
        self.assertEqual(typed["source_reported_label"], "thumbsDown")
        self.assertEqual(typed["candidate_binding"], "unbound")
        self.assertFalse(typed["establishes_functional_success"])

    def test_no_causality_is_inferred_from_pairing(self):
        f = self._fixture(
            [_interaction(1.0, "p", "c")],
            [{"eventName": "chatFeedback", "timestamp": 2.0, "prompt": "p",
              "completion": "c", "feedback": "thumbsUp", "sessionId": "s1"}],
        )
        report = f.convert()["report"]
        self.assertFalse(report["causality_inferred"])
        self.assertIn("exact prompt+completion content hash only",
                      report["reaction_pairing_rule"])


if __name__ == "__main__":
    unittest.main()
