import glob
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


class PECSLiteRuntimeValidationTests(unittest.TestCase):
    def test_acronym_concept_uses_bounded_graph_floor_for_small_profiles(self):
        self.assertEqual(
            PECSLiteRuntimeAdapter._query_graph_node_floor(
                "graphical table detection OpenCV grid extraction"
            ),
            24,
        )
        self.assertEqual(
            PECSLiteRuntimeAdapter._query_graph_node_floor(
                "notes annotation transfer"
            ),
            10,
        )

    @classmethod
    def setUpClass(cls):
        cls._workspace = tempfile.TemporaryDirectory(
            prefix="pecs-lite-runtime-validation-"
        )
        cls.workspace_root = Path(cls._workspace.name)
        cls.telemetry_dir = cls.workspace_root / "telemetry" / "runtime_jsonl"
        files = {
            "runtime/validation/local_projection.py": (
                "class LocalProjectionValidator:\n"
                "    def validate_small_local_projection(self):\n"
                "        return True\n"
            ),
            "runtime/validation/online_projection.py": (
                "class OnlineProjectionValidator:\n"
                "    def validate_large_online_projection(self):\n"
                "        return True\n"
            ),
            "runtime/validation/online_projection_helper.py": (
                "class OnlineProjectionHelper:\n"
                "    def validate_large_online_projection_support(self):\n"
                "        return True\n"
            ),
        }
        for relative_path, content in files.items():
            path = cls.workspace_root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        local_id = "PECS_ID:runtime.validation.local_projection"
        online_id = "PECS_ID:runtime.validation.online_projection"
        online_helper_id = "PECS_ID:runtime.validation.online_projection_helper"
        artifacts = {
            ".pecs/locality_index.json": {
                local_id: {
                    "file": "runtime/validation/local_projection.py",
                    "class": "LocalProjectionValidator",
                    "method": "validate_small_local_projection",
                    "runtime_zone": "validation",
                },
                online_id: {
                    "file": "runtime/validation/online_projection.py",
                    "class": "OnlineProjectionValidator",
                    "method": "validate_large_online_projection",
                    "runtime_zone": "validation",
                },
                online_helper_id: {
                    "file": "runtime/validation/online_projection_helper.py",
                    "class": "OnlineProjectionHelper",
                    "method": "validate_large_online_projection_support",
                    "runtime_zone": "validation",
                },
            },
            ".pecs/topology_compact.json": {
                "entrypoints": [local_id, online_id, online_helper_id],
                "edges": [
                    {"from": local_id, "to": online_id, "type": "call"},
                    {"from": online_id, "to": online_helper_id, "type": "call"},
                ],
                "edge_count": 2,
            },
        }
        for relative_path, payload in artifacts.items():
            path = cls.workspace_root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

        # Never append diagnostic consultation records to the live workspace.
        cls._forensic_patch = patch(
            "integrations.pecs_lite_runtime_adapter.append_consultation_record",
            return_value={"persisted": False, "record_bytes": 0, "request_id": "test"},
        )
        cls._forensic_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._forensic_patch.stop()
        cls._workspace.cleanup()

    def test_local_small_model_projection_produces_aggressive_narrowing(self):
        projection = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.workspace_root),
            query="validate small local projection",
            model_name="qwen",
            model_source="ollama",
            context_window=32768,
            model_size="small",
            provider="ollama",
            query_source="test_local_small",
            include_diagnostics=True,
        )

        self.assertTrue(
            projection.get("pecs_lite_telemetry", {}).get("runtime_invoked", False),
            "PECS-LITE runtime should be invoked for local small model queries",
        )
        self.assertEqual(
            projection.get("projection_profile", {}).get("profile"),
            "small_local",
            "Local small model should select the small_local projection profile",
        )
        self.assertLessEqual(
            projection.get("metrics", {}).get("locality_breadth_score", 1.0),
            0.7,
            "Local small model should enforce aggressive locality narrowing",
        )
        self.assertTrue(
            projection.get("pecs_lite_telemetry", {}).get("deterministic_narrowing_activated", False),
        )
        self.assertGreater(
            len(projection.get("runtime_targets", [])),
            0,
            "Projection should return at least one runtime target",
        )

    def test_online_large_model_projection_produces_broader_adjacency(self):
        projection = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.workspace_root),
            query="validate large online projection",
            model_name="gpt-4o",
            model_source="openai",
            context_window=250000,
            model_size="large",
            provider="openai",
            query_source="test_online_large",
            include_diagnostics=True,
        )

        profile = projection.get("projection_profile", {}).get("profile", "")
        self.assertIn(
            profile,
            {"frontier_online", "reasoning_frontier", "agentic_frontier", "large_local"},
            "Online large model should select a broader projection profile",
        )
        self.assertGreaterEqual(
            projection.get("metrics", {}).get("locality_breadth_score", 0.0),
            0.1,
            "Online large model should allow broader locality coverage",
        )
        self.assertTrue(
            projection.get("pecs_lite_telemetry", {}).get("projection_delivered", False),
            "Large online model projection should be delivered",
        )
        self.assertEqual(
            projection.get("pecs_lite_telemetry", {}).get("token_budget_selected"),
            10000,
            "Online large model should select the expected large token budget",
        )
        self.assertGreater(
            projection.get("pecs_lite_telemetry", {}).get("payload_size", 0),
            0,
            "Projection telemetry payload size should be populated",
        )

    def test_projection_telemetry_writes_runtime_events(self):
        projection = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.workspace_root),
            query="validate telemetry output",
            model_name="claude-3",
            model_source="anthropic",
            context_window=180000,
            model_size="medium",
            provider="anthropic",
            query_source="test_telemetry",
            include_diagnostics=True,
        )

        self.assertTrue(
            projection.get("pecs_lite_telemetry", {}).get("runtime_available", False),
        )
        self.assertEqual(
            projection.get("pecs_lite_telemetry", {}).get("adapter_used"),
            "PECSLiteRuntimeAdapter",
        )
        self.assertIn(
            projection.get("pecs_lite_telemetry", {}).get("selected_projection_profile", ""),
            {"medium_local", "large_local", "reasoning_frontier", "frontier_online", "agentic_frontier"},
        )

        telemetry_files = sorted(self.telemetry_dir.glob("pecs_runtime_*.jsonl"))
        self.assertGreater(
            len(telemetry_files),
            0,
            "Telemetry should produce at least one runtime JSONL file",
        )

        last_file = telemetry_files[-1]
        with last_file.open("r", encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle if line.strip()]

        event_names = {entry.get("event") for entry in events}
        self.assertIn("projection_invocation_completed", event_names)
        self.assertIn("projection_hardener_completed", event_names)
        self.assertIn("projection_request_received", event_names)


