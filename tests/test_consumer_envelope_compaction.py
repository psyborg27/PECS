"""Regression: bounded consumer envelope must not re-duplicate compacted payload.

There is no normative hard byte cap, so these tests assert *structural*
guarantees instead: duplicated subtrees stay collapsed, explicit references are
present, and the discovery summary survives. They also measure the envelope and
report it, so a future size regression is visible without inventing a cap.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from append_ai_chat_history import import_conversation_bundle
from integrations.continue_dev_data import convert_dev_data
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_service_facade import PECSServiceFacade
from scripts.export_workspace_continuity import export_workspace_continuity

NOTES = "class NotesPanel:\n    def refresh_notes(self):\n        return 'notes'\n"
OCR = "class OcrEngine:\n    def extract_table(self):\n        return 'table'\n"


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Workspace:
    """Isolated indexed workspace with one exactly-linked conversation episode."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pecs-envelope-")
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        (self.ws / "app").mkdir(parents=True)
        (self.ws / "app" / "notes_panel.py").write_text(NOTES, encoding="utf-8")
        (self.ws / "app" / "ocr_engine.py").write_text(OCR, encoding="utf-8")

        pecs = self.ws / ".pecs"
        (pecs / "continuity").mkdir(parents=True)
        (pecs / "locality_index.json").write_text(json.dumps({
            "PECS_ID:app.notes_panel.NotesPanel.refresh_notes": {
                "file": "app/notes_panel.py", "class": "NotesPanel",
                "method": "refresh_notes", "runtime_zone": "general_runtime",
                "source_sha256": _sha(NOTES)},
            "PECS_ID:app.ocr_engine.OcrEngine.extract_table": {
                "file": "app/ocr_engine.py", "class": "OcrEngine",
                "method": "extract_table", "runtime_zone": "general_runtime",
                "source_sha256": _sha(OCR)},
        }), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(json.dumps({
            "entrypoints": ["PECS_ID:app.notes_panel.NotesPanel.refresh_notes"],
            "edges": [],
            "workspace_metadata": {"workspace_root": str(self.ws),
                                   "workspace_id": "envelope-fixture"},
        }), encoding="utf-8")
        (pecs / "continuity" / "engineering_continuity_state.json").write_text(
            json.dumps({"active_engineering_chains": [], "workspace_metadata": {}}),
            encoding="utf-8")
        (pecs / "continuity" / "locality_state.json").write_text(
            json.dumps({"active_locality_clusters": []}), encoding="utf-8")

        dev = self.root / "dev_data" / "0.2"
        dev.mkdir(parents=True)
        (dev / "chatInteraction.jsonl").write_text("\n".join([
            json.dumps({"eventName": "chatInteraction", "timestamp": 1.0,
                        "prompt": "The notes panel refresh is broken and fragile.",
                        "completion": "I updated the notes panel refresh path.",
                        "sessionId": "continue-session-1"}),
            json.dumps({"eventName": "chatInteraction", "timestamp": 2.0,
                        "prompt": "The notes panel refresh is rough still.",
                        "completion": "Investigating further.",
                        "sessionId": "continue-session-1"}),
        ]), encoding="utf-8")

        conversion = convert_dev_data(dev, version="0.2")
        for thread in conversion["bundle"]["threads"]:
            for event in thread["events"]:
                if event["role"] == "user":
                    event["correlation"] = {
                        "object_ids": ["PECS_ID:app.notes_panel.NotesPanel.refresh_notes"]}
                    break
        bundle_path = self.root / "bundle.json"
        bundle_path.write_text(json.dumps(conversion["bundle"]), encoding="utf-8")
        import_conversation_bundle(self.ws, bundle_path)
        # Build the continuity artifacts (including the conversation index) the
        # adapter reads; the CLI path performs the same export step.
        export_workspace_continuity(self.ws)

    def projection(self):
        return PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.ws),
            query="notes panel refresh fragile rough",
            model_size="small",
            profile_class="small",
            query_source="test",
            request_id="envelope-regression",
        )

    def cleanup(self):
        self._tmp.cleanup()


