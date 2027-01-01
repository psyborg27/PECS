import json
import unittest
from unittest.mock import patch

from integrations.consumer_output import compact_consult_result, failure_consult_result
from integrations.pecs_service_facade import PECSServiceFacade


class ConsumerOutputTests(unittest.TestCase):
    def test_candidate_specific_chat_read_keeps_source_pointer_and_uncertainty(self):
        card = {
            "status": "success",
            "locality_assessment": {"state": "candidate", "acceptance_state": "not_established"},
            "candidate_coverage": {"omitted": 0},
            "history_evidence": {"source_state": "ingested", "candidate_linkage": "not_established"},
            "producer_currentness": {
                "state": "producer_revision_mismatch",
                "reason": "producer fingerprint mismatch",
            },
            "candidates": [{
                "candidate_id": "node-viewer", "tier": "primary", "symbol": "Viewer.open",
                "source": {"absolute_path": "/workspace/viewer.py", "range": {"start": 10, "end": 20}, "sha256": "b" * 64},
                "score": 8, "evidence": {"physical": "verified_current", "history": "inferred_available"},
                "wiring": "static_route:1;runtime:unknown",
                "history_reads": [{
                    "episode_id": "episode-1", "association_type": "reported_code_reference",
                    "reported_outcome": "user_reported_regression",
                    "outcome_scope": "episode_level_unattributed",
                    "source_pointer": {"thread_id": "thread-1", "turn_id": "turn-2", "message_id": "message-3", "text_sha256": "c" * 64},
                    "identity": "not_established", "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                    "uncertainty": "The report is not proof of a candidate edit or causal outcome.",
                    "typed_evidence_events": [{
                        "event_id": "feedback-1",
                        "event_type": "conversation_feedback",
                        "source_reported_label": "thumbsUp",
                        "exact_pairing": {"basis": "exact_prompt_completion_content_hash"},
                        "source_pointer": {
                            "file": "chatFeedback.jsonl", "line": 4,
                            "event_hash": "e" * 64,
                        },
                    }],
                }],
            }],
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "success"}, projection_id="projection")
        self.assertEqual(value["candidates"][0]["history_read_refs"], ["history-1"])
        read = value["candidate_history_reads"][0]
        self.assertEqual(read["source_pointer"]["message_id"], "message-3")
        self.assertEqual(read["source_pointer"]["text_sha256"], "c" * 64)
        self.assertEqual(read["reported_outcome"], "user_reported_regression")
        self.assertEqual(read["identity"], "not_established")
        self.assertEqual(read["causality"], "not_established")
        self.assertEqual(read["verification"], "not_established")
        self.assertIn("not proof", read["uncertainty"])
        self.assertEqual(value["producer_currentness"]["state"],
                         "producer_revision_mismatch")
        typed = read["typed_evidence_events"][0]
        self.assertEqual(typed["event_type"], "conversation_feedback")
        self.assertEqual(typed["label"], "thumbsUp")
        self.assertEqual(typed["candidate_binding"], "unbound")
        self.assertEqual(typed["source_pointer"]["file"], "chatFeedback.jsonl")
        self.assertEqual(typed["causality"], "not_established")
        self.assertEqual(typed["verification"], "not_established")
        self.assertLessEqual(len(json.dumps(value, ensure_ascii=True).encode()), 3000)

    def test_shared_chat_citation_is_deduplicated_but_episode_binding_stays_per_candidate(self):
        common = {
            "association": "reported_code_reference",
            "reported_outcome": "user_reported_rejection",
            "outcome_scope": "episode_level_unattributed",
            "source_pointer": {"thread_id": "t1", "turn_id": "u1", "message_id": "m1", "text_sha256": "d" * 64},
            "identity": "not_established", "causality": "not_established",
            "verification": "not_established", "uncertainty": "Reference only; no edit causality established.",
        }
        candidates = []
        for index, episode_id in enumerate(("episode-a", "episode-b"), 1):
            candidates.append({
                "candidate_id": f"candidate-{index}", "tier": "primary", "symbol": f"Module.f{index}",
                "source": {"absolute_path": f"/workspace/m{index}.py", "range": {"start": 10, "end": 20}, "sha256": str(index) * 64},
                "score": 8 - index, "evidence": {"physical": "verified_current", "topology": "supported", "runtime": "unknown"},
                "wiring": "static_route:1;runtime:unknown",
                "history_reads": [{**common, "episode_id": episode_id}],
            })
        card = {
            "status": "success", "locality_assessment": {"state": "candidate"},
            "candidate_coverage": {"omitted": 0},
            "history_evidence": {"source_state": "ingested", "candidate_linkage": "inferred"},
            "candidates": candidates,
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "success"}, projection_id="projection")
        self.assertEqual(len(value["candidate_history_reads"]), 1)
        read = value["candidate_history_reads"][0]
        self.assertEqual(read["source_pointer"]["text_sha256"], "d" * 64)
        self.assertNotIn("candidate_episodes", read)
        self.assertEqual([row["history_read_refs"] for row in value["candidates"]], [["history-1"], ["history-1"]])
        self.assertEqual([row["history_episode_ids"] for row in value["candidates"]], [["episode-a"], ["episode-b"]])

    def test_summary_is_bounded_and_does_not_replay_query_or_projection(self):
        raw = {
            "status": "partial",
            "canonical_query": {"issue": "secret full prompt " * 2000},
            "manifest": "MANIFEST-LEAK" * 2000,
            "chat_history": "HISTORY-LEAK" * 2000,
            "diagnostics": "DIAGNOSTICS-LEAK" * 2000,
        }
        card = {
            "status": "partial",
            "locality_assessment": {"state": "insufficient_locality"},
            "grounding": {"state": "insufficient"},
            "candidate_coverage": {"omitted": 99},
            "history_evidence": {"source_state": "ingested", "candidate_linkage": "not_established"},
            "candidate_routes": {"candidate-1": [{
                "nodes": [
                    {"node_id": "caller", "path": "/workspace/src/caller.py", "range": {"start": 1, "end": 4}, "symbol": "launch"},
                    {"node_id": "candidate-1", "path": "/workspace/src/panel.py", "range": {"start": 2, "end": 7}, "symbol": "refresh"},
                ],
                "edges": [{"type": "method_call", "from_node_id": "caller", "to_node_id": "candidate-1", "callsite": "/workspace/src/caller.py:3"}],
            }]},
            "candidates": [{
                "candidate_id": "candidate-1", "tier": "provisional", "symbol": "refresh",
                "source": {"absolute_path": "/workspace/src/panel.py", "range": {"start": 2, "end": 7}, "sha256": "a" * 64},
                "score": 0.713,
                "role": "source",
                "term_coverage": {
                    "matched": ["refresh"], "unmatched": ["panel" * 5000],
                    "source_action_hits": ["enqueue"],
                    "missing_required_actions": ["add"],
                },
                "evidence": {"physical": "verified_current", "topology": "supported", "runtime": "unknown", "history": "not_established"},
                "wiring": "static_route:1;runtime:unknown",
            }],
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result(raw, projection_id="session-id")
        encoded = json.dumps(value)
        self.assertLessEqual(len(encoded.encode()), 3000)
        actual_mcp_text = json.dumps(value, ensure_ascii=True, allow_nan=False)
        wire = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": actual_mcp_text}], "isError": False,
        }}, ensure_ascii=True, allow_nan=False)
        self.assertLessEqual(len(wire.encode()), 8192)
        for forbidden in ("secret full prompt", "MANIFEST-LEAK", "HISTORY-LEAK", "DIAGNOSTICS-LEAK"):
            self.assertNotIn(forbidden, encoded)
        self.assertEqual(value["candidates"][0]["candidate_id"], "candidate-1")
        self.assertEqual(value["candidates"][0]["source"]["path"], "/workspace/src/panel.py")
        self.assertEqual(value["candidates"][0]["source"]["sha256"], "a" * 64)
        self.assertEqual(value["candidates"][0]["score"], 0.713)
        self.assertEqual(value["candidates"][0]["evidence"]["runtime"], "unknown")
        self.assertEqual(value["candidates"][0]["term_coverage"]["matched_examples"], ["refresh"])
        self.assertEqual(value["candidates"][0]["term_coverage"]["unmatched_count"], 1)
        self.assertEqual(value["candidates"][0]["term_coverage"]["static_source_call_matches"], ["enqueue"])
        self.assertEqual(value["candidates"][0]["term_coverage"]["missing_required_actions"], ["add"])
        self.assertEqual(value["candidates"][0]["directed_route"]["edges"][0]["callsite"], "/workspace/src/caller.py:3")
        self.assertIn("projection_id", value)

    def test_visible_candidate_has_only_an_exact_retained_manifest_selector(self):
        import hashlib
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path = root / "module.py"
            source_path.write_text("class Box:\n    def open(self):\n        return 1\n")
            digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
            row = {
                "candidate_id": "PECS_ID:runtime.Box.open",
                "tier": "provisional", "symbol": "Box.open",
                "source": {"absolute_path": str(source_path),
                           "range": {"start": 2, "end": 3}, "sha256": digest},
                "score": 0.5, "evidence": {},
            }
            manifest = [{
                "candidate_id": "PECS_SOURCE_ID:module.py:2-3",
                "workspace_root": str(root), "file": "module.py",
                "source_sha256": digest, "line_range": {"start": 2, "end": 3},
                "probable_class": "Box", "probable_method": "open",
            }]
            card = {"status": "partial", "candidates": [row], "candidate_coverage": {}}
            with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
                value = compact_consult_result(
                    {"status": "partial"}, projection_id="retained",
                    workspace_root=str(root), retained_manifest=manifest,
                )
            detail = value["candidates"][0]["detail"]
            self.assertEqual(detail["state"], "available_exact")
            self.assertEqual(detail["selector_id"], manifest[0]["candidate_id"])
            self.assertIn(detail["selector_id"], detail["aliases"])

            changed = dict(manifest[0], source_sha256="0" * 64)
            with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
                unavailable = compact_consult_result(
                    {"status": "partial"}, projection_id="retained",
                    workspace_root=str(root), retained_manifest=[changed],
                )
            self.assertEqual(unavailable["candidates"][0]["detail"]["state"], "unavailable")
            self.assertNotIn("drill_down", unavailable)

    def test_nested_candidate_selector_uses_its_source_root_not_service_root(self):
        import hashlib
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "auto-toc"
            child = parent / "Beta 2"
            child.mkdir(parents=True)
            source_path = child / "auto_toc_camlt.py"
            source_path.write_text("def extract_grid():\n    return []\n")
            digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
            row = {
                "candidate_id": "PECS_ID:auto_toc_camlt.extract_grid",
                "tier": "primary", "symbol": "extract_grid",
                "source": {
                    "absolute_path": str(source_path),
                    "range": {"start": 1, "end": 2}, "sha256": digest,
                },
                "score": 3,
                "term_coverage": {"matched": ["extract"]},
                "evidence": {"physical": "verified_current"},
            }
            manifest = [{
                "candidate_id": "PECS_SOURCE_ID:child-extractor",
                "candidate_aliases": [row["candidate_id"]],
                "workspace_root": str(child), "file": "auto_toc_camlt.py",
                "source_sha256": digest, "line_range": {"start": 1, "end": 2},
                "probable_class": "", "probable_method": "extract_grid",
                "node_type": "function",
            }]
            card = {
                "status": "partial", "candidates": [row], "candidate_coverage": {},
                "workspace_evidence_scope": {
                    "source_workspace": str(child), "relationship": "nested_child",
                },
            }
            with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
                value = compact_consult_result(
                    {"status": "partial"}, projection_id="retained",
                    workspace_root=str(parent), retained_manifest=manifest,
                )
            self.assertEqual(
                value["candidates"][0]["detail"]["selector_id"],
                "PECS_SOURCE_ID:child-extractor",
            )

    def test_history_cues_keep_exact_and_inferred_ids_separate_and_cited(self):
        cues = [
            {
                "episode_id": "episode-mixed",
                "reported_outcome": "rejection",
                "source_role": "user",
                "source_pointer": {
                    "thread_id": "thread-1", "turn_id": "turn-2",
                    "message_id": "message-3", "text_sha256": "a" * 64,
                },
                "candidate_linkage": "exact_and_inferred",
                "candidate_ids": ["PECS_ID:src.module.Processor.run"],
                "inferred_candidate_ids": ["PECS_ID:src.other.Processor.run"],
                "candidate_associations": [{
                    "candidate_node_id": "PECS_ID:src.module.Processor.run",
                    "association_type": "explicit_marker",
                    "association_state": "exact",
                    "identity": "assistant_marker",
                }],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
                "mixed_feedback": True,
                "signals": ["acceptance_report", "rejection"],
                "message_text": "RAW-TRANSCRIPT-SECRET",
            },
            {
                "episode_id": "episode-inferred-only",
                "reported_outcome": "acceptance_report",
                "source_role": "user",
                "source_pointer": {
                    "thread_id": "thread-4", "turn_id": "turn-5",
                    "message_id": "message-6", "text_sha256": "b" * 64,
                },
                "candidate_linkage": "inferred",
                "candidate_ids": [],
                "inferred_candidate_ids": ["PECS_ID:src.guessed.Processor.run"],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
            },
        ]
        card = {
            "status": "partial", "candidates": [], "candidate_coverage": {},
            "history_evidence": {
                "source_state": "ingested", "candidate_linkage": "not_established",
                "cues": cues, "cues_available": 2,
                "episodes": [{"episode_id": row["episode_id"]} for row in cues],
            },
        }
        raw = {
            "status": "partial", "canonical_query": {"issue": "RAW-PROMPT-SECRET"},
            "conversation_history_evidence": {"events": [{"text": "RAW-TRANSCRIPT-SECRET"}]},
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result(raw, projection_id="retained-session")
        encoded = json.dumps(value, ensure_ascii=True)
        first, second = value["history_cues"]
        self.assertEqual(first["candidate_ids"], ["PECS_ID:src.module.Processor.run"])
        self.assertEqual(first["inferred_candidate_ids"], ["PECS_ID:src.other.Processor.run"])
        self.assertEqual(first["candidate_linkage"], "exact_and_inferred")
        self.assertTrue(first["mixed_feedback"])
        self.assertEqual(first["signals"], ["acceptance_report", "rejection"])
        self.assertEqual(first["source_pointer"]["message_id"], "message-3")
        self.assertEqual(first["source_pointer"]["text_sha256"], "a" * 64)
        self.assertEqual(second["candidate_ids"], [])
        self.assertEqual(second["inferred_candidate_ids"], ["PECS_ID:src.guessed.Processor.run"])
        reads = value["recommended_chat_reads"]["items"]
        self.assertEqual([row["episode_id"] for row in reads], [first["episode_id"], second["episode_id"]])
        self.assertEqual(reads[0]["cue_index"], 0)
        self.assertIn("Conflicting reports", reads[0]["reason"])
        self.assertEqual(value["history_detail"]["selector"], "episode_id")
        self.assertIn(first["episode_id"], value["history_detail"]["episode_ids"])
        self.assertNotIn("RAW-PROMPT-SECRET", encoded)
        self.assertNotIn("RAW-TRANSCRIPT-SECRET", encoded)
        self.assertLessEqual(len(encoded.encode()), 3000)

    def test_recommended_reads_keep_source_pointer_and_candidate_within_three_kb(self):
        cue_rows = []
        for index, polarity in enumerate(("regression_report", "acceptance_report", "correction_or_direction")):
            cue_rows.append({
                "episode_id": f"episode-{index}",
                "reported_outcome": polarity,
                "source_role": "user",
                "source_pointer": {
                    "thread_id": f"thread-{index}", "turn_id": f"turn-{index}",
                    "message_id": f"message-{index}", "text_sha256": str(index) * 64,
                },
                "candidate_linkage": "unbound",
                "candidate_ids": [], "inferred_candidate_ids": [],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
                "signals": [polarity],
                "query_similarity": 0.9 - index * 0.1,
            })
        card = {
            "status": "partial", "candidate_coverage": {},
            "candidates": [{
                "candidate_id": "candidate-1", "tier": "primary", "symbol": "Panel.refresh",
                "source": {"absolute_path": "/workspace/src/panel.py", "range": {"start": 3, "end": 9}, "sha256": "a" * 64},
                "score": 9, "evidence": {"physical": "verified_current"},
            }],
            "history_evidence": {
                "source_state": "ingested", "candidate_linkage": "not_established",
                "cues": cue_rows, "cues_available": 3,
                "episodes": [{"episode_id": row["episode_id"]} for row in cue_rows],
            },
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "partial"}, projection_id="retained")
        self.assertLessEqual(len(json.dumps(value, ensure_ascii=True).encode()), 3000)
        self.assertEqual(value["candidates"][0]["candidate_id"], "candidate-1")
        reads = value["recommended_chat_reads"]["items"]
        self.assertEqual(len(reads), 2)
        cue = value["history_cues"][reads[0]["cue_index"]]
        self.assertEqual(cue["episode_id"], reads[0]["episode_id"])
        self.assertEqual(cue["source_pointer"]["message_id"], "message-0")
        self.assertIn("history_detail", value)

    def test_large_history_metadata_keeps_one_cited_read_and_candidate(self):
        cues = []
        for index in range(2):
            cues.append({
                "episode_id": f"large-cited-{index}",
                "reported_outcome": "regression_report",
                "source_role": "user",
                "source_pointer": {
                    "thread_id": f"thread-{index}", "turn_id": f"turn-{index}",
                    "message_id": f"message-{index}", "text_sha256": "d" * 64,
                },
                "candidate_linkage": "exact_and_inferred",
                "candidate_ids": [f"PECS_ID:exact:{index}:{n}:" + "e" * 100 for n in range(3)],
                "inferred_candidate_ids": [f"PECS_ID:inferred:{index}:{n}:" + "i" * 100 for n in range(3)],
                "candidate_associations": [{
                    "candidate_node_id": "n" * 64, "association_type": "inferred_language_match",
                    "association_state": "inferred", "identity": "semantic_inference",
                } for _ in range(2)],
                "attribution": {"state": "source_role_user", "basis": "b" * 120, "uncertainty": "u" * 120},
                "signals": ["regression_report", "rejection", "acceptance_report"],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
            })
        card = {
            "status": "partial", "candidate_coverage": {},
            "candidates": [{
                "candidate_id": "candidate-large", "tier": "primary",
                "symbol": "Refresh" + "S" * 360,
                "source": {"absolute_path": "/workspace/" + "p" * 520,
                           "range": {"start": 4, "end": 20}, "sha256": "c" * 64},
                "score": 10.0,
                "evidence": {"physical": "verified_current", "topology": "supported", "runtime": "unknown"},
                "term_coverage": {"matched": ["refresh", "pending"], "unmatched": ["u" * 300]},
            }],
            "history_evidence": {
                "source_state": "ingested", "candidate_linkage": "not_established",
                "cues": cues, "cues_available": 2,
                "episodes": [{"episode_id": row["episode_id"]} for row in cues],
            },
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "partial"}, projection_id="retained")
        self.assertLessEqual(len(json.dumps(value, ensure_ascii=True).encode()), 3000)
        self.assertEqual(value["candidates"][0]["candidate_id"], "candidate-large")
        self.assertEqual(len(value["recommended_chat_reads"]["items"]), 1)
        read = value["recommended_chat_reads"]["items"][0]
        cue = value["history_cues"][read["cue_index"]]
        self.assertEqual(cue["episode_id"], read["episode_id"])
        self.assertEqual(cue["source_pointer"]["message_id"], "message-0")
        self.assertEqual(cue["source_pointer"]["text_sha256"], "d" * 64)
        self.assertEqual(cue["verification"], "not_established")
        self.assertNotIn("candidate_associations", cue)

    def test_minimum_candidate_and_cited_read_survive_route_and_detail_pressure(self):
        import hashlib
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path = root / "notes_module_v2.py"
            source_path.write_text("class NotesModuleWindow:\n    def _complete_pending_context_notebook_selection(self):\n        return True\n")
            digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
            visible_id = "PECS_ID:Qt.notes_module_v2.NotesModuleWindow._complete_pending_context_notebook_selection"
            selector_id = "PECS_SOURCE_ID:" + "s" * 48
            projection_id = "0a48e5a2d9634847852161b11f8120a7"
            cues = [{
                "episode_id": "episode-regression-1",
                "reported_outcome": "regression_report",
                "source_role": "user",
                "source_pointer": {
                    "thread_id": "01a0c809-c8c7-7262-a995-acc51237fc09",
                    "turn_id": "01a0a1a2-1456-7e81-835e-d32306d49c6e",
                    "message_id": "01a0a1a2-1456-7e81-835e-d32306d49c6e",
                    "text_sha256": "a" * 64,
                },
                "candidate_linkage": "unbound",
                "candidate_ids": ["PECS_ID:exact:" + "e" * 100 for _ in range(3)],
                "inferred_candidate_ids": ["PECS_ID:inferred:" + "i" * 100 for _ in range(3)],
                "candidate_associations": [{
                    "candidate_node_id": "n" * 120,
                    "association_type": "inferred_language_match",
                    "association_state": "inferred",
                    "identity": "semantic_inference",
                } for _ in range(2)],
                "attribution": {"state": "source_role_user", "basis": "b" * 160, "uncertainty": "u" * 160},
                "signals": ["regression_report"],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
            }]
            card = {
                "status": "partial",
                "candidate_coverage": {"total": 14, "returned": 1, "omitted": 13, "next_offset": 1},
                "candidate_routes": {visible_id: [{
                    "nodes": [
                        {"node_id": "caller", "path": str(source_path), "range": {"start": 1, "end": 3}, "symbol": "NotesModuleWindow._send_pending"},
                        {"node_id": "candidate", "path": str(source_path), "range": {"start": 2, "end": 3}, "symbol": "NotesModuleWindow._complete_pending_context_notebook_selection"},
                    ],
                    "edges": [{"type": "method_call", "from_node_id": "caller", "to_node_id": "candidate", "callsite": str(source_path) + ":2"}],
                }]},
                "candidates": [{
                    "candidate_id": visible_id,
                    "tier": "provisional",
                    "symbol": "NotesModuleWindow._complete_pending_context_notebook_selection",
                    "source": {"absolute_path": str(source_path), "range": {"start": 2, "end": 3}, "sha256": digest},
                    "source_binding": {"state": "ambiguous_copies", "shadowed_by": "PECS_SOURCE_ID:shadow:" + "x" * 180},
                    "score": 10.0,
                    "evidence": {"physical": "verified_current", "topology": "supported", "runtime": "unknown"},
                    "term_coverage": {"matched": ["pending", "notebook"], "unmatched": ["u" * 180]},
                    "wiring": "static_route:1;runtime:unknown",
                }],
                "history_evidence": {
                    "source_state": "ingested", "candidate_linkage": "not_established",
                    "cues": cues, "cues_available": 1,
                    "episodes": [{"episode_id": "episode-regression-1"}],
                },
            }
            manifest = [{
                "candidate_id": selector_id, "workspace_root": str(root),
                "file": source_path.name, "source_sha256": digest,
                "line_range": {"start": 2, "end": 3},
                "probable_class": "NotesModuleWindow",
                "probable_method": "_complete_pending_context_notebook_selection",
            }]
            with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
                value = compact_consult_result(
                    {"status": "partial", "pecs_context_validation": {
                        "schema": "pecs.context_validation.v1", "accepted": False,
                        "recovery_count": 2, "max_recovery_runs": 2,
                    }},
                    projection_id=projection_id,
                    workspace_root=str(root),
                    retained_manifest=manifest,
                )

        self.assertLessEqual(len(json.dumps(value, ensure_ascii=True).encode()), 3000)
        self.assertEqual(value["candidates"][0]["candidate_id"], visible_id)
        self.assertEqual(value["candidates"][0]["support"], "provisional")
        self.assertEqual(value["candidates"][0]["detail"]["selector_id"], selector_id)
        self.assertEqual(value["projection_id"], projection_id)
        read = value["recommended_chat_reads"]["items"][0]
        cue = value["history_cues"][read["cue_index"]]
        self.assertEqual(cue["source_pointer"]["message_id"], "01a0a1a2-1456-7e81-835e-d32306d49c6e")
        self.assertEqual(cue["source_pointer"]["text_sha256"], "a" * 64)
        self.assertEqual(cue["verification"], "not_established")
        self.assertEqual(value["history_detail"]["selector"], "episode_id")

    def test_history_cue_omission_keeps_a_selective_episode_handle_under_byte_limit(self):
        def cue(index):
            return {
                "episode_id": f"large-episode-{index}",
                "reported_outcome": "correction_or_direction",
                "source_role": "user",
                "source_pointer": {
                    "thread_id": "t" * 128, "turn_id": "u" * 128,
                    "message_id": f"message-{index}-" + "m" * 110,
                    "text_sha256": "c" * 64,
                },
                "candidate_linkage": "not_established",
                "candidate_ids": [f"PECS_ID:{index}:{n}:" + "x" * 95 for n in range(6)],
                "inferred_candidate_ids": [f"PECS_ID:inferred:{index}:{n}:" + "y" * 90 for n in range(3)],
                "independent_verification": "not_established",
                "implementation_causality": "not_established",
            }

        cues = [cue(1), cue(2)]
        card = {
            "status": "partial", "candidates": [], "candidate_coverage": {},
            "history_evidence": {
                "source_state": "ingested", "candidate_linkage": "not_established",
                "cues": cues, "cues_available": 2,
                "episodes": [{"episode_id": row["episode_id"]} for row in cues],
            },
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "partial"}, projection_id="retained-session")
        self.assertGreaterEqual(value["history_cues_omitted_count"], 1)
        self.assertLessEqual(len(json.dumps(value, ensure_ascii=True).encode()), 3000)
        self.assertEqual(value["history_detail"]["projection_id"], "retained-session")
        self.assertEqual(value["history_detail"]["selector"], "episode_id")
        self.assertIn("large-episode-2", value["history_detail"]["episode_ids"])

    def test_byte_compaction_keeps_candidates_and_exact_locators(self):
        import hashlib
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []
            routes = {}
            manifest = []
            for label, class_name, method_name in (
                ("strong", "Strong", "run"),
                ("middle", "Middle", "run"),
                ("weak", "Weak", "run"),
            ):
                source_path = root / f"{label}.py"
                source_path.write_text(f"class {class_name}:\n    def run(self):\n        return 1\n")
                digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
                visible_id = f"PECS_ID:{class_name}.{method_name}"
                selector_id = f"PECS_SOURCE_ID:{label}:" + "s" * 36
                rows.append({
                    "candidate_id": visible_id,
                    "tier": "primary" if label == "strong" else "provisional",
                    "symbol": f"{class_name}.{method_name}",
                    "source": {
                        "absolute_path": str(source_path),
                        "range": {"start": 2, "end": 3},
                        "sha256": digest,
                    },
                    "score": 14.0 if label == "strong" else 7.0,
                    "evidence": {"physical": "verified_current", "topology": "supported"},
                    "term_coverage": {"matched_count": 3, "matched_examples": ["run"], "unmatched_count": 2},
                    "wiring": "static_route:1;runtime:unknown",
                })
                manifest.append({
                    "candidate_id": selector_id,
                    "workspace_root": str(root),
                    "file": source_path.name,
                    "source_sha256": digest,
                    "line_range": {"start": 2, "end": 3},
                    "probable_class": class_name,
                    "probable_method": method_name,
                })
                route_nodes = [
                    {
                        "node_id": f"route-node-{i}-" + "n" * 90,
                        "path": f"/route/{label}/" + "p" * 130,
                        "range": {"start": i + 1, "end": i + 2},
                        "symbol": f"{class_name}.route_{i}",
                    }
                    for i in range(6)
                ]
                route_edges = [
                    {
                        "type": "method_call",
                        "from_node_id": route_nodes[i]["node_id"],
                        "to_node_id": route_nodes[i + 1]["node_id"],
                        "callsite": f"/callsite/{label}/" + "c" * 280,
                    }
                    for i in range(5)
                ]
                routes[visible_id] = [{"nodes": route_nodes, "edges": route_edges}]

            card = {
                "status": "partial", "candidates": rows,
                "candidate_coverage": {"total": 3, "omitted": 0},
                "candidate_routes": routes,
                "history_evidence": {
                    "source_state": "ingested", "candidate_linkage": "not_established",
                    "cues": [{
                        "episode_id": "episode-user-reaction",
                        "reported_outcome": "user_reported_regression",
                        "source_role": "user", "candidate_linkage": "not_established",
                        "source_pointer": {
                            "thread_id": "thread-1", "turn_id": "turn-2",
                            "message_id": "message-3", "text_sha256": "d" * 64,
                        },
                    }],
                },
            }
            with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
                value = compact_consult_result(
                    {"status": "partial"}, projection_id="retained-budget-projection",
                    workspace_root=str(root), retained_manifest=manifest,
                )

        encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode()), 3000)
        # The synthetic caller paths are deliberately oversized. Keep the two
        # best candidates, each with its current source citation, and expose an
        # exact selector for the omitted lower-ranked candidate.
        self.assertEqual(len(value["candidates"]), 2)
        strongest = value["candidates"][0]
        self.assertEqual(strongest["candidate_id"], "PECS_ID:Strong.run")
        self.assertEqual(strongest["source"]["path"], str(root / "strong.py"))
        self.assertEqual(strongest["source"]["range"], {"start": 2, "end": 3})
        self.assertEqual(strongest["source"]["sha256"], manifest[0]["source_sha256"])
        self.assertEqual(strongest["detail"]["selector_id"], manifest[0]["candidate_id"])
        self.assertNotIn("directed_route", strongest)
        self.assertIn("route_summary", strongest)
        self.assertIn("/callsite/strong/", strongest["route_summary"]["flow"])
        self.assertGreaterEqual(strongest["route_summary"]["edge_count"], 1)
        self.assertEqual(strongest["evidence"]["physical"], "verified_current")
        self.assertEqual(strongest["evidence"]["topology"], "supported")
        if "aliases" in strongest["detail"]:
            self.assertIn(manifest[0]["candidate_id"], strongest["detail"]["aliases"])
        weaker = value["candidates"][1]
        self.assertEqual(weaker["candidate_id"], "PECS_ID:Middle.run")
        self.assertEqual(weaker["source"]["path"], str(root / "middle.py"))
        self.assertEqual(weaker["source"]["sha256"], manifest[1]["source_sha256"])
        self.assertEqual(weaker["detail"]["selector_id"], manifest[1]["candidate_id"])
        omitted = value["candidate_omissions"]
        self.assertEqual(omitted["count"], 1)
        self.assertIn("PECS_ID:Weak.run", omitted["detail_ref"]["candidate_ids"])
        cue = value["history_cues"][0]
        self.assertEqual(cue["source_pointer"]["message_id"], "message-3")

    def test_candidate_omission_prunes_orphaned_history_reads(self):
        rows = []
        for index in range(3):
            rows.append({
                "candidate_id": f"PECS_ID:Module{index}.run",
                "tier": "primary" if index == 0 else "provisional",
                "symbol": f"Module{index}.run",
                "source": {
                    "absolute_path": f"/workspace/module_{index}.py",
                    "range": {"start": 10, "end": 20},
                    "sha256": str(index + 1) * 64,
                },
                "score": 10 - index,
                "evidence": {
                    "physical": "verified_current", "topology": "supported",
                    "runtime": "unknown", "history": "inferred_language_association",
                    "verification": "not_established", "conflicts": "none_observed",
                    "causality": "not_established",
                },
                "wiring": "static_route:1;runtime:unknown",
                "history_reads": [{
                    "episode_id": f"episode-{index}",
                    "association_type": "reported_code_reference",
                    "reported_outcome": "user_reported_rejection",
                    "outcome_scope": "episode_level_unattributed",
                    "source_pointer": {
                        "thread_id": str(index) + "t" * 127,
                        "turn_id": str(index) + "u" * 127,
                        "message_id": f"message-{index}-" + "m" * 110,
                        "text_sha256": str(index + 1) * 64,
                    },
                    "identity": "not_established",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                    "uncertainty": "Association only; no edit identity, causal outcome or verification established.",
                }],
            })
        card = {
            "status": "success", "candidates": rows,
            "candidate_coverage": {"total": 3, "omitted": 0},
            "history_evidence": {"source_state": "ingested", "candidate_linkage": "inferred"},
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "success"}, projection_id="retained-projection")

        encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode()), 3000)
        self.assertGreaterEqual(len(value["candidates"]), 1)
        referenced = {
            reference
            for candidate in value["candidates"]
            for reference in candidate.get("history_read_refs", [])
        }
        reads = value.get("candidate_history_reads", [])
        self.assertTrue(all(read["read_id"] in referenced for read in reads))
        self.assertIn(value["candidates"][0]["candidate_id"], {row["candidate_id"] for row in rows})
        self.assertEqual(value["candidates"][0]["candidate_id"], "PECS_ID:Module0.run")
        self.assertGreater(value.get("candidate_omissions", {}).get("count", 0), 0)

    def test_unbound_parent_history_is_compacted_before_the_last_locality_candidate(self):
        from integrations.consumer_output import MAX_CONSUMER_RESPONSE_BYTES

        rows = []
        routes = {}
        nested_source_path = "/workspace/Beta 2/" + ("nested_project_module/" * 12) + "experimental_shell.py"
        for index in range(3):
            candidate_id = f"PECS_ID:Qt.pdf_workspace.experimental_shell.Workspace._ocr_path_{index}"
            rows.append({
                "candidate_id": candidate_id,
                "tier": "provisional",
                "symbol": f"Workspace._ocr_path_{index}",
                "source": {
                    "absolute_path": nested_source_path,
                    "range": {"start": 100 + index * 10, "end": 109 + index * 10},
                    "sha256": str(index + 1) * 64,
                },
                "score": 14,
                "role": "possible_beta_or_test_child",
                "wiring": "static_route:1;runtime:unknown",
                "term_coverage": {
                    "matched": ["workspace", "ocr", "pages"],
                    "unmatched": ["enqueue"],
                },
                "source_binding": {"state": "single_definition"},
                "production_reachability": "registered_entrypoint_static_route",
                "evidence": {
                    "physical": "verified_current", "topology": "supported",
                    "runtime": "unknown", "history": "unknown",
                    "verification": "not_established", "conflicts": "none_observed",
                    "causality": "not_established",
                },
            })
            routes[candidate_id] = [{
                "nodes": [
                    {"symbol": "Workspace._run_ocr_action", "node_id": f"caller-{index}"},
                    {"symbol": f"Workspace._ocr_path_{index}", "node_id": candidate_id},
                ],
                "edges": [{
                    "type": "method_call",
                    "from_node_id": f"caller-{index}",
                    "to_node_id": candidate_id,
                    "callsite": f"/workspace/Beta 2/Qt/pdf_workspace/experimental_shell.py:{900 + index}",
                }],
            }]
        cues = [{
            "episode_id": f"episode-{index}", "reported_outcome": "regression_report",
            "source_role": "user", "candidate_linkage": "unbound",
            "source_pointer": {
                "thread_id": "thread-" + str(index) + "t" * 100,
                "turn_id": "turn-" + str(index) + "u" * 100,
                "message_id": "message-" + str(index) + "m" * 100,
                "text_sha256": str(index + 1) * 64,
            },
            "candidate_ids": [], "inferred_candidate_ids": [],
            "mixed_feedback": True,
        } for index in range(2)]
        card = {
            "status": "success", "locality_assessment": {"state": "candidate"},
            "candidates": rows, "candidate_routes": routes,
            "candidate_coverage": {"total": 3, "returned": 3, "advisory": 0, "omitted": 0},
            "history_evidence": {
                "source_state": "ingested", "candidate_linkage": "not_established",
                "source_scope": "parent_workspace", "child_candidate_linkage": "not_established",
                "cues": cues,
            },
            "workspace_evidence_scope": {
                "relationship": "nested_child",
                "source_workspace": "/workspace/Beta 2",
                "source_role": "possible_beta_or_test_child",
                "source_role_basis": "workspace_path_label_only",
                "child_code_index": {"state": "ready"},
            },
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result(
                {"status": "success"}, projection_id="projection-budget-test"
            )

        encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode()), MAX_CONSUMER_RESPONSE_BYTES)
        self.assertGreaterEqual(len(value["candidates"]), 1)
        self.assertEqual(value["candidates"][0]["candidate_id"], rows[0]["candidate_id"])
        self.assertEqual(value["candidates"][0]["source"]["range"], rows[0]["source"]["range"])
        self.assertEqual(value["candidates"][0]["evidence"]["topology"], "supported")
        self.assertIn("candidate_omissions", value)
        self.assertEqual(value.get("history_cues"), [])
        self.assertNotIn("recommended_chat_reads", value)
        self.assertGreaterEqual(value.get("history_cues_omitted_count", 0), 1)

    def test_oversized_candidate_is_omitted_whole_with_reason(self):
        from integrations.consumer_output import MAX_CONSUMER_RESPONSE_BYTES
        raw = {"status": "partial"}
        card = {
            "status": "partial", "candidates": [{
                "candidate_id": "exact-id", "tier": "primary", "symbol": "large",
                "source": {"absolute_path": "/workspace/" + "x" * MAX_CONSUMER_RESPONSE_BYTES,
                           "range": {"start": 1, "end": 2}, "sha256": "b" * 64},
                "evidence": {}, "term_coverage": {"matched": [], "unmatched": []},
            }],
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result(raw)
        self.assertEqual(value["candidates"], [])
        self.assertEqual(value["omission_reasons"]["response_byte_limit"], 1)

    def test_advisory_matches_do_not_create_recommendation_page_handle(self):
        from integrations.consumer_output import MAX_CONSUMER_RESPONSE_BYTES
        card = {
            "status": "partial",
            "candidates": [],
            "candidate_coverage": {
                "total": 17,
                "returned": 0,
                "advisory": 17,
                "omitted": 17,
            },
            "advisory_matches": {
                "count": 17,
                "reasons": [{"reason": "wiring_not_established", "count": 17}],
            },
        }
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result({"status": "partial"})
        self.assertEqual(value["candidates"], [])
        self.assertNotIn("candidate_omissions", value)
        self.assertNotIn("candidate_page_handle", value)
        self.assertLessEqual(len(json.dumps(value).encode()), MAX_CONSUMER_RESPONSE_BYTES)

    def test_uncached_projection_does_not_advertise_a_dead_drilldown(self):
        raw = {"status": "partial", "projection_id": "not-retained",
               "projection_cache_status": "not_cached_response_exceeds_retention_bounds"}
        card = {"status": "partial", "candidates": [], "candidate_coverage": {}}
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            value = compact_consult_result(raw, projection_id=raw["projection_id"])
        self.assertNotIn("projection_id", value)
        self.assertNotIn("drill_down", value)
        self.assertEqual(value["detail_state"], "projection_not_retained")

    def test_failure_is_short_and_does_not_include_exception_details(self):
        with patch.object(PECSServiceFacade, "compact_locality_card_v3", side_effect=RuntimeError("secret path /private/user/file")):
            value = compact_consult_result({"status": "partial"})
        encoded = json.dumps(value)
        self.assertLess(len(encoded), 300)
        self.assertNotIn("secret path", encoded)
        self.assertEqual(value["response_view"], "consumer_summary.v1")

    def test_explicit_failure_view_is_bounded(self):
        value = failure_consult_result()
        self.assertEqual(value["status"], "failed")
        self.assertNotIn("query", value)


if __name__ == "__main__":
    unittest.main()