class ConsumerProjectionCompactionTests(unittest.TestCase):
    def test_authority_and_external_consultation_are_compact_and_pointer_backed(self):
        authority = PECSLiteRuntimeAdapter._compact_authority_inputs({
            "query_requirements": {"widget": [f"src/{i}.py" for i in range(40)]},
            "requirement_authority": {
                "widget": {"kind": "supporting", "alternatives": ["src/a.py"]}
            },
        })
        self.assertEqual(authority["query_requirements"]["term_count"], 1)
        self.assertEqual(authority["requirement_authority"]["widget"]["alternatives_ref"], {
            "field": "query_requirements", "term": "widget"
        })
        missing_authority = PECSLiteRuntimeAdapter._compact_authority_inputs({
            "query_requirements": {"widget": [f"src/{i}.py" for i in range(40)]}
        })
        self.assertEqual(missing_authority["query_requirements"]["term_count"], 1)
        self.assertEqual(len(missing_authority["query_requirements"]["terms"]), 1)

        consultation = PECSLiteRuntimeAdapter._compact_external_consultation({
            "original_query": "long query", "attempts": [{
                "attempt": 1, "query": "long query", "status": "success",
                "confidence": 0.4, "integrity_valid": True,
            }]
        })
        self.assertNotIn("query", consultation["attempts"][0])
        self.assertEqual(consultation["attempts"][0]["query_ref"], "canonical_query.original_query")

    def test_query_pipeline_has_bounded_samples_and_counts(self):
        compact = PECSLiteRuntimeAdapter._compact_query_pipeline({
            "query_terms": [str(i) for i in range(50)],
            "selected_edges": {str(i): {"edge_id": str(i)} for i in range(9)},
        })
        self.assertEqual(compact["query_terms_count"], 50)
        self.assertEqual(len(compact["query_terms"]), 24)
        self.assertTrue(compact["selected_edges_truncated"])
        self.assertEqual(len(compact["selected_edges"]), 4)

    def test_consumer_validation_keeps_candidate_integrity_but_removes_duplicate_cards(self):
        source = {
            "status": "success",
            "runs": [{
                "raw_projection_targets": [{
                    "node_id": "PECS_ID:app.panel.Panel.refresh",
                    "file": "app/panel.py", "source_sha256": "source-hash",
                    "candidate_bound_evidence": {"large": "x" * 5000},
                }],
                "checks": [{
                    "code": "symbol_correspondence", "outcome": "pass",
                    "evidence": {"targets": [{"node_id": "PECS_ID:app.panel.Panel.refresh"}]},
                }],
                "target_states": [{
                    "node_id": "PECS_ID:app.panel.Panel.refresh",
                    "checks": {"symbol_correspondence": "pass"},
                }],
            }],
        }
        compact = PECSLiteRuntimeAdapter._compact_consumer_validation(source)
        run = compact["runs"][0]
        self.assertEqual(run["raw_projection_target_count"], 1)
        self.assertEqual(run["raw_projection_targets"][0]["source_sha256"], "source-hash")
        self.assertNotIn("candidate_bound_evidence", run["raw_projection_targets"][0])
        self.assertEqual(run["checks"][0]["evidence"]["target_evidence_ref"], "target_states")
        self.assertEqual(run["target_states"], source["runs"][0]["target_states"])
        self.assertIn("candidate_bound_evidence", source["runs"][0]["raw_projection_targets"][0])

    def test_human_readable_projection_is_bounded_on_line_boundaries(self):
        text = "header\n" + ("evidence line\n" * 1000)
        bounded = PECSLiteRuntimeAdapter._bound_human_projection(text, max_chars=200)
        self.assertTrue(bounded["truncated"])
        self.assertLessEqual(len(bounded["text"]), 200)
        self.assertTrue(bounded["text"].endswith(
            "\nAdditional detail: structured candidate_bound_evidence per candidate."
        ))
        self.assertGreater(bounded["omitted_characters"], 0)


if __name__ == "__main__":
    unittest.main()