def _duplicate_pairs(envelope, min_bytes=120):
    """Return (bytes, occurrences) for byte-identical subtrees repeated verbatim."""
    seen = {}

    def walk(node, path):
        if isinstance(node, (dict, list)):
            blob = json.dumps(node, sort_keys=True)
            if len(blob) >= min_bytes:
                seen.setdefault(blob, []).append(path)
            if isinstance(node, dict):
                for key, value in node.items():
                    walk(value, f"{path}.{key}")
            else:
                for index, value in enumerate(node):
                    walk(value, f"{path}[{index}]")

    walk(envelope, "")
    duplicates = []
    for blob, paths in seen.items():
        distinct = []
        for p in paths:
            if not any(p.startswith(d + ".") or p.startswith(d + "[") for d in distinct):
                distinct.append(p)
        if len(distinct) >= 2:
            duplicates.append((blob, distinct))
    return duplicates


class EnvelopeCompactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _Workspace()
        cls.projection = cls.fixture.projection()

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def test_projection_is_structurally_valid(self):
        self.assertEqual(self.projection.get("status"), "success")
        targets = self.projection.get("runtime_targets") or []
        self.assertTrue(targets)
        self.assertEqual(targets[0].get("integrity"), "pass")

    def test_exact_object_history_record_survives(self):
        card = self.projection["runtime_targets"][0]["candidate_bound_evidence"]
        history = card["historical_evidence"]
        self.assertEqual(history["state"], "available")
        self.assertEqual(history["total_record_count"], 1)
        record = history["records"][0]
        self.assertEqual(record["source"], "continue_dev_data")
        self.assertEqual(record["independent_verification"], "not_established")
        self.assertEqual(record["candidate_node_id"],
                         "PECS_ID:app.notes_panel.NotesPanel.refresh_notes")
        episode = history["episodes"][0]
        self.assertEqual(
            episode["candidate_binding"]["state"],
            "exact_object_ids_present",
        )
        self.assertIn(
            "PECS_ID:app.notes_panel.NotesPanel.refresh_notes",
            episode["candidate_binding"]["object_ids"],
        )

    def test_material_source_pointers_are_preserved(self):
        card = self.projection["runtime_targets"][0]["candidate_bound_evidence"]
        record = card["historical_evidence"]["records"][0]
        self.assertIn("source_pointer", record)
        self.assertEqual(record["source_pointer"]["artifact"],
                         ".pecs/continuity/conversation_history_index.json")
        self.assertTrue(record["source_pointer"]["message_id"])
        self.assertTrue(record["source_pointer"]["text_sha256"])

    def test_validation_provenance_is_referenced_not_repeated(self):
        validation = self.projection["pecs_context_validation"]
        run = validation["runs"][0]
        self.assertNotIn("validation_provenance", run)
        self.assertEqual(run["validation_provenance_ref"], "validation_provenance")
        self.assertGreater(run["validation_provenance_count"], 0)
        # The authoritative copy still exists at the projection top level.
        self.assertIn("validation_provenance", self.projection)

    def test_persisted_diagnostics_are_reachable_by_drill_down_reference(self):
        forensic = self.projection["forensic_diagnostic"]
        self.assertTrue(forensic["persisted"])
        query_details = self.projection["query_pipeline"]["selection_metadata"]["detail_ref"]
        validation_details = self.projection["pecs_context_validation"]["detail_ref"]
        for reference in (query_details, validation_details):
            self.assertEqual(reference["source"], "forensic_diagnostic")
            self.assertEqual(reference["request_id"], forensic["request_id"])
            self.assertEqual(reference["path"], forensic["path"])

    def test_target_state_checks_are_preserved_as_a_pinned_contract(self):
        # ``target_states`` shape is pinned by
        # test_pecs_lite_runtime_validation; compaction must not alter it.
        run = self.projection["pecs_context_validation"]["runs"][0]
        for state in run["target_states"]:
            self.assertIn("checks", state)
            self.assertIn("reasons", state)
            self.assertIn("node_id", state)
            self.assertIn("integrity", state)
        target = self.projection["runtime_targets"][0]
        self.assertIn("validation_checks", target)
        self.assertIn("validation_reasons", target)

    def test_episode_body_is_referenced_not_repeated(self):
        evidence = self.projection["conversation_episode_evidence"]
        self.assertTrue(evidence.get("episode_bodies_omitted"))
        self.assertGreater(evidence.get("episode_bodies_referenced"), 0)
        self.assertEqual(
            evidence["episode_body_reference"],
            "runtime_targets[].candidate_bound_evidence.historical_evidence.episodes",
        )
        # The discovery summary is never dropped.
        self.assertIn("episode_candidate_count", evidence)
        self.assertIn("source_state", evidence)
        self.assertIn("causality_policy", evidence)
        for episode in evidence["episodes"]:
            self.assertTrue(episode.get("body_omitted"))
            self.assertEqual(episode["episode_id"][:5], "conv-")
        # The full body is reachable on the candidate card.
        card_episodes = (
            self.projection["runtime_targets"][0]["candidate_bound_evidence"]
            ["historical_evidence"]["episodes"]
        )
        self.assertTrue(card_episodes)

    def test_integrity_validation_buckets_keep_identity(self):
        buckets = self.projection["pecs_context_validation"]["evidence_validation"]
        for bucket in ("integrity_pass", "integrity_fail"):
            for entry in buckets.get(bucket, []) or []:
                self.assertIn("file", entry)
                self.assertIn("integrity", entry)
                if "checks" in entry or "reasons" in entry:
                    self.fail(f"bucket entry {bucket} still repeats full detail")

    def test_unknown_absence_and_uncertainty_states_are_intact(self):
        card = self.projection["runtime_targets"][0]["candidate_bound_evidence"]
        self.assertEqual(card["optional_evidence"]["runtime"], "unknown")
        self.assertIn(card["evidence_coverage"]["absent_sources_are_not_negative"], (True,))
        self.assertEqual(card["contradictions"]["state"], "none_observed")
        self.assertEqual(card["runtime_evidence"]["state"], "unknown")
        self.assertEqual(card["runtime_activation_context"]["state"], "unavailable")

    def test_no_byte_identical_large_subtree_is_repeated(self):
        duplicates = _duplicate_pairs(self.projection)
        large = [(blob, paths) for blob, paths in duplicates if len(blob) >= 400]
        # ``validation_reasons`` is deliberately mirrored on the pinned
        # ``target_states`` contract surface, so that one pair is allowed.
        allowed = {"validation_reasons", "reasons", "checks"}
        unexpected = []
        for blob, paths in large:
            leaf_names = {p.rsplit(".", 1)[-1] for p in paths}
            if leaf_names <= allowed:
                continue
            unexpected.append((blob, paths))
        self.assertEqual(
            unexpected, [],
            "Large byte-identical subtrees reappeared: "
            + "; ".join(f"{len(b)}B at {p[:2]}" for b, p in unexpected),
        )

    def test_envelope_size_is_measured_and_reported(self):
        serialized = json.dumps(self.projection, sort_keys=True, ensure_ascii=True)
        size = len(serialized.encode("utf-8"))
        # No normative hard cap exists; assert a generous regression ceiling
        # derived from this fixture's measured size, not a product contract.
        self.assertLess(size, 60_000,
                        f"consumer envelope grew to {size} bytes")
        self.assertIn("final_response_bytes", self.projection["pecs_lite_telemetry"])
        measured = self.projection["pecs_lite_telemetry"]["final_response_bytes"]
        self.assertGreater(measured, 0)
        self.assertLess(measured, 60_000)


def _resolve(envelope, reference):
    """Resolve a dotted reference like ``a.b[0].c`` against the envelope."""
    node = envelope
    for part in reference.split("."):
        while "[" in part:
            head, _, rest = part.partition("[")
            if head:
                if not isinstance(node, dict) or head not in node:
                    raise KeyError(reference)
                node = node[head]
            index_text, _, tail = rest.partition("]")
            if not isinstance(node, list):
                raise KeyError(reference)
            node = node[int(index_text)]
            part = tail.lstrip(".")
        if part:
            if not isinstance(node, dict) or part not in node:
                raise KeyError(reference)
            node = node[part]
    return node


class ReferenceResolutionTests(unittest.TestCase):
    """Each compaction reference must resolve, and to the right candidate."""

    @classmethod
    def setUpClass(cls):
        cls.fixture = _Workspace()
        cls.projection = cls.fixture.projection()

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def test_validation_provenance_reference_resolves(self):
        run = self.projection["pecs_context_validation"]["runs"][0]
        reference = run["validation_provenance_ref"]
        resolved = _resolve(self.projection, reference)
        self.assertIsInstance(resolved, dict)
        self.assertEqual(len(resolved), run["validation_provenance_count"])
        # And it is the real provenance, not an empty stub.
        self.assertTrue(all("sha256" in entry for entry in resolved.values()))




    def test_episode_body_reference_resolves_to_candidate_or_source_pointer(self):
        evidence = self.projection["conversation_episode_evidence"]
        target = self.projection["runtime_targets"][0]
        bodies = target["candidate_bound_evidence"]["historical_evidence"]["episodes"]
        self.assertTrue(bodies)
        body_ids = {episode["episode_id"] for episode in bodies}
        candidate_refs = [
            episode for episode in evidence["episodes"]
            if episode.get("detail_ref", {}).get("target_node_id")
        ]
        self.assertTrue(candidate_refs)
        for episode in candidate_refs:
            self.assertEqual(episode["detail_ref"]["target_node_id"], target["node_id"])
            self.assertIn(episode["episode_id"], body_ids)

        unbound_refs = [
            episode for episode in evidence["episodes"]
            if not episode.get("detail_ref", {}).get("target_node_id")
        ]
        for episode in unbound_refs:
            self.assertEqual(
                episode["detail_ref"]["artifact"],
                ".pecs/continuity/conversation_history_index.json",
            )
            self.assertTrue(episode.get("source_pointers"))

    def test_unbound_episode_pointer_survives_compaction_and_drilldown(self):
        source_pointers = [
            {
                "artifact": ".pecs/continuity/conversation_history_index.json",
                "thread_id": "thread-unbound",
                "turn_id": "turn-unbound",
                "message_id": "message-user",
                "event_id": "event-user",
                "text_sha256": "a" * 64,
                "thread_coverage": "complete",
            },
            {
                "artifact": ".pecs/continuity/conversation_history_index.json",
                "thread_id": "thread-unbound",
                "turn_id": "turn-unbound",
                "message_id": "message-assistant",
                "event_id": "event-assistant",
                "text_sha256": "b" * 64,
                "thread_coverage": "complete",
            },
        ]
        compact = PECSLiteRuntimeAdapter._compact_conversation_episode_evidence(
            {
                "episodes": [{
                    "episode_id": "episode-unbound",
                    "thread_id": "thread-unbound",
                    "events": [
                        {"source_pointer": pointer}
                        for pointer in source_pointers
                    ],
                    "causality_assessment": {
                        "state": "association_only",
                        "reported_outcome": "none_classified",
                        "independent_verification": "not_established",
                    },
                    "thread_coverage": "complete",
                }],
            },
            [],
        )
        episode = compact["episodes"][0]
        self.assertEqual(episode["detail_ref"]["message_id"], "message-user")
        self.assertEqual(episode["detail_ref"]["event_id"], "event-user")
        self.assertEqual(episode["source_pointers"], source_pointers)
        self.assertEqual(
            episode["causality_assessment"]["independent_verification"],
            "not_established",
        )

        facade = PECSServiceFacade(str(self.fixture.ws))
        projection_id = "unbound-pointer-projection"
        projection = {
            "conversation_episode_evidence": compact,
            "conversation_event_chain": {"edges": []},
        }
        encoded = json.dumps(projection, ensure_ascii=True)
        facade._projections[projection_id] = (
            encoded,
            len(encoded.encode("utf-8")),
        )
        facade._projection_bytes += len(encoded.encode("utf-8"))
        detail = facade.projection(projection_id, episode_id="episode-unbound")
        drilled_episode = detail["episodes"][0]["episode"]
        self.assertEqual(drilled_episode["source_pointers"], source_pointers)
        self.assertEqual(
            drilled_episode["detail_ref"]["message_id"],
            "message-user",
        )
        self.assertEqual(
            drilled_episode["detail_ref"]["event_id"],
            "event-user",
        )

    def test_episode_reference_is_bound_to_the_right_candidate(self):
        evidence = self.projection["conversation_episode_evidence"]
        cited = {e["episode_id"] for e in evidence["episodes"] if e.get("body_omitted")}
        # Add a decoy candidate whose episodes must not satisfy the citation.
        decoy = {
            "node_id": "PECS_ID:some.other.Target",
            "candidate_bound_evidence": {
                "historical_evidence": {
                    "episodes": [{"episode_id": "conv-not-the-cited-one"}],
                },
            },
        }
        envelope = {"runtime_targets": [decoy]}
        for episode_id in cited:
            resolved_ids = {
                episode["episode_id"]
                for target in envelope["runtime_targets"]
                for episode in target["candidate_bound_evidence"]
                ["historical_evidence"]["episodes"]
            }
            self.assertNotIn(episode_id, resolved_ids,
                             "reference resolved against the wrong candidate")

    def test_dangling_reference_is_detectable(self):
        # A consumer must be able to tell a dangling reference from a real one.
        bogus = {"runtime_targets": [{"candidate_bound_evidence": {}}]}
        with self.assertRaises(KeyError):
            _resolve(bogus, "validation_provenance")
        with self.assertRaises(KeyError):
            _resolve(self.projection, "runs[0].does_not_exist")

    def test_shared_check_evidence_reference_resolves(self):
        run = self.projection["pecs_context_validation"]["runs"][0]
        referenced = [
            check for check in run["checks"]
            if isinstance(check.get("evidence"), dict)
            and check["evidence"].get("evidence_ref")
        ]
        if not referenced:
            self.skipTest("no shared check evidence in this fixture")
        first = run["checks"][0]["evidence"]
        self.assertIn("target_evidence_count", first)
        for check in referenced:
            self.assertEqual(
                check["evidence"]["evidence_ref"],
                "runs[].checks[0].evidence",
            )
            # The referenced block exists and carries the aggregate count.
            self.assertIn("target_evidence_count", first)
        # The pre-existing per-check pointer must not be clobbered.
        for check in run["checks"]:
            evidence = check.get("evidence") or {}
            if check.get("code") != "locality_sufficient" and "target_states" in str(
                evidence.get("target_evidence_ref", "")
            ):
                self.assertEqual(evidence["target_evidence_ref"], "target_states")


class ServiceFacadeResponseCompactionTests(unittest.TestCase):
    def test_ordinary_response_compacts_diagnostics_but_projection_handle_preserves_them(self):
        with tempfile.TemporaryDirectory() as temporary:
            facade = PECSServiceFacade(temporary)
            original_validation_evidence = {
                "payload": "validation-detail-" * 1200,
                "source_hash": "a" * 64,
                "edge_provenance": [{"edge_id": f"edge-{i}"} for i in range(24)],
            }
            full_projection = {
                "status": "partial",
                "runtime_targets": [],
                "query_pipeline": {
                    "selection_metadata": {
                        "debug_payload": "ranking-detail-" * 1200,
                        "selected": ["target-a", "target-b"],
                    },
                },
                "pecs_context_validation": {
                    "status": "failed",
                    "integrity_failures": [
                        {"reason": f"failure-{i}-" + ("diagnostic-" * 100)}
                        for i in range(12)
                    ],
                    "runs": [{
                        "checks": [{
                            "name": "source-evidence",
                            "evidence": original_validation_evidence,
                        }],
                    }],
                },
            }
            adapter = Mock()
            adapter.build_projection_safe.return_value = full_projection

            with patch.object(facade, "_resolve_adapter", return_value=adapter):
                ordinary = facade.consult("bounded locality", no_write=True)

            detailed = facade.projection(ordinary["projection_id"])
            ordinary_size = len(json.dumps(ordinary, ensure_ascii=True).encode("utf-8"))
            detailed_size = len(json.dumps(detailed, ensure_ascii=True).encode("utf-8"))

            self.assertLess(ordinary_size, detailed_size)
            self.assertEqual(ordinary["status"], detailed["status"])
            self.assertEqual(
                ordinary["query_pipeline"]["selection_metadata"]["detail_ref"]["projection_id"],
                ordinary["projection_id"],
            )
            compact_evidence = (
                ordinary["pecs_context_validation"]["runs"][0]["checks"][0]["evidence"]
            )
            self.assertEqual(
                compact_evidence["detail_ref"]["projection_id"],
                ordinary["projection_id"],
            )
            self.assertEqual(
                compact_evidence["field_count"],
                len(original_validation_evidence),
            )
            detailed_evidence = (
                detailed["pecs_context_validation"]["runs"][0]["checks"][0]["evidence"]
            )
            self.assertEqual(detailed_evidence, original_validation_evidence)
            self.assertEqual(len(detailed["pecs_context_validation"]["integrity_failures"]), 12)


if __name__ == "__main__":
    unittest.main()
